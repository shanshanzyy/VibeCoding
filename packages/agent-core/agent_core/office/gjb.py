"""军标排版（P2 差异化钩子①）：GJB 规则引擎 + 密级标识注入的 sidecar 编排。

## 隔离纪律
- agent-core 零依赖：真正的 Word 后处理（python-docx）在仓库外的
  **AI 推理 sidecar**（`office-sidecar/gjb_worker.py`）子进程里跑，本模块
  只用标准库编排：存输入 → 写规则 JSON → 起子进程 → 收产物。

## 能力（自研，竞品空白）
- 军标页边距（上/下/左/右，装订边加宽）
- 密级标识注入（秘密★10年 / 机密★20年 / 绝密★30年，页眉左上角）
- 页码格式（- 1 - 居中，PAGE 域）
- 文种规则（技术方案 / 研制总结 / 试验报告 / 公文）：标题字号字体
- 输入 .docx 直接后处理；.txt/.md 先按段落建模再排版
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

_INPUT_EXTS = {".docx", ".txt", ".md"}
_MAX_INPUT_BYTES = 20 * 1024 * 1024
_TIMEOUT = 120

# 密级 → 默认保密期限（GJB 口径：非耐久标注时按档取默认）
_CLASSIFICATION_DEFAULTS = {
    "秘密": "10年",
    "机密": "20年",
    "绝密": "30年",
}

# 文种 → 标题规则增量（字号 pt / 字体）
_DOC_TYPE_TITLE = {
    "技术方案": {"size_pt": 22, "font": "黑体"},
    "研制总结": {"size_pt": 22, "font": "黑体"},
    "试验报告": {"size_pt": 22, "font": "黑体"},
    "公文": {"size_pt": 22, "font": "方正小标宋简体"},
}

# GJB 默认规则（可被 options.rules 覆盖）
_DEFAULT_RULES: dict[str, Any] = {
    "margins": {"top": 25, "bottom": 25, "left": 28, "right": 25},  # mm，左为装订边
    "classification": {
        "enabled": False, "text": "", "pages": "all",
        "size_pt": 14, "bold": True,
    },
    "page_number": {"enabled": True, "size_pt": 10.5},
    "title": {"enabled": True, "size_pt": 22, "bold": True, "font": "黑体"},
    "body": {"font": "仿宋_GB2312", "size_pt": 12},
}


def _sidecar_dir() -> Path:
    import os
    return Path(os.environ.get("VIBE_SIDECAR_DIR", str(_DEFAULT_SIDECAR_DIR)))


def _sidecar_python() -> str:
    """python-docx 装在 sidecar venv（pdf2docx 依赖链自带），回退当前解释器。"""
    import os
    venv_py = _sidecar_dir() / ".venv" / (
        "Scripts\\python.exe" if os.name == "nt" else "bin/python")
    if venv_py.is_file():
        return str(venv_py)
    return sys.executable


def _out_dir(workspace: Path) -> Path:
    d = Path(workspace) / ".vibe" / "gjb"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_stem(name: str) -> str:
    stem = Path(name or "doc").stem
    stem = re.sub(r"[^\w\u4e00-\u9fff-]", "_", stem)[:40]
    return stem or "doc"


def build_rules(options: dict[str, Any] | None) -> dict[str, Any]:
    """把面板选项合成完整规则 JSON（默认值 + 增量覆盖）。"""
    opts = options or {}
    rules = json.loads(json.dumps(_DEFAULT_RULES, ensure_ascii=False))
    doc_type = str(opts.get("doc_type", "")).strip()
    if doc_type in _DOC_TYPE_TITLE:
        rules["title"].update(_DOC_TYPE_TITLE[doc_type])
    cls_level = str(opts.get("classification", "")).strip()
    if cls_level in _CLASSIFICATION_DEFAULTS:
        period = str(opts.get("classification_period", "")).strip()
        period = period or _CLASSIFICATION_DEFAULTS[cls_level]
        rules["classification"] = {
            "enabled": True,
            "text": f"{cls_level}★{period}",
            "pages": "all",
            "size_pt": 14,
            "bold": True,
        }
    user_rules = opts.get("rules")
    if isinstance(user_rules, dict):
        for k, v in user_rules.items():
            if isinstance(v, dict) and isinstance(rules.get(k), dict):
                rules[k].update(v)
            else:
                rules[k] = v
    return rules


def _run_worker(workspace: Path, src: Path, out: Path, rules: dict[str, Any]) -> dict[str, Any]:
    worker = _sidecar_dir() / "gjb_worker.py"
    if not worker.is_file():
        return {"ok": False, "error": f"未找到军标排版 sidecar：{worker}（设置 VIBE_SIDECAR_DIR）"}
    odir = _out_dir(Path(workspace))
    rules_file = odir / f"{out.stem}_rules.json"
    rules_file.write_text(json.dumps(rules, ensure_ascii=False), encoding="utf-8")
    t0 = time.time()
    try:
        proc = subprocess.run(
            [_sidecar_python(), str(worker), "apply", str(src), str(out), str(rules_file)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(odir), timeout=_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"军标排版超时（{_TIMEOUT}s）"}
    except OSError as exc:
        return {"ok": False, "error": f"无法启动军标排版进程：{exc}"}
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
        return {"ok": False, "error": f"军标排版失败：{err or '未知错误'}",
                "log": (proc.stderr or "")[-400:]}
    return {"ok": True, "elapsed": elapsed}


def format_document(
    workspace: Path,
    filename: str,
    data: bytes,
    *,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """把上传文件按军标规则排成 .docx。"""
    ext = Path(filename or "").suffix.lower()
    if ext not in _INPUT_EXTS:
        return {"ok": False, "error": f"不支持的文件类型 {ext}（支持 docx/txt/md）"}
    if not data:
        return {"ok": False, "error": "文件为空"}
    if len(data) > _MAX_INPUT_BYTES:
        return {"ok": False, "error": "文件超过 20MB 上限"}

    odir = _out_dir(Path(workspace))
    ts = time.strftime("%Y%m%d_%H%M%S")
    doc_id = f"{_safe_stem(filename)}_{ts}"
    src = odir / f"{doc_id}{ext}"
    out = odir / f"{doc_id}.docx"
    src.write_bytes(data)

    result = _run_worker(Path(workspace), src, out, build_rules(options))
    if not result.get("ok"):
        return result
    return {
        "ok": True,
        "doc_id": doc_id,
        "output_name": out.name,
        "size": out.stat().st_size,
        "elapsed": result["elapsed"],
        "download_url": f"/api/office/gjb/download/{doc_id}",
    }


def format_text(workspace: Path, text: str, title: str = "",
                options: dict[str, Any] | None = None) -> dict[str, Any]:
    """把粘贴的文本按军标排版：先落 .md 再走同一条流水线。"""
    if not text.strip():
        return {"ok": False, "error": "文本为空"}
    name = _safe_stem(title) if title else "pasted"
    return format_document(workspace, f"{name}.md", text.encode("utf-8"), options=options)


def get_output(workspace: Path, doc_id: str) -> Path | None:
    """按 ID 定位军标产物。ID 只允许安全字符，防路径穿越。"""
    if not re.fullmatch(r"[\w\u4e00-\u9fff-]+", doc_id or ""):
        return None
    f = _out_dir(Path(workspace)) / f"{doc_id}.docx"
    return f if f.is_file() else None


def list_outputs(workspace: Path, limit: int = 20) -> list[dict[str, Any]]:
    out = []
    d = _out_dir(Path(workspace))
    for f in sorted(d.glob("*.docx"), reverse=True)[:limit]:
        if f.name.endswith("_rules.json"):
            continue
        try:
            st = f.stat()
        except OSError:
            continue
        out.append({
            "doc_id": f.stem,
            "name": f.name,
            "size": st.st_size,
            "created": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
            "download_url": f"/api/office/gjb/download/{f.stem}",
        })
    return out


__all__ = ["format_document", "format_text", "get_output", "list_outputs", "build_rules"]
