"""公文排版（P1.5）：Word-Formatter-Pro doc-format 技能的 sidecar 编排。

## 隔离纪律
- agent-core 零依赖：wfp_cli.py 只作为 **子进程** 调用（python-docx/lxml 等
  重依赖全部隔离在 Word-Formatter-Pro 自己的运行时里），本模块只用标准库。
- 输入落工作区 `.vibe/docformat/`，输出 `.docx` 走下载端点取回。

## 能力边界（P1.5 口径）
- 国标公文排版：四级标题识别、附件分页、A4 页边距/页码、首行缩进——
  全部由 Word-Formatter-Pro 规则引擎完成，**不经过 LLM**，秒级同步返回。
- 军标（GJB）规则层与密级标识注入是后续增量，走 `config_json` 透传口，
  本模块不实现。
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

_DEFAULT_WFP_DIR = ai_root() / "Word-Formatter-Pro" / "skills" / "doc-format" / "scripts"

_INPUT_EXTS = {".doc", ".docx", ".wps", ".txt", ".md"}
_MAX_INPUT_BYTES = 20 * 1024 * 1024


def _wfp_dir() -> Path:
    import os
    return Path(os.environ.get("VIBE_WFP_DIR", str(_DEFAULT_WFP_DIR)))


def _safe_stem(name: str) -> str:
    stem = Path(name or "doc").stem
    stem = re.sub(r"[^\w\u4e00-\u9fff-]", "_", stem)[:40]
    return stem or "doc"


def _out_dir(workspace: Path) -> Path:
    d = Path(workspace) / ".vibe" / "docformat"
    d.mkdir(parents=True, exist_ok=True)
    return d


def format_document(
    workspace: Path,
    filename: str,
    data: bytes,
    *,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """把上传的文件排成国标公文 .docx。

    Returns:
        {"ok": True, "doc_id": "...", "output_name": "...", "size": N,
         "download_url": "/api/office/docformat/download/<id>"}
        或 {"ok": False, "error": "..."}
    """
    ext = Path(filename or "").suffix.lower()
    if ext not in _INPUT_EXTS:
        return {"ok": False, "error": f"不支持的文件类型 {ext}（支持 doc/docx/wps/txt/md）"}
    if not data:
        return {"ok": False, "error": "文件为空"}
    if len(data) > _MAX_INPUT_BYTES:
        return {"ok": False, "error": "文件超过 20MB 上限"}
    cli = _wfp_dir() / "wfp_cli.py"
    if not cli.is_file():
        return {"ok": False, "error": f"未找到 Word-Formatter-Pro CLI：{cli}（设置 VIBE_WFP_DIR）"}

    odir = _out_dir(Path(workspace))
    ts = time.strftime("%Y%m%d_%H%M%S")
    stem = _safe_stem(filename)
    doc_id = f"{stem}_{ts}"
    src = odir / f"{doc_id}{ext}"
    out = odir / f"{doc_id}.docx"
    src.write_bytes(data)

    cmd = [sys.executable, str(cli), "format", "-i", str(src), "-o", str(out)]
    opts = options or {}
    if opts.get("config_json"):
        cmd += ["--config-json", json.dumps(opts["config_json"], ensure_ascii=False)]
    if opts.get("normalize_punctuation"):
        cmd.append("--normalize-punctuation")
    if opts.get("table_formatting") is False:
        cmd.append("--disable-table-formatting")

    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(odir), timeout=180,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "排版超时（180s），大文件可拆分后重试"}
    except OSError as exc:
        return {"ok": False, "error": f"无法启动排版进程：{exc}"}

    if proc.returncode != 0 or not out.is_file():
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
        return {"ok": False, "error": "排版失败：" + " / ".join(tail) or "排版失败",
                "log": (proc.stderr or "")[-500:]}
    return {
        "ok": True,
        "doc_id": doc_id,
        "output_name": out.name,
        "size": out.stat().st_size,
        "download_url": f"/api/office/docformat/download/{doc_id}",
    }


def format_text(workspace: Path, text: str, title: str = "",
                options: dict[str, Any] | None = None) -> dict[str, Any]:
    """把粘贴的文本排成公文：先落 .md 再走同一条 CLI 流水线。"""
    if not text.strip():
        return {"ok": False, "error": "文本为空"}
    name = _safe_stem(title) if title else "pasted"
    return format_document(
        workspace, f"{name}.md", text.encode("utf-8"), options=options)


def get_output(workspace: Path, doc_id: str) -> Path | None:
    """按 ID 定位排版产物。ID 只允许安全字符，防路径穿越。"""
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
            "download_url": f"/api/office/docformat/download/{f.stem}",
        })
    return out


__all__ = ["format_document", "format_text", "get_output", "list_outputs"]
