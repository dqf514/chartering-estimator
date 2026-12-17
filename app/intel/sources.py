# -*- coding: utf-8 -*-
"""取数层统一接口。

核心约定（对应记忆里「缺口要显式标注，别让估算值冒充实测价」）：
每个数据源的返回值都必须带 provenance 与 is_estimate 标记。
抓取失败**返回失败**，绝不静默回退到一个假装是实测的数字。
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from ..model import Provenance, SourceNote

CACHE_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "cache"
CACHE_TTL_SECONDS = 6 * 3600  # 6 小时内不重复抓


@dataclass
class FetchResult:
    """一次取数的结果。"""

    key: str
    label: str
    ok: bool
    value: Any = None
    unit: str = ""
    provenance: Provenance = Provenance.DEFAULT
    source_name: str = ""
    source_url: str = ""
    fetched_at: Optional[datetime] = None
    note: str = ""
    is_estimate: bool = False
    confidence: Optional[float] = None
    error: str = ""
    cached: bool = False

    def to_note(self) -> SourceNote:
        return SourceNote(
            key=self.key,
            label=self.label,
            value=self.value,
            unit=self.unit,
            provenance=self.provenance,
            source_name=self.source_name,
            source_url=self.source_url,
            fetched_at=self.fetched_at,
            note=self.note,
            confidence=self.confidence,
            is_estimate=self.is_estimate,
        )

    def badge(self) -> str:
        """界面用的标记。"""
        if not self.ok:
            return "✗ 取数失败"
        if self.is_estimate:
            return "⚠ 参考价"
        if self.provenance == Provenance.FETCHED:
            return "✓ 实测"
        if self.provenance == Provenance.AI:
            return "◐ AI 推断"
        return "· 基准"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def cache_get(
    key: str, ttl: int = CACHE_TTL_SECONDS, *, allow_stale: bool = False
) -> Optional[dict]:
    """读缓存。

    allow_stale=True：过期缓存也返回（带 _stale/_age 标记），
    用于首屏「缓存优先」渲染 —— 断网或慢网时页面不联网干等。
    调用方应在 note 里如实标注「旧数据」。
    """
    p = CACHE_DIR / f"{key}.json"
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    age = time.time() - data.get("_ts", 0)
    if age > ttl:
        if not allow_stale:
            return None
        data["_stale"] = True
        data["_age"] = age
    data["_cached"] = True
    return data


def stale_note(c: dict, base: str = "") -> str:
    """给过期缓存条目生成如实的说明文字。"""
    age_h = (c.get("_age") or 0) / 3600.0
    if age_h < 48:
        ago = f"{age_h:.0f} 小时前"
    else:
        ago = f"{age_h / 24:.0f} 天前"
    tag = f"缓存已过期（{ago}），显示旧值"
    return f"{base}；{tag}" if base else tag


def cache_put(key: str, payload: dict) -> None:
    """写缓存。"""
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        payload["_ts"] = time.time()
        (CACHE_DIR / f"{key}.json").write_text(
            json.dumps(payload, ensure_ascii=False, default=str), encoding="utf-8"
        )
    except OSError:
        pass


def fail(key: str, label: str, error: str, **kw) -> FetchResult:
    """构造一个失败结果。抓取失败就走这里，不伪造数据。"""
    return FetchResult(key=key, label=label, ok=False, error=error, **kw)


def ok(
    key: str,
    label: str,
    value: Any,
    *,
    unit: str = "",
    source_name: str = "",
    source_url: str = "",
    provenance: Provenance = Provenance.FETCHED,
    is_estimate: bool = False,
    note: str = "",
    confidence: Optional[float] = None,
) -> FetchResult:
    return FetchResult(
        key=key,
        label=label,
        ok=True,
        value=value,
        unit=unit,
        provenance=provenance,
        source_name=source_name,
        source_url=source_url,
        fetched_at=_now(),
        note=note,
        is_estimate=is_estimate,
        confidence=confidence,
    )


# 通用 HTTP GET，带重试与超时。
def http_get(
    url: str,
    *,
    headers: Optional[dict] = None,
    params: Optional[dict] = None,
    timeout: int = 25,
    retries: int = 2,
) -> tuple[Optional[str], str]:
    """返回 (文本, 错误)。失败时文本为 None。"""
    import requests

    last = ""
    for attempt in range(retries + 1):
        try:
            r = requests.get(url, headers=headers, params=params, timeout=timeout)
            if r.status_code == 200:
                r.encoding = r.apparent_encoding or "utf-8"
                return r.text, ""
            last = f"HTTP {r.status_code}"
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
        if attempt < retries:
            time.sleep(1.5 * (attempt + 1))
    return None, last