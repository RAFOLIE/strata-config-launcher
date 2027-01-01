use regex::Regex;
use serde_json::{Value as V, json};
use std::{
    collections::{HashMap, HashSet},
    fs,
    path::Path,
    sync::{LazyLock, Mutex},
};

pub type Result<T> = std::result::Result<T, String>;
pub static LOCK: Mutex<()> = Mutex::new(());
pub fn read(path: impl AsRef<Path>, fallback: V) -> Result<V> {
    match fs::read_to_string(path) {
        Ok(s) => serde_json::from_str(s.trim_start_matches('\u{feff}')).map_err(|e| e.to_string()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(fallback),
        Err(e) => Err(e.to_string()),
    }
}
pub fn write(path: impl AsRef<Path>, data: &V) -> Result<()> {
    let path = path.as_ref();
    let tmp = path.with_extension(format!("{}.tmp", uuid::Uuid::new_v4()));
    fs::write(&tmp, serde_json::to_vec_pretty(data).unwrap())
        .and_then(|_| fs::rename(&tmp, path))
        .map_err(|e| {
            let _ = fs::remove_file(tmp);
            e.to_string()
        })
}
pub fn text(v: &V) -> &str {
    v.as_str().unwrap_or("").trim()
}
pub fn array(v: &V) -> &[V] {
    v.as_array().map(Vec::as_slice).unwrap_or_default()
}
fn now() -> String {
    chrono::Local::now().format("%Y-%m-%d %H:%M").to_string()
}
fn tag(profiles: &mut [V]) {
    static VER: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^[vV]\d+(?:\.\d+)*").unwrap());
    static TAG: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^-\d{3}\b").unwrap());
    let mut used: HashMap<String, HashSet<u64>> = HashMap::new();
    let mut pending = vec![];
    for p in profiles {
        let old = p
            .as_object_mut()
            .unwrap()
            .remove("version_tag")
            .unwrap_or_default();
        let name = text(&p["name"]);
        let Some(m) = VER.find(name) else { continue };
        let rest = &name[m.end()..];
        if rest.starts_with('.') || TAG.is_match(rest) {
            continue;
        }
        let ver = m.as_str().to_owned();
        let numbers = used.entry(ver.to_lowercase()).or_default();
        let n = text(&old)
            .rsplit_once('-')
            .filter(|(v, n)| v.eq_ignore_ascii_case(&ver) && n.len() >= 3)
            .and_then(|(_, n)| n.parse().ok())
            .unwrap_or(0);
        if n > 0 && numbers.insert(n) {
            p["version_tag"] = json!(format!("{ver}-{n:03}"))
        } else {
            pending.push((p, ver))
        }
    }
    for (p, ver) in pending {
        let numbers = used.get_mut(&ver.to_lowercase()).unwrap();
        let n = numbers
            .iter()
            .max()
            .copied()
            .unwrap_or_default()
            .saturating_add(1);
        numbers.insert(n);
        p["version_tag"] = json!(format!("{ver}-{n:03}"));
    }
}

#[derive(Default)]
pub struct Layout {
    pub profiles: Vec<V>,
    pub folders: Vec<V>,
    pub order: Vec<String>,
}
impl Layout {
    pub fn load(dir: &Path, defaults: V) -> Result<Self> {
        let p = read(dir.join("profiles.json"), defaults)?;
        let l = read(dir.join("profile_folders.json"), json!({}))?;
        let mut data = Self {
            profiles: p.as_array().ok_or("无效的配置列表")?.clone(),
            folders: array(&l["folders"]).to_vec(),
            order: array(&l["root_order"])
                .iter()
                .map(|t| text(t).to_string())
                .collect(),
        };
        data.normalize();
        Ok(data)
    }
    fn normalize(&mut self) {
        let mut ids = HashSet::new();
        self.folders.retain_mut(|f|{
 let id=text(&f["id"]).to_owned();
 if id.is_empty()||!ids.insert(id.clone()){return false}
 let name=text(&f["name"]).to_string();
 *f=json!({"id":id,"name":if name.is_empty(){"未命名文件夹"}else{&name},"open":f["open"].as_bool().unwrap_or(true),"updated_at":f["updated_at"].as_str().map(String::from).unwrap_or_else(now)});
 true
 });
        let mut seen = HashSet::new();
        self.profiles.retain_mut(|p| {
            let id = text(&p["id"]).to_owned();
            if id.is_empty() || !seen.insert(id) {
                return false;
            }
            if p.get("folder_id").is_some() && !ids.contains(text(&p["folder_id"])) {
                p["folder_id"] = json!("")
            }
            true
        });
        let tokens = self
            .folders
            .iter()
            .map(|f| format!("folder:{}", text(&f["id"])))
            .chain(
                self.profiles
                    .iter()
                    .filter(|p| text(&p["folder_id"]).is_empty())
                    .map(|p| format!("profile:{}", text(&p["id"]))),
            )
            .collect::<Vec<_>>();
        let mut valid = tokens.iter().cloned().collect::<HashSet<_>>();
        self.order.retain(|t| valid.remove(t));
        self.order
            .extend(tokens.into_iter().filter(|t| valid.contains(t)));
        self.order.sort_by_key(|t| t.starts_with("profile:"));
        let rank = self
            .order
            .iter()
            .enumerate()
            .map(|(i, t)| (t.as_str(), i))
            .collect::<HashMap<_, _>>();
        self.folders
            .sort_by_key(|f| rank[format!("folder:{}", text(&f["id"])).as_str()]);
        self.profiles.sort_by_key(|p| {
            let fid = text(&p["folder_id"]);
            let token = if fid.is_empty() {
                format!("profile:{}", text(&p["id"]))
            } else {
                format!("folder:{fid}")
            };
            rank[token.as_str()]
        });
        tag(&mut self.profiles)
    }
    pub fn layout(&self) -> V {
        json!({"folders":self.folders,"root_order":self.order})
    }
}
pub fn defaults(root: &Path, port: u16) -> V {
    let mut data: V = serde_json::from_str(include_str!("defaults.json")).unwrap();
    for p in data.as_array_mut().unwrap() {
        p["exe"] = json!(root.join(text(&p["exe"])));
        for dir in p["lib_dirs"].as_array_mut().unwrap() {
            *dir = json!(root.join(text(dir)))
        }
        let ep = text(&p["params"]["expert_profile"]).to_string();
        if !ep.is_empty() && !Path::new(&ep).is_absolute() {
            p["params"]["expert_profile"] = json!(root.join(&ep));
        }
        p["port"] = json!(port);
        p["updated_at"] = json!(now());
    }
    data
}
pub fn ui(dir: &Path, key: &str, patch: Option<&V>) -> Result<V> {
    let path = dir.join("ui_state.json");
    let mut state = json!({"last_profile_id":null,"model_locks":{"ple_gguf":true,"pack":true,"native_dense_gguf":true},"theme":null,"api_key":key,"compat_share_port_enabled":true});
    let saved = read(&path, json!({}))?;
    for src in std::iter::once(&saved).chain(patch) {
        if let Some(locks) = src["model_locks"].as_object() {
            for (k, v) in locks {
                if v.is_boolean() {
                    state["model_locks"][k] = v.clone()
                }
            }
        }
        if src["compat_share_port_enabled"].is_boolean() {
            state["compat_share_port_enabled"] = src["compat_share_port_enabled"].clone()
        }
        if let Some(t) = src
            .get("theme")
            .filter(|v| v.is_null() || matches!(v.as_str(), Some("dark" | "light")))
        {
            state["theme"] = t.clone()
        }
        if let Some(id) = src.get("last_profile_id") {
            state["last_profile_id"] = if text(id).is_empty() {
                V::Null
            } else {
                json!(text(id))
            }
        }
        if let Some(k) = src.get("api_key") {
            state["api_key"] = json!(text(k))
        }
    }
    if patch.is_some() {
        write(path, &state)?
    }
    Ok(state)
}
impl Layout {
    pub fn edit(
        mut self,
        dir: &Path,
        action: &str,
        b: &V,
        port: u16,
        key: &str,
    ) -> Result<(u16, V)> {
        let mut id = text(&b["id"]).to_owned();
        let name = text(&b["name"]);
        let make_id = |prefix: &str| {
            format!(
                "{}-{}",
                prefix,
                &uuid::Uuid::new_v4().simple().to_string()[..8]
            )
        };
        let mut out = json!({});
        let mut toggle = false;
        let mut folder = false;
        let pos = self.profiles.iter().position(|p| p["id"] == id);
        let missing = || Ok((404, json!({"error":"未找到该配置"})));
        match action {
            "profiles" => {}
            "post_profiles" | "post_profiles_rename" => {
                if name.is_empty() {
                    return Err("配置名称不能为空".into());
                }
                if action == "post_profiles_rename" {
                    let Some(i) = pos else { return missing() };
                    self.profiles[i]["name"] = json!(name);
                    self.profiles[i]["updated_at"] = json!(now());
                } else {
                    if id.is_empty() {
                        id = make_id("profile")
                    }
                    let old = pos.map(|i| &self.profiles[i]).unwrap_or(&V::Null);
                    let fid = b.get("folder_id").unwrap_or(&old["folder_id"]);
                    let mut p = json!({"id":id,"name":name,"updated_at":now(),"exe":text(&b["exe"]),
 "port":b["port"].as_u64().or_else(||text(&b["port"]).parse().ok()).filter(|n|*n>0).unwrap_or(port as u64),
 "params":b.get("params").cloned().unwrap_or(json!({})),
 "lib_dirs":array(&b["lib_dirs"]).iter().map(text).filter(|s|!s.is_empty()).collect::<Vec<_>>(),
 "extra_args":b["extra_args"].as_str().unwrap_or(""),"env_text":b["env_text"].as_str().unwrap_or("")});
                    if self.folders.iter().any(|f| f["id"] == *fid) {
                        p["folder_id"] = fid.clone()
                    } else if old.get("folder_id").is_some() {
                        p["folder_id"] = json!("")
                    }
                    if let Some(i) = pos {
                        p["version_tag"] = old["version_tag"].clone();
                        self.profiles[i] = p
                    } else {
                        self.profiles.push(p)
                    }
                }
            }
            "delete_profile" => {
                let Some(i) = pos else { return missing() };
                self.profiles.remove(i);
                out["deleted"] = json!(id);
            }
            "post_profile_folders" => {
                folder = true;
                if b["action"] == "create" {
                    id = make_id("folder");
                    self.folders.push(json!({"id":id,"name":if name.is_empty(){"新建文件夹"}else{name},"updated_at":now(),"open":true}));
                    let at = b["insert_index"]
                        .as_u64()
                        .map(|i| i as usize)
                        .filter(|i| *i <= self.order.len())
                        .unwrap_or(0);
                    self.order.insert(at, format!("folder:{id}"));
                } else {
                    let Some(i) = self.folders.iter().position(|f| f["id"] == id) else {
                        return Ok((404, json!({"error":"未找到该文件夹"})));
                    };
                    match text(&b["action"]) {
                        "toggle" => {
                            toggle = true;
                            self.folders[i]["open"] = json!(b["open"].as_bool().unwrap_or(true));
                        }
                        "rename" => {
                            if name.is_empty() {
                                return Err("文件夹名称不能为空".into());
                            }
                            self.folders[i]["name"] = json!(name);
                            self.folders[i]["updated_at"] = json!(now());
                        }
                        "delete" => {
                            self.folders.remove(i);
                            out["deleted"] = json!(id);
                            let at = self
                                .order
                                .iter()
                                .position(|t| t == &format!("folder:{id}"))
                                .unwrap();
                            self.order.splice(
                                at..=at,
                                self.profiles
                                    .iter()
                                    .filter(|p| p["folder_id"] == id)
                                    .map(|p| format!("profile:{}", text(&p["id"]))),
                            );
                        }
                        _ => return Err("不支持的文件夹操作".into()),
                    }
                }
            }
            "post_profiles_layout" => {
                if let Some(m) = b["folder_members"].as_object() {
                    let mut rank = HashMap::new();
                    for (fid, items) in m {
                        if !self.folders.iter().any(|f| f["id"] == *fid) {
                            continue;
                        }
                        for (i, pid) in array(items).iter().enumerate() {
                            rank.entry(text(pid)).or_insert((fid, i));
                        }
                    }
                    for p in &mut self.profiles {
                        if let Some((fid, _)) = rank.get(text(&p["id"])) {
                            p["folder_id"] = json!(fid)
                        } else if p.get("folder_id").is_some() {
                            p["folder_id"] = json!("")
                        }
                    }
                    self.profiles
                        .sort_by_key(|p| rank.get(text(&p["id"])).map(|(_, i)| *i));
                }
                if b["root_order"].is_array() {
                    self.order = array(&b["root_order"])
                        .iter()
                        .map(|v| text(v).into())
                        .collect()
                }
            }
            _ => return Err("未知配置操作".into()),
        }
        if action != "profiles" {
            self.normalize();
            write(dir.join("profiles.json"), &json!(self.profiles))?;
            write(dir.join("profile_folders.json"), &self.layout())?;
            if action == "post_profiles" {
                out["ui_state"] = ui(dir, key, Some(&json!({"last_profile_id":id})))?
            }
            if out.get("deleted").is_none() && !id.is_empty() {
                let (kind, list) = if folder {
                    ("folder", &self.folders)
                } else {
                    ("profile", &self.profiles)
                };
                if let Some(v) = list.iter().find(|p| p["id"] == id) {
                    out[kind] = v.clone()
                }
            }
        }
        out["profile_layout"] = self.layout();
        if !toggle {
            out["profiles"] = V::Array(self.profiles)
        }
        Ok((200, out))
    }
}
