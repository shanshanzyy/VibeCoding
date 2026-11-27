"""本地 / 远端统一的命令执行入口（M35-A3）。

## 为什么要有这个模块

自动验证（`loop/agent.py::_run_verify`）、测试闭环（`_run_test_loop_inner`）
和协作落盘后的验证（`host/session.py::_apply_verify`）原来各自直接调
`subprocess.run`。A 阶段要求它们「在远端工作区时走 exec 路由」——如果每处
各写一遍远端分支，三份实现迟早会在超时、输出裁剪、错误分类上漂移。

所以把「拿到一条已过沙箱分析的命令 → 执行 → 得到退出码与输出」收在一处：
本机走原来的 `subprocess.run`（逐字节保持旧行为），远端走
`RemoteWorkspace.exec()`。上层只认 `CaptureOutcome`，不再关心在哪台机器上跑。

## 超时为什么要单独成型

`subprocess.TimeoutExpired` 与 `RemoteError(timed_out=True)` 是两套异常类型，
而上层对超时的处置完全一致（记一条失败审计、给出「拆小任务」的提示）。
`ExecTimeout` 把两者收敛成一个出口，避免调用方写两遍 `except`。
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from typing import Any

from .remote.degrade import is_remote_workspace
from .remote.errors import RemoteConfigError, RemoteError
from .remote.workspace import open_workspace
from .tools.shell import scrub_env

__all__ = ["CaptureOutcome", "ExecTimeout", "default_connection", "run_capture"]


@dataclass(frozen=True)
class CaptureOutcome:
    """一次命令执行的结果（两种落点共用同一形状）。"""

    returncode: int
    stdout: str
    stderr: str
    executable: str
    duration_ms: int
    remote: bool


class ExecTimeout(RuntimeError):
    """命令超时。本地与远端共用，调用方只需处理这一种。"""

    def __init__(self, timeout: int) -> None:
        super().__init__(f"命令超过 {timeout} 秒未结束")
        self.timeout = timeout


def default_connection(config: Any):
    """解析当前远端工作区指向的连接（与路由层同一口径，不猜连接）。"""
    from .remote.roots import parse_ns_root
    from .remote.store import load_store

    name, _sub = parse_ns_root(str(getattr(config, "remote_workspace", "") or ""))
    conn = load_store(config).get(name)
    if conn is None:
        raise RemoteConfigError(
            f"当前远端工作区指向的连接 {name!r} 已不在清单里，"
            "请在「切换工作区 → 远程目录」里重新选择。"
        )
    return conn


def _record(audit: Any, command: str, executable: str, exit_code: int,
            elapsed_ms: int, output_chars: int) -> None:
    """远端执行审计：只记元数据（A5）。`audit` 为 None 时什么也不做。"""
    if audit is None:
        return
    audit.record(
        "remote.exec",
        command=command,
        executable=executable,
        exit_code=exit_code,
        elapsed_ms=elapsed_ms,
        output_chars=output_chars,
    )


def run_capture(
    config: Any,
    analysis: Any,
    command: str,
    *,
    timeout: int,
    max_bytes: int | None = None,
    connection: Any = None,
    audit: Any = None,
) -> CaptureOutcome:
    """执行一条**已过 CommandGuard 分析**的命令，返回退出码与输出。

    `analysis` 只需要有 `argv` 与 `executable` 两个属性（`CommandAnalysis`）。
    不在这里重复 `ensure_allowed`：调用方（验证 / 测试闭环 / 工具臂）各自需要
    在拒绝时记不同的审计，收口太深反而把「谁拒绝的」这条线索抹掉了。

    远端分支的失败分类：
    - 超时 → `ExecTimeout`（同时记一条 `remote.exec`，退出码记 -1）；
    - 连不上 / 认证 / 主机指纹 → 原样抛 `RemoteError`，由调用方决定跳过还是报错。
    """
    if is_remote_workspace(config):
        conn = connection or default_connection(config)
        if not getattr(conn, "allow_shell", True):
            # 验证 / 测试闭环是自动发起的，不能绕过连接上的命令执行开关。
            # 抛 RemoteError 让调用方走各自的「跳过」分支，而不是把命令打到别处。
            raise RemoteConfigError(
                f"连接 {conn.name} 未开启命令执行权限（allow_shell=off），"
                "已跳过远端命令执行。"
            )
        workspace = open_workspace(conn)
        started = time.monotonic()
        try:
            result = workspace.exec(
                list(analysis.argv), timeout=timeout, max_bytes=max_bytes
            )
        except RemoteError as exc:
            if not exc.timed_out:
                raise
            elapsed = int((time.monotonic() - started) * 1000)
            _record(audit, command, analysis.executable, -1, elapsed, 0)
            raise ExecTimeout(timeout) from None
        _record(
            audit,
            command,
            analysis.executable,
            result.returncode,
            int(result.duration * 1000),
            len(result.stdout) + len(result.stderr),
        )
        return CaptureOutcome(
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            executable=analysis.executable,
            duration_ms=int(result.duration * 1000),
            remote=True,
        )

    started = time.monotonic()
    try:
        proc = subprocess.run(  # noqa: S603 — argv 数组 + shell=False，无注入面
            analysis.argv,
            cwd=str(config.workspace),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=scrub_env(),
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ExecTimeout(timeout) from None
    return CaptureOutcome(
        returncode=proc.returncode,
        stdout=proc.stdout or "",
        stderr=proc.stderr or "",
        executable=analysis.executable,
        duration_ms=int((time.monotonic() - started) * 1000),
        remote=False,
    )
