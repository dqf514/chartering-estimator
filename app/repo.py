# -*- coding: utf-8 -*-
"""数据存取层：ORM 行 ↔ pydantic Voyage 对象。

**关键约束**：这里产出的 Voyage 必须与 xlsx_loader.load_voyage() 产出的
在数值上等价，否则 selftest 的对账会失败。engine.py 一行不改，
所以只要这里的字段映射正确，误差就仍是 0。
"""
from __future__ import annotations

from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import models
from .model import (
    BunkerPrice,
    CargoLine,
    Hire,
    PortCall,
    QuirkFixes,
    Voyage,
    VoyageNaviCost,
    Vessel,
)


# ------------------------------------------------------------ 读：ORM → pydantic


def voyage_to_pydantic(v: models.Voyage, db: Optional[Session] = None) -> Voyage:
    """把数据库航线转成引擎吃的对象。"""
    vessel = v.vessel
    if vessel is None:
        # 航线没绑船 → 用默认船舶，保持与 Excel 默认值一致
        vp = Vessel()
    else:
        vp = Vessel(
            name=vessel.name,
            dwt=vessel.dwt,
            grt=vessel.grt,
            draft=vessel.draft,
            max_draft=vessel.max_draft,
            tpc=vessel.tpc,
            bunker_capacity=vessel.bunker_capacity,
            constant=vessel.constant,
            built_year=vessel.built_year,
            loa=vessel.loa,
            speed_ballast=vessel.speed_ballast,
            speed_laden=vessel.speed_laden,
            fo_idle=vessel.fo_idle,
            fo_port=vessel.fo_port,
            fo_ballast=vessel.fo_ballast,
            fo_laden=vessel.fo_laden,
            do_idle=vessel.do_idle,
            do_port=vessel.do_port,
            do_ballast=vessel.do_ballast,
            do_laden=vessel.do_laden,
        )

    tpl = None
    if v.navi_template_id and db is not None:
        tpl = db.get(models.NaviCostTemplate, v.navi_template_id)
    if tpl is None:
        # 没绑模板就用与 Excel 一致的默认值
        navi = VoyageNaviCost()
        hire = Hire()
        bunkers = BunkerPrice()
    else:
        navi = VoyageNaviCost(
            on_off_svy=tpl.on_off_svy,
            supercargo=tpl.supercargo,
            pi_daily=tpl.pi_daily,
            ilohc=tpl.ilohc,
            cve_daily=tpl.cve_daily,
            weather_routing=tpl.weather_routing,
            war_risk_prem=tpl.war_risk_prem,
            crew_bonus=tpl.crew_bonus,
            misc_per_rt=tpl.misc_per_rt,
            presling=tpl.presling,
            dunnage=tpl.dunnage,
            cargo_claim_per_rt=tpl.cargo_claim_per_rt,
        )
        hire = Hire(
            rate_1=tpl.hire_rate_1,
            days_1=tpl.hire_days_1,
            rate_2=tpl.hire_rate_2,
            commission=tpl.hire_commission,
            commission_2=tpl.hire_commission,
            deduction_2=tpl.hire_deduction_2,
        )
        bunkers = BunkerPrice(
            fo_stops=[("SINGAPORE", tpl.fo_price)],
            do_stops=[("SINGAPORE", tpl.do_price)],
        )

    from datetime import date as _date

    start = _date.today()
    if v.start_date:
        try:
            start = _date.fromisoformat(v.start_date)
        except ValueError:
            pass

    cargo_lines = [
        CargoLine(
            cargo=c.cargo,
            mt=c.mt,
            rt=c.rt,
            freight=c.freight,
            liner_in=c.liner_in,
            liner_out=c.liner_out,
            comm=c.comm,
            load_port=c.load_port,
            disch_port=c.disch_port,
        )
        for c in v.cargo_lines
    ]
    port_calls = [
        PortCall(
            name=p.name,
            kind=p.kind or "",  # type: ignore[arg-type]
            distance_nm=p.distance_nm,
            ld_rate=p.ld_rate,
            waiting=p.waiting,
            port_da=p.port_da,
            draft_correction=p.draft_correction,
            workg_override=p.workg_override,
        )
        for p in v.port_calls
    ]

    # 反馈 #6/#7：录入时的三个「假承诺」修复 —— 计费吨与港口经验值
    # 留空时从主数据自动带出（只改内存里的计算对象，**不回写数据库**，
    # 保持航线行原样，用户填了值随时可覆盖）。
    if db is not None:
        cargo_lines = _backfill_rt(cargo_lines, db)
        cargo_lines = _backfill_freight_comm(cargo_lines, db)
        port_calls = _backfill_ports(port_calls, cargo_lines, db)

    voyage = Voyage(
        name=v.name,
        start_date=start,
        start_port=v.start_port or "ST",
        vessel=vp,
        cargo_lines=cargo_lines,
        port_calls=port_calls,
        hire=hire,
        bunkers=bunkers,
        navi=navi,
    )

    # 反馈 #7/#10：航次级覆盖（留空 = 沿用模板/默认值）
    _apply_voyage_overrides(voyage, v)

    return voyage


def _backfill_rt(cargo_lines: list[CargoLine], db: Session) -> list[CargoLine]:
    """计费吨留空（rt<=0 且 mt>0）→ mt × 货种 wm_factor。

    wm_factor 来自「主数据 → 货种」，没维护就按 1.0（W/M 吨）。
    与 Excel 手工填 F 列的口径一致：W/M 货 rt = max(mt, 尺码吨)，
    这里没有尺码吨数据，用最常用的 mt×系数 近似并允许手工覆盖。
    """
    if not cargo_lines:
        return cargo_lines
    factors: dict[str, float] = {}
    try:
        for ct in db.scalars(select(models.CargoType)):
            if ct.name and (ct.wm_factor or 0) > 0:
                factors[ct.name.strip().lower()] = float(ct.wm_factor)
    except Exception:  # noqa: BLE001
        return cargo_lines
    for cl in cargo_lines:
        if cl.rt <= 0 and cl.mt > 0:
            f = factors.get(cl.cargo.strip().lower(), 1.0)
            cl.rt = cl.mt * f
    return cargo_lines


def _backfill_freight_comm(cargo_lines: list[CargoLine], db: Session) -> list[CargoLine]:
    """运价/佣金留空 → 货种主数据的常用值。

    界面两处文案都写着「运价/佣金留空 → 选货种时带出主数据默认值」，
    但代码里只有计费吨做了兜底。后果不是「没带出默认值」这么简单：
    运价留空就是按 0 算收入，直接弹红色告警「按明细运价计算当前为亏损
    272 万美元，此航次按现有运价不可接」—— 一条假警报，而且是在告诉
    用户别接这单货。

    与 _backfill_rt 一样：只改内存对象，不回写库。留空就是留空，
    存回库里会丢掉了「这里该自动取默认值」这个意图。
    """
    if not cargo_lines:
        return cargo_lines
    defaults: dict[str, tuple[float, float]] = {}
    try:
        for ct in db.scalars(select(models.CargoType)):
            if ct.name:
                defaults[ct.name.strip().lower()] = (
                    float(ct.default_freight or 0), float(ct.default_comm or 0),
                )
    except Exception:  # noqa: BLE001
        return cargo_lines
    for cl in cargo_lines:
        f, c = defaults.get(cl.cargo.strip().lower(), (0.0, 0.0))
        if cl.freight <= 0 and f > 0:
            cl.freight = f
        if cl.comm <= 0 and c > 0:
            cl.comm = c
    return cargo_lines


def _backfill_ports(
    port_calls: list[PortCall], cargo_lines: list[CargoLine], db: Session
) -> list[PortCall]:
    """港口挂靠的装卸率/等泊/装卸费留空 → 主数据默认值。

    只在 db 传入时生效（计算路径），不写库。装货港用 load_rate、
    卸货港用 discharge_rate —— 卸货港的判定：货源 disch_port 提到它，
    或挂靠 kind=DISCHG。两者都不是的（如纯加油港）按 load_rate。
    """
    if not port_calls:
        return port_calls
    disch_names = {
        (cl.disch_port or "").strip().lower()
        for cl in cargo_lines
        if cl.disch_port
    }
    try:
        masters = {
            p.name.strip().lower(): p for p in db.scalars(select(models.Port))
        }
    except Exception:  # noqa: BLE001
        return port_calls
    for pc in port_calls:
        m = masters.get(pc.name.strip().lower())
        if m is None:
            continue
        is_disch = (
            pc.name.strip().lower() in disch_names or (pc.kind or "") == "DISCHG"
        )
        if pc.ld_rate <= 0:
            rate = (m.discharge_rate if is_disch else m.load_rate) or 0.0
            if rate > 0:
                pc.ld_rate = float(rate)
        if pc.waiting <= 0 and (m.default_waiting or 0) > 0:
            pc.waiting = float(m.default_waiting)
        if pc.port_da <= 0 and (m.default_da or 0) > 0:
            pc.port_da = float(m.default_da)
    return port_calls


def _apply_voyage_overrides(voyage: Voyage, v: models.Voyage) -> None:
    """航次级覆盖：留空的字段沿用模板/默认值，填了的覆盖。"""
    if v.ov_war_risk is not None:
        voyage.navi.war_risk_prem = float(v.ov_war_risk)
    if v.ov_hire_rate_1 is not None:
        voyage.hire.rate_1 = float(v.ov_hire_rate_1)
    if v.ov_hire_days_1 is not None:
        voyage.hire.days_1 = float(v.ov_hire_days_1)
    if v.ov_hire_rate_2 is not None:
        voyage.hire.rate_2 = float(v.ov_hire_rate_2)
    if v.ov_fo_price is not None and voyage.bunkers.fo_stops:
        voyage.bunkers.fo_stops = [
            (name, float(v.ov_fo_price)) for name, _ in voyage.bunkers.fo_stops
        ]
    if v.ov_do_price is not None and voyage.bunkers.do_stops:
        voyage.bunkers.do_stops = [
            (name, float(v.ov_do_price)) for name, _ in voyage.bunkers.do_stops
        ]


def fixes_from(v: models.Voyage) -> QuirkFixes:
    return QuirkFixes(
        drop_first_leg_days=v.fix_drop_first_leg,
        dedupe_port_da=v.fix_dedupe_port_da,
        dedupe_cargo_claim=v.fix_dedupe_cargo_claim,
        use_consumption_curve=v.fix_use_curve,
    )


def load_voyage_for_engine(db: Session, voyage_id: int) -> Optional[Voyage]:
    """取一条航线并转成引擎对象。"""
    v = db.get(models.Voyage, voyage_id)
    if v is None:
        return None
    return voyage_to_pydantic(v, db)


def list_voyages(db: Session, owner_id: Optional[int] = None) -> list[models.Voyage]:
    q = select(models.Voyage).order_by(models.Voyage.updated_at.desc())
    if owner_id is not None:
        q = q.where(models.Voyage.owner_id == owner_id)
    return list(db.scalars(q))


# ------------------------------------------------------------ 写


def create_voyage(
    db: Session,
    *,
    name: str,
    owner_id: int,
    vessel_id: Optional[int] = None,
    navi_template_id: Optional[int] = None,
    start_port: str = "ST",
    start_date: str = "",
) -> models.Voyage:
    v = models.Voyage(
        name=name,
        owner_id=owner_id,
        vessel_id=vessel_id,
        navi_template_id=navi_template_id,
        start_port=start_port,
        start_date=start_date,
    )
    db.add(v)
    db.flush()
    return v


def save_voyage_detail(
    db: Session,
    voyage: models.Voyage,
    *,
    cargo_lines: list[dict],
    port_calls: list[dict],
) -> None:
    """整体替换货源与港口挂靠明细。

    ⚠ 港口挂靠必须**按 sort_order 完整保存**，包括空行。
    Excel 的 I48=J20/J48=K20 是逐行硬引用，压缩空行会让后续港口错位。
    """
    for c in list(voyage.cargo_lines):
        db.delete(c)
    for p in list(voyage.port_calls):
        db.delete(p)
    db.flush()

    for i, cl in enumerate(cargo_lines):
        db.add(
            models.CargoLine(
                voyage_id=voyage.id,
                sort_order=i,
                cargo=str(cl.get("cargo", "")),
                mt=_f(cl.get("mt")),
                rt=_f(cl.get("rt")),
                freight=_f(cl.get("freight")),
                liner_in=_f(cl.get("liner_in")),
                liner_out=_f(cl.get("liner_out")),
                comm=_f(cl.get("comm")),
                load_port=str(cl.get("load_port", "")),
                disch_port=str(cl.get("disch_port", "")),
            )
        )

    for i, pc in enumerate(port_calls):
        db.add(
            models.PortCall(
                voyage_id=voyage.id,
                sort_order=i,
                name=str(pc.get("name", "")),
                kind=str(pc.get("kind", "")),
                distance_nm=_f(pc.get("distance_nm")),
                ld_rate=_f(pc.get("ld_rate")),
                waiting=_f(pc.get("waiting")),
                port_da=_f(pc.get("port_da")),
                draft_correction=_f(pc.get("draft_correction"), 0.5),
                workg_override=_fn(pc.get("workg_override")),
            )
        )
    db.flush()
    # 上面是整表删除重建。删完再插之后，会话里 voyage.port_calls /
    # voyage.cargo_lines 关系集合还是**旧的**。不 expire 的话，同一个会话里
    # 紧接着读到的就是改动前的行 —— 存完立刻重算会算出一套看着正常的鬼数。
    db.expire(voyage)


AUTO_ADD_REMARK = "航线输入自动加入，待维护"


def ensure_master_rows(
    db: Session,
    cargo_lines: list[dict],
    port_calls: list[dict],
) -> dict[str, list[str]]:
    """把航线录入时新输入的港口/货种自动登记进主数据。

    下拉框允许自由输入。若不入库，按名字做精确匹配的计算会找不到
    装卸率/等泊/默认运价而静默按 0 处理 —— 先登记空壳（remark 标「待维护」），
    用户有时间再补经验值。匹配不区分大小写；命中已归档记录时恢复而非重复建。
    新港口顺手补经纬度（仅本地 UN/LOCODE 索引，全球唯一命中才填，不联网）。

    返回 {"ports": [...新登记名], "cargos": [...]}，供调用方提示。
    """
    known_ports = {p.name.strip().lower(): p for p in db.scalars(select(models.Port))}
    known_cargos = {c.name.strip().lower(): c for c in db.scalars(select(models.CargoType))}
    added: dict[str, list[str]] = {"ports": [], "cargos": []}

    def touch(kind: str, raw) -> None:
        name = str(raw or "").strip()
        if not name:
            return
        if kind == "ports":
            # 别名归一（data/port_aliases.json，gitignored）：
            # 中文别名输入统一落到主数据的规范名，避免同港分裂
            try:
                from .parse import normalize_port

                name = normalize_port(db, name) or name
            except Exception:  # noqa: BLE001
                pass
        key = name.lower()
        table = known_ports if kind == "ports" else known_cargos
        model = models.Port if kind == "ports" else models.CargoType
        existing = table.get(key)
        if existing is not None:
            if getattr(existing, "is_archived", False):
                existing.is_archived = False  # 又用它了，说明还要 —— 恢复
            return
        row = model(name=name, remark=AUTO_ADD_REMARK)
        db.add(row)
        db.flush()
        table[key] = row
        added[kind].append(name)
        if kind == "ports":
            _autofill_port_coords(row)

    for cl in cargo_lines or []:
        touch("cargos", cl.get("cargo"))
        touch("ports", cl.get("load_port"))
        touch("ports", cl.get("disch_port"))
    for pc in port_calls or []:
        touch("ports", pc.get("name"))
    return added


def _autofill_port_coords(row) -> None:
    """新登记港口补经纬度。失败/查不到都静默跳过 —— 坐标是锦上添花，
    不能影响主数据登记，更不能让保存航线依赖外网。"""
    try:
        from .intel import geocode

        geocode.autofill_new_port(row)
    except Exception:  # noqa: BLE001
        pass


def distance_pair_key(a: str, b: str) -> str:
    """无向对的键：排序后拼接。来回程共用一条记录。"""
    x = (a or "").strip()
    y = (b or "").strip()
    return "|".join(sorted([x.lower(), y.lower()]))


def lookup_distances(pairs: list[tuple[str, str]], db: Session) -> dict[str, dict]:
    """批量查这些港口对的已知航距。返回 {pair_key: {...}}。"""
    if not pairs:
        return {}
    keys = [distance_pair_key(a, b) for a, b in pairs]
    rows = list(db.scalars(
        select(models.PortDistance).where(models.PortDistance.pair_key.in_(keys))
    ))
    return {
        r.pair_key: {
            "nm": r.nm, "via": r.via or "", "source": r.source or "",
            "remark": r.remark or "", "updated_at": (r.updated_at or "")[:10],
        }
        for r in rows
    }


def remember_distances(db: Session, legs: list[dict], *, source: str) -> int:
    """把这条航线上填过的航距记进船队数据源。

    **只补空，不覆盖**。已有记录说明别人（或更早的航线）已经定过这个数；
    让每条航线都能改写它的话，两条航线各存一个值就会来回打架，
    最后谁也不知道哪个对。要改请在主数据页改。

    返回新增条数。
    """
    # 同一次调用里可能重复出现同一对港口（正反方向也算同一对，
    # 比如航线货源顺序与挂靠顺序不一致时）。SessionLocal 关了 autoflush，
    # 循环里的 SELECT 看不到刚 add 的行，不自己记住就会撞 UNIQUE 约束。
    candidates: list[tuple[str, str, str, float]] = []
    for leg in legs:
        a, b = leg.get("from", ""), leg.get("to", "")
        nm = leg.get("nm") or 0
        if not a or not b or nm <= 0:
            continue
        candidates.append((
            distance_pair_key(a, b), a.strip(), b.strip(), float(nm),
        ))
    if not candidates:
        return 0

    keys = {c[0] for c in candidates}
    seen = set(db.scalars(
        select(models.PortDistance.pair_key).where(
            models.PortDistance.pair_key.in_(keys)
        )
    ))
    added = 0
    for key, a, b, nm in candidates:
        if key in seen:
            continue
        seen.add(key)
        db.add(models.PortDistance(
            pair_key=key, port_a=a, port_b=b,
            nm=nm, source=source,
        ))
        added += 1
    if added:
        db.flush()
    return added


def _f(v, default: float = 0.0) -> float:
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _fn(v):
    """可空浮点：空/无效 → None（表示「留空，用默认」），否则 float。"""
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def duplicate_voyage(
    db: Session, voyage: models.Voyage, *, new_name: str, owner_id: int
) -> models.Voyage:
    """复制航线（含货源与港口挂靠），用于「复用现有航线」。"""
    nv = create_voyage(
        db,
        name=new_name,
        owner_id=owner_id,
        vessel_id=voyage.vessel_id,
        navi_template_id=voyage.navi_template_id,
        start_port=voyage.start_port,
        start_date=voyage.start_date,
    )
    # 航次级覆盖一并带走（覆盖本身就是这条航线的一部分）
    nv.ov_war_risk = voyage.ov_war_risk
    nv.ov_hire_rate_1 = voyage.ov_hire_rate_1
    nv.ov_hire_days_1 = voyage.ov_hire_days_1
    nv.ov_hire_rate_2 = voyage.ov_hire_rate_2
    nv.ov_fo_price = voyage.ov_fo_price
    nv.ov_do_price = voyage.ov_do_price
    save_voyage_detail(
        db,
        nv,
        cargo_lines=[
            {
                "cargo": c.cargo, "mt": c.mt, "rt": c.rt, "freight": c.freight,
                "liner_in": c.liner_in, "liner_out": c.liner_out, "comm": c.comm,
                "load_port": c.load_port, "disch_port": c.disch_port,
            }
            for c in voyage.cargo_lines
        ],
        port_calls=[
            {
                "name": p.name, "kind": p.kind, "distance_nm": p.distance_nm,
                "ld_rate": p.ld_rate, "waiting": p.waiting, "port_da": p.port_da,
                "draft_correction": p.draft_correction,
                "workg_override": p.workg_override,
            }
            for p in voyage.port_calls
        ],
    )
    return nv