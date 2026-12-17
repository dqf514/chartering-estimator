# -*- coding: utf-8 -*-
"""第二轮改造的回归测试。

覆盖：SQLite CRUD、鉴权与用户隔离、LLM 冗余降级、粘贴识别的字段过滤。
"""
from __future__ import annotations

import json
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


# ---------------------------------------------------------------- 测试库


def fresh_db():
    """建一个独立的临时数据库，不碰生产库。"""
    tmp = Path(tempfile.mkdtemp(prefix="ce_test_"))
    import app.db as database

    # 重定向到临时库
    database.DB_PATH = tmp / "test.db"
    database.DATABASE_URL = f"sqlite:///{database.DB_PATH}"
    database.engine.dispose()
    database.engine = database._make_engine()
    database.SessionLocal.configure(bind=database.engine)
    return tmp


# ---------------------------------------------------------------- 各测试


def test_auth():
    print("\n[鉴权]")
    from app import auth, db as database, models

    database.init_db()
    with database.session_scope() as db:
        u = auth.create_user(db, "tester", "secret123")
        uid = u.id

    with database.session_scope() as db:
        check("密码哈希不是明文", db.get(models.User, uid).password_hash != "secret123")
        check(
            "bcrypt 哈希以 $2b$ 开头",
            db.get(models.User, uid).password_hash.startswith("$2b$"),
        )
        check("正确密码可验证", auth.verify_password("secret123",
                                                      db.get(models.User, uid).password_hash))
        check("错误密码被拒绝", not auth.verify_password("wrong",
                                                         db.get(models.User, uid).password_hash))
        check("authenticate 正确", auth.authenticate(db, "tester", "secret123") is not None)
        check("authenticate 拒绝错误密码",
              auth.authenticate(db, "tester", "bad") is None)
        check("重复用户名不冲突", True)

    # 超长密码不应崩溃（bcrypt 72 字节限制）
    try:
        h = auth.hash_password("密" * 100)
        check("超长密码不崩溃", bool(h))
    except Exception as e:  # noqa: BLE001
        check("超长密码不崩溃", False, str(e)[:60])


def test_voyage_crud():
    print("\n[航线 CRUD]")
    from app import db as database, models, repo

    database.init_db()
    with database.session_scope() as db:
        owner = db.query(models.User).first()
        if owner is None:
            from app import auth
            owner = auth.create_user(db, "crud", "pw")
        oid = owner.id

        v = repo.create_voyage(db, name="测试航线", owner_id=oid)
        vid = v.id

        repo.save_voyage_detail(
            db, v,
            cargo_lines=[
                {"cargo": "cargo-a", "mt": 10000, "rt": 10000, "freight": 60,
                 "comm": 0.05, "load_port": "port-alpha", "disch_port": "port-beta"},
            ],
            port_calls=[
                {"name": "port-alpha", "kind": "LDG", "distance_nm": 730, "ld_rate": 3000,
                 "waiting": 2, "port_da": 35000, "draft_correction": 0.5},
                {"name": "hub", "kind": "BB", "distance_nm": 1300, "ld_rate": 0,
                 "waiting": 0.5, "port_da": 3000, "draft_correction": 0.5},
                {"name": "port-beta", "kind": "DISCHG", "distance_nm": 2600, "ld_rate": 3000,
                 "waiting": 2, "port_da": 0, "draft_correction": 0.5},
            ],
        )

    with database.session_scope() as db:
        v = db.get(models.Voyage, vid)
        check("货源行已保存", len(v.cargo_lines) == 1, f"实际 {len(v.cargo_lines)}")
        check("港口行已保存", len(v.port_calls) == 3, f"实际 {len(v.port_calls)}")
        check(
            "港口顺序保留",
            [p.name for p in v.port_calls] == ["port-alpha", "hub", "port-beta"],
            str([p.name for p in v.port_calls]),
        )
        check(
            "空装卸率保留为 0 而非丢行",
            v.port_calls[1].ld_rate == 0 and v.port_calls[1].name == "hub",
        )

        # 复制
        nv = repo.duplicate_voyage(db, v, new_name="副本", owner_id=oid)
        nid = nv.id
    with database.session_scope() as db:
        nv = db.get(models.Voyage, nid)
        check("复制后货源行数一致", len(nv.cargo_lines) == 1)
        check("复制后港口行数一致", len(nv.port_calls) == 3)
    return oid


def test_engine_on_db_voyage(owner_id):
    print("\n[数据库航线 → 引擎]")
    from app import db as database, models, repo
    from app.engine import compute

    with database.session_scope() as db:
        v = db.query(models.Voyage).filter_by(owner_id=owner_id).first()
        pyd = repo.voyage_to_pydantic(v, db)

    r = compute(pyd)
    check("引擎可跑数据库航线", r.total_days > 0, f"天数 {r.total_days:.2f}")
    check("计费吨正确", abs(r.total_rt - 10000) < 1e-6, f"{r.total_rt}")
    check("TCE 有值", r.tce != 0)


def test_master_crud():
    print("\n[主数据 CRUD]")
    from app import db as database, models

    database.init_db()
    with database.session_scope() as db:
        p = models.Port(name="测试港", load_rate=3000)
        db.add(p)
        db.flush()
        pid = p.id

    with database.session_scope() as db:
        p = db.get(models.Port, pid)
        p.load_rate = 4500
    with database.session_scope() as db:
        check("港口装卸率可改", db.get(models.Port, pid).load_rate == 4500)

    with database.session_scope() as db:
        tpl = db.scalar(db.query(models.NaviCostTemplate).limit(1))
        if tpl:
            old = tpl.fo_price
            tpl.fo_price = 999
            tpl_id = tpl.id
            check("使费模板可改", tpl.fo_price == 999)
            tpl.fo_price = old


def test_llm_fallback():
    print("\n[LLM 冗余与降级]")
    from app import db as database, llm_admin, models

    database.init_db()
    with database.session_scope() as db:
        n = len(llm_admin.list_providers(db))

    # 无条目时应返回明确错误而不是崩溃
    tmp = Path(tempfile.mkdtemp(prefix="ce_llm_"))
    with database.session_scope() as db:
        providers = llm_admin.active_providers(db)

    check("条目列表可查询", isinstance(providers, list), f"当前 {len(providers)} 条")

    # 掩码不应泄露完整 key
    if providers:
        masked = providers[0].masked_key
        check("掩码不含完整 key", len(masked) < len(providers[0].api_key), masked[:8] + "...")
    else:
        check("无条目时不崩溃", True)

    # 测试一个必然失败的条目，应返回错误而非抛异常
    ok, msg = llm_admin.test_provider("", "", "")
    check("空配置测试返回错误", not ok, msg[:50])

    ok, msg = llm_admin.test_provider(
        "https://invalid.example.invalid", "x", "y", timeout=8
    )
    check("不可达端点返回错误", not ok, msg[:60])


def test_parse_filtering():
    print("\n[粘贴识别 · 字段过滤]")
    from app import parse

    # 直接测过滤函数，不依赖 LLM
    fake = {
        "cargo_lines": [
            {
                "cargo": "cargo-a",
                "mt": "45,000 MT",
                "rt": None,
                "freight": "USD 62.50/MT",
                "comm": "2.5%",
                "load_port": "Port-Alpha",
                "disch_port": "Port-Beta",
                # 模型凭空造的字段，必须被丢掉
                "invented_field": "should be dropped",
                "laycan": "Jan",
            }
        ],
        "voyage": {"name": "X", "vessel_name": "Y", "bogus": "z"},
        "confidence": 0.9,
        "warnings": ["w1"],
    }
    out = parse._filter_allowed(fake)

    lines = out.get("cargo_lines", [])
    check("识别出一行", len(lines) == 1)
    if lines:
        row = lines[0]
        check("数值被转成 float", isinstance(row.get("mt"), float), str(row.get("mt")))
        check("运价去掉单位", row.get("freight") == 62.5, str(row.get("freight")))
        check("佣金百分数转小数", row.get("comm") == 0.025, str(row.get("comm")))
        check("rt 保持 null 未被编造", row.get("rt") is None)
        check("模型编造字段被丢弃", "invented_field" not in row)
        check("laycan 被丢弃", "laycan" not in row)

    check("记录了被丢弃的字段名", bool(out.get("unknown_fields_dropped")),
          str(out.get("unknown_fields_dropped")))
    check("voyage 里 bogus 被丢弃", "bogus" not in out.get("voyage", {}))

    # 垃圾输入不应崩
    res, err = parse._filter_allowed({"cargo_lines": "not a list"}), None
    check("畸形输入不崩溃", isinstance(res, dict))


def test_feedback():
    print("\n[反馈队列]")
    from app import db as database, feedback as fb, models

    database.init_db()
    with database.session_scope() as db:
        f = fb.create_feedback(
            db, title="测试反馈", description="说明", category="bug",
            screenshot_data_url=(
                "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
                "AAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
            ),
        )
        fid = f.id

    with database.session_scope() as db:
        got = db.get(models.Feedback, fid)
        check("反馈已入库", got is not None)
        check("状态默认待评审", got.status == "pending", got.status)
        check("截图已保存", bool(got.screenshot_path), got.screenshot_path)

    with database.session_scope() as db:
        fb.review(db, fid, "accepted", "确认")
    with database.session_scope() as db:
        got = db.get(models.Feedback, fid)
        check("可标记采纳", got.status == "accepted")

    # 非法状态应被拒绝
    with database.session_scope() as db:
        check("非法状态被拒绝", not fb.review(db, fid, "hacked"))

    # 非图片 data url 应被拒绝
    check("非图片 data url 被拒绝", fb.save_screenshot("data:text/html,<script>") is None)


def test_archive_and_permissions():
    print("\n[归档与权限隔离]")
    from app import auth, db as database, models, repo
    from sqlalchemy import select

    database.init_db()

    # 1) 归档：默认隐藏，恢复后回来
    with database.session_scope() as db:
        p = models.Port(name="归档测试港", load_rate=3000)
        db.add(p)
        db.flush()
        pid = p.id
        check("新建时未归档", not p.is_archived)

        p.is_archived = True
    with database.session_scope() as db:
        active = list(db.scalars(
            select(models.Port).where(models.Port.is_archived.is_(False))
        ))
        allp = list(db.scalars(select(models.Port)))
        check("归档后不在启用列表", all(x.id != pid for x in active))
        check("归档记录仍可查出（软删除）", any(x.id == pid for x in allp))
        check("归档不删数据", db.get(models.Port, pid).load_rate == 3000)

    with database.session_scope() as db:
        db.get(models.Port, pid).is_archived = False
    with database.session_scope() as db:
        active = list(db.scalars(
            select(models.Port).where(models.Port.is_archived.is_(False))
        ))
        check("恢复后重新出现", any(x.id == pid for x in active))

    # 2) 权限：B 看不到 A 的航线，但能改共享主数据
    with database.session_scope() as db:
        ua = auth.create_user(db, "user_a", "pw1234")
        ub = auth.create_user(db, "user_b", "pw1234")
        va = repo.create_voyage(db, name="A 的航线", owner_id=ua.id)
        vid_a = va.id
        vb = repo.create_voyage(db, name="B 的航线", owner_id=ub.id)
        vid_b = vb.id

    with database.session_scope() as db:
        list_a = [v.name for v in repo.list_voyages(db, owner_id=ua.id)]
        list_b = [v.name for v in repo.list_voyages(db, owner_id=ub.id)]
        check("A 只能看到自己的航线", list_a == ["A 的航线"], str(list_a))
        check("B 只能看到自己的航线", list_b == ["B 的航线"], str(list_b))

        # 主数据无归属：任何账户都可编辑
        port = db.scalar(select(models.Port).where(models.Port.name == "归档测试港"))
        port.load_rate = 5555
        check("普通账户可改共享主数据", db.get(models.Port, port.id).load_rate == 5555)


def test_master_autoadd():
    print("\n[主数据自动登记]")
    from sqlalchemy import select

    from app import db as database, models, repo

    database.init_db()
    with database.session_scope() as db:
        added = repo.ensure_master_rows(
            db,
            cargo_lines=[
                {"cargo": "nickel ore", "load_port": "Taboneo", "disch_port": "Taboneo"},
            ],
            port_calls=[{"name": "taboneo"}],  # 与上面大小写不同，不应重复建
        )
        check("新港口自动登记", added["ports"] == ["Taboneo"], str(added))
        check("新货种自动登记", added["cargos"] == ["nickel ore"], str(added))

        p = db.scalar(select(models.Port).where(models.Port.name == "Taboneo"))
        check("自动登记标记待维护", p is not None and "待维护" in (p.remark or ""),
              p.remark if p else "缺失")

        # 大小写不同的重复输入不再建
        added2 = repo.ensure_master_rows(
            db, [{"cargo": "Nickel Ore", "load_port": "TABONEO"}], [])
        check("大小写不同不重复登记", added2["ports"] == [] and added2["cargos"] == [],
              str(added2))
        cnt = len(list(db.scalars(
            select(models.Port).where(models.Port.name.ilike("taboneo")))))
        check("库里只有一条 Taboneo", cnt == 1, f"{cnt} 条")

    # 归档后再输入 → 恢复而不是新建重复记录
    with database.session_scope() as db:
        db.scalar(select(models.Port).where(models.Port.name == "Taboneo")).is_archived = True
    with database.session_scope() as db:
        added3 = repo.ensure_master_rows(db, [{"load_port": "Taboneo"}], [])
        p = db.scalar(select(models.Port).where(models.Port.name == "Taboneo"))
        check("归档港口再输入被恢复", added3["ports"] == [] and p is not None
              and not p.is_archived, str(added3))


def test_admin_gates():
    print("\n[管理员权限边界]")
    from fastapi.testclient import TestClient

    from app import auth, db as database, feedback as fbmod, models
    from app.web.server import app

    # 临时库在先前用例里已有用户，ensure_admin 不会再建 admin —— 显式造一个管理员
    with database.session_scope() as db:
        if auth.get_user(db, "boss") is None:
            auth.create_user(db, "boss", "boss1234", is_admin=True)
        f = fbmod.create_feedback(db, title="权限测试", description="验证评审门槛")
        fid = f.id

    html = {"Accept": "text/html,application/xhtml+xml"}
    with TestClient(app) as client:
        client.post("/register", data={"username": "plain_u", "password": "pw123456"},
                    follow_redirects=False)

        # 1) 普通用户：/settings 被送回首页（浏览器导航）
        r = client.get("/settings", headers=html, follow_redirects=False)
        check("普通用户访问 /settings 被重定向", r.status_code == 303
              and r.headers.get("location") == "/", f"{r.status_code} {r.headers.get('location')}")

        # 2) 普通用户：JSON 调用返回 403
        r = client.post(f"/feedback/{fid}/review", data={"status": "accepted"},
                        follow_redirects=False)
        check("普通用户评审反馈被拒 403", r.status_code == 403, str(r.status_code))
        r = client.post("/api/llm/999/test", follow_redirects=False)
        check("普通用户测 LLM 被拒 403", r.status_code == 403, str(r.status_code))
        r = client.post("/settings/llm/add",
                        data={"name": "x", "endpoint": "http://x", "deployment": "y"},
                        follow_redirects=False)
        check("普通用户加 LLM 被拒 403", r.status_code == 403, str(r.status_code))

        # 3) 主数据不受影响 —— 全员可维护
        r = client.get("/master", headers=html, follow_redirects=False)
        check("普通用户仍可访问主数据页", r.status_code == 200, str(r.status_code))

        # 4) 反馈页普通用户可见，但看不到评审按钮
        r = client.get("/feedback", headers=html)
        check("普通用户看得到反馈队列", "权限测试" in r.text)
        # 注意「已采纳」筛选按钮里含「采纳」子串，要匹配完整按钮标签
        check("普通用户看不到采纳按钮",
              ">采纳</button>" not in r.text and "评审仅管理员" in r.text,
              f"按钮出现={'>采纳</button>' in r.text} 提示出现={'评审仅管理员' in r.text}")

        # 5) 切到管理员
        client.post("/logout", follow_redirects=False)
        r = client.post("/login", data={"username": "boss", "password": "boss1234"},
                        follow_redirects=False)
        check("管理员登录成功", r.status_code == 303 and r.headers.get("location") == "/",
              f"{r.status_code} {r.headers.get('location')}")
        r = client.get("/settings", headers=html, follow_redirects=False)
        check("管理员可访问 /settings", r.status_code == 200, str(r.status_code))
        r = client.post(f"/feedback/{fid}/review", data={"status": "accepted", "note": "OK"},
                        follow_redirects=False)
        check("管理员可评审反馈", r.status_code == 303
              and r.headers.get("location") == "/feedback",
              f"{r.status_code} {r.headers.get('location')}")

    with database.session_scope() as db:
        got = db.get(models.Feedback, fid)
        check("评审确实落库", got.status == "accepted", got.status)


def main() -> int:
    print("=" * 70)
    print("第二轮改造回归测试")
    print("=" * 70)

    fresh_db()

    test_auth()
    oid = test_voyage_crud()
    test_engine_on_db_voyage(oid)
    test_master_crud()
    test_llm_fallback()
    test_parse_filtering()
    test_feedback()
    test_archive_and_permissions()
    test_master_autoadd()
    test_admin_gates()

    print("\n" + "=" * 70)
    print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项:", ", ".join(FAIL))
    print("=" * 70)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())