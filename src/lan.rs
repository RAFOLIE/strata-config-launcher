use super::{Duration, Launcher, Ordering, Request, Value, json, send};
use std::net::Ipv4Addr;
use std::sync::{Arc, Mutex};

pub struct Lan {
    server: ServerRef,
    addr: Ipv4Addr,
    mask: u32,
    key: String,
}
type ServerRef = Arc<tiny_http::Server>;
pub type Slot = Mutex<Option<Lan>>;

impl Launcher {
    pub fn lan_settings(&self, req: Request, enabled: Option<bool>, port: u16, local: bool) {
        let mut slot = self.lan.lock().unwrap();
        if enabled == Some(false) {
            *slot = None;
        }
        if enabled == Some(true) && slot.is_none() {
            let Ok((200, raw)) = self.invoke("lan_interface", "", "{}") else {
                return send(
                    req,
                    409,
                    json!({"error":"未找到可用的局域网 IPv4 网卡，请检查 Wi-Fi 或以太网连接。"}),
                );
            };
            let data: Value = serde_json::from_str(&raw).unwrap_or_default();
            let Some(addr) = data["ip"]
                .as_str()
                .and_then(|ip| ip.parse::<Ipv4Addr>().ok())
                .filter(Ipv4Addr::is_private)
            else {
                return send(req, 409, json!({"error":"需要私有 IPv4 地址。"}));
            };
            let Some(bits) = data["bits"].as_u64().filter(|v| (8..=30).contains(v)) else {
                return send(req, 409, json!({"error":"无效的局域网子网。"}));
            };
            let Some(secret) = data["key"].as_str().filter(|k| k.len() >= 32) else {
                return send(req, 500, json!({"error":"临时凭证生成失败。"}));
            };
            let Ok(server) = tiny_http::Server::http((addr, port)) else {
                return send(
                    req,
                    409,
                    json!({"error":"局域网端口绑定失败，请检查网卡或端口占用。"}),
                );
            };
            *slot = Some(Lan {
                server: Arc::new(server),
                addr,
                mask: u32::MAX << (32 - bits),
                key: secret.to_owned(),
            });
        }
        let Some(lan) = slot.as_ref() else {
            return send(req, 200, json!({"enabled":false}));
        };
        let mut result = json!({"enabled":true,"url":format!("http://{}:{port}/",lan.addr)});
        if local {
            result["key"] = json!(lan.key);
        }
        send(req, 200, result)
    }

    pub fn run_lan(&self) {
        while !self.done.load(Ordering::Acquire) {
            let active = self.lan.lock().unwrap().as_ref().map(|l| l.server.clone());
            let Some(server) = active else {
                std::thread::sleep(Duration::from_millis(200));
                continue;
            };
            let Ok(Some(req)) = server.recv_timeout(Duration::from_millis(100)) else {
                continue;
            };
            let slot = self.lan.lock().unwrap();
            let Some(lan) = slot.as_ref().filter(|l| Arc::ptr_eq(&l.server, &server)) else {
                continue;
            };
            let host = server.server_addr().to_ip().unwrap().to_string();
            let same_subnet = req
                .remote_addr()
                .and_then(|s| match s.ip() {
                    std::net::IpAddr::V4(ip) => Some(ip),
                    _ => None,
                })
                .is_some_and(|ip| {
                    ip.is_private() && ((u32::from(ip) ^ u32::from(lan.addr)) & lan.mask) == 0
                });
            let allowed = same_subnet
                && req
                    .headers()
                    .iter()
                    .any(|h| h.field.equiv("Host") && h.value.as_str() == host);
            let valid = req
                .headers()
                .iter()
                .any(|h| h.field.equiv("X-Launcher-Key") && h.value.as_str() == lan.key);
            drop(slot);
            drop(server);
            if !allowed {
                send(req, 403, json!({"error":"仅允许同一局域网访问"}));
                continue;
            }
            if valid
                || (req.method().as_str() == "GET"
                    && matches!(
                        req.url(),
                        "/" | "/index.html" | "/preview" | "/preview/" | "/preview/index.html"
                    ))
            {
                self.handle(req)
            } else {
                send(
                    req,
                    401,
                    json!({"error":"请使用本机复制的完整局域网链接。"}),
                )
            }
        }
    }
}
