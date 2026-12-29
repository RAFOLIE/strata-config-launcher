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

#[pyo3::pyfunction]
pub fn cli_args(params: &str) -> pyo3::PyResult<Vec<String>> {
    let p = serde_json::from_str(params)
        .map_err(|e| pyo3::exceptions::PyValueError::new_err(format!("{e}")))?;
    let fields = FIELDS
        .get()
        .ok_or_else(|| pyo3::exceptions::PyValueError::new_err("Schema not loaded"))?;
    Ok(build(fields, &p))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn existing_conditions() {
        let fields = parse(include_str!("../parameters.json")).unwrap();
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
