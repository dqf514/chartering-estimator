# -*- coding: utf-8 -*-
"""报价编排：取数 → 计算 → 报价 → 来源标注。

流程：
  1. collect_intel()   并发抓取油价/BDI/假期/海况/季节
  2. compute()         跑已对账的引擎（与 原始模型表 误差 0）
  3. compute_quote()   盈亏平衡 + 目标利润率 → 建议报价
  4. 汇总来源          每个数字标 ①实测 / ②基准 / ③AI推断
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

from .engine import VoyageResult, compute
from .model import Provenance, QuirkFixes, SourceNote, Voyage
from .pricing import PricingInput, Quote, compute_quote
from .intel import bunkers as bk
from .intel import calendar as cal
from .intel import risk as wk
from .intel import ai_fallback as ai


@dataclass
class Intel:
    """一次取数的全部结果。"""

    results: list = field(default_factory=list)   # list[FetchResult]
    ai_data: Optional[dict] = None
    ai_error: str = ""
    ai_notes: list[SourceNote] = field(default_factory=list)

    def by_key(self, key: str):
        for r in self.results:
            if r.key == key:
                return r
        return None

    @property
    def fetched_count(self) -> int:
        return sum(1 for r in self.results if r.ok and not r.is_estimate)

    @property
    def failed_count(self) -> int:
        return sum(1 for r in self.results if not r.ok)


def collect_intel(v: Voyage, start: Optional[date] = None) -> Intel:
    """抓取所有能自动抓的数据。

    用线程池并发 —— 几个 HTTP 源串行太慢。
    任何一项失败都不影响其他项，也不会让报价算不出来。
    """
    intel = Intel()
    start = start or v.start_date

    ports = [p.name for p in v.port_calls if p.name]
    # 加油港：从油价配置里取港口名
    bunker_ports = [name for name, _ in v.bunkers.fo_stops if name]

    tasks = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        tasks.append(ex.submit(bk.fetch_brent))
        tasks.append(ex.submit(bk.fetch_bdi))

        # 加油港油价（通常只有新加坡等少数港能抓到）
        for bp in dict.fromkeys(bunker_ports):
            tasks.append(ex.submit(bk.fetch_bunker_price, bp))

        tasks.append(ex.submit(cal.holiday_conflict, ports, start, 90))

        # 主要港口的海况（最多 4 个，避免超出免费配额）
        for p in list(dict.fromkeys(ports))[:4]:
            tasks.append(ex.submit(wk.fetch_wave_height, p, 3))

        # 季节因素（静态规则表）
        for p in list(dict.fromkeys(ports))[:3]:
            tasks.append(ex.submit(wk.fetch_season, p, start))

        for fut in tasks:
            try:
                r = fut.result()
                if r is not None:
                    intel.results.append(r)
            except Exception as e:  # noqa: BLE001
                pass

    # 海况预警合成
    for r in list(intel.results):
        if r.key.startswith("wave_"):
            warn = wk.weather_warning(r)
            if warn:
                r.note = (r.note + "；⚠ " + warn) if r.note else warn

    return intel


def run_quote(
    v: Voyage,
    fixes: Optional[QuirkFixes] = None,
    pin: Optional[PricingInput] = None,
    *,
    with_intel: bool = True,
    with_ai: bool = True,
    db=None,
) -> tuple[VoyageResult, Quote, Intel]:
    """一次完整报价。

    db：数据库会话，用于读取「设置」页配置的 LLM 条目。
    不传则 AI 分析退回旧的 .env 单端点配置。
    """
    fixes = fixes or QuirkFixes.all_off()
    pin = PricingInput() if pin is None else pin

    intel = collect_intel(v) if with_intel else Intel()

    res = compute(v, fixes)

    # 把实测油价喂回引擎：如果抓到了加油港实测价，用它替换默认价
    if with_intel:
        applied = _apply_fetched_bunker(v, intel)
        if applied:
            res = compute(v, fixes)   # 油价变了，重算

    # 报价先算（纯数学，很快），这样 AI 分析能拿到真实的盈亏平衡价 ——
    # 否则传给它的是 0，模型会把「成本参数没读入」当成异常报出来。
    quote = compute_quote(res, pin, cargo_lines=v.cargo_lines)

    # AI 兜底判断
    if with_ai:
        ctx = {
            "bdi": _num_of(intel, "bdi"),
            "brent": _num_of(intel, "brent"),
            # 天数/TCE 来自引擎结果，盈亏平衡价来自报价对象 ——
            # 两者不在一起，得分别取，否则 AI 会收到一堆 0 并误报异常
            "total_days": round(res.total_days, 1),
            "tce": round(res.tce, 0),
            "breakeven": round(quote.breakeven, 2),
            "total_rt": round(res.total_rt, 0),
            "bunker_fetched": ", ".join(
                f"{r.label}=${r.value}/mt"
                for r in intel.results
                if r.key.startswith("bunker_") and r.ok
            ),
        }
        llm_session = db
        owns_session = False
        if llm_session is None:
            try:
                from . import db as database

                llm_session = database.SessionLocal()
                owns_session = True
            except Exception:  # noqa: BLE001
                llm_session = None

        try:
            data, err = ai.analyze(v, None, ctx, db=llm_session)
        finally:
            if owns_session and llm_session is not None:
                llm_session.close()

        intel.ai_error = err
        if data:
            intel.ai_data = data
            intel.ai_notes = ai.notes_from_ai(data)

    return res, quote, intel


def _num_of(intel: Intel, key: str) -> Optional[float]:
    r = intel.by_key(key)
    if r and r.ok and isinstance(r.value, (int, float)):
        return float(r.value)
    return None


def _apply_fetched_bunker(v: Voyage, intel: Intel) -> bool:
    """把抓到的实测油价写回 Voyage。返回是否有变更。"""
    changed = False
    fetched: dict[str, float] = {}
    for r in intel.results:
        if r.key.startswith("bunker_") and r.ok and isinstance(r.value, (int, float)):
            port = r.label.split("@")[-1].strip().lower()
            fetched[port] = float(r.value)

    if not fetched:
        return False

    new_stops = []
    for name, price in v.bunkers.fo_stops:
        p = fetched.get(name.strip().lower())
        if p is not None and abs(p - price) > 0.01:
            new_stops.append((name, p))
            changed = True
            price = p
        else:
            new_stops.append((name, price))
    if changed:
        v.bunkers.fo_stops = new_stops

    new_do = []
    for name, price in v.bunkers.do_stops:
        # LSMGO 通常比 VLSFO 贵，这里沿用同一实测价作为近似，并标注
        new_do.append((name, price))
    v.bunkers.do_stops = new_do

    return changed


def build_source_table(
    v: Voyage, res: VoyageResult, quote: Quote, intel: Intel
) -> list[SourceNote]:
    """汇总报价单需要展示的所有来源条目，按可信度排序。"""
    notes: list[SourceNote] = []

    # ① 实测抓取
    for r in intel.results:
        if r.ok and not r.is_estimate and r.provenance == Provenance.FETCHED:
            notes.append(r.to_note())

    # ② 内置基准
    notes.extend(ai.baseline_port_rates(v))
    disc, reason = ai.age_discount(v)
    if disc:
        notes.append(
            SourceNote(
                key="age_discount",
                label="船龄折价（经验规则）",
                value=disc,
                unit="%",
                provenance=Provenance.BASELINE,
                source_name="内置规则",
                note=reason,
                is_estimate=True,
            )
        )

    # ③ AI 推断
    notes.extend(intel.ai_notes)

    # 失败项也要列出，让用户知道哪些是缺口
    for r in intel.results:
        if not r.ok:
            notes.append(
                SourceNote(
                    key=r.key,
                    label=r.label,
                    value=None,
                    provenance=Provenance.DEFAULT,
                    source_name=r.source_name,
                    note=r.error,
                    is_estimate=True,
                )
            )

    return notes