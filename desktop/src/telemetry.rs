use crate::actions::output;
use regex::Regex;
use serde_json::{Value as V, json};
use std::{
    fs::File,
    io::{BufRead, BufReader},
    path::Path,
    process::Command,
    sync::LazyLock,
};

pub(crate) fn gpu() -> V {
    let result=output(Command::new("nvidia-smi.exe").args(["--query-gpu=name,memory.total,memory.used,memory.free,utilization.gpu,temperature.gpu,driver_version","--format=csv,noheader,nounits"]),5);
    let r = match result {
        Ok(r) => r,
        Err(e) => return json!({"error":e}),
    };
    let s = String::from_utf8_lossy(&r.stdout);
    let fields = s
        .lines()
        .next()
        .unwrap_or_default()
        .split(',')
        .map(str::trim)
        .collect::<Vec<_>>();
    if fields.len() < 7 {
        return json!({"error":"无法读取显卡状态"});
    }
    let num = |i: usize| fields[i].parse::<u64>().ok();
    json!({"name":fields[0],"vram_total_mib":num(1),"vram_used_mib":num(2),"vram_free_mib":num(3),"gpu_util_pct":num(4),"temp_c":num(5),"driver":fields[6]})
}
fn round(v: f64) -> f64 {
    (v * 100.).round_ties_even() / 100.
}
fn percent(a: u64, b: u64) -> f64 {
    if b == 0 {
        0.
    } else {
        round(100. * a as f64 / b as f64)
    }
}
const KEYS: [&str; 6] = [
    "prefill_tok_s",
    "decode_tok_s",
    "prefix_reuse_pct",
    "expert_hit_pct",
    "pcie_routed_pct",
    "active_k_mean",
];
#[derive(Default)]
struct Stats {
    count: u64,
    accepted: u64,
    offered: u64,
    sums: [f64; 6],
    counts: [u64; 6],
}
impl Stats {
    fn push(&mut self, v: &V) {
        if v.is_null() {
            return;
        }
        self.count += 1;
        self.accepted += v["draft_accepted"].as_u64().unwrap_or(0);
        self.offered += v["draft_offered"].as_u64().unwrap_or(0);
        for (i, k) in KEYS.iter().enumerate() {
            if let Some(n) = v[*k].as_f64() {
                self.sums[i] += n;
                self.counts[i] += 1
            }
        }
    }
}
fn summary(input: impl BufRead) -> V {
    static PROMPT: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"strata serve: prompt (\d+) tokens = (\d+) reused \+ (\d+)(?: of (\d+))? read in ([0-9.]+) ms \(([0-9.]+) tok/s\), (\d+) generated in ([0-9.]+) ms \(([0-9.]+) tok/s\), drafts accepted (\d+) of (\d+), (\d+) checkpoints").unwrap()
    });
    static HIT: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"decode expert cache hit rate: ([0-9.]+)% \((\d+) hits / (\d+) lookups\)(?:; (\d+) more read by the GPU over PCIe.*? \(([0-9.]+)%)?").unwrap()
    });
    static ACTIVE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"v11 MoE active_k_mean=([0-9.]+) \(\d+ active / \d+ layer-tokens, cap=(\d+)\)")
            .unwrap()
    });
    let mut stats = Stats::default();
    let mut last = V::Null;
    for line in input.split(b'\n').map_while(std::result::Result::ok) {
        let line = String::from_utf8_lossy(&line);
        if let Some(c) = PROMPT.captures(&line) {
            stats.push(&last);
            let n = |i: usize| c[i].parse::<u64>().unwrap_or_default();
            let f = |i: usize| c[i].parse::<f64>().ok();
            last = json!({"prompt_tokens":n(1),"reused_tokens":n(2),"prefix_reuse_pct":percent(n(2),n(1)),"fresh_tokens":n(3),"prompt_ms":f(5),"prefill_tok_s":f(6),"generated_tokens":n(7),"decode_ms":f(8),"decode_tok_s":f(9),"draft_accepted":n(10),"draft_offered":n(11),"mtp_accept_pct":percent(n(10),n(11)),"checkpoints":n(12),"expert_hit_pct":null,"pcie_routed_pct":0.0,"active_k_mean":null,"active_k_cap":null});
        } else if !last.is_null() {
            if let Some(c) = HIT.captures(&line) {
                last["expert_hit_pct"] = json!(c[1].parse::<f64>().ok());
                last["expert_hits"] = json!(c[2].parse::<u64>().ok());
                last["expert_lookups"] = json!(c[3].parse::<u64>().ok());
                if let Some(x) = c.get(5) {
                    last["pcie_routed_pct"] = json!(x.as_str().parse::<f64>().ok())
                }
            } else if let Some(c) = ACTIVE.captures(&line) {
                last["active_k_mean"] = json!(c[1].parse::<f64>().ok());
                last["active_k_cap"] = json!(c[2].parse::<u64>().ok());
            }
        }
    }
    stats.push(&last);
    if stats.count == 0 {
        return json!({"count":0});
    }
    let mut result = json!({"count":stats.count,"last":last,"overall_mtp_accept_pct":percent(stats.accepted,stats.offered)});
    for (i, k) in KEYS.iter().enumerate() {
        result[format!("avg_{k}")] =
            json!((stats.counts[i] > 0).then(|| round(stats.sums[i] / stats.counts[i] as f64)))
    }
    result
}
pub fn telemetry(base: &Path, root: &Path) -> V {
    let mut logs = json!({});
    for path in [
        base.join("logs/launcher-last.log"),
        root.join("install/strata-qwen4-35b-a3b-ud-q8_k_xl.log"),
        root.join("install/strata-qwen4-35b-a3b-ud-q4_k_m.log"),
    ] {
        if let Ok(file) = File::open(&path) {
            logs[path.file_name().unwrap().to_str().unwrap()] = summary(BufReader::new(file))
        }
    }
    json!({"gpu":gpu(),"logs":logs})
}
#[test]
fn summary_test() {
    let sample=b"strata serve: prompt 200 tokens = 100 reused + 100 read in 2 ms (50000 tok/s), 6 generated in 30 ms (200 tok/s), drafts accepted 3 of 4, 5 checkpoints\ndecode expert cache hit rate: 95.5% (955 hits / 1000 lookups)\n";
    let v = summary(&sample[..]);
    assert_eq!(v["avg_prefix_reuse_pct"], 50.0);
    assert_eq!(v["avg_expert_hit_pct"], 95.5);
    assert_eq!(v["overall_mtp_accept_pct"], 75.0);
}
