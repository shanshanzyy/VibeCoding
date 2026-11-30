"""PPT 生成模块（P1）：接入 ppt-master SVG→PPTX 流水线。

## 架构

ppt-master 脚本作为 **subprocess sidecar** 运行（不 import，保持 agent-core 零依赖）。
流程：
1. `project_manager.py init <slug> --dir <base> --quick-generate` 创建项目结构
2. LLM 按精简契约生成 SVG 页（JSON 数组）
3. 写入 `svg_output/NN_<role>.svg`
4. `svg_quality_checker.py --quick-generate --canonical-authoring --stage final --json`
5. `svg_to_pptx.py --quick-generate --no-notes` 导出原生可编辑 PPTX
6. 返回 `{"ok": True, "project_id": "...", "pptx_path": "...", "download_url": "..."}`

## 零依赖边界

本模块只使用 Python 标准库（subprocess、json、pathlib、urllib），
ppt-master 的重依赖（python-pptx 等）在子进程内隔离，不侵入 agent-core。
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

# --------------------------------------------------------------------- 异步任务注册表
# 进程内任务表：单实例演示场景足够；重启即失，历史项目仍可从磁盘 list_projects 找回。
_TASKS: dict[str, dict[str, Any]] = {}
_TASKS_LOCK = threading.Lock()
_MAX_TASKS = 20  # 只保留最近 N 条，防内存膨胀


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
        return {k: v for k, v in task.items() if k not in ("thread", "cancel_event")}


def cancel_task(task_id: str) -> dict[str, Any]:
    """取消进行中的生成任务。

    LLM 调用与子进程无法强杀，采用协作式取消：立刻把状态置为 cancelled，
    工作线程在下一个阶段边界看到标记后退出，不再写后续产物。
    """
    with _TASKS_LOCK:
        task = _TASKS.get(task_id)
        if task is None:
            return {"ok": False, "error": "任务不存在"}
        if task.get("status") not in ("pending", "running"):
            return {"ok": False, "error": "任务已结束，无需取消"}
        event = task.get("cancel_event")
        if event is not None:
            event.set()
        task.update(status="cancelled", stage="cancelled",
                    message="已取消", updated=time.time())
    return {"ok": True, "task_id": task_id, "status": "cancelled"}


def has_running_task() -> bool:
    with _TASKS_LOCK:
        return any(t.get("status") == "running" for t in _TASKS.values())


def start_generate_task(
    topic: str,
    source_material: str,
    *,
    workspace: Path,
    llm_client: Any,
    page_count: int = 6,
    template_id: str | None = None,
) -> str:
    """后台线程启动一次 PPT 生成，立即返回 task_id。

    同一时刻只允许一个运行中的任务（单线程 http.server + 云端 LLM 限流考虑）。
    """
    task_id = f"ppt_{int(time.time()) % 100000:05d}_{threading.get_ident() % 10000:04d}"
    cancel = threading.Event()

    def _progress(stage: str, message: str) -> None:
        _task_update(task_id, stage=stage, message=message)

    def _worker() -> None:
        _task_update(task_id, status="running", stage="queued", message="排队中…")
        try:
            result = generate_pptx(
                topic,
                source_material,
                workspace=workspace,
                llm_client=llm_client,
                page_count=page_count,
                template_id=template_id,
                progress_cb=_progress,
                cancel_event=cancel,
            )
        except Exception as exc:  # 兜底：线程内异常必须落进任务状态
            result = {"ok": False, "error": f"内部异常: {exc}", "stage": "crash"}
        if cancel.is_set():
            # 已取消：保持终态，避免被后续结果覆盖回 failed/success
            _task_update(task_id, status="cancelled", stage="cancelled",
                         message="已取消", result=result)
        else:
            status = "success" if result.get("ok") else "failed"
            _task_update(
                task_id,
                status=status,
                stage="done" if result.get("ok") else str(result.get("stage", "failed")),
                message="生成完成" if result.get("ok") else str(result.get("error", "失败")),
                result=result,
            )
        # 超出上限时清理最旧的已完成任务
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
            "topic": topic,
            "created": time.time(),
            "updated": time.time(),
            "cancel_event": cancel,
        }
    th = threading.Thread(target=_worker, daemon=True, name=f"ppt-gen-{task_id}")
    with _TASKS_LOCK:
        _TASKS[task_id]["thread"] = th
    th.start()
    return task_id

# ppt-master skill 根目录（环境变量注入，默认 <仓库>/AI办公/ppt-master-main/skills/ppt-master）
_DEFAULT_SKILL_DIR = ai_root() / "ppt-master-main" / "skills" / "ppt-master"


def _skill_dir() -> Path:
    import os
    return Path(os.environ.get("PPT_MASTER_SKILL_DIR", str(_DEFAULT_SKILL_DIR)))


def _run_script(script: str, args: list[str], cwd: Path | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
    """运行 ppt-master 脚本（subprocess sidecar）。"""
    script_path = _skill_dir() / "scripts" / script
    cmd = [sys.executable, str(script_path)] + args
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
        timeout=timeout,
    )


def _slugify(text: str, max_len: int = 32) -> str:
    """把主题转成文件系统安全的 slug。"""
    slug = re.sub(r"[^\w\u4e00-\u9fff]+", "_", text.strip().lower())
    slug = slug.strip("_")[:max_len]
    return slug or "deck"


# --------------------------------------------------------------------- LLM prompt

_SVG_CONTRACT = """\
你正在为 PPT Master 生成原生可编辑的 SVG 幻灯片页。严格遵守以下契约（违反会导致 checker 报错或导出失败）：

## 画布与结构
- 每页一个 `<svg>` 文件，`viewBox="0 0 1280 720"`（16:9，单位 px）
- 根元素必须带 `data-pptx-page-role`（cover / toc / section / content / ending 之一）
- 根元素带 `lang="zh-CN"`（或实际语言）
- **字体声明在根 `<svg>` 上**（`font-family="Microsoft YaHei, sans-serif"`），子元素只在需要覆盖时才写 font-family

## 内容组织
- 用 `<g id="语义名" data-pptx-bounds="x y width height">` 包裹逻辑内容单元（标题组、要点组、图表组等）
- **硬性要求：每个根级 `<g>` 必须带 `id` 和 `data-pptx-bounds`**（bounds 是该组内容在画布坐标系下的包围盒，如 `data-pptx-bounds="96 250 604 320"`），违反会导致 checker 报错
- **硬性要求：根级 `<g>` 之间的 `data-pptx-bounds` 矩形不得互相重叠**（容差仅 1px），上下排布时确保 y+height 不超过下一个组的 y
- 文字类元素（`<text>`）若不在 `<g>` 内则直接挂根下即可，不要为单行文字单独建组
- 背景矩形/装饰可以直接挂在根下，但**带 `data-pptx-role` 的元素必须有 `id`**，如 `<rect id="bg" data-pptx-role="background" .../>` 或 `<g id="deco" data-pptx-role="decoration">...</g>`
- 文字用 `<text>` + `<tspan>` 手动换行（不用 foreignObject）
- 形状用 `<rect>` `<circle>` `<line>` `<path>` 等原生 SVG

## 排版与颜色
- 颜色用大写 `#RRGGBB`（或 `#RRGGBBAA` 带透明度）
- 特殊字符用原始 Unicode（— © → 等），**不要**用 HTML 实体（&nbsp; &mdash; 等）
- 字号：标题 36-54px，正文 18-28px，注释 14-16px
- 文字颜色与背景对比度足够（深色背景用浅色文字，反之亦然）

## 页面角色与内容
- cover：标题 + 副标题，视觉冲击力强（大色块/渐变背景）
- toc：目录/议程列表
- section：章节分隔页，大字标题 + 简短描述
- content：正文页，标题 + 要点/图表/数据
- ending：结尾页，致谢/联系方式

## 输出格式
返回一个 JSON 数组，每个元素是一页的 SVG 字符串（不含 XML 声明）：
```json
[
  "<svg xmlns=\\"http://www.w3.org/2000/svg\\" viewBox=\\"0 0 1280 720\\" data-pptx-page-role=\\"cover\\" lang=\\"zh-CN\\" font-family=\\"Microsoft YaHei, sans-serif\\">...</svg>",
  "<svg ...>...</svg>"
]
```

## 合规示例（cover 页，注意每个根级 g 都有 id+data-pptx-bounds，带 role 的元素有 id）
```xml
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1280 720" data-pptx-page-role="cover" lang="zh-CN" font-family="Microsoft YaHei, sans-serif">
  <rect id="bg" data-pptx-role="background" x="0" y="0" width="1280" height="720" fill="#0E4D92"/>
  <g id="title-group" data-pptx-bounds="140 280 1000 200">
    <text x="640" y="340" font-size="54" font-weight="bold" fill="#FFFFFF" text-anchor="middle">主标题文字</text>
    <text x="640" y="420" font-size="24" fill="#B8CBE0" text-anchor="middle">副标题文字</text>
  </g>
</svg>
```

## 质量要求
- 每页信息密度适中（不要堆砌过多文字）
- 视觉层次清晰（标题 > 副标题 > 正文 > 注释）
- 配色协调（选一套主色 + 辅助色 + 强调色，贯穿全篇）
- 内容逻辑连贯（有开头、展开、结论）
"""


# 正文每批页数。分批的理由：模型一次性写全部页时单个请求动辄 3-8 分钟，
# 界面只有一行「生成中」看不出进展，也容易撞上 300s 请求超时；分批后每批
# 都能在超时内完成，且进度文案会随批次前进。
_BATCH_CONTENT_PAGES = 3


def _batch_plan(page_count: int) -> list[list[tuple[int, str]]]:
    """把整套页拆成生成批次，元素为 (页号, 角色)。页号从 1 开始。

    封面+目录一批、正文每 3 页一批、结尾页一批；页数少于一页时退回单批。
    """
    if page_count <= 0:
        return []
    if page_count < 3:
        return [[(i, "cover" if i == 1 else "content") for i in range(1, page_count + 1)]]
    plan: list[list[tuple[int, str]]] = [[(1, "cover"), (2, "toc")]]
    middle = list(range(3, page_count))
    for start in range(0, len(middle), _BATCH_CONTENT_PAGES):
        plan.append([(i, "content") for i in middle[start:start + _BATCH_CONTENT_PAGES]])
    plan.append([(page_count, "ending")])
    return plan


def _svg_title(svg: str) -> str:
    """粗提取首个文字内容当标题，只用于让后续批次保持版式/内容连贯。"""
    match = re.search(r"<text[^>]*>([^<]{1,60})</text>", svg)
    return match.group(1).strip() if match else ""


def _build_llm_messages(
    topic: str,
    source_material: str,
    page_count: int,
    template_style: dict[str, Any] | None = None,
    *,
    batch: list[tuple[int, str]] | None = None,
    prior_titles: list[str] | None = None,
) -> list[dict[str, Any]]:
    """构造 LLM 消息。template_style 不为空时注入「按模板风格生成」的硬约束。

    `batch` 不为空时只要求模型输出这一批页（分批生成）；为空时一次生成整套。
    """
    user_prompt = f"""请为以下主题生成 {page_count} 页 PPT 幻灯片（SVG 格式）：

**主题**：{topic}
"""
    if source_material:
        user_prompt += f"\n**参考材料**（请基于此内容组织幻灯片）：\n{source_material[:8000]}\n"

    if template_style:
        colors = template_style.get("colors", {})
        fonts = template_style.get("fonts", {})
        accent = [colors[k] for k in ("accent1", "accent2", "accent3", "accent4", "accent5", "accent6") if colors.get(k)]
        dk = colors.get("dk1") or colors.get("dk2")
        lt = colors.get("lt1") or colors.get("lt2")
        heading = fonts.get("heading_ea") or fonts.get("heading_latin") or ""
        body = fonts.get("body_ea") or fonts.get("body_latin") or ""
        sz = template_style.get("slide_size", {})
        user_prompt += f"""
**模板风格约束**（用户已上传 .pptx 模板，生成的每一页必须复用模板的配色与字体）：
- 主色：{'、'.join('#' + c for c in accent[:4])}
- 深色文本 #{dk or '000000'} / 浅色背景 #{lt or 'FFFFFF'}
- 标题字体：{heading or '沿用模板'}；正文字体：{body or '沿用模板'}
- 页面尺寸：{sz.get('cx_emu')}×{sz.get('cy_emu')} EMU（ratio {sz.get('ratio')}）
- 模板共 {template_style.get('slides', 0)} 页，保持相近的信息密度（每页 1 个核心观点 + 3-5 条要点）
"""

    if batch is None:
        user_prompt += f"""
要求：
- 第 1 页：cover（封面）
- 第 2 页：toc（目录）
- 第 3-{page_count - 1} 页：content（正文，可穿插 section 分隔）
- 第 {page_count} 页：ending（结尾）
- 内容专业、有深度，适合商务/学术汇报
- 直接返回 JSON 数组，不要解释"""
    else:
        page_lines = "\n".join(f"- 第 {i} 页：{role}" for i, role in batch)
        prior = ""
        titles = [t for t in (prior_titles or []) if t]
        if titles:
            prior = (
                "\n- 与已生成页面保持同一套配色、字体与版式语言，避免重复已有内容"
                f"（已生成页标题：{'、'.join(titles)}）"
            )
        user_prompt += f"""
本次为分批生成：整套共 {page_count} 页，**这一批只输出以下 {len(batch)} 页**：
{page_lines}{prior}
- 内容专业、有深度，适合商务/学术汇报
- 只返回这一批的 JSON 数组（{len(batch)} 个元素，顺序与上面一致），不要解释"""

    return [
        {"role": "system", "content": _SVG_CONTRACT},
        {"role": "user", "content": user_prompt},
    ]


def _parse_llm_response(content: str) -> list[str]:
    """从 LLM 响应中解析 SVG 数组。"""
    # 尝试直接 JSON 解析
    try:
        data = json.loads(content)
        if isinstance(data, list):
            return [s for s in data if isinstance(s, str) and s.strip().startswith("<svg")]
    except json.JSONDecodeError:
        pass

    # 尝试从 ```json 围栏中提取
    match = re.search(r"```(?:json)?\s*\n(.*?)```", content, re.DOTALL)
    if match:
        try:
            data = json.loads(match.group(1))
            if isinstance(data, list):
                return [s for s in data if isinstance(s, str) and s.strip().startswith("<svg")]
        except json.JSONDecodeError:
            pass

    # 尝试从文本中提取所有 <svg>...</svg>
    svgs = re.findall(r"(<svg[\s\S]*?</svg>)", content)
    return svgs


# --------------------------------------------------------------------- 主流程

def generate_pptx(
    topic: str,
    source_material: str = "",
    *,
    workspace: Path,
    llm_client: Any,  # LLMClient protocol
    page_count: int = 6,
    project_id: str | None = None,
    template_id: str | None = None,
    progress_cb: Callable[[str, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """生成 PPTX 文件。

    Args:
        topic: 演示主题
        source_material: 参考材料（可选）
        workspace: 工作区根目录
        llm_client: LLM 客户端（OpenAICompatClient 实例）
        page_count: 页数（默认 6）
        project_id: 项目 ID（可选，自动生成）
        progress_cb: 进度回调 (stage, message)，异步任务用

    Returns:
        {"ok": True, "project_id": "...", "pptx_path": "...", "download_url": "...", "slides": N}
        或 {"ok": False, "error": "...", "stage": "...", "report": "..."}
    """

    def _report(stage: str, message: str) -> None:
        if progress_cb is not None:
            try:
                progress_cb(stage, message)
            except Exception:
                pass

    def _stopped() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    def _cancelled() -> dict[str, Any]:
        return {"ok": False, "error": "任务已取消", "stage": "cancelled"}

    if not topic.strip():
        return {"ok": False, "error": "主题不能为空", "stage": "input"}

    # 1. 创建项目
    _report("init", "初始化项目结构…")
    slug = _slugify(topic)
    date_str = time.strftime("%Y%m%d")
    if project_id is None:
        project_id = f"{slug}_{date_str}_{int(time.time()) % 10000:04d}"

    projects_base = workspace / ".vibe" / "ppt-projects"
    projects_base.mkdir(parents=True, exist_ok=True)
    project_path = projects_base / project_id

    init_result = _run_script(
        "project_manager.py",
        ["init", slug, "--dir", str(projects_base), "--quick-generate"],
        timeout=30,
    )
    if init_result.returncode != 0:
        return {
            "ok": False,
            "error": f"项目初始化失败: {init_result.stderr[:500]}",
            "stage": "init",
        }

    # project_manager 创建的是 <slug>_<date>，重命名为 project_id
    actual_init_path = projects_base / f"{slug}_{date_str}"
    if actual_init_path.exists() and actual_init_path != project_path:
        actual_init_path.rename(project_path)

    if _stopped():
        return _cancelled()

    svg_output = project_path / "svg_output"
    svg_output.mkdir(exist_ok=True)

    # 2. LLM 分批生成 SVG（封面+目录 → 正文每 3 页 → 结尾）
    template_style = None
    if template_id:
        tpl = load_template(Path(workspace), template_id)
        if tpl is None:
            return {"ok": False, "error": f"模板不存在：{template_id}", "stage": "input"}
        template_style = tpl.get("style")

    svg_pages: list[str] = []
    prior_titles: list[str] = []
    for batch in _batch_plan(page_count):
        if _stopped():
            return _cancelled()
        first, last = batch[0][0], batch[-1][0]
        _report(
            "llm",
            f"AI 正在生成第 {first}-{last} 页（共 {page_count} 页，"
            f"已完成 {len(svg_pages)} 页）…",
        )
        messages = _build_llm_messages(
            topic, source_material, page_count, template_style,
            batch=batch, prior_titles=prior_titles,
        )
        try:
            response = llm_client.chat(messages, temperature=0.7)
        except Exception as exc:
            return {
                "ok": False,
                "error": f"LLM 调用失败（第 {first}-{last} 页）: {exc}",
                "stage": "llm",
            }
        if _stopped():
            return _cancelled()
        pages = _parse_llm_response(response.content or "")
        if not pages:
            return {
                "ok": False,
                "error": f"第 {first}-{last} 页未返回有效 SVG 内容",
                "stage": "parse",
                "raw_response": (response.content or "")[:1000],
            }
        # 数量与要求不符时按本批页数截断/接收，避免把多出来的页当成后续页重复拼进去
        pages = pages[: len(batch)]
        svg_pages.extend(pages)
        prior_titles.extend(_svg_title(page) for page in pages)

    if _stopped():
        return _cancelled()

    # 3. 写入 SVG 文件
    role_names = ["cover", "toc", "section", "content", "ending"]
    for i, svg_content in enumerate(svg_pages):
        role = "cover" if i == 0 else "ending" if i == len(svg_pages) - 1 else "content"
        if i == 1:
            role = "toc"
        elif 1 < i < len(svg_pages) - 1 and "section" in svg_content[:200].lower():
            role = "section"
        filename = f"{i + 1:02d}_{role}.svg"
        (svg_output / filename).write_text(svg_content, encoding="utf-8")

    # 4. 质量检查
    _report("check", f"已写入 {len(svg_pages)} 页，正在质量检查…")
    check_result = _run_script(
        "svg_quality_checker.py",
        [str(project_path), "--quick-generate", "--canonical-authoring", "--stage", "final", "--json"],
        timeout=60,
    )
    # checker 即使有 WARN 也可能 exit 0；只有 ERROR 才非零
    report_path = project_path / "validation" / "svg_quality_report.json"
    report_text = ""
    if report_path.exists():
        report_text = report_path.read_text(encoding="utf-8", errors="replace")[:2000]

    if check_result.returncode != 0:
        return {
            "ok": False,
            "error": f"SVG 质量检查失败: {check_result.stderr[:500]}",
            "stage": "check",
            "report": report_text,
        }

    # 5. 导出 PPTX
    if _stopped():
        return _cancelled()
    _report("export", "检查通过，正在编译原生 PPTX…")
    export_result = _run_script(
        "svg_to_pptx.py",
        [str(project_path), "--quick-generate", "--no-notes"],
        timeout=120,
    )
    if export_result.returncode != 0:
        return {
            "ok": False,
            "error": f"PPTX 导出失败: {export_result.stderr[:500]}",
            "stage": "export",
        }

    # 6. 定位输出文件
    exports_dir = project_path / "exports"
    pptx_files = list(exports_dir.glob("*.pptx"))
    if not pptx_files:
        return {"ok": False, "error": "导出后未找到 PPTX 文件", "stage": "locate"}

    pptx_path = max(pptx_files, key=lambda p: p.stat().st_mtime)
    download_url = f"/api/office/ppt/download/{project_id}"

    return {
        "ok": True,
        "project_id": project_id,
        "pptx_path": str(pptx_path),
        "download_url": download_url,
        "slides": len(svg_pages),
        "topic": topic,
    }


def list_projects(workspace: Path) -> list[dict[str, Any]]:
    """列出已生成的 PPT 项目。"""
    projects_base = workspace / ".vibe" / "ppt-projects"
    if not projects_base.is_dir():
        return []
    result = []
    for proj_dir in sorted(projects_base.iterdir(), reverse=True):
        if not proj_dir.is_dir():
            continue
        exports = list((proj_dir / "exports").glob("*.pptx"))
        if not exports:
            continue
        pptx = max(exports, key=lambda p: p.stat().st_mtime)
        result.append({
            "project_id": proj_dir.name,
            "pptx_name": pptx.name,
            "size": pptx.stat().st_size,
            "created": time.strftime("%Y-%m-%d %H:%M", time.localtime(pptx.stat().st_mtime)),
            "download_url": f"/api/office/ppt/download/{proj_dir.name}",
        })
    return result


__all__ = ["generate_pptx", "list_projects", "start_generate_task", "cancel_task", "get_task",
           "has_running_task", "save_source_upload", "save_template", "list_templates",
           "load_template"]


# --------------------------------------------------------------------- 上传解析（参考材料）
# 全部走标准库（zipfile + ElementTree），保持 agent-core 零依赖红线；
# PDF 是唯一例外：转 Markdown 交给 ppt-master sidecar 子进程（重依赖隔离在进程外）。

_UPLOAD_MAX_BYTES = 20 * 1024 * 1024
_SOURCE_EXTS = {".txt", ".md", ".markdown", ".docx", ".pptx", ".pdf"}


def _decode_text(data: bytes) -> str:
    for enc in ("utf-8", "gbk"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _docx_to_text(data: bytes) -> str:
    """docx → 纯文本：解 word/document.xml，按段落提取（零依赖）。"""
    import io
    import zipfile
    import xml.etree.ElementTree as ET

    ns_w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        root = ET.fromstring(zf.read("word/document.xml"))
    lines = []
    for p in root.iter(f"{ns_w}p"):
        text = "".join(t.text or "" for t in p.iter(f"{ns_w}t"))
        if text.strip():
            lines.append(text.strip())
    return "\n\n".join(lines)


def _pptx_to_text(data: bytes) -> str:
    """pptx → 逐页文本（把现有 PPT 当参考材料时用）。"""
    import io
    import zipfile
    import xml.etree.ElementTree as ET

    ns_a = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    lines = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        slides = sorted(
            (n for n in zf.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
            key=lambda n: int(re.search(r"(\d+)", n).group(1)),
        )
        for i, name in enumerate(slides, 1):
            root = ET.fromstring(zf.read(name))
            texts = [t.text.strip() for t in root.iter(f"{ns_a}t") if t.text and t.text.strip()]
            if texts:
                lines.append(f"## 第 {i} 页\n" + "\n".join(texts))
    return "\n\n".join(lines)


def _pdf_to_text(data: bytes) -> str | None:
    """PDF → Markdown：调 ppt-master 的 pdf_to_md.py（子进程，失败返回 None）。"""
    import tempfile

    script = _skill_dir() / "scripts" / "source_to_md" / "pdf_to_md.py"
    if not script.is_file():
        return None
    with tempfile.TemporaryDirectory(prefix="vibe-pdf-") as td:
        pdf = Path(td) / "input.pdf"
        out = Path(td) / "output.md"
        pdf.write_bytes(data)
        result = _run_script(
            "source_to_md/pdf_to_md.py",
            [str(pdf), "-o", str(out), "--images", "none"],
            cwd=Path(td),
            timeout=300,
        )
        if result.returncode != 0 or not out.is_file():
            return None
        return out.read_text(encoding="utf-8", errors="replace")


def save_source_upload(workspace: Path, filename: str, data: bytes) -> dict[str, Any]:
    """保存并解析上传的参考文件，返回可直接填入「参考材料」的文本。"""
    ext = Path(filename or "").suffix.lower()
    if ext not in _SOURCE_EXTS:
        return {"ok": False, "error": f"不支持的文件类型 {ext}（支持 txt/md/docx/pptx/pdf）"}
    if len(data) > _UPLOAD_MAX_BYTES:
        return {"ok": False, "error": "文件超过 20MB 上限"}
    if not data:
        return {"ok": False, "error": "文件为空"}
    try:
        if ext in (".txt", ".md", ".markdown"):
            text = _decode_text(data)
        elif ext == ".docx":
            text = _docx_to_text(data)
        elif ext == ".pptx":
            text = _pptx_to_text(data)
        else:  # .pdf
            text = _pdf_to_text(data)
            if text is None:
                return {"ok": False, "error": "PDF 转换失败（需要 ppt-master 的 PDF 依赖），可先把 PDF 转成文本再粘贴"}
    except Exception as exc:
        return {"ok": False, "error": f"解析失败：{exc}"}
    if not text.strip():
        return {"ok": False, "error": "没有提取到任何文本内容"}
    return {"ok": True, "text": text[:20000], "chars": len(text), "name": Path(filename).name}


# --------------------------------------------------------------------- 模板（上传 .pptx 提炼风格）

def _templates_dir(workspace: Path) -> Path:
    return Path(workspace) / ".vibe" / "ppt-templates"


def extract_template_style(data: bytes) -> dict[str, Any]:
    """从 .pptx 提炼风格：主题色、字体方案、页面尺寸、页数（零依赖解析 OOXML）。"""
    import io
    import zipfile
    import xml.etree.ElementTree as ET

    ns_a = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    ns_p = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
    style: dict[str, Any] = {}
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = zf.namelist()
        theme = next((n for n in names if re.fullmatch(r"ppt/theme/theme\d+\.xml", n)), None)
        if theme:
            root = ET.fromstring(zf.read(theme))
            scheme = root.find(f".//{ns_a}clrScheme")
            if scheme is not None:
                colors: dict[str, str] = {}
                for el in scheme:
                    tag = el.tag.split("}", 1)[1]
                    srgb = el.find(f"{ns_a}srgbClr")
                    sysc = el.find(f"{ns_a}sysClr")
                    val = (srgb.get("val") if srgb is not None
                           else sysc.get("lastClr") if sysc is not None else None)
                    if val:
                        colors[tag] = val
                if colors:
                    style["colors"] = colors
            fs = root.find(f".//{ns_a}fontScheme")
            if fs is not None:
                def _face(node, tag):
                    if node is None:
                        return None
                    el = node.find(f"{ns_a}{tag}")
                    return el.get("typeface") if el is not None else None

                major = fs.find(f"{ns_a}majorFont")
                minor = fs.find(f"{ns_a}minorFont")
                style["fonts"] = {
                    "heading_latin": _face(major, "latin"),
                    "heading_ea": _face(major, "ea"),
                    "body_latin": _face(minor, "latin"),
                    "body_ea": _face(minor, "ea"),
                }
        if "ppt/presentation.xml" in names:
            proot = ET.fromstring(zf.read("ppt/presentation.xml"))
            sz = proot.find(f".//{ns_p}sldSz")
            if sz is not None:
                cx, cy = int(sz.get("cx", "0")), int(sz.get("cy", "0"))
                style["slide_size"] = {"cx_emu": cx, "cy_emu": cy,
                                       "ratio": round(cx / cy, 3) if cy else None}
        style["slides"] = len([n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)])
    return style


def save_template(workspace: Path, name: str, data: bytes) -> dict[str, Any]:
    """保存 .pptx 模板：提炼风格存 JSON，模板文件本身留在磁盘备查。"""
    if not (name or "").lower().endswith(".pptx"):
        return {"ok": False, "error": "模板必须是 .pptx 文件"}
    if len(data) > _UPLOAD_MAX_BYTES:
        return {"ok": False, "error": "文件超过 20MB 上限"}
    try:
        style = extract_template_style(data)
    except Exception as exc:
        return {"ok": False, "error": f"不是有效的 pptx 文件：{exc}"}
    if not style.get("colors") and not style.get("fonts"):
        return {"ok": False, "error": "模板里没有主题配色/字体信息，无法提炼风格"}
    ts = time.strftime("%Y%m%d_%H%M%S")
    stem = re.sub(r"[^\w\u4e00-\u9fff-]", "_", Path(name).stem)[:40] or "template"
    template_id = f"{stem}_{ts}"
    tdir = _templates_dir(workspace)
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / f"{template_id}.pptx").write_bytes(data)
    meta = {"id": template_id, "name": Path(name).name, "created": ts, "style": style}
    (tdir / f"{template_id}.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "template": meta}


def list_templates(workspace: Path) -> list[dict[str, Any]]:
    out = []
    for f in sorted(_templates_dir(workspace).glob("*.json"), reverse=True):
        try:
            out.append(json.loads(f.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            continue
    return out


def load_template(workspace: Path, template_id: str) -> dict[str, Any] | None:
    """按 ID 读模板。ID 只允许安全字符，防路径穿越。"""
    if not re.fullmatch(r"[\w\u4e00-\u9fff-]+", template_id or ""):
        return None
    f = _templates_dir(workspace) / f"{template_id}.json"
    if not f.is_file():
        return None
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
