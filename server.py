"""Strata配置启动器 — Local web UI to select Strata engines, edit args, manage saved profiles, and hot-swap Desktop models."""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
CONFIG_DIR = HERE / "config"
CONFIG_DIR.mkdir(parents=True, exist_ok=True)
PROFILES_PATH = CONFIG_DIR / "profiles.json"
SCAN_DIRS_PATH = CONFIG_DIR / "scan_dirs.json"
UI_STATE_PATH = CONFIG_DIR / "ui_state.json"
DEFAULT_UI_STATE: dict[str, Any] = {
    "last_profile_id": None,
    "model_locks": {"ple_gguf": True, "pack": True, "native_dense_gguf": True},
    "theme": None,
}
DEFAULT_SCAN_DIRS: list[str] = []
LOG_DIR = HERE / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
LAST_LOG_PATH = LOG_DIR / "launcher-last.log"

STRATA_ROOT = Path(os.environ.get("STRATA_ROOT") or (Path.home() / "AppData" / "Local" / "Strata"))
STRATA_INSTALL_DIR = STRATA_ROOT / "install"
STRATA_INSTALL_CFG = STRATA_INSTALL_DIR / "strata-qwen4-35b-a3b-ud-q8_k_xl.json"
ACTIVE_CONTROL_JSON = STRATA_ROOT / "components" / "control" / "active.json"
STRATA_DESKTOP_LNK = Path.home() / "Desktop" / "Strata.lnk"
STRATA_DESKTOP_EXE = Path(os.environ.get("STRATA_DESKTOP_EXE") or "") if os.environ.get("STRATA_DESKTOP_EXE") else None
STRATA_HOST_DEFAULT_PORT = int(os.environ.get("STRATA_HOST_PORT") or "47831")
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def discover_desktop_host_port() -> int | None:
    """Find the actual loopback port where Strata Desktop's Node host server listens."""
    candidates: list[int] = []
    if os.name == "nt":
        ps = (
            "$ids = @(Get-CimInstance Win32_Process | "
            "Where-Object { $_.Name -eq 'node.exe' -and $_.CommandLine -like '*host*server*index.mjs*' } | "
            "Select-Object -ExpandProperty ProcessId); "
            "if ($ids) { "
            "  @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | "
            "  Where-Object { $_.LocalAddress -eq '127.0.0.1' -and ($ids -contains $_.OwningProcess) } | "
            "  Select-Object -ExpandProperty LocalPort | Sort-Object -Unique) | ConvertTo-Json -Compress "
            "} else { '[]' }"
        )
        try:
            res = subprocess.run(["pwsh", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=6, creationflags=_NO_WINDOW)
            raw = (res.stdout or "").strip()
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, int):
                    candidates.append(parsed)
                elif isinstance(parsed, list):
                    for p in parsed:
                        if isinstance(p, int):
                            candidates.append(p)
        except Exception:
            pass

    for fallback in (STRATA_HOST_DEFAULT_PORT, 47831, 8791):
        if fallback not in candidates:
            candidates.append(fallback)

    for port in candidates:
        try:
            _desktop_api("GET", "/api/native", port=port, timeout=1.5)
            return port
        except Exception:
            continue
    return None
DEFAULT_LIB_DIRS = [
    str(STRATA_ROOT / "custom" / "q4_lite-4090"),
    str(STRATA_ROOT / "components" / "shapes" / "q4_lite" / "engine" / "0.1.84-windows-x86_64-cuda-cuda13"),
]

SCAN_ENGINE_ROOTS = [
    ("官方引擎 (Shapes)", STRATA_ROOT / "components" / "shapes" / "q4_lite" / "engine"),
    ("官方引擎 (Base)", STRATA_ROOT / "components" / "engine"),
    ("自定义引擎", STRATA_ROOT / "custom"),
]
for _extra in (os.environ.get("STRATA_EXTRA_ENGINE_DIRS") or "").split(";"):
    _extra = _extra.strip()
    if _extra:
        SCAN_ENGINE_ROOTS.append(("自定义目录", Path(_extra)))
_tel_env = (os.environ.get("STRATA_TELEMETRY_DIR") or "").strip()
OPT4090_DIR = Path(_tel_env) if _tel_env else None
CALIBRATED_PATH = (OPT4090_DIR / "v12_calibrated_profiles.json") if OPT4090_DIR else (CONFIG_DIR / "calibrated_profiles.json")

HOST = "127.0.0.1"
PORT = 8787


class ProcessManager:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.proc: subprocess.Popen[str] | None = None
        self.profile_id: str | None = None
        self.profile_name: str | None = None
        self.started_at: str | None = None
        self.command: list[str] = []
        self.log_handle: Any = None

    def status(self) -> dict[str, Any]:
        with self.lock:
            running = self.proc is not None and self.proc.poll() is None
            exit_code = None
            if self.proc is not None and not running:
                exit_code = self.proc.returncode
            return {
                "running": running,
                "pid": self.proc.pid if running and self.proc else None,
                "exit_code": exit_code,
                "profile_id": self.profile_id,
                "profile_name": self.profile_name,
                "started_at": self.started_at,
                "command": " ".join(_quote_arg(x) for x in self.command),
            }

    def start(self, profile: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                raise RuntimeError(f"已有进程正在运行 (PID {self.proc.pid})，请先停止。")
            exe = str(profile.get("exe", "")).strip()
            if not exe or not Path(exe).is_file():
                raise ValueError(f"找不到引擎可执行文件: {exe}")

            args = build_cli_args(profile)
            cmd = [exe, "--serve", *args]

            env = os.environ.copy()
            # Prepend engine dir + configured lib_dirs so CUDA DLLs resolve reliably.
            path_parts = [str(Path(exe).parent)]
            for d in profile.get("lib_dirs", []) or []:
                ds = str(d).strip()
                if ds and Path(ds).is_dir() and ds not in path_parts:
                    path_parts.append(ds)
            env["PATH"] = os.pathsep.join(path_parts + [env.get("PATH", "")])

            extra_env = parse_env_text(str(profile.get("env_text", "")))
            env.update(extra_env)

            if self.log_handle:
                try:
                    self.log_handle.close()
                except OSError:
                    pass
            self.log_handle = open(LAST_LOG_PATH, "w", encoding="utf-8", errors="replace")
            header = f"[Strata配置启动器 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Starting: {' '.join(_quote_arg(x) for x in cmd)}\n"
            if extra_env:
                header += f"[Strata配置启动器] Extra env: {extra_env}\n"
            self.log_handle.write(header)
            self.log_handle.flush()

            cwd = str(Path(exe).parent)
            creationflags = 0
            if os.name == "nt":
                creationflags = subprocess.CREATE_NO_WINDOW

            self.proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=env,
                stdout=self.log_handle,
                stderr=subprocess.STDOUT,
                text=True,
                creationflags=creationflags,
            )
            self.profile_id = profile.get("id")
            self.profile_name = profile.get("name")
            self.started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self.command = cmd
            return {
                "running": True,
                "pid": self.proc.pid,
                "profile_name": self.profile_name,
                "command": " ".join(_quote_arg(x) for x in cmd),
            }

    def stop(self) -> dict[str, Any]:
        with self.lock:
            if self.proc is None or self.proc.poll() is not None:
                return {"stopped": False, "message": "当前没有运行中的进程"}
            pid = self.proc.pid
            try:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=3)
            finally:
                if self.log_handle:
                    try:
                        self.log_handle.write(f"\n[Strata配置启动器 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Stopped PID {pid}\n")
                        self.log_handle.flush()
                        self.log_handle.close()
                    except OSError:
                        pass
                    self.log_handle = None
            return {"stopped": True, "pid": pid}


PM = ProcessManager()
SERVER_REF: ThreadingHTTPServer | None = None


def _quote_arg(s: str) -> str:
    if not s:
        return '""'
    if any(ch in s for ch in (' ', '\t', '"')):
        return '"' + s.replace('"', '\\"') + '"'
    return s


def parse_env_text(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


def parse_extra_args(text: str) -> list[str]:
    text = (text or "").strip()
    if not text:
        return []
    tokens: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        try:
            tokens.extend(shlex.split(s, posix=False))
        except ValueError:
            tokens.extend(s.split())
    return [t.strip('"') if len(t) >= 2 and t[0] == '"' and t[-1] == '"' else t for t in tokens]


def build_cli_args(profile: dict[str, Any]) -> list[str]:
    p = profile.get("params", {}) or {}
    args: list[str] = []

    def add_kv(flag: str, key: str) -> None:
        val = str(p.get(key, "") or "").strip()
        if val:
            args.extend([flag, val])

    add_kv("--pack", "pack")
    add_kv("--native", "native")
    add_kv("--native-dense-gguf", "native_dense_gguf")
    add_kv("--ple-gguf", "ple_gguf")
    add_kv("--ple-io", "ple_io")
    add_kv("--ple-row-cache", "ple_row_cache")
    add_kv("--expert-profile", "expert_profile")
    add_kv("--expert-cache", "expert_cache")
    add_kv("--prefill", "prefill")
    add_kv("--kv", "kv")
    if p.get("vision"):
        args.append("--vision")
    add_kv("--max-context", "max_context")
    add_kv("--kv-resident", "kv_resident")
    add_kv("--kv-mode", "kv_mode")
    add_kv("--rope-scaling", "rope_scaling")
    add_kv("--rope-scale", "rope_scale")
    add_kv("--expert-topk", "expert_topk")
    add_kv("--moe-norm-mode", "moe_norm_mode")
    add_kv("--moe-adaptive-topk", "moe_adaptive_topk")
    add_kv("--vram-reserve-mib", "vram_reserve_mib")
    if p.get("mtp_enabled") and str(p.get("mtp_path", "") or "").strip():
        args.extend(["--mtp", str(p["mtp_path"]).strip()])
        add_kv("--spec", "spec")
    else:
        add_kv("--spec", "spec")

    args.extend(parse_extra_args(str(profile.get("extra_args", ""))))
    return args


def scan_engines() -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for group, root in SCAN_ENGINE_ROOTS:
        if not root.exists():
            continue
        for exe in sorted(root.rglob("strata.exe")):
            key = str(exe.resolve()).lower()
            if key in seen:
                continue
            seen.add(key)
            stat = exe.stat()
            parent = exe.parent
            label = parent.name
            meta = ""
            ver_json = parent / "version.json"
            comp_json = parent / "engine-component.json"
            if ver_json.is_file():
                try:
                    d = json.loads(ver_json.read_text(encoding="utf-8"))
                    label = f"{d.get('version', parent.name)} ({d.get('commit', '')})".strip()
                    meta = d.get("release", "")
                except Exception:
                    pass
            elif comp_json.is_file():
                try:
                    d = json.loads(comp_json.read_text(encoding="utf-8"))
                    label = f"{d.get('id', 'strata')} {d.get('version', parent.name)}"
                    meta = d.get("build_id", "")
                except Exception:
                    pass
            has_cuda = (parent / "cublas64_13.dll").is_file()
            found.append({
                "group": group,
                "label": label,
                "meta": meta,
                "path": str(exe),
                "dir": str(parent),
                "size_mb": round(stat.st_size / (1024 * 1024), 1),
                "mtime": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
                "has_cuda_dll": has_cuda,
            })
    return found


def _asset_label(path: Path) -> str:
    try:
        if path.is_file():
            sz = path.stat().st_size
            if sz >= 1024 ** 3:
                return f"{path.name} · {sz / (1024 ** 3):.1f} GB"
            if sz >= 1024 ** 2:
                return f"{path.name} · {sz / (1024 ** 2):.1f} MB"
            return f"{path.name} · {sz / 1024:.0f} KB"
    except OSError:
        pass
    return path.name


def _add_unique(items: list[str], seen: set[str], meta: dict[str, str], path: Path) -> None:
    s = str(path)
    key = s.lower()
    if key in seen:
        return
    seen.add(key)
    items.append(s)
    meta[s] = _asset_label(path)


def load_scan_dirs() -> list[str]:
    if SCAN_DIRS_PATH.is_file():
        try:
            data = json.loads(SCAN_DIRS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                cleaned = [str(x).strip() for x in data if str(x).strip()]
                if cleaned:
                    return cleaned
        except Exception:
            pass
    return list(DEFAULT_SCAN_DIRS)


def save_scan_dirs(dirs: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for d in dirs:
        s = str(d).strip()
        if not s:
            continue
        k = s.lower()
        if k not in seen:
            seen.add(k)
            out.append(s)
    SCAN_DIRS_PATH.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


def pick_folder_dialog() -> str:
    if os.name != "nt":
        return ""
    code = (
        "import tkinter as tk; from tkinter import filedialog; "
        "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True); "
        "p = filedialog.askdirectory(title='选择要添加的模型文件夹'); "
        "print(p or '')"
    )
    res = subprocess.run([os.sys.executable, "-c", code], capture_output=True, text=True, timeout=120, creationflags=_NO_WINDOW)
    return (res.stdout or "").strip().replace("/", "\\")


def scan_assets(root_dirs: str | list[str] | None = None) -> dict[str, Any]:
    if isinstance(root_dirs, str):
        roots = [Path(root_dirs.strip())] if root_dirs.strip() else [Path(d) for d in load_scan_dirs()]
    elif isinstance(root_dirs, list):
        roots = [Path(str(d).strip()) for d in root_dirs if str(d).strip()]
    else:
        roots = [Path(d) for d in load_scan_dirs()]

    packs: list[str] = []
    models: list[str] = []
    ple_ggufs: list[str] = []
    profiles: list[str] = []
    mtp_dirs: list[str] = []
    meta: dict[str, str] = {}
    s_packs: set[str] = set()
    s_models: set[str] = set()
    s_ple: set[str] = set()
    s_prof: set[str] = set()
    s_mtp: set[str] = set()

    for root in roots:
        if not root.is_dir():
            continue
        packs_dir = root / "packs"
        if packs_dir.is_dir():
            for p in sorted(packs_dir.iterdir()):
                if p.is_dir():
                    _add_unique(packs, s_packs, meta, p)
        # Also detect any direct pack folder containing a tokenizer/ subdirectory
        for tok in sorted(root.rglob("tokenizer")):
            if tok.is_dir() and tok.parent.is_dir():
                _add_unique(packs, s_packs, meta, tok.parent)

        for f in sorted(root.rglob("*.gguf")):
            name = f.name.lower()
            parts_lower = [pt.lower() for pt in f.parts]
            # Skip vision projectors and MTP draft weights inside mtp* folders.
            if "mmproj" in name or any(pt == "mtp-rt" or pt.startswith("mtp-") for pt in parts_lower[:-1]):
                continue
            is_trunk = name.startswith("trunk") or "trunk40" in name
            is_ple = (not is_trunk) and (
                "engram" in name
                or bool(re.search(r"(^|[-_.])ple([-_.]|$)", name))
                or "00002-of-00002" in name
            )
            is_raw_shard1 = (not is_trunk) and (not is_ple) and bool(re.search(r"-00001-of-\d+", name))
            if is_ple:
                _add_unique(ple_ggufs, s_ple, meta, f)
            elif is_raw_shard1:
                # Raw Hugging Face split shard 1 is only for pack preparation, not direct serving.
                continue
            else:
                _add_unique(models, s_models, meta, f)

        for f in sorted(root.rglob("expert-profile*.bin")):
            _add_unique(profiles, s_prof, meta, f)
        for d in sorted(root.rglob("mtp*")):
            if d.is_dir() and (d.name.lower() == "mtp-rt" or any(d.glob("*.gguf")) or any(d.glob("*.bin"))):
                _add_unique(mtp_dirs, s_mtp, meta, d)

    custom_dir = STRATA_ROOT / "custom" / "q4_lite-4090"
    if custom_dir.is_dir():
        for f in sorted(custom_dir.glob("expert-profile*.bin")):
            _add_unique(profiles, s_prof, meta, f)

    models.sort(key=lambda s: (0 if "trunk" in Path(s).name.lower() else 1, s.lower()))
    ple_ggufs.sort(key=lambda s: (0 if "engram" in Path(s).name.lower() else 1, s.lower()))
    return {
        "root": str(roots[0]) if roots else "",
        "scan_dirs": [str(r) for r in roots],
        "packs": packs,
        "models": models,
        "ple_ggufs": ple_ggufs,
        "expert_profiles": profiles,
        "mtp_dirs": mtp_dirs,
        "meta": meta,
    }


def default_profiles() -> list[dict[str, Any]]:
    official_exe = str(
        STRATA_ROOT / "components" / "shapes" / "q4_lite" / "engine" / "0.1.84-windows-x86_64-cuda-cuda13" / "strata.exe"
    )
    custom_exe = str(STRATA_ROOT / "custom" / "q4_lite-4090" / "strata.exe")
    return [
        {
            "id": "official-0184",
            "name": "默认配置（请在模型设置中选择路径）",
            "exe": official_exe,
            "lib_dirs": [],
            "port": 8080,
            "params": {
                "pack": "",
                "native": "",
                "native_dense_gguf": "",
                "ple_gguf": "",
                "ple_io": "",
                "ple_row_cache": "",
                "expert_profile": "",
                "expert_cache": "auto",
                "prefill": "4096",
                "kv": "int8",
                "vision": True,
                "max_context": "1048576",
                "kv_resident": "32768",
                "kv_mode": "",
                "rope_scaling": "",
                "rope_scale": "",
                "expert_topk": "",
                "moe_norm_mode": "",
                "moe_adaptive_topk": "",
                "vram_reserve_mib": "512",
                "mtp_enabled": True,
                "mtp_path": "",
                "spec": "3",
            },
            "extra_args": "",
            "env_text": "",
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        },
        {
            "id": "custom-template",
            "name": "自定义引擎模板 (elastic + smart-k16)",
            "exe": custom_exe,
            "lib_dirs": [str(STRATA_ROOT / "custom" / "q4_lite-4090")],
            "port": 8080,
            "params": {
                "pack": "",
                "native": "",
                "native_dense_gguf": "",
                "ple_gguf": "",
                "ple_io": "direct",
                "ple_row_cache": "1048576",
                "expert_profile": "",
                "expert_cache": "auto",
                "prefill": "8192",
                "kv": "int8",
                "vision": True,
                "max_context": "1048576",
                "kv_resident": "32768",
                "kv_mode": "elastic",
                "rope_scaling": "yarn",
                "rope_scale": "4",
                "expert_topk": "16",
                "moe_norm_mode": "token_alpha",
                "moe_adaptive_topk": "0.08",
                "vram_reserve_mib": "512",
                "mtp_enabled": True,
                "mtp_path": "",
                "spec": "3",
            },
            "extra_args": "",
            "env_text": "",
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        },
    ]


def load_ui_state() -> dict[str, Any]:
    state = {
        "last_profile_id": None,
        "model_locks": dict(DEFAULT_UI_STATE["model_locks"]),
        "theme": None,
    }
    if UI_STATE_PATH.is_file():
        try:
            raw = json.loads(UI_STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if raw.get("last_profile_id") is None or isinstance(raw.get("last_profile_id"), str):
                    state["last_profile_id"] = raw.get("last_profile_id")
                if isinstance(raw.get("model_locks"), dict):
                    state["model_locks"] = {**state["model_locks"], **{k: bool(v) for k, v in raw["model_locks"].items()}}
                if raw.get("theme") in ("light", "dark", None):
                    state["theme"] = raw.get("theme")
        except Exception:
            pass
    return state


def save_ui_state(patch: dict[str, Any]) -> dict[str, Any]:
    state = load_ui_state()
    if "last_profile_id" in patch:
        val = patch.get("last_profile_id")
        state["last_profile_id"] = str(val).strip() if val else None
    if isinstance(patch.get("model_locks"), dict):
        state["model_locks"] = {**state["model_locks"], **{k: bool(v) for k, v in patch["model_locks"].items()}}
    if "theme" in patch and patch.get("theme") in ("light", "dark", None):
        state["theme"] = patch.get("theme")
    tmp = UI_STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(UI_STATE_PATH)
    return state


def load_profiles() -> list[dict[str, Any]]:
    if not PROFILES_PATH.is_file():
        data = default_profiles()
        save_profiles(data)
        return data
    try:
        data = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
    except Exception:
        pass
    return default_profiles()


def save_profiles(profiles: list[dict[str, Any]]) -> None:
    tmp = PROFILES_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(profiles, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(PROFILES_PATH)


def read_log_tail(max_lines: int = 120) -> str:
    if not LAST_LOG_PATH.is_file():
        return "暂无运行日志。点击「启动引擎」后这里会显示实时输出。"
    try:
        text = LAST_LOG_PATH.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        return "\n".join(lines[-max_lines:])
    except OSError as exc:
        return f"读取日志失败: {exc}"


def _desktop_api(
    method: str,
    api_path: str,
    payload: dict[str, Any] | None = None,
    port: int | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    target_port = port if port is not None else discover_desktop_host_port()
    if target_port is None:
        raise RuntimeError("未能找到 Strata 桌面版内部控制接口（请确认桌面版已启动）")
    url = f"http://127.0.0.1:{target_port}{api_path}"
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            err_msg = json.loads(body).get("error") or body
        except Exception:
            err_msg = body or f"HTTP {exc.code}"
        raise RuntimeError(f"桌面版接口返回 {exc.code}: {err_msg}") from exc


def resolve_strata_config(profile: dict[str, Any]) -> tuple[Path, str]:
    """Pick the matching strata-<model_id>.json inside STRATA_INSTALL_DIR."""
    params = profile.get("params") or {}
    pack = str(params.get("pack", "") or "").strip()
    native = str(params.get("native", "") or "").strip()

    candidates: list[Path] = []
    if STRATA_INSTALL_DIR.is_dir():
        candidates = sorted(
            p for p in STRATA_INSTALL_DIR.glob("strata-*.json")
            if p.is_file() and p.suffix == ".json"
        )

    pack_name = Path(pack).name.lower() if pack else ""
    native_name = Path(native).name.lower() if native else ""

    if pack_name:
        for cfg_path in candidates:
            model_id = cfg_path.stem.removeprefix("strata-")
            if model_id.lower() == pack_name:
                return cfg_path, model_id

    if native_name:
        for cfg_path in candidates:
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                args = cfg.get("args") or []
                if "--native" in args:
                    idx = args.index("--native")
                    if idx + 1 < len(args) and Path(str(args[idx + 1])).name.lower() == native_name:
                        return cfg_path, cfg_path.stem.removeprefix("strata-")
            except Exception:
                continue

    fallback_id = STRATA_INSTALL_CFG.stem.removeprefix("strata-")
    return STRATA_INSTALL_CFG, fallback_id


def get_desktop_status() -> dict[str, Any]:
    dp: list[int] = []
    ep: list[int] = []
    if os.name == "nt":
        ps = (
            "$d = @(Get-Process -Name 'strata-desktop' -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Id); "
            "$e = @(Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and ($_.Name -in @('strata.exe','strata-vision.exe') -or ($_.Name -like 'python*' -and $_.CommandLine -like '*serve.server*')) } | Select-Object -ExpandProperty ProcessId); "
            "@{ desktop_pids = $d; engine_pids = $e } | ConvertTo-Json -Compress"
        )
        try:
            res = subprocess.run(["pwsh", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=8, creationflags=_NO_WINDOW)
            data = json.loads((res.stdout or "{}").strip() or "{}")
            dp = list(data.get("desktop_pids") or [])
            ep = list(data.get("engine_pids") or [])
        except Exception:
            pass

    host_port = discover_desktop_host_port()
    host_api_ready = host_port is not None
    host_api_url = f"http://127.0.0.1:{host_port}" if host_port is not None else None
    loaded_instances: list[dict[str, Any]] = []
    if host_port is not None:
        try:
            native_state = _desktop_api("GET", "/api/native", port=host_port, timeout=3.0)
            for inst in native_state.get("instances") or []:
                loaded_instances.append({
                    "id": inst.get("id"),
                    "model": inst.get("model"),
                    "label": inst.get("label") or inst.get("model"),
                    "status": inst.get("status"),
                    "port": inst.get("port"),
                })
        except Exception:
            host_api_ready = False
            host_api_url = None

    return {
        "running": bool(dp or ep or host_api_ready),
        "desktop_pids": dp,
        "engine_pids": ep,
        "host_api_ready": host_api_ready,
        "host_api_url": host_api_url,
        "host_port": host_port,
        "loaded_instances": loaded_instances,
    }


def hotswap_desktop_model(profile: dict[str, Any]) -> dict[str, Any]:
    """Unload active model(s) inside running Desktop, update config, and load the new model without closing Desktop/tunnel."""
    host_port = discover_desktop_host_port()
    if host_port is None:
        raise RuntimeError("未能连上 Strata 桌面版内部控制接口")
    native_state = _desktop_api("GET", "/api/native", port=host_port, timeout=5.0)
    unloaded: list[dict[str, Any]] = []

    for inst in list(native_state.get("instances") or []):
        inst_id = inst.get("id")
        if not inst_id:
            continue
        _desktop_api("POST", f"/api/native/instances/{inst_id}/unload", {}, port=host_port, timeout=60.0)
        unloaded.append({
            "id": inst_id,
            "model": inst.get("model"),
            "label": inst.get("label") or inst.get("model"),
        })

    sync_res = apply_to_strata_config(profile)
    model_id = sync_res["model_id"]

    job = _desktop_api(
        "POST",
        "/api/native/operations",
        {"kind": "load", "args": {"model": model_id}},
        port=host_port,
        timeout=30.0,
    )
    return {
        "launched": True,
        "hotswapped": True,
        "restarted": False,
        "auto_loaded": True,
        "host_port": host_port,
        "unloaded": unloaded,
        "model_id": model_id,
        "synced": True,
        "sync_result": sync_res,
        "job": {
            "id": job.get("id"),
            "kind": job.get("kind"),
            "state": job.get("state"),
            "model": job.get("model") or model_id,
        },
    }


def wait_and_load_desktop_model(model_id: str, timeout_s: float = 35.0) -> dict[str, Any] | None:
    """After cold-starting/restarting Desktop, wait for its host API and trigger model load automatically."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        port = discover_desktop_host_port()
        if port is not None:
            try:
                job = _desktop_api(
                    "POST",
                    "/api/native/operations",
                    {"kind": "load", "args": {"model": model_id}},
                    port=port,
                    timeout=30.0,
                )
                return {
                    "host_port": port,
                    "job": {
                        "id": job.get("id"),
                        "kind": job.get("kind"),
                        "state": job.get("state"),
                        "model": job.get("model") or model_id,
                    },
                }
            except Exception:
                pass
        time.sleep(1.0)
    return None


def stop_desktop_processes() -> list[int]:
    if os.name != "nt":
        return []
    st = get_desktop_status()
    pids = list(dict.fromkeys([*(st.get("desktop_pids") or []), *(st.get("engine_pids") or [])]))
    if not pids:
        return []
    ps_ids = ",".join(str(int(p)) for p in pids)
    ps = f"Stop-Process -Id {ps_ids} -Force -ErrorAction SilentlyContinue"
    subprocess.run(["pwsh", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=10, creationflags=_NO_WINDOW)
    time.sleep(1.5)
    return pids


def apply_to_strata_config(profile: dict[str, Any]) -> dict[str, Any]:
    cfg_path, model_id = resolve_strata_config(profile)
    if not cfg_path.is_file():
        raise FileNotFoundError(f"找不到 Strata 配置文件: {cfg_path}")
    backup_path = cfg_path.with_name(f"{cfg_path.name}.launcher.bak")
    shutil.copy2(cfg_path, backup_path)

    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    exe = str(profile.get("exe", "")).strip()
    is_official_0184 = "0.1.84-windows-x86_64-cuda-cuda13" in exe
    cfg["exe"] = "component:strata-q4-lite" if is_official_0184 else exe
    cfg["lib_dirs"] = [] if is_official_0184 else [
        d for d in (profile.get("lib_dirs") or [str(Path(exe).parent)]) if str(d).strip()
    ]
    args = build_cli_args(profile)
    params = profile.get("params") or {}
    # Remove --mtp from args if stored as qwen4_mtp in Strata config.
    cleaned: list[str] = []
    i = 0
    while i < len(args):
        if args[i] == "--mtp" and i + 1 < len(args):
            cfg["qwen4_mtp"] = args[i + 1]
            cfg["qwen4_mtp_mode"] = "on"
            cfg["mtp"] = True
            i += 2
            continue
        cleaned.append(args[i])
        i += 1
    if not params.get("mtp_enabled"):
        cfg["qwen4_mtp_mode"] = "off"
        cfg["mtp"] = False
    elif str(params.get("spec", "") or "").strip().isdigit():
        cfg["qwen4_mtp_spec"] = int(str(params["spec"]).strip())

    cfg["args"] = cleaned
    cfg["args_written"] = list(cleaned)
    # Keep user_args aligned with vram_reserve_mib so Desktop won't overwrite launcher args with stale values.
    vram_reserve = str(params.get("vram_reserve_mib", "") or "").strip()
    cfg["user_args"] = ["--vram-reserve-mib", vram_reserve] if vram_reserve else []

    pack_dir = str(params.get("pack", "") or "").strip()
    if pack_dir:
        tok_dir = Path(pack_dir) / "tokenizer"
        if tok_dir.is_dir():
            cfg["tokenizer"] = str(tok_dir)
    native_path = str(params.get("native", "") or "").strip()
    if native_path and isinstance(cfg.get("vision"), dict):
        cfg["vision"]["model"] = native_path

    cfg["port"] = int(profile.get("port") or 8080)
    extra_env = parse_env_text(str(profile.get("env_text", "")))
    if extra_env:
        cfg["env"] = {**(cfg.get("env") or {}), **extra_env}
    if ACTIVE_CONTROL_JSON.is_file():
        try:
            act = json.loads(ACTIVE_CONTROL_JSON.read_text(encoding="utf-8"))
            folder = act.get("folder") or act.get("version")
            if folder:
                cfg["cwd"] = str(STRATA_ROOT / "components" / "control" / folder)
        except Exception:
            pass
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"updated": str(cfg_path), "backup": str(backup_path), "model_id": model_id}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, code: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            html_file = HERE / "index.html"
            data = html_file.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/state":
            self._send_json(HTTPStatus.OK, {
                "engines": scan_engines(),
                "assets": scan_assets(),
                "profiles": load_profiles(),
                "ui_state": load_ui_state(),
                "status": PM.status(),
                "log": read_log_tail(120),
                "default_lib_dirs": DEFAULT_LIB_DIRS,
                "strata_cfg_path": str(STRATA_INSTALL_CFG),
            })
            return

        if path == "/api/logs":
            self._send_json(HTTPStatus.OK, {
                "status": PM.status(),
                "log": read_log_tail(180),
            })
            return

        if path == "/api/desktop-status":
            self._send_json(HTTPStatus.OK, get_desktop_status())
            return

        if path == "/api/telemetry":
            try:
                gpu: dict[str, Any] = {}
                logs: dict[str, Any] = {}
                if OPT4090_DIR and OPT4090_DIR.is_dir():
                    import sys as _sys
                    if str(OPT4090_DIR) not in _sys.path:
                        _sys.path.insert(0, str(OPT4090_DIR))
                    import v12_telemetry as _vt
                    for lp in (
                        LAST_LOG_PATH,
                        STRATA_INSTALL_DIR / "strata-qwen4-35b-a3b-ud-q8_k_xl.log",
                        STRATA_INSTALL_DIR / "strata-qwen4-35b-a3b-ud-q4_k_m.log",
                    ):
                        if lp.is_file():
                            recs = _vt.parse_log_text(lp.read_text(encoding="utf-8", errors="replace"))
                            logs[lp.name] = _vt.summarize_records(recs)
                    gpu = _vt.gpu_snapshot()
                else:
                    try:
                        res = subprocess.run(
                            ["nvidia-smi", "--query-gpu=name,memory.total,memory.used,memory.free,utilization.gpu,temperature.gpu,driver_version", "--format=csv,noheader,nounits"],
                            capture_output=True, text=True, timeout=4, creationflags=_NO_WINDOW,
                        )
                        line = (res.stdout or "").strip().splitlines()[0] if res.returncode == 0 and (res.stdout or "").strip() else ""
                        parts = [x.strip() for x in line.split(",")]
                        if len(parts) >= 7:
                            gpu = {
                                "name": parts[0],
                                "vram_total_mib": int(float(parts[1])),
                                "vram_used_mib": int(float(parts[2])),
                                "vram_free_mib": int(float(parts[3])),
                                "gpu_util_pct": int(float(parts[4])),
                                "temp_c": int(float(parts[5])),
                                "driver": parts[6],
                            }
                    except Exception:
                        gpu = {}
                self._send_json(HTTPStatus.OK, {"gpu": gpu, "logs": logs})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return

        if path == "/api/calibrated-profiles":
            if CALIBRATED_PATH.is_file():
                self._send_json(HTTPStatus.OK, json.loads(CALIBRATED_PATH.read_text(encoding="utf-8")))
            else:
                self._send_json(HTTPStatus.OK, {"profiles": []})
            return

        if path == "/api/scan-assets":
            qs = urllib.parse.parse_qs(parsed.query)
            dir_arg = (qs.get("dir") or [""])[0].strip()
            assets = scan_assets(dir_arg or None)
            self._send_json(HTTPStatus.OK, {"assets": assets})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json()
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON: {exc}"})
            return

        try:
            if path == "/api/profiles":
                profiles = load_profiles()
                name = str(body.get("name", "") or "").strip()
                if not name:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "配置名称不能为空"})
                    return
                pid = str(body.get("id", "") or "").strip() or f"profile-{uuid.uuid4().hex[:8]}"
                record = {
                    "id": pid,
                    "name": name,
                    "exe": str(body.get("exe", "") or "").strip(),
                    "lib_dirs": [str(x).strip() for x in (body.get("lib_dirs") or []) if str(x).strip()],
                    "port": int(body.get("port") or 8080),
                    "params": body.get("params") or {},
                    "extra_args": str(body.get("extra_args", "") or ""),
                    "env_text": str(body.get("env_text", "") or ""),
                    "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                }
                idx = next((i for i, p in enumerate(profiles) if p.get("id") == pid), None)
                if idx is not None:
                    profiles[idx] = record
                else:
                    profiles.append(record)
                save_profiles(profiles)
                ui_state = save_ui_state({"last_profile_id": pid})
                self._send_json(HTTPStatus.OK, {"profile": record, "profiles": profiles, "ui_state": ui_state})
                return

            if path == "/api/ui-state":
                self._send_json(HTTPStatus.OK, {"ui_state": save_ui_state(body)})
                return

            if path == "/api/launch":
                res = PM.start(body)
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/stop":
                res = PM.stop()
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/shutdown":
                self._send_json(HTTPStatus.OK, {"shutdown": True})
                if SERVER_REF is not None:
                    def _do_shutdown() -> None:
                        time.sleep(0.15)
                        SERVER_REF.shutdown()
                    threading.Thread(target=_do_shutdown, daemon=True).start()
                return

            if path == "/api/apply-strata-config":
                res = apply_to_strata_config(body)
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/scan-dirs":
                cur = load_scan_dirs()
                if isinstance(body.get("dirs"), list):
                    updated = save_scan_dirs(body["dirs"])
                else:
                    add_dir = str(body.get("add", "") or "").strip()
                    rem_dir = str(body.get("remove", "") or "").strip()
                    if add_dir:
                        if not Path(add_dir).is_dir():
                            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"目录不存在: {add_dir}"})
                            return
                        cur.append(add_dir)
                    if rem_dir:
                        cur = [d for d in cur if d.lower() != rem_dir.lower()]
                    updated = save_scan_dirs(cur)
                self._send_json(HTTPStatus.OK, {"scan_dirs": updated, "assets": scan_assets(updated)})
                return

            if path == "/api/pick-folder":
                chosen = pick_folder_dialog()
                self._send_json(HTTPStatus.OK, {"path": chosen})
                return

            if path == "/api/launch-desktop":
                if body.get("hotswap"):
                    self._send_json(HTTPStatus.OK, hotswap_desktop_model(body))
                    return
                sync_res = None
                if body.get("sync"):
                    sync_res = apply_to_strata_config(body)
                stopped_pids: list[int] = []
                if body.get("restart"):
                    stopped_pids = stop_desktop_processes()
                if os.name == "nt" and STRATA_DESKTOP_LNK.is_file():
                    os.startfile(str(STRATA_DESKTOP_LNK))
                    target = str(STRATA_DESKTOP_LNK)
                elif STRATA_DESKTOP_EXE.is_file():
                    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
                    subprocess.Popen([str(STRATA_DESKTOP_EXE)], cwd=str(STRATA_DESKTOP_EXE.parent), creationflags=flags)
                    target = str(STRATA_DESKTOP_EXE)
                else:
                    raise FileNotFoundError(f"未找到 Strata 桌面版入口: {STRATA_DESKTOP_LNK} 或 {STRATA_DESKTOP_EXE}")

                auto_load_res = None
                if sync_res and sync_res.get("model_id") and body.get("auto_load", True):
                    auto_load_res = wait_and_load_desktop_model(sync_res["model_id"], timeout_s=35.0)

                self._send_json(HTTPStatus.OK, {
                    "launched": True,
                    "hotswapped": False,
                    "target": target,
                    "synced": bool(body.get("sync")),
                    "sync_result": sync_res,
                    "restarted": bool(body.get("restart")),
                    "stopped_pids": stopped_pids,
                    "auto_loaded": auto_load_res is not None,
                    "auto_load_result": auto_load_res,
                    "model_id": sync_res.get("model_id") if sync_res else None,
                })
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        m = re.fullmatch(r"/api/profiles/([^/]+)", parsed.path)
        if not m:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return
        pid = urllib.parse.unquote(m.group(1))
        profiles = load_profiles()
        new_profiles = [p for p in profiles if p.get("id") != pid]
        if len(new_profiles) == len(profiles):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "未找到该配置"})
            return
        save_profiles(new_profiles)
        self._send_json(HTTPStatus.OK, {"deleted": pid, "profiles": new_profiles})


def main() -> None:
    global SERVER_REF
    open_browser = "--no-browser" not in os.sys.argv
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    SERVER_REF = server
    url = f"http://{HOST}:{PORT}/"
    if os.sys.stdout is not None:
        print(f"Strata配置启动器 running at {url}")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        PM.stop()
        server.server_close()


if __name__ == "__main__":
    main()
