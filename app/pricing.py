# -*- coding: utf-8 -*-
"""报价策略：盈亏平衡 → 目标利润率 → 建议报价与区间。

用户选定的口径：
    盈亏平衡价 = 总成本 / 计费吨      （成本底线，低于此必亏）
    建议报价   = 盈亏平衡价 × (1 + 目标利润率)
    报价区间   = 建议报价 ± 波动带

关键设计：报价必须同时给出「盈亏平衡价」和「市场参考区间」，
让用户自己判断这个价在市场上有没有竞争力 —— 只给一个数字是不够的。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .engine import VoyageResult
from .model import Provenance, SourceNote


@dataclass
class PricingInput:
    """定价参数。"""

    target_margin_pct: float = 8.0     # 目标利润率（对成本）
    band_pct: float = 5.0              # 报价区间上下浮动
    market_low: Optional[float] = None  # 市场参考区间下限
    market_high: Optional[float] = None
    force_freight: Optional[float] = None  # 用户强制指定的报价（覆盖自动计算）


@dataclass
class Quote:
    """报价结果。"""

    # 量
    total_rt: float = 0.0
    total_cost: float = 0.0
    hire_cost: float = 0.0

    # 价格（美元/计费吨）
    breakeven: float = 0.0
    suggested: float = 0.0
    floor: float = 0.0        # 底线：至少覆盖成本
    low: float = 0.0
    high: float = 0.0

    # 按建议价成交时的效益
    revenue: float = 0.0
    revenue_net: float = 0.0
    avg_comm_pct: float = 0.0
    profit: float = 0.0
    tce: float = 0.0
    margin_pct: float = 0.0
    total_days: float = 0.0   # 航次天数（折算日收益等效值用）

    # 市场对比
    market_low: Optional[float] = None
    market_high: Optional[float] = None
    competitiveness: str = ""

    # 成本构成（供报价单展示）
    cost_breakdown: list[tuple[str, float]] = field(default_factory=list)

    # 风险提示
    warnings: list[str] = field(default_factory=list)

    def per_day_equivalent(self) -> float:
        """按建议价成交、扣佣后的日净收入等效值（$/天）。

        与租船费率对比用：日净收入高于租金率+日均成本才划算。
        注意与 tce（再扣燃油/使费/租船后的日利润）口径不同。
        （此前实现是写反的死代码：total_rt==0 时返回 revenue，否则 0。）
        """
        if self.total_days <= 0:
            return 0.0
        return self.revenue_net / self.total_days


def compute_quote(
    res: VoyageResult,
    pin: Optional[PricingInput] = None,
    voyage_days: float = 0.0,
    cargo_lines: Optional[list] = None,
) -> Quote:
    """由航次计算结果生成报价。

    cargo_lines 用于取加权平均佣金率 —— 报价是毛价，要折成净额才能算利润。
    """
    pin = pin or PricingInput()
    cargo_lines = cargo_lines or []
    q = Quote()

    q.total_rt = res.total_rt
    q.total_cost = res.total_cost
    q.total_days = res.total_days

    if res.total_rt <= 0:
        q.warnings.append("计费吨为 0，无法计算单位报价。请先填写货源。")
        return q

    # ---- 盈亏平衡价 ----
    # 必须把租船费算进去。租船常常占总成本 60%+，
    # 只算燃油+使费会把平衡价压低 40%，报出去的价直接亏损。
    #   盈亏平衡价 = (航次成本 + 租船费) / 计费吨
    q.hire_cost = res.hire_cost
    q.breakeven = (res.total_cost + res.hire_cost) / res.total_rt
    q.floor = q.breakeven   # 底线 = 平衡价，低于此必亏

    # ---- 佣金率（加权平均，来自货源明细） ----
    # 报价是毛价，实际结算要扣佣金，必须先算出来才能反解建议报价。
    gross_rt = sum(cl.rt for cl in cargo_lines) if cargo_lines else res.total_rt
    weighted_comm = 0.0
    if cargo_lines and gross_rt > 0:
        weighted_comm = sum(cl.rt * cl.comm for cl in cargo_lines) / gross_rt

    # ---- 建议报价 ----
    # 关键口径：佣金从**收入**里扣。如果只对平衡价加价 8%，
    # 扣完佣金实际利润率会低于 8%。所以反解毛价，
    # 让「扣佣后利润」正好等于目标利润率 —— 「目标 8%」才是真的 8%。
    #
    #   净收入 = (成本+租金) × (1+m)
    #   毛价   = 净收入 / ((1-佣金率) × 计费吨)
    comm_factor = 1 - weighted_comm
    if pin.force_freight is not None:
        q.suggested = pin.force_freight
    elif comm_factor > 0 and pin.target_margin_pct > -100:
        q.suggested = (
            (res.total_cost + res.hire_cost) * (1 + pin.target_margin_pct / 100.0)
            / comm_factor
            / res.total_rt
        )
    else:
        q.suggested = q.breakeven * (1 + pin.target_margin_pct / 100.0)

    # 区间
    q.low = q.suggested * (1 - pin.band_pct / 100.0)
    q.high = q.suggested * (1 + pin.band_pct / 100.0)

    # 按建议价成交时的效益
    q.revenue = q.suggested * res.total_rt
    q.revenue_net = q.revenue * (1 - weighted_comm)
    q.avg_comm_pct = weighted_comm * 100.0

    q.profit = q.revenue_net - res.total_cost - res.hire_cost
    q.tce = q.profit / res.total_days if res.total_days else 0.0
    q.margin_pct = (q.profit / q.revenue_net * 100.0) if q.revenue_net else 0.0

    # 成本构成（含租船费，合计 = 平衡价的分子）
    q.cost_breakdown = [
        ("燃油", res.bunker_cost),
        ("港口装卸费", res.port_da_total),
        ("航次使费", res.navi_cost_subtotal - res.port_da_total),
        ("货方费用", res.cargo_exp_subtotal),
        ("租船费", res.hire_cost),
    ]

    # 市场对比
    q.market_low = pin.market_low
    q.market_high = pin.market_high
    if pin.market_low is not None and pin.market_high is not None:
        if q.suggested < pin.market_low:
            q.competitiveness = "低于市场区间 —— 有竞争力，但需确认成本是否算足"
        elif q.suggested > pin.market_high:
            q.competitiveness = "高于市场区间 —— 可能失去订单，除非有差异化服务"
        else:
            q.competitiveness = "落在市场区间内 —— 具备竞争力"

    # 风险提示
    if res.total_days and res.total_days > 120:
        q.warnings.append(
            f"航次天数 {res.total_days:.1f} 天偏长，燃油与租金敞口大，"
            "建议加报价或锁定油价。"
        )
    if q.margin_pct < 5:
        q.warnings.append(
            f"利润率仅 {q.margin_pct:.1f}%，遇到港口拥堵或绕航就可能转亏。"
        )
    if res.profit < 0:
        q.warnings.append(
            f"按明细运价计算当前为亏损 {abs(res.profit):,.0f} 美元，"
            "此航次按现有运价不可接。"
        )

    return q


def source_notes(res: VoyageResult) -> list[SourceNote]:
    """把报价单需要标注来源的关键数字整理出来。"""
    notes = []
    for label, val in [
        ("净运费", res.net_freight),
        ("总成本", res.total_cost),
        ("航次天数", res.total_days),
        ("TCE", res.tce),
    ]:
        notes.append(
            SourceNote(
                key=label,
                label=label,
                value=round(val, 2),
                provenance=Provenance.BASELINE,
                source_name="原始模型表 模型",
                note="由已对账的引擎计算，与手工 Excel 一致",
            )
        )
    return notes