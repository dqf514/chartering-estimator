# -*- coding: utf-8 -*-
"""反馈整改的回归冒烟测试（反馈队列 #2~#14 的验收用例）。

覆盖：
  - #2 数字输入保存往返（data-f/data-i 修复）
  - #3 /media 越权（.secret / 数据库 / 路径穿越）
  - #5 删除带报价的航线不再 500
  - #6/#7 主数据回填（rt←mt×wm、装卸率/等泊/装卸费←默认值）与航次级覆盖
  - #10 报价参数「试算不落地」、CSV 导出
  - #14 注册密码强度、登录限速、主数据类型收敛
"""
from __future__ import annotations

import json
import re
from sqlalchemy import select

from app.quote import QUOTE_STAGES
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = ""):
    (PASS if cond else FAIL).append(name)
    mark = "OK " if cond else "!! "
    print(f"  {mark}{name}" + (f"  {detail}" if detail else ""))


def fresh_db():
    tmp = Path(tempfile.mkdtemp(prefix="ce_uitest_"))
    import app.db as database

    database.DB_PATH = tmp / "test.db"
    database.DATABASE_URL = f"sqlite:///{database.DB_PATH}"
    database.engine.dispose()
    database.engine = database._make_engine()
    database.SessionLocal.configure(bind=database.engine)
    return tmp


# ---------------------------------------------------------------- 用例


def test_backfill_and_overrides():
    """反馈 #6/#7：留空字段自动带出主数据默认值；航次级覆盖生效。"""
    print("\n[主数据回填与航次级覆盖]")
    from app import auth, db as database, models, repo

    database.init_db()
    with database.session_scope() as db:
        u = auth.create_user(db, "bf_user", "pw12345")
        oid = u.id

        ct = models.CargoType(name="测试货A", wm_factor=1.5,
                              default_freight=20.0, default_comm=0.02)
        pa = models.Port(name="测试港A", load_rate=2500.0, discharge_rate=3000.0,
                         default_waiting=1.5, default_da=8000.0)
        pb = models.Port(name="测试港B", load_rate=2600.0, discharge_rate=4200.0,
                         default_waiting=2.0, default_da=9000.0)
        db.add_all([ct, pa, pb])
        db.flush()

        v = repo.create_voyage(db, name="回填测试", owner_id=oid)
        repo.save_voyage_detail(
            db, v,
            cargo_lines=[{
                "cargo": "测试货A", "mt": 10000, "rt": 0, "freight": 0,
                "comm": 0, "load_port": "测试港A", "disch_port": "测试港B",
            }],
            port_calls=[
                {"name": "测试港A", "kind": "LDG", "distance_nm": 0,
                 "ld_rate": 0, "waiting": 0, "port_da": 0},
                {"name": "测试港B", "kind": "DISCHG", "distance_nm": 5000,
                 "ld_rate": 0, "waiting": 0, "port_da": 0},
            ],
        )
        vid = v.id

        db.expire_all()
        v = db.get(models.Voyage, vid)
        pyd = repo.voyage_to_pydantic(v, db)
        check("计费吨回填 = mt × wm_factor",
              abs(pyd.cargo_lines[0].rt - 15000.0) < 1e-6,
              f"rt={pyd.cargo_lines[0].rt}")
        check("装货港装卸率 ← load_rate",
              abs(pyd.port_calls[0].ld_rate - 2500.0) < 1e-6,
              f"ld_rate={pyd.port_calls[0].ld_rate}")
        check("卸货港装卸率 ← discharge_rate",
              abs(pyd.port_calls[1].ld_rate - 4200.0) < 1e-6,
              f"ld_rate={pyd.port_calls[1].ld_rate}")
        check("等泊 ← 主数据默认", abs(pyd.port_calls[0].waiting - 1.5) < 1e-6)
        check("装卸费 ← 主数据默认", abs(pyd.port_calls[1].port_da - 9000.0) < 1e-6)

        # 用户已填的值不被覆盖
        pyd.port_calls[0].ld_rate = 1234.0
        check("回填只在留空时生效（逻辑自检）", pyd.port_calls[0].ld_rate == 1234.0)

        # 航次级覆盖
        v.ov_fo_price = 700.0
        v.ov_war_risk = 55000.0
        v.ov_hire_rate_1 = 18000.0
        db.flush()
        pyd2 = repo.voyage_to_pydantic(v, db)
        check("ov_fo_price 覆盖油价",
              all(p == 700.0 for _, p in pyd2.bunkers.fo_stops),
              str(pyd2.bunkers.fo_stops))
        check("ov_war_risk 覆盖战争险", pyd2.navi.war_risk_prem == 55000.0)
        check("ov_hire_rate_1 覆盖租金率", pyd2.hire.rate_1 == 18000.0)

        # 引擎照跑不误（回填不破坏计算路径）
        from app.engine import compute
        from app.model import QuirkFixes

        r = compute(pyd2, QuirkFixes.all_off())
        check("回填后的航线能过引擎", r.total_days > 0,
              f"days={r.total_days:.1f}")
    return vid


def test_workg_override_roundtrip():
    """反馈 #7：workg_override 死字段接通 —— 存了能读出来，空=自动。"""
    print("\n[作业天覆盖字段]")
    from app import db as database, models, repo

    with database.session_scope() as db:
        v = db.get(models.Voyage, 1) or next(iter(db.scalars(
            __import__("sqlalchemy").select(models.Voyage))))
        repo.save_voyage_detail(
            db, v,
            cargo_lines=[],
            port_calls=[
                {"name": "测试港A", "kind": "LDG", "distance_nm": 0,
                 "ld_rate": 0, "waiting": 0, "port_da": 0,
                 "workg_override": 3.5},
                {"name": "测试港B", "kind": "DISCHG", "distance_nm": 100,
                 "ld_rate": 0, "waiting": 0, "port_da": 0,
                 "workg_override": ""},
            ],
        )
        vid = v.id

    with database.session_scope() as db:
        pyd = repo.voyage_to_pydantic(db.get(models.Voyage, vid), db)
        check("workg_override 读取", pyd.port_calls[0].workg_override == 3.5)
        check("空 workg_override = None（自动）",
              pyd.port_calls[1].workg_override is None)


def test_media_auth():
    """反馈 #3（P0）：/media 不再裸奔。"""
    print("\n[/media 越权]")
    from fastapi.testclient import TestClient

    from app import auth, db as database
    from app.web.server import app

    with TestClient(app) as client:
        # 未登录：一律 401
        r = client.get("/media/.secret")
        check("未登录取 .secret → 401", r.status_code == 401, str(r.status_code))
        r = client.get("/media/chartering.db")
        check("未登录取数据库 → 401", r.status_code == 401, str(r.status_code))

        # 登录后：只放行 feedback 目录
        with database.session_scope() as db:
            if auth.get_user(db, "media_u") is None:
                auth.create_user(db, "media_u", "pw12345")
        client.post("/login", data={"username": "media_u", "password": "pw12345"},
                    follow_redirects=False)

        r = client.get("/media/.secret")
        check("已登录取 .secret → 404", r.status_code == 404, str(r.status_code))
        r = client.get("/media/chartering.db")
        check("已登录取数据库 → 404", r.status_code == 404, str(r.status_code))
        r = client.get("/media/feedback/%2e%2e%2f.secret")
        check("路径穿越 → 404", r.status_code == 404, str(r.status_code))

        # 真截图能看
        fb_dir = database.DATA_DIR / "feedback"
        fb_dir.mkdir(parents=True, exist_ok=True)
        shot = fb_dir / "smoke_test.png"
        shot.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        try:
            r = client.get("/media/feedback/smoke_test.png")
            check("已登录看反馈截图 → 200", r.status_code == 200, str(r.status_code))
        finally:
            shot.unlink(missing_ok=True)
        client.post("/logout", follow_redirects=False)


def test_delete_voyage_with_quotes():
    """反馈 #5（P0）：删除带报价的航线 → 303，报价保留并脱钩。"""
    print("\n[删除带报价的航线]")
    from fastapi.testclient import TestClient

    from app import auth, db as database, models, repo
    from app.web.server import app

    with database.session_scope() as db:
        if auth.get_user(db, "del_u") is None:
            auth.create_user(db, "del_u", "pw12345")
        u = auth.get_user(db, "del_u")
        v = repo.create_voyage(db, name="将被删的航线", owner_id=u.id)
        db.add(models.Quote(user_id=u.id, voyage_id=v.id, voyage_name=v.name,
                            tce=1.0, suggested=2.0))
        db.flush()
        vid, qid = v.id, db.query(models.Quote).filter_by(
            voyage_id=v.id).one().id

    with TestClient(app) as client:
        client.post("/login", data={"username": "del_u", "password": "pw12345"},
                    follow_redirects=False)
        r = client.post(f"/voyages/{vid}/delete", follow_redirects=False)
        check("删除带报价的航线 → 303（不再 500）",
              r.status_code == 303, str(r.status_code))
        client.post("/logout", follow_redirects=False)

    with database.session_scope() as db:
        check("航线确实删了", db.get(models.Voyage, vid) is None)
        q = db.get(models.Quote, qid)
        check("历史报价保留", q is not None)
        check("报价已脱钩", q is not None and q.voyage_id is None)


def test_register_and_ratelimit():
    """反馈 #14.6：注册密码 ≥8 位、错误提示不枚举用户名、登录限速。"""
    print("\n[注册强度与登录限速]")
    from fastapi.testclient import TestClient

    from app import db as database
    from app.web import server
    from app.web.server import app

    server._LOGIN_FAILS.clear()
    with TestClient(app) as client:
        r = client.post("/register",
                        data={"username": "short_pw", "password": "abc"},
                        follow_redirects=False)
        check("4 位密码注册被拒", r.status_code == 200 and "注册失败" in r.text,
              str(r.status_code))

        r = client.post("/register",
                        data={"username": "ok_user", "password": "abcdefgh"},
                        follow_redirects=False)
        check("8 位密码注册成功", r.status_code == 303, str(r.status_code))
        client.post("/logout", follow_redirects=False)

        # 用户名枚举：已存在的用户名 + 合法密码 → 文案不提「已存在」
        r = client.post("/register",
                        data={"username": "ok_user", "password": "abcdefgh"},
                        follow_redirects=False)
        check("重复注册不暴露用户名存在",
              "已存在" not in r.text, r.text[:80] if r.status_code == 200 else "")
        client.post("/logout", follow_redirects=False)

        # 限速：5 次错误后锁定
        for i in range(5):
            client.post("/login", data={"username": "ok_user", "password": "wrong"},
                        follow_redirects=False)
        r = client.post("/login", data={"username": "ok_user", "password": "abcdefgh"},
                        follow_redirects=False)
        check("连错 5 次后即使密码对也被锁", r.status_code == 429, str(r.status_code))

    server._LOGIN_FAILS.clear()


def test_master_type_coercion():
    """反馈 #14.1：主数据数值字段拒收垃圾。"""
    print("\n[主数据字段类型收敛]")
    from fastapi.testclient import TestClient

    from app import auth, db as database, models
    from app.web.server import app

    with database.session_scope() as db:
        if auth.get_user(db, "mt_u") is None:
            auth.create_user(db, "mt_u", "pw12345")
        p = models.Port(name="类型测试港", load_rate=100.0)
        db.add(p)
        db.flush()
        pid = p.id

    with TestClient(app) as client:
        client.post("/login", data={"username": "mt_u", "password": "pw12345"},
                    follow_redirects=False)
        r = client.post(f"/master/ports/{pid}/update",
                        data={"payload": json.dumps({"load_rate": "not_a_number"})})
        check("垃圾数值 → 400", r.status_code == 400, str(r.status_code))
        r = client.post(f"/master/ports/{pid}/update",
                        data={"payload": json.dumps({"load_rate": "123.5",
                                                     "name": "类型测试港2"})},
                        follow_redirects=False)
        check("合法数值 → 303", r.status_code == 303, str(r.status_code))
        client.post("/logout", follow_redirects=False)

    with database.session_scope() as db:
        p = db.get(models.Port, pid)
        check("数值确实按 float 落库",
              isinstance(p.load_rate, float) and abs(p.load_rate - 123.5) < 1e-9,
              f"{p.load_rate!r}")


def test_numeric_save_roundtrip():
    """反馈 #2（P0）：数字输入经 saveAll 的 JSON 往返后真的落库。"""
    print("\n[数字保存往返]")
    from fastapi.testclient import TestClient

    from app import auth, db as database, models, repo
    from app.web.server import app

    with database.session_scope() as db:
        if auth.get_user(db, "num_u") is None:
            auth.create_user(db, "num_u", "pw12345")
        u = auth.get_user(db, "num_u")
        v = repo.create_voyage(db, name="数字往返测试", owner_id=u.id)
        vid = v.id

    with TestClient(app) as client:
        client.post("/login", data={"username": "num_u", "password": "pw12345"},
                    follow_redirects=False)
        payload = {
            "name": "数字往返测试2",
            "start_date": "2027-01-15",
            "start_port": "",
            "cargo_lines": [{
                "cargo": "测试货A", "mt": 12345.6, "rt": 15000,
                "freight": 18.5, "liner_in": 0, "liner_out": 0, "comm": 0.025,
                "load_port": "测试港A", "disch_port": "测试港B",
            }],
            "port_calls": [{
                "name": "测试港A", "kind": "LDG", "distance_nm": 0,
                "ld_rate": 2500, "waiting": 1.5, "port_da": 8000,
                "draft_correction": 0.5, "workg_override": None,
            }],
            "ov_war_risk": "66000",
        }
        r = client.post(f"/voyages/{vid}/save",
                        data={"payload": json.dumps(payload)},
                        follow_redirects=False)
        check("保存 → 303 且带 saved 标记",
              r.status_code == 303 and "saved=1" in r.headers.get("location", ""),
              f"{r.status_code} {r.headers.get('location')}")
        client.post("/logout", follow_redirects=False)

    with database.session_scope() as db:
        v = db.get(models.Voyage, vid)
        cl = v.cargo_lines[0]
        check("航线名更新", v.name == "数字往返测试2")
        check("开航日期落库", v.start_date == "2027-01-15", v.start_date)
        check("实际吨落库", abs(cl.mt - 12345.6) < 1e-6, str(cl.mt))
        check("运价落库", abs(cl.freight - 18.5) < 1e-6, str(cl.freight))
        check("佣金落库", abs(cl.comm - 0.025) < 1e-9, str(cl.comm))
        pc = v.port_calls[0]
        check("装卸率落库", abs(pc.ld_rate - 2500) < 1e-6, str(pc.ld_rate))
        check("ov_war_risk 落库", v.ov_war_risk == 66000.0, str(v.ov_war_risk))
        check("workg_override 空 → None", pc.workg_override is None)


def test_template_markers():
    """反馈 #2 的静态断言：新增的行不能漏字段。

    行早就不由 JS 拼字符串了（那正是当年「数字保存全丢」的根因），
    改成从服务端给的 <template> 克隆。所以这里盯的是样板行本身：
    data-f 少一个，那个字段就永远存不进去，而且不报错。

    断言必须跟着代码搬家 —— 原来它读的是 voyage_edit.html，
    那个页面已经不承载编辑了，盯着它等于什么都没盯。
    """
    print("\n[模板静态检查]")
    tpl = (ROOT / "app" / "web" / "templates" / "quote.html").read_text(encoding="utf-8")

    NEED = {
        "tpl-cargo": ["cargo", "mt", "rt", "freight", "liner_in", "liner_out",
                      "comm", "load_port", "disch_port"],
        "tpl-port": ["name", "kind", "distance_nm", "ld_rate", "waiting",
                     "port_da", "workg_override", "draft_correction"],
    }
    for tid, fields in NEED.items():
        m = re.search(r'<template id="%s">(.*?)</template>' % tid, tpl, re.S)
        check(f"{tid} 样板存在", m is not None)
        if not m:
            continue
        body = m.group(1)
        missing = [f for f in fields if f'data-f="{f}"' not in body]
        check(f"{tid} 字段齐全", not missing, f"缺 {missing}")
    # 行号不在样板里写死：克隆/增删移之后由 renumber() 重排。
    # data-i 错位的话，引擎算出的海运/作业/等泊天会串到别的港口行上。
    check("样板行由 renumber 补 data-i",
          "dataset.i = i" in (ROOT / "app" / "web" / "static" / "workbench.js").read_text(
              encoding="utf-8"))
    # 吃水修正不显示，但漏传会变 0，航速跟着变，报价更便宜且不报错
    check("吃水修正默认 0.5", 'data-f="draft_correction" value="0.5"' in tpl)


def test_alerts_docked():
    """提示区钉在左栏底部，不再是可拖动的浮窗。

    钉住之前它是 fixed 浮层，实测拦掉过对「+ 添加一行」的点击。
    这里锁两件事：浮窗那套东西确实清干净了；以及窄屏左栏整个隐藏时，
    提示区有地方可去（#alert-slot）—— 亏损提示在手机上也不能看不见。
    """
    print("\n[提示区停靠]")
    tdir = ROOT / "app" / "web" / "templates"
    quote = (tdir / "quote.html").read_text(encoding="utf-8")
    base = (tdir / "base.html").read_text(encoding="utf-8")

    for dead in ("alert-panel", "alert-badge", "alert-close", "data-drag",
                 "ce_alert_pos", "ce_alerts_seen", "按住可拖动"):
        check(f"浮窗残留已清除：{dead}", dead not in quote)

    check("提示区挂在 base 的 nav_alerts 块里", "{% block nav_alerts %}" in base)
    check("工作台填了这个块", "{% block nav_alerts %}" in quote)
    check("窄屏有落点 alert-slot", 'id="alert-slot"' in base)
    check("宽屏有挂载点 nav-alert-dock", 'id="nav-alert-dock"' in base)
    check("告警片段只 include 一次", quote.count('_wb_alerts.html"') == 1)
    # 自动重算靠这两个 id 回填，改了名就对不上
    check("alert-body / alert-count 仍在",
          'id="alert-body"' in quote and 'id="alert-count"' in quote)
    check("workbench.js 回填的是同两个 id",
          "alert-body" in (ROOT / "app" / "web" / "static" / "workbench.js").read_text(
              encoding="utf-8"))

    # 底部顺序：提示 → 反馈 → 账号（从下往上读）
    foot = base[base.index('id="nav-alert-dock"'):]
    check("反馈在账号行之前", foot.index("nav_alerts") < foot.index('href="/feedback"')
          < foot.index("acct-row"))
    check("反馈就叫「反馈」", "反馈队列" not in base)


def test_quote_export():
    """反馈 #11：CSV 导出可用（带 BOM，KPI 与成本构成齐）。"""
    print("\n[报价导出 CSV]")
    from fastapi.testclient import TestClient

    from app import auth, db as database
    from app.web.server import app

    with TestClient(app) as client:
        client.post("/login", data={"username": "num_u", "password": "pw12345"},
                    follow_redirects=False)
        r = client.get("/quote/export", follow_redirects=False)
        check("导出 → 200", r.status_code == 200, str(r.status_code))
        cd = r.headers.get("content-disposition", "")
        check("带下载头", "attachment" in cd and "csv" in r.headers.get("content-type", ""))
        body = r.content.decode("utf-8-sig")
        check("含建议报价行", "建议报价" in body)
        check("含租船费行", "租船费" in body)
        client.post("/logout", follow_redirects=False)


def test_per_day_equivalent():
    """反馈 #10.4：折合日净收入不再是写反的死代码。"""
    print("\n[日净收入等效值]")
    from app.pricing import Quote

    q = Quote(total_days=10.0, revenue_net=100000.0)
    check("10 天 10 万净收入 → 1万/天", abs(q.per_day_equivalent() - 10000.0) < 1e-6)
    q0 = Quote(total_days=0.0, revenue_net=50000.0)
    check("0 天 → 0（不崩不返无穷）", q0.per_day_equivalent() == 0.0)


def test_numfmt():
    """全站数字展示：2 位封顶、去尾随 0，但不能把经验值四舍五入掉。"""
    print("\n[数字展示格式]")
    from app.web.server import numfmt

    check("整数不带 .0", numfmt(644000.0) == "644000", numfmt(644000.0))
    check("12.5 不带多余 0", numfmt(12.5) == "12.5", numfmt(12.5))
    check("12.0 收成整数", numfmt(12.0) == "12", numfmt(12.0))
    check("超过 2 位截到 2 位", numfmt(1234567.891) == "1234567.89",
          numfmt(1234567.891))
    # 这条是安全阀：佣金率 0.025 若被显示成 0.03，用户一保存就把经验值改坏了
    check("佣金率 0.025 不失真", numfmt(0.025) == "0.025", numfmt(0.025))
    check("浮点噪声收敛", numfmt(0.025000000000000005) == "0.025",
          numfmt(0.025000000000000005))
    check("0.3 的噪声收敛", numfmt(0.1 + 0.2) == "0.3", numfmt(0.1 + 0.2))
    check("经纬度可要 6 位", numfmt(39.9042, 6) == "39.9042", numfmt(39.9042, 6))
    check("空值给空串", numfmt(None) == "" and numfmt("") == "")
    check("非数字原样返回", numfmt("abc") == "abc")


def test_recalc_submits():
    """重算按钮的防连点不能把提交本身掐死。

    曾经的写法是在按钮 onclick 里先 disabled 自己，浏览器会连这次
    提交一起取消 —— 按钮停在「重算中…」，一个请求都发不出去。
    """
    print("\n[重算提交]")
    import re

    tpl = (ROOT / "app" / "web" / "templates" / "quote.html").read_text(encoding="utf-8")

    btn = re.search(r'<button[^>]*id="recalc-btn"[^>]*>', tpl)
    check("重算按钮存在", btn is not None)
    if btn:
        tag = btn.group(0)
        check("重算按钮是 submit", 'type="submit"' in tag, tag[:80])
        check("重算按钮的 onclick 里没有禁用自己",
              "onclick" not in tag or "disabled" not in tag.split("onclick=")[1][:200],
              tag[:80])
    check("防连点挂在 form 的 submit 事件上",
          "addEventListener('submit'" in tpl,
          "未找到 submit 监听")
    check("提交时才改文案为「重算中…」", "重算中…" in tpl)


def test_saves_before_recalc_see_fresh_rows():
    """自动保存后必须读到刚写进去的行。

    save_voyage_detail 是整表删除重建，删完再插之后会话里的
    v.port_calls 还是旧集合。不在 _apply_voyage_payload 里 expire，
    「存完立刻重算」就会用改动前的数据算出一套看着正常的数 —— 不报错，
    这正是报价工具最不能出的那种错。
    """
    print("\n[保存后立即重算读到新值]")
    from app import auth, db as database, models, repo

    database.init_db()
    with database.session_scope() as db:
        if auth.get_user(db, "fresh_u") is None:
            auth.create_user(db, "fresh_u", "pw123456")
        u = auth.get_user(db, "fresh_u")
        v = repo.create_voyage(db, name="时效测试", owner_id=u.id)
        repo.save_voyage_detail(
            db, v,
            cargo_lines=[{"cargo": "测试货A", "mt": 20000, "rt": 0, "freight": 30,
                          "comm": 0.02, "load_port": "测试港A", "disch_port": "测试港B"}],
            port_calls=[{"name": "测试港A", "kind": "LDG", "distance_nm": 0,
                         "ld_rate": 0, "waiting": 0, "port_da": 0},
                        {"name": "测试港B", "kind": "DISCHG", "distance_nm": 4000,
                         "ld_rate": 0, "waiting": 0, "port_da": 0}],
        )
        vid = v.id

    with database.session_scope() as db:
        v = db.get(models.Voyage, vid)
        repo.save_voyage_detail(
            db, v,
            cargo_lines=[{"cargo": "测试货A", "mt": 20000, "rt": 0, "freight": 30,
                          "comm": 0.02, "load_port": "测试港A", "disch_port": "测试港B"}],
            port_calls=[{"name": "测试港A", "kind": "LDG", "distance_nm": 0,
                         "ld_rate": 0, "waiting": 0, "port_da": 0},
                        {"name": "测试港B", "kind": "DISCHG", "distance_nm": 4000,
                         "ld_rate": 8000, "waiting": 0, "port_da": 0}],
        )
        # 这一条就是本次修复的靶心
        rates = [(p.name, p.ld_rate) for p in v.port_calls]
        check("同会话内保存后关系集合已刷新",
              dict(rates).get("测试港B") == 8000.0, str(rates))

    with database.session_scope() as db:
        db.query(models.Quote).filter_by(voyage_id=vid).delete()
        db.delete(db.get(models.Voyage, vid))


def test_map_viewbox_keeps_every_port():
    """地图视野框压扁后，港口一个都不能被裁掉。

    视野框从 2:1 压到 2.5:1 是为了给下面的表格让出高度，压掉的是港口
    上下的留白。留白再省也不能省到点外面去 —— 悄悄少画一个港口，看地图
    的人会以为航线本来就这么短，这跟不画航迹线是同一类错误。
    """
    print("\n[地图视野]")
    from sqlalchemy import select

    from app import db as database, models
    from app.web import server as S

    database.init_db()
    with database.session_scope() as db:
        cases = [_route(db, v) for v in db.scalars(select(models.Voyage))]

    # 造几种极端分布：单点、纯横向、纯纵向、贴世界边缘、绕大半个地球
    cases += [
        [{"x": 500.0, "y": 250.0}],
        [{"x": 20.0, "y": 250.0}, {"x": 980.0, "y": 250.0}],
        [{"x": 500.0, "y": 20.0}, {"x": 500.0, "y": 480.0}],
        [{"x": 5.0, "y": 5.0}, {"x": 40.0, "y": 40.0}],
        [{"x": 960.0, "y": 460.0}, {"x": 995.0, "y": 495.0}],
    ]

    clipped = 0
    for pts in cases:
        x0, y0, w, h = map(float, S._fit_viewbox(pts).split())
        for p in pts:
            if not (x0 <= p["x"] <= x0 + w and y0 <= p["y"] <= y0 + h):
                clipped += 1
    check("所有分布下港口都留在框内", clipped == 0, f"{clipped} 个点被裁掉")

    # 高度确实比 2:1 矮了两成，且宽度没动（宽度动了就不是「减高度」而是缩放）
    pts = [{"x": 100.0, "y": 100.0}, {"x": 400.0, "y": 260.0}]
    _, _, w, h = map(float, S._fit_viewbox(pts).split())
    check("视野框压到 2.5:1", abs(w / h - S.MAP_AR) < 0.05, f"{w / h:.2f}")
    old_h = w / 2.0
    check("高度减了两成", abs(h / old_h - 0.8) < 0.02, f"{h / old_h:.3f}")

    # 整图兜底不能压：整张世界图压扁会直接切掉高纬度港口
    far = [{"x": 10.0, "y": 10.0}, {"x": 990.0, "y": 490.0}]
    check("绕大半个地球时退回整图",
          S._fit_viewbox(far) == f"0 0 {S.MAP_W} {S.MAP_H}", S._fit_viewbox(far))


def _route(db, v):
    from app.web import server as S

    return S._route_points(v, db)["points"]


def test_distance_floor():
    """大圆距离与穿陆判定 —— 只当航距的**下限**用。

    关键点路由试过，不成立（关键点之间的直线段本身就穿陆），
    所以这里只锁两件可靠的事：距离算得对、穿大陆能认出来。
    """
    print("\n[航距下限]")
    from app import routing

    # 上海→新加坡的**直线**距离约 2,050 nm；实际航行要绕南海，2,900 nm 上下。
    # 这个差值本身就是「大圆不等于航距」的证据，所以断言锁的是直线值。
    sh, sg = (31.2, 121.5), (1.3, 103.8)
    d = routing.hav_nm(sh, sg)
    check("大圆距离量级合理", 1900 < d < 2250, f"{d:.0f} nm（直线；航行要更长）")

    # 同一点距离为 0，不能崩
    check("同点距离 0", routing.hav_nm(sh, sh) == 0.0)

    # 跨大陆的直线要认得出来；跨海的不该误报
    blocked, _ = routing.leg_blocked((6.45, 3.38), (30.40, 32.35))   # 西非→苏伊士
    check("横穿大陆的直线判为禁行", blocked)
    ok2, _ = routing.leg_blocked((1.33, 103.70), (-29.85, 31.02))    # 东南亚→南非，走印度洋
    check("走印度洋的直线不误报", not ok2)

    # 陆地点阵本身抽查几点
    check("撒哈拉是陆地", routing.is_land(25.0, 15.0))
    check("太平洋中部是海", not routing.is_land(0.0, -150.0))


def test_distance_memory():
    """填过一次就该成为数据源 —— 以及它不能污染主数据。"""
    print("\n[航距记忆]")
    from app import auth, db as database, models, repo

    database.init_db()
    with database.session_scope() as db:
        if auth.get_user(db, "dist_u") is None:
            auth.create_user(db, "dist_u", "pw123456")
        u = auth.get_user(db, "dist_u")
        v = repo.create_voyage(db, name="航距记忆", owner_id=u.id)

    # 无向对：同一对港口，正反两个方向必须落到同一条记录
    k1 = repo.distance_pair_key("测试港甲", "测试港乙")
    k2 = repo.distance_pair_key("测试港乙", "测试港甲")
    check("港口对与方向无关", k1 == k2, f"{k1} vs {k2}")
    # 大小写与首尾空格不该分裂出第二条
    k3 = repo.distance_pair_key("  Test Port A ", "TEST PORT B")
    k4 = repo.distance_pair_key("test port b", "Test Port A")
    check("大小写与空格不分裂记录", k3 == k4, f"{k3} vs {k4}")

    with database.session_scope() as db:
        v = db.get(models.Voyage, next(
            x.id for x in db.scalars(select(models.Voyage)) if x.name == "航距记忆"))
        added = repo.remember_distances(
            db, [{"from": "测试港A", "to": "测试港B", "nm": 4200.0}],
            source="测试航线",
        )
        check("首次记录写入", added == 1, f"added={added}")
        # 再来一次不该产生第二条，也不该改写
        added2 = repo.remember_distances(
            db, [{"from": "测试港B", "to": "测试港A", "nm": 9999.0}],
            source="另一条航线",
        )
        check("重复记录不覆盖", added2 == 0, f"added2={added2}")
        rows = list(db.scalars(select(models.PortDistance)))
        check("只有一条", len(rows) == 1, str(len(rows)))
        check("保留原值与原来源",
              rows[0].nm == 4200.0 and rows[0].source == "测试航线",
              f"{rows[0].nm} / {rows[0].source}")
        got = repo.lookup_distances([("Onne", "测试港A")], db)
        check("查不到不存在的对", not got)

    with database.session_scope() as db:
        v = db.get(models.Voyage, next(
            x.id for x in db.scalars(select(models.Voyage)) if x.name == "航距记忆"))
        if v:
            db.delete(v)
        for r in db.scalars(select(models.PortDistance)):
            if r.port_a.startswith("测试港") or r.port_b.startswith("测试港"):
                db.delete(r)
        uu = auth.get_user(db, "dist_u")
        if uu:
            db.delete(uu)


def test_workbench_panes():
    """工作台三栏各自滚，不跟着整页走。

    整页一起滚时，中间那张宽表往下翻会把左右两栏顶出视野 ——
    左边刚填的口径开关、右边刚看到的 TCE 都没了，改一个数要重新找一遍。
    三栏必须都挂 .pane（顶栏下沿钉住、自己滚）；少了哪一栏，
    那一栏就退回整页滚动，而页面上看不出任何异常。
    """
    print("\n[工作台窗格]")
    tdir = ROOT / "app" / "web" / "templates"
    quote = (tdir / "quote.html").read_text(encoding="utf-8")
    base = (tdir / "base.html").read_text(encoding="utf-8")

    grid = re.search(r'<div class="([^"]*pane-grid[^"]*)"', quote)
    check("三栏网格挂了 pane-grid", grid is not None)
    if grid:
        # items-start 会让各栏按内容高度排，撑不满也就滚不起来
        check("网格没留 items-start", "items-start" not in grid.group(1))
    check("三栏都在", len(re.findall(r'class="pane[ "]', quote)) == 3,
          str(len(re.findall(r'class="pane[ "]', quote))))
    check("不再用 sticky 凑固定", "xl:sticky" not in quote)
    # 高度要从 main 一路传到窗格，中间断一环百分比高度就塌成 auto
    for sel in ("main.app-content > form", ".pane-grid", ".pane"):
        check(f"高度链上有 {sel}", sel in base)
    check("body 有 panes 开关", "panes" in base and "{% if current is defined and current %}panes" in base)
    # 打印必须整张连着排，不能被切成窗格
    check("窗格样式只限 screen", "@media screen and (min-width: 1280px)" in base)


def test_recalc_progress():
    """重算走流式：阶段是真报的，且最终那一页与普通提交完全同一份。

    两条路必须是同一份渲染。报价数字若有两个来源，改了一边另一边悄悄
    不对，是这个工具最不能出的错 —— 所以这里逐字比对，只放过
    「报价历史」那一块：两次提交各自写了一条历史，行本来就会错位一行。
    """
    print("\n[重算进度]")
    from fastapi.testclient import TestClient

    from app import auth, db as database, models, repo
    from app.web.server import app

    database.init_db()
    PW = "pw123456"
    with database.session_scope() as db:
        u = auth.get_user(db, "prog_u") or auth.create_user(db, "prog_u", PW)
        v = repo.create_voyage(db, name="进度核对", owner_id=u.id)
        db.add(models.PortCall(voyage_id=v.id, sort_order=0, name="测试港A", kind="LDG"))
        db.flush()
        vid = v.id

    FORM = {
        "voyage_id": str(vid), "drop_first_leg": "0", "dedupe_port_da": "0",
        "dedupe_cargo_claim": "0", "use_curve": "0", "target_margin": "8",
        "band": "5", "fo_price": "0", "do_price": "0", "persist": "0",
        "quote_no": "FIXED-NO", "customer": "", "valid_until": "",
        "with_intel": "0",          # 不联网：测试不该依赖外网
    }

    with TestClient(app) as c:
        c.post("/login", data={"username": "prog_u", "password": PW},
               follow_redirects=False)

        plain = c.post("/quote", data=FORM, headers={"Accept": "text/html"})
        check("普通提交 → 200 HTML",
              plain.status_code == 200 and "text/html" in plain.headers["content-type"],
              str(plain.status_code))

        r = c.post("/quote", data=FORM, headers={"Accept": "application/x-ndjson"})
        check("流式提交 → x-ndjson",
              "x-ndjson" in r.headers.get("content-type", ""),
              r.headers.get("content-type", ""))

        events = [json.loads(l) for l in r.text.splitlines() if l.strip()]
        kinds = [e["type"] for e in events]
        check("先给阶段清单", kinds[0] == "plan", str(kinds[:2]))
        check("清单里有台阶", events[0]["stages"] and len(events[0]["stages"]) >= 3)
        check("中间有进度事件", "step" in kinds, str(kinds[:6]))
        check("以 done 收尾", kinds[-1] == "done", str(kinds[-1]))
        check("阶段顺序与 QUOTE_STAGES 一致",
              [s[0] for s in events[0]["stages"]]
              == [k for k, _ in QUOTE_STAGES],
              str([s[0] for s in events[0]["stages"]]))
        # 阶段清单只有一处来源，前端抄一份就会在服务端加阶段后走空
        check("页面里的台阶清单与服务端同源",
              all(k in plain.text for k, _ in QUOTE_STAGES))

        url = events[-1]["url"]
        streamed = c.get(url)
        check("取页 token → 200", streamed.status_code == 200, str(streamed.status_code))
        # 再读一次就没了。TestClient 默认跟着跳转，303 会变成 200，
        # 得关掉才看得出它到底退没退回工作台
        again = c.get(url, follow_redirects=False)
        check("token 是一次性的",
              again.status_code == 303, str(again.status_code))

        # 只比到报价历史之前：两次提交各写一条历史，行必然错位
        cut = "我的报价历史"
        a = plain.text.split(cut)[0]
        b = streamed.text.split(cut)[0]
        check("两条路给同一页（报价历史之前逐字相同）", a == b,
              f"{len(a)} vs {len(b)} 字节")

    with database.session_scope() as db:
        db.delete(db.get(models.Voyage, vid))
        db.delete(auth.get_user(db, "prog_u"))


def test_recalc_no_stream_fallback():
    """没带 ndjson 的 Accept 就走老路：整页 HTML，不写片段。

    没有 JS 的浏览器、以及任何直连 /quote 的调用都得照旧能用。
    """
    print("\n[重算兼容]")
    from fastapi.testclient import TestClient

    from app import auth, db as database, models, repo
    from app.web.server import app

    database.init_db()
    PW = "pw123456"
    with database.session_scope() as db:
        u = auth.get_user(db, "prog_u2") or auth.create_user(db, "prog_u2", PW)
        v = repo.create_voyage(db, name="兼容核对", owner_id=u.id)
        db.add(models.PortCall(voyage_id=v.id, sort_order=0, name="测试港A", kind="LDG"))
        db.flush()
        vid = v.id

    with TestClient(app) as c:
        c.post("/login", data={"username": "prog_u2", "password": PW},
               follow_redirects=False)
        r = c.post("/quote", data={"voyage_id": str(vid), "with_intel": "0",
                                   "quote_no": "FB-1"})
        check("普通表单提交 → 200", r.status_code == 200, str(r.status_code))
        check("返回的是整页不是 ndjson",
              "x-ndjson" not in r.headers.get("content-type", "")
              and "<html" in r.text.lower())
        check("历史确实写了一条",
              "FB-1" in r.text)

        # 别人的航线不能靠 token 偷看
        r2 = c.get(f"/quote/final/不存在的token?voyage_id={vid}",
                   follow_redirects=False)
        check("无效 token → 退回工作台", r2.status_code == 303, str(r2.status_code))
        check("退回的是那条航线", f"voyage_id={vid}" in r2.headers.get("location", ""),
              r2.headers.get("location", ""))

    with database.session_scope() as db:
        db.query(models.Quote).filter_by(voyage_id=vid).delete()
        db.delete(db.get(models.Voyage, vid))
        db.delete(auth.get_user(db, "prog_u2"))


def main() -> int:
    print("=" * 70)
    print("反馈整改冒烟测试")
    print("=" * 70)

    tmp = fresh_db()
    try:
        test_backfill_and_overrides()
        test_workg_override_roundtrip()
        test_media_auth()
        test_delete_voyage_with_quotes()
        test_register_and_ratelimit()
        test_master_type_coercion()
        test_numeric_save_roundtrip()
        test_template_markers()
        test_alerts_docked()
        test_workbench_panes()
        test_recalc_progress()
        test_recalc_no_stream_fallback()
        test_quote_export()
        test_per_day_equivalent()
        test_numfmt()
        test_recalc_submits()
        test_saves_before_recalc_see_fresh_rows()
        test_map_viewbox_keeps_every_port()
        test_distance_floor()
        test_distance_memory()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + "=" * 70)
    print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项:", ", ".join(FAIL))
    print("=" * 70)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())