"""Strata配置启动器 — Local web UI to select Strata engines, edit args, manage saved profiles, and hot-swap Desktop models."""
from __future__ import annotations

import csv
import ctypes
import ctypes.wintypes
import json
import os
import re
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from datetime import datetime
from http import HTTPStatus
from pathlib import Path
from typing import Any

import launcher_core as core

HERE = Path(__file__).resolve().parent
SCHEMA = (HERE / "parameters.json").read_text(encoding="utf-8")
core.configure(SCHEMA)
CONFIG_DIR = HERE / "config"
CONFIG_DIR.mkdir(parents=True, exist_ok=True)
PROFILES_PATH = CONFIG_DIR / "profiles.json"
PROFILE_FOLDERS_PATH = CONFIG_DIR / "profile_folders.json"
SCAN_DIRS_PATH = CONFIG_DIR / "scan_dirs.json"
_PROFILE_LAYOUT_LOCK = threading.Lock()
UI_STATE_PATH = CONFIG_DIR / "ui_state.json"
DEFAULT_UI_STATE: dict[str, Any] = {
    "last_profile_id": None,
    "model_locks": {"ple_gguf": True, "pack": True, "native_dense_gguf": True},
    "theme": None,
    "compat_share_port_enabled": True,
}
DEFAULT_SCAN_DIRS: list[str] = []
LOG_DIR = HERE / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
LAST_LOG_PATH = LOG_DIR / "launcher-last.log"
STANDALONE_CFG_PATH = LOG_DIR / "standalone-runtime.json"

STRATA_ROOT = Path(os.environ.get("STRATA_ROOT") or (Path.home() / "AppData" / "Local" / "Strata"))
STRATA_INSTALL_DIR = STRATA_ROOT / "install"
STRATA_INSTALL_CFG = STRATA_INSTALL_DIR / "strata-qwen4-35b-a3b-ud-q8_k_xl.json"
ACTIVE_CONTROL_JSON = STRATA_ROOT / "components" / "control" / "active.json"
STRATA_USER_STATE_JSON = Path.home() / ".strata" / "data" / "state.json"
STRATA_DESKTOP_LNK = Path.home() / "Desktop" / "Strata.lnk"
_desktop_exe_env = os.environ.get("STRATA_DESKTOP_EXE", "").strip()
STRATA_DESKTOP_EXE: Path | None = Path(_desktop_exe_env) if _desktop_exe_env else None
STRATA_HOST_DEFAULT_PORT = int(os.environ.get("STRATA_HOST_PORT") or "47831")
COMPAT_SHARE_PORT = 47832
ENGINE_PROCESS_NAMES = ("strata.exe", "strata-host.exe", "strata-vision.exe")
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
NGRAM_DATA_DIR = Path(os.environ.get("STRATA_NGRAM_DATA_DIR") or (STRATA_ROOT / "ngram"))
DEFAULT_NGRAM_MMAP = Path(os.environ.get("STRATA_NGRAM_MMAP") or (NGRAM_DATA_DIR / "strngr01.mmap"))
NGRAM_TOOL_VERSIONS_JSON = NGRAM_DATA_DIR / "tool_versions_state.json"
NGRAM_BENCHMARK_JSON = NGRAM_DATA_DIR / "benchmark_results.json"
NGRAM_POST_UPDATE_PY = Path(os.environ.get("STRATA_NGRAM_POST_UPDATE_PY") or (NGRAM_DATA_DIR / "post_update_ngram.py"))


def engine_supports_ngram(exe: str) -> bool:
    """Return True if the selected engine binary supports --ngram-mmap / STRNGR01."""
    s = str(exe or "").strip()
    if not s:
        return False
    low = s.lower().replace("/", "\\")
    if "component:strata-q4-lite" in low:
        return False
    for blocked in ("\\v10_", "\\v11_", "\\v12_", "\\v13_0", "\\v13_1", "\\v13_2"):
        if blocked in low:
            return False
    if "build-4090-v11p1" in low:
        return True
    try:
        ver_json = Path(s).parent / "version.json"
        if ver_json.is_file():
            d = json.loads(ver_json.read_text(encoding="utf-8"))
            if d.get("supports_ngram") is True:
                return True
            ver = str(d.get("version") or "")
            if re.search(r"v13\.([3-9]|\d{2,})", ver, re.IGNORECASE) or re.search(r"v(1[4-9]|[2-9]\d)\.", ver, re.IGNORECASE):
                return True
    except Exception:
        pass
    return False


def query_ngram_status(mmap_path: str = "") -> dict[str, Any]:
    target = Path(mmap_path.strip()) if str(mmap_path or "").strip() else DEFAULT_NGRAM_MMAP
    out: dict[str, Any] = {
        "path": str(target),
        "default_path": str(DEFAULT_NGRAM_MMAP),
        "exists": False,
        "valid_magic": False,
        "size_bytes": 0,
        "size_mib": 0.0,
        "mtime": None,
        "magic": "",
        "version": 0,
        "flags": 0,
        "write_seq": 0,
        "total_commits": 0,
        "total_accepts": 0,
        "total_rejects": 0,
        "tool_versions": {},
        "coverage": {},
    }
    try:
        if target.is_file():
            st = target.stat()
            out["exists"] = True
            out["size_bytes"] = st.st_size
            out["size_mib"] = round(st.st_size / (1024 * 1024), 2)
            out["mtime"] = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            if st.st_size >= 48:
                with open(target, "rb") as f:
                    raw = f.read(48)
                magic, ver, flags, wseq, commits, acc, rej = struct.unpack("<8sIIQQQQ", raw)
                magic_s = magic.decode("ascii", errors="replace").rstrip("\x00")
                out.update({
                    "magic": magic_s,
                    "valid_magic": magic == b"STRNGR01" and ver == 1,
                    "version": ver,
                    "flags": flags,
                    "write_seq": wseq,
                    "total_commits": commits,
                    "total_accepts": acc,
                    "total_rejects": rej,
                })
    except Exception as exc:
        out["error"] = str(exc)

    try:
        if NGRAM_TOOL_VERSIONS_JSON.is_file():
            out["tool_versions"] = json.loads(NGRAM_TOOL_VERSIONS_JSON.read_text(encoding="utf-8"))
    except Exception:
        pass

    try:
        if NGRAM_BENCHMARK_JSON.is_file():
            b = json.loads(NGRAM_BENCHMARK_JSON.read_text(encoding="utf-8"))
            suites = b.get("suites") if isinstance(b, dict) else None
            if isinstance(suites, list):
                cov: dict[str, Any] = {}
                for s in suites:
                    sname = str(s.get("name") or "")
                    if sname in ("fastsh_real_calls", "powershell_real_ops"):
                        arms = s.get("arms") or []
                        for a in arms:
                            if "HybridDualSource" in str(a.get("name") or ""):
                                cov[sname] = {
                                    "hit_cov_pct": a.get("hit_cov_pct"),
                                    "precision_pct": a.get("precision_pct"),
                                    "net_speedup": a.get("net_speedup"),
                                }
                out["coverage"] = cov
            elif isinstance(b, dict):
                out["coverage"] = {k: b[k] for k in ("fastsh_real_calls", "powershell_real_ops") if k in b}
    except Exception:
        pass
    return out


def refresh_ngram_corpus(force: bool = True) -> dict[str, Any]:
    t0 = time.perf_counter()
    if not NGRAM_POST_UPDATE_PY.is_file():
        return {
            "ok": False,
            "elapsed_ms": 0.0,
            "output": f"script not found: {NGRAM_POST_UPDATE_PY}",
            "status": query_ngram_status(),
        }
    cmd = [sys.executable, str(NGRAM_POST_UPDATE_PY)]
    if force:
        cmd.append("--force")
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            creationflags=_NO_WINDOW,
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        combined = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "elapsed_ms": elapsed_ms,
            "output": combined[-2000:],
            "status": query_ngram_status(),
        }
    except Exception as exc:
        return {
            "ok": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "output": str(exc),
            "status": query_ngram_status(),
        }


def find_substrate_daemon(exe_hint: str = "") -> Path | None:
    """Locate strata-substrate.exe beside the selected engine or in v13/build directories."""
    cands: list[Path] = []
    if exe_hint:
        p = Path(exe_hint)
        cands.append(p.parent / "strata-substrate.exe")
    workspace = HERE.parent
    cands.extend([
        workspace / "strata-opt" / "build-4090-v11p1" / "strata-substrate.exe",
    ])
    v13_bins = workspace / "strata-v13" / "bins"
    if v13_bins.is_dir():
        for d in sorted(v13_bins.iterdir(), reverse=True):
            if d.is_dir():
                cands.append(d / "strata-substrate.exe")
    for c in cands:
        if c.is_file():
            return c
    return None


def _substrate_cli_args(pack: str, native: str, profile: str, mtp_path: str = "") -> list[str]:
    args: list[str] = ["--pack", pack]
    if native:
        args.extend(["--native", native])
    if profile:
        args.extend(["--expert-profile", profile])
    if mtp_path:
        args.extend(["--mtp", mtp_path])
    return args


def query_substrate_status(pack: str, native: str, profile: str, exe_hint: str = "") -> dict[str, Any]:
    daemon = find_substrate_daemon(exe_hint)
    if daemon is None:
        return {"status": "missing_binary", "daemon_exe": ""}
    if not pack:
        return {"status": "no_pack", "daemon_exe": str(daemon)}
    cmd = [str(daemon), "--status", *_substrate_cli_args(pack, native, profile)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=5, creationflags=_NO_WINDOW)
        out = (proc.stdout or "").strip()
        if out.startswith("{"):
            data = json.loads(out)
            data["daemon_exe"] = str(daemon)
            return data
        return {"status": "absent", "daemon_exe": str(daemon), "raw": out}
    except Exception as exc:
        return {"status": "error", "daemon_exe": str(daemon), "error": str(exc)}


def control_substrate(body: dict[str, Any]) -> dict[str, Any]:
    action = str(body.get("action") or "").strip().lower()
    pack = str(body.get("pack") or "").strip()
    native = str(body.get("native") or "").strip()
    profile = str(body.get("expert_profile") or "").strip()
    mtp_path = str(body.get("mtp_path") or "").strip()
    exe_hint = str(body.get("exe") or "").strip()
    daemon = find_substrate_daemon(exe_hint)
    if daemon is None:
        return {"ok": False, "error": "未找到 strata-substrate.exe"}
    if not pack:
        return {"ok": False, "error": "请先选择模型 pack 目录"}
    if action == "start":
        cmd = [str(daemon), "--hold", *_substrate_cli_args(pack, native, profile, mtp_path)]
        log_f = (LOG_DIR / "substrate-daemon.log").open("ab")
        proc = subprocess.Popen(cmd, stdout=log_f, stderr=subprocess.STDOUT, creationflags=_NO_WINDOW)
        return {"ok": True, "action": "start", "pid": proc.pid, "daemon_exe": str(daemon)}
    if action == "stop":
        cmd = [str(daemon), "--stop", *_substrate_cli_args(pack, native, profile)]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=15, creationflags=_NO_WINDOW)
        out = (proc.stdout or "").strip()
        return {"ok": proc.returncode == 0, "action": "stop", "raw": out}
    return {"ok": False, "error": f"不支持的操作: {action}"}


def discover_strata_desktop_configured_port() -> int:
    """Return Strata Desktop's configured external HTTP/API port (shell-prefs.json if 1024..65535, else 47831)."""
    prefs_path = STRATA_ROOT / "shell-prefs.json"
    if prefs_path.is_file():
        try:
            data = json.loads(prefs_path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                p = data.get("port")
                if isinstance(p, int) and 1024 <= p <= 65535:
                    return p
        except Exception:
            pass
    return STRATA_HOST_DEFAULT_PORT


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.wintypes.DWORD),
        ("cntUsage", ctypes.wintypes.DWORD),
        ("th32ProcessID", ctypes.wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", ctypes.wintypes.DWORD),
        ("cntThreads", ctypes.wintypes.DWORD),
        ("th32ParentProcessID", ctypes.wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.wintypes.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


def _list_win32_processes() -> dict[int, dict[str, Any]]:
    """Fast (< 3 ms) native Win32 process snapshot via CreateToolhelp32Snapshot, with tasklist CSV fallback."""
    pmap: dict[int, dict[str, Any]] = {}
    if os.name != "nt":
        return pmap
    try:
        k32 = ctypes.windll.kernel32
        k32.CreateToolhelp32Snapshot.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.DWORD]
        k32.CreateToolhelp32Snapshot.restype = ctypes.wintypes.HANDLE
        k32.Process32FirstW.argtypes = [ctypes.wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32FirstW.restype = ctypes.wintypes.BOOL
        k32.Process32NextW.argtypes = [ctypes.wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32NextW.restype = ctypes.wintypes.BOOL
        k32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
        k32.CloseHandle.restype = ctypes.wintypes.BOOL

        invalid_handle = ctypes.wintypes.HANDLE(-1).value
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
        if snap and snap != invalid_handle:
            try:
                pe = _PROCESSENTRY32W()
                pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
                ok = k32.Process32FirstW(snap, ctypes.byref(pe))
                while ok:
                    pid = int(pe.th32ProcessID)
                    ppid = int(pe.th32ParentProcessID)
                    name = str(pe.szExeFile or "").strip()
                    if pid > 0 and name:
                        pmap[pid] = {"pid": pid, "ppid": ppid, "name": name, "cmd": ""}
                    ok = k32.Process32NextW(snap, ctypes.byref(pe))
            finally:
                k32.CloseHandle(snap)
    except Exception:
        pass

    if pmap:
        return pmap

    try:
        res = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4,
            creationflags=_NO_WINDOW,
        )
        for row in csv.reader((res.stdout or "").splitlines()):
            if len(row) >= 2 and row[1].strip().isdigit():
                pid = int(row[1].strip())
                name = row[0].strip()
                if pid > 0 and name:
                    pmap[pid] = {"pid": pid, "ppid": 0, "name": name, "cmd": ""}
    except Exception:
        pass
    return pmap


def _get_listening_tcp_ports() -> tuple[dict[int, list[int]], dict[int, list[int]]]:
    """Return (port -> [owning_pids], pid -> [listening_ports]) using fast built-in netstat (~35 ms)."""
    port_to_pids: dict[int, list[int]] = {}
    pid_to_ports: dict[int, list[int]] = {}
    if os.name != "nt":
        return port_to_pids, pid_to_ports
    try:
        res = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            creationflags=_NO_WINDOW,
        )
        for raw in (res.stdout or "").splitlines():
            parts = raw.split()
            if len(parts) < 5 or parts[0].upper() != "TCP":
                continue
            local_addr, foreign_addr, state_tok, pid_tok = parts[1], parts[2], parts[3], parts[4]
            if state_tok.upper() != "LISTENING" and not foreign_addr.endswith(":0"):
                continue
            if ":" not in local_addr or not pid_tok.isdigit():
                continue
            port_str = local_addr.rsplit(":", 1)[1]
            if not port_str.isdigit():
                continue
            p = int(port_str)
            pid = int(pid_tok)
            if not (0 < p < 65536):
                continue
            if pid not in port_to_pids.setdefault(p, []):
                port_to_pids[p].append(pid)
            if p not in pid_to_ports.setdefault(pid, []):
                pid_to_ports[pid].append(p)
    except Exception:
        pass
    return port_to_pids, pid_to_ports


def _is_tcp_port_in_use_probe(port: int) -> bool:
    """Pure-Python fallback probe verifying both loopback connectability and exclusive bind availability."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.12):
            return True
    except OSError:
        pass

    for bind_host in ("127.0.0.1", "0.0.0.0"):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            s.bind((bind_host, port))
        except OSError:
            return True
        finally:
            try:
                s.close()
            except OSError:
                pass
    return False


def _is_strata_desktop_host_http(port: int, timeout: float = 0.8) -> bool:
    """Confirm whether 127.0.0.1:<port> is Strata Desktop's Node host server via /api/native."""
    try:
        data = _desktop_api("GET", "/api/native", port=port, timeout=timeout)
        return isinstance(data, dict) and any(k in data for k in ("instances", "capabilities", "available", "checking"))
    except Exception:
        return False


def discover_desktop_host_port(
    host_pids: list[int] | None = None,
    *,
    port_to_pids: dict[int, list[int]] | None = None,
    pid_to_ports: dict[int, list[int]] | None = None,
) -> int | None:
    """Find the actual loopback port where Strata Desktop's Node host server listens (< 60 ms, zero pwsh dependency)."""
    if port_to_pids is None or pid_to_ports is None:
        port_to_pids, pid_to_ports = _get_listening_tcp_ports()

    candidates: list[int] = []

    def _add(p: Any) -> None:
        if isinstance(p, int) and 0 < p < 65536 and p not in candidates:
            candidates.append(p)

    # 1. Strata Desktop's configured port (47831 by default, or custom port in shell-prefs.json).
    _add(discover_strata_desktop_configured_port())

    # 2. Ports actively listened on by known Desktop host node.exe PIDs.
    if host_pids:
        for hp in host_pids:
            for p in pid_to_ports.get(int(hp), []):
                _add(p)

    # 3. Persisted fallback port notices and standard defaults.
    for fname in ("shell-prefs.json", "shell-fallback-port.json"):
        fpath = STRATA_ROOT / fname
        if fpath.is_file():
            try:
                data = json.loads(fpath.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    _add(data.get("port"))
                    _add(data.get("wanted"))
            except Exception:
                pass
    for fallback in (STRATA_HOST_DEFAULT_PORT, 47831, 8791):
        _add(fallback)

    for port in candidates:
        if port_to_pids and port not in port_to_pids:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    pass
            except OSError:
                continue
        if _is_strata_desktop_host_http(port, timeout=0.8):
            return port
    return None
def discover_default_lib_dirs() -> list[str]:
    dirs: list[str] = []
    custom_dir = STRATA_ROOT / "custom" / "q4_lite-4090"
    if custom_dir.is_dir():
        dirs.append(str(custom_dir))
    shapes_eng_root = STRATA_ROOT / "components" / "shapes" / "q4_lite" / "engine"
    if shapes_eng_root.is_dir():
        eng_dirs = [d for d in shapes_eng_root.iterdir() if d.is_dir()]
        eng_dirs.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
        for d in eng_dirs:
            ds = str(d)
            if ds not in dirs:
                dirs.append(ds)
    if not dirs:
        dirs.append(str(custom_dir))
    return dirs


def discover_latest_vision_exe() -> str | None:
    shapes_eng_root = STRATA_ROOT / "components" / "shapes" / "q4_lite" / "engine"
    if not shapes_eng_root.is_dir():
        return None
    candidates = [p for p in shapes_eng_root.glob("*/strata-vision.exe") if p.is_file()]
    if not candidates:
        return None
    candidates.sort(key=lambda p: (p.stat().st_mtime, p.parent.name), reverse=True)
    return str(candidates[0])


def discover_latest_official_engine_exe() -> str | None:
    for root in (
        STRATA_ROOT / "components" / "shapes" / "q4_lite" / "engine",
        STRATA_ROOT / "components" / "engine",
    ):
        if not root.is_dir():
            continue
        candidates = [p for p in root.glob("*/strata.exe") if p.is_file()]
        if candidates:
            candidates.sort(key=lambda p: (p.stat().st_mtime, p.parent.name), reverse=True)
            return str(candidates[0])
    return None


def resolve_engine_exe(profile: dict[str, Any]) -> str:
    exe = str(profile.get("exe", "") or "").strip()
    pid = str(profile.get("id", "") or "").strip()
    is_official = (
        exe == "component:strata-q4-lite"
        or pid == "official-0184"
        or ("components" in exe.lower() and "q4_lite" in exe.lower() and not Path(exe).is_file())
    )
    if exe and not is_official and Path(exe).is_file():
        return exe
    if exe and Path(exe).is_file():
        return exe
    if is_official:
        latest = discover_latest_official_engine_exe()
        if latest:
            return latest
    raise ValueError(f"找不到引擎可执行文件: {exe or '(未填写)'}")


def discover_control_python() -> str:
    candidates: list[Path] = []
    if STRATA_DESKTOP_EXE is not None:
        candidates.append(STRATA_DESKTOP_EXE.parent / "control" / "python" / "python.exe")
    cur = Path(sys.executable)
    if cur.name.lower() == "pythonw.exe":
        sib = cur.with_name("python.exe")
        if sib.is_file():
            candidates.append(sib)
    candidates.append(cur)
    for c in candidates:
        if c.is_file():
            return str(c)
    return sys.executable


def discover_control_dir() -> Path:
    if ACTIVE_CONTROL_JSON.is_file():
        try:
            act = json.loads(ACTIVE_CONTROL_JSON.read_text(encoding="utf-8"))
            folder = act.get("folder") or act.get("version")
            if folder:
                cand = STRATA_ROOT / "components" / "control" / folder
                if (cand / "serve" / "server.py").is_file():
                    return cand
        except Exception:
            pass
    ctrl_cands: list[Path] = []
    if STRATA_DESKTOP_EXE is not None:
        ctrl_cands.append(STRATA_DESKTOP_EXE.parent / "control")
    ctrl_cands.append(HERE.parent / "strata-opt" / "terminal")
    for cand in ctrl_cands:
        if (cand / "serve" / "server.py").is_file():
            return cand
    raise FileNotFoundError("未找到 Strata Control serve.server 目录")


def read_default_desktop_api_key() -> str:
    if STRATA_USER_STATE_JSON.is_file():
        try:
            data = json.loads(STRATA_USER_STATE_JSON.read_text(encoding="utf-8"))
            serving = data.get("serving") if isinstance(data, dict) else None
            if isinstance(serving, dict):
                key = str(serving.get("apiKey") or "").strip()
                if key:
                    return key
        except Exception:
            pass
    return ""


_NET_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}


def discover_network_info(force: bool = False) -> dict[str, Any]:
    now = time.time()
    if not force and _NET_CACHE["data"] is not None and (now - _NET_CACHE["ts"]) < 15.0:
        return dict(_NET_CACHE["data"])

    tailscale_ip = ""
    tailscale_dns = ""
    lan_ips: list[str] = []

    try:
        res = subprocess.run(
            ["tailscale", "status", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.5,
            creationflags=_NO_WINDOW,
        )
        if res.returncode == 0 and (res.stdout or "").strip().startswith("{"):
            ts = json.loads(res.stdout)
            for ip in ts.get("TailscaleIPs") or []:
                if isinstance(ip, str) and "." in ip and not ip.startswith("127."):
                    tailscale_ip = ip
                    break
            self_info = ts.get("Self") or {}
            if isinstance(self_info, dict):
                dns = str(self_info.get("DNSName") or "").strip().rstrip(".")
                if dns:
                    tailscale_dns = dns
                if not tailscale_ip:
                    for ip in self_info.get("TailscaleIPs") or []:
                        if isinstance(ip, str) and "." in ip:
                            tailscale_ip = ip
                            break
    except Exception:
        pass

    if os.name == "nt":
        ps = (
            "@(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | "
            "Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' } | "
            "Select-Object InterfaceAlias,IPAddress) | ConvertTo-Json -Compress"
        )
        try:
            res = subprocess.run(
                ["pwsh", "-NoProfile", "-Command", ps],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=4,
                creationflags=_NO_WINDOW,
            )
            raw = (res.stdout or "").strip()
            if raw:
                rows = json.loads(raw)
                if isinstance(rows, dict):
                    rows = [rows]
                preferred: list[str] = []
                secondary: list[str] = []
                for row in rows or []:
                    if not isinstance(row, dict):
                        continue
                    alias = str(row.get("InterfaceAlias") or "")
                    ip = str(row.get("IPAddress") or "").strip()
                    if not ip:
                        continue
                    alias_l = alias.lower()
                    if "tailscale" in alias_l or ip.startswith("100."):
                        if not tailscale_ip and ip.startswith("100."):
                            tailscale_ip = ip
                        continue
                    if "vethernet" in alias_l or "wsl" in alias_l or "docker" in alias_l:
                        if ip not in secondary:
                            secondary.append(ip)
                    elif ip.startswith(("192.168.", "10.")):
                        if ip not in preferred:
                            preferred.append(ip)
                    else:
                        if ip not in secondary:
                            secondary.append(ip)
                lan_ips = preferred + [x for x in secondary if x not in preferred]
        except Exception:
            pass

    if not lan_ips:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                ip = s.getsockname()[0]
                if ip and not ip.startswith(("127.", "100.")):
                    lan_ips.append(ip)
        except Exception:
            pass

    data = {
        "local_ip": "127.0.0.1",
        "tailscale_ip": tailscale_ip,
        "tailscale_dns": tailscale_dns,
        "lan_ips": lan_ips,
        "primary_lan_ip": lan_ips[0] if lan_ips else "",
    }
    _NET_CACHE["ts"] = now
    _NET_CACHE["data"] = data
    return dict(data)


def build_standalone_config(profile: dict[str, Any], port: int, api_key: str) -> tuple[dict[str, Any], Path, str]:
    exe = resolve_engine_exe(profile)
    control_dir = discover_control_dir()
    params = profile.get("params") or {}
    pack_dir = str(params.get("pack", "") or "").strip()
    native_path = str(params.get("native", "") or "").strip()

    lib_dirs: list[str] = []
    for d in [str(Path(exe).parent), *(profile.get("lib_dirs") or [])]:
        ds = str(d).strip()
        if ds and Path(ds).is_dir() and ds not in lib_dirs:
            lib_dirs.append(ds)
    has_cudart = any(Path(d).is_dir() and any(Path(d).glob("cudart64_*.dll")) for d in lib_dirs)
    if not has_cudart:
        for d in discover_default_lib_dirs():
            if Path(d).is_dir() and d not in lib_dirs:
                lib_dirs.append(d)

    raw_args = build_cli_args(profile)
    cleaned: list[str] = []
    mtp_path = ""
    i = 0
    while i < len(raw_args):
        if raw_args[i] == "--mtp" and i + 1 < len(raw_args):
            mtp_path = raw_args[i + 1]
            i += 2
            continue
        cleaned.append(raw_args[i])
        i += 1

    vram_reserve = str(params.get("vram_reserve_mib", "") or "").strip()
    user_args: list[str] = ["--vram-reserve-mib", vram_reserve] if vram_reserve else []
    if "--batch-mtp" in cleaned:
        user_args.append("--batch-mtp")

    model_name = Path(pack_dir).name if pack_dir else (Path(native_path).stem if native_path else "strata-model")
    cfg: dict[str, Any] = {
        "exe": exe,
        "args": cleaned,
        "user_args": user_args,
        "cwd": str(control_dir),
        "model_name": model_name,
        "lib_dirs": lib_dirs,
        "host": "0.0.0.0",
        "port": int(port),
        "open_browser": False,
        "cors_origins": ["*"],
        "allowed_hosts": ["*"],
        "undeclared_tool_calls": "call",
        "fit_max_tokens": True,
        "api_key": api_key.strip() if api_key.strip() else "none",
        "gpu": 0,
    }

    if "qwen4" in (pack_dir + " " + native_path).lower():
        cfg["arch"] = "qwen4exp_q4_lite"

    if pack_dir:
        tok_dir = Path(pack_dir) / "tokenizer"
        if tok_dir.is_dir():
            cfg["tokenizer"] = str(tok_dir)

    if params.get("mtp_enabled") and mtp_path:
        cfg["qwen4_mtp"] = mtp_path
        cfg["qwen4_mtp_mode"] = "on"
        cfg["mtp"] = True
        spec_str = str(params.get("spec", "") or "").strip()
        if spec_str.isdigit():
            cfg["qwen4_mtp_spec"] = int(spec_str)
    else:
        cfg["qwen4_mtp_mode"] = "off"
        cfg["mtp"] = False

    if params.get("vision") and native_path:
        vis_exe = discover_latest_vision_exe()
        mmproj_cands: list[Path] = []
        if Path(native_path).parent.is_dir():
            mmproj_cands.extend(sorted(Path(native_path).parent.glob("*mmproj*.gguf")))
        if vis_exe and mmproj_cands:
            cfg["vision"] = {
                "exe": vis_exe,
                "mmproj": str(mmproj_cands[0]),
                "model": native_path,
                "gpu": False,
                "max_tokens": 300,
                "threads": 16,
            }

    extra_env = parse_env_text(str(profile.get("env_text", "")))
    if extra_env:
        cfg["env"] = dict(extra_env)

    cfg["log"] = str(LOG_DIR / "engine-stderr.log")

    tmp = STANDALONE_CFG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STANDALONE_CFG_PATH)
    return cfg, control_dir, exe


class TcpPortForwarder:
    """Zero-overhead TCP forwarder so Desktop's remote share port (47832) seamlessly reaches the standalone API."""

    def __init__(self, listen_port: int, target_port: int, listen_host: str = "0.0.0.0") -> None:
        self.listen_host = listen_host
        self.listen_port = int(listen_port)
        self.target_port = int(target_port)
        self._stop = threading.Event()
        self._srv: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._clients: set[socket.socket] = set()

    def start(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.listen_host, self.listen_port))
        srv.listen(64)
        srv.settimeout(0.5)
        self._srv = srv
        self._thread = threading.Thread(target=self._accept_loop, name=f"tcp-fwd-{self.listen_port}", daemon=True)
        self._thread.start()

    def _register(self, s: socket.socket) -> None:
        with self._lock:
            self._clients.add(s)

    def _unregister(self, s: socket.socket) -> None:
        with self._lock:
            self._clients.discard(s)
        try:
            s.close()
        except OSError:
            pass

    def _pipe(self, src: socket.socket, dst: socket.socket) -> None:
        try:
            while not self._stop.is_set():
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def _handle_client(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        self._register(client)
        try:
            upstream = socket.create_connection(("127.0.0.1", self.target_port), timeout=5.0)
            upstream.settimeout(None)
            client.settimeout(None)
            self._register(upstream)
            t1 = threading.Thread(target=self._pipe, args=(client, upstream), daemon=True)
            t2 = threading.Thread(target=self._pipe, args=(upstream, client), daemon=True)
            t1.start()
            t2.start()
            t1.join()
            t2.join()
        except OSError:
            pass
        finally:
            self._unregister(client)
            if upstream is not None:
                self._unregister(upstream)

    def _accept_loop(self) -> None:
        while not self._stop.is_set() and self._srv is not None:
            try:
                client, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(client,), daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        if self._srv is not None:
            try:
                self._srv.close()
            except OSError:
                pass
            self._srv = None
        with self._lock:
            socks = list(self._clients)
            self._clients.clear()
        for s in socks:
            try:
                s.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None


def _probe_standalone_health(port: int, timeout: float = 1.2) -> tuple[bool, bool, dict[str, Any] | None]:
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/health", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(data, dict):
                    return True, bool(data.get("loaded")), data
                return True, False, None
    except Exception:
        pass
    return False, False, None


DEFAULT_LIB_DIRS = discover_default_lib_dirs()

SCAN_ENGINE_ROOTS = [
    ("官方引擎 (Shapes)", STRATA_ROOT / "components" / "shapes" / "q4_lite" / "engine"),
    ("官方引擎 (Base)", STRATA_ROOT / "components" / "engine"),
    ("自定义引擎 (Custom)", STRATA_ROOT / "custom"),
    ("本地引擎 (engines)", HERE / "engines"),
]
OPT4090_DIR = Path(os.environ.get("STRATA_OPT_DIR") or (HERE / "opt"))
CALIBRATED_PATH = OPT4090_DIR / "v12_calibrated_profiles.json"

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
        self.port: int | None = None
        self.api_key: str = ""
        self.compat_port: int | None = None
        self.compat_forwarder: TcpPortForwarder | None = None
        self.compat_error: str | None = None
        self.config_path: str | None = None

    def is_running(self) -> bool:
        with self.lock:
            return self.proc is not None and self.proc.poll() is None

    def _stop_forwarder_locked(self) -> None:
        if self.compat_forwarder is not None:
            try:
                self.compat_forwarder.stop()
            except Exception:
                pass
            self.compat_forwarder = None
        self.compat_port = None
        self.compat_error = None

    def status(self) -> dict[str, Any]:
        with self.lock:
            running = self.proc is not None and self.proc.poll() is None
            exit_code = None
            if self.proc is not None and not running:
                exit_code = self.proc.returncode
                if self.compat_forwarder is not None:
                    self._stop_forwarder_locked()
            port = self.port
            api_key = self.api_key
            compat_port = self.compat_port
            compat_error = self.compat_error
            pid = self.proc.pid if running and self.proc else None
            profile_id = self.profile_id
            profile_name = self.profile_name
            started_at = self.started_at
            command_str = " ".join(_quote_arg(x) for x in self.command)

        api_reachable = False
        api_ready = False
        health: dict[str, Any] | None = None
        if running and port:
            api_reachable, api_ready, health = _probe_standalone_health(port, timeout=1.2)
        phase = "ready" if (running and api_ready) else ("loading" if running else "stopped")

        return {
            "running": running,
            "pid": pid,
            "exit_code": exit_code,
            "profile_id": profile_id,
            "profile_name": profile_name,
            "started_at": started_at,
            "command": command_str,
            "port": port,
            "api_key": api_key,
            "compat_port": compat_port,
            "compat_error": compat_error,
            "api_reachable": api_reachable,
            "api_ready": api_ready,
            "phase": phase,
            "health": health,
        }

    def start(
        self,
        profile: dict[str, Any],
        *,
        api_key: str | None = None,
        compat_share_port_enabled: bool = True,
    ) -> dict[str, Any]:
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                raise RuntimeError(f"已有进程正在运行 (PID {self.proc.pid})，请先停止。")

            port = int(profile.get("port") or discover_strata_desktop_configured_port())
            if not (1 <= port <= 65535):
                raise ValueError(f"无效端口号: {port}")

            ui_state = load_ui_state()
            effective_key = str(ui_state.get("api_key") if api_key is None else api_key).strip()
            cfg, control_dir, resolved_exe = build_standalone_config(profile, port, effective_key)
            py_exe = discover_control_python()

            cmd = [
                py_exe,
                "-u",
                "-m",
                "serve.server",
                "--engine",
                "strata",
                "--config",
                str(STANDALONE_CFG_PATH),
                "--host",
                "0.0.0.0",
                "--port",
                str(port),
                "--api-key",
                effective_key if effective_key else "none",
            ]

            env = os.environ.copy()
            env["PYTHONUNBUFFERED"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            path_parts = [str(Path(resolved_exe).parent)]
            for d in cfg.get("lib_dirs") or []:
                ds = str(d).strip()
                if ds and Path(ds).is_dir() and ds not in path_parts:
                    path_parts.append(ds)
            env["PATH"] = os.pathsep.join(path_parts + [env.get("PATH", "")])

            extra_env = parse_env_text(str(profile.get("env_text", "")))
            env.update(extra_env)

            p_cfg = profile.get("params", {}) or {}
            ng_enabled = bool(p_cfg.get("ngram_enabled")) and engine_supports_ngram(resolved_exe)
            if ng_enabled:
                ng_mmap = str(p_cfg.get("ngram_mmap") or "").strip() or str(DEFAULT_NGRAM_MMAP)
                ng_upd = "on" if p_cfg.get("ngram_update", True) else "off"
                env["STRATA_NGRAM_MMAP"] = ng_mmap
                env["STRATA_NGRAM_UPDATE"] = ng_upd
            else:
                env.pop("STRATA_NGRAM_MMAP", None)
                env.pop("STRATA_NGRAM_UPDATE", None)

            if self.log_handle:
                try:
                    self.log_handle.close()
                except OSError:
                    pass
            self.log_handle = open(LAST_LOG_PATH, "w", encoding="utf-8", errors="replace")
            header = (
                f"[Strata配置启动器 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] "
                f"Starting standalone OpenAI/Anthropic API server (0.0.0.0:{port}, "
                f"api_key={'set' if effective_key else 'none'})\n"
                f"[Strata配置启动器] Control dir: {control_dir}\n"
                f"[Strata配置启动器] Config: {STANDALONE_CFG_PATH}\n"
                f"[Strata配置启动器] Engine exe: {resolved_exe}\n"
                f"[Strata配置启动器] Command: {' '.join(_quote_arg(x) for x in cmd)}\n"
            )
            if extra_env:
                header += f"[Strata配置启动器] Extra env: {extra_env}\n"
            self.log_handle.write(header)
            self.log_handle.flush()

            creationflags = _NO_WINDOW
            self.proc = subprocess.Popen(
                cmd,
                cwd=str(control_dir),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=self.log_handle,
                stderr=subprocess.STDOUT,
                text=True,
                creationflags=creationflags,
            )
            self.profile_id = profile.get("id")
            self.profile_name = profile.get("name")
            self.started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self.command = cmd
            self.port = port
            self.api_key = effective_key
            self.config_path = str(STANDALONE_CFG_PATH)
            self._stop_forwarder_locked()

            if compat_share_port_enabled and port != COMPAT_SHARE_PORT:
                fwd = TcpPortForwarder(COMPAT_SHARE_PORT, port)
                try:
                    fwd.start()
                    self.compat_forwarder = fwd
                    self.compat_port = COMPAT_SHARE_PORT
                    self.log_handle.write(
                        f"[Strata配置启动器] Desktop compat port forwarder listening on 0.0.0.0:{COMPAT_SHARE_PORT} -> 127.0.0.1:{port}\n"
                    )
                    self.log_handle.flush()
                except OSError as exc:
                    self.compat_error = f"端口 {COMPAT_SHARE_PORT} 启动转发失败: {exc}"
                    self.log_handle.write(f"[Strata配置启动器] WARN: {self.compat_error}\n")
                    self.log_handle.flush()

            time.sleep(0.45)
            if self.proc.poll() is not None:
                rc = self.proc.returncode
                self._stop_forwarder_locked()
                if self.log_handle:
                    try:
                        self.log_handle.flush()
                    except OSError:
                        pass
                tail = read_log_tail(20)
                raise RuntimeError(f"单引擎服务启动后立即退出 (exit {rc})：\n{tail}")

            return {
                "running": True,
                "pid": self.proc.pid,
                "profile_id": self.profile_id,
                "profile_name": self.profile_name,
                "started_at": self.started_at,
                "port": self.port,
                "api_key": self.api_key,
                "compat_port": self.compat_port,
                "compat_error": self.compat_error,
                "api_reachable": False,
                "api_ready": False,
                "phase": "loading",
                "command": " ".join(_quote_arg(x) for x in cmd),
            }

    def stop(self) -> dict[str, Any]:
        with self.lock:
            self._stop_forwarder_locked()
            if self.proc is None or self.proc.poll() is not None:
                self.port = None
                return {"stopped": False, "message": "当前没有运行中的进程"}
            pid = self.proc.pid
            try:
                if os.name == "nt":
                    # Snapshot full child process tree (serve.server + strata-host.exe/strata.exe/strata-vision.exe)
                    # BEFORE terminating parent pid so taskkill /T and explicit child cleanup leave zero orphan engines,
                    # while strictly preserving strata-substrate.exe.
                    pmap = _list_win32_processes()
                    exclude = {
                        os.getpid(),
                        *(p for p, info in pmap.items() if str(info.get("name") or "").lower() == "strata-substrate.exe"),
                    }
                    descendants = _collect_descendant_pids({pid}, pmap, exclude)
                    _kill_pids_tree([pid, *sorted(descendants)])
                else:
                    try:
                        self.proc.terminate()
                        self.proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        pass
                if self.proc.poll() is None:
                    self.proc.kill()
                    try:
                        self.proc.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                self.port = None
                if self.log_handle:
                    try:
                        self.log_handle.write(f"\n[Strata配置启动器 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Stopped process tree PID {pid}\n")
                        self.log_handle.flush()
                        self.log_handle.close()
                    except OSError:
                        pass
                    self.log_handle = None
            return {"stopped": True, "pid": pid}


PM = ProcessManager()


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
    args = core.cli_args(json.dumps(p))
    if p.get("ngram_enabled") and engine_supports_ngram(str(profile.get("exe", "") or "")):
        mmap_val = str(p.get("ngram_mmap", "") or "").strip() or str(DEFAULT_NGRAM_MMAP)
        upd_val = "on" if p.get("ngram_update", True) else "off"
        args.extend(["--ngram-mmap", mmap_val, "--ngram-update", upd_val])

    args.extend(parse_extra_args(str(profile.get("extra_args", ""))))
    return args


def scan_engines() -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for group, root in SCAN_ENGINE_ROOTS:
        if not root.exists():
            continue
        for pat in ("strata-host.exe", "strata.exe"):
          for exe in sorted(root.rglob(pat)):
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
            "name": "官方默认 (0.1.84)",
            "exe": official_exe,
            "lib_dirs": [],
            "port": discover_strata_desktop_configured_port(),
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
                "sgf_preset": "",
                "sgf_orbital": "",
                "sgfq": "",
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
            "id": "ada-v11-k16",
            "name": "4090 调优 (v11 smart-k16)",
            "exe": custom_exe,
            "lib_dirs": [str(STRATA_ROOT / "custom" / "q4_lite-4090")],
            "port": discover_strata_desktop_configured_port(),
            "params": {
                "pack": "",
                "native": "",
                "native_dense_gguf": "",
                "ple_gguf": "",
                "ple_io": "direct",
                "ple_row_cache": "1048576",
                "expert_profile": str(STRATA_ROOT / "custom" / "q4_lite-4090" / "expert-profile-40x256-k16.bin"),
                "expert_cache": "auto",
                "prefill": "8192",
                "kv": "int8",
                "vision": True,
                "max_context": "1048576",
                "kv_resident": "32768",
                "kv_mode": "elastic",
                "sgf_preset": "",
                "sgf_orbital": "",
                "sgfq": "",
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
        "api_key": read_default_desktop_api_key(),
        "compat_share_port_enabled": True,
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
                if "api_key" in raw and isinstance(raw.get("api_key"), str):
                    state["api_key"] = raw["api_key"].strip()
                if "compat_share_port_enabled" in raw:
                    state["compat_share_port_enabled"] = bool(raw.get("compat_share_port_enabled"))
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
    if "api_key" in patch:
        val = patch.get("api_key")
        state["api_key"] = "" if val is None else str(val).strip()
    if "compat_share_port_enabled" in patch:
        state["compat_share_port_enabled"] = bool(patch.get("compat_share_port_enabled"))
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


def _load_raw_profile_layout() -> dict[str, Any] | None:
    if not PROFILE_FOLDERS_PATH.is_file():
        return None
    try:
        data = json.loads(PROFILE_FOLDERS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return None


def assign_version_tags(profiles):
    """Keep per-version numbers stable across folder moves without editing user names."""
    used = {}
    pending = []
    for profile in profiles:
        tag = profile.pop("version_tag", "")
        match = re.match(r"^[vV]\d+(?:\.\d+)*(?![\d.]|-\d{3}\b)", str(profile.get("name", "")))
        if not match:
            continue
        version = match.group()
        numbers = used.setdefault(version.lower(), set())
        existing = re.fullmatch(re.escape(version) + r"-(\d{3,})", str(tag), re.I)
        number = int(existing[1]) if existing else 0
        if number and number not in numbers:
            numbers.add(number)
            profile["version_tag"] = f"{version}-{number:03d}"
        else:
            pending.append((profile, version))
    for profile, version in pending:
        numbers = used[version.lower()]
        number = max(numbers, default=0) + 1
        numbers.add(number)
        profile["version_tag"] = f"{version}-{number:03d}"


def normalize_profile_layout(
    profiles: list[dict[str, Any]],
    raw_layout: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Self-healing layout normalizer: deduplicates folders, clears dangling folder_id,
    guarantees every folder and root profile appears once in root_order, and sorts profiles
    in visual traversal order without dropping or duplicating any record."""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

    clean_folders: list[dict[str, Any]] = []
    folder_by_id: dict[str, dict[str, Any]] = {}
    raw_folders = raw_layout.get("folders") if isinstance(raw_layout, dict) else None
    if isinstance(raw_folders, list):
        for item in raw_folders:
            if not isinstance(item, dict):
                continue
            fid = str(item.get("id") or "").strip()
            if not fid or fid in folder_by_id:
                continue
            fname = str(item.get("name") or "").strip() or "未命名文件夹"
            fopen = bool(item.get("open", True))
            fupdated = str(item.get("updated_at") or "").strip() or now_str
            folder_rec = {
                "id": fid,
                "name": fname,
                "open": fopen,
                "updated_at": fupdated,
            }
            folder_by_id[fid] = folder_rec
            clean_folders.append(folder_rec)

    norm_profiles: list[dict[str, Any]] = []
    profile_by_id: dict[str, dict[str, Any]] = {}
    for item in profiles or []:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or "").strip()
        if not pid or pid in profile_by_id:
            continue
        rec = dict(item)
        fid = str(rec.get("folder_id") or "").strip()
        if fid and fid in folder_by_id:
            rec["folder_id"] = fid
        elif "folder_id" in rec:
            rec["folder_id"] = ""
        profile_by_id[pid] = rec
        norm_profiles.append(rec)

    valid_tokens: set[str] = {f"folder:{fid}" for fid in folder_by_id}
    for rec in norm_profiles:
        if not str(rec.get("folder_id") or "").strip():
            valid_tokens.add(f"profile:{rec['id']}")

    clean_root_order: list[str] = []
    seen_tokens: set[str] = set()
    raw_root = raw_layout.get("root_order") if isinstance(raw_layout, dict) else None
    if isinstance(raw_root, list):
        for tok in raw_root:
            if isinstance(tok, str) and tok in valid_tokens and tok not in seen_tokens:
                clean_root_order.append(tok)
                seen_tokens.add(tok)

    for folder_rec in clean_folders:
        tok = f"folder:{folder_rec['id']}"
        if tok not in seen_tokens:
            clean_root_order.append(tok)
            seen_tokens.add(tok)

    for rec in norm_profiles:
        if not str(rec.get("folder_id") or "").strip():
            tok = f"profile:{rec['id']}"
            if tok not in seen_tokens:
                clean_root_order.append(tok)
                seen_tokens.add(tok)

    members_by_folder: dict[str, list[dict[str, Any]]] = {fid: [] for fid in folder_by_id}
    for rec in norm_profiles:
        fid = str(rec.get("folder_id") or "").strip()
        if fid and fid in members_by_folder:
            members_by_folder[fid].append(rec)

    clean_root_order.sort(key=lambda token: token.startswith("profile:"))
    ordered_profiles: list[dict[str, Any]] = []
    ordered_folders: list[dict[str, Any]] = []
    for tok in clean_root_order:
        if tok.startswith("profile:"):
            pid = tok[len("profile:"):]
            rec = profile_by_id.get(pid)
            if rec is not None:
                ordered_profiles.append(rec)
        elif tok.startswith("folder:"):
            fid = tok[len("folder:"):]
            folder_rec = folder_by_id.get(fid)
            if folder_rec is not None:
                ordered_folders.append(folder_rec)
                ordered_profiles.extend(members_by_folder.get(fid) or [])

    assign_version_tags(ordered_profiles)
    return ordered_profiles, {
        "folders": ordered_folders,
        "root_order": clean_root_order,
    }


def load_profile_layout(
    profiles: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    raw_profiles = load_profiles() if profiles is None else profiles
    raw_layout = _load_raw_profile_layout()
    return normalize_profile_layout(raw_profiles, raw_layout)


def save_profile_layout(
    profiles: list[dict[str, Any]],
    layout: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    norm_profiles, norm_layout = normalize_profile_layout(profiles, layout)
    save_profiles(norm_profiles)
    tmp = PROFILE_FOLDERS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(norm_layout, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(PROFILE_FOLDERS_PATH)
    return norm_profiles, norm_layout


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


def _collect_descendant_pids(roots: set[int], pmap: dict[int, dict[str, Any]], exclude: set[int]) -> set[int]:
    descendants: set[int] = set()
    frontier = set(roots) - exclude
    while frontier:
        nxt: set[int] = set()
        for pid, info in pmap.items():
            if pid in exclude or pid in descendants or pid in roots:
                continue
            if int(info.get("ppid") or 0) in frontier:
                descendants.add(pid)
                nxt.add(pid)
        frontier = nxt
    return descendants


def _read_strata_runtime_pids(pmap: dict[int, dict[str, Any]], exclude: set[int]) -> tuple[set[int], set[int]]:
    """Read live Strata Desktop runtime host PIDs and managed engine/server PIDs from %LOCALAPPDATA%\\Strata."""
    host_pids: set[int] = set()
    engine_pids: set[int] = set()
    rt_dir = STRATA_ROOT / "runtime"
    if rt_dir.is_dir():
        for jf in rt_dir.glob("*.json"):
            try:
                data = json.loads(jf.read_text(encoding="utf-8-sig"))
                if not isinstance(data, dict):
                    continue
                hpid = int(data.get("host_pid") or 0)
                if hpid and hpid not in exclude and pmap.get(hpid, {}).get("name", "").lower() == "node.exe":
                    host_pids.add(hpid)
                cpid = int(data.get("pid") or 0)
                cname = pmap.get(cpid, {}).get("name", "").lower()
                if cpid and cpid not in exclude and cname.startswith(("python", "strata")):
                    engine_pids.add(cpid)
            except Exception:
                pass
    procs_dir = STRATA_ROOT / "procs"
    if procs_dir.is_dir():
        for jf in procs_dir.glob("*.json"):
            try:
                data = json.loads(jf.read_text(encoding="utf-8-sig"))
                if not isinstance(data, dict):
                    continue
                for cand in (
                    int(data.get("pid") or 0),
                    int((data.get("parent") or {}).get("pid") or 0) if isinstance(data.get("parent"), dict) else 0,
                ):
                    cname = pmap.get(cand, {}).get("name", "").lower()
                    if cand and cand not in exclude and cname.startswith(("python", "strata")):
                        engine_pids.add(cand)
            except Exception:
                pass
    return host_pids, engine_pids


def _query_strata_processes(
    *,
    pmap: dict[int, dict[str, Any]] | None = None,
    port_to_pids: dict[int, list[int]] | None = None,
    pid_to_ports: dict[int, list[int]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Inspect running Strata Desktop, desktop host node.exe, and inference engine processes (never strata-substrate.exe)."""
    out: dict[str, list[dict[str, Any]]] = {"desktop": [], "desktop_host": [], "engines": []}
    if os.name != "nt":
        return out

    my_pid = os.getpid()
    if pmap is None:
        pmap = _list_win32_processes()
    if port_to_pids is None or pid_to_ports is None:
        port_to_pids, pid_to_ports = _get_listening_tcp_ports()

    exclude_pids = {my_pid} | {
        pid for pid, info in pmap.items() if str(info.get("name") or "").lower() == "strata-substrate.exe"
    }

    desktop_pids: list[int] = [
        pid for pid, info in pmap.items()
        if pid not in exclude_pids and str(info.get("name") or "").lower() == "strata-desktop.exe"
    ]
    desktop_tree = _collect_descendant_pids(set(desktop_pids), pmap, exclude_pids)
    runtime_host_pids, runtime_engine_pids = _read_strata_runtime_pids(pmap, exclude_pids)

    host_pid_set: set[int] = {
        pid for pid in (desktop_tree | runtime_host_pids)
        if pid not in exclude_pids and str(pmap.get(pid, {}).get("name") or "").lower() == "node.exe"
    }
    live_host_port = discover_desktop_host_port(
        list(host_pid_set) if host_pid_set else None,
        port_to_pids=port_to_pids,
        pid_to_ports=pid_to_ports,
    )
    if live_host_port is not None:
        for p in (live_host_port, live_host_port + 1):
            for opid in port_to_pids.get(p, []):
                if opid not in exclude_pids and str(pmap.get(opid, {}).get("name") or "").lower() == "node.exe":
                    host_pid_set.add(opid)

    host_tree = _collect_descendant_pids(host_pid_set, pmap, exclude_pids)
    engine_pid_set: set[int] = set(runtime_engine_pids)
    for pid, info in pmap.items():
        if pid in exclude_pids:
            continue
        lname = str(info.get("name") or "").lower()
        if lname in ("strata.exe", "strata-host.exe", "strata-vision.exe"):
            engine_pid_set.add(pid)
        elif lname.startswith("python") and (pid in desktop_tree or pid in host_tree):
            engine_pid_set.add(pid)

    # Catch any standalone serve.server python process listening on common Strata ports even without runtime files.
    cfg_port = discover_strata_desktop_configured_port()
    for p in {cfg_port, COMPAT_SHARE_PORT, 8080, *range(18500, 18510)}:
        for opid in port_to_pids.get(p, []):
            if opid in exclude_pids or opid in engine_pid_set:
                continue
            lname = str(pmap.get(opid, {}).get("name") or "").lower()
            if lname.startswith("python"):
                ok_h, _, _ = _probe_standalone_health(p, timeout=0.5)
                if ok_h:
                    engine_pid_set.add(opid)

    out["desktop"] = [pmap[p] for p in sorted(desktop_pids) if p in pmap]
    out["desktop_host"] = [pmap[p] for p in sorted(host_pid_set) if p in pmap]
    out["engines"] = [pmap[p] for p in sorted(engine_pid_set) if p in pmap]
    return out


def inspect_ports_occupants(
    ports: list[int],
    *,
    pmap: dict[int, dict[str, Any]] | None = None,
    port_to_pids: dict[int, list[int]] | None = None,
) -> dict[int, dict[str, Any]]:
    """Batch-check whether TCP ports are listening locally and identify owning processes (< 45 ms, zero pwsh dependency)."""
    uniq = sorted({int(p) for p in ports if 0 < int(p) < 65536})
    result: dict[int, dict[str, Any]] = {p: {"port": p, "in_use": False, "owners": []} for p in uniq}
    if not uniq:
        return result

    if os.name == "nt":
        if pmap is None:
            pmap = _list_win32_processes()
        if port_to_pids is None:
            port_to_pids, _ = _get_listening_tcp_ports()
        for p in uniq:
            for opid in port_to_pids.get(p, []):
                result[p]["in_use"] = True
                proc = pmap.get(opid) or {"pid": opid, "name": "unknown", "cmd": ""}
                if not any(o.get("pid") == opid for o in result[p]["owners"]):
                    result[p]["owners"].append(proc)
            if not result[p]["in_use"] and _is_tcp_port_in_use_probe(p):
                result[p]["in_use"] = True
    else:
        for p in uniq:
            try:
                with socket.create_connection(("127.0.0.1", p), timeout=0.2):
                    result[p]["in_use"] = True
            except OSError:
                pass
    return result


def get_desktop_status(
    procs: dict[str, list[dict[str, Any]]] | None = None,
    *,
    port_to_pids: dict[int, list[int]] | None = None,
    pid_to_ports: dict[int, list[int]] | None = None,
) -> dict[str, Any]:
    if port_to_pids is None or pid_to_ports is None:
        port_to_pids, pid_to_ports = _get_listening_tcp_ports()
    if procs is None:
        procs = _query_strata_processes(port_to_pids=port_to_pids, pid_to_ports=pid_to_ports)
    dp = [int(x["pid"]) for x in procs["desktop"] if x.get("pid")]
    ep = [int(x["pid"]) for x in procs["engines"] if x.get("pid")]
    hp = [int(x["pid"]) for x in procs["desktop_host"] if x.get("pid")]

    host_port = discover_desktop_host_port(
        host_pids=hp if hp else None,
        port_to_pids=port_to_pids,
        pid_to_ports=pid_to_ports,
    )
    host_api_ready = host_port is not None
    host_api_url = f"http://127.0.0.1:{host_port}" if host_port is not None else None
    loaded_instances: list[dict[str, Any]] = []
    if host_port is not None:
        try:
            native_state = _desktop_api("GET", "/api/native", port=host_port, timeout=2.0)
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
        "running": bool(dp or ep or hp or host_api_ready),
        "desktop_pids": dp,
        "desktop_host_pids": hp,
        "engine_pids": ep,
        "host_api_ready": host_api_ready,
        "host_api_url": host_api_url,
        "host_port": host_port,
        "configured_port": discover_strata_desktop_configured_port(),
        "loaded_instances": loaded_instances,
    }


def _list_engine_pids() -> list[int]:
    """Return ONLY model/engine PIDs (strata.exe, strata-host.exe, strata-vision.exe, serve.server python). Never Desktop or strata-substrate.exe."""
    procs = _query_strata_processes()
    return [int(x["pid"]) for x in procs["engines"] if x.get("pid")]


def precheck_launch_conflicts(port: int, check_compat_port: bool = True) -> dict[str, Any]:
    """Detect whether Strata Desktop, stray Strata engines, or target/compat ports conflict with standalone launch."""
    port = int(port)
    pmap = _list_win32_processes()
    port_to_pids, pid_to_ports = _get_listening_tcp_ports()
    procs = _query_strata_processes(pmap=pmap, port_to_pids=port_to_pids, pid_to_ports=pid_to_ports)
    desktop_st = get_desktop_status(procs=procs, port_to_pids=port_to_pids, pid_to_ports=pid_to_ports)
    pm_st = PM.status()
    items: list[dict[str, Any]] = []

    ports_to_check = [(port, False)]
    if check_compat_port and port != COMPAT_SHARE_PORT:
        ports_to_check.append((COMPAT_SHARE_PORT, True))
    occ_map = inspect_ports_occupants([p for p, _ in ports_to_check], pmap=pmap, port_to_pids=port_to_pids)

    desktop_related_pids: set[int] = {
        *desktop_st["desktop_pids"],
        *desktop_st["desktop_host_pids"],
    }
    desktop_held_ports: list[int] = []
    for p, _ in ports_to_check:
        owners = occ_map[p]["owners"]
        if any(int(o.get("pid") or 0) in desktop_related_pids for o in owners) or (
            desktop_st["host_port"] == p and occ_map[p]["in_use"]
        ):
            desktop_held_ports.append(p)

    has_desktop_conflict = bool(
        desktop_st["desktop_pids"]
        or desktop_st["desktop_host_pids"]
        or desktop_st["host_api_ready"]
        or desktop_held_ports
    )

    if has_desktop_conflict:
        parts: list[str] = []
        if desktop_held_ports:
            parts.append("占用同款 API 端口 " + ", ".join(str(p) for p in desktop_held_ports))
        elif desktop_st["host_port"]:
            parts.append(f"桌面服务端口 {desktop_st['host_port']}")
        if desktop_st["desktop_pids"]:
            parts.append("桌面 PID " + ", ".join(str(p) for p in desktop_st["desktop_pids"]))
        elif desktop_st["desktop_host_pids"]:
            parts.append("后台服务 PID " + ", ".join(str(p) for p in desktop_st["desktop_host_pids"]))
        if desktop_st["loaded_instances"]:
            labels = [str(i.get("label") or i.get("model") or i.get("id")) for i in desktop_st["loaded_instances"]]
            parts.append(f"已加载模型: {', '.join(labels)}")
        items.append({
            "kind": "desktop",
            "title": "Strata Desktop 桌面版正在运行",
            "detail": " · ".join(parts) or "检测到桌面版正在运行",
        })

    if pm_st["running"]:
        items.append({
            "kind": "standalone",
            "title": "启动器已运行一个单引擎实例",
            "detail": f"{pm_st.get('profile_name') or '单引擎'} (PID {pm_st.get('pid')} · 端口 {pm_st.get('port')})",
        })

    pm_pid = int(pm_st.get("pid") or 0) if pm_st.get("running") else 0
    visible_engines = [x for x in procs["engines"] if int(x.get("pid") or 0) != pm_pid]
    if visible_engines:
        desc = ", ".join(f"{x.get('name')} (PID {x.get('pid')})" for x in visible_engines[:6])
        if len(visible_engines) > 6:
            desc += f" 等 {len(visible_engines)} 个进程"
        items.append({
            "kind": "engine",
            "title": "后台 Strata 推理引擎进程正在运行",
            "detail": desc,
        })

    port_conflicts: list[dict[str, Any]] = []
    my_pid = os.getpid()
    for p, is_compat in ports_to_check:
        occ = occ_map[p]
        owners = [o for o in occ["owners"] if int(o.get("pid") or 0) != my_pid]
        own_compat_active = bool(is_compat and pm_st.get("running") and pm_st.get("compat_port") == p and not owners)
        is_occupied = occ["in_use"] and not own_compat_active
        if is_occupied:
            port_conflicts.append({"port": p, "is_compat": is_compat, "owners": owners})
            non_desktop_owners = [o for o in owners if int(o.get("pid") or 0) not in desktop_related_pids]
            if not (has_desktop_conflict and p in desktop_held_ports and not non_desktop_owners):
                shown_owners = non_desktop_owners or owners
                owner_desc = ", ".join(f"{o.get('name')} (PID {o.get('pid')})" for o in shown_owners) or "未知进程 / 系统保留"
                items.append({
                    "kind": "compat_port" if is_compat else "port",
                    "title": f"{'桌面版共享兼容端口' if is_compat else '目标 API 端口'} {p} 已被占用",
                    "detail": f"占用进程: {owner_desc}",
                })

    return {
        "has_conflict": bool(items),
        "has_desktop_conflict": has_desktop_conflict,
        "port": port,
        "compat_port": COMPAT_SHARE_PORT if (check_compat_port and port != COMPAT_SHARE_PORT) else None,
        "items": items,
        "desktop": desktop_st,
        "engines": procs["engines"],
        "port_conflicts": port_conflicts,
    }


def cleanup_conflicts_for_standalone(port: int, check_compat_port: bool = True) -> dict[str, Any]:
    """Gracefully stop Strata Desktop, stray engine processes, and port occupants while preserving strata-substrate.exe."""
    port = int(port)
    stopped_pids: list[int] = []
    unloaded: list[str] = []

    if PM.is_running():
        res = PM.stop()
        if res.get("pid"):
            stopped_pids.append(int(res["pid"]))

    procs = _query_strata_processes()
    hp = [int(x["pid"]) for x in procs["desktop_host"] if x.get("pid")]

    # 1. Try graceful unload inside Desktop so VRAM releases cleanly before stopping Desktop.
    host_port = discover_desktop_host_port(host_pids=hp)
    if host_port is not None:
        try:
            native_state = _desktop_api("GET", "/api/native?refresh=1", port=host_port, timeout=4.0)
            for inst in list(native_state.get("instances") or []):
                inst_id = inst.get("id")
                if not inst_id:
                    continue
                try:
                    _desktop_api("POST", f"/api/native/instances/{inst_id}/unload", {}, port=host_port, timeout=15.0)
                    unloaded.append(str(inst_id))
                except Exception:
                    pass
        except Exception:
            pass

    # 2. Stop Strata Desktop + Desktop host node.exe + all Strata engine processes (NEVER strata-substrate.exe).
    stopped_pids.extend(stop_desktop_processes())

    # 3. Also terminate any remaining process holding the target API port (or compat port 47832),
    # strictly excluding launcher itself and strata-substrate.exe.
    my_pid = os.getpid()
    ports_to_free = [port] + ([COMPAT_SHARE_PORT] if (check_compat_port and port != COMPAT_SHARE_PORT) else [])
    if os.name == "nt":
        extra_kill: list[int] = []
        occ_map = inspect_ports_occupants(ports_to_free)
        for p in ports_to_free:
            for o in occ_map[p]["owners"]:
                opid = int(o.get("pid") or 0)
                oname = str(o.get("name") or "").lower()
                if opid and opid != my_pid and oname != "strata-substrate.exe" and opid not in extra_kill:
                    extra_kill.append(opid)
        if extra_kill:
            for opid in extra_kill:
                subprocess.run(
                    ["taskkill", "/PID", str(opid), "/T", "/F"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    creationflags=_NO_WINDOW,
                )
            stopped_pids.extend(extra_kill)

    # 4. Wait until ports and engine PIDs are completely released.
    deadline = time.time() + 12.0
    while time.time() < deadline:
        engines_left = _list_engine_pids()
        occ_map = inspect_ports_occupants(ports_to_free)
        ports_busy = [p for p in ports_to_free if occ_map[p]["in_use"]]
        if not engines_left and not ports_busy:
            break
        time.sleep(0.4)

    return {
        "unloaded_instances": unloaded,
        "stopped_pids": list(dict.fromkeys(stopped_pids)),
        "ports_checked": ports_to_free,
    }


def _kill_pids_tree(pids: list[int]) -> list[int]:
    """Terminate process trees via native taskkill, strictly protecting launcher and strata-substrate.exe."""
    if os.name != "nt" or not pids:
        return []
    pmap = _list_win32_processes()
    my_pid = os.getpid()
    safe_pids: list[int] = []
    for p in pids:
        ip = int(p)
        if ip <= 0 or ip == my_pid or ip in safe_pids:
            continue
        if str(pmap.get(ip, {}).get("name") or "").lower() == "strata-substrate.exe":
            continue
        safe_pids.append(ip)
    for ip in safe_pids:
        subprocess.run(
            ["taskkill", "/PID", str(ip), "/T", "/F"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=_NO_WINDOW,
        )
    if safe_pids:
        deadline = time.time() + 4.0
        while time.time() < deadline:
            cur = _list_win32_processes()
            if not any(ip in cur for ip in safe_pids):
                break
            time.sleep(0.2)
    return safe_pids


def stop_engine_processes_only(wait_timeout_s: float = 12.0, force_immediately: bool = False) -> list[int]:
    """Wait briefly for engine processes to exit (e.g. after unload), then kill ONLY stray engine PIDs."""
    if os.name != "nt":
        return []
    if not force_immediately and wait_timeout_s > 0:
        deadline = time.time() + wait_timeout_s
        while time.time() < deadline:
            if not _list_engine_pids():
                return []
            time.sleep(0.5)
    pids = _list_engine_pids()
    if not pids:
        return []
    return _kill_pids_tree(pids)


def hotswap_desktop_model(profile: dict[str, Any]) -> dict[str, Any]:
    """Unload active model(s) inside running Desktop, update config, and load the new model without closing Desktop/tunnel."""
    host_port = discover_desktop_host_port()
    if host_port is None:
        raise RuntimeError("未能连上 Strata 桌面版内部控制接口")

    native_state = _desktop_api("GET", "/api/native?refresh=1", port=host_port, timeout=8.0)

    # Best-effort cancel any in-flight operation (e.g. previous model load).
    active_op = native_state.get("operation")
    if isinstance(active_op, dict) and active_op.get("id"):
        try:
            _desktop_api("POST", f"/api/native/operations/{active_op['id']}/cancel", {}, port=host_port, timeout=10.0)
        except Exception:
            pass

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

    # Ensure VRAM and port 8080 are completely free before loading the new engine/config.
    killed_stray = stop_engine_processes_only(wait_timeout_s=12.0 if unloaded else 1.5)

    sync_res = apply_to_strata_config(profile)
    model_id = sync_res["model_id"]

    # Refresh Desktop's cached config view before triggering the new load.
    try:
        _desktop_api("GET", "/api/native?refresh=1", port=host_port, timeout=8.0)
    except Exception:
        pass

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
        "desktop_kept_alive": True,
        "restarted": False,
        "auto_loaded": True,
        "host_port": host_port,
        "unloaded": unloaded,
        "killed_stray_engine_pids": killed_stray,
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
    procs = _query_strata_processes()
    pids = list(dict.fromkeys(
        int(x["pid"])
        for grp in ("desktop", "desktop_host", "engines")
        for x in procs[grp]
        if x.get("pid") and int(x["pid"]) != os.getpid()
    ))
    if not pids:
        return []
    return _kill_pids_tree(pids)


def apply_to_strata_config(profile: dict[str, Any]) -> dict[str, Any]:
    cfg_path, model_id = resolve_strata_config(profile)
    if not cfg_path.is_file():
        raise FileNotFoundError(f"找不到 Strata 配置文件: {cfg_path}")
    backup_path = cfg_path.with_name(f"{cfg_path.name}.launcher.bak")
    shutil.copy2(cfg_path, backup_path)

    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    exe = str(profile.get("exe", "")).strip()
    is_official_component = (exe == "component:strata-q4-lite") or (str(profile.get("id") or "") == "official-0184")
    cfg["exe"] = "component:strata-q4-lite" if is_official_component else exe
    if is_official_component:
        cfg["lib_dirs"] = []
    else:
        lib_dirs = [str(d).strip() for d in (profile.get("lib_dirs") or [str(Path(exe).parent)]) if str(d).strip()]
        has_cudart = any(Path(d).is_dir() and any(Path(d).glob("cudart64_*.dll")) for d in lib_dirs)
        if not has_cudart:
            for d in discover_default_lib_dirs():
                if Path(d).is_dir() and d not in lib_dirs:
                    lib_dirs.append(d)
        cfg["lib_dirs"] = lib_dirs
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
    if is_official_component:
        cfg["args_written"] = list(cleaned)
    else:
        # Remove `args_written` on custom/v12 profiles so Strata Desktop's `state_epoch.untouched(cfg)`
        # permanently evaluates to False and future Desktop updates will never auto-overwrite this config.
        cfg.pop("args_written", None)
    # Keep user_args aligned with vram_reserve_mib and --batch-mtp so Desktop won't overwrite or strip them.
    vram_reserve = str(params.get("vram_reserve_mib", "") or "").strip()
    user_args: list[str] = ["--vram-reserve-mib", vram_reserve] if vram_reserve else []
    if "--batch-mtp" in cleaned:
        user_args.append("--batch-mtp")
    cfg["user_args"] = user_args

    pack_dir = str(params.get("pack", "") or "").strip()
    if pack_dir:
        tok_dir = Path(pack_dir) / "tokenizer"
        if tok_dir.is_dir():
            cfg["tokenizer"] = str(tok_dir)
    native_path = str(params.get("native", "") or "").strip()
    if isinstance(cfg.get("vision"), dict):
        if native_path:
            cfg["vision"]["model"] = native_path
        cur_vis = str(cfg["vision"].get("exe") or "").strip()
        if not cur_vis or not Path(cur_vis).is_file():
            latest_vis = discover_latest_vision_exe()
            if latest_vis:
                cfg["vision"]["exe"] = latest_vis

    # Keep Desktop's internal install config port (8080) separate from Desktop's external host port (47831/47832)
    # so Strata Control's live_local_servers() never mistakes Desktop's 47831 host proxy for an unmanaged engine.
    desktop_cfg_port = discover_strata_desktop_configured_port()
    req_port = int(profile.get("port") or 0)
    reserved_host_ports = {0, desktop_cfg_port, desktop_cfg_port + 1, STRATA_HOST_DEFAULT_PORT, COMPAT_SHARE_PORT}
    if req_port in reserved_host_ports:
        existing_port = int(cfg.get("port") or 8080)
        cfg["port"] = 8080 if existing_port in reserved_host_ports else existing_port
    else:
        cfg["port"] = req_port
    extra_env = parse_env_text(str(profile.get("env_text", "")))
    if extra_env:
        cfg["env"] = dict(extra_env)
    else:
        cfg.pop("env", None)
    cwd_updated = False
    if ACTIVE_CONTROL_JSON.is_file():
        try:
            act = json.loads(ACTIVE_CONTROL_JSON.read_text(encoding="utf-8"))
            folder = act.get("folder") or act.get("version")
            if folder:
                cand = STRATA_ROOT / "components" / "control" / folder
                if cand.is_dir():
                    cfg["cwd"] = str(cand)
                    cwd_updated = True
        except Exception:
            pass
    if not cwd_updated:
        cur_cwd = str(cfg.get("cwd") or "").strip()
        if (not cur_cwd or not Path(cur_cwd).is_dir()) and STRATA_DESKTOP_EXE is not None:
            fallback_ctrl = STRATA_DESKTOP_EXE.parent / "control"
            if fallback_ctrl.is_dir():
                cfg["cwd"] = str(fallback_ctrl)
    if not str(cfg.get("undeclared_tool_calls") or "").strip():
        cfg["undeclared_tool_calls"] = "call"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"updated": str(cfg_path), "backup": str(backup_path), "model_id": model_id}


def api_lan_interface(body, query):
    import secrets
    # Prefer an active physical interface with a default gateway. Ignore VPN and VM adapters.
    command = r"""
    $ids = @(Get-NetAdapter -Physical | Where-Object Status -eq 'Up' | Select-Object -ExpandProperty ifIndex)
    $preferred = @(Get-NetRoute -DestinationPrefix '0.0.0.0/0' | Select-Object -ExpandProperty InterfaceIndex)
    Get-NetIPAddress -AddressFamily IPv4 -AddressState Preferred |
        Where-Object { $_.InterfaceIndex -in $ids -and !$_.SkipAsSource -and
          $_.IPAddress -match '^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)' } |
        Sort-Object { $_.InterfaceIndex -notin $preferred } |
        Select-Object -First 1 IPAddress,PrefixLength | ConvertTo-Json -Compress
    """
    result = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", command],
                            capture_output=True, timeout=10, creationflags=_NO_WINDOW, check=True)
    interface = json.loads(result.stdout)
    return 200, {"ip": interface["IPAddress"], "bits": interface["PrefixLength"],
                 "key": secrets.token_urlsafe(32)}


_TAILSCALE_LOCK = threading.Lock()


def _tailscale(*args):
    exe = shutil.which("tailscale.exe")
    if not exe:
        raise RuntimeError("未找到 Tailscale，请先安装并登录。")
    result = subprocess.run([exe, *args], stdin=subprocess.DEVNULL, capture_output=True,
                            encoding="utf-8", errors="replace", timeout=8, creationflags=_NO_WINDOW)
    if result.returncode:
        raise RuntimeError("Tailscale 操作失败，请检查连接、Serve 权限和客户端版本。")
    return result.stdout


def api_tailscale(body, query):
    port = str(body["port"])
    target = f"127.0.0.1:{port}"

    def read_rule():
        config = json.loads(_tailscale("serve", "status", "--json")) or {}
        rule = (config.get("TCP") or {}).get(port)
        if rule is not None and rule != {"TCPForward": target}:
            raise RuntimeError(f"端口 {port} 已有其他 Serve 规则，未作修改。")
        if any(active and host.endswith(":" + port)
               for host, active in (config.get("AllowFunnel") or {}).items()):
            raise RuntimeError(f"端口 {port} 存在 Funnel 配置，请先在 Tailscale 中检查。")
        return rule is not None

    try:
        with _TAILSCALE_LOCK:
            status = json.loads(_tailscale("status", "--json"))
            online = status.get("BackendState") == "Running"
            enabled = read_rule()
            requested = body.get("enabled")
            if requested is not None and requested != enabled:
                if requested and not online:
                    return 409, {"error": "请先连接 Tailscale。"}
                if requested:
                    _tailscale("serve", "--bg", f"--tcp={port}", f"tcp://{target}")
                else:
                    _tailscale("serve", f"--tcp={port}", "off")
                enabled = read_rule()
                if enabled != requested:
                    return 409, {"error": "转发状态未更新，请刷新检查。"}
            ips = status.get("TailscaleIPs") or (status.get("Self") or {}).get("TailscaleIPs") or []
            ip = next((addr for addr in ips if "." in addr), "")
            dns = (status.get("Self") or {}).get("DNSName", "").rstrip(".")
            return 200, {"enabled": enabled, "online": online,
                         "urls": [f"http://{host}:{port}/" for host in (ip, dns)
                                  if host and enabled and online]}
    except subprocess.TimeoutExpired:
        return 504, {"error": "Tailscale 响应超时，请刷新检查实际状态。"}
    except (RuntimeError, OSError, ValueError) as exc:
        return 503, {"error": str(exc) if isinstance(exc, RuntimeError) else "无法读取 Tailscale 状态。"}


def api_get_state(body, query):
    with _PROFILE_LAYOUT_LOCK:
        profiles, profile_layout = load_profile_layout()
    return (HTTPStatus.OK, {
        "engines": scan_engines(),
        "assets": scan_assets(),
        "profiles": profiles,
        "profile_layout": profile_layout,
        "ui_state": load_ui_state(),
        "status": PM.status(),
        "network": discover_network_info(),
        "default_api_key": read_default_desktop_api_key(),
        "strata_desktop_port": discover_strata_desktop_configured_port(),
        "compat_share_port": COMPAT_SHARE_PORT,
        "log": read_log_tail(120),
        "default_lib_dirs": discover_default_lib_dirs(),
        "strata_cfg_path": str(STRATA_INSTALL_CFG),
        "default_ngram_mmap": str(DEFAULT_NGRAM_MMAP),
        "ngram": query_ngram_status(),
    })


def api_get_ngram(body, query):
    qs = urllib.parse.parse_qs(query)
    req_path = (qs.get("path") or [""])[0]
    return (HTTPStatus.OK, query_ngram_status(req_path))


_ram_sources = {}
_last_reload = ("", 0.0)


def _action_source(body):
    source = body.get("source")
    return source if source in ("manual", "ai") else ""


def api_get_logs(body, query):
    source, until = _last_reload
    return (HTTPStatus.OK, {
        "status": PM.status(),
        "network": discover_network_info(),
        "reload": {"source": source, "remaining_ms": max(0, int((until - time.monotonic()) * 1000))},
        "log": read_log_tail(180),
    })


def api_get_launch_precheck(body, query):
    qs = urllib.parse.parse_qs(query)
    default_port = discover_strata_desktop_configured_port()
    try:
        port = int((qs.get("port") or [str(default_port)])[0] or str(default_port))
    except ValueError:
        port = default_port
    compat_raw = (qs.get("compat_port") or ["1"])[0].strip().lower()
    check_compat = compat_raw not in ("0", "false", "no", "off")
    return (HTTPStatus.OK, precheck_launch_conflicts(port, check_compat_port=check_compat))


def api_get_desktop_status(body, query):
    return (HTTPStatus.OK, get_desktop_status())


def api_get_substrate(body, query):
    qs = urllib.parse.parse_qs(query)
    pack = (qs.get("pack") or [""])[0].strip()
    native = (qs.get("native") or [""])[0].strip()
    profile = (qs.get("expert_profile") or [""])[0].strip()
    exe_hint = (qs.get("exe") or [""])[0].strip()
    data = query_substrate_status(pack, native, profile, exe_hint)
    data["source"] = _ram_sources.get(str(data.get("holder_pid")), "")
    return (HTTPStatus.OK, data)


def api_get_telemetry(body, query):
    try:
        import sys as _sys
        if str(OPT4090_DIR) not in _sys.path:
            _sys.path.insert(0, str(OPT4090_DIR))
        import v12_telemetry as _vt
        logs = {}
        for lp in (
            LAST_LOG_PATH,
            STRATA_INSTALL_DIR / "strata-qwen4-35b-a3b-ud-q8_k_xl.log",
            STRATA_INSTALL_DIR / "strata-qwen4-35b-a3b-ud-q4_k_m.log",
        ):
            if lp.is_file():
                recs = _vt.parse_log_text(lp.read_text(encoding="utf-8", errors="replace"))
                logs[lp.name] = _vt.summarize_records(recs)
        return (HTTPStatus.OK, {"gpu": _vt.gpu_snapshot(), "logs": logs})
    except Exception as exc:
        return (HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})


def api_get_calibrated_profiles(body, query):
    if CALIBRATED_PATH.is_file():
        return (HTTPStatus.OK, json.loads(CALIBRATED_PATH.read_text(encoding="utf-8")))
    else:
        return (HTTPStatus.OK, {"profiles": []})


def api_get_scan_assets(body, query):
    qs = urllib.parse.parse_qs(query)
    dir_arg = (qs.get("dir") or [""])[0].strip()
    assets = scan_assets(dir_arg or None)
    return (HTTPStatus.OK, {"assets": assets})


def api_post_profiles(body, query):
    name = str(body.get("name", "") or "").strip()
    if not name:
        return (HTTPStatus.BAD_REQUEST, {"error": "配置名称不能为空"})
    with _PROFILE_LAYOUT_LOCK:
        profiles, layout = load_profile_layout()
        valid_folder_ids = {f["id"] for f in layout["folders"]}
        pid = str(body.get("id", "") or "").strip() or f"profile-{uuid.uuid4().hex[:8]}"
        idx = next((i for i, p in enumerate(profiles) if p.get("id") == pid), None)
        if "folder_id" in body:
            req_fid = str(body.get("folder_id") or "").strip()
            folder_id = req_fid if req_fid in valid_folder_ids else ""
        elif idx is not None:
            existing_fid = str(profiles[idx].get("folder_id") or "").strip()
            folder_id = existing_fid if existing_fid in valid_folder_ids else ""
        else:
            folder_id = ""
        record = {
            "id": pid,
            "name": name,
            "exe": str(body.get("exe", "") or "").strip(),
            "lib_dirs": [str(x).strip() for x in (body.get("lib_dirs") or []) if str(x).strip()],
            "port": int(body.get("port") or discover_strata_desktop_configured_port()),
            "params": body.get("params") or {},
            "extra_args": str(body.get("extra_args", "") or ""),
            "env_text": str(body.get("env_text", "") or ""),
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        if folder_id:
            record["folder_id"] = folder_id
        elif idx is not None and "folder_id" in profiles[idx]:
            record["folder_id"] = ""
        if idx is not None:
            record["version_tag"] = profiles[idx].get("version_tag", "")
            profiles[idx] = record
        else:
            profiles.append(record)
            if not folder_id:
                layout["root_order"].append(f"profile:{pid}")
        profiles, layout = save_profile_layout(profiles, layout)
        saved_record = next((p for p in profiles if p.get("id") == pid), record)
    ui_state = save_ui_state({"last_profile_id": pid})
    return (HTTPStatus.OK, {
        "profile": saved_record,
        "profiles": profiles,
        "profile_layout": layout,
        "ui_state": ui_state,
    })


def api_post_profiles_rename(body, query):
    pid = str(body.get("id", "") or "").strip()
    name = str(body.get("name", "") or "").strip()
    if not pid:
        return (HTTPStatus.BAD_REQUEST, {"error": "配置 ID 不能为空"})
    if not name:
        return (HTTPStatus.BAD_REQUEST, {"error": "配置名称不能为空"})
    with _PROFILE_LAYOUT_LOCK:
        profiles, layout = load_profile_layout()
        target = next((p for p in profiles if p.get("id") == pid), None)
        if target is None:
            return (HTTPStatus.NOT_FOUND, {"error": "未找到该配置"})
        target["name"] = name
        target["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        profiles, layout = save_profile_layout(profiles, layout)
        saved = next((p for p in profiles if p.get("id") == pid), target)
    return (HTTPStatus.OK, {
        "profile": saved,
        "profiles": profiles,
        "profile_layout": layout,
    })


def api_post_profile_folders(body, query):
    action = str(body.get("action") or "").strip().lower()
    with _PROFILE_LAYOUT_LOCK:
        profiles, layout = load_profile_layout()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        folders = layout["folders"]
        order = layout["root_order"]
        fid = str(body.get("id") or "").strip()
        name = str(body.get("name") or "").strip()
        token = f"folder:{fid}"
        if action == "create":
            fid = f"folder-{uuid.uuid4().hex[:8]}"
            folders.append({"id": fid, "name": name or "新建文件夹", "open": True, "updated_at": now_str})
            pos = body.get("insert_index")
            order.insert(pos if type(pos) is int and 0 <= pos <= len(order) else 0, f"folder:{fid}")
        else:
            target = next((f for f in folders if f["id"] == fid), None)
            if target is None:
                return 404, {"error": "未找到该文件夹"}
            if action == "rename":
                if not name:
                    return 400, {"error": "文件夹名称不能为空"}
                target.update(name=name, updated_at=now_str)
            elif action == "toggle":
                target["open"] = bool(body.get("open", True))
            elif action == "delete":
                members = []
                for profile in profiles:
                    if profile.get("folder_id") == fid:
                        profile["folder_id"] = ""
                        members.append(f"profile:{profile['id']}")
                pos = order.index(token) if token in order else len(order)
                order[pos:pos+1] = members
                folders.remove(target)
            else:
                return 400, {"error": "不支持的文件夹操作"}
        profiles, layout = save_profile_layout(profiles, layout)
        result = {"profile_layout": layout}
        if action != "toggle":
            result["profiles"] = profiles
        if action == "delete":
            result["deleted"] = fid
        else:
            result["folder"] = next(f for f in layout["folders"] if f["id"] == fid)
        return 200, result


def api_post_profiles_layout(body, query):
    with _PROFILE_LAYOUT_LOCK:
        profiles, layout = load_profile_layout()
        valid_folders = {f["id"] for f in layout["folders"]}
        profile_by_id = {p["id"]: p for p in profiles}

        folder_members = body.get("folder_members")
        reordered_profiles: list[dict[str, Any]]
        if isinstance(folder_members, dict):
            assigned_pids: set[str] = set()
            folder_ordered: list[dict[str, Any]] = []
            for raw_fid, raw_pids in folder_members.items():
                fid = str(raw_fid or "").strip()
                if fid not in valid_folders or not isinstance(raw_pids, list):
                    continue
                for raw_pid in raw_pids:
                    pid = str(raw_pid or "").strip()
                    if pid in profile_by_id and pid not in assigned_pids:
                        rec = dict(profile_by_id[pid])
                        rec["folder_id"] = fid
                        folder_ordered.append(rec)
                        assigned_pids.add(pid)
            root_profiles: list[dict[str, Any]] = []
            for p in profiles:
                pid = p["id"]
                if pid not in assigned_pids:
                    rec = dict(p)
                    if "folder_id" in rec:
                        rec["folder_id"] = ""
                    root_profiles.append(rec)
            reordered_profiles = root_profiles + folder_ordered
        else:
            reordered_profiles = profiles

        req_root_order = body.get("root_order")
        if isinstance(req_root_order, list):
            layout["root_order"] = [str(x) for x in req_root_order if isinstance(x, str)]

        profiles, layout = save_profile_layout(reordered_profiles, layout)
    return (HTTPStatus.OK, {
        "profiles": profiles,
        "profile_layout": layout,
    })


def api_post_ui_state(body, query):
    return (HTTPStatus.OK, {"ui_state": save_ui_state(body)})


def api_post_ngram(body, query):
    action = str(body.get("action") or "status").strip().lower()
    if action == "refresh":
        force = bool(body.get("force", True))
        res = refresh_ngram_corpus(force=force)
        return (HTTPStatus.OK if res.get("ok") else HTTPStatus.INTERNAL_SERVER_ERROR, res)
    req_path = str(body.get("path") or "")
    return (HTTPStatus.OK, query_ngram_status(req_path))


def api_post_launch(body, query):
    port = int(body.get("port") or discover_strata_desktop_configured_port())
    ui_state = load_ui_state()
    compat_enabled = bool(
        body["compat_share_port_enabled"]
        if "compat_share_port_enabled" in body
        else ui_state.get("compat_share_port_enabled", True)
    )
    api_key = (
        str(body.get("api_key") or "").strip()
        if "api_key" in body
        else str(ui_state.get("api_key") or "").strip()
    )
    force_close = bool(body.get("force_close"))

    precheck = precheck_launch_conflicts(port, check_compat_port=compat_enabled)
    if precheck["has_conflict"] and not force_close:
        return (HTTPStatus.CONFLICT, {
            "conflict": True,
            "error": "检测到 Strata 环境正在运行或占用相同端口，请确认是否先关闭现有进程再启动。",
            "precheck": precheck,
        })

    cleaned = None
    if precheck["has_conflict"] and force_close:
        cleaned = cleanup_conflicts_for_standalone(port, check_compat_port=compat_enabled)

    patch: dict[str, Any] = {}
    if "api_key" in body:
        patch["api_key"] = api_key
    if "compat_share_port_enabled" in body:
        patch["compat_share_port_enabled"] = compat_enabled
    if patch:
        save_ui_state(patch)

    res = PM.start(
        body,
        api_key=api_key,
        compat_share_port_enabled=compat_enabled,
    )
    res["network"] = discover_network_info()
    if cleaned is not None:
        res["cleaned_conflicts"] = cleaned
    return (HTTPStatus.OK, res)


def api_post_stop(body, query):
    res = PM.stop()
    return (HTTPStatus.OK, res)


def api_post_substrate(body, query):
    res = control_substrate(body)
    if res.get("ok") and res.get("pid"):
        _ram_sources[str(res["pid"])] = _action_source(body)
    return (HTTPStatus.OK, res)


def api_post_reload_runtime(body, query):
    global _last_reload
    pm_st = PM.status()
    target_port: int | None = None
    auth_key = str(body.get("api_key") or "").strip()
    if pm_st.get("running") and pm_st.get("port"):
        target_port = int(pm_st["port"])
        if not auth_key:
            auth_key = str(pm_st.get("api_key") or "").strip()
    else:
        dst = get_desktop_status()
        for inst in dst.get("loaded_instances") or []:
            if inst.get("port"):
                target_port = int(inst["port"])
                break
    if target_port is None:
        target_port = int(body.get("port") or discover_strata_desktop_configured_port())
    if not auth_key:
        auth_key = str(load_ui_state().get("api_key") or "").strip()
    payload = json.dumps({"dll_path": body.get("dll_path") or None}).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if auth_key:
        headers["Authorization"] = f"Bearer {auth_key}"
    req_obj = urllib.request.Request(
        f"http://127.0.0.1:{target_port}/admin/reload",
        data=payload,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req_obj, timeout=65) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            data["target_port"] = target_port
            if data.get("status") == "ok":
                _last_reload = (_action_source(body), time.monotonic() + 6)
            return (HTTPStatus.OK, data)
    except urllib.error.HTTPError as he:
        raw_err = he.read().decode("utf-8", errors="replace")
        try:
            return (he.code, json.loads(raw_err))
        except Exception:
            return (he.code, {"status": "error", "error": raw_err})
    except Exception as exc:
        return (HTTPStatus.BAD_GATEWAY, {"status": "error", "error": str(exc), "target_port": target_port})


def api_post_apply_strata_config(body, query):
    res = apply_to_strata_config(body)
    return (HTTPStatus.OK, res)


def api_post_scan_dirs(body, query):
    cur = load_scan_dirs()
    if isinstance(body.get("dirs"), list):
        updated = save_scan_dirs(body["dirs"])
    else:
        add_dir = str(body.get("add", "") or "").strip()
        rem_dir = str(body.get("remove", "") or "").strip()
        if add_dir:
            if not Path(add_dir).is_dir():
                return (HTTPStatus.BAD_REQUEST, {"error": f"目录不存在: {add_dir}"})
            cur.append(add_dir)
        if rem_dir:
            cur = [d for d in cur if d.lower() != rem_dir.lower()]
        updated = save_scan_dirs(cur)
    return (HTTPStatus.OK, {"scan_dirs": updated, "assets": scan_assets(updated)})


def api_post_pick_folder(body, query):
    chosen = pick_folder_dialog()
    return (HTTPStatus.OK, {"path": chosen})


def api_post_launch_desktop(body, query):
    if PM.is_running():
        PM.stop()
    if body.get("hotswap"):
        return (HTTPStatus.OK, hotswap_desktop_model(body))
    if body.get("stop_engine_only"):
        stopped_engine_pids = stop_engine_processes_only(force_immediately=True)
        sync_res = apply_to_strata_config(body) if body.get("sync", True) else None
        return (HTTPStatus.OK, {
            "launched": False,
            "hotswapped": False,
            "desktop_kept_alive": True,
            "stopped_engine_only": True,
            "stopped_pids": stopped_engine_pids,
            "synced": sync_res is not None,
            "sync_result": sync_res,
            "model_id": sync_res.get("model_id") if sync_res else None,
        })
    sync_res = None
    if body.get("sync"):
        sync_res = apply_to_strata_config(body)
    stopped_pids: list[int] = []
    if body.get("restart"):
        stopped_pids = stop_desktop_processes()
    else:
        # Clean up any stray standalone engine process before cold-starting Desktop.
        stopped_pids = stop_engine_processes_only(force_immediately=True)
    if os.name == "nt" and STRATA_DESKTOP_LNK.is_file():
        os.startfile(str(STRATA_DESKTOP_LNK))
        target = str(STRATA_DESKTOP_LNK)
    elif STRATA_DESKTOP_EXE is not None and STRATA_DESKTOP_EXE.is_file():
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        subprocess.Popen([str(STRATA_DESKTOP_EXE)], cwd=str(STRATA_DESKTOP_EXE.parent), creationflags=flags)
        target = str(STRATA_DESKTOP_EXE)
    else:
        raise FileNotFoundError(f"未找到 Strata 桌面版入口: {STRATA_DESKTOP_LNK} (可通过 STRATA_DESKTOP_EXE 环境变量指定)")

    auto_load_res = None
    if sync_res and sync_res.get("model_id") and body.get("auto_load", True):
        auto_load_res = wait_and_load_desktop_model(sync_res["model_id"], timeout_s=35.0)

    return (HTTPStatus.OK, {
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


def api_delete_profile(body, query):
    pid = body["id"]
    with _PROFILE_LAYOUT_LOCK:
        profiles, layout = load_profile_layout()
        new_profiles = [p for p in profiles if p.get("id") != pid]
        if len(new_profiles) == len(profiles):
            return (HTTPStatus.NOT_FOUND, {"error": "未找到该配置"})
        profiles, layout = save_profile_layout(new_profiles, layout)
    return (HTTPStatus.OK, {"deleted": pid, "profiles": profiles, "profile_layout": layout})


def api_preview(body, query):
    return 200, {"args": build_cli_args(body)}


def api_profiles(body, query):
    with _PROFILE_LAYOUT_LOCK:
        profiles, layout = load_profile_layout()
    return 200, {"profiles": profiles, "profile_layout": layout}


def dispatch(action, query, raw):
    try:
        body = json.loads(raw)
        if isinstance(body.get("id"), str):
            body["id"] = urllib.parse.unquote(body["id"])
        code, response = globals()["api_" + action](body, query)
    except (ValueError, TypeError) as exc:
        code, response = 400, {"error": str(exc)}
    except Exception as exc:
        code, response = 500, {"error": str(exc)}
    return code, json.dumps(response, ensure_ascii=False)


def main():
    html = (HERE / "index.html").read_text(encoding="utf-8")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.5, lambda: webbrowser.open(f"http://{HOST}:{PORT}/")).start()
    try:
        core.serve(PORT, html, SCHEMA, dispatch)
    finally:
        PM.stop()


if __name__ == "__main__":
    main()
