"""文档纠错标注闭环（P3+）：待确认 → 人工标注 → 生成规则/白名单 → 下次审校生效。

## 数据流
1. 每次审校把「未自动修订」的项写进 ``<workspace>/.vibe/proof/<id>_pending.jsonl``；
2. 这里聚合全部 pending，供前端逐条标注「真错 / 误报」；
3. 标注落 ``rules/labels.jsonl``（按 key 去重覆盖，保留最近一次判定）；
4. ``build_rules()`` 把标注固化成语料：
   - 真错（且建议非空）→ ``rules.json`` 里的确定性替换规则（L1，零幻觉）；
   - 误报 → ``whitelist.json`` 保护词（以后不再报，也不许自动改）；
   - 另出 ``rules.md`` 供人阅读与评审入库。
5. ``proof.proof_document`` 每次审校前加载两者：保护词过滤、规则直接判为确定。

零依赖：只用标准库；文件均为 JSON / JSONL，可离线拷贝、审计、版本管理。
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any


def _proof_dir(workspace: Path) -> Path:
    return Path(workspace) / ".vibe" / "proof"


def _rules_dir(workspace: Path) -> Path:
    d = _proof_dir(workspace) / "rules"
    d.mkdir(parents=True, exist_ok=True)
    return d


def key_of(quote: str, suggestion: str) -> str:
    raw = f"{quote}\u0000{suggestion}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:12]


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                rows.append(item)
    except OSError:
        return []
    return rows


def load_labels(workspace: Path) -> dict[str, dict[str, Any]]:
    """已标注项：key → {label, quote, suggestion, type, domain, ts}。"""
    labels: dict[str, dict[str, Any]] = {}
    for row in _read_jsonl(_rules_dir(Path(workspace)) / "labels.jsonl"):
        k = str(row.get("key") or "")
        if k:
            labels[k] = row
    return labels


def list_pending(workspace: Path, limit: int = 200) -> dict[str, Any]:
    """聚合待确认清单：同 quote+suggestion 合并计次，并带出已有标注。"""
    labels = load_labels(Path(workspace))
    merged: dict[str, dict[str, Any]] = {}
    for f in sorted(_proof_dir(Path(workspace)).glob("*_pending.jsonl")):
        for row in _read_jsonl(f):
            quote = str(row.get("quote") or "").strip()
            if not quote:
                continue
            suggestion = str(row.get("suggestion") or "").strip()
            k = key_of(quote, suggestion)
            item = merged.get(k)
            if item is None:
                item = {
                    "key": k,
                    "quote": quote,
                    "suggestion": suggestion,
                    "reason": str(row.get("reason") or ""),
                    "type": str(row.get("type") or ""),
                    "domain": str(row.get("domain") or "general"),
                    "confidence": str(row.get("confidence") or "likely"),
                    "pendingReason": str(row.get("pending_reason") or ""),
                    "count": 0,
                    "sources": [],
                }
                merged[k] = item
            item["count"] += 1
            src = str(row.get("source_file") or "")
            if src and src not in item["sources"]:
                item["sources"].append(src)
    items = list(merged.values())
    for it in items:
        lab = labels.get(it["key"])
        it["label"] = (lab or {}).get("label")
    # 未标注优先，其次出现次数多的优先
    items.sort(key=lambda x: (x["label"] is not None, -x["count"], x["domain"] != "professional"))
    labels_count = sum(1 for it in items if it["label"] is not None)
    return {
        "ok": True,
        "items": items[:limit],
        "total": len(items),
        "labeled": labels_count,
        "unlabeled": len(items) - labels_count,
    }


def label_item(
    workspace: Path, key: str, label: bool | None,
    quote: str = "", suggestion: str = "", type_: str = "", domain: str = "",
) -> dict[str, Any]:
    """标注一条：label=True 真错 / False 误报 / None 撤销标注。"""
    path = _rules_dir(Path(workspace)) / "labels.jsonl"
    labels = load_labels(Path(workspace))
    if label is None:
        labels.pop(key, None)
    else:
        labels[key] = {
            "key": key, "label": bool(label), "quote": quote, "suggestion": suggestion,
            "type": type_, "domain": domain, "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        "\n".join(json.dumps(v, ensure_ascii=False) for v in labels.values()) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)
    return {"ok": True, "key": key, "label": label, "labeled": len(labels)}


def build_rules(workspace: Path) -> dict[str, Any]:
    """把标注固化为规则 + 白名单；返回统计。"""
    ws = Path(workspace)
    labels = load_labels(ws)
    rules: list[dict[str, Any]] = []
    whitelist: list[str] = []
    for row in labels.values():
        quote = str(row.get("quote") or "").strip()
        suggestion = str(row.get("suggestion") or "").strip()
        if not quote:
            continue
        if row.get("label") is True and suggestion and suggestion != quote:
            rules.append({
                "quote": quote,
                "replacement": suggestion,
                "type": str(row.get("type") or ""),
                "domain": str(row.get("domain") or "general"),
            })
        elif row.get("label") is False:
            whitelist.append(quote)
    rdir = _rules_dir(ws)
    (rdir / "rules.json").write_text(
        json.dumps({"generated": time.strftime("%Y-%m-%d %H:%M:%S"), "rules": rules},
                   ensure_ascii=False, indent=2),
        encoding="utf-8")
    (rdir / "whitelist.json").write_text(
        json.dumps({"generated": time.strftime("%Y-%m-%d %H:%M:%S"), "quotes": whitelist},
                   ensure_ascii=False, indent=2),
        encoding="utf-8")
    md = ["# 文档纠错规则集", "",
          f"- 生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
          f"- 替换规则：**{len(rules)}** 条（真错，审校时直接判确定并自动修订）",
          f"- 保护词：**{len(whitelist)}** 条（误报，以后不再提示）", "",
          "## 替换规则", ""]
    if rules:
        md += ["| 原文 | 建议 | 类型 | 领域 |", "|---|---|---|---|"]
        md += [f"| {r['quote']} | {r['replacement']} | {r['type']} | "
               f"{'专业' if r['domain'] == 'professional' else '通用'} |" for r in rules]
    else:
        md.append("（暂无）")
    md += ["", "## 保护词（误报白名单）", ""]
    md += [f"- {q}" for q in whitelist] or ["（暂无）"]
    (rdir / "rules.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    return {"ok": True, "rules": len(rules), "whitelist": len(whitelist),
            "rulesPath": str(rdir / "rules.json")}


def load_active(workspace: Path) -> tuple[dict[str, dict[str, str]], set[str]]:
    """审校时加载：返回 (规则 quote→{replacement,type,domain}, 保护词集合)。"""
    rdir = _rules_dir(Path(workspace))
    rules: dict[str, dict[str, str]] = {}
    whitelist: set[str] = set()
    try:
        data = json.loads((rdir / "rules.json").read_text(encoding="utf-8"))
        for r in data.get("rules") or []:
            if isinstance(r, dict) and r.get("quote") and r.get("replacement"):
                rules[str(r["quote"])] = {
                    "replacement": str(r["replacement"]),
                    "type": str(r.get("type") or "规则"),
                    "domain": str(r.get("domain") or "general"),
                }
    except (OSError, json.JSONDecodeError):
        pass
    try:
        data = json.loads((rdir / "whitelist.json").read_text(encoding="utf-8"))
        whitelist = {str(q) for q in (data.get("quotes") or []) if q}
    except (OSError, json.JSONDecodeError):
        pass
    return rules, whitelist


def get_rule_file(workspace: Path, name: str) -> Path | None:
    """下载 rules.json / whitelist.json / rules.md。"""
    if name not in ("rules.json", "whitelist.json", "rules.md"):
        return None
    f = _rules_dir(Path(workspace)) / name
    return f if f.is_file() else None
