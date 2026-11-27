"""调试适配器探测表（M17 / A2）—— 「有没有、是哪一条命令、为什么没有」。

照 `lsp/servers.py` 的 `ServerInfo` 范式：这里只做**描述与探测**，
不引入任何 Python 包。适配器是装在机器上的外部程序：

| 语言 | 候选 | 说明 |
|---|---|---|
| python | `python -m debugpy.adapter` | 用**当前解释器**跑，确保与用户环境同版本 |
| c / cpp / rust | `lldb-dap` / `lldb-vscode` | LLVM 自带的 DAP 适配器 |
| go | `dlv dap` | Delve 的 DAP 模式 |
| javascript / typescript | 未内置 | Node 需要外部 JS 调试适配器，本轮不假装支持 |

## 安全约定

- **argv 里绝不出现用户输入。** 只可能来自本表常量 + `shutil.which` 的
  绝对路径 + `sys.executable`。用户的文件路径只用来**选语言**（看后缀），
  不参与拼命令。
- `VIBE_DEBUG_ADAPTER` 是**用户显式配置**的覆盖项（与 MCP server 的 command
  同性质），解析后仍以 argv 数组直连、`shell=False`。
- 适配器只连本机标准输入输出，**不做远端调试**（ADR-014）。
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from ..tools.shell import scrub_env

# 后缀 → 语言桶。与 LSP 的桶分开：调试适配器按「编译/解释栈」归类，
# `.rs` 与 `.cpp` 共用 lldb-dap，但保留两个桶以便界面显示不同的原因。
_SUFFIX_LANGUAGE: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".c": "cpp",
    ".h": "cpp",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".rs": "rust",
    ".go": "go",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
}

# 支持的语言桶（供 `detect_all` 穷举）。
LANGUAGES: tuple[str, ...] = ("python", "cpp", "rust", "go", "javascript", "typescript")

# which 型候选：语言桶 → ((命令, 固定参数), ...)，按优先级取第一个命中的。
_WHICH_CANDIDATES: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "cpp": (("lldb-dap", ()), ("lldb-vscode", ())),
    "rust": (("lldb-dap", ()), ("lldb-vscode", ())),
    "go": (("dlv", ("dap",)),),
}


@dataclass(frozen=True)
class AdapterInfo:
    """一个语言桶的调试适配器探测结论。

    `available=False` 时 `reason` 一定非空 —— 界面直接展示这句话，
    所以它必须是人话（「未安装 debugpy（…）」），而不是异常字符串。
    """

    language: str
    available: bool
    argv: tuple[str, ...] = ()
    command: str = ""
    reason: str = ""
    languages: tuple[str, ...] = ()

    def to_api(self) -> dict:
        return {
            "language": self.language,
            "available": self.available,
            "command": self.command,
            "reason": self.reason,
            "languages": list(self.languages or ((self.language,) if self.language else ())),
        }


def language_for(path: str | Path) -> str:
    """按后缀判断调试语言桶；不认识的后缀返回空串（= 不介入）。"""
    suffix = Path(str(path)).suffix.lower()
    return _SUFFIX_LANGUAGE.get(suffix, "")


def _unavailable(language: str, reason: str) -> AdapterInfo:
    return AdapterInfo(
        language=language,
        available=False,
        reason=reason,
        languages=(language,) if language else (),
    )


def _split_command(override: str) -> tuple[str, ...]:
    """把适配器命令串拆成 argv。

    Windows 路径常带空格（`C:\\Program Files\\...`），而 `shlex` 不带引号时
    会在空格处切断。所以先看「整串是不是一个真实文件」，再从左往右找
    **最长的、确实存在的文件前缀**作为命令，其余部分才是参数。
    """
    text = override.strip().strip('"').strip("'")
    if not text:
        return ()
    if Path(text).is_file():
        return (text,)
    # 从左到右尝试空格切分，取最长的「存在的文件」前缀。
    for index, char in enumerate(text):
        if char != " ":
            continue
        head = text[:index].strip('"').strip("'")
        if Path(head).is_file():
            rest = text[index + 1 :].strip()
            try:
                tail = tuple(shlex.split(rest, posix=False)) if rest else ()
            except ValueError:
                tail = (rest,) if rest else ()
            return (head, *tail)
    try:
        return tuple(shlex.split(text, posix=False))
    except ValueError:
        return (text,)


def _from_override(language: str, override: str) -> AdapterInfo:
    """解析用户显式配置的适配器命令（`VIBE_DEBUG_ADAPTER`）。

    这是**用户本人的配置**，与 MCP server 的 command 同性质；仍然：
    argv 数组直连、`shell=False`、不拼接任何运行时输入。
    """
    parts = _split_command(override)
    if not parts:
        return _unavailable(language, "调试适配器命令为空")
    command = parts[0]
    resolved = command
    # 裸命令名走 which 转绝对路径（与 LSP 同一纪律：日志里能看出跑的是哪个二进制）。
    if not Path(command).is_absolute():
        found = shutil.which(command)
        if found:
            resolved = found
    return AdapterInfo(
        language=language,
        available=True,
        argv=(resolved, *parts[1:]),
        # 审计/界面只展示二进制名，不展示完整路径（路径属本机细节）。
        command=Path(resolved).name,
        languages=(language,) if language else (),
    )


def _probe_python(language: str) -> AdapterInfo:
    """Python 用**当前解释器**跑 `debugpy.adapter`。

    用 `sys.executable` 而不是 `which("python")`：界面里调试的项目就跑在
    这个解释器下，换一个解释器会拿不到同一套已装依赖。
    """
    try:
        proc = subprocess.run(  # noqa: S603 — argv 数组 + shell=False
            [sys.executable, "-c", "import debugpy"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=scrub_env(),
            shell=False,
            timeout=8,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return _unavailable(language, f"探测 debugpy 失败：{exc}")
    if proc.returncode == 0:
        return AdapterInfo(
            language=language,
            available=True,
            argv=(sys.executable, "-m", "debugpy.adapter"),
            command="debugpy",
            languages=(language,),
        )
    return _unavailable(
        language,
        "未安装 debugpy（python -m debugpy.adapter 不可用）：pip install debugpy",
    )


def probe_adapter(language: str, override: str = "") -> AdapterInfo:
    """探测某个语言桶该用哪个调试适配器。**永不抛异常**。"""
    lang = (language or "").strip().lower()
    if override and override.strip():
        return _from_override(lang, override.strip())
    if not lang:
        return _unavailable("", "未指定语言，无法选择调试适配器")
    if lang == "python":
        return _probe_python(lang)
    options = _WHICH_CANDIDATES.get(lang)
    if options:
        tried: list[str] = []
        for command, args in options:
            found = shutil.which(command)
            if found:
                return AdapterInfo(
                    language=lang,
                    available=True,
                    argv=(found, *args),
                    command=command,
                    languages=(lang,),
                )
            tried.append(command)
        return _unavailable(
            lang,
            f"未找到 {lang} 调试适配器（{'、'.join(tried)}）：未安装或不在 PATH 中",
        )
    if lang in ("javascript", "typescript", "node"):
        return _unavailable(
            lang,
            "Node 调试需要外部 JS 调试适配器（如 vscode-js-debug），本轮未内置；"
            "可用 VIBE_DEBUG_ADAPTER 显式指定适配器命令",
        )
    return _unavailable(lang, f"{lang} 没有登记调试适配器")


def detect_all() -> list[AdapterInfo]:
    """全量探测，供调试面板展示「哪些语言能调、哪些为什么不能」。"""
    return [probe_adapter(lang) for lang in LANGUAGES]


__all__ = [
    "LANGUAGES",
    "AdapterInfo",
    "detect_all",
    "language_for",
    "probe_adapter",
]
