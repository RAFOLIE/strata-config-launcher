use crate::{
    config::{self, Result, array, read, text},
    forward::Forward,
    parameters, process, runtime,
};
use serde_json::{Value as V, json};
use std::{
    fs::File,
    io::Write,
    os::windows::process::CommandExt,
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    thread,
    time::{Duration, Instant},
};
pub const HIDDEN: u32 = 0x08000000;
pub fn port(root: &Path) -> u16 {
    let prefs = read(root.join("shell-prefs.json"), V::Null).unwrap_or_default();
    prefs["port"]
        .as_u64()
        .filter(|n| (1024..=65535).contains(n))
        .map(|n| n as u16)
        .or_else(|| std::env::var("STRATA_HOST_PORT").ok()?.parse().ok())
        .unwrap_or(47831)
}
pub fn desktop_key() -> String {
    let file =
        PathBuf::from(std::env::var_os("USERPROFILE").unwrap()).join(r".strata\data\state.json");
    text(&read(file, V::Null).unwrap_or_default()["serving"]["apiKey"]).into()
}
pub fn control_python() -> PathBuf {
    [
        runtime::desktop().with_file_name(r"control\python\python.exe"),
        PathBuf::from(std::env::var_os("LOCALAPPDATA").unwrap_or_default())
            .join(r"Strata\components\control\python\python.exe"),
    ]
    .into_iter()
    .find(|p| p.is_file())
    .unwrap_or_else(|| "python.exe".into())
}
#[derive(Default)]
pub struct Engine {
    pub(crate) benchmark_model: crate::benchmark::Model,
    active_config: Option<(V, bool)>,
    pending_switch: Option<PendingSwitch>,
    child: Option<Child>,
    info: V,
    forward: Option<Forward>,
    name: String,
}

// A confirmation only applies to the same launch settings and processes.
// Never return the runtime config, environment or desktop instance details to the dialog.
struct PendingSwitch {
    token: String,
    issued: Instant,
    config: V,
    owners: V,
}

pub enum Launch<'a> {
    Normal,
    Benchmark { confirmation: &'a str },
}

impl Engine {
    pub fn pid(&mut self) -> Option<u32> {
        let c = self.child.as_mut()?;
        if let Ok(Some(exit)) = c.try_wait() {
            self.child = None;
            self.active_config = None;
            self.forward = None;
            self.info["exit_code"] = json!(exit.code());
            self.info["compat_port"] = V::Null;
            return None;
        }
        Some(c.id())
    }
    pub fn status(&mut self) -> V {
        let pid = self.pid();
        let mut v = if self.info.is_object() {
            self.info.clone()
        } else {
            json!({"port":null,"compat_port":null,"profile_id":null,"profile_name":null,"api_key":"","command":""})
        };
        let health = pid.and_then(|_| {
            process::http(v["port"].as_u64()? as u16, "/health", 1200)
                .call()
                .ok()?
                .into_json::<V>()
                .ok()
        });
        let ready = health.as_ref().is_some_and(|h| h["loaded"] == true);
        v["running"] = json!(pid.is_some());
        v["pid"] = json!(pid);
        v["api_reachable"] = json!(health.is_some());
        v["api_ready"] = json!(ready);
        v["health"] = json!(health);
        v["phase"] = json!(if pid.is_none() {
            "stopped"
        } else if ready {
            "ready"
        } else {
            "loading"
        });
        v
    }
    pub fn failed(&self) -> bool {
        self.info["port"].is_number() && self.info["exit_code"].as_i64().is_some_and(|c| c != 0)
    }
    pub fn stop(&mut self) -> Result<V> {
        let Some(pid) = self.pid() else {
            return Ok(json!({"stopped":false}));
        };
        process::stop_tree(pid, &self.name)?;
        if self.pid().is_some() {
            return Err("未能停止当前引擎".into());
        }
        self.info["port"] = V::Null;
        Ok(json!({"stopped":true,"pid":pid}))
    }
    pub fn launch(
        &mut self,
        base: &Path,
        root: &Path,
        b: &V,
        mode: Launch<'_>,
    ) -> Result<(u16, V)> {
        let configured = port(root);
        let port = match b.get("port") {
            None | Some(V::Null) => configured,
            Some(v) => v
                .as_u64()
                .and_then(|n| u16::try_from(n).ok())
                .or_else(|| text(v).parse().ok())
                .filter(|n| *n > 0)
                .ok_or("端口号无效")?,
        };
        let dir = base.join("config");
        let default_key = desktop_key();
        let ui = config::ui(&dir, &default_key, None)?;
        let key = text(b.get("api_key").unwrap_or(&ui["api_key"]));
        let compat = b
            .get("compat_share_port_enabled")
            .unwrap_or(&ui["compat_share_port_enabled"])
            == true;
        let managed = self.pid();
        let pre = process::check(root, configured, port, compat, managed)?;
        let conflict = |pre: V| {
            Ok((
                409,
                json!({"conflict":true,"error":"引擎或端口正在使用，请检查占用进程","precheck":pre}),
            ))
        };
        if matches!(mode, Launch::Normal) && pre["has_conflict"] == true && b["force_close"] != true
        {
            return conflict(pre);
        }
        let cfg = runtime::standalone(root, base, b, port, key)?;
        if let Launch::Benchmark { confirmation } = mode {
            if let Some(pid) = managed
                && self
                    .active_config
                    .as_ref()
                    .is_some_and(|(old, share)| old == &cfg && *share == compat)
            {
                return Ok((200, json!({"pid":pid,"reused":true})));
            }
            // Catch missing local weights before interrupting a running model.
            for name in ["pack", "native", "native_dense_gguf", "ple_gguf"] {
                let path = Path::new(text(&b["params"][name]));
                if path.is_absolute() && !path.exists() {
                    return Err("模型文件或目录不存在".into());
                }
            }
            let d = &pre["desktop"];
            for entry in array(&pre["port_conflicts"]) {
                let owners = array(&entry["owners"]);
                if owners.is_empty()
                    || owners.iter().any(|owner| {
                        !["engine_pids", "desktop_pids", "desktop_host_pids"]
                            .iter()
                            .any(|group| array(&d[*group]).contains(&owner["pid"]))
                    })
                {
                    return Ok((409, json!({"blocked_port":entry["port"]})));
                }
            }
            if pre["has_conflict"] == true {
                let owners = json!({
                    "managed":managed, "compat":compat, "profile":b["id"],
                    "engines":pre["engines"], "ports":pre["port_conflicts"],
                    "desktop":d["desktop_pids"], "hosts":d["desktop_host_pids"],
                    "instances":array(&d["loaded_instances"]).iter().map(|v|&v["id"]).collect::<Vec<_>>()
                });
                let approved = self.pending_switch.take().is_some_and(|pending| {
                    pending.token == confirmation
                        && pending.issued.elapsed() < Duration::from_secs(90)
                        && pending.config == cfg
                        && pending.owners == owners
                });
                if !approved {
                    let token = uuid::Uuid::new_v4().to_string();
                    let prompt = json!({"confirmation_id":token, "port":port,
                        "has_desktop_conflict":pre["has_desktop_conflict"],
                        "engine_count":array(&pre["engines"]).len()});
                    self.pending_switch = Some(PendingSwitch {
                        token,
                        issued: Instant::now(),
                        config: cfg,
                        owners,
                    });
                    return Ok((409, prompt));
                }
            }
        }
        self.pending_switch = None;
        if pre["has_conflict"] == true {
            process::cleanup(&pre, self)?;
            let again = process::check(root, configured, port, compat, self.pid())?;
            if again["has_conflict"] == true {
                return conflict(again);
            }
        }
        let vars = runtime::env(b);
        let runtime_path = base.join("logs/standalone-runtime.json");
        config::write(&runtime_path, &cfg)?;
        let mut cmd = Command::new(control_python());
        cmd.current_dir(text(&cfg["cwd"]))
            .creation_flags(HIDDEN)
            .stdin(Stdio::null());
        cmd.args(["-u", "-m", "serve.server", "--engine", "strata", "--config"])
            .arg(&runtime_path)
            .args([
                "--host",
                "0.0.0.0",
                "--port",
                &port.to_string(),
                "--api-key",
                text(&cfg["api_key"]),
            ]);
        let mut paths = array(&cfg["lib_dirs"])
            .iter()
            .map(|d| PathBuf::from(text(d)))
            .collect::<Vec<_>>();
        paths.extend(std::env::split_paths(
            &std::env::var_os("PATH").unwrap_or_default(),
        ));
        cmd.env(
            "PATH",
            std::env::join_paths(paths).map_err(|e| e.to_string())?,
        )
        .env("PYTHONUNBUFFERED", "1")
        .env("PYTHONIOENCODING", "utf-8");
        for (k, v) in vars.as_object().unwrap() {
            cmd.env(k, v.as_str().unwrap());
        }
        if b["params"]["ngram_enabled"] == true && parameters::supports(text(&cfg["exe"])) {
            let path = text(&b["params"]["ngram_mmap"]);
            cmd.env(
                "STRATA_NGRAM_MMAP",
                if path.is_empty() {
                    parameters::default_mmap()
                } else {
                    path
                },
            )
            .env(
                "STRATA_NGRAM_UPDATE",
                if b["params"]["ngram_update"] == false {
                    "off"
                } else {
                    "on"
                },
            );
        } else {
            cmd.env_remove("STRATA_NGRAM_MMAP")
                .env_remove("STRATA_NGRAM_UPDATE");
        }
        let mut file =
            File::create(base.join("logs/launcher-last.log")).map_err(|e| e.to_string())?;
        let now = chrono::Local::now().format("%Y-%m-%d %H:%M:%S").to_string();
        let label = if matches!(mode, Launch::Normal) {
            text(&cfg["exe"])
        } else {
            "Benchmark"
        };
        writeln!(file, "[Strata {now}] {label} · API 0.0.0.0:{port}").map_err(|e| e.to_string())?;
        cmd.stdout(file.try_clone().map_err(|e| e.to_string())?)
            .stderr(file);
        self.name = control_python()
            .file_name()
            .unwrap()
            .to_string_lossy()
            .to_lowercase();
        let command = std::iter::once(cmd.get_program())
            .chain(cmd.get_args().take(cmd.get_args().len() - 1))
            .map(|a| format!("{a:?}"))
            .collect::<Vec<_>>()
            .join(" ");
        if matches!(mode, Launch::Normal) {
            let _lock = config::LOCK.lock().unwrap();
            config::ui(
                &dir,
                &default_key,
                Some(&json!({"api_key":key,"compat_share_port_enabled":compat})),
            )?;
        }
        let child = cmd
            .spawn()
            .map_err(|e| format!("启动 Strata Control 失败: {e}"))?;
        self.child = Some(child);
        self.benchmark_model = crate::benchmark::Model::from_launch(&cfg, b);
        self.active_config = Some((cfg, compat));
        self.info = json!({"profile_id":b["id"],"profile_name":b["name"],"started_at":now,"command":format!("{command} ********"),"port":port,"api_key":key,"compat_port":null,"compat_error":null});
        if compat && port != 47832 {
            match Forward::new(47832, port) {
                Ok(f) => {
                    self.forward = Some(f);
                    self.info["compat_port"] = json!(47832);
                }
                Err(e) => self.info["compat_error"] = json!(e.to_string()),
            }
        }
        thread::sleep(Duration::from_millis(450));
        if self.pid().is_none() {
            return Err(format!(
                "服务启动后退出 ({})，请查看日志",
                self.info["exit_code"]
            ));
        }
        Ok((200, self.status()))
    }
}
