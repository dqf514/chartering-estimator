# -*- coding: utf-8 -*-
"""FastAPI 路由。

页面：登录 / 报价 / 航线 / 主数据 / 设置 / 反馈
界面：浅色主题（Tailwind CDN），不限宽度 —— 与用户其他项目风格一致。
"""
from __future__ import annotations

import json
import queue
import secrets
import sys
import threading
import time
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent.parent   # 项目根目录
sys.path.insert(0, str(ROOT))

from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from starlette.middleware.sessions import SessionMiddleware

from app import auth, db as database, feedback as fbmod, llm_admin, models, parse, repo
from app.engine import compute
from app.model import QuirkFixes
from app.pricing import PricingInput
from app.quote import QUOTE_STAGES, build_source_table, rate_sensitivity, run_quote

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


from contextlib import asynccontextmanager


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # 反馈 #14.5：on_event("startup") 已弃用，改 lifespan。
    _startup_logic()
    yield


app = FastAPI(title="航次报价估算器", lifespan=_lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=_load_secret(),
    session_cookie="ce_session",
    same_site="lax",
    https_only=False,
)
templates = Jinja2Templates(directory=str(TEMPLATES))


def numfmt(v, dp: int = 2) -> str:
    """展示用的数字：默认最多 2 位小数并去掉尾随 0。

    644000.0 → 644000；12.50 → 12.5。四舍五入到 2 位会改变数值时
    （佣金率 0.025 会变成 0.03），逐位加到不失真为止 —— 输入框里
    显示的就是要存回去的数，四舍五入一次就把经验值改坏了。
    浮点噪声（0.025000000000000004）按容差判定，不会因此变长。

    经纬度要更多位，用 numfmt(v, 6)。
    """
    if v is None or v == "":
        return ""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if f != f or f in (float("inf"), float("-inf")):  # NaN / inf
        return str(v)

    def fmt(n: int) -> str:
        return f"{f:.{n}f}".rstrip("0").rstrip(".")

    tol = max(abs(f) * 1e-9, 1e-9)
    for n in range(dp, 10):
        s = fmt(n)
        try:
            if abs(float(s) - f) <= tol:
                return s or "0"
        except ValueError:
            return str(v)
    return fmt(9)


templates.env.filters["numfmt"] = numfmt


def _startup_logic() -> None:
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

# 本地静态资源（favicon / 离线 Tailwind）。不含用户数据，可公开挂载。
app.mount("/static", StaticFiles(directory=str(ROOT / "app" / "web" / "static")), name="static")


# 反馈 #3（P0 安全）：原来 /media 直接 StaticFiles 挂整个 data 目录，
# .secret（会话签名密钥）与 chartering.db 都能被匿名下载。
# 改成鉴权路由：只放行 data/feedback/ 下的截图，且必须已登录。
@app.get("/media/{file_path:path}")
async def serve_media(file_path: str, request: Request):
    if auth.current_user_id(request) is None:
        return JSONResponse({"error": "未登录"}, status_code=401)

    parts = [p for p in file_path.split("/") if p not in ("", ".", "..")]
    if not parts or parts[0] != "feedback":
        return JSONResponse({"error": "not found"}, status_code=404)

    target = (database.DATA_DIR / Path(*parts)).resolve()
    fb_root = FEEDBACK_DIR.resolve()
    if not target.is_relative_to(fb_root) or not target.is_file():
        return JSONResponse({"error": "not found"}, status_code=404)

    return FileResponse(target)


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


# 反馈 #14.6：登录/注册加内存级限速 —— 本地部署没人暴力破解是运气，
# 不是设计。5 次失败锁 15 分钟，重启即清空（够用，不引额外依赖）。
_LOGIN_FAILS: dict[str, list[float]] = {}
_LOGIN_LOCK_SECONDS = 15 * 60
_LOGIN_MAX_FAILS = 5


def _login_locked(ip: str) -> bool:
    import time

    now = time.time()
    fails = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < _LOGIN_LOCK_SECONDS]
    _LOGIN_FAILS[ip] = fails
    return len(fails) >= _LOGIN_MAX_FAILS


def _login_fail(ip: str) -> None:
    import time

    _LOGIN_FAILS.setdefault(ip, []).append(time.time())


@app.post("/login", response_class=HTMLResponse)
def login_submit(request: Request, username: str = Form(...), password: str = Form(...)):
    ip = request.client.host if request.client else "?"
    if _login_locked(ip):
        return templates.TemplateResponse(
            "login.html",
            _ctx(request, err="失败次数过多，请 15 分钟后再试"),
            status_code=429,
        )
    with database.session_scope() as db:
        u = auth.authenticate(db, username, password)
        if u is None:
            _login_fail(ip)
            return templates.TemplateResponse(
                "login.html", _ctx(request, err="用户名或密码错误")
            )
        _LOGIN_FAILS.pop(ip, None)
        auth.login_session(request, u)
    return RedirectResponse("/", status_code=303)


@app.post("/register", response_class=HTMLResponse)
def register(request: Request, username: str = Form(...), password: str = Form(...)):
    ip = request.client.host if request.client else "?"
    if _login_locked(ip):
        return templates.TemplateResponse(
            "login.html",
            _ctx(request, err="操作过于频繁，请 15 分钟后再试"),
            status_code=429,
        )
    username = username.strip()
    # 反馈 #14.6：密码最短 8 位；注册失败给统一文案，不暴露用户名是否存在。
    # （admin 默认密码问题按用户要求测试阶段暂不处理，上线前必须改。）
    if not username or len(password) < 8:
        return templates.TemplateResponse(
            "login.html", _ctx(request, err="注册失败：用户名不能为空，密码至少 8 位")
        )
    with database.session_scope() as db:
        if auth.get_user(db, username):
            return templates.TemplateResponse(
                "login.html", _ctx(request, err="注册失败：用户名或密码不符合要求")
            )
        # 不再把首个注册用户自动提成管理员 —— ensure_admin 已在建库时建好
        # admin 账号，注册入口一律普通用户。
        u = auth.create_user(db, username, password, is_admin=False)
        auth.login_session(request, u)
    return RedirectResponse("/", status_code=303)


@app.post("/logout")
def logout(request: Request):
    auth.logout_session(request)
    return RedirectResponse("/login", status_code=303)


# ------------------------------------------------------------ 报价


# ---------------------------------------------------------------- 编辑落库
#
# 自动保存与整页保存必须写出**完全相同**的结果，所以两条路共用这一份。

_OV_FIELDS = (
    "ov_war_risk", "ov_hire_rate_1", "ov_hire_days_1",
    "ov_hire_rate_2", "ov_fo_price", "ov_do_price",
)


class VoyageConflict(Exception):
    """这条航线在我打开之后被别处改过。"""


def _apply_voyage_payload(db, v: models.Voyage, data: dict, *,
                          register_master: bool = True,
                          expect_rev: Optional[int] = None) -> int:
    """把前端提交的编辑载荷写进航线。原地改 ORM 对象，由调用方提交事务。

    返回新的版本号。

    expect_rev 不为空时做乐观锁：库里版本对不上就抛 VoyageConflict，
    **一个字节都不写**。工作台自动保存是「用本页快照整表覆盖」，
    没有这道锁，两个标签页会互相静默回滚 —— A 页改完存回去，
    别处刚改的航距就被打回原值，而且不报任何错。

    register_master=False 用于自动保存：ensure_master_rows 会把输入框里
    **还没打完的名字**原样登记成新的主数据行。主数据是全员共享的，打「新加坡」
    打到一半停一下，库里就会多出 S / SI / SIN 三条，而且每条都会触发一次
    八万多行索引的地理编码扫描。自动保存只写航线自己的行，登记交给显式动作。

    不登记不会造成静默按 0 算：港口不在主数据里时 _calc_gaps 会明确报
    「不在主数据中，装卸率/等泊/装卸费按 0 计算」—— 把安静的错数换成看得见的告警。
    """
    if "name" in data:
        v.name = str(data["name"])[:200]
    if "start_date" in data:
        v.start_date = str(data.get("start_date") or "")[:10]
    if "vessel_id" in data:
        sel = data.get("vessel_id")
        try:
            v.vessel_id = int(sel) if sel else None
        except (TypeError, ValueError):
            pass

    # 乐观锁：先比对版本，对不上就一个字节都不写
    if expect_rev is not None:
        try:
            want = int(expect_rev)
        except (TypeError, ValueError):
            want = None
        if want is not None and (v.rev or 0) != want:
            raise VoyageConflict(
                f"这条航线在别处被改过（页面 rev={want}，库里 rev={v.rev or 0}）。"
                f"为避免覆盖掉那边的修改，本次未保存。"
            )

    cargo_lines = data.get("cargo_lines") or []
    port_calls = data.get("port_calls") or []
    if register_master:
        # 反馈 #9：入库前把港口名对齐到主数据规范名（含本地别名表），
        # 避免中文名与英文规范名在计算里各算各的。
        for cl in cargo_lines:
            for key in ("load_port", "disch_port"):
                if cl.get(key):
                    cl[key] = parse.normalize_port(db, str(cl[key]).strip())
        for pc in port_calls:
            if pc.get("name"):
                pc["name"] = parse.normalize_port(db, str(pc["name"]).strip())
        # 下拉里自由输入的新港口/货种先登记进主数据（空壳，标「待维护」），
        # 否则按名字精确匹配的计算会静默按 0 处理。
        repo.ensure_master_rows(db, cargo_lines, port_calls)
    else:
        # 不登记，但类型要收干净：kind 在 pydantic 里是 Literal，
        # 一个 "LDG "（带空格）或中文值会让整页 500，而坏数据已经落库。
        for pc in port_calls:
            if str(pc.get("kind", "")) not in ("", "LDG", "BB", "DISCHG"):
                pc["kind"] = ""

    repo.save_voyage_detail(db, v, cargo_lines=cargo_lines, port_calls=port_calls)

    if "start_port" in data:
        sp = str(data.get("start_port") or "").strip()
        v.start_port = parse.normalize_port(db, sp) if sp else "ST"

    # 航次级覆盖（反馈 #7）：留空 = None = 沿用模板默认值
    for src in _OV_FIELDS:
        if src in data:
            val = data.get(src)
            if val is None or val == "":
                setattr(v, src, None)
            else:
                try:
                    setattr(v, src, float(val))
                except (TypeError, ValueError):
                    setattr(v, src, None)

    # 必须先 flush 再 expire —— 反过来会把还没落库的赋值（上面这些标量）
    # 直接丢掉，全部变回 None，而且不报错。
    db.flush()
    db.expire_all()

    # 把这条航线上填过的航距攒进船队数据源。只补空不覆盖 ——
    # 让每条航线都能改写已有记录的话，两条航线各存一个值就会来回打架。
    #
    # 注意这跟 register_master 是两回事：那个管「要不要把输入框里的名字
    # 登记成新港口」（半截的名字会污染共享主数据），而航距是用户主动填的数，
    # 该收。之前把收集挂在那个开关上，自动保存永远收不到东西。
    try:
        from datetime import datetime as _dt

        known_ports = {
            p.name.strip().lower() for p in db.scalars(select(models.Port))
        }
        legs = []
        prev = (v.start_port or "").strip()
        if not prev or prev.upper() == "ST":
            # ST 不是真实港口，第一段没有可配对的起点。
            # 不能拿货源行的第一个装港来凑：货源顺序与挂靠顺序不一定一致，
            # 会拼出一个方向相反的假港口对（如 caofeidian→qinhuangdao）。
            prev = ""
        for pc in v.port_calls:
            nm = pc.distance_nm or 0
            # 两端都已经是主数据里的港口才收 —— 否则「Sin」打到一半
            # 存下来的就是一条谁都认不出的记录
            if (prev and pc.name and nm > 0
                    # 自己到自己没有意义 —— 起始港与第一个挂靠港同名时
                    # 会凑出这种对，攒进表里只会是一堆查不出用的记录
                    and prev.strip().lower() != pc.name.strip().lower()
                    and prev.strip().lower() in known_ports
                    and pc.name.strip().lower() in known_ports):
                legs.append({"from": prev, "to": pc.name, "nm": nm})
            prev = pc.name or prev
        # 放在 SAVEPOINT 里：即使攒航距失败，也不能把外层事务（刚保存的航线）
        # 一起标记成待回滚，否则后面的 v.rev 读取会抛 PendingRollbackError 500。
        with db.begin_nested():
            repo.remember_distances(
                db, legs,
                source=f"航线「{v.name}」{_dt.now().strftime('%Y-%m')}",
            )
    except Exception:  # noqa: BLE001
        # 攒数据失败不该连累保存本身
        pass

    v.rev = (v.rev or 0) + 1
    db.flush()
    return v.rev


def _raw_port_inputs(v_orm) -> list[dict]:
    """取**库里存的原始**挂靠港值。

    不能取回填后的值：留空就是要留空，回填出来的经验值只做 placeholder。
    否则一自动保存，「留空=自动取主数据」就被写死成硬编码了。
    """
    return [
        {
            "name": pc.name or "",
            "kind": pc.kind or "",
            "distance_nm": pc.distance_nm or 0,
            "ld_rate": pc.ld_rate or 0,
            "waiting": pc.waiting or 0,
            "port_da": pc.port_da or 0,
            # 吃水/天气修正漏传会变成 0，航速从 11.5 跳到 12.0，
            # 每段海运天数少约 4%，报价更便宜且没有任何提示
            "draft_correction": (
                pc.draft_correction if pc.draft_correction is not None else 0.5
            ),
            "workg_override": pc.workg_override,
        }
        for pc in v_orm.port_calls
    ]


def _dropped_ports(v_orm) -> int:
    """引擎只认前 11 个挂靠港，多出来的会被静默丢弃 —— 必须说破。"""
    return max(0, len(v_orm.port_calls) - 11)


# ---------------------------------------------------------------- 航线地图
#
# 等距圆柱投影。world.svg 是按同一套公式生成的，两边的映射必须一致，
# 否则港口点会画到海上去。
MAP_W, MAP_H = 1000, 500


def _map_xy(lng: float, lat: float) -> tuple[float, float]:
    return (lng + 180.0) / 360.0 * MAP_W, (90.0 - lat) / 180.0 * MAP_H


# 裁剪出来的视野框用 2.5:1，不是底图的 2:1 —— 中栏高度大半被地图占掉了，
# 下面的表格要滚很久才看得见。只压高度不动宽度，横向比例与投影都不变，
# 代价是港口上下的留白从 70% 收到 36%（见 _fit_viewbox）。
MAP_AR = 2.5


def _route_points(v_orm, db) -> dict:
    """把这条航线的港口按挂靠顺序投到地图坐标上。

    顺序：起始港 → 各挂靠港（去重）。坐标来自主数据，没有坐标的港口
    画不出来，得如实说有几个没画 —— 悄悄少画几个点，看地图的人会
    以为航线本来就这么短。
    """
    coords = {
        p.name.strip().lower(): (p.latitude, p.longitude)
        for p in db.scalars(select(models.Port))
        if p.latitude is not None and p.longitude is not None
    }

    order: list[str] = []
    sp = (v_orm.start_port or "").strip()
    if sp and sp.upper() != "ST":
        order.append(sp)
    for cl in v_orm.cargo_lines:
        for key in ("load_port", "disch_port"):
            n = (getattr(cl, key) or "").strip()
            if n and n not in order:
                order.append(n)
    for pc in v_orm.port_calls:
        n = (pc.name or "").strip()
        if n and n not in order:
            order.append(n)

    pts, missing = [], []
    for n in order:
        c = coords.get(n.strip().lower())
        if c is None:
            missing.append(n)
            continue
        x, y = _map_xy(float(c[1]), float(c[0]))
        pts.append({"name": n, "x": round(x, 1), "y": round(y, 1)})

    # 不画航迹线，所以这里也不再把相邻点连成段。
    # 大圆航线实测 13 个点里 7 个穿陆地（东亚→西非那条走蒙古—里海—阿拉伯—
    # 撒哈拉，东南亚→南非那条直接切过印度与非洲大陆），画出来是误导。
    # 真要做航迹得走苏伊士/马六甲/好望角这类 chokepoint 路由，是另一套东西。

    vb = _fit_viewbox(pts)
    return {"points": pts, "missing": missing, "total": len(order),
            "viewbox": vb, "k": _vb_w(vb) / 780.0}


def _vb_w(vb: str) -> float:
    try:
        return float(vb.split()[2])
    except (IndexError, ValueError):
        return float(MAP_W)


def _fit_viewbox(pts: list[dict]) -> str:
    """按港口分布裁剪视野。

    整张世界图对一条中国—西非航线来说大半是空的，两个点缩在角落根本
    看不清彼此。按包围盒放大才读得出航迹；航线本身绕了大半个地球时
    （包围盒超过世界的四分之三）才退回整图。
    """
    if not pts:
        return f"0 0 {MAP_W} {MAP_H}"
    xs = [p["x"] for p in pts]
    ys = [p["y"] for p in pts]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)

    # 至少留出这么大一片，单点航线也不至于怼到脸上
    span_x = max(x1 - x0, 90.0)
    span_y = max(y1 - y0, 45.0)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2

    # 宽度按留白系数算，高度再压扁到 MAP_AR。压高度不会拉变形 ——
    # viewBox 与元素同比，SVG 就是等比缩放，只是上下少显示一截。
    # 少多少：h = w/MAP_AR ≥ span_y/MAP_AR × 1.7 = 1.36 × 纵向跨度，
    # 港口上下的留白从原来的 70% 收到 36%，点不会被裁掉。
    w = max(span_x * 1.7, span_y * 2 * 1.7)
    h = w / MAP_AR
    # 绕了大半个地球时不裁：整图本来就要完整显示，裁了会丢港口
    if w > MAP_W * 0.78:
        w, h = MAP_W, MAP_H
    x0 = min(max(cx - w / 2, 0.0), MAP_W - w)
    y0 = min(max(cy - h / 2, 0.0), MAP_H - h)
    return f"{x0:.0f} {y0:.0f} {w:.0f} {h:.0f}"


def _port_coords(db) -> dict:
    """港口名（小写）→ (纬度, 经度)。只收有坐标的。"""
    return {
        p.name.strip().lower(): (p.latitude, p.longitude)
        for p in db.scalars(select(models.Port))
        if p.latitude is not None and p.longitude is not None
    }


def _leg_hints(v_orm, coords: dict, db) -> list[dict]:
    """每一段挂靠的航距提示。

    优先级：
      1. 船队数据源里已有的数（port_distances）—— 带来源，可一键采纳
      2. 两点直线距离 —— 只是**下限**，真实航程要绕海岸与海峡，只会更长

    没有航距数据库可用（免费的是 AIS 轨迹与海岸线这些原料，不是答案），
    所以船队自己填过的数就是最靠谱的数据源。见 app/models.PortDistance。
    """
    from app import routing

    def coord(name: str):
        return coords.get((name or "").strip().lower())

    # 第一段从起始港算起；起始港是 ST 时退回第一个装货港
    order = list(v_orm.port_calls)
    prev_name = (v_orm.start_port or "").strip()
    if not prev_name or prev_name.upper() == "ST":
        # 同 _apply_voyage_payload：ST 不算真实港口，第一段没有港口对，
        # 不能拿货源行装港来凑（顺序不一致时会造出反向的假航段）。
        prev_name = ""

    # 先把这一段段要查的港口对凑齐，一次查完
    names = [prev_name] + [(pc.name or "") for pc in order]
    pairs = [(names[i], names[i + 1]) for i in range(len(order))]
    known = repo.lookup_distances(pairs, db)

    hints = []
    for i, pc in enumerate(order):
        a, b = coord(prev_name), coord(pc.name)
        rec = known.get(repo.distance_pair_key(prev_name, pc.name))
        if a is None or b is None:
            # 没坐标就没有下限，但船队记录过的数照样能用
            hints.append({
                "nm": None, "from": prev_name or "—", "detour": False,
                "known": rec,
            } if rec else None)
        else:
            blocked, frac = routing.leg_blocked(a, b)
            hints.append({
                "nm": round(routing.hav_nm(a, b)),
                "from": prev_name or "—",
                # 直线本身穿大陆：说明这条腿必须绕，实际航程会明显更长
                "detour": blocked and frac > 0.3,
                "known": rec,
            })
        prev_name = pc.name or prev_name
    return hints


def _edit_rows(v_orm) -> dict:
    """可编辑表格的初值：取**库里存的原始**值，不取回填后的。

    留空就是要留空。回填出来的经验值只做 placeholder（灰字提示），
    否则一自动保存就把「留空 = 自动取主数据」写死成硬编码了 ——
    以后改主数据默认值，这条航线纹丝不动。
    """
    return {
        "cargo": [
            {
                "cargo": c.cargo or "",
                "mt": c.mt or 0,
                "rt": c.rt or 0,
                "freight": c.freight or 0,
                "liner_in": c.liner_in or 0,
                "liner_out": c.liner_out or 0,
                "comm": c.comm or 0,
                "load_port": c.load_port or "",
                "disch_port": c.disch_port or "",
            }
            for c in v_orm.cargo_lines
        ],
        "ports": _raw_port_inputs(v_orm),
    }


def _extra_warnings(pyd, res, voyage_orm, fixes=None) -> list[str]:
    """报价之外还要补的告警：舱容超限、主数据缺口、口径提醒。

    首屏、整页重算、导出、自动重算四个渲染点**必须调同一个**。
    少调一处的话，那条告警就只在部分页面出现 —— 而缺告警的那一处
    恰好是用户要发给客户的（导出），等于没有。
    """
    out = list(_capacity_warnings(pyd, res))
    out.extend(_calc_gaps(pyd, voyage_orm))
    dropped = _dropped_ports(voyage_orm)
    if dropped:
        out.append(
            f"有 {dropped} 个挂靠港未计入航次：原始模型表的排程区只有 11 行，"
            f"第 12 个起引擎不认。要减港，或拆成两条航线。"
        )
    # 口径提醒也进 warnings —— 以前它只画在模板里，导出与打印都带不上，
    # 客户拿到未修正口径的价却看不到任何说明
    if fixes is not None and (not fixes.dedupe_port_da or not fixes.dedupe_cargo_claim):
        out.append(
            "当前为原始模型表口径：PORT D/A 与 CARGO CLAIM 各重复计入一次，"
            "使成本虚高、TCE 被低估 3~11%。"
        )
    return out


def _apply_cached_bunker(pyd) -> bool:
    """只吃缓存、绝不联网：把已抓到的实测油价套到加油港上。

    首屏 index() 走的是 run_quote(with_intel=True, intel_stale=True)，
    会用上缓存里的实测 VLSFO。导出与自动重算如果干脆 with_intel=False，
    算出来的就是模板价 —— 用户敲第一个字或点一下导出，报价就跳一次，
    而且往便宜的方向跳，一趟一千多吨的航次差价能到几十万美元。

    几条路必须用同一个油价来源。这里直接读缓存：intel_stale=True 在缓存
    缺失时仍会联网（每个源最长 75 秒），编辑与导出等不起。
    """
    from app.intel.sources import cache_get

    changed = False
    new_stops = []
    for name, price in pyd.bunkers.fo_stops:
        key = "bunker_" + name.strip().lower().replace(" ", "-")
        c = cache_get(key, allow_stale=True)
        val = c.get("value") if c else None
        if isinstance(val, (int, float)) and abs(float(val) - price) > 0.01:
            new_stops.append((name, float(val)))
            changed = True
        else:
            new_stops.append((name, price))
    if changed:
        pyd.bunkers.fo_stops = new_stops
    return changed


def _recalc(pyd, fixes, voyage_orm, margin, band):
    """几条渲染路径共用的「算一次」。

    首屏、整页重算、自动重算都从这里走 —— 各写各的 run_quote 调用，
    迟早有一处的 with_intel 或告警跟别人不一样，而用户看不出来。
    """
    res, quote, intel = run_quote(
        pyd, fixes, PricingInput(target_margin_pct=margin, band_pct=band),
        with_intel=False, with_ai=False,
    )
    quote.warnings.extend(_extra_warnings(pyd, res, voyage_orm, fixes))
    return res, quote, intel, rate_sensitivity(pyd, fixes)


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
        # 可编辑表格的初值必须在会话内取（出了会话就脱离实例）
        edit_rows = _edit_rows(target)
        route = _route_points(target, db)
        leg_hints = _leg_hints(target, _port_coords(db), db)
        vessels = list(db.scalars(
            select(models.Vessel)
            .where(models.Vessel.is_archived.is_(False))
            .order_by(models.Vessel.name)))
        ports = list(db.scalars(
            select(models.Port)
            .where(models.Port.is_archived.is_(False))
            .order_by(models.Port.name)))
        cargos = list(db.scalars(
            select(models.CargoType)
            .where(models.CargoType.is_archived.is_(False))
            .order_by(models.CargoType.name)))

    # AI 分析默认**不在页面加载时跑** —— 本地 35B 推理模型实测要 40~50 秒，
    # 挂在首屏会让整个报价页卡住。改成点按钮按需触发（/api/ai-analyze）。
    #
    # 这里仍然真联网取数（intel_stale=True，缓存优先）：首屏要给用户最新的
    # 行情与实测油价。代价是缓存缺失时会等网络 —— 但它与自动重算的差别
    # 只有一处，就是油价，而油价那边已经由 _apply_cached_bunker 对齐。
    res, quote, intel = run_quote(
        pyd, fixes,
        PricingInput(
            target_margin_pct=target.target_margin_pct,
            band_pct=target.band_pct,
        ),
        with_ai=False,
        intel_stale=True,
    )

    # 反馈 #10：舱容与主数据缺口显式化；装卸率敏感性随页给出
    quote.warnings.extend(_extra_warnings(pyd, res, target, fixes))
    sensitivity = rate_sensitivity(pyd, fixes)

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
            sensitivity=sensitivity,
            edit_rows=edit_rows,
            route=route,
            leg_hints=leg_hints,
            vessels=vessels,
            ports=ports,
            cargos=cargos,
            quote_stages=QUOTE_STAGES,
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


def _calc_gaps(pyd, voyage_orm: models.Voyage) -> list[str]:
    """反馈 #10：把「安静按 0 算」的口径缺口显式报出来。

    只检查真正参与装卸的港口（货源装/卸港 + kind=LDG/DISCHG 的挂靠），
    纯加油港（BB、load_rate=0 属正常状态）不算缺口。
    """
    gaps: list[str] = []
    with database.session_scope() as db:
        masters = {
            p.name.strip().lower(): p
            for p in db.scalars(select(models.Port))
        }
        # 哪些港口真的在装卸货
        active: dict[str, str] = {}   # lower name → "load"|"disch"
        for cl in pyd.cargo_lines:
            if cl.load_port:
                active.setdefault(cl.load_port.strip().lower(), "load")
            if cl.disch_port:
                active.setdefault(cl.disch_port.strip().lower(), "disch")
        for pc in pyd.port_calls:
            if pc.kind in ("LDG", "DISCHG") and pc.name:
                active.setdefault(pc.name.strip().lower(), "disch")

        seen: set[str] = set()
        for name_l, role in active.items():
            if name_l in seen:
                continue
            seen.add(name_l)
            m = masters.get(name_l)
            if m is None:
                gaps.append(
                    f"港口「{name_l}」不在主数据中，装卸率/等泊/装卸费按 0 计算，"
                    "请到「主数据 → 港口」维护"
                )
                continue
            zero_fields = []
            if (m.load_rate or 0) <= 0 and (m.discharge_rate or 0) <= 0:
                zero_fields.append("装卸率")
            if (m.default_waiting or 0) <= 0:
                zero_fields.append("等泊天数")
            if (m.default_da or 0) <= 0:
                zero_fields.append("港口装卸费")
            if zero_fields:
                gaps.append(
                    f"港口「{m.name}」的 {'、'.join(zero_fields)} 在主数据里是 0，"
                    "计算按 0 处理 —— 请确认是否漏维护"
                )
    return gaps


def _capacity_warnings(pyd, res) -> list[str]:
    """反馈 #10：加油量超过舱容要报出来，别让「需加油 X 吨」悄悄超舱。"""
    out = []
    cap = pyd.vessel.bunker_capacity or 0
    if cap > 0:
        if getattr(res, "fo_to_buy", 0) > cap:
            out.append(
                f"燃油需求 {res.fo_to_buy:,.0f} 吨超过舱容 {cap:,.0f} 吨，"
                "建议分港加油或调整航速"
            )
        if getattr(res, "do_to_buy", 0) > cap:
            out.append(
                f"柴油需求 {res.do_to_buy:,.0f} 吨超过舱容 {cap:,.0f} 吨"
            )
    return out


class _VoyageGone(Exception):
    """航线不存在或不属于当前用户。不渲染，也不写历史。"""


def _recalc_page(request, u, *, voyage_id, drop_first_leg, dedupe_port_da,
                 dedupe_cargo_claim, use_curve, target_margin, band,
                 fo_price, do_price, persist, quote_no, customer, valid_until,
                 with_intel, progress=None) -> str:
    """跑一次完整重算并渲染报价单，返回 HTML 字符串。

    普通提交与流式提交走的是**同一个函数**。两条路各写一份的话，
    数字迟早对不上，而这是报价工具最不能出的错。

    progress 只影响「什么时候报」，不影响算出什么。
    """
    with database.session_scope() as db:
        target = db.get(models.Voyage, voyage_id)
        if target is None or target.owner_id != u.id:
            raise _VoyageGone()

        # 反馈 #10.5：报价试算不应静默改写航线默认值。
        # 只有勾选「保存为航线默认」才把参数写回航线。
        if persist == "1":
            target.target_margin_pct = target_margin
            target.band_pct = band
            target.fix_drop_first_leg = drop_first_leg == "1"
            target.fix_dedupe_port_da = dedupe_port_da == "1"
            target.fix_dedupe_cargo_claim = dedupe_cargo_claim == "1"
            target.fix_use_curve = use_curve == "1"
            db.flush()

        pyd = repo.voyage_to_pydantic(target, db)
        edit_rows = _edit_rows(target)
        route = _route_points(target, db)
        leg_hints = _leg_hints(target, _port_coords(db), db)
        vessels = list(db.scalars(
            select(models.Vessel)
            .where(models.Vessel.is_archived.is_(False))
            .order_by(models.Vessel.name)))
        ports = list(db.scalars(
            select(models.Port)
            .where(models.Port.is_archived.is_(False))
            .order_by(models.Port.name)))
        cargos = list(db.scalars(
            select(models.CargoType)
            .where(models.CargoType.is_archived.is_(False))
            .order_by(models.CargoType.name)))

    # 反馈 #10.6：FO/DO 价格分开覆盖，留空(0)=不覆盖
    if fo_price > 0:
        pyd.bunkers.fo_stops = [(n, fo_price) for n, _ in pyd.bunkers.fo_stops]
    if do_price > 0:
        pyd.bunkers.do_stops = [(n, do_price) for n, _ in pyd.bunkers.do_stops]

    fixes = QuirkFixes(
        drop_first_leg_days=drop_first_leg == "1",
        dedupe_port_da=dedupe_port_da == "1",
        dedupe_cargo_claim=dedupe_cargo_claim == "1",
        use_consumption_curve=use_curve == "1",
    )

    # 显式点「重算报价」= 真联网取数（不吃过期缓存）
    res, quote, intel = run_quote(
        pyd, fixes,
        PricingInput(target_margin_pct=target_margin, band_pct=band),
        with_intel=(with_intel == "1"),
        with_ai=False,   # 同上：AI 分析走按需触发，不卡在表单提交里
        progress=progress,
    )

    quote.warnings.extend(_extra_warnings(pyd, res, target, fixes))
    sensitivity = rate_sensitivity(pyd, fixes)

    quote_no = quote_no.strip()
    if not quote_no:
        from datetime import datetime

        quote_no = "Q" + datetime.now().strftime("%y%m%d-%H%M%S")

    if progress is not None:
        progress("save", "", 0, 0)
    with database.session_scope() as db:
        db.add(
            models.Quote(
                user_id=u.id,
                voyage_id=voyage_id,
                voyage_name=target.name,
                quote_no=quote_no,
                customer=customer.strip(),
                valid_until=valid_until.strip(),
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

    if progress is not None:
        progress("render", "", 0, 0)
    return templates.get_template("quote.html").render(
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
            sensitivity=sensitivity,
            edit_rows=edit_rows,
            route=route,
            leg_hints=leg_hints,
            vessels=vessels,
            ports=ports,
            cargos=cargos,
            quote_stages=QUOTE_STAGES,
            param_state={
                "target_margin": target_margin,
                "band": band,
                "fo_price": fo_price,
                "do_price": do_price,
                "persist": persist == "1",
                "with_intel": with_intel == "1",
                "quote_no": quote_no,
                "customer": customer.strip(),
                "valid_until": valid_until.strip(),
            },
        )
    )


# ---------------------------------------------------------------- 重算进度
#
# 一次重算要 10 秒上下，冷缓存时更久，而这期间页面是完全冻住的。
# 进度得是真进度 —— 拿计时器编一条会走的进度条，比没有进度条更坏：
# 它会在算完很久之后还在「取行情」，或者在真正卡住时显示 99%。
#
# 所以走流式：重算放在线程里跑，进度事件从队列推出来。
# 最后一段不是 HTML 而是**一次性取页的 token** —— 页面字节与普通提交
# 完全同一份渲染结果，不做第二次计算，也不存在「两条路两个数」。

_FINAL_TTL = 300.0        # 秒。够点一次跳转，不够被人反复刷
_FINAL_MAX = 16           # 一页报价单百来 KB，最多攒这么多
_final_lock = threading.Lock()
_final_results: "OrderedDict[str, tuple[int, str, float]]" = OrderedDict()


def _put_final(user_id: int, html: str) -> str:
    token = secrets.token_urlsafe(24)
    now = time.time()
    with _final_lock:
        for k in [k for k, (_, _, ts) in _final_results.items() if now - ts > _FINAL_TTL]:
            _final_results.pop(k, None)
        while len(_final_results) >= _FINAL_MAX:
            _final_results.popitem(last=False)
        _final_results[token] = (user_id, html, now)
    return token


def _nd(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False) + "\n"


def _recalc_stream(request, u, **kw):
    """把 _recalc_page 拆成「进度事件…最后给一个取页 token」。

    重算放在工作线程里跑，好让进度边算边推。那个线程只从 request 里
    **读**两样东西：会话里的用户 id（已签名的 cookie 解出来的内存字典）
    和 URL 路径；数据库一律自己开会话。没有跨线程写。

    用户中途关掉页面：流断了，但工作线程仍会把这次报价算完并记进历史 ——
    那一次确实算过，历史该有。不假装它没发生。
    """
    q: "queue.Queue" = queue.Queue()

    def progress(stage, detail, done, total):
        q.put(("step", stage, detail, done, total))

    box: dict = {}

    def work():
        try:
            box["html"] = _recalc_page(request, u, progress=progress, **kw)
        except _VoyageGone:
            box["gone"] = True
        except BaseException as e:  # noqa: BLE001  错误要如实报出去
            box["err"] = f"{type(e).__name__}: {e}"
        finally:
            q.put(("end", "", "", 0, 0))

    threading.Thread(target=work, daemon=True).start()

    def gen():
        # 阶段清单先发一帧，前端照它把台阶画出来
        yield _nd({"type": "plan", "stages": [list(s) for s in QUOTE_STAGES]})
        while True:
            try:
                kind, stage, detail, done, total = q.get(timeout=0.25)
            except queue.Empty:
                continue
            if kind == "end":
                break
            yield _nd({"type": "step", "stage": stage, "detail": detail,
                       "done": done, "total": total})
        if box.get("gone"):
            yield _nd({"type": "error", "msg": "航线不存在"})
            return
        if "err" in box:
            yield _nd({"type": "error", "msg": box["err"]})
            return
        yield _nd({"type": "done",
                   "url": f"/quote/final/{_put_final(u.id, box['html'])}"
                          f"?voyage_id={kw['voyage_id']}"})

    return StreamingResponse(gen(), media_type="application/x-ndjson")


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
    do_price: float = Form(0.0),
    persist: str = Form("0"),
    quote_no: str = Form(""),
    customer: str = Form(""),
    valid_until: str = Form(""),
    with_intel: str = Form("1"),
):
    u = _user(request)
    if u is None:
        return RedirectResponse("/login", status_code=303)

    kw = dict(
        voyage_id=voyage_id, drop_first_leg=drop_first_leg,
        dedupe_port_da=dedupe_port_da, dedupe_cargo_claim=dedupe_cargo_claim,
        use_curve=use_curve, target_margin=target_margin, band=band,
        fo_price=fo_price, do_price=do_price, persist=persist,
        quote_no=quote_no, customer=customer, valid_until=valid_until,
        with_intel=with_intel,
    )

    # 前端带这个 Accept 才流式；普通表单提交照旧一次出整页，
    # 没 JS 也一样能用
    if "application/x-ndjson" not in request.headers.get("accept", ""):
        try:
            return HTMLResponse(_recalc_page(request, u, progress=None, **kw))
        except _VoyageGone:
            return RedirectResponse("/", status_code=303)
    return _recalc_stream(request, u, **kw)


@app.get("/quote/final/{token}", response_class=HTMLResponse)
def quote_final(request: Request, token: str, voyage_id: int = 0):
    """取回刚算好的那一页。一次性：读过就没了。

    过期或已被读过就退回工作台 —— 那条航线的数据还在，重新算一次就是。
    """
    u = _user(request)
    if u is None:
        return RedirectResponse("/login", status_code=303)
    html = None
    with _final_lock:
        hit = _final_results.pop(token, None)
        if hit and hit[0] == u.id and time.time() - hit[2] <= _FINAL_TTL:
            html = hit[1]
    if html is None:
        return RedirectResponse(f"/?voyage_id={voyage_id}", status_code=303)
    return HTMLResponse(html)


@app.get("/quote/export")
def quote_export(
    request: Request,
    voyage_id: int = 0,
    target_margin: Optional[float] = None,
    band: Optional[float] = None,
    fo_price: Optional[float] = None,
    do_price: Optional[float] = None,
    drop_first_leg: Optional[int] = None,
    dedupe_port_da: Optional[int] = None,
    dedupe_cargo_claim: Optional[int] = None,
    use_curve: Optional[int] = None,
):
    """反馈 #11：报价单导出 CSV（Excel 可直接打开，带 BOM 防中文乱码）。

    利润率/波段/油价/口径开关都由页面上的输入框带过来。
    以前这里只读库里存的值，于是出现「屏幕上一个价、客户收到另一个价」：
    勾了「去重 PORT D/A」屏幕 58.92，导出 59.74，5 万吨计费吨差 4.1 万美元，
    而 CSV 里一个字都没提两者口径不同。
    没带的参数（无 JS、或直接敲 URL）才退回航线默认值。
    """
    u = _user(request)
    if u is None:
        return RedirectResponse("/login", status_code=303)

    with database.session_scope() as db:
        vs = repo.list_voyages(db, owner_id=u.id)
        if not vs:
            return RedirectResponse("/", status_code=303)
        v = next((x for x in vs if x.id == voyage_id), vs[0])
        pyd = repo.voyage_to_pydantic(v, db)
        saved = repo.fixes_from(v)
        margin = target_margin if target_margin is not None else v.target_margin_pct
        band_pct = band if band is not None else v.band_pct

    # 口径开关：带了就按带的算，没带才回落库里存的
    def _flag(raw, fallback):
        return fallback if raw is None else raw == 1

    fixes = QuirkFixes(
        drop_first_leg_days=_flag(drop_first_leg, saved.drop_first_leg_days),
        dedupe_port_da=_flag(dedupe_port_da, saved.dedupe_port_da),
        dedupe_cargo_claim=_flag(dedupe_cargo_claim, saved.dedupe_cargo_claim),
        use_consumption_curve=_flag(use_curve, saved.use_consumption_curve),
    )

    # 反馈 #10.6：FO/DO 分开覆盖，留空 = 不覆盖
    if fo_price and fo_price > 0:
        pyd.bunkers.fo_stops = [(n, fo_price) for n, _ in pyd.bunkers.fo_stops]
    if do_price and do_price > 0:
        pyd.bunkers.do_stops = [(n, do_price) for n, _ in pyd.bunkers.do_stops]
    if not (fo_price and fo_price > 0):
        # 与首屏同源：缓存里的实测油价，不联网
        _apply_cached_bunker(pyd)

    res, quote, _intel = run_quote(
        pyd, fixes, PricingInput(target_margin_pct=margin, band_pct=band_pct),
        with_intel=False, with_ai=False,
    )
    quote.warnings.extend(_extra_warnings(pyd, res, v, fixes))

    import csv
    import io
    from datetime import datetime

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["航次报价单"])
    w.writerow(["航线", pyd.name])
    w.writerow(["导出时间", datetime.now().strftime("%Y-%m-%d %H:%M")])
    w.writerow([])
    w.writerow(["指标", "数值", "单位"])
    for label, val, unit in [
        ("建议报价", round(quote.suggested, 2), "$/计费吨"),
        ("报价区间下限", round(quote.low, 2), "$/计费吨"),
        ("报价区间上限", round(quote.high, 2), "$/计费吨"),
        ("盈亏平衡价", round(quote.breakeven, 2), "$/计费吨"),
        ("航次天数", round(res.total_days, 1), "天"),
        ("计费吨合计", round(res.total_rt, 0), "吨"),
        ("总成本", round(res.total_cost, 0), "$"),
        ("租船费", round(res.hire_cost, 0), "$"),
        ("TCE（扣租前）", round(res.tce, 0), "$/天"),
        ("扣租后利润", round(quote.profit, 0), "$"),
        ("按建议价成交 TCE", round(quote.tce, 0), "$/天"),
    ]:
        w.writerow([label, val, unit])
    w.writerow([])
    w.writerow(["成本构成", "金额($)"])
    for label, amount in quote.cost_breakdown:
        w.writerow([label, round(amount, 0)])
    w.writerow(["合计", round(sum(a for _, a in quote.cost_breakdown), 0)])
    if quote.warnings:
        w.writerow([])
        w.writerow(["风险提示"])
        for warn in quote.warnings:
            w.writerow([warn])

    data = "﻿" + buf.getvalue()   # BOM：Excel 打开不乱码
    filename = f"quote_{pyd.name}_{datetime.now().strftime('%Y%m%d')}.csv"
    from urllib.parse import quote as _urlquote

    return Response(
        content=data.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": (
                f"attachment; filename*=UTF-8''{_urlquote(filename)}"
            )
        },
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
        # 反馈 #12.4：「ST」是行话，列表里换成可读的起始港。
        # 航线行本身仍存 ST（引擎口径不动），只在展示层翻译。
        rows = []
        for v in vs:
            disp = v.start_port or "—"
            if disp.upper() == "ST":
                first = next(
                    (c.load_port for c in v.cargo_lines if c.load_port), ""
                )
                disp = first or "—"
            rows.append({"v": v, "start_display": disp})
    return templates.TemplateResponse(
        "voyages.html", _ctx(request, voyages=vs, vessel_rows=rows, vessels=vessels)
    )


@app.post("/voyages/new", response_class=HTMLResponse)
def voyage_new(
    request: Request,
    name: str = Form(...),
    vessel_id: str = Form(""),
    start_port: str = Form("ST"),
    start_date: str = Form(""),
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
            start_date=start_date.strip(),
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
                    "workg_override": p.workg_override,
                }
                for p in v.port_calls
            ],
        }
    return templates.TemplateResponse(
        "voyage_edit.html", _ctx(request, ports=ports, cargos=cargos, vessels=vessels, **data)
    )


@app.post("/voyages/{vid}/save", response_class=HTMLResponse)
def voyage_save(request: Request, vid: int, payload: str = Form(...)):
    """保存货源与港口挂靠。payload 是 JSON。

    编辑逻辑与 /api/voyage/{vid}/live 共用 `_apply_voyage_payload` —— 两条路
    必须写出同样的结果。这条路由留着当无 JS 时的兜底。
    """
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
        _apply_voyage_payload(db, v, data)
    return RedirectResponse(f"/?voyage_id={vid}&saved=1", status_code=303)


@app.post("/api/voyage/{vid}/live")
async def api_voyage_live(request: Request, vid: int):
    """工作台自动保存 + 自动重算。返回**渲染好的 HTML 片段**。

    与 POST /quote 刻意有三点不同：
      1. 不写 models.Quote 历史 —— 打字停手就记一条会刷爆报价历史，
         历史只由「定稿」按钮产生
      2. with_intel=False —— 编辑时不联网，油价吃缓存（与首屏同源）
      3. 返回 HTML 片段而不是数据 —— 数字格式化与告警分级**只有 Jinja 一套**。
         若改由前端 JS 拼数字，就等于有两套格式化器要靠人肉对齐，
         改了一边另一边悄悄不对，而这是报价工具最不能出的错。
    """
    u = _user(request)
    if u is None:
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "msg": "请求体非法"}, status_code=400)

    seq = data.get("seq", 0)
    params = data.get("params") or {}
    fixes_in = params.get("fixes") or {}

    # 写与读分开两个会话：写事务不该在算报价期间一直开着
    with database.session_scope() as db:
        v = db.get(models.Voyage, vid)
        if v is None or v.owner_id != u.id:
            # API 路由绝不能重定向：fetch() 会跟着跳，把一整页 HTML
            # 当成结果交给打补丁的代码
            return JSONResponse({"ok": False, "msg": "航线不存在"}, status_code=404)
        # 自动保存不登记主数据（详见 _apply_voyage_payload）
        try:
            new_rev = _apply_voyage_payload(
                db, v, data, register_master=False,
                expect_rev=data.get("rev"),
            )
        except VoyageConflict as e:
            # 明确告诉用户「别处改过、我没覆盖」，而不是拿本页快照盖掉那边
            return JSONResponse({"ok": False, "conflict": True, "msg": str(e)},
                                status_code=409)

        # persist 才落地利润率/波段/口径开关 —— 与 post_quote 同一套语义
        if params.get("persist"):
            try:
                v.target_margin_pct = float(params.get("target_margin"))
                v.band_pct = float(params.get("band"))
            except (TypeError, ValueError):
                pass
            v.fix_drop_first_leg = bool(fixes_in.get("drop_first_leg"))
            v.fix_dedupe_port_da = bool(fixes_in.get("dedupe_port_da"))
            v.fix_dedupe_cargo_claim = bool(fixes_in.get("dedupe_cargo_claim"))
            v.fix_use_curve = bool(fixes_in.get("use_curve"))

    with database.session_scope() as db:
        v = db.get(models.Voyage, vid)
        pyd = repo.voyage_to_pydantic(v, db)
        edit_rows = _edit_rows(v)
        margin0, band0 = v.target_margin_pct, v.band_pct
        fixes0 = repo.fixes_from(v)

    def _num(raw, fallback):
        try:
            return float(raw)
        except (TypeError, ValueError):
            return fallback

    margin, band = _num(params.get("target_margin"), margin0), _num(params.get("band"), band0)

    def _pos(x):
        try:
            f = float(x)
            return f if f > 0 else None
        except (TypeError, ValueError):
            return None

    fo, do = _pos(params.get("fo_price")), _pos(params.get("do_price"))
    if fo is not None:
        pyd.bunkers.fo_stops = [(n, fo) for n, _ in pyd.bunkers.fo_stops]
    if do is not None:
        pyd.bunkers.do_stops = [(n, do) for n, _ in pyd.bunkers.do_stops]
    if fo is None:
        _apply_cached_bunker(pyd)   # 与首屏同一个油价来源

    fixes = QuirkFixes(
        drop_first_leg_days=bool(fixes_in.get("drop_first_leg", fixes0.drop_first_leg_days)),
        dedupe_port_da=bool(fixes_in.get("dedupe_port_da", fixes0.dedupe_port_da)),
        dedupe_cargo_claim=bool(fixes_in.get("dedupe_cargo_claim", fixes0.dedupe_cargo_claim)),
        use_consumption_curve=bool(fixes_in.get("use_curve", fixes0.use_consumption_curve)),
    )

    res, quote, _intel, sensitivity = _recalc(pyd, fixes, v, margin, band)

    ctx = dict(
        request=request, user=u, current=v, v=pyd, res=res, quote=quote,
        fixes=fixes, sensitivity=sensitivity, edit_rows=edit_rows,
        ports=[], cargos=[], vessels=[],
    )
    return {
        "ok": True,
        "seq": seq,
        "rev": new_rev,
        "saved_at": datetime.now().strftime("%H:%M:%S"),
        "name": v.name,
        # 换了船，顶栏那行船名要跟着变 —— 否则数字变了船名没变，看着像出错
        "vessel_label": (
            f"{pyd.vessel.name} · {pyd.vessel.dwt:,.0f} DWT · {pyd.vessel.built_year} 年建造"
            if v.vessel_id else "未绑定船舶（用默认参数）"
        ),
        "results": templates.get_template("_wb_results.html").render(**ctx),
        "alerts": templates.get_template("_wb_alerts.html").render(**ctx),
        "legs": templates.get_template("_wb_legs.html").render(**ctx),
        "alert_count": len(quote.warnings),
    }


@app.post("/voyages/{vid}/delete")
def voyage_delete(request: Request, vid: int):
    u = _user(request)
    if u is None:
        return RedirectResponse("/login", status_code=303)
    with database.session_scope() as db:
        v = db.get(models.Voyage, vid)
        if v is not None and v.owner_id == u.id:
            # 反馈 #5（P0）：报价记录的外键没有 ondelete，直接删航线会 500。
            # 历史报价保留（脱钩），航线本身删除。
            db.query(models.Quote).filter_by(voyage_id=vid).update(
                {"voyage_id": None}
            )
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
    "distances": (models.PortDistance, ["port_a", "port_b", "nm",
                                        "via", "source", "remark"]),
}

# 列表排序。默认按 id（新加的在后面），航距表按港口对排 ——
# 几十上百条记录里找一对港口，按 id 排等于找不到。
TAB_ORDER = {
    "distances": lambda m: [m.port_a, m.port_b],
}

# 反馈 #14.1：按字段类型收敛输入 —— 数值字段收字符串会写进 SQLite 变成
# 「文本数字」，后续 float() 聚合直接炸。垃圾输入宁可 400 也不要静默吞。
_NUMERIC_FIELDS = {
    "dwt", "grt", "built_year", "speed_ballast", "speed_laden",
    "fo_ballast", "fo_laden", "latitude", "longitude", "load_rate",
    "discharge_rate", "default_waiting", "default_da", "default_distance",
    "default_freight", "default_comm", "wm_factor",
    # 航距。不进这个集合的话会被当字符串存成「文本数字」，
    # 之后 float() 聚合直接炸
    "nm",
}


def _coerce_fields(fields: list[str], vals: dict) -> dict:
    """返回收敛后的 dict；数值字段非法时抛 ValueError。"""
    nullable = {"latitude", "longitude"}   # 其余数值列 NOT NULL，空 → 0
    out: dict = {}
    for f in fields:
        if f not in vals:
            continue
        raw = vals[f]
        if f in _NUMERIC_FIELDS:
            if raw is None or raw == "":
                out[f] = None if f in nullable else 0.0
                continue
            try:
                out[f] = float(raw)
            except (TypeError, ValueError):
                raise ValueError(f"字段 {f} 需要是数字，收到「{raw}」")
        else:
            out[f] = str(raw)[:200]
    return out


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
            order = TAB_ORDER.get(t)
            q = select(model).order_by(*(order(model) if order else [model.id]))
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
        try:
            vals = _coerce_fields(fields, vals)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        for f in fields:
            if f in vals:
                setattr(row, f, vals[f])
        if tab == "distances":
            # 改了港口名，pair_key 必须跟着走，也不能撞上已有的对
            err = _sync_distance_pair(db, row, exclude_id=row.id)
            if err:
                return JSONResponse({"error": err}, status_code=400)
        _invalidate_master_caches()
    return RedirectResponse(f"/master?tab={tab}", status_code=303)


def _sync_distance_pair(db, row: models.PortDistance, exclude_id=None) -> str | None:
    """航距记录的 pair_key 必须跟着两个港口名重算，并挡住重复对。

    同一对港口只存一条 —— 两条记录各存一个数，界面上就不知道听谁的。
    返回错误信息，None 表示没问题。
    """
    a = (row.port_a or "").strip()
    b = (row.port_b or "").strip()
    if not a or not b:
        return "两个港口名都要填"
    key = repo.distance_pair_key(a, b)
    q = select(models.PortDistance).where(models.PortDistance.pair_key == key)
    if exclude_id is not None:
        q = q.where(models.PortDistance.id != exclude_id)
    clash = db.scalar(q)
    if clash:
        return (f"「{clash.port_a} → {clash.port_b}」已有记录（{clash.nm:g} nm）。"
                f"同一对港口只存一条，要改就改那一条。")
    row.pair_key = key
    return None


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
        try:
            vals = _coerce_fields(fields, vals)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        for f in fields:
            if f in vals:
                setattr(row, f, vals[f])
        if tab == "distances":
            err = _sync_distance_pair(db, row)
            if err:
                return JSONResponse({"error": err}, status_code=400)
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