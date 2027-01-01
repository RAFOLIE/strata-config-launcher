use crate::{
    assets,
    config::{self, Result, array, read, text},
    engine, process, runtime,
};
use serde_json::{Value as V, json};
use std::{
    fs,
    path::{Path, PathBuf},
    thread,
    time::{Duration, Instant},
};
pub const DEFAULT: &str = r"install\strata-qwen4-35b-a3b-ud-q8_k_xl.json";
fn model_id(file: &Path) -> &str {
    file.file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .trim_start_matches("strata-")
}
fn resolve(root: &Path, p: &V) -> PathBuf {
    let files = assets::paths(&root.join("install"), false)
        .into_iter()
        .filter(|f| {
            f.is_file()
                && f.extension().is_some_and(|s| s == "json")
                && f.file_name()
                    .is_some_and(|s| s.to_string_lossy().starts_with("strata-"))
        })
        .collect::<Vec<_>>();
    if let Some(pack) = Path::new(text(&p["params"]["pack"])).file_name()
        && let Some(f) = files
            .iter()
            .find(|f| model_id(f).eq_ignore_ascii_case(&pack.to_string_lossy()))
    {
        return f.clone();
    }
    if let Some(native) = Path::new(text(&p["params"]["native"])).file_name() {
        for f in files {
            let cfg = read(&f, V::Null).unwrap_or_default();
            if array(&cfg["args"]).windows(2).any(|w| {
                w[0] == "--native"
                    && Path::new(text(&w[1]))
                        .file_name()
                        .is_some_and(|n| n.eq_ignore_ascii_case(native))
            }) {
                return f;
            }
        }
    }
    root.join(DEFAULT)
}
pub fn sync(root: &Path, p: &V) -> Result<V> {
    let _g = config::LOCK.lock().unwrap();
    let file = resolve(root, p);
    let mut cfg = read(&file, V::Null)?;
    if !cfg.is_object() {
        return Err(format!("无法读取配置 {}", file.display()));
    }
    let exe = text(&p["exe"]);
    let official = exe == "component:strata-q4-lite" || p["id"] == "official-0184";
    cfg["exe"] = json!(if official {
        "component:strata-q4-lite"
    } else {
        exe
    });
    let mut dirs = vec![];
    if !official {
        dirs = array(&p["lib_dirs"])
            .iter()
            .map(text)
            .filter(|s| !s.is_empty())
            .map(PathBuf::from)
            .collect();
        if dirs.is_empty()
            && let Some(parent) = Path::new(exe).parent()
        {
            dirs.push(parent.to_owned())
        }
        runtime::complete_libs(root, &mut dirs);
    }
    cfg["lib_dirs"] = json!(dirs);
    let (args, user, mtp) = runtime::split_args(p);
    cfg["args"] = json!(args);
    cfg["user_args"] = json!(user);
    if official {
        cfg["args_written"] = cfg["args"].clone()
    } else {
        cfg.as_object_mut().unwrap().remove("args_written");
    }
    let params = &p["params"];
    if !mtp.is_empty() {
        cfg["qwen4_mtp"] = json!(mtp);
        cfg["qwen4_mtp_mode"] = json!("on");
        cfg["mtp"] = json!(true)
    }
    if params["mtp_enabled"] != true {
        cfg["qwen4_mtp_mode"] = json!("off");
        cfg["mtp"] = json!(false)
    } else if let Some(n) = params["spec"]
        .as_u64()
        .or_else(|| text(&params["spec"]).parse().ok())
    {
        cfg["qwen4_mtp_spec"] = json!(n)
    }
    let pack = text(&params["pack"]);
    let tok = Path::new(pack).join("tokenizer");
    if !pack.is_empty() && tok.is_dir() {
        cfg["tokenizer"] = json!(tok)
    }
    // Strata Control applies this preference after reading the launch arguments.
    if let Some(enabled) = params["vision"].as_bool() {
        cfg["ui_vision_enabled"] = json!(enabled);
    }
    if let Some(mut reader) = runtime::vision(root, params)? {
        if cfg["vision"].is_object() {
            for key in ["exe", "mmproj", "model"] {
                cfg["vision"][key] = reader[key].take();
            }
        } else {
            cfg["vision"] = reader;
        }
    }
    let configured = engine::port(root) as u64;
    let reserved = [
        0,
        configured,
        configured + 1,
        std::env::var("STRATA_HOST_PORT")
            .ok()
            .and_then(|s| s.parse().ok())
            .unwrap_or(47831),
        47832,
    ];
    let req = p["port"]
        .as_u64()
        .or_else(|| text(&p["port"]).parse().ok())
        .unwrap_or_default();
    let old = cfg["port"].as_u64().unwrap_or(8080);
    cfg["port"] = json!(if !reserved.contains(&req) {
        req
    } else if reserved.contains(&old) {
        8080
    } else {
        old
    });
    let env = runtime::env(p);
    if env == json!({}) {
        cfg.as_object_mut().unwrap().remove("env");
    } else {
        cfg["env"] = env
    }
    let ctrl = root.join("components/control");
    let a = read(ctrl.join("active.json"), V::Null).unwrap_or_default();
    let active = ctrl.join(if text(&a["folder"]).is_empty() {
        text(&a["version"])
    } else {
        text(&a["folder"])
    });
    if active != ctrl && active.is_dir() {
        cfg["cwd"] = json!(active)
    } else if !Path::new(text(&cfg["cwd"])).is_dir()
        && runtime::desktop().with_file_name("control").is_dir()
    {
        cfg["cwd"] = json!(runtime::desktop().with_file_name("control"))
    }
    if text(&cfg["undeclared_tool_calls"]).is_empty() {
        cfg["undeclared_tool_calls"] = json!("call")
    }
    let backup = file.with_extension("json.launcher.bak");
    fs::copy(&file, &backup).map_err(|e| e.to_string())?;
    config::write(&file, &cfg)?;
    Ok(json!({"updated":file,"backup":backup,"model_id":model_id(&file)}))
}
fn post(port: u16, path: &str, b: V) -> Result<V> {
    let r = ureq::AgentBuilder::new()
        .redirects(0)
        .timeout(Duration::from_secs(60))
        .build()
        .post(&format!("http://127.0.0.1:{port}/api/native/{path}"))
        .send_json(b)
        .map_err(|e| e.to_string())?;
    let s = r.into_string().map_err(|e| e.to_string())?;
    if s.is_empty() {
        Ok(json!({}))
    } else {
        serde_json::from_str(&s).map_err(|e| e.to_string())
    }
}
fn load(port: u16, sync: &V) -> Result<V> {
    post(
        port,
        "operations",
        json!({"kind":"load","args":{"model":sync["model_id"]}}),
    )
}
fn stop_old(check: &V, restart: bool) -> Vec<u32> {
    let mut stopped = vec![];
    let Ok(map) = process::snapshot() else {
        return stopped;
    };
    for group in ["engine_pids", "desktop_host_pids", "desktop_pids"] {
        if !restart && group != "engine_pids" {
            continue;
        }
        for id in array(&check["desktop"][group])
            .iter()
            .filter_map(V::as_u64)
            .map(|p| p as u32)
        {
            if let Some((name, _)) = map.get(&id)
                && matches!(
                    name.as_str(),
                    "strata.exe"
                        | "strata-host.exe"
                        | "strata-vision.exe"
                        | "strata-desktop.exe"
                        | "node.exe"
                )
                && process::stop_tree(id, name).is_ok()
            {
                stopped.push(id)
            }
        }
    }
    stopped
}
pub fn launch(root: &Path, p: &V, manager: &mut engine::Engine) -> Result<V> {
    let configured = engine::port(root);
    let status = || process::check(root, configured, configured, false, None);
    let check = status()?;
    let hot = p["hotswap"] == true;
    let stop = p["stop_engine_only"] == true;
    let restart = p["restart"] == true;
    let needs_sync = hot || p["sync"] == true || (stop && p["sync"] != false);
    if needs_sync && !resolve(root, p).is_file() {
        return Err("未找到桌面版安装配置".into());
    }
    let link = PathBuf::from(std::env::var_os("USERPROFILE").unwrap()).join("Desktop/Strata.lnk");
    let target = if link.is_file() {
        link
    } else {
        runtime::desktop()
    };
    if !hot && !stop && !target.is_file() {
        return Err("未找到 Strata 桌面版入口".into());
    }
    let host = check["desktop"]["host_port"].as_u64().map(|n| n as u16);
    if hot && host.is_none() {
        return Err("未连接到 Strata 桌面版控制接口".into());
    }
    if needs_sync {
        runtime::vision(root, &p["params"])?;
    }
    manager.stop()?;
    if hot {
        let port = host.unwrap();
        let native = process::http(port, "/api/native?refresh=1", 8000)
            .call()
            .map_err(|e| e.to_string())?
            .into_json::<V>()
            .map_err(|e| e.to_string())?;
        let enc = |v: &V| {
            percent_encoding::utf8_percent_encode(text(v), percent_encoding::NON_ALPHANUMERIC)
                .to_string()
        };
        if let Some(id) = native["operation"]["id"].as_str() {
            let _ = post(
                port,
                &format!("operations/{}/cancel", enc(&json!(id))),
                json!({}),
            );
        }
        let mut unloaded = vec![];
        for inst in array(&native["instances"]) {
            if !text(&inst["id"]).is_empty() {
                post(
                    port,
                    &format!("instances/{}/unload", enc(&inst["id"])),
                    json!({}),
                )?;
                unloaded.push(inst)
            }
        }
        let deadline =
            Instant::now() + Duration::from_secs(if unloaded.is_empty() { 2 } else { 12 });
        while Instant::now() < deadline && !array(&status()?["engines"]).is_empty() {
            thread::sleep(Duration::from_millis(400));
        }
        let killed = stop_old(&status()?, false);
        let res = sync(root, p)?;
        let _ = process::http(port, "/api/native?refresh=1", 8000).call();
        let job = load(port, &res)?;
        return Ok(
            json!({"launched":true,"hotswapped":true,"desktop_kept_alive":true,"restarted":false,"auto_loaded":true,"host_port":port,"unloaded":unloaded,"killed_stray_engine_pids":killed,"model_id":res["model_id"],"synced":true,"sync_result":res,"job":job}),
        );
    }
    let res = if needs_sync { sync(root, p)? } else { V::Null };
    let stopped = stop_old(&check, restart && !stop);
    if stop {
        return Ok(
            json!({"launched":false,"hotswapped":false,"desktop_kept_alive":true,"stopped_engine_only":true,"stopped_pids":stopped,"synced":needs_sync,"sync_result":res,"model_id":res["model_id"]}),
        );
    }
    let wide = target
        .as_os_str()
        .to_string_lossy()
        .encode_utf16()
        .chain([0])
        .collect::<Vec<_>>();
    let rc = unsafe {
        windows_sys::Win32::UI::Shell::ShellExecuteW(
            std::ptr::null_mut(),
            std::ptr::null(),
            wide.as_ptr(),
            std::ptr::null(),
            std::ptr::null(),
            1,
        )
    };
    if rc as isize <= 32 {
        return Err("启动桌面版失败".into());
    }
    let mut auto = V::Null;
    if needs_sync && p["auto_load"] != false {
        let end = Instant::now() + Duration::from_secs(35);
        while Instant::now() < end {
            if let Some(port) = status()?["desktop"]["host_port"].as_u64()
                && let Ok(job) = load(port as u16, &res)
            {
                auto = json!({"host_port":port,"job":job});
                break;
            }
            thread::sleep(Duration::from_secs(1))
        }
    }
    Ok(
        json!({"launched":true,"hotswapped":false,"target":target,"synced":needs_sync,"sync_result":res,"restarted":restart,"stopped_pids":stopped,"auto_loaded":!auto.is_null(),"auto_load_result":auto,"model_id":res["model_id"]}),
    )
}
