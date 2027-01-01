use serde::Deserialize;
use serde_json::Value;
use std::collections::HashSet;
use std::sync::OnceLock;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Field {
    key: String,
    flag: Option<String>,
    group: Option<String>,
    label: Option<String>,
    options: Option<Vec<(String, String)>>,
    custom: Option<String>,
    #[serde(rename = "order")]
    _order: Option<u32>,
    #[serde(rename = "tip")]
    _tip: Option<String>,
    #[serde(default)]
    switch: bool,
    when: Option<(String, Value)>,
}

static FIELDS: OnceLock<Vec<Field>> = OnceLock::new();

fn parse(source: &str) -> Result<Vec<Field>, String> {
    let fields: Vec<Field> = serde_json::from_str(source).map_err(|e| e.to_string())?;
    let mut keys = HashSet::new();
    for f in &fields {
        if let Some(group) = &f.group
            && (!matches!(group.as_str(), "context" | "inference" | "experts")
                || f.label.as_deref().is_none_or(str::is_empty)
                || (f.switch && f.options.is_some())
                || (f.custom.is_some()
                    && !f.options.iter().flatten().any(|(v, _)| v == "__custom__")))
        {
            return Err(format!("Invalid UI definition: {}", f.key));
        }
        if f.key.is_empty()
            || !f
                .key
                .bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
            || !keys.insert(&f.key)
        {
            return Err(format!("Invalid or duplicate parameter: {}", f.key));
        }
    }
    for f in &fields {
        if let Some((k, _)) = &f.when
            && !keys.contains(k)
        {
            return Err(format!("Unknown condition: {k}"));
        }
    }
    Ok(fields)
}

pub fn load(source: &str) -> Result<(), String> {
    FIELDS
        .set(parse(source)?)
        .map_err(|_| "Parameters already initialized".into())
}

fn build(fields: &[Field], params: &Value) -> Vec<String> {
    let mut args = Vec::new();
    for f in fields {
        if let Some((k, v)) = &f.when
            && match (params[k].as_str(), v.as_str()) {
                (Some(actual), Some(expected)) => actual.trim() != expected,
                _ => params[k] != *v,
            }
        {
            continue;
        }
        let flag = f
            .flag
            .clone()
            .unwrap_or_else(|| format!("--{}", f.key.replace('_', "-")));
        if flag.is_empty() {
            continue;
        }
        let value = &params[&f.key];
        if f.switch {
            if value.as_bool() == Some(true) {
                args.push(flag)
            }
        } else {
            let text = match value {
                Value::String(s) => s.trim().to_owned(),
                Value::Number(n) => n.to_string(),
                _ => continue,
            };
            if !text.is_empty() {
                args.extend([flag, text]);
            }
        }
    }
    args
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn existing_conditions() {
        let fields = parse(include_str!("../../parameters.json")).unwrap();
        let mut params = json!({"vision":true,"spec":"0","mtp_path":"file path","sgfq":"on"});
        assert_eq!(build(&fields, &params), ["--vision", "--spec", "0"]);
        params["kv_mode"] = json!("sgf");
        params["mtp_enabled"] = json!(true);
        assert_eq!(
            build(&fields, &params),
            [
                "--vision",
                "--kv-mode",
                "sgf",
                "--sgfq",
                "on",
                "--mtp",
                "file path",
                "--spec",
                "0"
            ]
        );
    }
    #[test]
    fn adding_a_parameter_needs_only_metadata() {
        let fields = parse(r#"[{"key":"test_limit","label":"Limit","group":"context"}]"#).unwrap();
        assert!(build(&fields, &json!({})).is_empty());
        assert_eq!(
            build(&fields, &json!({"test_limit":" 10 "})),
            ["--test-limit", "10"]
        );
    }
    #[test]
    fn reject_ambiguous_schema() {
        assert!(parse(r#"[{"key":"x"},{"key":"x"}]"#).is_err());
        assert!(parse(r#"[{"key":"x","when":["missing",true]}]"#).is_err());
        assert!(parse(r#"[{"key":"x","group":"wrong"}]"#).is_err());
    }
}

use crate::config::{read, text};
use std::path::Path;
pub fn default_mmap() -> &'static str {
    static MMAP: std::sync::OnceLock<String> = std::sync::OnceLock::new();
    MMAP.get_or_init(|| {
        std::env::var("STRATA_NGRAM_MMAP")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .unwrap_or_else(|| {
                let base = std::env::var_os("STRATA_NGRAM_DATA_DIR")
                    .map(std::path::PathBuf::from)
                    .or_else(|| {
                        std::env::var_os("STRATA_ROOT")
                            .map(|r| std::path::PathBuf::from(r).join("ngram"))
                    })
                    .or_else(|| {
                        std::env::var_os("LOCALAPPDATA")
                            .map(|r| std::path::PathBuf::from(r).join(r"Strata\ngram"))
                    })
                    .unwrap_or_else(|| std::path::PathBuf::from("ngram"));
                base.join("strngr01.mmap").to_string_lossy().into_owned()
            })
    })
}
pub fn supports(exe: &str) -> bool {
    let low = exe.replace('/', "\\").to_lowercase();
    if low.is_empty()
        || [
            "component:strata-q4-lite",
            r"\v10_",
            r"\v11_",
            r"\v12_",
            r"\v13_0",
            r"\v13_1",
            r"\v13_2",
        ]
        .iter()
        .any(|s| low.contains(s))
    {
        return false;
    }
    if low.contains("build-4090-v11p1") {
        return true;
    }
    let Some(dir) = Path::new(exe).parent() else {
        return false;
    };
    let info = read(dir.join("version.json"), Value::Null).unwrap_or_default();
    info["supports_ngram"] == true
        || regex::Regex::new(r"(?i)v(13\.([3-9]|\d{2,})|(1[4-9]|[2-9]\d)\.)")
            .unwrap()
            .is_match(text(&info["version"]))
}
fn extra(line: &str) -> Vec<String> {
    let mut rest = line.trim();
    let mut args = vec![];
    if rest.starts_with('#') {
        return args;
    }
    while let Some(c) = rest.chars().next() {
        let n = if matches!(c, '"' | '\'') {
            let Some(end) = rest[1..].find(c) else {
                return line.split_whitespace().map(String::from).collect();
            };
            end + 2
        } else {
            rest.find(char::is_whitespace).unwrap_or(rest.len())
        };
        args.push(rest[..n].trim_matches('"').to_string());
        rest = rest[n..].trim_start();
    }
    args
}
pub fn args(profile: &Value) -> Vec<String> {
    let p = &profile["params"];
    let mut args = build(FIELDS.get().expect("schema"), p);
    if p["ngram_enabled"] == true && supports(text(&profile["exe"])) {
        let path = text(&p["ngram_mmap"]);
        args.extend(
            [
                "--ngram-mmap",
                if path.is_empty() { default_mmap() } else { path },
                "--ngram-update",
                if p["ngram_update"] == false {
                    "off"
                } else {
                    "on"
                },
            ]
            .map(String::from),
        );
    }
    args.extend(text(&profile["extra_args"]).lines().flat_map(extra));
    args
}
