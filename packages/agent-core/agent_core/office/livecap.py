"""实时字幕（P3）：系统音频 WASAPI loopback 直采 → sidecar 流式转写 → 前端轮询。

## 隔离纪律
- agent-core 零依赖：音频采集（pyaudiowpatch）与流式 ASR（FunASR）都在仓库外
  sidecar `livecap_worker.py` 子进程里跑，本模块只用标准库编排：
  起进程 → 轮询状态文件 → 停进程。
- 状态经原子写 JSON 文件传递，服务端读文件即得最新字幕，天然支持断线重连。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .paths import ai_root

_DEFAULT_SIDECAR_DIR = ai_root() / "office-sidecar"

_SESSIONS: dict[str, dict[str, Any]] = {}
_LOCK = threading.Lock()


def _sidecar_dir() -> Path:
    return Path(os.environ.get("VIBE_SIDECAR_DIR", str(_DEFAULT_SIDECAR_DIR)))


def _out_dir(workspace: Path) -> Path:
    d = Path(workspace) / ".vibe" / "meeting"
    d.mkdir(parents=True, exist_ok=True)
    return d


def has_running_live() -> bool:
    with _LOCK:
        return any(
            s.get("proc") is not None and s["proc"].poll() is None
            for s in _SESSIONS.values()
        )


def start_live_caption(
    workspace: Path,
    source: str = "loopback",
    device: int | None = None,
    max_seconds: int = 3600,
) -> dict[str, Any]:
    """启动实时字幕会话（后台子进程），立即返回 session_id。"""
    if source not in ("loopback", "mic"):
        return {"ok": False, "error": f"不支持的采集源：{source}（loopback/mic）"}
    if has_running_live():
        return {"ok": False, "error": "已有实时字幕会话在运行，请先停止"}
    if not (10 <= max_seconds <= 4 * 3600):
        return {"ok": False, "error": "时长上限需在 10s ~ 4h 之间"}

    worker = _sidecar_dir() / "livecap_worker.py"
    if not worker.is_file():
        return {"ok": False, "error": f"未找到字幕 sidecar：{worker}（设置 VIBE_SIDECAR_DIR）"}

    odir = _out_dir(Path(workspace))
    session_id = f"lc_{int(time.time()) % 100000:05d}"
    out_json = odir / f"livecap_{session_id}.json"
    stop_flag = odir / f"livecap_{session_id}.stop"
    stop_flag.unlink(missing_ok=True)
    out_json.write_text(
        json.dumps({"ok": True, "status": "starting", "lines": [], "partial": "",
                    "error": "", "started": time.time(), "updated": time.time()},
                   ensure_ascii=False),
        encoding="utf-8",
    )

    cmd = [sys.executable, str(worker), str(out_json), "--source", source,
           "--seconds", str(max_seconds)]
    if device is not None:
        cmd += ["--device", str(int(device))]
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=str(odir),
        )
    except OSError as exc:
        return {"ok": False, "error": f"无法启动字幕进程：{exc}"}

    with _LOCK:
        _SESSIONS[session_id] = {
            "session_id": session_id, "proc": proc,
            "out_json": str(out_json), "stop_flag": str(stop_flag),
            "source": source, "created": time.time(),
        }
    return {
        "ok": True,
        "session_id": session_id,
        "status": "starting",
        "state_url": f"/api/office/meeting/live/state/{session_id}",
    }


def get_live_state(workspace: Path, session_id: str) -> dict[str, Any]:
    """读取会话状态（合并子进程存活情况）。"""
    import re
    if not re.fullmatch(r"lc_\d{5}", session_id or ""):
        return {"ok": False, "error": "无效的 session_id"}
    with _LOCK:
        sess = _SESSIONS.get(session_id)
    if sess is None:
        return {"ok": False, "error": f"会话不存在：{session_id}"}

    state: dict[str, Any] = {}
    try:
        state = json.loads(Path(sess["out_json"]).read_text(encoding="utf-8"))
    except Exception:
        state = {"ok": True, "status": "starting", "lines": [], "partial": ""}

    proc = sess.get("proc")
    alive = proc is not None and proc.poll() is None
    if alive:
        state["status"] = "running" if state.get("status") in ("running", "starting") else state.get("status")
    elif state.get("status") in ("running", "starting"):
        code = proc.poll() if proc is not None else None
        state["status"] = "stopped" if code == 0 else "failed"
        if code not in (0, None) and not state.get("error"):
            state["error"] = f"字幕进程异常退出（code={code}）"
    state["alive"] = alive
    state["session_id"] = session_id
    state["source"] = sess.get("source")
    return {"ok": True, "state": state}


def stop_live_caption(workspace: Path, session_id: str) -> dict[str, Any]:
    """停止会话：先置 stop 标志让 worker 收尾（is_final 冲刷），超时再强杀。"""
    import re
    if not re.fullmatch(r"lc_\d{5}", session_id or ""):
        return {"ok": False, "error": "无效的 session_id"}
    with _LOCK:
        sess = _SESSIONS.get(session_id)
    if sess is None:
        return {"ok": False, "error": f"会话不存在：{session_id}"}

    Path(sess["stop_flag"]).write_text("stop", encoding="utf-8")
    proc = sess.get("proc")
    if proc is not None and proc.poll() is None:
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    result = get_live_state(Path(workspace), session_id)
    if result.get("ok") and result.get("state"):
        result["state"]["status"] = "stopped"
    return result


def list_live_sessions() -> list[dict[str, Any]]:
    with _LOCK:
        return [
            {k: v for k, v in s.items() if k not in ("proc",)}
            for s in _SESSIONS.values()
        ]


__all__ = [
    "start_live_caption",
    "get_live_state",
    "stop_live_caption",
    "has_running_live",
    "list_live_sessions",
]
