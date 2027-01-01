use super::{Result, STAGES, V, json, number, text};
use crate::{actions::output, runtime, telemetry};
use regex::Regex;
use std::{
    env, fs,
    path::{Path, PathBuf},
    process::Command,
};
use uuid::Uuid;

fn safe(s: &str, key: &str) -> bool {
    let lower = s.to_ascii_lowercase();
    !s.is_empty()
        && (key.is_empty() || !lower.contains(&key.to_ascii_lowercase()))
        && ![
            "sk-", "bearer", "api_key", "api-key", "--", "%", "=", "@", "\\", "/", ":", "#", "?",
        ]
        .iter()
        .any(|k| lower.contains(k))
        && !s.chars().any(char::is_control)
        && !env::var("COMPUTERNAME")
            .is_ok_and(|n| !n.is_empty() && lower.contains(&n.to_ascii_lowercase()))
}
pub(super) fn model_label(id: &str, native: &str, key: &str) -> (String, String) {
    fn stem(path: &str) -> &str {
        let file = path
            .split(['?', '#'])
            .next()
            .unwrap_or("")
            .rsplit(['\\', '/'])
            .next()
            .unwrap_or("")
            .trim();
        if file.to_ascii_lowercase().ends_with(".gguf") {
            &file[..file.len() - 5]
        } else {
            file
        }
    }
    let name = stem(id);
    let re=Regex::new(r"(?i)(?:^|[-_. ])((?:UD-)?(?:I?Q[0-9](?:_[A-Z0-9]+)*|BF16|F16|FP16|FP8|F32))(?:-\d{5}-of-\d{5})?$").unwrap();
    let parsed = re.captures(name);
    let quant = parsed
        .as_ref()
        .and_then(|c| c.get(1))
        .or_else(|| re.captures(stem(native))?.get(1))
        .map(|m| m.as_str().to_ascii_uppercase())
        .unwrap_or_default();
    let model = parsed
        .and_then(|c| c.get(0))
        .map_or(name, |m| &name[..m.start()]);
    let model = if safe(model, key)
        && model
            .chars()
            .all(|c| c.is_alphanumeric() || "._- ".contains(c))
    {
        model.chars().take(64).collect()
    } else {
        "Strata".to_string()
    };
    let quant = if quant.len() <= 32 && safe(&quant, key) {
        quant
    } else {
        String::new()
    };
    (model, quant)
}

pub(super) fn hardware(report: &mut V, key: &str) {
    let gpu = telemetry::gpu();
    let name = text(&gpu["name"]);
    if safe(name, key) {
        report["gpu"] = json!(name);
    }
    let memory = number(&gpu["vram_total_mib"]);
    if memory > 0 {
        report["memory"] = json!(format!("{:.0} GB", memory as f64 / 1024.));
    }
    if let Ok(out) = output(
        Command::new("reg.exe").args([
            "query",
            r"HKLM\HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            "/v",
            "ProcessorNameString",
        ]),
        3,
    ) {
        let s = String::from_utf8_lossy(&out.stdout);
        if let Some((_, cpu)) = s.split_once("REG_SZ") {
            let cpu = cpu.split_whitespace().collect::<Vec<_>>().join(" ");
            if safe(&cpu, key) {
                report["cpu"] = json!(cpu);
            }
        }
    }
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetPhysicallyInstalledSystemMemory(kb: *mut u64) -> i32;
    }
    let mut kb = 0;
    // SAFETY: Windows writes a single u64 into this local variable.
    if unsafe { GetPhysicallyInstalledSystemMemory(&mut kb) } != 0 && kb > 0 {
        report["ram"] = json!(format!("{:.0} GB", kb as f64 / 1048576.));
    }
}

fn renderer(base: &Path) -> Option<PathBuf> {
    let installed = runtime::desktop();
    let mut dirs = vec![base.to_path_buf(), installed.parent()?.to_path_buf()];
    for k in ["LOCALAPPDATA", "ProgramFiles"] {
        if let Some(p) = env::var_os(k) {
            let p = PathBuf::from(p);
            dirs.push(p.join("Strata"));
            dirs.push(p.join("Programs/Strata"));
        }
    }
    env::var_os("STRATA_CARDS_BIN")
        .map(PathBuf::from)
        .into_iter()
        .chain(dirs.into_iter().map(|p| p.join("cards/strata-cards.exe")))
        .find(|p| {
            use std::path::{Component, Prefix};
            let Some(Component::Prefix(prefix)) = p.components().next() else {
                return false;
            };
            matches!(prefix.kind(), Prefix::Disk(_) | Prefix::VerbatimDisk(_))
                && p.is_absolute() && p.is_file()
        })
}

fn payload(report: &V, data: &V) -> V {
    let mut clean = json!({"at":report["at"],"model":report["model"],"quant":report["quant"],"build":report["build"]});
    for (enabled, field) in [
        ("show_gpu", "gpu"),
        ("show_gpu", "memory"),
        ("show_cpu", "cpu"),
        ("show_ram", "ram"),
    ] {
        if data[enabled] == true && report[field].is_string() {
            clean[field] = report[field].clone();
        }
    }
    for (id, _, _) in STAGES {
        clean["rows"][id] = json!({"tps":report["rows"][id]["tps"]});
    }
    clean["rows"]["prefill"]["n"] = report["rows"]["prefill"]["n"].clone();
    clean
}

struct Temp(PathBuf);
impl Drop for Temp {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
fn official(base: &Path, clean: &V, style: &str, seed: u32) -> Option<Vec<u8>> {
    let bin = renderer(base)?;
    let path = env::temp_dir().join(format!("strata-share-{}", Uuid::new_v4()));
    fs::create_dir(&path).ok()?;
    let dir = Temp(path);
    let input = dir.0.join("result.json");
    fs::write(&input, clean.to_string()).ok()?;
    let result = output(
        Command::new(bin)
            .current_dir(&dir.0)
            .args(["render", "--result"])
            .arg(&input)
            .arg("--out")
            .arg(&dir.0)
            .args(["--style", style, "--seed", &seed.to_string()]),
        15,
    )
    .ok()?;
    if !result.status.success() {
        return None;
    }
    let png = dir.0.join(format!("{style}.png"));
    if fs::metadata(&png).ok()?.len() > 16 * 1024 * 1024 {
        return None;
    }
    let bytes = fs::read(png).ok()?;
    if !bytes.starts_with(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR\0\0\x09\x60\0\0\x04\xec")
        || !bytes.ends_with(b"IEND\xaeB\x60\x82")
    {
        return None;
    }
    Some(bytes)
}
fn base64(data: &[u8]) -> String {
    const CHARS: &[u8] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut encoded = String::with_capacity(data.len().div_ceil(3) * 4);
    for c in data.chunks(3) {
        let v = ((c[0] as usize) << 16)
            | ((c.get(1).copied().unwrap_or(0) as usize) << 8)
            | c.get(2).copied().unwrap_or(0) as usize;
        for i in 0..4 {
            encoded.push(if i > c.len() {
                '='
            } else {
                CHARS[(v >> (18 - i * 6)) & 63] as char
            });
        }
    }
    encoded
}
pub(super) fn render(base: &Path, report: V, data: &V) -> Result<V> {
    let style = match text(&data["style"]) {
        s @ ("standard" | "rank") => s,
        _ => return Err("请选择标准卡或段位卡。"),
    };
    let seed = u32::try_from(data["seed"].as_u64().unwrap_or(0)).map_err(|_| "纹理编号无效")?;
    let clean = payload(&report, data);
    let date = chrono::DateTime::from_timestamp_millis(number(&clean["at"]) as i64)
        .unwrap_or_default()
        .with_timezone(&chrono::Local);
    let filename = format!(
        "Strata-Benchmark-{}-{}.png",
        text(&clean["model"]),
        date.format("%Y-%m-%d")
    );
    Ok(if let Some(bytes) = official(base, &clean, style, seed) {
        json!({"ok":true,"renderer":"strata-cards","mime":"image/png","filename":filename,"data_base64":base64(&bytes)})
    } else {
        json!({"ok":false,"fallback":"canvas","filename":filename})
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn labels_and_hardware_are_allowlisted() {
        assert_eq!(
            model_label(r"C:\private\Qwen3.6-35B-A3B-UD-Q8_K_XL.gguf", "", ""),
            ("Qwen3.6-35B-A3B".into(), "UD-Q8_K_XL".into())
        );
        assert_eq!(
            model_label("vendor/Model", "path/model-Q4_K_M.GGUF", "").1,
            "Q4_K_M"
        );
        assert_eq!(model_label("test-hidden-value", "", "hidden").0, "Strata");
        let r = json!({"model":"sample","gpu":"example","memory":"12 GB","cpu":"CPU","ram":"32 GB","api_key":"private","command":"private"});
        for i in 0..8 {
            let cleaned = payload(
                &r,
                &json!({"show_gpu":i&1>0,"show_cpu":i&2>0,"show_ram":i&4>0}),
            );
            assert!(!cleaned.to_string().contains("private"));
            for (key, mask) in [("gpu", 1), ("memory", 1), ("cpu", 2), ("ram", 4)] {
                assert_eq!(cleaned.get(key).is_some(), i & mask > 0);
            }
        }
    }
}
