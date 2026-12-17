# -*- coding: utf-8 -*-
"""FastAPI 路由。

页面：登录 / 报价 / 航线 / 主数据 / 设置 / 反馈
界面：浅色主题（Tailwind CDN），不限宽度 —— 与用户其他项目风格一致。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent.parent   # 项目根目录
sys.path.insert(0, str(ROOT))

from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from starlette.middleware.sessions import SessionMiddleware

from app import auth, db as database, feedback as fbmod, llm_admin, models, parse, repo
from app.engine import compute
from app.model import QuirkFixes
from app.pricing import PricingInput
from app.quote import build_source_table, run_quote

TEMPLATES = ROOT / "app" / "web" / "templates"
FEEDBACK_DIR = database.DATA_DIR / "feedback"


def _load_secret() -> str:
    """会话签名密钥。本地工具，随机生成并落盘即可。"""
    import os
    import secrets

    env = os.environ.get("APP_SECRET_KEY")
    if env:
        return env

    p = database.DATA_DIR / ".secret"
    database.DATA_DIR.mkdir(parents=True, exist_ok=True)
    if p.exists():
        try:
            return p.read_text(encoding="utf-8").strip()
        except OSError:
            pass
    s = secrets.token_urlsafe(48)
    try:
        p.write_text(s, encoding="utf-8")
    except OSError:
        pass
    return s


app = FastAPI(title="航次报价估算器")
app.add_middleware(
    SessionMiddleware,
    secret_key=_load_secret(),
    session_cookie="ce_session",
    same_site="lax",
    https_only=False,
)
templates = Jinja2Templates(directory=str(TEMPLATES))


@app.on_event("startup")
def _startup() -> None:
    """建表 + 播种。首次启动时把 Excel 数据灌进 SQLite。"""
    database.init_db()
    with database.session_scope() as db:
        auth.ensure_admin(db)
        llm_admin.ensure_seeded_from_env(db)
    import import_xlsx

    import_xlsx.ensure_seeded(owner_id=1)

    # 后台预取 UN/LOCODE 港口坐标列表（~7MB，一次性）——新港口自动补坐标用。
    # 不阻塞启动；失败也没关系，主数据页「自动补全坐标」会再试。
    import threading

    from app.intel import geocode

    if not geocode.dataset_ready():
        threading.Thread(target=geocode.ensure_dataset, daemon=True).start()


FEEDBACK_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/media", StaticFiles(directory=str(database.DATA_DIR)), name="media")


# ------------------------------------------------------------ 依赖


def _user(request: Request) -> Optional[models.User]:
    uid = auth.current_user_id(request)
    if uid is None:
        return None
    with database.session_scope() as db:
        return db.get(models.User, uid)


def require_user(request: Request):
    u = _user(request)
    if u is None:
        raise _RedirectToLogin()
    return u


class _RedirectToLogin(Exception):
    pass


@app.exception_handler(_RedirectToLogin)
async def _on_redirect(request, _exc):
    return RedirectResponse("/login", status_code=303)


class _Forbidden(Exception):
    """已登录但权限不够。"""


@app.exception_handler(_Forbidden)
async def _on_forbidden(request, _exc):
    # 浏览器页面导航带 Accept: text/html → 送回首页；
    # fetch/表单 JSON 调用 → 403，前端能拿到可读的 msg。
    if "text/html" in request.headers.get("accept", ""):
        return RedirectResponse("/", status_code=303)
    return JSONResponse(
        {"ok": False, "error": "需要管理员权限", "msg": "需要管理员权限"},
        status_code=403,
    )


def require_admin(request: Request) -> models.User:
    """返回当前登录的管理员用户。

    未登录 → 303 到 /login；已登录但非管理员 → _Forbidden。
    主数据**不**走这里 —— 按产品要求全账户共享维护。
    """
    u = require_user(request)
    if not u.is_admin:
        raise _Forbidden()
    return u


def _sidebar_data() -> dict:
    """右侧栏数据：行情参考（读缓存，不阻塞页面）+ 主数据速查列表。

    行情只读本地缓存 —— 实时抓取由报价页的「自动取数」或侧栏的「刷新」按钮触发，
    不在每次页面渲染时发网络请求。
    """
    from app.intel.sources import cache_get

    with database.session_scope() as db:
        ports = list(db.scalars(
            select(models.Port)
            .where(models.Port.is_archived.is_(False))
            .order_by(models.Port.name)
        ))
        vessels = list(db.scalars(
            select(models.Vessel)
            .where(models.Vessel.is_archived.is_(False))
            .order_by(models.Vessel.name)
        ))
        cargos = list(db.scalars(
            select(models.CargoType)
            .where(models.CargoType.is_archived.is_(False))
            .order_by(models.CargoType.name)
        ))

    market = []
    for key, label, unit in (
        ("brent", "布伦特原油", "$/桶"),
        ("bdi", "BDI 干散货指数", "点"),
    ):
        c = cache_get(key)
        market.append({
            "key": key, "label": label, "unit": unit,
            "value": c["value"] if c else None,
            "note": (c or {}).get("delta_text") or f"数据日期 {(c or {}).get('date', '—')}",
            "is_estimate": False,
        })

    # 各加油港油价：从使费模板与已缓存的 bunker_* 条目汇总
    bunker_items = []
    with database.session_scope() as db:
        tpl = db.scalar(select(models.NaviCostTemplate).limit(1))
        default_fo = tpl.fo_price if tpl else 850.0
    c = cache_get("bunker_port_paths") or {}
    known_slugs = sorted(set(c.get("paths", {}).keys()) | {"singapore", "rotterdam", "houston"})
    seen_ports: set[str] = set()
    for slug in known_slugs:
        if slug in seen_ports:
            continue
        seen_ports.add(slug)
        bc = cache_get(f"bunker_{slug}")
        if bc:
            bunker_items.append({
                "port": slug, "value": bc["value"],
                "note": bc.get("date", ""), "is_estimate": False,
            })
    if not bunker_items:
        bunker_items.append({
            "port": "默认（主数据）", "value": default_fo,
            "note": "未抓取到实测价，显示默认兜底", "is_estimate": True,
        })

    return {
        "ports": ports, "vessels": vessels, "cargos": cargos,
        "market": market, "bunkers": bunker_items,
    }


def _ctx(request: Request, **kw):
    u = _user(request)
    kw["request"] = request
    kw["user"] = u
    if u is not None and "sidebar" not in kw:
        kw["sidebar"] = _sidebar_data()
    return kw


# ------------------------------------------------------------ 登录


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, err: str = ""):
    if _user(request):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse("login.html", _ctx(request, err=err))


@app.post("/login", response_class=HTMLResponse)
def login_submit(request: Request, username: str = Form(...), password: str = Form(...)):
    with database.session_scope() as db:
        u = auth.authenticate(db, username, password)
        if u is None:
            return templates.TemplateResponse(
                "login.html", _ctx(request, err="用户名或密码错误")
            )
        auth.login_session(request, u)
    return RedirectResponse("/", status_code=303)


@app.post("/register", response_class=HTMLResponse)
def register(request: Request, username: str = Form(...), password: str = Form(...)):
    username = username.strip()
    if not username or len(password) < 4:
        return templates.TemplateResponse(
            "login.html", _ctx(request, err="用户名不能为空，密码至少 4 位")
        )
    with database.session_scope() as db:
        if auth.get_user(db, username):
            return templates.TemplateResponse(
                "login.html", _ctx(request, err="该用户名已存在")
            )
        first = db.scalar(select(models.User).limit(1)) is None
        u = auth.create_user(db, username, password, is_admin=first)
        auth.login_session(request, u)
    return RedirectResponse("/", status_code=303)


@app.post("/logout")
def logout(request: Request):
    auth.logout_session(request)
    return RedirectResponse("/login", status_code=303)


# ------------------------------------------------------------ 报价


@app.get("/", response_class=HTMLResponse)
def index(request: Request, voyage_id: str = ""):
    u = _user(request)
    if u is None:
        return RedirectResponse("/login", status_code=303)

    with database.session_scope() as db:
        voyages = repo.list_voyages(db, owner_id=u.id)
        if not voyages:
            return templates.TemplateResponse(
                "empty.html", _ctx(request, voyages=[])
            )

        if voyage_id:
            target = next((v for v in voyages if str(v.id) == voyage_id), None)
        else:
            target = voyages[0]
        if target is None:
            target = voyages[0]

        pyd = repo.voyage_to_pydantic(target, db)
        fixes = repo.fixes_from(target)

    # AI 分析默认**不在页面加载时跑** —— 本地 35B 推理模型实测要 40~50 秒，
    # 挂在首屏会让整个报价页卡住。改成点按钮按需触发（/api/ai-analyze）。
    res, quote, intel = run_quote(
        pyd, fixes,
        PricingInput(
            target_margin_pct=target.target_margin_pct,
            band_pct=target.band_pct,
        ),
        with_ai=False,
    )

    return templates.TemplateResponse(
        "quote.html",
        _ctx(
            request,
            voyages=voyages,
            current=target,
            v=pyd,
            res=res,
            quote=quote,
            intel=intel,
            sources=build_source_table(pyd, res, quote, intel),
            fixes=fixes,
            history=_recent_quotes(u.id, limit=8),
        ),
    )


def _recent_quotes(user_id: int, limit: int = 8) -> list[models.Quote]:
    with database.session_scope() as db:
        return list(
            db.scalars(
                select(models.Quote)
                .where(models.Quote.user_id == user_id)
                .order_by(models.Quote.id.desc())
                .limit(limit)
            )
        )


@app.post("/quote", response_class=HTMLResponse)
def post_quote(
    request: Request,
    voyage_id: int = Form(...),
    drop_first_leg: str = Form("0"),
    dedupe_port_da: str = Form("0"),
    dedupe_cargo_claim: str = Form("0"),
    use_curve: str = Form("0"),
    target_margin: float = Form(8.0),
    band: float = Form(5.0),
    fo_price: float = Form(0.0),
    with_intel: str = Form("1"),
):
    u = _user(request)
    if u is None:
        return RedirectResponse("/login", status_code=303)

    with database.session_scope() as db:
        target = db.get(models.Voyage, voyage_id)
        if target is None or target.owner_id != u.id:
            return RedirectResponse("/", status_code=303)

        target.target_margin_pct = target_margin
        target.band_pct = band
        target.fix_drop_first_leg = drop_first_leg == "1"
        target.fix_dedupe_port_da = dedupe_port_da == "1"
        target.fix_dedupe_cargo_claim = dedupe_cargo_claim == "1"
        target.fix_use_curve = use_curve == "1"
        db.flush()

        pyd = repo.voyage_to_pydantic(target, db)

    if fo_price > 0:
        pyd.bunkers.fo_stops = [(n, fo_price) for n, _ in pyd.bunkers.fo_stops]

    fixes = QuirkFixes(
        drop_first_leg_days=drop_first_leg == "1",
        dedupe_port_da=dedupe_port_da == "1",
        dedupe_cargo_claim=dedupe_cargo_claim == "1",
        use_consumption_curve=use_curve == "1",
    )

    res, quote, intel = run_quote(
        pyd, fixes,
        PricingInput(target_margin_pct=target_margin, band_pct=band),
        with_intel=(with_intel == "1"),
        with_ai=False,   # 同上：AI 分析走按需触发，不卡在表单提交里
    )

    with database.session_scope() as db:
        db.add(
            models.Quote(
                user_id=u.id,
                voyage_id=voyage_id,
                voyage_name=target.name,
                tce=res.tce,
                total_days=res.total_days,
                total_rt=res.total_rt,
                total_cost=res.total_cost,
                net_freight=res.net_freight,
                breakeven=quote.breakeven,
                suggested=quote.suggested,
                range_low=quote.low,
                range_high=quote.high,
                profit=res.profit,
                payload_json=json.dumps(
                    {"fixes": fixes.model_dump(), "margin": target_margin},
                    ensure_ascii=False,
                ),
            )
        )

    with database.session_scope() as db:
        voyages = repo.list_voyages(db, owner_id=u.id)
        tgt = db.get(models.Voyage, voyage_id)

    return templates.TemplateResponse(
        "quote.html",
        _ctx(
            request,
            voyages=voyages,
            current=tgt,
            v=pyd,
            res=res,
            quote=quote,
            intel=intel,
            sources=build_source_table(pyd, res, quote, intel),
            fixes=fixes,
            history=_recent_quotes(u.id),
        ),
    )


# ------------------------------------------------------------ 航线


@app.get("/voyages", response_class=HTMLResponse)
def voyages_page(request: Request):
    u = _user(request)
    if u is None:
        return RedirectResponse("/login", status_code=303)
    with database.session_scope() as db:
        vs = repo.list_voyages(db, owner_id=u.id)
        vessels = list(db.scalars(select(models.Vessel).where(models.Vessel.is_archived.is_(False)).order_by(models.Vessel.name)))
    return templates.TemplateResponse(
        "voyages.html", _ctx(request, voyages=vs, vessels=vessels)
    )


@app.post("/voyages/new", response_class=HTMLResponse)
def voyage_new(
    request: Request,
    name: str = Form(...),
    vessel_id: str = Form(""),
    start_port: str = Form("ST"),
):
    u = _user(request)
    if u is None:
        return RedirectResponse("/login", status_code=303)
    with database.session_scope() as db:
        first_tpl = db.scalar(select(models.NaviCostTemplate).limit(1))
        v = repo.create_voyage(
            db,
            name=name.strip() or "新航线",
            owner_id=u.id,
            vessel_id=int(vessel_id) if vessel_id else None,
            navi_template_id=first_tpl.id if first_tpl else None,
            start_port=start_port or "ST",
        )
        vid = v.id
    return RedirectResponse(f"/voyages/{vid}", status_code=303)


@app.post("/voyages/{vid}/duplicate", response_class=HTMLResponse)
def voyage_duplicate(request: Request, vid: int, new_name: str = Form("")):
    u = _user(request)
    if u is None:
        return RedirectResponse("/login", status_code=303)
    with database.session_scope() as db:
        src = db.get(models.Voyage, vid)
        if src is None or src.owner_id != u.id:
            return RedirectResponse("/voyages", status_code=303)
        nv = repo.duplicate_voyage(
            db, src,
            new_name=new_name.strip() or f"{src.name} (副本)",
            owner_id=u.id,
        )
        nid = nv.id
    return RedirectResponse(f"/voyages/{nid}", status_code=303)


@app.get("/voyages/{vid}", response_class=HTMLResponse)
def voyage_edit(request: Request, vid: int):
    u = _user(request)
    if u is None:
        return RedirectResponse("/login", status_code=303)
    with database.session_scope() as db:
        v = db.get(models.Voyage, vid)
        if v is None or v.owner_id != u.id:
            return RedirectResponse("/voyages", status_code=303)
        ports = list(db.scalars(select(models.Port).where(models.Port.is_archived.is_(False)).order_by(models.Port.name)))
        cargos = list(db.scalars(select(models.CargoType).where(models.CargoType.is_archived.is_(False)).order_by(models.CargoType.name)))
        vessels = list(db.scalars(select(models.Vessel).where(models.Vessel.is_archived.is_(False)).order_by(models.Vessel.name)))
        data = {
            "voyage": v,
            "cargo_lines": [
                {
                    "cargo": c.cargo, "mt": c.mt, "rt": c.rt, "freight": c.freight,
                    "liner_in": c.liner_in, "liner_out": c.liner_out, "comm": c.comm,
                    "load_port": c.load_port, "disch_port": c.disch_port,
                }
                for c in v.cargo_lines
            ],
            "port_calls": [
                {
                    "name": p.name, "kind": p.kind, "distance_nm": p.distance_nm,
                    "ld_rate": p.ld_rate, "waiting": p.waiting,
                    "port_da": p.port_da, "draft_correction": p.draft_correction,
                }
                for p in v.port_calls
            ],
        }
    return templates.TemplateResponse(
        "voyage_edit.html", _ctx(request, ports=ports, cargos=cargos, vessels=vessels, **data)
    )


@app.post("/voyages/{vid}/save", response_class=HTMLResponse)
def voyage_save(request: Request, vid: int, payload: str = Form(...)):
    """保存货源与港口挂靠。payload 是 JSON。"""
    u = _user(request)
    if u is None:
        return RedirectResponse("/login", status_code=303)
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return JSONResponse({"error": "payload 不是合法 JSON"}, status_code=400)

    with database.session_scope() as db:
        v = db.get(models.Voyage, vid)
        if v is None or v.owner_id != u.id:
            return RedirectResponse("/voyages", status_code=303)
        if "name" in data:
            v.name = str(data["name"])[:200]
        # 下拉里自由输入的新港口/货种先登记进主数据（空壳，标「待维护」），
        # 否则按名字精确匹配的计算会静默按 0 处理。
        repo.ensure_master_rows(
            db, data.get("cargo_lines", []), data.get("port_calls", [])
        )
        repo.save_voyage_detail(
            db, v,
            cargo_lines=data.get("cargo_lines", []),
            port_calls=data.get("port_calls", []),
        )
        v.start_port = str(data.get("start_port", v.start_port))
    return RedirectResponse(f"/voyages/{vid}", status_code=303)


@app.post("/voyages/{vid}/delete")
def voyage_delete(request: Request, vid: int):
    u = _user(request)
    if u is None:
        return RedirectResponse("/login", status_code=303)
    with database.session_scope() as db:
        v = db.get(models.Voyage, vid)
        if v is not None and v.owner_id == u.id:
            db.delete(v)
    return RedirectResponse("/voyages", status_code=303)


@app.post("/api/market/refresh")
def api_market_refresh(request: Request):
    """强制刷新右侧栏的行情缓存。"""
    u = _user(request)
    if u is None:
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)

    from app.intel import bunkers as bk

    results = [bk.fetch_brent(), bk.fetch_bdi()]
    results.append(bk.fetch_bunker_price("singapore"))

    ok_count = sum(1 for r in results if r.ok)
    return {"ok": ok_count > 0, "msg": f"已刷新 {ok_count}/{len(results)} 项行情"}


def _invalidate_master_caches() -> None:
    """主数据改动后清掉内存里的港口映射缓存。"""
    from app.intel import calendar as cal, risk as wk

    cal._cached_country_map = None
    wk._cached_coords = None


# ------------------------------------------------------------ 主数据


TAB_MAP = {
    "vessels": (models.Vessel, ["name", "dwt", "grt", "built_year",
                                 "speed_ballast", "speed_laden",
                                 "fo_ballast", "fo_laden", "remark"]),
    "ports": (models.Port, ["name", "country", "latitude", "longitude",
                             "load_rate", "discharge_rate",
                             "default_waiting", "default_da", "default_distance", "remark"]),
    "cargos": (models.CargoType, ["name", "default_freight", "default_comm",
                                   "wm_factor", "remark"]),
}


@app.get("/master", response_class=HTMLResponse)
def master_page(request: Request, tab: str = "vessels", show_archived: str = ""):
    u = _user(request)
    if u is None:
        return RedirectResponse("/login", status_code=303)
    # navi（使费与租金）不在 TAB_MAP —— 它没有行模型，但模板要能选中这个 tab
    if tab not in TAB_MAP and tab != "navi":
        tab = "vessels"

    data = {}
    with database.session_scope() as db:
        for t, (model, _fields) in TAB_MAP.items():
            q = select(model).order_by(model.id)
            if not show_archived:
                q = q.where(model.is_archived.is_(False))
            data[t] = list(db.scalars(q))
        tpl = db.scalar(select(models.NaviCostTemplate).limit(1))

    return templates.TemplateResponse(
        "master.html", _ctx(request, tab=tab, data=data, tpl=tpl, show_archived=bool(show_archived))
    )


@app.post("/master/{tab}/{row_id}/archive")
def master_archive(request: Request, tab: str, row_id: int):
    """软删除（归档）。保留经验值，可随时恢复。"""
    u = _user(request)
    if u is None:
        return RedirectResponse("/login", status_code=303)
    entry = TAB_MAP.get(tab)
    if entry is None:
        return JSONResponse({"error": "未知类型"}, status_code=400)
    model, _fields = entry
    with database.session_scope() as db:
        row = db.get(model, row_id)
        if row is None:
            return JSONResponse({"error": "记录不存在"}, status_code=404)
        row.is_archived = True
        _invalidate_master_caches()
    return RedirectResponse(f"/master?tab={tab}", status_code=303)


@app.post("/master/{tab}/{row_id}/restore")
def master_restore(request: Request, tab: str, row_id: int):
    """从归档恢复。"""
    u = _user(request)
    if u is None:
        return RedirectResponse("/login", status_code=303)
    entry = TAB_MAP.get(tab)
    if entry is None:
        return JSONResponse({"error": "未知类型"}, status_code=400)
    model, _fields = entry
    with database.session_scope() as db:
        row = db.get(model, row_id)
        if row is None:
            return JSONResponse({"error": "记录不存在"}, status_code=404)
        row.is_archived = False
        _invalidate_master_caches()
    return RedirectResponse(f"/master?tab={tab}&show_archived=1", status_code=303)


@app.post("/master/{tab}/{row_id}/update")
def master_update(request: Request, tab: str, row_id: int, payload: str = Form(...)):
    u = _user(request)
    if u is None:
        return RedirectResponse("/login", status_code=303)
    entry = TAB_MAP.get(tab)
    if entry is None:
        return JSONResponse({"error": "未知 tab"}, status_code=400)
    model, fields = entry
    try:
        vals = json.loads(payload)
    except json.JSONDecodeError:
        return JSONResponse({"error": "非法 JSON"}, status_code=400)

    with database.session_scope() as db:
        row = db.get(model, row_id)
        if row is None:
            return JSONResponse({"error": "记录不存在"}, status_code=404)
        for f in fields:
            if f in vals:
                setattr(row, f, vals[f])
        _invalidate_master_caches()
    return RedirectResponse(f"/master?tab={tab}", status_code=303)


@app.post("/master/{tab}/create")
def master_create(request: Request, tab: str, payload: str = Form(...)):
    u = _user(request)
    if u is None:
        return RedirectResponse("/login", status_code=303)
    entry = TAB_MAP.get(tab)
    if entry is None:
        return JSONResponse({"error": "未知 tab"}, status_code=400)
    model, fields = entry
    try:
        vals = json.loads(payload)
    except json.JSONDecodeError:
        return JSONResponse({"error": "非法 JSON"}, status_code=400)

    with database.session_scope() as db:
        row = model()
        for f in fields:
            if f in vals:
                setattr(row, f, vals[f])
        db.add(row)
    return RedirectResponse(f"/master?tab={tab}", status_code=303)


@app.post("/master/ports/geocode")
def master_ports_geocode(request: Request, payload: str = Form(default="{}")):
    """补全港口经纬度：UN/LOCODE 列表（本地缓存）优先，Open-Meteo 兜底。

    主数据全员可维护，这里不设管理员门槛。首次会下载 ~7MB 列表，可能慢几秒。
    payload 可带 {"ids": [3,5]} 只补指定港口；缺省补所有缺坐标的启用港口。
    """
    u = _user(request)
    if u is None:
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    try:
        ids = json.loads(payload or "{}").get("ids") or None
    except json.JSONDecodeError:
        ids = None

    from app.intel import geocode

    with database.session_scope() as db:
        res = geocode.fill_missing_coords(db, ids)
    _invalidate_master_caches()
    return {"ok": True, **res}


@app.post("/master/navi/update")
def navi_update(request: Request, payload: str = Form(...)):
    u = _user(request)
    if u is None:
        return RedirectResponse("/login", status_code=303)
    try:
        vals = json.loads(payload)
    except json.JSONDecodeError:
        return JSONResponse({"error": "非法 JSON"}, status_code=400)

    numeric = [
        "on_off_svy", "supercargo", "pi_daily", "ilohc", "cve_daily",
        "weather_routing", "war_risk_prem", "crew_bonus", "misc_per_rt",
        "presling", "dunnage", "cargo_claim_per_rt",
        "hire_rate_1", "hire_days_1", "hire_rate_2", "hire_commission",
        "hire_deduction_2", "fo_price", "do_price",
    ]
    with database.session_scope() as db:
        tpl = db.get(models.NaviCostTemplate, vals.get("id", 1))
        if tpl is None:
            tpl = models.NaviCostTemplate(name="默认")
            db.add(tpl)
            db.flush()
        for f in numeric:
            if f in vals and vals[f] is not None:
                try:
                    setattr(tpl, f, float(vals[f]))
                except (TypeError, ValueError):
                    pass
    return RedirectResponse("/master?tab=navi", status_code=303)


# ------------------------------------------------------------ 设置


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    require_admin(request)
    with database.session_scope() as db:
        providers = llm_admin.list_providers(db)
        masked = [(p, llm_admin.to_config(p).masked_key) for p in providers]
    gh_ok, gh_msg = fbmod.gh_available()
    return templates.TemplateResponse(
        "settings.html",
        _ctx(
            request,
            providers=masked,
            gh_ok=gh_ok,
            gh_msg=gh_msg,
            gh_repo=fbmod.get_setting("github_repo"),
            ai_off=not llm_admin.active_providers(_session()),
        ),
    )


def _session():
    return database.SessionLocal()


@app.post("/settings/llm/add")
def llm_add(
    request: Request,
    name: str = Form(...),
    endpoint: str = Form(...),
    api_key: str = Form(""),
    deployment: str = Form(...),
    api_version: str = Form("2024-12-01-preview"),
    provider_type: str = Form("azure"),
    sort_order: int = Form(0),
):
    require_admin(request)
    with database.session_scope() as db:
        db.add(
            models.LLMProvider(
                name=name.strip(),
                endpoint=endpoint.strip(),
                api_key=api_key.strip(),
                deployment=deployment.strip(),
                api_version=api_version.strip() or "2024-12-01-preview",
                provider_type=(provider_type or "azure").strip(),
                sort_order=sort_order,
                is_active=True,
                is_default=False,
            )
        )
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/llm/{pid}/update")
def llm_update(
    request: Request,
    pid: int,
    name: str = Form(...),
    endpoint: str = Form(...),
    deployment: str = Form(...),
    api_version: str = Form("2024-12-01-preview"),
    provider_type: str = Form("azure"),
    sort_order: int = Form(0),
    api_key: str = Form(""),
    is_active: str = Form("1"),
):
    require_admin(request)
    with database.session_scope() as db:
        p = db.get(models.LLMProvider, pid)
        if p is None:
            return RedirectResponse("/settings", status_code=303)
        p.name = name.strip()
        p.endpoint = endpoint.strip()
        p.deployment = deployment.strip()
        p.api_version = api_version.strip()
        p.provider_type = (provider_type or "azure").strip()
        p.sort_order = sort_order
        p.is_active = is_active == "1"
        # 留空表示不改 key —— 避免界面掩码被当成真实值写回去
        if api_key.strip() and not api_key.startswith("***"):
            p.api_key = api_key.strip()
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/llm/{pid}/default")
def llm_default(request: Request, pid: int):
    require_admin(request)
    with database.session_scope() as db:
        for p in db.scalars(select(models.LLMProvider)):
            p.is_default = p.id == pid
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/llm/{pid}/delete")
def llm_delete(request: Request, pid: int):
    require_admin(request)
    with database.session_scope() as db:
        p = db.get(models.LLMProvider, pid)
        if p:
            db.delete(p)
    return RedirectResponse("/settings", status_code=303)


@app.post("/api/llm/{pid}/test")
def llm_test(request: Request, pid: int):
    """连通测试。返回 JSON 供前端显示。"""
    require_admin(request)
    with database.session_scope() as db:
        p = db.get(models.LLMProvider, pid)
        if p is None:
            return JSONResponse({"ok": False, "msg": "条目不存在"}, status_code=404)
        ok, msg = llm_admin.test_provider(
            p.endpoint, p.api_key, p.deployment, p.api_version,
            provider_type=p.provider_type or "azure",
        )
        p.last_test_ok = ok
        p.last_test_msg = msg
        from datetime import datetime, timezone

        p.tested_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return {"ok": ok, "msg": msg}


@app.post("/settings/github")
def github_setting(request: Request, github_repo: str = Form("")):
    require_admin(request)
    fbmod.set_setting("github_repo", github_repo.strip())
    return RedirectResponse("/settings", status_code=303)


@app.post("/api/ai-analyze")
async def api_ai_analyze(request: Request):
    """按需跑一次 AI 经验分析。

    本地推理模型慢（实测 40~50 秒），所以不放首屏，由用户点按钮触发。
    """
    u = _user(request)
    if u is None:
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "msg": "请求体非法"}, status_code=400)

    voyage_id = body.get("voyage_id")

    with database.session_scope() as db:
        v = db.get(models.Voyage, voyage_id) if voyage_id else None
        if v is None or (u and v.owner_id != u.id):
            return JSONResponse({"ok": False, "msg": "航线不存在"}, status_code=404)

        pyd = repo.voyage_to_pydantic(v, db)
        fixes = repo.fixes_from(v)

    res, _quote, intel = run_quote(
        pyd, fixes, PricingInput(), with_intel=False, with_ai=True,
    )

    if intel.ai_error:
        return {"ok": False, "msg": intel.ai_error}

    return {
        "ok": True,
        "notes": [
            {
                "label": n.label,
                "value": n.value,
                "unit": n.unit,
                "note": n.note,
                "confidence": n.confidence,
            }
            for n in intel.ai_notes
        ],
        "risk_notes": (intel.ai_data or {}).get("overall_risk_notes") or [],
    }


# ------------------------------------------------------------ 粘贴识别


@app.post("/api/parse")
async def api_parse(request: Request):
    """粘贴文本 → 结构化字段。"""
    u = _user(request)
    if u is None:
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "msg": "请求体非法"}, status_code=400)

    text = (body.get("text") or "").strip()
    hint = (body.get("hint") or "").strip()

    s = _session()
    try:
        result, err = parse.parse_pasted(s, text, extra_hint=hint)
        if err:
            return {"ok": False, "msg": err}

        # 用主数据补全缺失字段
        if result.get("cargo_lines"):
            result["cargo_lines"] = [
                parse.suggest_from_master(s, row) for row in result["cargo_lines"]
            ]
        return {"ok": True, "data": result}
    finally:
        s.close()


# ------------------------------------------------------------ 反馈


@app.get("/feedback", response_class=HTMLResponse)
def feedback_page(request: Request, status: str = ""):
    u = _user(request)
    if u is None:
        return RedirectResponse("/login", status_code=303)
    with database.session_scope() as db:
        items = fbmod.list_feedback(db, status or None)
    return templates.TemplateResponse(
        "feedback.html", _ctx(request, items=items, cur_status=status)
    )


@app.post("/feedback/new")
async def feedback_new(request: Request):
    u = _user(request)
    if u is None:
        return RedirectResponse("/login", status_code=303)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "非法请求"}, status_code=400)

    with database.session_scope() as db:
        fbmod.create_feedback(
            db,
            title=body.get("title", ""),
            description=body.get("description", ""),
            category=body.get("category", "bug"),
            user_id=u.id if u else None,
            screenshot_data_url=body.get("screenshot", ""),
        )
    return {"ok": True}


@app.post("/feedback/{fid}/review")
def feedback_review(request: Request, fid: int, status: str = Form(...), note: str = Form("")):
    require_admin(request)
    with database.session_scope() as db:
        fbmod.review(db, fid, status, note)
    return RedirectResponse("/feedback", status_code=303)


@app.post("/feedback/{fid}/push")
def feedback_push(request: Request, fid: int):
    require_admin(request)
    ok, msg = fbmod.push_to_github(fid)
    return {"ok": ok, "msg": msg}


# ------------------------------------------------------------ API


@app.get("/api/quote")
def api_quote(request: Request, voyage_id: int = 0, margin: float = 8.0):
    u = _user(request)
    if u is None:
        return JSONResponse({"error": "未登录"}, status_code=401)
    with database.session_scope() as db:
        vs = repo.list_voyages(db, owner_id=u.id)
        if not vs:
            return JSONResponse({"error": "无航线"}, status_code=404)
        v = next((x for x in vs if x.id == voyage_id), vs[0])
        pyd = repo.voyage_to_pydantic(v, db)
        fixes = repo.fixes_from(v)

    res, quote, _ = run_quote(pyd, fixes, PricingInput(target_margin_pct=margin))
    return {
        "voyage": v.name,
        "tce": round(res.tce, 2),
        "days": round(res.total_days, 2),
        "total_cost": round(res.total_cost, 2),
        "breakeven": round(quote.breakeven, 2),
        "suggested": round(quote.suggested, 2),
        "range": [round(quote.low, 2), round(quote.high, 2)],
        "warnings": quote.warnings,
    }