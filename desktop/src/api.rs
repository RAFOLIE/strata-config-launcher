use crate::{
    assets,
    benchmark::Selection,
    config::{self, Result, array, read, text},
    engine, parameters, process,
};
use std::path::{Path, PathBuf};
#[path = "../../src/lan.rs"]
mod lan;
use serde_json::{Value, json};
use std::sync::atomic::{AtomicBool, Ordering};
use std::{io::Read, time::Duration};
use tiny_http::{Header, Request, Response, Server};

const LIMIT: u64 = 4 * 1024 * 1024;
pub struct Launcher {
    server: Server,
    lan: lan::Slot,
    engine: std::sync::Arc<std::sync::Mutex<engine::Engine>>,
    pub notify: std::sync::OnceLock<std::sync::Arc<dyn Fn(String) + Send + Sync>>,
    actions: crate::actions::Actions,
    benchmark: crate::benchmark::Benchmark,
    schema: String,
    base: PathBuf,
    root: PathBuf,
    done: AtomicBool,
}

fn reply(req: Request, status: u16, mime: &str, body: String) {
    let response = Response::from_string(body)
        .with_status_code(status)
        .with_header(Header::from_bytes("Content-Type", format!("{mime}; charset=utf-8")).unwrap())
        .with_header(Header::from_bytes("Cache-Control", "no-store").unwrap());
    let _ = req.respond(response);
}
fn send(req: Request, status: u16, body: Value) {
    reply(req, status, "application/json", body.to_string())
}

impl Launcher {
    fn handle(&self, mut req: Request) {
        let url = req.url().to_owned();
        let (path, query) = url.split_once('?').unwrap_or((&url, ""));
        let method = req.method().as_str().to_string();
        let route = (method.as_str(), path);
        match route {
            ("GET", "/") => {
                return reply(req, 200, "text/html", crate::ui::live(&self.base));
            }
            ("GET", "/index.html" | "/preview" | "/preview/" | "/preview/index.html") => {
                return match crate::ui::workspace(&self.base) {
                    Ok(html) => reply(req, 200, "text/html", html),
                    Err(_) => reply(
                        req,
                        503,
                        "text/plain",
                        "无法读取根目录 index.html，请检查文件是否完整。".into(),
                    ),
                };
            }
            ("GET", "/api/parameters") => {
                return reply(req, 200, "application/json", self.schema.clone());
            }
            ("GET", "/api/health") => {
                return send(
                    req,
                    200,
                    json!({"backend":"rust","version":env!("CARGO_PKG_VERSION")}),
                );
            }
            _ => {}
        }
        let mut raw = Vec::new();
        if req
            .as_reader()
            .take(LIMIT + 1)
            .read_to_end(&mut raw)
            .is_err()
            || raw.len() as u64 > LIMIT
        {
            return send(req, 413, json!({"error":"Invalid or oversized request"}));
        }
        let mut data = if raw.is_empty() {
            json!({})
        } else {
            match serde_json::from_slice(&raw) {
                Ok(v @ Value::Object(_)) => v,
                _ => return send(req, 400, json!({"error":"Expected JSON object"})),
            }
        };
        let action = match route {
            ("GET", "/api/benchmark/status") => {
                let mut status = self.benchmark.status(&self.engine);
                status["can_launch"] = json!(true);
                return send(req, 200, status);
            }
            ("POST", "/api/benchmark/start" | "/api/benchmark/stop" | "/api/benchmark/card") => {
                if !req.headers().iter().any(|h| {
                    h.field.equiv("Content-Type")
                        && h.value
                            .as_str()
                            .split(';')
                            .next()
                            .is_some_and(|v| v.trim().eq_ignore_ascii_case("application/json"))
                }) {
                    return send(req, 415, json!({"error":"请使用 JSON 请求"}));
                }
                let result = match path {
                    "/api/benchmark/start" => self
                        .benchmark
                        .start(&self.engine, || self.benchmark_launch(&data)),
                    "/api/benchmark/stop" => self.benchmark.stop(&data),
                    _ => self.benchmark.card(&self.base, &data),
                };
                return match result {
                    Ok(body) if body["conflict"] == true => send(req, 409, body),
                    Ok(body) => send(req, 200, body),
                    Err(message) => send(req, 409, json!({"error":message})),
                };
            }
            ("GET" | "PUT", "/api/launcher/tailscale" | "/api/launcher/lan") => {
                let port = self.server.server_addr().to_ip().unwrap().port();
                let header = |key: &'static str| {
                    req.headers()
                        .iter()
                        .find(|h| h.field.equiv(key))
                        .map(|h| h.value.as_str())
                        .unwrap_or("")
                };
                let host = header("Host");
                let local = ["127.0.0.1", "localhost"]
                    .iter()
                    .any(|ip| host == format!("{ip}:{port}"))
                    && header("Content-Type").starts_with("application/json");
                if method == "PUT" {
                    if !local || header("Origin") != format!("http://{host}") {
                        return send(req, 403, json!({"error":"请从启动器本机页面调整远程访问"}));
                    }
                    if !data["enabled"].is_boolean() {
                        return send(req, 400, json!({"error":"enabled 必须为布尔值"}));
                    }
                } else {
                    data = json!({});
                }
                if path == "/api/launcher/lan" {
                    return self.lan_settings(req, data["enabled"].as_bool(), port, local);
                }
                data["port"] = json!(port);
                "tailscale"
            }
            ("POST", "/api/shutdown") => {
                if !self.shutdown() {
                    return send(
                        req,
                        409,
                        json!({"error":"引擎仍在运行，请先停止引擎或只关闭窗口"}),
                    );
                }
                return send(req, 200, json!({"shutdown":true}));
            }
            ("PATCH", "/api/ui-state") => "post_ui_state",
            ("PUT", "/api/profiles/layout") => "post_profiles_layout",
            ("PUT" | "PATCH" | "DELETE", resource) => {
                let parts: Vec<_> = resource.split('/').collect();
                match parts.as_slice() {
                    ["", "api", collection, id] if !id.is_empty() => {
                        data["id"] = json!(id);
                        match (*collection, method.as_str()) {
                            ("profiles", "DELETE") => "delete_profile",
                            ("profiles", "PUT") => "post_profiles",
                            ("profiles", "PATCH") => "post_profiles_rename",
                            ("profile-folders", "PATCH" | "DELETE") => {
                                data["action"] = json!(if method == "DELETE" {
                                    "delete"
                                } else if data.get("name").is_some() {
                                    "rename"
                                } else if data["open"].is_boolean() {
                                    "toggle"
                                } else {
                                    return send(
                                        req,
                                        400,
                                        json!({"error":"Expected name or open"}),
                                    );
                                });
                                "post_profile_folders"
                            }
                            _ => return send(req, 404, json!({"error":"Not found"})),
                        }
                    }
                    _ => return send(req, 404, json!({"error":"Not found"})),
                }
            }
            ("POST", "/api/preview") => "preview",
            ("GET", "/api/profiles") => "profiles",
            ("GET", "/api/state") => "get_state",
            ("GET", "/api/ngram") => "get_ngram",
            ("GET", "/api/logs") => "get_logs",
            ("GET", "/api/launch-precheck") => "get_launch_precheck",
            ("GET", "/api/desktop-status") => "get_desktop_status",
            ("GET", "/api/substrate") => "get_substrate",
            ("GET", "/api/telemetry") => "get_telemetry",
            ("GET", "/api/calibrated-profiles") => "get_calibrated_profiles",
            ("GET", "/api/scan-assets") => "get_scan_assets",
            ("POST", "/api/profiles") => "post_profiles",
            ("POST", "/api/profiles/rename") => "post_profiles_rename",
            ("POST", "/api/profile-folders") => {
                if data.get("action").is_none() {
                    data["action"] = json!("create");
                }
                "post_profile_folders"
            }
            ("POST", "/api/profiles/layout") => "post_profiles_layout",
            ("POST", "/api/ui-state") => "post_ui_state",
            ("POST", "/api/ngram") => "post_ngram",
            ("POST", "/api/launch") => "post_launch",
            ("POST", "/api/stop") => "post_stop",
            ("POST", "/api/substrate") => "post_substrate",
            ("POST", "/api/reload-runtime") => "post_reload_runtime",
            ("POST", "/api/apply-strata-config") => "post_apply_strata_config",
            ("POST", "/api/scan-dirs") => "post_scan_dirs",
            ("POST", "/api/pick-folder") => "post_pick_folder",
            ("POST", "/api/launch-desktop") => "post_launch_desktop",
            _ => return send(req, 404, json!({"error":"Not found"})),
        };
        if matches!(
            action,
            "preview" | "post_launch" | "post_profiles" | "post_apply_strata_config"
        ) && data.get("params").is_some_and(|p| !p.is_object())
        {
            return send(req, 400, json!({"error":"params must be an object"}));
        }
        let body = data.to_string();
        let result = self.invoke(action, query, &body);
        match result {
            Ok((code, text)) => reply(req, code, "application/json", text),
            Err(e) => send(req, 500, json!({"error":e.to_string()})),
        }
    }
    fn run(&self) {
        while !self.done.load(Ordering::Acquire) {
            match self.server.recv_timeout(Duration::from_millis(150)) {
                Ok(Some(req)) => self.handle(req),
                Ok(None) => (),
                Err(_) => break,
            }
        }
    }
}
pub fn bind(base: PathBuf, port: u16) -> Result<Launcher> {
    let root = std::env::var_os("STRATA_ROOT")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(std::env::var_os("LOCALAPPDATA").unwrap()).join("Strata"));
    let schema =
        std::fs::read_to_string(base.join("parameters.json")).map_err(|e| e.to_string())?;
    parameters::load(&schema)?;
    for d in ["config", "logs"] {
        std::fs::create_dir_all(base.join(d)).map_err(|e| e.to_string())?
    }
    let server = Server::http(("127.0.0.1", port)).map_err(|e| e.to_string())?;
    Ok(Launcher {
        base,
        root,
        server,
        schema,
        done: AtomicBool::new(false),
        lan: Default::default(),
        engine: Default::default(),
        notify: Default::default(),
        actions: Default::default(),
        benchmark: Default::default(),
    })
}
pub fn serve(app: Launcher) {
    serve_shared(std::sync::Arc::new(app))
}
pub fn serve_shared(app: std::sync::Arc<Launcher>) {
    std::thread::scope(|s| {
        for _ in 0..2 {
            s.spawn(|| app.run_lan());
        }
        for _ in 0..4 {
            s.spawn(|| app.run());
        }
    });
}
fn param(query: &str, k: &str) -> String {
    url::form_urlencoded::parse(query.as_bytes())
        .find(|(key, _)| key == k)
        .map(|(_, v)| v.into_owned())
        .unwrap_or_default()
}
fn tail(path: &Path, n: usize) -> String {
    use std::io::{Seek, SeekFrom};
    let Ok(mut f) = std::fs::File::open(path) else {
        return "暂无运行日志。点击「启动引擎」后这里会显示实时输出。".into();
    };
    let len = f.metadata().map(|m| m.len()).unwrap_or_default();
    let _ = f.seek(SeekFrom::Start(len.saturating_sub(512 * 1024)));
    let mut buf = vec![];
    let _ = f.take(524288).read_to_end(&mut buf);
    let s = String::from_utf8_lossy(&buf);
    let mut lines = s.lines().rev().take(n).collect::<Vec<_>>();
    lines.reverse();
    lines.join("\n")
}
fn ngram(path: &str) -> Value {
    let origin = Path::new(parameters::default_mmap());
    let file = if path.is_empty() {
        origin
    } else {
        Path::new(path)
    };
    let dir = origin.parent().unwrap_or_else(|| Path::new("."));
    let mut res = json!({"path":file,"default_path":origin,"exists":false,"valid_magic":false,"size_bytes":0,"size_mib":0.0,"mtime":null,"magic":"","version":0,"flags":0,"write_seq":0,"total_commits":0,"total_accepts":0,"total_rejects":0,"coverage":{},"tool_versions":read(dir.join("tool_versions_state.json"),json!({})).unwrap_or_default()});
    if let Ok(m) = file.metadata()
        && m.is_file()
    {
        res["exists"] = json!(true);
        res["size_bytes"] = json!(m.len());
        res["size_mib"] = json!((m.len() as f64 / 1048576. * 100.).round() / 100.);
        if let Ok(t) = m.modified() {
            res["mtime"] = json!(
                chrono::DateTime::<chrono::Local>::from(t)
                    .format("%Y-%m-%d %H:%M:%S")
                    .to_string()
            )
        }
        let mut h = [0; 48];
        if std::fs::File::open(file)
            .and_then(|mut f| f.read_exact(&mut h))
            .is_ok()
        {
            res["magic"] = json!(String::from_utf8_lossy(&h[..8]).trim_end_matches('\0'));
            res["version"] = json!(u32::from_le_bytes(h[8..12].try_into().unwrap()));
            res["flags"] = json!(u32::from_le_bytes(h[12..16].try_into().unwrap()));
            res["valid_magic"] = json!(res["magic"] == "STRNGR01" && res["version"] == 1);
            for (k, bytes) in [
                "write_seq",
                "total_commits",
                "total_accepts",
                "total_rejects",
            ]
            .iter()
            .zip(h[16..].chunks_exact(8))
            {
                res[*k] = json!(u64::from_le_bytes(bytes.try_into().unwrap()))
            }
        }
    }
    if let Ok(b) = read(dir.join("benchmark_results.json"), Value::Null) {
        for k in ["fastsh_real_calls", "powershell_real_ops"] {
            if let Some(v) = b.get(k) {
                res["coverage"][k] = v.clone()
            }
            for suite in array(&b["suites"]).iter().filter(|s| s["name"] == k) {
                for a in array(&suite["arms"])
                    .iter()
                    .filter(|a| text(&a["name"]).contains("HybridDualSource"))
                {
                    for t in ["hit_cov_pct", "precision_pct", "net_speedup"] {
                        res["coverage"][k][t] = a[t].clone()
                    }
                }
            }
        }
    }
    res
}
impl Launcher {
    fn invoke(&self, action: &str, q: &str, body: &str) -> Result<(u16, String)> {
        let mut b: Value = serde_json::from_str(body).map_err(|e| e.to_string())?;
        if let Some(id) = b["id"].as_str() {
            b["id"] = json!(percent_encoding::percent_decode_str(id).decode_utf8_lossy())
        }
        match self.dispatch(action, q, &b) {
            Ok((code, v)) => Ok((code, v.to_string())),
            Err(e) => Ok((400, json!({"error":e}).to_string())),
        }
    }
    fn dispatch(&self, action: &str, q: &str, b: &Value) -> Result<(u16, Value)> {
        let dir = self.base.join("config");
        let root = &self.root;
        let logs = |n| tail(&self.base.join("logs/launcher-last.log"), n);
        let value = match action {
            "post_pick_folder" => json!({"path":crate::actions::folder()?}),
            "post_ngram" if b["action"] == "refresh" => {
                let start = std::time::Instant::now();
                let res = crate::actions::refresh_ngram();
                let ok = res.is_ok();
                return Ok((
                    if ok { 200 } else { 500 },
                    json!({"ok":ok,"elapsed_ms":start.elapsed().as_millis(),"output":res.unwrap_or_else(|e|e),"status":ngram("")}),
                ));
            }
            "post_ngram" => ngram(text(&b["path"])),
            "get_telemetry" => crate::telemetry::telemetry(&self.base, root),
            "post_apply_strata_config" => crate::desktop::sync(root, b)?,
            "post_launch_desktop" => {
                crate::desktop::launch(root, b, &mut self.engine.lock().unwrap())?
            }
            "lan_interface" => crate::network::lan()?,
            "tailscale" => {
                return crate::network::serve(b).or_else(|e| Ok((503, json!({"error":e}))));
            }
            "post_reload_runtime" => {
                let st = self.engine.lock().unwrap().status();
                return self.actions.reload(root, &self.base, &st, b);
            }
            "get_substrate" => {
                let args = url::form_urlencoded::parse(q.as_bytes())
                    .map(|(k, v)| (k.into_owned(), json!(v)))
                    .collect::<serde_json::Map<_, _>>();
                self.actions
                    .substrate(&self.base, &Value::Object(args), true)?
            }
            "post_substrate" => self.actions.substrate(&self.base, b, false)?,
            "get_calibrated_profiles" => read(
                std::env::var_os("STRATA_OPT_DIR")
                    .map(PathBuf::from)
                    .unwrap_or_else(|| self.base.join("opt"))
                    .join("v12_calibrated_profiles.json"),
                json!({"profiles":[]}),
            )?,
            "post_launch" => return self.launch(b, engine::Launch::Normal),
            "post_stop" => self.engine.lock().unwrap().stop()?,
            "get_launch_precheck" | "get_desktop_status" => {
                let configured = engine::port(root);
                let port = param(q, "port").parse().unwrap_or(configured);
                let compat = !matches!(
                    param(q, "compat_port").as_str(),
                    "0" | "false" | "off" | "no"
                );
                let pid = self.engine.lock().unwrap().pid();
                let check = process::check(root, configured, port, compat, pid)?;
                if action == "get_desktop_status" {
                    check["desktop"].clone()
                } else {
                    check
                }
            }
            "preview" if b["check_vision"] == true => {
                match crate::runtime::vision(root, &b["params"]) {
                    Ok(reader) => json!({"ready": reader.is_some()}),
                    Err(message) => json!({"ready":false,"message":message}),
                }
            }
            "preview" => json!({"args":parameters::args(b)}),
            "get_ngram" => ngram(&param(q, "path")),
            "get_scan_assets" | "post_scan_dirs" => {
                let d = param(q, "dir");
                let dirs = if d.is_empty() {
                    let _g = config::LOCK.lock().unwrap();
                    assets::dirs(&dir, (action == "post_scan_dirs").then_some(b))?
                } else {
                    vec![d.into()]
                };
                json!({"assets":assets::scan(root,&dirs),"scan_dirs":dirs})
            }
            "get_logs" => {
                json!({"log":logs(180),"network":crate::network::network(),"reload":self.actions.reload_state(),"status":self.engine.lock().unwrap().status()})
            }
            "get_state"
            | "profiles"
            | "post_profiles"
            | "post_profiles_rename"
            | "delete_profile"
            | "post_profiles_layout"
            | "post_profile_folders"
            | "post_ui_state" => {
                let port = engine::port(root);
                let desktop_key = engine::desktop_key();
                let key = &desktop_key;
                let guard = config::LOCK.lock().unwrap();
                if action == "post_ui_state" {
                    return Ok((200, json!({"ui_state":config::ui(&dir,key,Some(b))?})));
                }
                let layout = config::Layout::load(&dir, config::defaults(root, port))?;
                if action != "get_state" {
                    return layout.edit(&dir, action, b, port, key);
                }
                let ui = config::ui(&dir, key, None)?;
                let dirs = assets::dirs(&dir, None)?;
                drop(guard);
                json!({"engines":assets::engines(root),"assets":assets::scan(root,&dirs),"profile_layout":layout.layout(),"profiles":layout.profiles,"ui_state":ui,"default_api_key":key,"strata_desktop_port":port,"compat_share_port":47832,"log":logs(120),"default_lib_dirs":assets::libs(root),"strata_cfg_path":root.join(crate::desktop::DEFAULT),"default_ngram_mmap":parameters::default_mmap(),"ngram":ngram(""),"status":self.engine.lock().unwrap().status(),"network":crate::network::network()})
            }
            _ => return Ok((404, json!({"error":"Not found"}))),
        };
        Ok((200, value))
    }
}
impl Launcher {
    pub fn shutdown(&self) -> bool {
        let mut engine = self.engine.lock().unwrap();
        if engine.pid().is_some() {
            return false;
        }
        self.done.store(true, Ordering::Release);
        true
    }
    pub fn lan_url(&self, port: u16) -> Result<String> {
        let req = crate::process::http(port, "/api/launcher/lan", 2500)
            .set("Content-Type", "application/json");
        let v = req
            .call()
            .map_err(|e| e.to_string())?
            .into_json::<Value>()
            .map_err(|e| e.to_string())?;
        if text(&v["key"]).is_empty() {
            return Err("局域网访问尚未开启".into());
        }
        Ok(format!("{}#lan={}", text(&v["url"]), text(&v["key"])))
    }
    fn benchmark_launch(&self, data: &Value) -> std::result::Result<Selection, &'static str> {
        let mut profile = match data.get("source").and_then(Value::as_str) {
            None if data.get("source").is_none() => return Ok(Selection::Running),
            Some("running") => return Ok(Selection::Running),
            Some("current") => data["profile"].clone(),
            Some("saved") => {
                let _guard = config::LOCK.lock().unwrap();
                let layout = config::Layout::load(
                    &self.base.join("config"),
                    config::defaults(&self.root, engine::port(&self.root)),
                )
                .map_err(|_| "无法读取已保存配置。")?;
                layout
                    .profiles
                    .into_iter()
                    .find(|p| p["id"] == data["profile_id"])
                    .ok_or("该配置已不存在，请刷新后重新选择。")?
            }
            _ => return Err("请选择有效的测速配置。"),
        };
        if !profile["params"].is_object() || text(&profile["exe"]).trim().is_empty() {
            return Err("配置缺少推理引擎，请先在基础设置中选择引擎。");
        }
        crate::runtime::vision(&self.root, &profile["params"])?;
        // Connection settings belong to the launcher, not to a saved model profile.
        profile.as_object_mut().unwrap().remove("api_key");
        profile
            .as_object_mut()
            .unwrap()
            .remove("compat_share_port_enabled");
        let mode = engine::Launch::Benchmark {
            confirmation: text(&data["confirmation_id"]),
        };
        let (code, result) = self
            .launch(&profile, mode)
            .map_err(|_| "启动失败，请检查引擎、模型文件及端口设置。")?;
        if code == 200 {
            let pid = result["pid"].as_u64().ok_or("引擎已退出，无法开始测速。")?;
            return Ok(Selection::Load(pid as u32));
        }
        if result["blocked_port"].is_number() {
            return Ok(Selection::Conflict(
                json!({"conflict":true,"error":format!("端口 {} 已被其他程序占用，请更换端口。未关闭任何进程。",result["blocked_port"])}),
            ));
        }
        if let Some(token) = result["confirmation_id"].as_str() {
            return Ok(Selection::Conflict(json!({
                "conflict":true,"confirmation_id":token,"error":"已有模型或 Strata 服务正在运行。",
                "port":result["port"],"has_desktop_conflict":result["has_desktop_conflict"],
                "engine_count":result["engine_count"]
            })));
        }
        Err("端口仍被占用，请检查后再试。")
    }
    fn launch(&self, b: &Value, mode: engine::Launch<'_>) -> Result<(u16, Value)> {
        let mut engine = self.engine.lock().unwrap();
        if self.done.load(Ordering::Acquire) {
            return Err("服务正在退出".into());
        }
        let res = engine.launch(&self.base, &self.root, b, mode)?;
        drop(engine);
        if res.0 == 200
            && res.1["reused"] != true
            && let Some(pid) = res.1["pid"].as_u64()
        {
            let manager = self.engine.clone();
            let notify = self.notify.get().cloned();
            let port = res.1["port"].as_u64().unwrap() as u16;
            std::thread::spawn(move || {
                use windows_sys::Win32::{Foundation::CloseHandle, System::Threading::*};
                let h = unsafe { OpenProcess(PROCESS_SYNCHRONIZE, 0, pid as u32) };
                if h.is_null() {
                    return;
                }
                if let Some(send) = &notify {
                    send("loading".into());
                    while unsafe { WaitForSingleObject(h, 1500) } == 258 {
                        if process::http(port, "/health", 1200)
                            .call()
                            .ok()
                            .and_then(|r| r.into_json::<Value>().ok())
                            .is_some_and(|v| v["loaded"] == true)
                        {
                            send("ready".into());
                            break;
                        }
                    }
                }
                unsafe {
                    WaitForSingleObject(h, u32::MAX);
                    CloseHandle(h);
                }
                let mut m = manager.lock().unwrap();
                if m.pid().is_none()
                    && let Some(send) = notify
                {
                    send(if m.failed() { "error" } else { "stopped" }.into());
                }
            });
        }
        Ok(res)
    }
    pub fn tray_engine(&self, start: bool) -> Result<String> {
        if !start {
            self.engine.lock().unwrap().stop()?;
            return Ok("stopped".into());
        }
        let dir = self.base.join("config");
        let port = engine::port(&self.root);
        let profile = {
            let _g = config::LOCK.lock().unwrap();
            let ui = config::ui(&dir, &engine::desktop_key(), None)?;
            let layout = config::Layout::load(&dir, config::defaults(&self.root, port))?;
            layout
                .profiles
                .iter()
                .find(|p| p["id"] == ui["last_profile_id"])
                .or_else(|| layout.profiles.first())
                .cloned()
                .ok_or("请先创建配置")?
        };
        let (code, v) = self.launch(&profile, engine::Launch::Normal)?;
        if code != 200 {
            return Err(text(&v["error"]).into());
        }
        Ok(text(&v["phase"]).into())
    }
}

#[test]
fn ngram_header() {
    let file = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
    let mut h = b"STRNGR01".to_vec();
    h.extend(1u32.to_le_bytes());
    h.extend(0u32.to_le_bytes());
    for n in [17u64, 18, 19, 20] {
        h.extend(n.to_le_bytes())
    }
    std::fs::write(&file, h).unwrap();
    let v = ngram(file.to_str().unwrap());
    std::fs::remove_file(file).unwrap();
    assert_eq!(v["valid_magic"], true);
    assert_eq!(v["total_accepts"], 19);
    assert_eq!(v["total_rejects"], 20);
}
