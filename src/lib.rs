mod lan;
mod parameters;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use serde_json::{Value, json};
use std::sync::atomic::{AtomicBool, Ordering};
use std::{io::Read, time::Duration};
use tiny_http::{Header, Request, Response, Server};

const LIMIT: u64 = 4 * 1024 * 1024;
struct Launcher {
    server: Server,
    lan: lan::Slot,
    schema: String,
    html: String,
    adapter: Py<PyAny>,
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
            ("GET", "/" | "/index.html") => return reply(req, 200, "text/html", self.html.clone()),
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
                self.done.store(true, Ordering::Release);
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
    fn invoke(&self, action: &str, query: &str, body: &str) -> PyResult<(u16, String)> {
        Python::attach(|py| {
            self.adapter
                .call1(py, (action, query, body))?
                .extract::<(u16, String)>(py)
        })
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
#[pyfunction]
fn configure(schema: &str) -> PyResult<()> {
    parameters::load(schema).map_err(PyValueError::new_err)
}

#[pyfunction]
fn serve(
    py: Python<'_>,
    port: u16,
    html: String,
    schema: String,
    adapter: Py<PyAny>,
) -> PyResult<()> {
    let server =
        Server::http(("127.0.0.1", port)).map_err(|e| PyValueError::new_err(e.to_string()))?;
    let app = Launcher {
        server,
        html,
        schema,
        adapter,
        done: AtomicBool::new(false),
        lan: Default::default(),
    };
    py.detach(|| {
        std::thread::scope(|s| {
            for _ in 0..3 {
                s.spawn(|| app.run_lan());
            }
            for _ in 0..6 {
                s.spawn(|| app.run());
            }
        })
    });
    Ok(())
}

#[pymodule]
fn launcher_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(configure, m)?)?;
    m.add_function(wrap_pyfunction!(serve, m)?)?;
    m.add_function(wrap_pyfunction!(parameters::cli_args, m)?)?;
    Ok(())
}
