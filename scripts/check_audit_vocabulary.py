#!/usr/bin/env python3
"""审计词表三处同步守卫（M35-H5）。

同一个审计事件必须在三个地方同时登记，缺一即失败：

1. **客户端词表** `agent_core/governance/vocabulary.py`
   （本地事件名 → 上传规则 `Rule(upload=..., fields=...)`）
2. **服务端 schema** `vibe_server/redaction.py` 的事件字段表
3. **跨端样本** `apps/server/tests/test_chain_compat.py::_sample_locals()`
   （真实记录的字段形状）

检查项：

- A 词表 → schema：`upload` 类型存在，规则里的目标字段都在服务端契约内；
- B schema → 词表：每个**非服务端自产**的类型都有规则映射到它；
- C 样本 → 词表：样本 key 必须被词表分类（否则会被静默丢弃）；
- D 词表 → 样本：每条上传规则都必须有跨端样本（否则形状没被钉住）；
- E 样本必须覆盖规则读取的每个本地字段（字段改名时立刻失败）。

脚本只用标准库。发现缺口逐条打印并以退出码 1 结束，CI 直接变红。
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_FILE = REPO_ROOT / "apps" / "server" / "tests" / "test_chain_compat.py"


def _target_fields(rule) -> dict[str, str]:
    """上传目标字段 → 本地字段名（`Rule.fields` 的键是目标字段）。"""
    return {target: local for target, (local, _kind) in rule.fields.items()}


def check_contract(rules: dict, schema: dict, server_emitted) -> list[str]:
    """A + B：客户端词表与服务端 schema 双向对齐。"""
    problems: list[str] = []
    produced: set[str] = set()
    for local_event in sorted(rules):
        rule = rules[local_event]
        if not rule.upload:
            continue
        produced.add(rule.upload)
        if rule.upload not in schema:
            problems.append(
                f"词表 {local_event} → {rule.upload}：服务端 schema 没有这个事件类型"
            )
            continue
        allowed = set(schema[rule.upload])
        for target, local in sorted(_target_fields(rule).items()):
            if target not in allowed:
                problems.append(
                    f"词表 {local_event}.{local} → {rule.upload}.{target}："
                    f"不在服务端契约内（允许：{', '.join(sorted(allowed))}）"
                )
    for event_type in sorted(schema):
        if event_type in server_emitted:
            continue
        if event_type not in produced:
            problems.append(
                f"服务端 schema 登记了 {event_type}，但客户端词表没有规则映射到它"
            )
    return problems


def check_samples(samples: dict, rules: dict) -> list[str]:
    """C + D + E：跨端样本与客户端词表互相对齐。"""
    problems: list[str] = []
    for local_event in sorted(samples):
        if local_event not in rules:
            problems.append(
                f"跨端样本 {local_event} 没有词表规则（真机上会被静默丢弃）"
            )
    for local_event in sorted(rules):
        rule = rules[local_event]
        if not rule.upload:
            continue
        sample = samples.get(local_event)
        if sample is None:
            problems.append(
                f"词表 {local_event} 会上传为 {rule.upload}，"
                "但跨端样本里没有它（字段形状没有被钉住）"
            )
            continue
        missing = sorted(local for local in _target_fields(rule).values()
                         if local not in sample)
        if missing:
            problems.append(
                f"跨端样本 {local_event} 缺少规则读取的字段：{', '.join(missing)}"
            )
    return problems


def read_samples(path: Path = SAMPLE_FILE) -> dict:
    """按文件路径加载 `_sample_locals()`。

    不按包名 import：`tests` 这个包名在 agent-core 与 server 两侧同名，
    换一个进程很容易拿错包。这里把 `apps/server` 显式放到 `sys.path` 最前，
    再用唯一模块名从文件加载，确保读到的是跨端样本本身。
    """
    import importlib.util

    server_root = str(path.parents[1])
    if server_root in sys.path:
        sys.path.remove(server_root)
    sys.path.insert(0, server_root)
    spec = importlib.util.spec_from_file_location("_vibe_chain_samples", path)
    if spec is None or spec.loader is None:
        raise ValueError(f"{path}: 无法加载跨端样本")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._sample_locals()


def check_repository(root: Path = REPO_ROOT) -> list[str]:
    """加载真实的词表 / schema / 样本并做三处同步检查。"""
    # 先插 agent-core、再插 apps/server，后者最终位于 sys.path 最前。
    for path in (root / "packages" / "agent-core", root / "apps" / "server"):
        if str(path) in sys.path:
            sys.path.remove(str(path))
        sys.path.insert(0, str(path))
    from agent_core.governance import vocabulary
    from vibe_server import redaction

    rules = {name: vocabulary.rule_for(name) for name in vocabulary.classified_events()}
    rules = {name: rule for name, rule in rules.items() if rule is not None}
    samples = read_samples(root / "apps" / "server" / "tests" / "test_chain_compat.py")
    return check_contract(rules, redaction.event_schema(),
                          redaction.SERVER_EMITTED_EVENTS) + check_samples(samples, rules)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    root = Path(argv[0]).resolve() if argv else REPO_ROOT
    try:
        problems = check_repository(root)
    except (OSError, SyntaxError, ValueError, ImportError) as exc:
        print(f"审计词表检查无法执行：{exc}")
        return 1
    if problems:
        print('审计词表三处同步检查未通过：')
        for item in problems:
            print(f'  - {item}')
        print(
            '修复方式：同一条事件必须在客户端词表、服务端 schema、'
            '跨端样本三处同时登记，字段名也要一致。'
        )
        return 1
    print('审计词表三处同步检查通过：客户端词表 / 服务端 schema / 跨端样本一致。')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
