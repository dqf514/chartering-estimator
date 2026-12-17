# -*- coding: utf-8 -*-
"""粘贴文本 → 结构化字段。

场景：货主/代理的货源信息通常来自邮件、微信、fixture recap，
格式五花八门。用户把原文粘进来，AI 抽取成表单字段。

**关键设计**（照搬 Maritime 的 llm_extract.py 经验）：
  - 给模型明确的字段白名单，**输出按白名单过滤** ——
    否则模型会凭空造出字段名，前端拿到一堆没用的键。
  - 无法确认的字段返回 null，**禁止编造运价和数量**。
  - 结果先预填并高亮，由用户确认后才写入数据库。

复用了 app/intel/llm.py 的 extract_json()（已能处理 ```json 围栏）。
"""
from __future__ import annotations

import re
from typing import Any, Optional

from .intel.llm import extract_json
from .llm_admin import chat_with_fallback

# 表单字段白名单。模型只能返回这些键。
CARGO_FIELDS = {
    "cargo": "货种",
    "mt": "实际吨",
    "rt": "计费吨",
    "freight": "运价",
    "comm": "佣金",
    "load_port": "装港",
    "disch_port": "卸港",
}

VOYAGE_FIELDS = {
    "name": "航线名",
    "vessel_name": "船名",
}

SYSTEM_PROMPT = """你是航运货盘信息抽取助手。用户会粘贴来自邮件、微信、fixture recap 等
非结构化文本的货源信息。你要把它抽取成结构化字段。

严格遵守：
1. **只能返回下面列出的字段，不要新增任何字段。**
2. **无法从原文确认的字段填 null。禁止编造运价、吨数、港口名。**
3. 数字不要带单位、千分位或货币符号（"USD 58.5/MT" → 58.5）。
4. **港口字段只写港口名本身**，不要带国家、地区或逗号
   （"Caofeidian, China" → "caofeidian"；不要写成 "caofeidian, china"）。
   港口名用小写。若原文确实有多个卸货港，取最主要的一个。
5. 只输出 JSON，不要 markdown 代码围栏，不要解释。

货品行字段：
  cargo(货种) mt(实际吨) rt(计费吨) freight(运价,美元/吨)
  comm(佣金,小数如0.05表示5%) load_port(装港) disch_port(卸港)

航线字段：
  name(航线名) vessel_name(船名)

输出格式：
{
  "cargo_lines": [ {字段...}, ... ],
  "voyage": { 字段... },
  "confidence": 0.0-1.0,
  "warnings": ["原文没写运价，已留空", ...]
}

如果原文有多批货，cargo_lines 返回多条。"""


def _clip(text: str, limit: int = 20000) -> str:
    return text[:limit] + ("\n...(已截断)" if len(text) > limit else "")


def _filter_allowed(parsed: dict) -> dict:
    """按白名单过滤，丢掉模型编造的字段。"""
    out: dict[str, Any] = {}

    lines_in = parsed.get("cargo_lines")
    if isinstance(lines_in, list):
        clean = []
        for item in lines_in:
            if not isinstance(item, dict):
                continue
            row = {}
            for k in CARGO_FIELDS:
                if k in item:
                    # 传字段键 k（不是中文标签）—— _coerce 按键判断是否数值字段
                    row[k] = _coerce(k, item[k])
            if any(v is not None for v in row.values()):
                clean.append(row)
        out["cargo_lines"] = clean

    v = parsed.get("voyage")
    if isinstance(v, dict):
        vv = {}
        for k in VOYAGE_FIELDS:
            if k in v and v[k] is not None:
                vv[k] = str(v[k]).strip()
        out["voyage"] = vv

    out["confidence"] = parsed.get("confidence")
    out["warnings"] = parsed.get("warnings") or []

    # 记录被丢弃的字段名，便于发现 prompt 与模型的不一致
    unknown: list[str] = []
    if isinstance(lines_in, list):
        for item in lines_in:
            if isinstance(item, dict):
                for k in item:
                    if k not in CARGO_FIELDS and k not in unknown:
                        unknown.append(k)
    out["unknown_fields_dropped"] = unknown
    return out


def _coerce(label: str, value: Any) -> Any:
    """按字段语义清洗。"""
    if value is None:
        return None

    numeric = {"mt", "rt", "freight", "comm"}
    if label in numeric:
        if isinstance(value, (int, float)):
            return float(value)
        s = str(value)
        # 原文写 "2.5%" 时要转成小数 0.025 ——
        # 否则会当成 2.5（250% 佣金），是会造成真实损失的数量级错误。
        is_percent = "%" in s
        s = re.sub(r"[^\d.\-]", "", s)
        if s in ("", "-", "."):
            return None
        try:
            n = float(s)
        except ValueError:
            return None
        return n / 100.0 if is_percent else n

    s = str(value).strip()
    if not s or s.lower() in ("null", "none", "n/a", "-", "未定", "tbd"):
        return None
    return s


def parse_pasted(
    db,
    text: str,
    *,
    extra_hint: str = "",
) -> tuple[Optional[dict], str]:
    """解析粘贴文本。返回 (结果, 错误)。"""
    if not text or not text.strip():
        return None, "粘贴内容为空"

    user_msg = _clip(text)
    if extra_hint:
        user_msg = f"补充说明：{extra_hint}\n\n原文：\n{_clip(text)}"

    content, err = chat_with_fallback(
        db,
        [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        max_tokens=4000,
    )
    if err:
        return None, err

    parsed = extract_json(content or "")
    if not parsed:
        return None, f"AI 返回无法解析为 JSON：{(content or '')[:120]}"

    return _filter_allowed(parsed), ""


def _port_aliases() -> dict[str, str]:
    """别名表：data/port_aliases.json（{"别名": "规范名"}，键小写）。

    反馈 #9（同港分裂：中文别名 vs 英文规范名各存一条）—— 中文别名属于
    **用户本地数据**，不进代码仓库（.gitignore 已排除该文件），
    文件不存在时整个机制静默失效，不影响任何现有行为。
    """
    global _ALIAS_CACHE
    if _ALIAS_CACHE is not None:
        return _ALIAS_CACHE
    _ALIAS_CACHE = {}
    try:
        import json

        from . import db as database

        p = database.DATA_DIR / "port_aliases.json"
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _ALIAS_CACHE = {
                    str(k).strip().lower(): str(val).strip()
                    for k, val in data.items()
                    if str(k).strip() and str(val).strip()
                }
    except Exception:  # noqa: BLE001
        _ALIAS_CACHE = {}
    return _ALIAS_CACHE


_ALIAS_CACHE: Optional[dict[str, str]] = None


def normalize_port(db, raw: str) -> str:
    """把模型给出的港口名对齐到主数据里的规范名。

    模型常带上国家/地区后缀（"port-alpha, china"）或用别名，
    而引擎的 SUMIF 是**精确匹配**，对不上就等于该港没有货量。
    这里优先匹配主数据里已登记的港口名。
    """
    if not raw:
        return raw
    s = str(raw).strip()

    try:
        from sqlalchemy import select

        from . import models

        known = list(db.scalars(select(models.Port))) if db else []
    except Exception:  # noqa: BLE001
        known = []

    low = s.lower()

    # 0) 本地别名表（中文/缩写 → 规范名），再按规范名对齐主数据
    alias = _port_aliases().get(low)
    if alias and alias.lower() != low:
        for p in known:
            if p.name and p.name.strip().lower() == alias.lower():
                return p.name
        return alias

    # 1) 完全一致
    for p in known:
        if p.name and p.name.strip().lower() == low:
            return p.name

    # 2) 去掉逗号后的国家/地区再比
    head = low.split(",")[0].strip()
    for p in known:
        if p.name and p.name.strip().lower() == head:
            return p.name

    # 3) 模型值里包含某个已登记港口名（取最长的，避免短名误配）
    matches = [
        p.name for p in known
        if p.name and len(p.name) > 2 and p.name.strip().lower() in low
    ]
    if matches:
        return max(matches, key=len)

    return s


def suggest_from_master(db, row: dict) -> dict:
    """用主数据补全解析结果里没有的字段（货种运价、港口装卸率）。

    只在字段为空时补，**不覆盖** AI 从原文抽到的值。
    """
    from . import models as m
    from sqlalchemy import select

    out = dict(row)

    cargo = (row.get("cargo") or "").strip()
    if cargo and (not row.get("freight") or row.get("comm") is None):
        ct = db.scalar(select(m.CargoType).where(m.CargoType.name == cargo))
        if ct:
            if not row.get("freight"):
                out["freight"] = ct.default_freight
            if row.get("comm") is None:
                out["comm"] = ct.default_comm

    for key in ("load_port", "disch_port"):
        raw = (row.get(key) or "").strip()
        if not raw:
            continue
        canon = normalize_port(db, raw)
        out[key] = canon
        p = db.scalar(select(m.Port).where(m.Port.name == canon))
        if p and p.load_rate:
            out[f"{key}_rate"] = p.load_rate

    return out