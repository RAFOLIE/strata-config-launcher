use crate::{
    assets::{SHAPES, libs, paths},
    config::{Result, array, read, text},
    parameters,
};
use serde_json::{Value as V, json};
use std::path::{Path, PathBuf};
pub fn desktop() -> PathBuf {
    std::env::var_os("STRATA_DESKTOP_EXE")
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            PathBuf::from(std::env::var_os("LOCALAPPDATA").unwrap_or_default())
                .join(r"Programs\Strata\strata-desktop.exe")
        })
}
pub fn control(root: &Path, base: &Path) -> Result<PathBuf> {
    let dir = root.join(r"components\control");
    let a = read(dir.join("active.json"), V::Null).unwrap_or_default();
    let active = if text(&a["folder"]).is_empty() {
        text(&a["version"])
    } else {
        text(&a["folder"])
    };
    [
        dir.join(active),
        desktop().with_file_name("control"),
        base.parent().unwrap_or(base).join(r"strata-opt\terminal"),
    ]
    .into_iter()
    .find(|p| p.join(r"serve\server.py").is_file())
    .ok_or_else(|| "未找到 Strata Control serve.server 目录".into())
}
pub fn latest(dir: &Path, target: &str) -> Option<PathBuf> {
    paths(dir, false)
        .into_iter()
        .map(|p| p.join(target))
        .filter(|p| p.is_file())
        .max_by_key(|p| (p.metadata().and_then(|m| m.modified()).ok(), p.clone()))
}
pub fn resolve(root: &Path, p: &V) -> Result<PathBuf> {
    let exe = text(&p["exe"]);
    if Path::new(exe).is_file() {
        return Ok(exe.into());
    }
    let low = exe.to_lowercase();
    if exe == "component:strata-q4-lite"
        || p["id"] == "official-0184"
        || (low.contains("components") && low.contains("q4_lite"))
    {
        for dir in [SHAPES, r"components\engine"] {
            if let Some(e) = latest(&root.join(dir), "strata.exe") {
                return Ok(e);
            }
        }
    }
    Err(format!("找不到引擎可执行文件: {exe}"))
}
pub fn env(p: &V) -> V {
    let mut result = json!({});
    for line in text(&p["env_text"]).lines().map(str::trim) {
        if !line.starts_with('#')
            && let Some((k, v)) = line.split_once('=')
            && !k.trim().is_empty()
        {
            result[k.trim()] = json!(v.trim())
        }
    }
    result
}
pub fn complete_libs(root: &Path, dlls: &mut Vec<PathBuf>) {
    if !dlls.iter().any(|d| {
        paths(d, false).iter().any(|p| {
            p.file_name().is_some_and(|s| {
                let f = s.to_string_lossy().to_lowercase();
                f.starts_with("cudart64_") && f.ends_with(".dll")
            })
        })
    }) {
        for dir in libs(root) {
            if dir.is_dir() && !dlls.contains(&dir) {
                dlls.push(dir)
            }
        }
    }
}
pub fn split_args(p: &V) -> (Vec<String>, Vec<String>, String) {
    let mut args = vec![];
    let mut raw = parameters::args(p).into_iter().peekable();
    let mut mtp = String::new();
    while let Some(a) = raw.next() {
        if a == "--mtp" && raw.peek().is_some() {
            mtp = raw.next().unwrap()
        } else {
            args.push(a)
        }
    }
    let params = &p["params"];
    let mut user = vec![];
    let reserve = text(&params["vram_reserve_mib"]);
    if !reserve.is_empty() {
        user.extend(["--vram-reserve-mib", reserve])
    }
    if args.iter().any(|s| s == "--batch-mtp") {
        user.push("--batch-mtp")
    }
    // Qwen4 rebuilds the MTP arguments and restores explicit thresholds from user_args.
    if !mtp.is_empty()
        && params["spec_min_p"] != V::Null
        && params["spec_min_p"] != ""
        && let Some(pair) = args.windows(2).rfind(|pair| pair[0] == "--spec-min-p")
        && pair[1]
            .parse::<f64>()
            .is_ok_and(|p| (0.0..=1.0).contains(&p))
    {
        user.extend(["--spec-min-p", pair[1].as_str()])
    }

    let user = user.into_iter().map(str::to_owned).collect();
    (args, user, mtp)
}
fn projector(native: &Path) -> Option<PathBuf> {
    use std::io::Read;
    let dir = native.parent()?;
    let family = "qwen4-35b-a3b";
    let qwen = native
        .to_string_lossy()
        .to_ascii_lowercase()
        .contains(family);
    let mut candidates = paths(dir, false);
    candidates.retain(|p| {
        let name = p
            .file_name()
            .unwrap()
            .to_string_lossy()
            .to_ascii_lowercase();
        name.contains("mmproj") && name.ends_with(".gguf") && p.is_file()
    });
    let preferred = |path: &PathBuf| {
        path.file_name()
            .unwrap()
            .eq_ignore_ascii_case("mmproj-BF16.gguf")
    };
    candidates.sort_by_key(|path| !preferred(path));
    // Quantized variants can share the family projector, including nested UD-* folders.
    let local = candidates.len();
    if qwen {
        for parent in dir.ancestors().skip(1).take(2) {
            candidates.push(parent.join("mmproj-BF16.gguf"));
            candidates.push(parent.join(family).join("mmproj-BF16.gguf"));
        }
    }
    candidates.into_iter().enumerate().find_map(|(i, path)| {
        let size = path.metadata().ok()?.len();
        let pinned = i >= local || (qwen && preferred(&path));
        if size < 1024
            || (pinned && size != 902_822_144)
            || path.with_extension("gguf.part").exists()
        {
            return None;
        }
        let mut header = [0; 1024];
        std::fs::File::open(&path)
            .ok()?
            .read_exact(&mut header)
            .ok()?;
        (header.starts_with(b"GGUF") && header.windows(4).any(|s| s == b"clip")).then_some(path)
    })
}

pub fn vision(root: &Path, params: &V) -> std::result::Result<Option<V>, &'static str> {
    if params["vision"] != true {
        return Ok(None);
    }
    let native = Path::new(text(&params["native"]));
    if !native.is_absolute()
        || native
            .to_string_lossy()
            .replace('/', "\\")
            .starts_with("\\\\")
        || !native.is_file()
    {
        return Err("视觉识别需要有效的本地主模型，请在基础设置中选择主模型。");
    }
    let exe = latest(&root.join(SHAPES), "strata-vision.exe")
        .or_else(|| latest(&root.join(r"components\engine"), "strata-vision.exe"))
        .ok_or("缺少 strata-vision.exe，请安装 Strata 视觉组件，或关闭视觉识别。")?;
    let mm = projector(native).ok_or(
        "未找到可用的 mmproj 视觉权重，请将匹配的 GGUF 放到主模型同目录，或关闭视觉识别。",
    )?;
    Ok(Some(
        json!({"exe":exe,"mmproj":mm,"model":native,"gpu":false,"max_tokens":300,"threads":16}),
    ))
}

pub fn standalone(root: &Path, base: &Path, p: &V, port: u16, key: &str) -> Result<V> {
    let exe = resolve(root, p)?;
    let cwd = control(root, base)?;
    let mut dlls = vec![];
    for d in exe
        .parent()
        .into_iter()
        .map(PathBuf::from)
        .chain(array(&p["lib_dirs"]).iter().map(|d| PathBuf::from(text(d))))
    {
        if d.is_dir() && !dlls.contains(&d) {
            dlls.push(d)
        }
    }
    complete_libs(root, &mut dlls);
    let (args, user, mtp) = split_args(p);
    let params = &p["params"];
    let pack = Path::new(text(&params["pack"]));
    let native = Path::new(text(&params["native"]));
    let model = pack
        .file_name()
        .or_else(|| native.file_stem())
        .and_then(|s| s.to_str())
        .unwrap_or("strata-model");
    let mut cfg = json!({"exe":exe,"args":args,"user_args":user,"cwd":cwd,"model_name":model,"lib_dirs":dlls,"host":"0.0.0.0","port":port,"open_browser":false,"cors_origins":["*"],"allowed_hosts":["*"],"undeclared_tool_calls":"call","fit_max_tokens":true,"api_key":if key.trim().is_empty(){"none"}else{key.trim()},"gpu":0,"log":base.join(r"logs\engine-stderr.log")});
    if [pack, native]
        .iter()
        .any(|p| p.to_string_lossy().to_lowercase().contains("qwen4"))
    {
        cfg["arch"] = json!("qwen4exp_q4_lite")
    }
    if pack.file_name().is_some() && pack.join("tokenizer").is_dir() {
        cfg["tokenizer"] = json!(pack.join("tokenizer"))
    }
    let on = params["mtp_enabled"] == true && !mtp.is_empty();
    cfg["mtp"] = json!(on);
    cfg["qwen4_mtp_mode"] = json!(if on { "on" } else { "off" });
    if on {
        cfg["qwen4_mtp"] = json!(mtp);
        if let Some(n) = params["spec"]
            .as_u64()
            .or_else(|| text(&params["spec"]).parse().ok())
        {
            cfg["qwen4_mtp_spec"] = json!(n)
        }
    }
    if let Some(reader) = vision(root, params)? {
        cfg["vision"] = reader;
    }
    let vars = env(p);
    if vars.as_object().is_some_and(|m| !m.is_empty()) {
        cfg["env"] = vars
    }
    Ok(cfg)
}

#[test]
fn vision_requires_both_reader_and_complete_projector() {
    use std::fs;
    let root = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
    let engine = root.join(SHAPES).join("test");
    fs::create_dir_all(&engine).unwrap();
    let model = root.join("model.gguf");
    let params = json!({"vision":true,"native":model});
    assert_eq!(vision(&root, &json!({"vision":false})), Ok(None));
    assert!(vision(&root, &params).unwrap_err().contains("主模型"));
    fs::write(&model, []).unwrap();
    assert!(
        vision(&root, &params)
            .unwrap_err()
            .contains("strata-vision")
    );
    fs::write(engine.join("strata-vision.exe"), []).unwrap();
    let mm = root.join("mmproj-F16.gguf");
    fs::write(&mm, b"GGUF").unwrap();
    assert!(vision(&root, &params).unwrap_err().contains("mmproj"));
    let mut header = [0; 1024];
    header[..8].copy_from_slice(b"GGUFclip");
    fs::write(&mm, header).unwrap();
    let part = mm.with_extension("gguf.part");
    fs::write(&part, []).unwrap();
    assert!(vision(&root, &params).is_err());
    fs::remove_file(part).unwrap();
    let reader = vision(&root, &params).unwrap().unwrap();
    assert_eq!(reader["mmproj"], json!(mm));
    assert_eq!(reader["model"], json!(model));
    fs::remove_dir_all(root).unwrap();
}
