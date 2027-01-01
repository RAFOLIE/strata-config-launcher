//! Benchmark ownership stays with the management service, never with a WebView.
use crate::{config::text, engine::Engine};
use chrono::Utc;
use serde::Serialize;
use serde_json::{Value as V, json};
use std::{
    net::{Shutdown, TcpStream},
    path::Path,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};
use uuid::Uuid;

#[path = "benchmark_cards.rs"]
mod cards;
#[path = "benchmark_stream.rs"]
mod stream;

type Result<T> = std::result::Result<T, &'static str>;
type Manager = Arc<Mutex<Engine>>;
type Job = Arc<Mutex<Run>>;
pub enum Selection {
    Running,
    Load(u32),
    Conflict(V),
}
const TIMEOUT: Duration = Duration::from_millis(180_000);
const STAGES: [(&str, u64, &str); 4] = [
    (
        "conv",
        1200,
        "Explain how a B-tree differs from an LSM tree, with a worked example of each. About 600 words.",
    ),
    (
        "struct",
        2048,
        r#"Output a JSON array of 200 objects with no prose and no markdown code fences. Every object must have these exact keys and values in order: "id" (sequential integer 1..200), "status" ("active"), "region" ("us-east-1"), "role" ("worker"), "tier" ("standard"), "enabled" (true), "tags" (["prod","v1"]). Start immediately with [ and end with ]."#,
    ),
    ("prose", 1200, "Write an essay on the Odyssey."),
    ("prefill", 32, ""),
];

fn document(ctx: u64) -> (String, bool) {
    const SYLLABLES: [&str; 25] = [
        "ba", "ko", "ne", "tri", "su", "mx", "dh", "ra", "qu", "li", "vo", "ze", "pro", "net",
        "sync", "dat", "mon", "gw", "ssl", "rpc", "ftp", "smt", "ldap", "ntp", "x11",
    ];
    const WORDS: [&str; 20] = [
        "service", "gateway", "remote", "control", "protocol", "server", "agent", "daemon",
        "transfer", "session", "monitor", "relay", "name", "mail", "port", "bridge", "access",
        "message", "registry", "channel",
    ];
    let mut a = 20260910u32;
    let mut pick = |n: usize| {
        a = a.wrapping_add(0x6D2B79F5);
        let mut t = (a ^ (a >> 15)).wrapping_mul(1 | a);
        t = t.wrapping_add((t ^ (t >> 7)).wrapping_mul(61 | t)) ^ t;
        (((t ^ (t >> 14)) as u64 * n as u64) >> 32) as usize
    };
    let mut s = String::with_capacity(32800);
    while s.len() < 32700 {
        for _ in 0..3 + pick(3) {
            s.push_str(SYLLABLES[pick(25)]);
        }
        s.push_str(&format!(
            "\t\t{}/{}\t\t# {}",
            1 + pick(65535),
            if pick(2) == 0 { "tcp" } else { "udp" },
            WORDS[pick(20)]
        ));
        if pick(2) == 0 {
            s.push(' ');
            s.push_str(WORDS[pick(20)]);
        }
        s.push('\n');
    }
    s.truncate(32700);
    let short = (1..18000).contains(&ctx);
    if short {
        let target = (ctx * 72 / 100).saturating_sub(96).clamp(512, 16000);
        let limit = (target * 32700 / 16210) as usize;
        s.truncate(s[..limit].rfind('\n').unwrap_or(limit));
    }
    (s, short)
}

fn rank(speed: f64) -> V {
    let ranks = [
        (1000., "Speed of Light", "Physics would like a word."),
        (500., "Warp Drive", "Skipped the loading screen."),
        (250., "Sound Barrier", "You hear it after it’s done."),
        (120., "Afterburner", "Left the cloud behind."),
        (60., "Redline", "Fans up. Needle buried."),
        (30., "Agent Zero", "Licence to generate."),
        (0., "Night Shift", "Runs while you sleep."),
    ];
    let (level, (_, name, flavor)) = ranks
        .iter()
        .enumerate()
        .find(|(_, r)| speed >= r.0)
        .unwrap();
    json!({"name":name,"flavor":flavor,"level":7-level})
}

#[derive(Default, Clone)]
pub(crate) struct Model {
    name: String,
    native: String,
    ctx: u64,
    build: String,
}
impl Model {
    pub(crate) fn from_launch(cfg: &V, b: &V) -> Self {
        let exe = text(&cfg["exe"]);
        let version =
            regex::Regex::new(r"(?i)(?:^|[/\\])v(\d{1,3})[._](\d{1,3})(?:[._/\\-]|$)").unwrap();
        let build = version
            .captures(exe)
            .map(|c| format!("v{}.{}", &c[1], &c[2]))
            .unwrap_or_default();
        Self {
            name: text(&cfg["model_name"]).into(),
            native: text(&b["params"]["native"]).into(),
            ctx: number(&b["params"]["max_context"]),
            build,
        }
    }
}
fn number(v: &V) -> u64 {
    v.as_u64().or_else(|| v.as_str()?.parse().ok()).unwrap_or(0)
}

struct Target {
    pid: u32,
    port: u16,
    key: String,
    model: String,
    public: V,
}
fn target(manager: &Manager) -> Result<Target> {
    let mut e = manager.lock().unwrap();
    let status = e.status();
    if status["running"] != true {
        return Err("请先启动引擎，再开始测速。");
    }
    if status["api_ready"] != true {
        return Err("引擎正在加载，请等 API 就绪后重试。");
    }
    let model = e.benchmark_model.clone();
    drop(e);
    let h = &status["health"];
    let id = text(&h["model"]);
    let id = if id.is_empty() { &model.name } else { id };
    let ctx = [
        &h["max_context"],
        &h["ctx"],
        &h["n_ctx"],
        &h["context_length"],
    ]
    .into_iter()
    .map(number)
    .find(|&n| n > 0)
    .unwrap_or(model.ctx);
    let key = text(&status["api_key"]).trim().to_owned();
    let (name, quant) = cards::model_label(id, &model.native, &key);
    let public = json!({"model":name,"quant":quant,"build":model.build,"ctx":ctx});
    Ok(Target {
        pid: number(&status["pid"]) as u32,
        port: number(&status["port"]) as u16,
        key,
        model: id.into(),
        public,
    })
}

#[derive(Default, Clone, Serialize)]
struct Row {
    id: &'static str,
    kind: &'static str,
    state: &'static str,
    max_tokens: u64,
    started_at: i64,
    first_token_at: Option<i64>,
    last_token_at: Option<i64>,
    chars: u64,
    tokens: u64,
    n: u64,
    live_tps: f64,
    tps: f64,
    pct: u64,
    draft_n: u64,
    draft_accepted: u64,
    est: bool,
    shortened: bool,
    #[serde(skip)]
    chunks: u64,
}
fn rows() -> [Row; 4] {
    STAGES.map(|(id, max_tokens, _)| Row {
        id,
        max_tokens,
        state: "waiting",
        kind: if id == "prefill" { "read" } else { "write" },
        ..Default::default()
    })
}
fn tenth(v: f64) -> f64 {
    (v * 10.).round() / 10.
}
impl Row {
    fn content(&mut self, chars: u64, now: i64) {
        if chars == 0 {
            return;
        }
        self.chars += chars;
        self.chunks += 1;
        let first = *self.first_token_at.get_or_insert(now);
        self.last_token_at = Some(now);
        self.tokens = if self.chars < 6 * self.chunks {
            self.chunks
        } else if self.id == "struct" {
            (self.chars * 2).div_ceil(5)
        } else {
            self.chars.div_ceil(4)
        };
        if now > first {
            self.live_tps = tenth(self.tokens as f64 * 1000. / (now - first) as f64);
        }
        self.pct = (self.tokens * 100 / self.max_tokens).min(99);
    }
    fn finish(&mut self, t: &V, u: &V, prompt_est: u64) -> Result<()> {
        let read = self.kind == "read";
        let (speed, count, usage) = if read {
            ("prompt_per_second", "prompt_n", "prompt_tokens")
        } else {
            ("predicted_per_second", "predicted_n", "completion_tokens")
        };
        self.n = [
            number(&t[count]),
            number(&u[usage]),
            if read { prompt_est } else { self.tokens },
        ]
        .into_iter()
        .find(|&n| n > 0)
        .unwrap_or(0);
        let raw = if let Some(rate) = t[speed].as_f64().filter(|n| *n > 0. && *n < 1e12) {
            rate
        } else {
            self.est = true;
            let first = self.first_token_at.unwrap_or(0);
            let ms = if read {
                first - self.started_at
            } else {
                self.last_token_at.unwrap_or(0) - first
            };
            if ms <= 0 || self.n == 0 {
                return Err("引擎未返回有效计时，无法计算速度。");
            }
            self.n as f64 * 1000. / ms as f64
        };
        self.tps = if read { raw.round() } else { tenth(raw) };
        self.tokens = self.n;
        self.draft_n = number(&t["draft_n"]);
        self.draft_accepted = number(&t["draft_n_accepted"]).min(self.draft_n);
        self.pct = 100;
        self.state = "done";
        Ok(())
    }
}

struct Run {
    id: Uuid,
    state: &'static str,
    loading: bool,
    error: &'static str,
    target: V,
    stages: [Row; 4],
    report: V,
    socket: Option<TcpStream>,
}
impl Run {
    fn snapshot(&self) -> V {
        let mut eta = 0.;
        let mut writing = 70.;
        for r in &self.stages {
            if r.state == "done" {
                if r.kind == "write" {
                    writing = r.tps.max(1.)
                }
                continue;
            }
            let live = r.tokens >= 16 && r.live_tps > 0.;
            if live && r.kind == "write" {
                writing = r.live_tps;
            }
            let seconds = if live {
                r.max_tokens.saturating_sub(r.tokens) as f64 / r.live_tps
            } else if r.kind == "read" {
                10.
            } else {
                r.max_tokens as f64 / writing
            };
            eta += seconds.min(180.);
        }
        json!({
            "job_id": self.id.to_string(), "state": self.state, "error": self.error,
            "target": self.target, "stages": self.stages, "report": self.report, "loading": self.loading,
            "percent": self.stages.iter().map(|s|s.pct).sum::<u64>() / STAGES.len() as u64,
            "eta_ms": if self.state=="running" { (eta*1000.) as u64 } else { 0 }
        })
    }
    fn halt(&mut self, state: &'static str, error: &'static str) {
        self.state = state;
        self.loading = false;
        self.error = error;
        if let Some(s) = self.socket.take() {
            let _ = s.shutdown(Shutdown::Both);
        }
        for r in &mut self.stages {
            if r.state == "running" {
                r.state = state;
            }
        }
    }
    fn active(&self) -> Result<()> {
        if self.state == "running" {
            Ok(())
        } else {
            Err("测速已停止")
        }
    }
}

#[derive(Default)]
pub struct Benchmark {
    current: Mutex<Option<Job>>,
    renderer: Mutex<()>,
}
impl Benchmark {
    pub fn status(&self, manager: &Manager) -> V {
        if let Some(job) = self.current.lock().unwrap().clone() {
            return job.lock().unwrap().snapshot();
        }
        let (info, message) = match target(manager) {
            Ok(t) => (t.public, ""),
            Err(e) => (V::Null, e),
        };
        json!({"state":"idle","stages":rows(),"percent":0,"eta_ms":0,"target":info,"error":message})
    }
    pub fn start(
        &self,
        manager: &Manager,
        prepare: impl FnOnce() -> Result<Selection>,
    ) -> Result<V> {
        let mut current = self.current.lock().unwrap();
        if current
            .as_ref()
            .is_some_and(|j| j.lock().unwrap().state == "running")
        {
            return Err("已有测速任务正在运行。");
        }
        // Reserve this slot before touching any model. Concurrent starts may
        // not switch engines out from under an existing run.
        let (pid, ready) = match prepare()? {
            Selection::Conflict(body) => return Ok(body),
            Selection::Running => {
                let t = target(manager)?;
                (t.pid, Some(t))
            }
            Selection::Load(pid) => (pid, None),
        };
        let id = Uuid::new_v4();
        let job = Arc::new(Mutex::new(Run {
            id,
            state: "running",
            error: "",
            loading: ready.is_none(),
            target: ready.as_ref().map_or(V::Null, |t| t.public.clone()),
            stages: rows(),
            report: V::Null,
            socket: None,
        }));
        let worker = job.clone();
        let engine = manager.clone();
        std::thread::Builder::new()
            .name("benchmark".into())
            .spawn(move || {
                let result = match ready {
                    Some(t) => Ok(t),
                    None => wait_for_model(&worker, &engine, pid),
                }
                .and_then(|t| execute(&worker, &t, &engine));
                if let Err(message) = result {
                    let mut run = worker.lock().unwrap();
                    if run.state == "running" {
                        run.halt("error", message)
                    }
                }
            })
            .map_err(|_| "无法启动测速任务。")?;
        *current = Some(job);
        Ok(json!({"job_id":id.to_string()}))
    }
    pub fn stop(&self, data: &V) -> Result<V> {
        let current = self.current.lock().unwrap();
        let mut run = current
            .as_ref()
            .ok_or("当前没有测速任务。")?
            .lock()
            .unwrap();
        if data
            .get("job_id")
            .is_some_and(|id| id != &run.id.to_string())
        {
            return Err("测速任务已变更，请刷新。");
        }
        if run.state == "running" {
            run.halt("stopped", "");
        }
        Ok(run.snapshot())
    }
    pub fn card(&self, base: &Path, data: &V) -> Result<V> {
        let job = self
            .current
            .lock()
            .unwrap()
            .clone()
            .ok_or("请先完成测速。")?;
        let report = job.lock().unwrap().report.clone();
        // The browser may round-trip 120.0 as 120. Use its timestamp only to
        // identify the result. No client-supplied labels or paths reach the CLI.
        if report.is_null() || data["report"]["at"] != report["at"] {
            return Err("成绩已更新，请重新打开测速窗口。");
        }
        let _guard = self.renderer.try_lock().map_err(|_| "正在生成卡片。")?;
        cards::render(base, report, data)
    }
}

fn wait_for_model(job: &Job, manager: &Manager, pid: u32) -> Result<Target> {
    // Model loading is independent of the per-stage generation deadline.
    let deadline = Instant::now() + Duration::from_secs(600);
    loop {
        job.lock().unwrap().active()?;
        if manager.lock().unwrap().pid() != Some(pid) {
            return Err("所选引擎已退出或被切换，未继续测速。");
        }
        if let Ok(t) = target(manager) {
            if t.pid != pid {
                return Err("引擎已切换，请重新选择配置。");
            }
            let mut run = job.lock().unwrap();
            run.active()?;
            run.loading = false;
            run.target = t.public.clone();
            return Ok(t);
        }
        if Instant::now() >= deadline {
            return Err("模型加载超过 10 分钟，已取消测速。请检查引擎状态。");
        }
        std::thread::sleep(Duration::from_millis(750));
    }
}

fn execute(job: &Job, t: &Target, manager: &Manager) -> Result<()> {
    for (i, (id, limit, prompt)) in STAGES.iter().copied().enumerate() {
        if manager.lock().unwrap().pid() != Some(t.pid) {
            return Err("引擎已切换或已停止。");
        }
        let mut shortened = false;
        let mut prompt_est = 16210;
        let input = if id == "prefill" {
            let (body, short) = document(number(&t.public["ctx"]));
            shortened = short;
            prompt_est = (body.len() * 16210 / 32700) as u64;
            format!(
                "Document {}:\n{body}\n\nIn one sentence, what is this document?",
                Utc::now().timestamp_millis()
            )
        } else {
            prompt.to_owned()
        };
        let mut body = json!({
            "model": t.model, "stream": true, "stream_options": {"include_usage": true},
            "enable_thinking": false, "chat_template_kwargs": {"enable_thinking": false},
            "temperature": if matches!(id,"conv"|"prose") { 0.6 } else { 0.0 },
            "max_tokens": limit, "messages": [{"role":"user","content":input}]
        });
        if id == "struct" {
            body["presence_penalty"] = json!(0);
        }
        let start = Instant::now();
        let mut row = job.lock().unwrap().stages[i].clone();
        row.started_at = Utc::now().timestamp_millis();
        row.shortened = shortened;
        row.state = "running";
        {
            let mut r = job.lock().unwrap();
            r.active()?;
            r.stages[i] = row.clone();
        }
        let (timings, usage) = stream::request(job, t, &mut body, start + TIMEOUT, |chars| {
            row.content(chars, row.started_at + start.elapsed().as_millis() as i64);
            let mut r = job.lock().unwrap();
            r.active()?;
            r.stages[i] = row.clone();
            Ok(())
        })?;
        row.finish(&timings, &usage, prompt_est)?;
        let mut run = job.lock().unwrap();
        run.active()?;
        run.socket = None;
        run.stages[i] = row;
    }
    let mut report = t.public.clone();
    cards::hardware(&mut report, &t.key);
    let mut run = job.lock().unwrap();
    run.active()?;
    let top = run.stages[..3].iter().map(|s| s.tps).fold(0.0, f64::max);
    report["at"] = json!(Utc::now().timestamp_millis());
    report["top_writing_tps"] = json!(top);
    report["rank"] = rank(top);
    for r in &run.stages {
        report["rows"][r.id] = json!(r);
    }
    run.report = report;
    run.state = "done";
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reference_corpus_and_context_limits() {
        let (full, short) = document(18000);
        assert!(!short);
        assert_eq!(full.len(), 32700);
        // Rolling checksum of the independent JavaScript Mulberry32 reference.
        assert_eq!(
            full.bytes()
                .fold(0u32, |a, b| a.wrapping_mul(31).wrapping_add(b.into())),
            948373583
        );
        assert_eq!(document(0).0, full);
        let (clipped, short) = document(8192);
        assert!(short);
        assert_eq!(clipped.len(), 11673);
        assert_eq!(&full[..clipped.len()], clipped);
        assert_eq!(full.as_bytes()[clipped.len()], b'\n');
        assert!(document(1).0.len() < 1100);
    }

    #[test]
    fn rank_cutoffs() {
        for (i, v) in [30., 60., 120., 250., 500., 1000.].into_iter().enumerate() {
            assert_eq!(rank(v - 0.1)["level"], i + 1);
            assert_eq!(rank(v)["level"], i + 2);
        }
    }

    #[test]
    fn exact_counts_override_live_estimates() {
        let mut row = rows()[1].clone();
        row.content(0, 10);
        row.content(40, 100);
        assert_eq!(row.tokens, 16);
        row.content(10, 600);
        assert_eq!(row.live_tps, 40.);
        row.finish(&json!({"predicted_per_second":83.47,"predicted_n":0,"draft_n":100,"draft_n_accepted":78}),&json!({"completion_tokens":31}),0).unwrap();
        assert_eq!(
            (row.tps, row.n, row.draft_accepted, row.est),
            (83.5, 31, 78, false)
        );
        let mut read = rows()[3].clone();
        read.started_at = 100;
        read.content(3, 600);
        read.finish(&V::Null, &json!({"prompt_tokens":1800}), 0)
            .unwrap();
        assert_eq!((read.tps, read.n, read.est), (3600., 1800, true));
        let mut write = rows()[0].clone();
        write.content(1, 20);
        write.content(2, 520);
        write
            .finish(&json!({"predicted_n":80}), &V::Null, 0)
            .unwrap();
        assert_eq!((write.tps, write.est), (160., true));
    }
}
