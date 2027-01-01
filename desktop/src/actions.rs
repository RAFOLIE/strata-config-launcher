use crate::{
    assets,
    config::{self, Result, array, text},
    engine::{self, HIDDEN},
    process,
};
use serde_json::{Value as V, json};
use std::{
    fs::OpenOptions,
    os::windows::process::CommandExt,
    path::Path,
    process::{Child, Command, Stdio},
    sync::Mutex,
    time::{Duration, Instant},
};
#[derive(Default)]
pub struct Actions {
    holders: Mutex<Vec<(Child, String)>>,
    last: Mutex<Option<(Instant, String)>>,
}
fn source(b: &V) -> String {
    match text(&b["source"]) {
        s @ ("ai" | "manual") => s.into(),
        _ => String::new(),
    }
}
pub fn output(cmd: &mut Command, seconds: u32) -> Result<std::process::Output> {
    use std::io::Read;
    use std::os::windows::io::AsRawHandle;
    use windows_sys::Win32::System::Threading::WaitForSingleObject;
    let mut child = cmd
        .creation_flags(HIDDEN)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| e.to_string())?;
    fn drain(stream: impl Read + Send + 'static) -> std::thread::JoinHandle<Vec<u8>> {
        std::thread::spawn(move || {
            let mut buf = vec![];
            let _ = stream.take(4 * 1024 * 1024).read_to_end(&mut buf);
            buf
        })
    }
    let stdout = drain(child.stdout.take().unwrap());
    let stderr = drain(child.stderr.take().unwrap());
    if unsafe { WaitForSingleObject(child.as_raw_handle(), seconds * 1000) } != 0 {
        let _ = child.kill();
        let _ = child.wait();
        return Err("命令执行超时".into());
    }
    Ok(std::process::Output {
        status: child.wait().map_err(|e| e.to_string())?,
        stdout: stdout.join().unwrap_or_default(),
        stderr: stderr.join().unwrap_or_default(),
    })
}
impl Actions {
    pub fn reload_state(&self) -> V {
        if let Some((start, source)) = &*self.last.lock().unwrap() {
            let remaining = 6000u128.saturating_sub(start.elapsed().as_millis());
            if remaining > 0 {
                return json!({"source":source,"remaining_ms":remaining});
            }
        }
        json!({"source":"","remaining_ms":0})
    }
    pub fn reload(&self, root: &Path, base: &Path, status: &V, b: &V) -> Result<(u16, V)> {
        let configured = engine::port(root);
        let port = if status["running"] == true {
            status["port"].as_u64()
        } else {
            let check = process::check(root, configured, configured, false, None)?;
            array(&check["desktop"]["loaded_instances"])
                .iter()
                .find_map(|v| v["port"].as_u64())
        }
        .or_else(|| b["port"].as_u64())
        .unwrap_or(configured as u64);
        let port = u16::try_from(port).map_err(|_| "无效端口")?;
        let mut key = text(&b["api_key"]).to_string();
        if key.is_empty() && status["running"] == true {
            key = text(&status["api_key"]).into()
        }
        if key.is_empty() {
            key = text(&config::ui(&base.join("config"), &engine::desktop_key(), None)?["api_key"])
                .into()
        }
        let mut req = ureq::AgentBuilder::new()
            .redirects(0)
            .timeout(Duration::from_secs(65))
            .build()
            .post(&format!("http://127.0.0.1:{port}/admin/reload"));
        if !key.is_empty() {
            req = req.set("Authorization", &format!("Bearer {key}"))
        }
        let payload = json!({"dll_path":b["dll_path"]});
        let mut data = match req.send_json(payload) {
            Ok(r) => r.into_json::<V>().map_err(|e| e.to_string())?,
            Err(ureq::Error::Status(code, r)) => {
                return Ok((
                    code,
                    r.into_json().unwrap_or(json!({"error":"热更新被拒绝"})),
                ));
            }
            Err(e) => {
                return Ok((
                    502,
                    json!({"status":"error","target_port":port,"error":e.to_string()}),
                ));
            }
        };
        if !data.is_object() {
            return Err("引擎响应无效".into());
        }
        data["target_port"] = json!(port);
        if data["status"] == "ok" {
            *self.last.lock().unwrap() = Some((Instant::now(), source(b)))
        }
        Ok((200, data))
    }
    pub fn substrate(&self, base: &Path, b: &V, query: bool) -> Result<V> {
        let workspace = base.parent().unwrap_or(base);
        let exe = Path::new(text(&b["exe"]));
        let daemon = "strata-substrate.exe";
        let candidate = exe
            .parent()
            .map(|d| d.join(daemon))
            .into_iter()
            .chain([workspace.join(r"strata-opt\build-4090-v11p1").join(daemon)])
            .chain(
                assets::paths(&workspace.join("strata-v13/bins"), false)
                    .into_iter()
                    .rev()
                    .map(|d| d.join(daemon)),
            )
            .find(|p| p.is_file());
        let Some(path) = candidate else {
            return Ok(
                json!({"status":"missing_binary","daemon_exe":"","ok":false,"error":"未找到 strata-substrate.exe"}),
            );
        };
        let pack = text(&b["pack"]);
        if pack.is_empty() {
            return Ok(
                json!({"status":"no_pack","daemon_exe":path,"ok":false,"error":"请先选择模型 pack 目录"}),
            );
        }
        let action = if query { "status" } else { text(&b["action"]) };
        let mut cmd = Command::new(&path);
        cmd.creation_flags(HIDDEN).stdin(Stdio::null()).args([
            match action {
                "start" => "--hold",
                "stop" => "--stop",
                "status" => "--status",
                _ => return Err("未知底座操作".into()),
            },
            "--pack",
            pack,
        ]);
        for (key, flag) in [
            ("native", "--native"),
            ("expert_profile", "--expert-profile"),
            ("mtp_path", "--mtp"),
        ] {
            let s = text(&b[key]);
            if !s.is_empty() && (key != "mtp_path" || action == "start") {
                cmd.args([flag, s]);
            }
        }
        let mut holders = self.holders.lock().unwrap();
        holders.retain_mut(|(c, _)| matches!(c.try_wait(), Ok(None)));
        if action == "start" {
            let log = OpenOptions::new()
                .create(true)
                .append(true)
                .open(base.join("logs/substrate-daemon.log"))
                .map_err(|e| e.to_string())?;
            let child = cmd
                .stderr(log.try_clone().map_err(|e| e.to_string())?)
                .stdout(log)
                .spawn()
                .map_err(|e| e.to_string())?;
            let pid = child.id();
            holders.push((child, source(b)));
            return Ok(json!({"ok":true,"action":"start","daemon_exe":path,"pid":pid}));
        }
        let r = output(&mut cmd, if query { 5 } else { 15 })?;
        let raw = String::from_utf8_lossy(&r.stdout);
        if action == "stop" {
            return Ok(json!({"ok":r.status.success(),"action":"stop","raw":raw.trim()}));
        }
        let mut data = serde_json::from_slice::<V>(&r.stdout)
            .ok()
            .filter(V::is_object)
            .unwrap_or(json!({"status":"absent","raw":raw.trim()}));
        data["daemon_exe"] = json!(path);
        data["source"] = json!(
            holders
                .iter()
                .find(|(c, _)| data["holder_pid"] == c.id())
                .map(|(_, s)| s.as_str())
                .unwrap_or("")
        );
        Ok(data)
    }
}

pub fn folder() -> Result<String> {
    use windows_sys::Win32::{System::Com::*, UI::Shell::*};
    let title = "选择要添加的模型文件夹"
        .encode_utf16()
        .chain([0])
        .collect::<Vec<_>>();
    unsafe {
        if CoInitializeEx(std::ptr::null(), COINIT_APARTMENTTHREADED as u32) < 0 {
            return Err("无法打开文件夹选择器".into());
        }
        let mut path = [0u16; 260];
        let b = BROWSEINFOW {
            lpszTitle: title.as_ptr(),
            ulFlags: BIF_NEWDIALOGSTYLE | BIF_RETURNONLYFSDIRS,
            ..Default::default()
        };
        let item = SHBrowseForFolderW(&b);
        if !item.is_null() {
            SHGetPathFromIDListW(item, path.as_mut_ptr());
            CoTaskMemFree(item.cast());
        }
        CoUninitialize();
        Ok(String::from_utf16_lossy(
            &path[..path.iter().position(|&c| c == 0).unwrap_or(260)],
        ))
    }
}
pub fn refresh_ngram() -> Result<String> {
    static LOCK: Mutex<()> = Mutex::new(());
    let _guard = LOCK.try_lock().map_err(|_| "正在刷新语料表")?;
    let mmap = Path::new(crate::parameters::default_mmap());
    let dir = mmap
        .parent()
        .and_then(|p| p.parent())
        .unwrap_or_else(|| Path::new("."));
    let bin = dir.join("target/release/strata-ngram-draft-verify.exe");
    if !bin.is_file() {
        return Err("未找到 N-gram 生成工具".into());
    }
    // The engine's extractor is separate from the launcher. Do not run the old
    // post-update wrapper: it also rewrites unrelated agent configuration.
    let extractor = dir.join("scripts/extract_real_corpus.py");
    let python = crate::engine::control_python();
    let corpus = dir.join("data/real_qwen4_corpus.bin");
    if extractor.is_file() && python.is_file() {
        let extracted = output(Command::new(python).current_dir(dir).arg(extractor), 60)?;
        if !extracted.status.success() {
            return Err("Strata 语料提取工具运行失败".into());
        }
    } else if !corpus.is_file() {
        return Err("缺少已提取语料，请检查 Strata Control 安装".into());
    }
    let r = output(
        Command::new(bin)
            .current_dir(dir)
            .args(["--quick", "--persist-mmap"])
            .arg(mmap),
        60,
    )?;
    let msg = String::from_utf8_lossy(if r.status.success() {
        &r.stdout
    } else {
        &r.stderr
    });
    let tail = msg
        .chars()
        .skip(msg.chars().count().saturating_sub(2000))
        .collect();
    if r.status.success() {
        Ok(tail)
    } else {
        Err(tail)
    }
}
