"""文档转换（P1.6）：PDF/图片 → 可编辑 .docx 的编排层。

## 隔离纪律
- agent-core 零依赖：真正的转换（pdf2docx / PaddleX PP-StructureV3）在仓库外的
  **AI 推理 sidecar**（`office-sidecar/convert_worker.py`）子进程里跑，本模块
  只用标准库编排：存输入 → 起子进程 → 收产物。
- 输出落工作区 `.vibe/convert/`，走下载端点取回。

## 路由（worker 内 auto 判定）
- 电子版 PDF（含文字层）→ pdf2docx 版式级直转，秒级
- 扫描件 PDF / 图片 → PP-StructureV3 结构级重建，分钟级（首次还要下模型）
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .paths import ai_root

_DEFAULT_SIDECAR_DIR = ai_root() / "office-sidecar"

_INPUT_EXTS = {".pdf", ".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"}
_MAX_INPUT_BYTES = 50 * 1024 * 1024
# OCR 路径含模型加载，给足余量；direct 路径秒级。
_TIMEOUT_DIRECT = 180
_TIMEOUT_OCR = 900


def _sidecar_dir() -> Path:
    import os
    return Path(os.environ.get("VIBE_SIDECAR_DIR", str(_DEFAULT_SIDECAR_DIR)))


def _sidecar_python() -> str:
    """优先用 sidecar 专用 venv（paddle 3.x 等重依赖装在里面），回退当前解释器。"""
    import os
    venv_py = _sidecar_dir() / ".venv" / ("Scripts\\python.exe" if os.name == "nt" else "bin/python")
    if venv_py.is_file():
        return str(venv_py)
    return sys.executable


def _out_dir(workspace: Path) -> Path:
    d = Path(workspace) / ".vibe" / "convert"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_stem(name: str) -> str:
    stem = Path(name or "doc").stem
    stem = re.sub(r"[^\w\u4e00-\u9fff-]", "_", stem)[:40]
    return stem or "doc"


def convert_to_docx(
    workspace: Path,
    filename: str,
    data: bytes,
    *,
    mode: str = "auto",
) -> dict[str, Any]:
    """把上传的 PDF/图片转成可编辑 .docx。

    Returns:
        {"ok": True, "doc_id", "output_name", "size", "mode", "elapsed",
         "download_url"} 或 {"ok": False, "error"}
    """
    ext = Path(filename or "").suffix.lower()
    if ext not in _INPUT_EXTS:
        return {"ok": False, "error": f"不支持的文件类型 {ext}（支持 pdf/png/jpg/bmp/tif）"}
    if not data:
        return {"ok": False, "error": "文件为空"}
    if len(data) > _MAX_INPUT_BYTES:
        return {"ok": False, "error": "文件超过 50MB 上限"}
    worker = _sidecar_dir() / "convert_worker.py"
    if not worker.is_file():
        return {"ok": False, "error": f"未找到转换 sidecar：{worker}（设置 VIBE_SIDECAR_DIR）"}

    odir = _out_dir(Path(workspace))
    ts = time.strftime("%Y%m%d_%H%M%S")
    doc_id = f"{_safe_stem(filename)}_{ts}"
    src = odir / f"{doc_id}{ext}"
    out = odir / f"{doc_id}.docx"
    src.write_bytes(data)

    t0 = time.time()
    try:
        proc = subprocess.run(
            [_sidecar_python(), str(worker), str(src), str(out), mode],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(odir), timeout=_TIMEOUT_OCR,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"转换超时（{_TIMEOUT_OCR}s），大文件可拆分后重试"}
    except OSError as exc:
        return {"ok": False, "error": f"无法启动转换进程：{exc}"}

    elapsed = round(time.time() - t0, 1)
    info: dict[str, Any] = {}
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                info = json.loads(line)
            except json.JSONDecodeError:
                continue
    if proc.returncode != 0 or not out.is_file():
        err = str(info.get("error") or "").strip()
        if not err:
            err = " / ".join((proc.stderr or proc.stdout or "").strip().splitlines()[-2:])
        return {"ok": False, "error": f"转换失败：{err or '未知错误'}", "log": (proc.stderr or "")[-400:]}
    return {
        "ok": True,
        "doc_id": doc_id,
        "output_name": out.name,
        "size": out.stat().st_size,
        "mode": info.get("mode", mode),
        "elapsed": elapsed,
        "download_url": f"/api/office/convert/download/{doc_id}",
    }


def get_output(workspace: Path, doc_id: str) -> Path | None:
    """按 ID 定位转换产物。ID 只允许安全字符，防路径穿越。"""
    if not re.fullmatch(r"[\w\u4e00-\u9fff-]+", doc_id or ""):
        return None
    f = _out_dir(Path(workspace)) / f"{doc_id}.docx"
    return f if f.is_file() else None


def list_outputs(workspace: Path, limit: int = 20) -> list[dict[str, Any]]:
    out = []
    for f in sorted(_out_dir(Path(workspace)).glob("*.docx"), reverse=True)[:limit]:
        try:
            st = f.stat()
        except OSError:
            continue
        out.append({
            "doc_id": f.stem,
            "name": f.name,
            "size": st.st_size,
            "created": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
            "download_url": f"/api/office/convert/download/{f.stem}",
        })
    return out


__all__ = ["convert_to_docx", "get_output", "list_outputs"]
