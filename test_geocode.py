# -*- coding: utf-8 -*-
"""港口经纬度自动补全的回归测试。

全部离线：UN/LOCODE 用假数据文件，Open-Meteo 只测挑选逻辑（不发请求），
端点测试把 download/lookup 打桩。跑法：python test_geocode.py
"""
from __future__ import annotations

import csv
import json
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
    """独立临时数据库，不碰生产库。与 test_round2.py 相同套路。"""
    tmp = Path(tempfile.mkdtemp(prefix="ce_geo_test_"))
    import app.db as database

    database.DB_PATH = tmp / "test.db"
    database.DATABASE_URL = f"sqlite:///{database.DB_PATH}"
    database.engine.dispose()
    database.engine = database._make_engine()
    database.SessionLocal.configure(bind=database.engine)
    return tmp


# 假 UN/LOCODE 列表：覆盖 精确/Pt后缀/无坐标行/包含匹配/跨国重名/功能位 各情形
FAKE_ROWS = [
    # (Country, Location, Name, Function, Coordinates)
    ("CN", "QHD", "Qinhuangdao Pt", "1-------", "3955N 11935E"),
    ("CN", "TZO", "Taizhou", "1-3-----", "3229N 11954E"),
    ("CN", "TAZ", "Taizhou Pt", "1-------", ""),          # 无坐标 → 不进索引
    ("SG", "SIN", "Singapore", "1--45---", ""),            # 无坐标
    ("SG", "JUR", "Jurong/Singapore", "1-3-----", "0120N 10342E"),
    ("NG", "ONN", "Onne", "1-3-----", "0443N 00709E"),
    ("JP", "ONN", "Onne", "1-------", "4338N 14122E"),     # 跨国重名 → 无国家时歧义
    ("NG", "LAG", "Lagos Area", "1-------", "0627N 00323E"),
    ("NG", "LGB", "Lagos Berth", "--3-----", "0620N 00330E"),
]

HEADER = ["Change", "Country", "Location", "Name", "NameWoDiacritics", "Subdivision",
          "Status", "Function", "Date", "IATA", "Coordinates", "Remarks"]


def fake_dataset(tmp: Path):
    """写一个假 UN/LOCODE 列表并把 geocode 指过去（含放宽体积门槛）。"""
    from app.intel import geocode

    p = tmp / "unlocode.csv"
    with open(p, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        for cc, loc, name, func, coord in FAKE_ROWS:
            w.writerow(["", cc, loc, name, name, "", "RL", func, "1201", "", coord, ""])
    geocode.MIN_DATASET_BYTES = 10
    geocode.DATASET_PATH = p
    geocode._reset_caches()
    return p


# ---------------------------------------------------------------- 各测试


def test_parse_dmm():
    print("\n[度分格式解析]")
    from app.intel import geocode

    p = geocode.parse_dmm
    check("北纬度东经度", p("3955N 11935E") is not None
          and abs(p("3955N 11935E")[0] - 39.9167) < 1e-3
          and abs(p("3955N 11935E")[1] - 119.5833) < 1e-3, str(p("3955N 11935E")))
    check("南纬取负", p("2951S 03101E") is not None and p("2951S 03101E")[0] < 0,
          str(p("2951S 03101E")))
    check("经度前导零", p("0120N 10342E") is not None
          and abs(p("0120N 10342E")[1] - 103.7) < 1e-3, str(p("0120N 10342E")))
    check("西经取负", p("3519S 14804E") is not None and p("3519S 14804E")[0] < 0)
    check("空串 → None", p("") is None)
    check("垃圾串 → None", p("garbage") is None)
    check("分值越界 → None", p("3975N 11935E") is None)
    check("纬度超90 → None", p("9955N 11935E") is None)
    check("缺经度 → None", p("3955N") is None)
    check("错半球字母 → None", p("3955X 11935E") is None)


def test_unlocode_match(tmp: Path):
    print("\n[UN/LOCODE 匹配]")
    from app import models
    from app.intel import geocode

    fake_dataset(tmp)

    h = geocode.lookup_unlocode("Onne", "Nigeria")
    check("精确匹配+国家过滤", h is not None and h["locode"] == "ONN"
          and abs(h["lat"] - 4.7167) < 1e-3, str(h))

    h = geocode.lookup_unlocode("Onne", "")
    check("无国家裸查 → 仍给出最优候选", h is not None and h["locode"] == "ONN", str(h))
    h = geocode.lookup_unlocode("Onne", "", unique_only=True)
    check("unique_only 且全球歧义 → 拒绝", h is None, str(h))

    h = geocode.lookup_unlocode("Qinhuangdao", "China")
    check("Pt 后缀变体命中", h is not None and h["locode"] == "QHD", str(h))

    h = geocode.lookup_unlocode("Singapore", "Singapore")
    check("包含匹配 Singapore→Jurong", h is not None and h["locode"] == "JUR"
          and abs(h["lon"] - 103.7) < 1e-3, str(h))

    h = geocode.lookup_unlocode("Taizhou", "China")
    check("无坐标的行不进索引", h is not None and h["locode"] == "TZO", str(h))

    h = geocode.lookup_unlocode("Lagos", "NG")
    check("港口功能位('1')优先", h is not None and h["locode"] == "LAG", str(h))

    h = geocode.lookup_unlocode("", "China")
    check("空名 → None", h is None)

    # autofill_new_port：只认全球唯一命中
    row = models.Port(name="Qinhuangdao")
    ok = geocode.autofill_new_port(row)
    check("autofill 填坐标+补国家", ok and abs(row.latitude - 39.9167) < 1e-3
          and row.country == "China", f"{row.latitude},{row.longitude},{row.country}")

    row2 = models.Port(name="Onne")
    ok2 = geocode.autofill_new_port(row2)
    check("autofill 歧义名不填", not ok2 and row2.latitude is None)

    row3 = models.Port(name="Nowhere ZZ")
    ok3 = geocode.autofill_new_port(row3)
    check("autofill 查无此港不填", not ok3 and row3.latitude is None)


def test_pick_open_meteo():
    print("\n[Open-Meteo 候选挑选（离线）]")
    from app.intel import geocode

    res = [
        {"name": "Onne", "country": "Japan", "country_code": "JP",
         "latitude": 43.63694, "longitude": 144.03444, "feature_code": "PPL", "population": 5000},
        {"name": "Onne", "country": "Nigeria", "country_code": "NG",
         "latitude": 4.72444, "longitude": 7.15262, "feature_code": "PPL", "population": 3000},
    ]
    h = geocode.pick_open_meteo(res, "Nigeria")
    check("Onne 挑尼日利亚不挑日本", h is not None and h["country_cc"] == "NG"
          and abs(h["lat"] - 4.72444) < 1e-9, str(h))

    res2 = [
        {"name": "Apapa", "country": "Nigeria", "country_code": "NG",
         "latitude": 6.4488, "longitude": 3.35901, "feature_code": "PPLA3", "population": 20000},
        {"name": "Apapa", "country": "Nigeria", "country_code": "NG",
         "latitude": 10.27221, "longitude": 8.27806, "feature_code": "PPLA2", "population": 200000},
    ]
    h2 = geocode.pick_open_meteo(res2, "Nigeria")
    check("同国重名按 feature 排名挑大城市", h2 is not None and h2["lat"] == 10.27221, str(h2))

    h3 = geocode.pick_open_meteo(res, "Atlantis")
    check("国家不认识且无候选 → None", h3 is None, str(h3))
    h4 = geocode.pick_open_meteo([], "Nigeria")
    check("空结果 → None", h4 is None)
    h5 = geocode.pick_open_meteo([{"name": "X", "country": "Nigeria", "country_code": "NG",
                                    "latitude": None, "longitude": None}], "Nigeria")
    check("坐标缺失的结果被跳过", h5 is None)


def test_fill_missing_coords():
    print("\n[缺坐标补全 fill_missing_coords]")
    from app import db as database, models
    from app.intel import geocode

    database.init_db()
    with database.session_scope() as db:
        a = models.Port(name="PortA")
        b = models.Port(name="PortB", latitude=1.0, longitude=2.0)
        c = models.Port(name="PortC", is_archived=True)
        d = models.Port(name="PortD")
        db.add_all([a, b, c, d])
        db.flush()
        ids = {"a": a.id, "b": b.id, "c": c.id, "d": d.id}

    orig_lookup, orig_ds = geocode.lookup, geocode.ensure_dataset
    geocode.ensure_dataset = lambda: (True, "test")
    geocode.lookup = lambda name, country="": (
        {"lat": 10.0, "lon": 20.0, "source": "UN/LOCODE", "matched": name,
         "locode": "X", "country_cc": "XX"} if name == "PortA" else None
    )
    try:
        with database.session_scope() as db:
            res = geocode.fill_missing_coords(db)
    finally:
        geocode.lookup, geocode.ensure_dataset = orig_lookup, orig_ds

    check("dataset 说明透传", res["dataset"] == "test", res["dataset"])
    check("filled 含 PortA 且带来源",
          any(f["name"] == "PortA" and f["source"] == "UN/LOCODE" for f in res["filled"]),
          str(res["filled"]))
    check("PortD 进 failed", any(f["name"] == "PortD" for f in res["failed"]))

    with database.session_scope() as db:
        pa, pb, pc = db.get(models.Port, ids["a"]), db.get(models.Port, ids["b"]), db.get(models.Port, ids["c"])
        check("PortA 落库", pa.latitude == 10.0 and pa.longitude == 20.0)
        check("PortB 原值不动", pb.latitude == 1.0 and pb.longitude == 2.0)
        check("归档港口跳过", pc.latitude is None)

    # ids 过滤
    orig_lookup2 = geocode.lookup
    calls = []
    geocode.lookup = lambda name, country="": calls.append(name) or None
    try:
        with database.session_scope() as db:
            res2 = geocode.fill_missing_coords(db, [ids["d"]])
    finally:
        geocode.lookup = orig_lookup2
    check("ids 过滤只查指定港口", calls == ["PortD"], str(calls))


def test_repo_autofill(tmp: Path):
    print("\n[航线输入自动登记 + 坐标顺带补全]")
    from sqlalchemy import select

    from app import db as database, models, repo
    from app.intel import geocode

    database.init_db()
    fake_dataset(tmp)

    with database.session_scope() as db:
        added = repo.ensure_master_rows(
            db, [], [{"name": "Qinhuangdao"}, {"name": "Nowhere XX"}]
        )
        check("两个新港口都登记", "Qinhuangdao" in added["ports"] and "Nowhere XX" in added["ports"],
              str(added))

    with database.session_scope() as db:
        rows = {p.name: p for p in db.scalars(select(models.Port))}
        qhd = rows.get("Qinhuangdao")
        check("已知港口自动补上坐标", qhd is not None and abs(qhd.latitude - 39.9167) < 1e-3
              and abs(qhd.longitude - 119.5833) < 1e-3,
              f"{qhd.latitude if qhd else None},{qhd.longitude if qhd else None}")
        check("国家也补上（英文）", qhd is not None and qhd.country == "China",
              qhd.country if qhd else "")
        nw = rows.get("Nowhere XX")
        check("查无此港的仍登记、坐标留空", nw is not None and nw.latitude is None
              and nw.remark == repo.AUTO_ADD_REMARK)


def test_endpoint(tmp: Path):
    print("\n[补全端点 + 内联保存经纬度]")
    from fastapi.testclient import TestClient

    from app import auth, db as database, models
    from app.intel import geocode
    from app.web.server import app

    database.init_db()
    with database.session_scope() as db:
        if auth.get_user(db, "geo_u") is None:
            auth.create_user(db, "geo_u", "pw1234")
        p = models.Port(name="GeoPort Test", country="Nigeria")
        db.add(p)
        db.flush()
        port_id = p.id

    # 打桩网络：启动预取不下载、端点不真查
    orig = (geocode.dataset_ready, geocode.ensure_dataset, geocode.lookup)
    geocode.dataset_ready = lambda: True
    geocode.ensure_dataset = lambda: (True, "test")
    geocode.lookup = lambda name, country="": (
        {"lat": 4.7, "lon": 7.1, "source": "Open-Meteo", "matched": name,
         "locode": "", "country_cc": "NG"} if name == "GeoPort Test" else None
    )
    try:
        with TestClient(app) as client:
            r = client.post("/master/ports/geocode", follow_redirects=False)
            check("未登录 → 401", r.status_code == 401, str(r.status_code))

            client.post("/login", data={"username": "geo_u", "password": "pw1234"},
                        follow_redirects=False)
            r = client.post("/master/ports/geocode", data={"payload": "{}"})
            j = r.json()
            check("端点返回 ok", j.get("ok") is True, str(j)[:150])
            check("filled 含目标港口",
                  any(f["name"] == "GeoPort Test" and f["source"] == "Open-Meteo"
                      for f in j.get("filled", [])))

            with database.session_scope() as db:
                p1 = db.get(models.Port, port_id)
                check("端点补全已落库", p1.latitude == 4.7 and p1.longitude == 7.1,
                      f"{p1.latitude},{p1.longitude}")

            # 内联保存经纬度（TAB_MAP 白名单放行 latitude/longitude）
            r = client.post(f"/master/ports/{port_id}/update",
                            data={"payload": json.dumps({"latitude": 5.5, "longitude": 6.6})},
                            follow_redirects=False)
            check("内联保存经纬度 → 303", r.status_code == 303, str(r.status_code))
    finally:
        (geocode.dataset_ready, geocode.ensure_dataset, geocode.lookup) = orig

    with database.session_scope() as db:
        p = db.get(models.Port, port_id)
        check("内联保存覆盖成功", abs(p.latitude - 5.5) < 1e-9 and abs(p.longitude - 6.6) < 1e-9,
              f"{p.latitude},{p.longitude}")


def main() -> int:
    print("=" * 70)
    print("港口坐标自动补全 · 回归测试")
    print("=" * 70)
    tmp = Path(tempfile.mkdtemp(prefix="ce_geo_"))
    fresh_db()

    test_parse_dmm()
    test_unlocode_match(tmp)
    test_pick_open_meteo()
    test_fill_missing_coords()
    test_repo_autofill(tmp)
    test_endpoint(tmp)

    print("\n" + "=" * 70)
    print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    if FAIL:
        for f in FAIL:
            print("  失败:", f)
    print("=" * 70)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())