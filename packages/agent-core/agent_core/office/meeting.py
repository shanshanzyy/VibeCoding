"""会议纪要（P2）：音频转写 → LLM 结构化纪要 → 导出（Markdown/Word/SRT）。

## 隔离纪律
- agent-core 零依赖：真正的转写（FunASR + torch）在仓库外的 **AI 推理 sidecar**
  （`office-sidecar/meeting_worker.py`）子进程里跑，本模块只用标准库编排：
  存输入 → 起子进程 → 收产物。
- LLM 纪要生成走 session.agent.client（OpenAICompatClient），无额外依赖。
- 输出落工作区 `.vibe/meeting/`，走下载端点取回。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .paths import ai_root

_DEFAULT_SIDECAR_DIR = ai_root() / "office-sidecar"

_AUDIO_EXTS = {".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac", ".wma"}
_MAX_AUDIO_BYTES = 200 * 1024 * 1024  # 200MB
_TIMEOUT_TRANSCRIBE = 1800  # 30 分钟（长会议）


def _sidecar_dir() -> Path:
    import os
    return Path(os.environ.get("VIBE_SIDECAR_DIR", str(_DEFAULT_SIDECAR_DIR)))


def _sidecar_python() -> str:
    """FunASR 装在系统 python（torch 太重，不 duplicating 到 venv）。"""
    return sys.executable


def _out_dir(workspace: Path) -> Path:
    d = Path(workspace) / ".vibe" / "meeting"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_stem(name: str) -> str:
    stem = Path(name or "meeting").stem
    stem = re.sub(r"[^\w\u4e00-\u9fff-]", "_", stem)[:40]
    return stem or "meeting"


# --------------------------------------------------------------------- 异步任务注册表
_TASKS: dict[str, dict[str, Any]] = {}
_TASKS_LOCK = threading.Lock()
_MAX_TASKS = 20


def _task_update(task_id: str, **fields: Any) -> None:
    with _TASKS_LOCK:
        task = _TASKS.get(task_id)
        if task is not None:
            task.update(fields)
            task["updated"] = time.time()


def get_task(task_id: str) -> dict[str, Any] | None:
    """查询任务状态（副本，可安全 JSON 序列化）。"""
    with _TASKS_LOCK:
        task = _TASKS.get(task_id)
        if task is None:
            return None
        return {k: v for k, v in task.items() if k != "thread"}


def has_running_task() -> bool:
    with _TASKS_LOCK:
        return any(t.get("status") == "running" for t in _TASKS.values())


def save_audio_upload(workspace: Path, filename: str, data: bytes) -> dict[str, Any]:
    """保存上传的音频文件，返回 audio_id 供后续转写。"""
    ext = Path(filename or "").suffix.lower()
    if ext not in _AUDIO_EXTS:
        return {"ok": False, "error": f"不支持的音频格式 {ext}（支持 wav/mp3/flac/ogg/m4a/aac/wma）"}
    if not data:
        return {"ok": False, "error": "文件为空"}
    if len(data) > _MAX_AUDIO_BYTES:
        return {"ok": False, "error": "文件超过 200MB 上限"}

    odir = _out_dir(Path(workspace))
    ts = time.strftime("%Y%m%d_%H%M%S")
    audio_id = f"{_safe_stem(filename)}_{ts}"
    src = odir / f"{audio_id}{ext}"
    src.write_bytes(data)

    return {
        "ok": True,
        "audio_id": audio_id,
        "filename": filename,
        "size": len(data),
        "path": str(src),
    }


def transcribe_audio(
    workspace: Path,
    audio_id: str,
    diarize: bool = False,
) -> dict[str, Any]:
    """同步转写：调用 meeting_worker.py 执行 FunASR 离线转写（可选声纹分离）。

    Returns:
        {"ok": True, "transcript_id": "...", "duration": 64.8, "elapsed": 4.8,
         "download_url": "/api/office/meeting/transcript/<id>"}
        或 {"ok": False, "error": "..."}
    """
    if not re.fullmatch(r"[\w\u4e00-\u9fff-]+", audio_id or ""):
        return {"ok": False, "error": "无效的 audio_id"}

    odir = _out_dir(Path(workspace))
    # 查找音频文件（任意扩展名）
    audio_files = list(odir.glob(f"{audio_id}.*"))
    audio_files = [f for f in audio_files if f.suffix.lower() in _AUDIO_EXTS]
    if not audio_files:
        return {"ok": False, "error": f"未找到音频文件：{audio_id}"}
    audio_path = audio_files[0]

    worker = _sidecar_dir() / "meeting_worker.py"
    if not worker.is_file():
        return {"ok": False, "error": f"未找到转写 sidecar：{worker}（设置 VIBE_SIDECAR_DIR）"}

    transcript_id = f"{audio_id}_transcript"
    transcript_json = odir / f"{transcript_id}.json"

    t0 = time.time()
    cmd = [_sidecar_python(), str(worker), "transcribe", str(audio_path), str(transcript_json)]
    if diarize:
        cmd.append("--diarize")
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(odir), timeout=_TIMEOUT_TRANSCRIBE,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"转写超时（{_TIMEOUT_TRANSCRIBE}s），大文件可拆分后重试"}
    except OSError as exc:
        return {"ok": False, "error": f"无法启动转写进程：{exc}"}

    elapsed = round(time.time() - t0, 1)

    # 解析 worker 标准输出的摘要 JSON
    info: dict[str, Any] = {}
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                info = json.loads(line)
            except json.JSONDecodeError:
                continue

    if proc.returncode != 0 or not transcript_json.is_file():
        err = str(info.get("error") or "").strip()
        if not err:
            err = " / ".join((proc.stderr or proc.stdout or "").strip().splitlines()[-2:])
        return {"ok": False, "error": f"转写失败：{err or '未知错误'}", "log": (proc.stderr or "")[-400:]}

    # 读取转写结果获取时长
    try:
        transcript_data = json.loads(transcript_json.read_text(encoding="utf-8"))
        duration = transcript_data.get("duration", 0.0)
    except Exception:
        duration = 0.0

    return {
        "ok": True,
        "transcript_id": transcript_id,
        "duration": duration,
        "elapsed": elapsed,
        "download_url": f"/api/office/meeting/transcript/{transcript_id}",
    }


def start_transcribe_task(workspace: Path, audio_id: str, diarize: bool = False) -> str:
    """后台线程启动转写任务，立即返回 task_id。"""
    task_id = f"mt_{int(time.time()) % 100000:05d}_{threading.get_ident() % 10000:04d}"

    def _worker() -> None:
        _task_update(task_id, status="running", stage="transcribing", message="正在转写…")
        try:
            result = transcribe_audio(workspace, audio_id, diarize=diarize)
        except Exception as exc:
            result = {"ok": False, "error": f"内部异常: {exc}"}
        status = "success" if result.get("ok") else "failed"
        _task_update(
            task_id,
            status=status,
            stage="done" if result.get("ok") else "failed",
            message="转写完成" if result.get("ok") else str(result.get("error", "失败")),
            result=result,
        )
        with _TASKS_LOCK:
            if len(_TASKS) > _MAX_TASKS:
                finished = sorted(
                    (t for t in _TASKS.values() if t.get("status") != "running"),
                    key=lambda t: t.get("updated", 0),
                )
                for t in finished[: len(_TASKS) - _MAX_TASKS]:
                    _TASKS.pop(t["task_id"], None)

    with _TASKS_LOCK:
        _TASKS[task_id] = {
            "task_id": task_id,
            "status": "pending",
            "stage": "queued",
            "message": "排队中…",
            "audio_id": audio_id,
            "created": time.time(),
            "updated": time.time(),
        }
    th = threading.Thread(target=_worker, daemon=True, name=f"meeting-transcribe-{task_id}")
    with _TASKS_LOCK:
        _TASKS[task_id]["thread"] = th
    th.start()
    return task_id


def generate_summary(
    workspace: Path,
    transcript_id: str,
    llm_client: Any,
    bilingual: bool = False,
) -> dict[str, Any]:
    """调用 LLM 从转写文本生成结构化会议纪要（P3 支持中英双语对照）。

    Returns:
        {"ok": True, "summary_id": "...", "download_url": "..."}
        或 {"ok": False, "error": "..."}
    """
    if not re.fullmatch(r"[\w\u4e00-\u9fff-]+", transcript_id or ""):
        return {"ok": False, "error": "无效的 transcript_id"}

    odir = _out_dir(Path(workspace))
    transcript_json = odir / f"{transcript_id}.json"
    if not transcript_json.is_file():
        return {"ok": False, "error": f"未找到转写结果：{transcript_id}"}

    try:
        transcript_data = json.loads(transcript_json.read_text(encoding="utf-8"))
        segments = transcript_data.get("segments", [])
        def _fmt_line(seg: dict) -> str:
            sp = seg.get("speaker")
            return f"[{sp}] {seg['text']}" if sp else seg["text"]

        full_text = "\n".join(_fmt_line(s) for s in segments if s.get("text"))
    except Exception as exc:
        return {"ok": False, "error": f"读取转写结果失败：{exc}"}

    if not full_text.strip():
        return {"ok": False, "error": "转写文本为空，无法生成纪要"}

    # 构造 LLM 提示词
    prompt = f"""你是一位专业的会议秘书。请根据以下会议转写文本，生成一份结构化的会议纪要。

要求：
1. 提取会议主题、时间、参会人员（如能识别）
2. 按议题分段，每段包含：议题名称、讨论要点、结论/决定
3. 列出待办事项（负责人、截止时间、任务描述）
4. 语言简洁、条理清晰、重点突出
5. 使用 Markdown 格式输出

会议转写文本：
{full_text}

请直接输出会议纪要（Markdown 格式）："""

    try:
        response = llm_client.chat(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.3,
        )
        summary_text = response.content or ""
    except Exception as exc:
        return {"ok": False, "error": f"LLM 调用失败：{exc}"}

    if not summary_text.strip():
        return {"ok": False, "error": "LLM 返回为空"}

    if bilingual:
        # P3 双语纪要：二次 LLM 调用把纪要译成英文，中英对照拼接
        translate_prompt = (
            "请将以下会议纪要完整翻译成英文，保留 Markdown 结构与表格，"
            "人名/专有术语可保留中文并括注英文。只输出英文译文，"
            '并以 "# English Minutes" 作为一级标题开头。\n\n' + summary_text
        )
        try:
            trans_resp = llm_client.chat(
                messages=[{"role": "user", "content": translate_prompt}],
                temperature=0.2,
            )
            en_text = (trans_resp.content or "").strip()
        except Exception as exc:
            return {"ok": False, "error": f"双语翻译失败：{exc}"}
        if en_text:
            summary_text = summary_text + "\n\n---\n\n" + en_text

    # 保存纪要
    ts = time.strftime("%Y%m%d_%H%M%S")
    summary_id = f"{transcript_id}_summary_{ts}"
    summary_md = odir / f"{summary_id}.md"
    summary_md.write_text(summary_text, encoding="utf-8")

    return {
        "ok": True,
        "summary_id": summary_id,
        "bilingual": bool(bilingual),
        "download_url": f"/api/office/meeting/summary/{summary_id}",
    }


def export_summary(
    workspace: Path,
    summary_id: str,
    format: str = "md",
) -> dict[str, Any]:
    """将纪要导出为指定格式（md/docx/srt）。

    Returns:
        {"ok": True, "output_id": "...", "format": "md", "download_url": "..."}
        或 {"ok": False, "error": "..."}
    """
    if not re.fullmatch(r"[\w\u4e00-\u9fff-]+", summary_id or ""):
        return {"ok": False, "error": "无效的 summary_id"}
    if format not in ("md", "docx", "srt"):
        return {"ok": False, "error": f"不支持的导出格式：{format}（支持 md/docx/srt）"}

    odir = _out_dir(Path(workspace))
    summary_md = odir / f"{summary_id}.md"
    if not summary_md.is_file():
        return {"ok": False, "error": f"未找到纪要：{summary_id}"}

    output_id = f"{summary_id}_{format}"
    output_path = odir / f"{output_id}.{format}"

    if format == "md":
        # 直接复制
        output_path.write_text(summary_md.read_text(encoding="utf-8"), encoding="utf-8")
    elif format == "docx":
        # 复用公文排版 CLI 流水线（wfp_cli.py 支持 md → docx）
        from .docformat import _wfp_dir
        cli = _wfp_dir() / "wfp_cli.py"
        if not cli.is_file():
            return {"ok": False, "error": f"未找到 Word-Formatter-Pro CLI：{cli}（设置 VIBE_WFP_DIR）"}
        try:
            proc = subprocess.run(
                [sys.executable, str(cli), "format", "-i", str(summary_md), "-o", str(output_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                cwd=str(odir), timeout=180,
            )
            if proc.returncode != 0 or not output_path.is_file():
                tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-2:]
                return {"ok": False, "error": f"导出 Word 失败：{' / '.join(tail) or '未知错误'}"}
        except Exception as exc:
            return {"ok": False, "error": f"导出 Word 异常：{exc}"}
    elif format == "srt":
        # 从转写结果导出 SRT（需要 transcript_id）
        # summary_id 格式：<transcript_id>_summary_<ts>，提取 transcript_id
        match = re.match(r"^(.+)_summary_\d{8}_\d{6}$", summary_id)
        if not match:
            return {"ok": False, "error": "无法从 summary_id 解析 transcript_id"}
        transcript_id = match.group(1)
        transcript_json = odir / f"{transcript_id}.json"
        if not transcript_json.is_file():
            return {"ok": False, "error": f"未找到转写结果：{transcript_id}"}
        worker = _sidecar_dir() / "meeting_worker.py"
        if not worker.is_file():
            return {"ok": False, "error": f"未找到转写 sidecar：{worker}"}
        try:
            proc = subprocess.run(
                [_sidecar_python(), str(worker), "export-srt", str(transcript_json), str(output_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                cwd=str(odir), timeout=30,
            )
            if proc.returncode != 0 or not output_path.is_file():
                return {"ok": False, "error": f"导出 SRT 失败：{proc.stderr[-200:]}"}
        except Exception as exc:
            return {"ok": False, "error": f"导出 SRT 异常：{exc}"}

    return {
        "ok": True,
        "output_id": output_id,
        "format": format,
        "download_url": f"/api/office/meeting/download/{output_id}",
    }


def get_output(workspace: Path, output_id: str, format: str) -> Path | None:
    """按 ID 和格式定位导出产物。ID 只允许安全字符，防路径穿越。"""
    if not re.fullmatch(r"[\w\u4e00-\u9fff-]+", output_id or ""):
        return None
    f = _out_dir(Path(workspace)) / f"{output_id}.{format}"
    return f if f.is_file() else None


def get_transcript(workspace: Path, transcript_id: str) -> Path | None:
    """定位转写结果 JSON。"""
    if not re.fullmatch(r"[\w\u4e00-\u9fff-]+", transcript_id or ""):
        return None
    f = _out_dir(Path(workspace)) / f"{transcript_id}.json"
    return f if f.is_file() else None


def get_summary(workspace: Path, summary_id: str) -> Path | None:
    """定位纪要 Markdown。"""
    if not re.fullmatch(r"[\w\u4e00-\u9fff-]+", summary_id or ""):
        return None
    f = _out_dir(Path(workspace)) / f"{summary_id}.md"
    return f if f.is_file() else None


def list_outputs(workspace: Path, limit: int = 20) -> list[dict[str, Any]]:
    """列出最近的会议纪要（按修改时间倒序）。"""
    out = []
    for f in sorted(_out_dir(Path(workspace)).glob("*_summary_*.md"), reverse=True)[:limit]:
        try:
            st = f.stat()
        except OSError:
            continue
        # 从文件名提取信息：<transcript_id>_summary_<ts>.md
        match = re.match(r"^(.+)_summary_(\d{8}_\d{6})\.md$", f.name)
        if not match:
            continue
        transcript_id = match.group(1)
        ts_str = match.group(2)
        out.append({
            "summary_id": f.stem,
            "transcript_id": transcript_id,
            "name": f.name,
            "size": st.st_size,
            "created": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
            "download_url": f"/api/office/meeting/summary/{f.stem}",
        })
    return out


__all__ = [
    "save_audio_upload",
    "transcribe_audio",
    "start_transcribe_task",
    "generate_summary",
    "export_summary",
    "get_output",
    "get_transcript",
    "get_summary",
    "list_outputs",
    "get_task",
    "has_running_task",
]
