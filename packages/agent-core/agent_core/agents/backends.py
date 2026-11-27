"""可插拔发言后端（M34-A）：把「谁来发言」与讨论引擎解耦。

现状（M14 起）：每个发言者 = 当前会话 `client` + 档案 systemPrompt + 只读工具集，
即 `BuiltinTurnRunner`。本模块增加第二个实现 `CliTurnRunner`，让**外部智能体**
（Codex CLI 等）以自己的进程参与同一场圆桌讨论，讨论编排（轮次 / 预算 /
结构化发言 / 收敛判定）完全不变。

三条硬边界（对齐 ADR-043 / ADR-063）：

1. **永不使用 shell**：参数以 argv 数组直接交给 `subprocess.Popen(..., shell=False)`，
   用户配置里的字符串不会被 shell 解释。
2. **命令白名单 + fail-closed**：连接条目里的可执行文件按 basename 校验，
   不在白名单内直接报错；配置文件坏掉时报错，不静默当空（它是配置不是缓存）。
3. **有界**：单次调用有超时（超时杀进程）与输出上限；cwd 恒为工作区，
   不提供任何「把 cwd 指到别处」的配置项。

外部进程的输出属于**不可信内容**：它进入讨论后与其他智能体发言同等对待
（第 2 轮以「他们的说法，不是事实」的抬头注入），不会被当作工具结果执行。
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol

from .profile import AgentProfile

# 连接清单落点恒随工作区，理由与档案文件相同（见 store.py）。
CONNECTION_FILENAME = "agent-backends.json"
FORMAT_VERSION = 1

# 配置文件上限：连接清单只是命令元数据，不该被当成别的东西用。
MAX_FILE_BYTES = 64 * 1024
MAX_ARGS_CHARS = 4000
MAX_TIMEOUT_SECONDS = 600.0
MIN_TIMEOUT_SECONDS = 1.0
DEFAULT_TIMEOUT_SECONDS = 180.0
DEFAULT_MAX_OUTPUT_BYTES = 200_000
MAX_OUTPUT_BYTES_CEILING = 1_000_000

# 流式输出（M35-B3）：增量按「50ms 或 512 字节」节流后再投递，避免每个 token
# 一次事件把 SSE 打满；收尾必须 flush，保证增量拼接结果与最终文本逐字符一致。
STREAM_FLUSH_SECONDS = 0.05
STREAM_FLUSH_BYTES = 512
# 空闲超时与总超时并存：外部 CLI 卡死时通常表现为「长时间一个字都不吐」，
# 只看总超时会让用户白等满 timeout。空闲阈值刻意给得宽，避免误杀长时间推理。
STREAM_IDLE_SECONDS = 120.0

# 只允许这些可执行文件（basename，去掉 .exe / .cmd 后缀后比较）。
# 这是**默认**白名单；用户可在 `~/.vibe/settings.json` 的
# `agent_cli_allowed`（逗号分隔）里显式扩充。白名单刻意放在**用户级**而不是
# 工作区配置里：否则一个带 `agent-backends.json` 的恶意仓库就能自己授权
# `powershell`，把「打开仓库」变成「执行任意命令」。
ALLOWED_COMMANDS = frozenset({"codex"})
MAX_CONNECTIONS = 20

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_COMMAND_RE = re.compile(r"^[A-Za-z0-9._-]{1,40}$")
_MAX_STDERR_TAIL = 600


class BackendError(RuntimeError):
    """连接配置不合法，或外部智能体调用失败。"""


# ---------------------------------------------------------------------------
# 连接条目
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BackendConnection:
    """一条外部发言后端连接（目前只有 CLI）。

    `input` 固定为 `stdin`：prompt 走标准输入，避免命令行长度上限与转义问题。
    """

    id: str
    kind: str
    command: str
    args: tuple[str, ...] = ()
    input: str = "stdin"
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    # 是否按行流式读取 stdout（M35-B）。默认关闭：老配置行为不变，
    # 也避免对不支持增量输出的 CLI 多一层解析开销。
    stream: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "command": self.command,
            "args": list(self.args),
            "input": self.input,
            "timeout": self.timeout,
            "maxOutputBytes": self.max_output_bytes,
            "stream": self.stream,
        }


def _command_stem(command: str) -> str:
    """可执行文件 basename 去后缀，用于白名单比较（`codex.exe` → `codex`）。"""
    name = Path(command).name
    if os.name == "nt":
        lower = name.lower()
        for suffix in (".exe", ".cmd", ".bat", ".com"):
            if lower.endswith(suffix):
                return name[: -len(suffix)].lower()
    return name.lower()


def parse_allowed_commands(
    raw: str | Iterable[str] | None,
    *,
    default: Iterable[str] = ALLOWED_COMMANDS,
) -> tuple[str, ...]:
    """把「逗号分隔字符串 / 数组」规整成白名单元组。

    空值回落到默认白名单；任一条非法直接抛 `BackendError` —— 这是用户本人
    在设置里填的内容，错字应当立刻告诉他，而不是悄悄丢掉。
    """
    if raw is None:
        return tuple(default)
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",")]
    else:
        items = [str(part).strip() for part in raw]
    out: list[str] = []
    for item in items:
        if not item:
            continue
        if not _COMMAND_RE.match(item):
            raise BackendError(
                f"命令名 {item!r} 非法：只允许字母、数字、点、下划线、连字符，"
                "长度 1–40（写 basename，不要写路径）"
            )
        lowered = item.lower()
        if lowered not in out:
            out.append(lowered)
    if not out:
        return tuple(item.lower() for item in default)
    return tuple(out)


def allowed_commands_set(
    raw: str | Iterable[str] | None,
    *,
    default: Iterable[str] = ALLOWED_COMMANDS,
) -> frozenset[str]:
    """宽松版：坏值回落默认，用于运行时（坏设置不能把服务打挂）。"""
    try:
        return frozenset(parse_allowed_commands(raw, default=default))
    except BackendError:
        return frozenset(item.lower() for item in default)


def command_allowed(
    command: str, allowed_commands: Iterable[str]
) -> bool:
    return _command_stem(command) in {item.lower() for item in allowed_commands}


def parse_connection(
    raw: Mapping[str, Any],
    *,
    allowed_commands: frozenset[str] | set[str] | None = ALLOWED_COMMANDS,
) -> BackendConnection:
    """校验一条连接条目。任何一条不过都抛 `BackendError`。

    `allowed_commands=None` 只跳过白名单检查（用于「列出全部连接」以便用户
    在界面上修正），其余结构校验照旧严格。
    """
    if not isinstance(raw, Mapping):
        raise BackendError(f"连接条目需为对象，实际: {type(raw).__name__}")

    conn_id = raw.get("id")
    if not isinstance(conn_id, str) or not _ID_RE.match(conn_id.strip()):
        raise BackendError(
            "连接 id 非法：只允许字母、数字、下划线、连字符，长度 1–40"
        )
    conn_id = conn_id.strip()

    kind = raw.get("kind", "cli")
    if kind != "cli":
        raise BackendError(f"连接 {conn_id!r} 的 kind 暂只支持 cli，实际: {kind!r}")

    command = raw.get("command")
    if not isinstance(command, str) or not command.strip():
        raise BackendError(f"连接 {conn_id!r} 缺少字符串字段 command")
    command = command.strip()
    if "\x00" in command or "\n" in command or "\r" in command:
        raise BackendError(f"连接 {conn_id!r} 的 command 含非法字符")
    if allowed_commands is not None:
        allowed = {item.lower() for item in allowed_commands}
        if _command_stem(command) not in allowed:
            raise BackendError(
                f"连接 {conn_id!r} 的命令 {command!r} 不在白名单里"
                f"（允许：{'、'.join(sorted(allowed))}）。"
                "如确需使用，请先在「外部后端」里允许该命令。"
            )

    args_raw = raw.get("args", [])
    if not isinstance(args_raw, list):
        raise BackendError(f"连接 {conn_id!r} 的 args 需为数组")
    args: list[str] = []
    for item in args_raw:
        if not isinstance(item, str):
            raise BackendError(f"连接 {conn_id!r} 的 args 每项都需为字符串")
        if "\x00" in item or "\n" in item or "\r" in item:
            raise BackendError(f"连接 {conn_id!r} 的 args 含非法字符")
        args.append(item)
    if sum(len(item) for item in args) > MAX_ARGS_CHARS:
        raise BackendError(f"连接 {conn_id!r} 的 args 总长度超过 {MAX_ARGS_CHARS} 字符")

    input_mode = raw.get("input", "stdin")
    if input_mode != "stdin":
        raise BackendError(
            f"连接 {conn_id!r} 的 input 暂只支持 stdin，实际: {input_mode!r}"
        )

    timeout = raw.get("timeout", DEFAULT_TIMEOUT_SECONDS)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise BackendError(f"连接 {conn_id!r} 的 timeout 需为数字")
    if not MIN_TIMEOUT_SECONDS <= float(timeout) <= MAX_TIMEOUT_SECONDS:
        raise BackendError(
            f"连接 {conn_id!r} 的 timeout 需在 "
            f"{int(MIN_TIMEOUT_SECONDS)}–{int(MAX_TIMEOUT_SECONDS)} 秒之间"
        )

    limit = raw.get("maxOutputBytes", DEFAULT_MAX_OUTPUT_BYTES)
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise BackendError(f"连接 {conn_id!r} 的 maxOutputBytes 需为整数")
    if not 1024 <= limit <= MAX_OUTPUT_BYTES_CEILING:
        raise BackendError(
            f"连接 {conn_id!r} 的 maxOutputBytes 需在 1024–"
            f"{MAX_OUTPUT_BYTES_CEILING} 之间"
        )

    stream = raw.get("stream", False)
    if not isinstance(stream, bool):
        raise BackendError(f"连接 {conn_id!r} 的 stream 需为布尔值")

    return BackendConnection(
        id=conn_id,
        kind=kind,
        command=command,
        args=tuple(args),
        input=input_mode,
        timeout=float(timeout),
        max_output_bytes=limit,
        stream=stream,
    )


def connections_path(workspace: Path | str) -> Path:
    return Path(workspace).expanduser() / ".vibe" / CONNECTION_FILENAME


def load_connections(
    workspace: Path | str,
    *,
    allowed_commands: frozenset[str] | set[str] | None = ALLOWED_COMMANDS,
) -> dict[str, BackendConnection]:
    """读取 `<workspace>/.vibe/agent-backends.json`；文件不存在时返回空表。

    「不存在」与「坏掉」是两件事：前者是还没配外部后端（正常），
    后者必须报错 —— 否则用户改错一个逗号，界面只会显示「连接未找到」。
    `allowed_commands=None` 跳过白名单（只用于「列出全部」，便于界面修正）。
    """
    path = connections_path(workspace)
    if not path.exists():
        return {}

    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BackendError(f"无法读取连接清单 {path}: {exc}") from exc
    if not text.strip():
        return {}
    if len(text.encode("utf-8")) > MAX_FILE_BYTES:
        raise BackendError(
            f"连接清单超过 {MAX_FILE_BYTES // 1024} KB（{path}）"
        )

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BackendError(f"连接清单不是合法 JSON：{path}\n  错误: {exc}") from exc
    if not isinstance(data, dict):
        raise BackendError(f"连接清单顶层需为对象，实际: {type(data).__name__}（{path}）")

    version = data.get("version", FORMAT_VERSION)
    if not isinstance(version, int) or version > FORMAT_VERSION:
        raise BackendError(
            f"连接清单版本 {version!r} 高于本客户端支持的 {FORMAT_VERSION}（{path}）"
        )

    entries = data.get("backends") or []
    if not isinstance(entries, list):
        raise BackendError(f"backends 字段需为数组（{path}）")

    out: dict[str, BackendConnection] = {}
    for index, entry in enumerate(entries):
        try:
            connection = parse_connection(entry, allowed_commands=allowed_commands)
        except BackendError as exc:
            raise BackendError(f"连接第 {index + 1} 条非法（{path}）：{exc}") from exc
        if connection.id in out:
            raise BackendError(f"连接 id 重复：{connection.id}（{path}）")
        out[connection.id] = connection
    return out


def save_connections(
    workspace: Path | str,
    connections: Iterable[BackendConnection | Mapping[str, Any]],
    *,
    allowed_commands: frozenset[str] | set[str] = ALLOWED_COMMANDS,
) -> dict[str, BackendConnection]:
    """整份重写连接清单（界面保存入口）。

    与档案一致：先全量校验再原子替换；任何一条非法都**不落盘**，
    避免「改了一半」的清单留在工作区里。
    """
    parsed: dict[str, BackendConnection] = {}
    entries = list(connections)
    if len(entries) > MAX_CONNECTIONS:
        raise BackendError(f"连接最多 {MAX_CONNECTIONS} 条")
    for index, entry in enumerate(entries):
        raw = entry.to_dict() if isinstance(entry, BackendConnection) else entry
        try:
            connection = parse_connection(raw, allowed_commands=allowed_commands)
        except BackendError as exc:
            raise BackendError(f"第 {index + 1} 条连接非法：{exc}") from exc
        if connection.id in parsed:
            raise BackendError(f"连接 id 重复：{connection.id}")
        parsed[connection.id] = connection

    payload = {
        "version": FORMAT_VERSION,
        "backends": [parsed[key].to_dict() for key in sorted(parsed)],
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if len(text.encode("utf-8")) > MAX_FILE_BYTES:
        raise BackendError(
            f"连接清单总大小超过 {MAX_FILE_BYTES // 1024} KB，请减少条目或参数"
        )
    # 复用档案的原子写（临时文件 + os.replace + 0600），避免半份 JSON。
    from .store import write_text_atomic

    write_text_atomic(connections_path(workspace), text)
    return parsed


# ---------------------------------------------------------------------------
# 发言后端
# ---------------------------------------------------------------------------


class TurnRunner(Protocol):
    """一次发言的入口。

    内置实现走 `Agent`（工具 + hooks + 预算）；CLI 实现起一个子进程。
    两者都只返回**文本**，结构化字段仍由 `parse_turn()` 统一解析 ——
    外部智能体没有特权格式，坏输出一样降级为普通发言。
    """

    def run(
        self,
        *,
        profile: AgentProfile,
        prompt: str,
        system_prompt: str = "",
        discussion: Any = None,
        turn_id: str = "",
        round_no: int = 0,
        on_delta: Callable[[str], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        observation_provider: Callable[[], str] | None = None,
        emit: Callable[[dict[str, Any]], None] | None = None,
    ) -> str: ...


class BuiltinTurnRunner:
    """现有的内置发言路径：由引擎注入 `_speaker_agent` 工厂。"""

    def __init__(self, speaker: Callable[..., Any]) -> None:
        self._speaker = speaker

    def run(
        self,
        *,
        profile: AgentProfile,
        prompt: str,
        system_prompt: str = "",
        discussion: Any = None,
        turn_id: str = "",
        round_no: int = 0,
        on_delta: Callable[[str], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        observation_provider: Callable[[], str] | None = None,
        emit: Callable[[dict[str, Any]], None] | None = None,
    ) -> str:
        agent = self._speaker(
            profile,
            turn_id,
            round_no=round_no,
            observation_provider=observation_provider,
            emit=emit,
        )
        return agent.run(prompt)


def compose_prompt(system_prompt: str, prompt: str) -> str:
    """把档案系统提示与轮次提示拼成一份 stdin 文本。

    外部 CLI 没有独立的 system 通道，只能顺序拼接；分隔线让模型能分清
    「角色约束」与「本轮任务」。结构化输出契约在 `system_prompt` 里，
    因此 CLI 发言同样能给出 claim / confidence / evidenceIds。
    """
    system = (system_prompt or "").strip()
    body = (prompt or "").strip()
    if not system:
        return body
    if not body:
        return system
    return f"{system}\n\n---\n\n{body}"


class CliTurnRunner:
    """把一次发言交给外部 CLI（prompt 走 stdin，输出即发言文本）。"""

    def __init__(
        self,
        connection: BackendConnection,
        *,
        workspace: Path | str,
    ) -> None:
        self.connection = connection
        self.workspace = str(workspace)
        # 白名单在 `parse_connection()`（用户输入边界）已校验；这里只做
        # 可执行文件解析。程序内直接构造 `BackendConnection` 属于可信代码，
        # 不构成新的用户输入面。
        self._argv = self._resolve_argv(connection)

    @staticmethod
    def _resolve_argv(connection: BackendConnection) -> list[str]:
        resolved = shutil.which(connection.command)
        if not resolved:
            raise BackendError(
                f"未找到可执行文件 {connection.command!r}。"
                "请确认外部智能体已安装，且在当前 PATH 里。"
            )
        return [resolved, *connection.args]

    def run(
        self,
        *,
        profile: AgentProfile,
        prompt: str,
        system_prompt: str = "",
        discussion: Any = None,
        turn_id: str = "",
        round_no: int = 0,
        on_delta: Callable[[str], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        observation_provider: Callable[[], str] | None = None,
        emit: Callable[[dict[str, Any]], None] | None = None,
    ) -> str:
        if should_stop is not None and should_stop():
            raise BackendError("已停止：未开始调用外部智能体")
        text = compose_prompt(system_prompt, prompt)
        # 流式只在确实有订阅者时启用：没有 SSE 订阅者时走整段模式，
        # 既不多起线程，也保证输出与老路径逐字符一致。
        if self.connection.stream and on_delta is not None:
            return self._invoke_stream(text, on_delta, should_stop)
        answer = self._invoke(text)
        # 非流式：拿到整段输出后补一次增量，界面据此补一个气泡。
        if on_delta is not None and answer:
            try:
                on_delta(answer)
            except Exception:  # noqa: BLE001 — 订阅方出错不影响发言
                pass
        return answer

    # ------------------------------------------------------------------ 进程
    def _invoke(self, text: str) -> str:
        code, stdout, stderr = _run_process(
            self._argv,
            cwd=self.workspace,
            stdin_text=text,
            timeout=self.connection.timeout,
            label=self.connection.id,
        )
        if code != 0:
            tail = _tail(stderr or stdout)
            raise BackendError(
                f"外部智能体退出码 {code}（{self.connection.id}）"
                + (f"：{tail}" if tail else "")
            )

        answer = (stdout or "").strip()
        if not answer:
            tail = _tail(stderr)
            raise BackendError(
                f"外部智能体没有输出（{self.connection.id}）"
                + (f"：{tail}" if tail else "")
            )
        size = len(answer.encode("utf-8"))
        if size > self.connection.max_output_bytes:
            raise BackendError(
                f"外部智能体输出 {size} 字节，超过上限 "
                f"{self.connection.max_output_bytes}（{self.connection.id}）"
            )
        return answer

    def _invoke_stream(
        self,
        text: str,
        on_delta: Callable[[str], None],
        should_stop: Callable[[], bool] | None,
    ) -> str:
        """逐行读取 stdout，边收边发增量。

        与整段模式的差异只有「什么时候把字交出去」，失败语义完全一致：
        超时 / 空闲超时 / 输出超限 / 非零退出 / 空输出 都在这里给出同样的错误。

        输出判定（M35-B2）：首行是 JSON 事件（Codex `exec --json`）就按事件流
        解析 `agent_message`；否则按原始行透传。事件流里一条正文都提取不到时
        回退成「整段输出」，不让解析失败把一次正常发言变成空回复。
        """
        label = self.connection.id
        throttle = _DeltaThrottle(on_delta)
        proc = _popen(self._argv, cwd=self.workspace, stdin_text=text)
        lines: queue.Queue[str | None] = queue.Queue()
        stderr_lines: list[str] = []

        def pump_stdout() -> None:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    lines.put(line)
            finally:
                lines.put(None)

        def pump_stderr() -> None:
            if proc.stderr is None:
                return
            try:
                for line in proc.stderr:
                    stderr_lines.append(line)
            except (OSError, ValueError):
                pass

        def feed_stdin() -> None:
            if proc.stdin is None:
                return
            try:
                proc.stdin.write(text)
                proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass

        # 三个方向各一条线程：只靠主线程读 stdout 会和 stdin / stderr 互相堵死。
        readers = [
            threading.Thread(target=pump_stdout, daemon=True),
            threading.Thread(target=pump_stderr, daemon=True),
            threading.Thread(target=feed_stdin, daemon=True),
        ]
        for reader in readers:
            reader.start()

        mode: str | None = None
        seen: dict[str, str] = {}
        raw_lines: list[str] = []
        collected: list[str] = []
        received = 0
        deadline = time.monotonic() + self.connection.timeout
        last_activity = time.monotonic()
        stopped = timed_out = idle = over_limit = False

        while True:
            if should_stop is not None and should_stop():
                stopped = True
                break
            now = time.monotonic()
            if now - last_activity >= STREAM_IDLE_SECONDS:
                idle = True
                break
            remaining = deadline - now
            if remaining <= 0:
                timed_out = True
                break
            try:
                line = lines.get(timeout=min(0.2, remaining))
            except queue.Empty:
                continue
            if line is None:
                break
            last_activity = time.monotonic()
            if not line.strip():
                continue
            raw_lines.append(line)
            received += len(line.encode("utf-8"))
            if received > self.connection.max_output_bytes:
                over_limit = True
                break
            if mode is None:
                mode = "jsonl" if _looks_event(line) else "raw"
            piece = line if mode == "raw" else _event_piece(line, seen)
            if piece:
                collected.append(piece)
                throttle.push(piece)

        if stopped or idle or timed_out or over_limit:
            _terminate(proc)
            try:
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001 — 收尸失败不掩盖原始错误
                pass
        else:
            try:
                proc.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                _terminate(proc)
                try:
                    proc.wait(timeout=5)
                except Exception:  # noqa: BLE001
                    pass
                timed_out = True
        for reader in readers:
            reader.join(timeout=1)
        stderr = "".join(stderr_lines)

        if mode == "jsonl":
            answer = "".join(collected).strip()
            if not answer:
                # 解析不出任何正文 → 整段回退，行为与未开 stream 时一致。
                answer = "".join(raw_lines).strip()
                if answer:
                    throttle.push(answer)
        else:
            answer = "".join(raw_lines).strip()
        throttle.flush()

        if stopped:
            raise BackendError(f"已停止：外部智能体发言被中断（{label}）")
        if idle:
            raise BackendError(
                f"外部智能体空闲超时（>{STREAM_IDLE_SECONDS:.0f}s 无输出）：{label}"
            )
        if timed_out:
            raise BackendError(
                f"外部智能体超时（>{self.connection.timeout:.0f}s）：{label}"
            )
        if over_limit:
            raise BackendError(
                f"外部智能体输出 {received} 字节，超过上限 "
                f"{self.connection.max_output_bytes}（{label}）"
            )
        if proc.returncode != 0:
            tail = _tail(stderr or "".join(raw_lines))
            raise BackendError(
                f"外部智能体退出码 {proc.returncode}（{label}）"
                + (f"：{tail}" if tail else "")
            )
        if not answer:
            tail = _tail(stderr)
            raise BackendError(
                f"外部智能体没有输出（{label}）" + (f"：{tail}" if tail else "")
            )
        size = len(answer.encode("utf-8"))
        if size > self.connection.max_output_bytes:
            raise BackendError(
                f"外部智能体输出 {size} 字节，超过上限 "
                f"{self.connection.max_output_bytes}（{label}）"
            )
        return answer


def probe_connection(
    connection: BackendConnection,
    *,
    workspace: Path | str,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """连接自检：能不能启动、版本是多少、Codex 是否已登录。

    只做**只读探测**（`--version` / `codex login status`），不发真实发言，
    因此不消耗对话额度。结果直接给界面展示，避免用户只能从失败发言反推原因。
    """
    resolved = shutil.which(connection.command)
    if not resolved:
        return {
            "id": connection.id,
            "ok": False,
            "executable": "",
            "version": "",
            "login": "unknown",
            "detail": f"未找到可执行文件 {connection.command!r}，请确认已安装并在 PATH 里",
        }

    try:
        code, stdout, stderr = _run_process(
            [resolved, "--version"],
            cwd=str(workspace),
            stdin_text=None,
            timeout=timeout,
            label=connection.id,
        )
    except BackendError as exc:
        return {
            "id": connection.id,
            "ok": False,
            "executable": resolved,
            "version": "",
            "login": "unknown",
            "detail": str(exc),
        }

    version_text = (stdout or stderr or "").strip()
    version = version_text.splitlines()[0].strip() if version_text else ""
    result: dict[str, Any] = {
        "id": connection.id,
        "ok": code == 0,
        "executable": resolved,
        "version": version if code == 0 else "",
        "login": "unknown",
        "detail": "" if code == 0 else _tail(stderr or stdout),
    }

    # Codex 的「装好了但没登录」是最常见的失败源，单独探一次登录状态。
    if _command_stem(connection.command) == "codex":
        try:
            login_code, login_out, login_err = _run_process(
                [resolved, "login", "status"],
                cwd=str(workspace),
                stdin_text=None,
                timeout=timeout,
                label=connection.id,
            )
        except BackendError as exc:
            result["login"] = "unknown"
            result["detail"] = str(exc)
            return result
        if login_code == 0:
            result["login"] = "ok"
        else:
            result["login"] = "required"
            result["detail"] = _tail(login_err or login_out)
    return result


def _popen(
    argv: list[str], *, cwd: str | None, stdin_text: str | None
) -> subprocess.Popen:
    """起一个受约束的子进程：`shell=False`、无窗口、独立进程组。

    整段与流式两条路径共用同一份启动参数，避免一边改了另一边忘改。
    """
    env = dict(os.environ)
    # 关掉颜色/交互提示，避免把 ANSI 控制序列混进发言正文。
    env.setdefault("NO_COLOR", "1")
    env.setdefault("TERM", "dumb")
    env.setdefault("CI", "1")

    popen_kwargs: dict[str, Any] = {}
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        popen_kwargs["creationflags"] = flags
    else:
        popen_kwargs["start_new_session"] = True

    try:
        return subprocess.Popen(
            argv,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            **popen_kwargs,
        )
    except OSError as exc:
        raise BackendError(f"无法启动外部智能体 {argv[0]!r}: {exc}") from exc


class _DeltaThrottle:
    """把增量按「50ms 或 512 字节」节流后投递，收尾必须 `flush()`。

    拼接顺序与内容必须完整：节流只改变「几次投递」，不能改变「投递了什么」。
    """

    def __init__(
        self,
        on_delta: Callable[[str], None],
        *,
        interval: float = STREAM_FLUSH_SECONDS,
        max_bytes: int = STREAM_FLUSH_BYTES,
    ) -> None:
        self._on_delta = on_delta
        self._interval = interval
        self._max_bytes = max_bytes
        self._buffer: list[str] = []
        self._bytes = 0
        self._last = time.monotonic()

    def push(self, text: str) -> None:
        if not text:
            return
        self._buffer.append(text)
        self._bytes += len(text.encode("utf-8"))
        now = time.monotonic()
        if self._bytes >= self._max_bytes or now - self._last >= self._interval:
            self._emit(now)

    def flush(self) -> None:
        self._emit(time.monotonic())

    def _emit(self, now: float) -> None:
        if not self._buffer:
            self._last = now
            return
        text = "".join(self._buffer)
        self._buffer.clear()
        self._bytes = 0
        self._last = now
        try:
            self._on_delta(text)
        except Exception:  # noqa: BLE001 — 订阅方出错不影响发言
            pass


def _looks_event(line: str) -> bool:
    """首行是不是 JSON 事件（Codex `exec --json`）。用它决定整条输出的解读方式。"""
    try:
        obj = json.loads(line)
    except (ValueError, TypeError):
        return False
    return isinstance(obj, dict) and isinstance(obj.get("type"), str)


def _event_piece(line: str, seen: dict[str, str]) -> str:
    """从一行事件里取出**新增**的正文片段；不是正文事件就返回空串。

    `item.updated` 给的是累积文本，所以按 item.id 记住上一次，只发增量；
    `item.completed` 与之一致时自然去重。
    """
    try:
        obj = json.loads(line)
    except (ValueError, TypeError):
        return ""
    if not isinstance(obj, dict):
        return ""
    item = obj.get("item")
    if isinstance(item, dict) and item.get("type") in (
        "agent_message",
        "assistant_message",
    ):
        return _dedupe_piece(seen, item.get("id"), item.get("text"))
    if obj.get("role") == "assistant":
        content = obj.get("content")
        if isinstance(content, str):
            return _dedupe_piece(seen, obj.get("id"), content)
        if isinstance(content, list):
            parts = [
                part.get("text")
                for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            ]
            if parts:
                return _dedupe_piece(seen, obj.get("id"), "".join(parts))
    return ""


def _dedupe_piece(seen: dict[str, str], key: Any, text: Any) -> str:
    if not isinstance(text, str) or not text:
        return ""
    ident = str(key or "")
    if not ident:
        return text
    previous = seen.get(ident, "")
    if text == previous:
        return ""
    if text.startswith(previous):
        seen[ident] = text
        return text[len(previous):]
    # 不是累积文本（不同事件复用了 id）：按独立片段追加，不丢内容。
    seen[ident] = text
    return text


def _run_process(
    argv: list[str],
    *,
    cwd: str,
    stdin_text: str | None,
    timeout: float,
    label: str,
) -> tuple[int, str, str]:
    """起一次子进程并收齐 stdout/stderr。

    三条纪律与 `CliTurnRunner` 相同：`shell=False`、超时杀进程、
    Windows 不弹窗 / POSIX 独立进程组。
    """
    proc = _popen(argv, cwd=cwd, stdin_text=stdin_text)

    try:
        stdout, stderr = proc.communicate(stdin_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        _terminate(proc)
        try:
            proc.communicate(timeout=5)
        except Exception:  # noqa: BLE001 — 收尸失败不掩盖超时本身
            pass
        raise BackendError(f"外部智能体超时（>{timeout:.0f}s）：{label}") from None
    return proc.returncode, stdout or "", stderr or ""


def _tail(text: str) -> str:
    text = (text or "").strip()
    if not text:
        return ""
    return text[-_MAX_STDERR_TAIL:].replace("\r", " ").replace("\n", " ")


def _terminate(proc: subprocess.Popen) -> None:
    """超时清场：POSIX 杀整个进程组，Windows 杀进程本身。"""
    try:
        if os.name == "nt":
            proc.kill()
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:  # noqa: BLE001 — 尽力而为，下面还有一次 kill 兜底
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


__all__ = [
    "ALLOWED_COMMANDS",
    "BackendConnection",
    "BackendError",
    "BuiltinTurnRunner",
    "CliTurnRunner",
    "CONNECTION_FILENAME",
    "DEFAULT_MAX_OUTPUT_BYTES",
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_CONNECTIONS",
    "MAX_OUTPUT_BYTES_CEILING",
    "TurnRunner",
    "allowed_commands_set",
    "command_allowed",
    "compose_prompt",
    "connections_path",
    "load_connections",
    "parse_allowed_commands",
    "parse_connection",
    "probe_connection",
    "save_connections",
]
