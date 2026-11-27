"""模型档案（P3+）：用户级「常用模型」清单，可保存多个自定义端点，下次直接选用。

## 存储
独立文件 ``~/.vibe/model_profiles.json``（可用 ``VIBE_MODEL_PROFILES`` 覆盖路径），
不塞进 settings.json —— settings.json 的键有严格白名单与「空串=不改」语义，
档案是数组结构、且各档案自带密钥，混在一起会让读写规则互相污染。

## 纪律
- 原子写（临时文件 + ``os.replace``）；坏文件 / 坏条目逐条忽略，绝不拦启动。
- 密钥只在本机落盘；对外视图（``public_view``）**只回掩码**，绝不回明文。
- 档案 ID 由 ``base_url + model`` 派生：同一端点同一模型恒为同一条，重复保存即更新。
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

_MAX_PROFILES = 50


def profiles_path() -> Path:
    override = (os.environ.get("VIBE_MODEL_PROFILES") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".vibe" / "model_profiles.json"


def _profile_id(base_url: str, model: str) -> str:
    raw = f"{(base_url or '').rstrip('/')}|{model or ''}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:12]


def _clean(entry: Any) -> dict[str, Any] | None:
    """单条档案清洗：model 与 base_url 必填，其余补默认。"""
    if not isinstance(entry, dict):
        return None
    model = str(entry.get("model") or "").strip()
    base_url = str(entry.get("base_url") or entry.get("baseUrl") or "").strip().rstrip("/")
    if not model or not base_url:
        return None
    name = str(entry.get("name") or "").strip()[:40]
    return {
        "id": _profile_id(base_url, model),
        "name": name or model,
        "model": model,
        "base_url": base_url,
        "api_key": str(entry.get("api_key") or entry.get("apiKey") or "").strip(),
    }


def load_profiles() -> list[dict[str, Any]]:
    """读全部档案；读不到 / 坏 JSON 回空列表。"""
    try:
        raw = json.loads(profiles_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    items = raw.get("profiles") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        clean = _clean(item)
        if clean is None or clean["id"] in seen:
            continue
        seen.add(clean["id"])
        result.append(clean)
        if len(result) >= _MAX_PROFILES:
            break
    return result


def save_profiles(profiles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """整体落盘（清洗 + 去重 + 截断）。"""
    cleaned: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in profiles:
        c = _clean(item)
        if c is None or c["id"] in seen:
            continue
        seen.add(c["id"])
        cleaned.append(c)
        if len(cleaned) >= _MAX_PROFILES:
            break
    target = profiles_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(
        json.dumps({"version": 1, "profiles": cleaned}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp, target)
    return cleaned


def upsert_profile(model: str, base_url: str, api_key: str, name: str = "") -> list[dict[str, Any]]:
    """把「当前生效配置」存为档案：同 id 更新，不同则新增（上限 50，最旧的先淘汰）。"""
    cleaned = _clean({"model": model, "base_url": base_url, "api_key": api_key, "name": name})
    if cleaned is None:
        return load_profiles()
    profiles = load_profiles()
    for i, p in enumerate(profiles):
        if p["id"] == cleaned["id"]:
            # 留空密钥 = 保持原值；名字留空 = 保持原名。
            if not cleaned["api_key"]:
                cleaned["api_key"] = p.get("api_key", "")
            if not name.strip():
                cleaned["name"] = p.get("name") or cleaned["name"]
            profiles[i] = cleaned
            break
    else:
        profiles.append(cleaned)
    return save_profiles(profiles[-_MAX_PROFILES:])


def find_profile(profile_id: str) -> dict[str, Any] | None:
    for p in load_profiles():
        if p["id"] == profile_id:
            return p
    return None


def mask_key(key: str) -> str:
    """只回末 4 位（与 server._mask_key 同口径，缩短版）。"""
    if not key:
        return ""
    if len(key) <= 8:
        return "*" * len(key)
    return f"{key[:4]}…{key[-4:]}"


def public_view(active_model: str = "", active_base_url: str = "") -> list[dict[str, Any]]:
    """给界面的档案视图：不含明文密钥。"""
    active_id = _profile_id(active_base_url, active_model)
    return [
        {
            "id": p["id"],
            "name": p["name"],
            "model": p["model"],
            "baseUrl": p["base_url"],
            "apiKeyMasked": mask_key(p.get("api_key", "")),
            "apiKeySet": bool(p.get("api_key")),
            "active": p["id"] == active_id,
        }
        for p in load_profiles()
    ]


__all__ = [
    "profiles_path",
    "load_profiles",
    "save_profiles",
    "upsert_profile",
    "find_profile",
    "public_view",
]
