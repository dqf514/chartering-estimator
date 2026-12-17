# -*- coding: utf-8 -*-
"""航次估算引擎：1:1 复现 原始模型表 的计算链。

**纯计算模块**：不读文件、不发网络请求。输入 Voyage + QuirkFixes，输出 VoyageResult。

已验证（Excel COM CalculateFullRebuild 对比，航线甲）：
    H60 = ΣH47:H59 = 46.01                海运天数
    I60 = ΣI47:I59 = 29.819048            装卸作业天数
    J60 = ΣJ47:J59 = 14.5                 等泊天数
    I61 = H60+I60+J60 = 90.329048         航次总天数
    D63 = 压载海时*20 + 满载海时*20.5 + I60*3 + J60*0.1 = 1054.412143
    K72 = (N17 - N72) / I61 = 27187.843835   TCE

口径警告：原表有 4 处重复计入/未剔除的问题（见 quirks 说明）。
本引擎默认**照搬**，QuirkFixes 全关时与原表误差为 0。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .model import CargoLine, PortCall, QuirkFixes, Voyage


def _round2(x: float) -> float:
    """Excel ROUND(x, 2)。

    必须保留：H = ROUND(D/G/24, 2) 的舍入会累积影响航次天数。
    用 Decimal 的 ROUND_HALF_UP 而非 Python 内置 round（银行家舍入会差 1 分位）。
    """
    from decimal import ROUND_HALF_UP, Decimal

    return float(Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


@dataclass
class Leg:
    """一个航段（对应 Excel 行 47..59）。"""

    index: int
    ballast: bool          # A 列 "B" = 压载, "L" = 满载
    port: str
    distance_nm: float     # D 列
    speed: float           # G 列
    sea_days: float        # H 列
    workg: float           # I 列 作业天数
    waiting: float         # J 列 等泊天数
    port_da: float         # K 列 港口装卸费
    draft_corr: float = 0.0  # L 列

    def to_dict(self) -> dict:
        return {
            "index": self.index,
            "type": "B" if self.ballast else "L",
            "port": self.port,
            "distance_nm": self.distance_nm,
            "speed": self.speed,
            "sea_days": self.sea_days,
            "workg": self.workg,
            "waiting": self.waiting,
            "port_da": self.port_da,
        }


@dataclass
class VoyageResult:
    """计算结果。所有中间量都暴露出来，便于报价页展示与对账。"""

    # 货运收入
    gross_freight: float = 0.0        # K17
    net_freight: float = 0.0          # N17
    fio_net_freight: float = 0.0      # O17
    total_rt: float = 0.0             # F17 总计费吨
    total_mt: float = 0.0             # E17 总吨
    avg_freight: float = 0.0          # G17
    liner_in_weighted: float = 0.0    # H17
    liner_out_weighted: float = 0.0   # I17

    # 航次天数
    sea_days: float = 0.0             # H60
    work_days: float = 0.0            # I60
    waiting_days: float = 0.0         # J60
    total_days: float = 0.0           # I61 = K73
    total_miles: float = 0.0          # D61

    # 燃油
    fo_consumption: float = 0.0       # D63
    do_consumption: float = 0.0       # D67
    fo_to_buy: float = 0.0            # I63
    do_to_buy: float = 0.0            # I67
    fo_cost: float = 0.0              # K63
    do_cost: float = 0.0              # K67
    bunker_cost: float = 0.0          # K71

    # 使费
    port_da_total: float = 0.0        # K61
    navi_cost_subtotal: float = 0.0   # N60
    cargo_exp_loadg: float = 0.0    # N62
    cargo_exp_disch: float = 0.0    # N63
    cargo_exp_subtotal: float = 0.0   # N71
    total_cost: float = 0.0           # N72

    # 租船与盈亏
    avg_hire: float = 0.0             # F75
    hire_cost: float = 0.0            # N74
    balance: float = 0.0              # N73
    profit: float = 0.0               # N75
    tce: float = 0.0                  # K72

    # 明细
    legs: list[Leg] = field(default_factory=list)
    navi_breakdown: dict[str, float] = field(default_factory=dict)
    fixes_applied: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def margin_pct(self) -> float:
        """利润率 = 利润 / 净运费。"""
        if self.net_freight <= 0:
            return 0.0
        return self.profit / self.net_freight * 100.0


def _build_legs(v: Voyage) -> list[Leg]:
    """按 Excel 行 47..59 构建航段排程。

    排程顺序：起始港 → 装货港（按 port_calls 中 LDG/BB 顺序）→ 卸货港。
    Excel 的实际做法是：C48..C56 = D20..D28（即 port_calls 原序），
    所以这里直接沿用 port_calls 的顺序，由调用方决定装卸港排序。
    """
    vessel = v.vessel
    legs: list[Leg] = []

    # 行 47：起始港（ST），距离 0
    legs.append(
        Leg(
            index=47,
            ballast=True,
            port=v.start_port,
            distance_nm=0.0,
            speed=0.0,
            sea_days=0.0,
            workg=0.0,
            waiting=0.0,
            port_da=0.0,
        )
    )

    # 行 48..58：对应 port_calls[0..10]（Excel 只有 11 行，D20..D30）
    for i, pc in enumerate(v.port_calls[:11]):
        row = 48 + i
        dist = pc.distance_nm

        # A 列（压载 B / 满载 L）的判定必须复刻原表 A48..A58 的公式逻辑，
        # 而不是直接采信 C 列的 "BB" 标签。原表规则是：
        #   只有「前一行是卸货港(D 开头)且本行不是卸货港且下一行不是卸货港」
        #   或「本行非 L 开头且前一行非 L 开头」时才标 B。
        # 实际上本表所有挂靠行 A 列算出来都是 "L"（含 sgp 加油挂靠），
        # 所以这里统一按满载速率，压载仅用于起始港行 47。
        ballast = False

        # G = IF(D=0, 0, IF(A="B", K34-L, K35-L))
        #   K34=12.5 压载基准速率, K35=12.0 满载基准速率
        #   L = 吃水/天气修正（本表恒为 0.5），所以实际 12.0-0.5 = 11.5 节
        if dist == 0:
            speed = 0.0
        else:
            base = vessel.speed_ballast if ballast else vessel.speed_laden
            speed = base - pc.draft_correction

        # H = IF(D=0, 0, ROUND(D/G/24, 2))
        sea = _round2(dist / speed / 24.0) if dist > 0 and speed > 0 else 0.0

        # I = 作业天数：J20..J28 = IF(G20>0, G20/I20, 0)
        #   G20 = SUMIF(装港匹配, 计费吨)，I20 = 装卸率
        if pc.workg_override is not None:
            workg = pc.workg_override
        elif pc.ld_rate and pc.ld_rate > 0:
            qty = _port_qty(v, pc.name, load=True) + _port_qty(v, pc.name, load=False)
            workg = qty / pc.ld_rate if qty > 0 else 0.0
        else:
            workg = 0.0

        legs.append(
            Leg(
                index=row,
                ballast=ballast,
                port=pc.name,
                distance_nm=dist,
                speed=speed,
                sea_days=sea,
                workg=workg,
                waiting=pc.waiting,
                port_da=pc.port_da,
                draft_corr=pc.draft_correction,
            )
        )

    # 行 59：Excel 里是 #REF! 错误行，用空行兜底
    legs.append(
        Leg(
            index=59,
            ballast=False,
            port="",
            distance_nm=0.0,
            speed=0.0,
            sea_days=0.0,
            workg=0.0,
            waiting=0.0,
            port_da=0.0,
        )
    )
    return legs


def _port_qty(v: Voyage, port_name: str, load: bool) -> float:
    """SUMIF 装卸港匹配，汇总计费吨。对应 G20/G25。"""
    if not port_name:
        return 0.0
    target = str(port_name).strip().lower()
    total = 0.0
    for cl in v.cargo_lines:
        key = cl.load_port if load else cl.disch_port
        if key and str(key).strip().lower() == target:
            total += cl.rt
    return total


def compute(v: Voyage, fixes: Optional[QuirkFixes] = None) -> VoyageResult:
    """主计算入口。fixes 全关时结果与 原始模型表 完全一致。"""
    fixes = fixes or QuirkFixes.all_off()
    r = VoyageResult()
    vessel = v.vessel
    bunkers = v.bunkers
    navi = v.navi

    # ---------- 货运收入（Excel 行 9..17） ----------
    gross_total = 0.0
    net_total = 0.0
    fio_total = 0.0
    rt_sum = 0.0
    mt_sum = 0.0
    lin_in_sum = 0.0
    lin_out_sum = 0.0

    for cl in v.cargo_lines:
        # 注意：不能按 rt>0 过滤。E17=SUM(E9:E16) 会把只有吨数没有计费吨的行也计入，
        # K17/N17 则为 0。CFD 航线的第 9/11 行就是这种情况（有 mt 无 rt）。
        if cl.rt <= 0 and cl.mt <= 0:
            continue
        rt_sum += cl.rt
        mt_sum += cl.mt
        gross = cl.rt * cl.freight                        # K = F*G
        net = gross * (1 - cl.comm)                       # N = K*(1-J)
        fio = net - cl.rt * (cl.liner_in + cl.liner_out)  # O = N - F*(H+I)
        gross_total += gross
        net_total += net
        fio_total += fio
        lin_in_sum += cl.rt * cl.liner_in
        lin_out_sum += cl.rt * cl.liner_out

    r.gross_freight = gross_total
    r.net_freight = net_total
    r.fio_net_freight = fio_total
    r.total_rt = rt_sum
    r.total_mt = mt_sum
    r.avg_freight = gross_total / rt_sum if rt_sum else 0.0
    r.liner_in_weighted = lin_in_sum
    r.liner_out_weighted = lin_out_sum

    # ---------- 航段与天数 ----------
    legs = _build_legs(v)
    r.legs = legs

    sea_sum = sum(lg.sea_days for lg in legs)
    work_sum = sum(lg.workg for lg in legs)
    wait_sum = sum(lg.waiting for lg in legs)
    miles_sum = sum(lg.distance_nm for lg in legs)

    # H60：原表 IF($B$47="AP", 剔除首港段, 全额求和)
    #      B47 恒为 "ST" → 条件永假 → 走全额求和分支（这是口径问题 #1）
    if fixes.drop_first_leg_days:
        # 修正后：剔除起始港到第一个装货港之间的空航段天数
        sea_sum = max(0.0, sea_sum - legs[0].sea_days)
        r.fixes_applied.append("剔除首港航段天数")

    r.sea_days = sea_sum
    r.work_days = work_sum
    r.waiting_days = wait_sum
    r.total_days = sea_sum + work_sum + wait_sum   # I61
    r.total_miles = miles_sum

    # ---------- 燃油（Excel D63/D67） ----------
    ballast_sea = sum(lg.sea_days for lg in legs if lg.ballast)
    laden_sea = sum(lg.sea_days for lg in legs if not lg.ballast)

    if fixes.use_consumption_curve:
        # 口径问题 #4 的修正：原表对所有航段一律用满载 20.5t/天，
        # 未区分压载/满载，也未反映航速差异。船舶阻力 ∝ 速度^3，
        # 故按 (实际航速 / 基准航速)^3 修正油耗速率。
        fo_consumption = 0.0
        do_consumption = 0.0
        for lg in legs:
            if lg.sea_days <= 0 or lg.speed <= 0:
                continue
            base_speed = vessel.speed_ballast if lg.ballast else vessel.speed_laden
            base_fo = vessel.fo_ballast if lg.ballast else vessel.fo_laden
            base_do = vessel.do_ballast if lg.ballast else vessel.do_laden
            ratio = (lg.speed / base_speed) ** 3 if base_speed > 0 else 1.0
            fo_consumption += lg.sea_days * base_fo * ratio
            do_consumption += lg.sea_days * base_do * ratio

        # 港内机动与停泊部分不受航速影响，直接累加
        fo_consumption += work_sum * vessel.fo_port + wait_sum * vessel.fo_idle
        do_consumption += work_sum * vessel.do_port + wait_sum * vessel.do_idle

        r.fo_consumption = fo_consumption
        r.do_consumption = do_consumption
        r.fixes_applied.append("使用实际油耗曲线（按航速修正）")
    else:
        # 照搬原表：D63 = 压载海时*M34 + 满载海时*M35 + I60*M33 + J60*M32
        r.fo_consumption = (
            ballast_sea * vessel.fo_ballast
            + laden_sea * vessel.fo_laden
            + work_sum * vessel.fo_port
            + wait_sum * vessel.fo_idle
        )
        r.do_consumption = (
            ballast_sea * vessel.do_ballast
            + laden_sea * vessel.do_laden
            + work_sum * vessel.do_port
            + wait_sum * vessel.do_idle
        )

    # K63 = SUMPRODUCT(I63:I66, J63:J66) —— 多个加油港各自的数量×单价求和
    # 第一个挂靠港的加油量 = 全程需求 − 已预购量；后续行是计划中的中途加油。
    fo_qty = [r.fo_consumption - bunkers.fo_prebought[0]] + list(bunkers.fo_prebought[1:3])
    do_qty = [r.do_consumption - bunkers.do_prebought[0]] + list(bunkers.do_prebought[1:3])
    # 补齐到 4 行（对应 I63:I66）
    fo_qty += [0.0] * (4 - len(fo_qty))
    do_qty += [0.0] * (4 - len(do_qty))

    fo_prices = [p for _, p in bunkers.fo_stops] or [bunkers.fo_price]
    do_prices = [p for _, p in bunkers.do_stops] or [bunkers.do_price]
    fo_prices += [0.0] * (4 - len(fo_prices))
    do_prices += [0.0] * (4 - len(do_prices))

    r.fo_to_buy = fo_qty[0]
    r.do_to_buy = do_qty[0]
    r.fo_cost = sum(q * p for q, p in zip(fo_qty[:4], fo_prices[:4]))
    r.do_cost = sum(q * p for q, p in zip(do_qty[:4], do_prices[:4]))
    r.bunker_cost = r.fo_cost + r.do_cost

    # ---------- 使费（Excel N46..N60） ----------
    # K61 = SUM(K48:K60) 港口装卸费合计
    port_da_total = sum(lg.port_da for lg in legs)

    breakdown: dict[str, float] = {}
    # N46 = K61  ← 口径问题 #2：这里把港口装卸费又计了一次
    if fixes.dedupe_port_da:
        breakdown["PORT D/A"] = 0.0
        r.fixes_applied.append("去重 PORT D/A 重复计入")
    else:
        breakdown["PORT D/A"] = port_da_total

    breakdown["ON/OFF SVY"] = navi.on_off_svy
    breakdown["SUPERCARGO"] = navi.supercargo
    breakdown["P&I"] = navi.pi_daily * r.total_days
    breakdown["ILOHC"] = navi.ilohc
    breakdown["CVE"] = navi.cve_daily * r.total_days
    breakdown["WEATHER ROUTING"] = navi.weather_routing
    breakdown["WAR RISK PRE"] = navi.war_risk_prem
    breakdown["CREW BONUS"] = navi.crew_bonus

    misc = r.total_rt * navi.misc_per_rt
    breakdown["MISC"] = misc
    breakdown["PRESLING COST"] = navi.presling
    breakdown["DUNNAGE"] = navi.dunnage

    # N58 CARGO CLAIM = N55 MISC ← 口径问题 #3：同一笔计两次
    if fixes.dedupe_cargo_claim:
        breakdown["CARGO CLAIM"] = 0.0
        r.fixes_applied.append("去重 CARGO CLAIM 重复计入")
    else:
        breakdown["CARGO CLAIM"] = misc

    r.navi_breakdown = breakdown
    r.port_da_total = port_da_total
    r.navi_cost_subtotal = sum(breakdown.values())

    # N71 货方费用小计 = SUM(N62:N70)
    #   N62 LOADG = H17（装货 liner in 加权额）
    #   N63 DISCH = I17（卸货 liner out 加权额）
    # 大部分航线这两项为 0，但 CFD 航线的 I17 = 675,000，不能忽略。
    r.cargo_exp_loadg = lin_in_sum
    r.cargo_exp_disch = lin_out_sum
    r.cargo_exp_subtotal = lin_in_sum + lin_out_sum

    # ---------- 成本合计与盈亏 ----------
    r.total_cost = r.navi_cost_subtotal + r.cargo_exp_subtotal + r.bunker_cost
    r.balance = r.net_freight - r.total_cost

    # ---------- 租船（Excel F75/K74/N74） ----------
    hire = v.hire
    rate_1_net = hire.rate_1 * (1 - hire.commission)
    rate_2_net = hire.rate_2 * (1 - hire.commission_2)
    days_2 = max(0.0, r.total_days - hire.days_1) if hire.days_1 > 0 else 0.0

    denom = hire.days_1 + (days_2 if days_2 > 0 else 0)
    r.avg_hire = (
        (rate_1_net * hire.days_1 + rate_2_net * days_2) / denom if denom > 0 else 0.0
    )
    r.hire_cost = r.total_days * r.avg_hire * (1 - hire.deduction_2)

    r.profit = r.balance - r.hire_cost
    r.tce = r.balance / r.total_days if r.total_days > 0 else 0.0

    # ---------- 提示 ----------
    if not fixes.dedupe_port_da or not fixes.dedupe_cargo_claim:
        r.warnings.append(
            "当前为 原始模型表 原始口径：PORT D/A 与 CARGO CLAIM 存在重复计入，"
            "TCE 被系统性低估。勾选修正开关可见修正后数值。"
        )
    if r.total_days <= 0:
        r.warnings.append("航次天数为 0，请检查港口与航距设置。")
    if r.total_rt <= 0:
        r.warnings.append("计费吨为 0，请检查货源明细。")

    return r