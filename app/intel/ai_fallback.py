# -*- coding: utf-8 -*-
"""AI 判断兜底层。

用途：补那些**没有免费公开数据源**的判断项 —— 港口装卸率、船龄折价、
市场运价区间、战争风险溢价建议。

铁律（对应记忆里的要求）：
  - AI 给的每一项都必须带 `reason`（理由）和 `confidence`（置信度）
  - 一律标 provenance=AI、is_estimate=True
  - 报价单底部集中列出，供人工确认或覆盖
  - AI 不可用时静默降级到内置基准，绝不让报价算不出来
"""
from __future__ import annotations

from datetime import date
from typing import Optional

from ..model import Provenance, SourceNote, Voyage
from .llm import chat_completion, extract_json, is_enabled

SYSTEM_PROMPT = """你是干散货/干杂货租船市场的资深运价分析师，服务于一家经营 Panamax 为主船队的船东。

你的任务是对给定的航次做**经验性判断**，补全那些没有公开数据源的参数。

严格遵守：
1. 每一项判断必须给出 `reason`（简要理由）和 `confidence`（0~1 的置信度）。
2. 不确定就调低 confidence，不要编造精确数字。
3. 用中文回答，只输出 JSON，不要任何解释性文字或代码围栏。
4. **reason 字段控制在 40 字以内**，不要展开论述 —— 输出过长会被截断。
5. 只分析本航次真正有货量装卸的港口，纯加油/换班挂靠不必给装卸率。

输出 JSON 结构：
{
  "port_productivity": [
    {"port": "港口名", "load_rate_mt_day": 数字, "reason": "...", "confidence": 0.0}
  ],
  "vessel_age_discount_pct": {
    "value": 数字(百分比，负数表示折价), "reason": "...", "confidence": 0.0
  },
  "market_freight_range": {
    "low": 数字, "high": 数字, "unit": "美元/吨", "reason": "...", "confidence": 0.0
  },
  "war_risk_note": {
    "level": "低|中|高", "reason": "...", "confidence": 0.0
  },
  "overall_risk_notes": ["风险点1", "风险点2"]
}"""


def _build_prompt(v: Voyage, context: Optional[dict] = None) -> str:
    context = context or {}
    cargo_desc = "; ".join(
        f"{c.cargo} {c.rt:,.0f}计费吨 {c.load_port}→{c.disch_port} 运价${c.freight}"
        for c in v.cargo_lines
        if c.rt > 0
    )
    ports_desc = ", ".join(
        f"{p.name}(距{p.distance_nm:.0f}nm,装卸率{p.ld_rate or '未填'})"
        for p in v.port_calls
        if p.name
    )
    age = date.today().year - v.vessel.built_year

    lines = [
        f"航次：{v.name}",
        f"船：{v.vessel.name} {v.vessel.dwt:,.0f} DWT，{v.vessel.built_year}年建造（船龄 {age} 年）",
        f"货物：{cargo_desc or '（未填）'}",
        f"港口挂靠：{ports_desc or '（未填）'}",
        f"航次天数（模型算出）：{context.get('total_days', '未知')}",
        f"TCE（模型算出）：${context.get('tce', 0):,.0f}/天",
        f"盈亏平衡运价：${context.get('breakeven', 0):,.2f}/吨",
    ]
    if context.get("bdi"):
        lines.append(f"当前 BDI：{context['bdi']:.0f} 点")
    if context.get("brent"):
        lines.append(f"当前布伦特：${context['brent']:.2f}/桶")
    if context.get("bunker_fetched"):
        lines.append(f"实测加油港油价：{context['bunker_fetched']}")

    lines.append("")
    lines.append(
        "请判断：各港口实际装卸率、这条船因船龄应打的折价百分比、"
        "该航线该货种的当前市场运价区间、以及战争/地缘政治风险等级。"
    )
    return "\n".join(lines)


def analyze(
    v: Voyage,
    res_result: Optional[object] = None,
    context: Optional[dict] = None,
    db=None,
) -> tuple[Optional[dict], str]:
    """让 AI 做经验判断。返回 (结果dict, 错误)。

    db 参数：走「设置」页配置的 LLM 条目（支持多条目冗余）。
    不传 db 时退回旧的 .env 单端点配置 —— 保持向后兼容。
    """
    import os

    if os.environ.get("LLM_OFF", "").lower() in ("1", "true", "yes"):
        return None, "已设 LLM_OFF=1，AI 功能关闭，降级为内置基准"

    ctx = dict(context or {})
    if res_result is not None:
        ctx.setdefault("total_days", round(getattr(res_result, "total_days", 0), 1))
        ctx.setdefault("tce", round(getattr(res_result, "tce", 0), 0))
        ctx.setdefault("breakeven", round(getattr(res_result, "breakeven", 0), 2))

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": _build_prompt(v, ctx)},
    ]

    if db is not None:
        from ..llm_admin import chat_with_fallback

        # 推理型模型会先输出大量 reasoning_content 再给正文，
        # 预算给小了 JSON 会被截断（实测 2500 不够）。
        content, err = chat_with_fallback(db, messages, max_tokens=16000)
    else:
        if not is_enabled():
            return None, "LLM 未启用（未配置 Key 或设了 LLM_OFF=1），已降级为内置基准"
        content, err = chat_completion(messages, max_tokens=16000)

    if err:
        return None, err

    data = extract_json(content or "")
    if not data:
        return None, f"AI 回复无法解析为 JSON：{(content or '')[:120]}"
    return data, ""


def baseline_port_rates(v: Voyage) -> list[SourceNote]:
    """从主数据库读港口装卸率基准。

    装卸率没有免费公开源，这些值是用户自己维护的经验值。
    数据库不可用时返回空列表 —— 不猜测、不伪造。
    """
    notes = []

    rates: dict[str, float] = {}
    try:
        from sqlalchemy import select

        from .. import db as database, models

        with database.session_scope() as db:
            for p in db.scalars(select(models.Port)):
                if p.name and p.load_rate:
                    rates[p.name.strip().lower()] = p.load_rate
    except Exception:  # noqa: BLE001  数据库未初始化时静默降级
        return notes

    for p in v.port_calls:
        if not p.name:
            continue
        known = rates.get(p.name.strip().lower())
        if known is None:
            continue
        notes.append(
            SourceNote(
                key=f"ld_rate_{p.name.lower()}",
                label=f"装卸率 @{p.name}",
                value=known,
                unit="吨/天",
                provenance=Provenance.BASELINE,
                source_name="主数据 · 港口",
                note="来自用户在主数据页维护的港口装卸率",
            )
        )
    return notes


def age_discount(v: Voyage) -> tuple[float, str]:
    """船龄折价的经验规则（AI 不可用时的兜底）。

    这不是实测数据，是行业常识性的保守估计，所以标 is_estimate。
    """
    age = date.today().year - v.vessel.built_year
    if age <= 3:
        return 0.0, f"船龄 {age} 年，属新船，不打折"
    if age <= 8:
        return -1.5, f"船龄 {age} 年，中龄船，建议折价 1.5%"
    if age <= 15:
        return -3.5, f"船龄 {age} 年，偏老，建议折价 3.5%"
    return -6.0, f"船龄 {age} 年，老船，建议折价 6%（部分货主/租家有船龄限制）"


def notes_from_ai(data: dict) -> list[SourceNote]:
    """把 AI 结果转成带标注的来源条目。"""
    notes: list[SourceNote] = []

    for p in data.get("port_productivity") or []:
        rate = p.get("load_rate_mt_day")
        if not isinstance(rate, (int, float)):
            continue
        notes.append(
            SourceNote(
                key=f"ai_ld_{p.get('port','')}",
                label=f"装卸率 @{p.get('port','')}",
                value=float(rate),
                unit="吨/天",
                provenance=Provenance.AI,
                source_name="AI 判断",
                note=p.get("reason", ""),
                confidence=float(p.get("confidence") or 0.5),
                is_estimate=True,
            )
        )

    age = data.get("vessel_age_discount_pct")
    if isinstance(age, dict) and isinstance(age.get("value"), (int, float)):
        notes.append(
            SourceNote(
                key="ai_age_discount",
                label="船龄折价",
                value=float(age["value"]),
                unit="%",
                provenance=Provenance.AI,
                source_name="AI 判断",
                note=age.get("reason", ""),
                confidence=float(age.get("confidence") or 0.5),
                is_estimate=True,
            )
        )

    mkt = data.get("market_freight_range")
    if isinstance(mkt, dict):
        lo, hi = mkt.get("low"), mkt.get("high")
        if isinstance(lo, (int, float)) and isinstance(hi, (int, float)):
            notes.append(
                SourceNote(
                    key="ai_market_range",
                    label="市场运价区间",
                    value=f"{lo:,.1f} ~ {hi:,.1f}",
                    unit=mkt.get("unit", "美元/吨"),
                    provenance=Provenance.AI,
                    source_name="AI 判断",
                    note=mkt.get("reason", ""),
                    confidence=float(mkt.get("confidence") or 0.4),
                    is_estimate=True,
                )
            )

    war = data.get("war_risk_note")
    if isinstance(war, dict):
        notes.append(
            SourceNote(
                key="ai_war_risk",
                label="战争风险",
                value=war.get("level", "未知"),
                provenance=Provenance.AI,
                source_name="AI 判断",
                note=war.get("reason", ""),
                confidence=float(war.get("confidence") or 0.5),
                is_estimate=True,
            )
        )

    return notes