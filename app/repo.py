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

    return Voyage(
        name=v.name,
        start_date=start,
        start_port=v.start_port or "ST",
        vessel=vp,
        cargo_lines=[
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
        ],
        port_calls=[
            PortCall(
                name=p.name,
                kind=p.kind or "",  # type: ignore[arg-type]
                distance_nm=p.distance_nm,
                ld_rate=p.ld_rate,
                waiting=p.waiting,
                port_da=p.port_da,
                draft_correction=p.draft_correction,
            )
            for p in v.port_calls
        ],
        hire=hire,
        bunkers=bunkers,
        navi=navi,
    )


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
            )
        )
    db.flush()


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


def _f(v, default: float = 0.0) -> float:
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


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
            }
            for p in voyage.port_calls
        ],
    )
    return nv