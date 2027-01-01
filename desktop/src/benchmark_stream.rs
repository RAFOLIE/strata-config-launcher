//! Loopback HTTP/1.x only. A cloned socket lets Stop wake a blocked read,
//! including the wait for headers or the first token. Never follow redirects.
use super::{Job, Result, Target};
use serde_json::Value as V;
use std::{
    io::{self, BufRead, BufReader, Read, Write},
    net::{Ipv4Addr, TcpStream},
    time::{Duration, Instant},
};

const BAD: &str = "引擎返回了无法识别的测速数据。";
const TIMEOUT: &str = "单阶段测速超时（180 秒）。";
const LIMIT: u64 = 16 * 1024 * 1024;
struct Timed(TcpStream, Instant);
impl Read for Timed {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        let left = self.1.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Err(io::ErrorKind::TimedOut.into());
        }
        self.0.set_read_timeout(Some(left))?;
        self.0.read(buf)
    }
}

struct Chunks<R> {
    inner: R,
    left: usize,
    done: bool,
}
impl<R: BufRead> Read for Chunks<R> {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        if self.done || out.is_empty() {
            return Ok(0);
        }
        if self.left == 0 {
            let mut line = String::new();
            self.inner.by_ref().take(128).read_line(&mut line)?;
            if !line.ends_with('\n') {
                return Err(io::ErrorKind::UnexpectedEof.into());
            }
            self.left = usize::from_str_radix(line.split(';').next().unwrap().trim(), 16)
                .map_err(|_| io::ErrorKind::InvalidData)?;
            if self.left == 0 {
                self.done = true;
                return Ok(0);
            }
        }
        let count = self.left.min(out.len());
        let n = self.inner.read(&mut out[..count])?;
        if n == 0 {
            return Err(io::ErrorKind::UnexpectedEof.into());
        }
        self.left -= n;
        if self.left == 0 {
            let mut crlf = [0; 2];
            self.inner.read_exact(&mut crlf)?;
            if crlf != *b"\r\n" {
                return Err(io::ErrorKind::InvalidData.into());
            }
        }
        Ok(n)
    }
}

pub(super) fn request(
    job: &Job,
    t: &Target,
    body: &mut V,
    deadline: Instant,
    mut content: impl FnMut(u64) -> Result<()>,
) -> Result<(V, V)> {
    for attempt in 0..2 {
        job.lock().unwrap().active()?;
        let addr = (Ipv4Addr::LOCALHOST, t.port).into();
        let mut socket = TcpStream::connect_timeout(&addr, Duration::from_secs(2))
            .map_err(|_| "无法连接本机推理服务。")?;
        {
            let mut r = job.lock().unwrap();
            r.active()?;
            r.socket = Some(socket.try_clone().map_err(|_| "无法准备测速连接。")?);
        }
        let auth = if t.key.is_empty() {
            String::new()
        } else {
            if t.key.chars().any(char::is_control) {
                return Err("API 密钥格式无效。");
            }
            format!("Authorization: Bearer {}\r\n", t.key)
        };
        let data = body.to_string();
        let header = format!(
            "POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1:{}\r\n{auth}Content-Type: application/json\r\nAccept: text/event-stream, application/json\r\nConnection: close\r\nContent-Length: {}\r\n\r\n",
            t.port,
            data.len()
        );
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Err(TIMEOUT);
        }
        socket
            .set_write_timeout(Some(left))
            .and_then(|_| socket.write_all(header.as_bytes()))
            .and_then(|_| socket.write_all(data.as_bytes()))
            .map_err(|_| "发送测速请求失败。")?;
        let mut reader = BufReader::new(Timed(socket, deadline));
        let err = |e: io::Error| {
            if matches!(
                e.kind(),
                io::ErrorKind::TimedOut | io::ErrorKind::WouldBlock
            ) || Instant::now() >= deadline
            {
                TIMEOUT
            } else {
                "引擎连接中断，请重新测速。"
            }
        };
        let mut headers = reader.by_ref().take(32768);
        let mut line = String::new();
        headers.read_line(&mut line).map_err(err)?;
        match line.split_whitespace().nth(1) {
            Some("200") => {}
            Some("400") if attempt == 0 => {
                body.as_object_mut()
                    .unwrap()
                    .retain(|k, _| k != "enable_thinking" && k != "chat_template_kwargs");
                job.lock().unwrap().socket = None;
                continue;
            }
            Some("401" | "403") => return Err("引擎鉴权失败，请检查 API 密钥。"),
            Some("400" | "422") => return Err("引擎拒绝测速参数，请检查模型和上下文长度。"),
            _ => return Err("引擎未能处理测速请求。"),
        }
        let (mut chunked, mut json, mut length) = (false, false, LIMIT);
        loop {
            line.clear();
            if headers.read_line(&mut line).map_err(err)? == 0 {
                return Err(BAD);
            }
            if line.trim().is_empty() {
                break;
            }
            let (key, value) = line.split_once(':').ok_or(BAD)?;
            match key.to_ascii_lowercase().as_str() {
                "transfer-encoding" => chunked = value.trim().eq_ignore_ascii_case("chunked"),
                "content-type" => json = value.to_ascii_lowercase().contains("application/json"),
                "content-length" => {
                    length = value.trim().parse::<u64>().map_err(|_| BAD)?.min(LIMIT)
                }
                _ => {}
            }
        }
        let stream: Box<dyn Read> = if chunked {
            Box::new(Chunks {
                inner: reader,
                left: 0,
                done: false,
            })
        } else {
            Box::new(reader)
        };
        let mut input = BufReader::new(stream.take(length));
        let mut timings = V::Null;
        let mut usage = V::Null;
        let mut finished = false;
        loop {
            if Instant::now() >= deadline {
                return Err(TIMEOUT);
            }
            line.clear();
            if json {
                input.read_to_string(&mut line).map_err(err)?;
            } else if input.read_line(&mut line).map_err(err)? == 0 {
                if finished || timings.is_object() || usage.is_object() {
                    break;
                }
                return Err("测速流提前结束，请重试。");
            }
            let payload = if json {
                line.trim()
            } else if let Some(event) = line.trim().strip_prefix("data:") {
                event.trim()
            } else if line.trim().starts_with('{') {
                line.trim()
            } else {
                continue;
            };
            if payload == "[DONE]" {
                break;
            }
            if payload.is_empty() {
                if json {
                    return Err(BAD);
                }
                continue;
            }
            let item: V = serde_json::from_str(payload).map_err(|_| BAD)?;
            if !item["error"].is_null() {
                return Err("引擎在测速中返回错误。");
            }
            let choice = &item["choices"][0];
            finished |= !choice["finish_reason"].is_null();
            if let Some(s) = choice["delta"]["content"]
                .as_str()
                .or_else(|| choice["message"]["content"].as_str())
                .filter(|s| !s.is_empty())
            {
                content(s.chars().count() as u64)?;
            }
            if item["timings"].is_object() {
                timings = item["timings"].clone();
            }
            if item["usage"].is_object() {
                usage = item["usage"].clone();
            }
            if json {
                break;
            }
        }
        return Ok((timings, usage));
    }
    Err(BAD)
}
