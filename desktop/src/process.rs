use crate::config::{Result, read};
use serde_json::{Value as V, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    path::Path,
    time::Duration,
};
use windows_sys::Win32::{
    Foundation::*,
    NetworkManagement::IpHelper::*,
    System::{Diagnostics::ToolHelp::*, Threading::*},
};
type Processes = BTreeMap<u32, (String, u32)>;
pub fn snapshot() -> Result<Processes> {
    let mut map = BTreeMap::new();
    unsafe {
        let h = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
        if h == INVALID_HANDLE_VALUE {
            return Err(std::io::Error::last_os_error().to_string());
        }
        let mut entry = PROCESSENTRY32W::default();
        entry.dwSize = size_of::<PROCESSENTRY32W>() as u32;
        let mut ok = Process32FirstW(h, &mut entry);
        while ok != 0 {
            let len = entry
                .szExeFile
                .iter()
                .position(|x| *x == 0)
                .unwrap_or(entry.szExeFile.len());
            map.insert(
                entry.th32ProcessID,
                (
                    String::from_utf16_lossy(&entry.szExeFile[..len]).to_lowercase(),
                    entry.th32ParentProcessID,
                ),
            );
            ok = Process32NextW(h, &mut entry);
        }
        CloseHandle(h);
    }
    Ok(map)
}
fn listeners() -> Result<BTreeMap<u16, BTreeSet<u32>>> {
    let mut ports = BTreeMap::new();
    let mut bytes = 4096;
    loop {
        let mut buf = vec![0u32; (bytes as usize).div_ceil(4)];
        let status = unsafe {
            GetExtendedTcpTable(
                buf.as_mut_ptr().cast(),
                &mut bytes,
                0,
                2,
                TCP_TABLE_OWNER_PID_LISTENER,
                0,
            )
        };
        if status == ERROR_INSUFFICIENT_BUFFER {
            continue;
        }
        if status != 0 {
            return Err(std::io::Error::from_raw_os_error(status as i32).to_string());
        }
        // Windows MIB_TCPTABLE_OWNER_PID stores six DWORDs per IPv4 row.
        for row in buf[1..].chunks_exact(6).take(buf[0] as usize) {
            ports
                .entry(u16::from_be(row[2] as u16))
                .or_insert_with(BTreeSet::new)
                .insert(row[5]);
        }
        return Ok(ports);
    }
}
fn tree(map: &Processes, roots: &BTreeSet<u32>) -> BTreeSet<u32> {
    let mut ids = roots.clone();
    loop {
        let n = ids.len();
        for (&pid, (name, parent)) in map {
            if ids.contains(parent) && name != "strata-substrate.exe" && pid != std::process::id() {
                ids.insert(pid);
            }
        }
        if ids.len() == n {
            return ids;
        }
    }
}
pub fn stop_tree(pid: u32, expected: &str) -> Result<()> {
    let map = snapshot()?;
    if map.get(&pid).map(|p| p.0.as_str()) != Some(expected)
        || expected == "strata-substrate.exe"
        || pid == std::process::id()
    {
        return Err("进程已变化，取消停止".into());
    }
    let ids = tree(&map, &BTreeSet::from([pid]));
    for id in std::iter::once(pid).chain(ids.into_iter().filter(|p| *p != pid)) {
        unsafe {
            let h = OpenProcess(
                PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SYNCHRONIZE,
                0,
                id,
            );
            if h.is_null() {
                continue;
            }
            let mut name = [0u16; 1024];
            let mut n = name.len() as u32;
            if QueryFullProcessImageNameW(h, 0, name.as_mut_ptr(), &mut n) != 0 {
                let path = String::from_utf16_lossy(&name[..n as usize]);
                if Path::new(&path)
                    .file_name()
                    .is_some_and(|s| s.eq_ignore_ascii_case(std::ffi::OsStr::new(&map[&id].0)))
                {
                    TerminateProcess(h, 1);
                    WaitForSingleObject(h, 1500);
                }
            }
            CloseHandle(h);
        }
    }
    Ok(())
}
pub fn http(port: u16, path: &str, timeout: u64) -> ureq::Request {
    ureq::AgentBuilder::new()
        .redirects(0)
        .timeout(Duration::from_millis(timeout))
        .build()
        .get(&format!("http://127.0.0.1:{port}{path}"))
}
pub fn check(
    root: &Path,
    configured: u16,
    port: u16,
    compat: bool,
    managed: Option<u32>,
) -> Result<V> {
    let map = snapshot()?;
    let ports = listeners()?;
    // Integration tests use real Windows port ownership but a private process inventory.
    #[cfg(test)]
    let map = if std::env::var_os("STRATA_TEST_SERVER").is_some() {
        let ids = tree(&map, &BTreeSet::from([std::process::id()]));
        map.into_iter()
            .filter(|(pid, _)| ids.contains(pid))
            .collect::<Processes>()
    } else {
        map
    };
    let mut dp = BTreeSet::new();
    let mut hp = BTreeSet::new();
    let mut ep = BTreeSet::new();
    if let Some(id) = managed {
        ep.insert(id);
    }
    for (&pid, (name, _)) in &map {
        match name.as_str() {
            "strata-desktop.exe" => {
                dp.insert(pid);
            }
            "strata.exe" | "strata-host.exe" | "strata-vision.exe" => {
                ep.insert(pid);
            }
            _ => {}
        }
    }
    for dir in ["runtime", "procs"] {
        for file in crate::assets::paths(&root.join(dir), false) {
            if file.extension().is_none_or(|s| s != "json") {
                continue;
            }
            let Ok(v) = read(file, V::Null) else { continue };
            let h = v["host_pid"].as_u64().unwrap_or_default() as u32;
            if map.get(&h).is_some_and(|p| p.0 == "node.exe") {
                hp.insert(h);
            }
            for v in [&v["pid"], &v["parent"]["pid"]] {
                let pid = v.as_u64().unwrap_or_default() as u32;
                if map
                    .get(&pid)
                    .is_some_and(|p| p.0 == "python.exe" || p.0 == "pythonw.exe")
                {
                    ep.insert(pid);
                }
            }
        }
    }
    for id in tree(&map, &dp) {
        if map[&id].0 == "node.exe" {
            hp.insert(id);
        }
    }
    let mut candidates = vec![configured];
    for (&p, owners) in &ports {
        if !hp.is_disjoint(owners) {
            candidates.push(p)
        }
    }
    for file in ["shell-prefs.json", "shell-fallback-port.json"] {
        let v = read(root.join(file), V::Null).unwrap_or_default();
        for k in ["port", "wanted"] {
            if let Some(p) = v[k].as_u64() {
                candidates.push(p as u16)
            }
        }
    }
    candidates.extend([47831, 8791]);
    let mut host = None;
    let mut instances = json!([]);
    let mut seen = BTreeSet::new();
    for p in candidates {
        if !seen.insert(p) || !ports.contains_key(&p) {
            continue;
        }
        if let Ok(r) = http(p, "/api/native", 900).call()
            && let Ok(data) = r.into_json::<V>()
            && data["instances"].is_array()
        {
            host = Some(p);
            instances = data["instances"].clone();
            for &id in &ports[&p] {
                if map.get(&id).is_some_and(|v| v.0 == "node.exe") {
                    hp.insert(id);
                }
            }
            break;
        }
    }
    for id in tree(&map, &hp) {
        if map[&id].0.starts_with("python") {
            ep.insert(id);
        }
    }
    let desktop = host.is_some() || !dp.is_empty() || !hp.is_empty();
    let info =
        |id: &u32| json!({"pid":id,"name":map.get(id).map(|p|&p.0),"ppid":map.get(id).map(|p|p.1)});
    let engines = ep.iter().map(info).collect::<Vec<_>>();
    let mut items = vec![];
    let mut conflicts = vec![];
    if desktop {
        items.push(json!({"kind":"desktop","title":"Strata 桌面版正在运行","detail":format!("桌面进程 {dp:?}，控制进程 {hp:?}")}))
    }
    if !ep.is_empty() {
        items.push(json!({"kind":"engine","title":"后台 Strata 推理引擎进程正在运行","detail":format!("PID {ep:?}")}))
    }
    let share = (compat && port != 47832).then_some(47832);
    for p in std::iter::once(port).chain(share) {
        let owners = ports
            .get(&p)
            .into_iter()
            .flatten()
            .filter(|&&pid| pid != std::process::id())
            .map(info)
            .collect::<Vec<_>>();
        if owners.is_empty() && (!ports.contains_key(&p) || (managed.is_some() && Some(p) == share))
        {
            continue;
        }
        let detail = owners
            .iter()
            .map(|o| {
                format!(
                    "{} (PID {})",
                    o["name"].as_str().unwrap_or("未知进程"),
                    o["pid"]
                )
            })
            .collect::<Vec<_>>()
            .join(", ");
        items.push(json!({"kind":if p==port{"port"}else{"compat_port"},"title":format!("端口 {p} 已被占用"),"detail":detail}));
        conflicts.push(json!({"port":p,"is_compat":p!=port,"owners":owners}));
    }
    Ok(
        json!({"has_conflict":!items.is_empty(),"has_desktop_conflict":desktop,"items":items,"port":port,"compat_port":share,"engines":engines,"port_conflicts":conflicts,
 "desktop":{"running":desktop||!ep.is_empty(),"desktop_pids":dp,"desktop_host_pids":hp,"engine_pids":ep,"host_api_ready":host.is_some(),"host_port":host,"host_api_url":host.map(|p|format!("http://127.0.0.1:{p}")),"configured_port":configured,"loaded_instances":instances}}),
    )
}

pub fn cleanup(pre: &V, engine: &mut crate::engine::Engine) -> Result<()> {
    let d = &pre["desktop"];
    let map = snapshot()?;
    let mut targets = BTreeSet::new();
    for group in ["desktop_pids", "desktop_host_pids", "engine_pids"] {
        for pid in crate::config::array(&d[group]).iter().filter_map(V::as_u64) {
            let id = pid as u32;
            if let Some((name, _)) = map.get(&id)
                && matches!(
                    name.as_str(),
                    "strata-desktop.exe"
                        | "strata.exe"
                        | "strata-host.exe"
                        | "strata-vision.exe"
                        | "node.exe"
                )
            {
                targets.insert(id);
            }
        }
    }
    let managed = engine.pid();
    for port in crate::config::array(&pre["port_conflicts"]) {
        for o in crate::config::array(&port["owners"]) {
            let id = o["pid"].as_u64().unwrap_or_default() as u32;
            if Some(id) != managed && !targets.contains(&id) {
                return Err(format!(
                    "端口 {} 由其他程序占用，未停止该进程",
                    port["port"]
                ));
            }
        }
    }
    engine.stop()?;
    if let Some(p) = d["host_port"].as_u64()
        && crate::config::array(&d["desktop_host_pids"])
            .iter()
            .any(|v| v.is_number())
    {
        for inst in crate::config::array(&d["loaded_instances"]) {
            if let Some(id) = inst["id"].as_str() {
                let id =
                    percent_encoding::utf8_percent_encode(id, percent_encoding::NON_ALPHANUMERIC);
                let _ = ureq::AgentBuilder::new()
                    .redirects(0)
                    .timeout(Duration::from_secs(15))
                    .build()
                    .post(&format!(
                        "http://127.0.0.1:{p}/api/native/instances/{id}/unload"
                    ))
                    .send_json(json!({}));
            }
        }
    }
    for id in targets {
        if Some(id) != managed {
            let _ = stop_tree(id, &map[&id].0);
        }
    }
    Ok(())
}
