use crate::config::{Result, array, read, text, write};
use regex::Regex;
use serde_json::{Value as V, json};
use std::{
    collections::HashSet,
    fs,
    path::{Path, PathBuf},
};
pub const SHAPES: &str = r"components\shapes\q4_lite\engine";
fn key(path: &Path) -> String {
    path.to_string_lossy().to_lowercase()
}
fn name(path: &Path) -> String {
    path.file_name()
        .unwrap_or_default()
        .to_string_lossy()
        .into_owned()
}
pub fn paths(root: &Path, recursive: bool) -> Vec<PathBuf> {
    let mut out = vec![];
    for entry in fs::read_dir(root).into_iter().flatten().flatten() {
        let path = entry.path();
        if recursive && entry.file_type().is_ok_and(|t| t.is_dir()) && !path.is_symlink() {
            out.extend(paths(&path, true))
        }
        out.push(path);
    }
    out.sort_by_cached_key(|p| PathBuf::from(key(p)));
    out
}
pub fn libs(root: &Path) -> Vec<PathBuf> {
    let custom = root.join(r"custom\q4_lite-4090");
    let mut dirs = paths(&root.join(SHAPES), false);
    dirs.retain(|p| p.is_dir());
    dirs.sort_by_cached_key(|p| {
        std::cmp::Reverse((p.metadata().and_then(|m| m.modified()).ok(), name(p)))
    });
    if dirs.is_empty() || custom.is_dir() {
        dirs.insert(0, custom)
    }
    dirs
}
pub fn engines(root: &Path) -> V {
    let mut found = vec![];
    let mut seen = HashSet::new();
    let local_engines = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|d| d.join("engines")))
        .unwrap_or_else(|| PathBuf::from("engines"));
    for (group, dir) in [
        ("官方引擎 (Shapes)", root.join(SHAPES)),
        ("官方引擎 (Base)", root.join(r"components\engine")),
        ("自定义引擎 (Custom)", root.join("custom")),
        ("本地引擎 (engines)", local_engines),
    ] {
        let entries = paths(&dir, true);
        for target in ["strata-host.exe", "strata.exe"] {
            for exe in entries
                .iter()
                .filter(|e| name(e).eq_ignore_ascii_case(target))
            {
                if !seen.insert(key(exe)) {
                    continue;
                }
                let Some(parent) = exe.parent() else { continue };
                let Ok(stat) = exe.metadata() else { continue };
                let mut label = name(parent);
                let mut meta = String::new();
                let ver = parent.join("version.json");
                if ver.exists() {
                    if let Ok(d) = read(ver, V::Null) {
                        label = format!(
                            "{} ({})",
                            d["version"].as_str().unwrap_or(&label),
                            text(&d["commit"])
                        );
                        meta = text(&d["release"]).into();
                    }
                } else if let Ok(d) = read(parent.join("engine-component.json"), V::Null)
                    && d.is_object()
                {
                    label = format!(
                        "{} {}",
                        d["id"].as_str().unwrap_or("strata"),
                        d["version"].as_str().unwrap_or(&label)
                    );
                    meta = text(&d["build_id"]).into();
                }
                let mtime = stat
                    .modified()
                    .map(|t| {
                        chrono::DateTime::<chrono::Local>::from(t)
                            .format("%Y-%m-%d %H:%M")
                            .to_string()
                    })
                    .unwrap_or_default();
                found.push(json!({"group":group,"label":label,"meta":meta,"path":exe,"dir":parent,"size_mb":(stat.len() as f64/1048576.*10.).round_ties_even()/10.,"mtime":mtime,"has_cuda_dll":parent.join("cublas64_13.dll").is_file()}));
            }
        }
    }
    V::Array(found)
}
pub fn dirs(config: &Path, patch: Option<&V>) -> Result<Vec<PathBuf>> {
    let file = config.join("scan_dirs.json");
    let val = read(&file, V::Null)?;
    let mut list: Vec<PathBuf> = array(&val)
        .iter()
        .map(text)
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .collect();
    if list.is_empty() {
        list = Vec::new();
    }
    if let Some(p) = patch {
        if let Some(ds) = p["dirs"].as_array() {
            list = ds
                .iter()
                .map(text)
                .filter(|s| !s.is_empty())
                .map(PathBuf::from)
                .collect()
        } else {
            let add = text(&p["add"]);
            if !add.is_empty() {
                if !Path::new(add).is_dir() {
                    return Err(format!("目录不存在: {add}"));
                }
                list.push(add.into())
            }
            list.retain(|d| key(d) != text(&p["remove"]).to_lowercase());
        }
        let mut seen = HashSet::new();
        list.retain(|d| seen.insert(key(d)));
        write(file, &json!(list))?;
    }
    Ok(list)
}
pub fn scan(root: &Path, dirs: &[PathBuf]) -> V {
    let mut v = json!({"root":dirs.first().cloned().unwrap_or_default(),"scan_dirs":dirs,"packs":[],"models":[],"ple_ggufs":[],"expert_profiles":[],"mtp_dirs":[],"meta":{}});
    let mut seen = HashSet::new();
    let mut add = |kind: &str, p: &Path| {
        if !seen.insert((kind.to_string(), key(p))) {
            return;
        }
        let mut label = name(p);
        if let Ok(m) = p.metadata()
            && m.is_file()
        {
            let kb = m.len() as f64 / 1024.;
            label += &if kb >= 1048576. {
                format!(" · {:.1} GB", kb / 1048576.)
            } else if kb >= 1024. {
                format!(" · {:.1} MB", kb / 1024.)
            } else {
                format!(" · {kb:.0} KB")
            };
        }
        v["meta"][p.to_string_lossy().as_ref()] = json!(label);
        v[kind].as_array_mut().unwrap().push(json!(p));
    };
    let ple = Regex::new(r"(^|[-_.])ple([-_.]|$)|engram|00002-of-00002").unwrap();
    let shard = Regex::new(r"-00001-of-\d+").unwrap();
    for dir in dirs {
        for d in paths(&dir.join("packs"), false) {
            if d.is_dir() {
                add("packs", &d)
            }
        }
        for file in paths(dir, true) {
            let n = name(&file).to_lowercase();
            if n == "tokenizer" && file.is_dir() {
                add("packs", file.parent().unwrap())
            } else if n.ends_with(".gguf") {
                if n.contains("mmproj")
                    || file
                        .ancestors()
                        .skip(1)
                        .any(|p| name(p).to_lowercase().starts_with("mtp-"))
                {
                    continue;
                }
                let trunk = n.starts_with("trunk") || n.contains("trunk40");
                if !trunk && ple.is_match(&n) {
                    add("ple_ggufs", &file)
                } else if trunk || !shard.is_match(&n) {
                    add("models", &file)
                }
            } else if n.starts_with("expert-profile") && n.ends_with(".bin") {
                add("expert_profiles", &file)
            } else if n.starts_with("mtp")
                && file.is_dir()
                && (n == "mtp-rt"
                    || paths(&file, false).iter().any(|f| {
                        matches!(f.extension().and_then(|s| s.to_str()), Some("gguf" | "bin"))
                    }))
            {
                add("mtp_dirs", &file)
            }
        }
    }
    for file in paths(&root.join(r"custom\q4_lite-4090"), false) {
        let n = name(&file).to_lowercase();
        if n.starts_with("expert-profile") && n.ends_with(".bin") {
            add("expert_profiles", &file)
        }
    }
    for (kind, tag) in [("models", "trunk"), ("ple_ggufs", "engram")] {
        v[kind].as_array_mut().unwrap().sort_by_cached_key(|v| {
            (
                !name(Path::new(text(v))).to_lowercase().contains(tag),
                text(v).to_lowercase(),
            )
        });
    }
    v
}
