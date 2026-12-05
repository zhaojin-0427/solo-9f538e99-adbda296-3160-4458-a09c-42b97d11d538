"""切换 RETURN_SORTS_ON 时机后的流程回归。

覆盖题面验收点：
* 旧库启动对账：已抽检通过却仍锁的版补归字，保留原抽检结论；
* 切到 print_complete：印成待检的旧版启动先拆，等字页可排；
* 双向切换收敛：inspection_pass -> print_complete -> inspection_pass，
  退样留版跨策略沿用、拆过则按库存重领；
* 归字失败回滚原状，修复后重试只归一次（幂等）；
* 抽检结论与遗留版归字在同一事务提交（失败则结论也不落地）。
"""
from __future__ import annotations

import sqlite3

import pytest

from app import service
from app.database import connect, init_db


def _seed_legacy_approved_leak(db_path: str) -> None:
    """手工构造“旧版缺陷留下的库”：p1 抽检已 approved，但 lockup 仍在、
    sorts.held 未归还（正是题面事故落库后的形态）。"""
    conn = connect(db_path)
    try:
        init_db(conn)
        conn.execute("INSERT INTO sorts(char,total,held) VALUES('甲',2,2)")
        conn.execute(
            "INSERT INTO pages(page_id,body,status) VALUES('p1','甲甲','approved')"
        )
        conn.execute(
            "INSERT INTO page_sorts(page_id,char,need) VALUES('p1','甲',2)"
        )
        conn.execute(
            "INSERT INTO lockups(page_id,locked_at) VALUES('p1','2026-01-01 00:00:00')"
        )
        conn.execute(
            "INSERT INTO lockup_sorts(page_id,char,qty) VALUES('p1','甲',2)"
        )
        conn.execute(
            "INSERT INTO runs(page_id,run_no,status,result,created_at,"
            "printed_at,inspected_at) VALUES('p1',1,'approved','ok',"
            "'2026-01-01 00:00:00','2026-01-01 01:00:00','2026-01-01 02:00:00')"
        )
        conn.execute(
            "INSERT INTO events(kind,page_id,run_id,detail) VALUES"
            "('inspection_approved','p1',1,'{\"run_no\":1,\"result\":\"ok\"}')"
        )
    finally:
        conn.close()


def _events(client) -> list[dict]:
    return client.get("/events", params={"limit": 500}).json()


def test_startup_recovery_returns_approved_leak_and_keeps_conclusion(make_client, db_path):
    _seed_legacy_approved_leak(db_path)

    with make_client("print_complete") as c:
        report = c.get("/admin/startup-reconcile").json()["report"]
        assert report["ok"] is True
        assert len(report["dismantled"]) == 1
        item = report["dismantled"][0]
        assert item["page_id"] == "p1"
        assert item["reason"] == service.RC_APPROVED_LOCKED
        assert item["distributed"] == {"甲": 2}
        assert report["failed"] == []

        st = c.get("/status").json()
        assert st["inventory"]["甲"] == {"total": 2, "held": 0, "free": 2}
        p1 = next(p for p in st["pages"] if p["page_id"] == "p1")
        assert p1["status"] == "approved" and p1["locked"] is False

        # 原抽检结论原样保留
        runs = c.get("/runs", params={"page_id": "p1"}).json()
        assert len(runs) == 1
        assert runs[0]["run_no"] == 1 and runs[0]["status"] == "approved"
        assert runs[0]["result"] == "ok"

        # 归还的活字让等字的 p2 立刻可排、可锁
        c.post("/pages", json={"page_id": "p2", "body": "甲甲"})
        lockable = {x["page_id"]: x for x in c.get("/pages/lockable").json()}
        assert lockable["p2"]["can_lock_now"] is True
        assert c.post("/pages/p2/lock").status_code == 200

        # 对账重试幂等：没有版可拆，不再归字
        again = c.post("/admin/reconcile").json()
        assert again["dismantled"] == [] and again["failed"] == []

        returns = [e for e in _events(c)
                   if e["kind"] == "reconcile_return" and e["page_id"] == "p1"]
        assert len(returns) == 1  # 只归一次


def test_switch_to_print_complete_dismantles_printed_forms_at_startup(make_client, db_path):
    """事故现场的另一种落库形态：旧策略下 p1 已印成待检、版仍锁；
    改 print_complete 沿用旧库重启 -> 启动先拆，抽检结论之后照常提交。"""
    with make_client("inspection_pass") as c1:
        c1.post("/sorts", json={"sorts": {"甲": 2}})
        c1.post("/pages", json={"page_id": "p1", "body": "甲甲"})
        c1.post("/pages", json={"page_id": "p2", "body": "甲甲"})
        assert c1.post("/pages/p1/lock").status_code == 200
        assert c1.post("/pages/p1/printed", json={"run_no": 1}).status_code == 200
        st = c1.get("/status").json()
        assert st["inventory"]["甲"]["held"] == 2
        assert next(p for p in st["pages"] if p["page_id"] == "p1")["locked"] is True

    with make_client("print_complete") as c2:
        report = c2.get("/admin/startup-reconcile").json()["report"]
        assert [d["page_id"] for d in report["dismantled"]] == ["p1"]
        assert report["dismantled"][0]["reason"] == service.RC_PRINTED_SWITCH

        st = c2.get("/status").json()
        assert st["inventory"]["甲"]["held"] == 0
        p1 = next(p for p in st["pages"] if p["page_id"] == "p1")
        assert p1["status"] == "printed_out" and p1["locked"] is False

        # 等字页 p2 可排可锁
        lockable = {x["page_id"]: x for x in c2.get("/pages/lockable").json()}
        assert lockable["p2"]["can_lock_now"] is True
        assert c2.post("/pages/p2/lock").status_code == 200

        # p1 随后抽检通过：结论提交，且不发生第二次归字
        r = c2.post("/pages/p1/inspection", json={"run_no": 1, "ok": True})
        assert r.status_code == 200 and r.json()["status"] == "approved"
        assert c2.get("/status").json()["inventory"]["甲"]["held"] == 2  # p2 锁着


def test_bidirectional_switch_converges(make_client, db_path):
    # 方向 A：inspection_pass -> print_complete（题面切换）
    with make_client("inspection_pass") as c1:
        c1.post("/sorts", json={"sorts": {"甲": 4}})
        c1.post("/pages", json={"page_id": "a", "body": "甲甲"})
        c1.post("/pages", json={"page_id": "b", "body": "甲甲"})
        assert c1.post("/pages/a/lock").status_code == 200
        assert c1.post("/pages/a/printed", json={"run_no": 1}).status_code == 200
        assert c1.get("/status").json()["inventory"]["甲"]["held"] == 2

    with make_client("print_complete") as c2:
        rep = c2.get("/admin/startup-reconcile").json()["report"]
        assert [d["page_id"] for d in rep["dismantled"]] == ["a"]
        assert c2.get("/status").json()["inventory"]["甲"]["held"] == 0

        assert c2.post("/pages/b/lock").status_code == 200  # 等字页先排
        r = c2.post("/pages/a/inspection", json={"run_no": 1, "ok": False, "reason": "墨色不匀"})
        assert r.json()["status"] == "rejected"
        ready = next(x for x in c2.get("/reprints").json() if x["page_id"] == "a")
        assert ready["form_intact"] is False and ready["mode"] == "redraw_sorts"

        r = c2.post("/pages/a/reprint")
        assert r.status_code == 200
        assert r.json()["mode"] == "redraw_sorts" and r.json()["run_no"] == 2
        assert c2.post("/pages/a/printed", json={"run_no": 2}).status_code == 200
        assert c2.post("/pages/a/inspection", json={"run_no": 2, "ok": True}).status_code == 200
        assert c2.post("/pages/b/printed", json={"run_no": 1}).status_code == 200
        assert c2.post("/pages/b/inspection", json={"run_no": 1, "ok": True}).status_code == 200
        st = c2.get("/status").json()
        assert st["inventory"]["甲"]["held"] == 0
        assert all(p["locked"] is False for p in st["pages"])

    # 方向 B：切回 inspection_pass，新流程“通过才归字”，退样留原版
    with make_client("inspection_pass") as c3:
        c3.post("/pages", json={"page_id": "c", "body": "甲甲"})
        c3.post("/pages", json={"page_id": "d", "body": "甲"})
        assert c3.post("/pages/c/lock").status_code == 200
        assert c3.post("/pages/c/printed", json={"run_no": 1}).status_code == 200
        assert c3.get("/status").json()["inventory"]["甲"]["held"] == 2
        assert c3.post("/pages/c/inspection", json={"run_no": 1, "ok": True}).status_code == 200
        assert c3.get("/status").json()["inventory"]["甲"]["held"] == 0

        assert c3.post("/pages/d/lock").status_code == 200
        assert c3.post("/pages/d/printed", json={"run_no": 1}).status_code == 200
        assert c3.post("/pages/d/inspection", json={"run_no": 1, "ok": False, "reason": "错字"})
        assert c3.get("/status").json()["inventory"]["甲"]["held"] == 1
        d = next(p for p in c3.get("/status").json()["pages"] if p["page_id"] == "d")
        assert d["status"] == "rejected" and d["locked"] is True

    # 再次切到 print_complete：退样已留原版必须保留，重印沿用、不领新字
    with make_client("print_complete") as c4:
        rep = c4.get("/admin/startup-reconcile").json()["report"]
        assert rep["dismantled"] == []
        kept = {k["page_id"]: k["reason"] for k in rep["kept"]}
        assert kept.get("d") == service.RC_KEEP_REJECTED

        st = c4.get("/status").json()
        assert st["inventory"]["甲"]["held"] == 1
        ready = next(x for x in c4.get("/reprints").json() if x["page_id"] == "d")
        assert ready["form_intact"] is True and ready["can_start"] is True

        r = c4.post("/pages/d/reprint")
        assert r.status_code == 200
        assert r.json()["mode"] == "reuse_existing_form" and r.json()["run_no"] == 2
        assert c4.get("/status").json()["inventory"]["甲"]["held"] == 1

        # 新印次按当前 print_complete 时机报印成，沿用的原版随之归字
        assert c4.post("/pages/d/printed", json={"run_no": 2}).status_code == 200
        assert c4.get("/status").json()["inventory"]["甲"]["held"] == 0
        assert c4.post("/pages/d/inspection", json={"run_no": 2, "ok": True}).status_code == 200


def test_reconcile_failure_keeps_state_and_retry_returns_once(make_client, db_path):
    # 先在 inspection_pass 下造一张“印成待检、版仍锁”的页
    with make_client("inspection_pass") as c1:
        c1.post("/sorts", json={"sorts": {"甲": 2}})
        c1.post("/pages", json={"page_id": "p1", "body": "甲甲"})
        assert c1.post("/pages/p1/lock").status_code == 200
        assert c1.post("/pages/p1/printed", json={"run_no": 1}).status_code == 200

    # 制造归字失败：held 被改到低于锁版量，退字会触发 sorts.held>=0 约束
    raw = sqlite3.connect(db_path, timeout=30)
    try:
        raw.execute("UPDATE sorts SET held=1 WHERE char='甲'")
        raw.commit()
    finally:
        raw.close()

    with make_client("print_complete") as c2:
        # 启动对账先失败一次（单版事务回滚，原状保留）
        startup = c2.get("/admin/startup-reconcile").json()["report"]
        assert len(startup["failed"]) == 1
        assert startup["failed"][0]["page_id"] == "p1"

        # 手动重试仍然失败：状态不动
        r = c2.post("/admin/reconcile")
        rep = r.json()
        assert r.status_code == 200 and rep["ok"] is False
        assert len(rep["failed"]) == 1 and rep["failed"][0]["page_id"] == "p1"
        st = c2.get("/status").json()
        assert st["inventory"]["甲"]["held"] == 1
        assert next(p for p in st["pages"] if p["page_id"] == "p1")["locked"] is True

        # 排除数据不一致后重试成功
        raw = sqlite3.connect(db_path, timeout=30)
        try:
            raw.execute("UPDATE sorts SET held=2 WHERE char='甲'")
            raw.commit()
        finally:
            raw.close()

        r = c2.post("/admin/reconcile")
        rep = r.json()
        assert r.status_code == 200 and rep["ok"] is True
        assert [d["page_id"] for d in rep["dismantled"]] == ["p1"]
        assert rep["dismantled"][0]["distributed"] == {"甲": 2}
        st = c2.get("/status").json()
        assert st["inventory"]["甲"]["held"] == 0
        assert next(p for p in st["pages"] if p["page_id"] == "p1")["locked"] is False

        # 再重试：幂等空转，绝不第二次归字
        r = c2.post("/admin/reconcile")
        assert r.json()["dismantled"] == [] and r.json()["failed"] == []

        returns = [e for e in _events(c2)
                   if e["kind"] == "reconcile_return" and e["page_id"] == "p1"]
        assert len(returns) == 1  # 只归一次


def test_inspection_approval_commits_legacy_return_in_same_transaction(tmp_path):
    """不经启动对账（直接调领域层）：旧时机留下的锁版，在切换后报抽检通过，
    结论与归字必须同一事务提交。"""
    db = str(tmp_path / "direct.db")
    conn = connect(db)
    try:
        init_db(conn)
        service.upsert_sorts(conn, {"甲": 2})
        service.register_page(conn, "p1", "甲甲")
        service.lock_page(conn, "p1")
        service.report_printed(conn, "p1", 1, service.RETURN_INSPECT)  # 旧时机：留版
        assert conn.execute("SELECT held FROM sorts WHERE char='甲'").fetchone()["held"] == 2

        view = service.report_inspection(conn, "p1", 1, True, None, service.RETURN_PRINT)
        assert view["status"] == "approved"
        assert conn.execute("SELECT held FROM sorts WHERE char='甲'").fetchone()["held"] == 0
        assert conn.execute("SELECT COUNT(*) AS c FROM lockups").fetchone()["c"] == 0
        run = conn.execute("SELECT status,result FROM runs WHERE run_no=1").fetchone()
        assert run["status"] == "approved" and run["result"] == "ok"
    finally:
        conn.close()


def test_failed_return_rolls_back_inspection_conclusion(tmp_path):
    """归字若失败（库存约束），抽检结论一并回滚：仍为 printed/printed_out，版还在。"""
    db = str(tmp_path / "atomic.db")
    conn = connect(db)
    try:
        init_db(conn)
        service.upsert_sorts(conn, {"甲": 2})
        service.register_page(conn, "p1", "甲甲")
        service.lock_page(conn, "p1")
        service.report_printed(conn, "p1", 1, service.RETURN_INSPECT)
        conn.execute("UPDATE sorts SET held=1 WHERE char='甲'")  # 人为不一致

        with pytest.raises(sqlite3.IntegrityError):
            service.report_inspection(conn, "p1", 1, True, None, service.RETURN_PRINT)

        run = conn.execute("SELECT status FROM runs WHERE run_no=1").fetchone()
        assert run["status"] == service.R_PRINTED  # 结论未提交
        page = conn.execute("SELECT status FROM pages WHERE page_id='p1'").fetchone()
        assert page["status"] == service.PRINTED_OUT
        assert conn.execute("SELECT 1 FROM lockups WHERE page_id='p1'").fetchone() is not None
        assert conn.execute("SELECT held FROM sorts WHERE char='甲'").fetchone()["held"] == 1
    finally:
        conn.close()


def test_reconcile_keeps_printing_and_rejected_forms(make_client, db_path):
    """启动对账只拆“该归未归”的版：印中版与退样留版原样保留。"""
    with make_client("inspection_pass") as c:
        c.post("/sorts", json={"sorts": {"甲": 3}})
        c.post("/pages", json={"page_id": "printing", "body": "甲"})
        c.post("/pages", json={"page_id": "rejected", "body": "甲甲"})
        c.post("/pages/printing/lock")  # 只锁版，尚未印成 -> 印中
        c.post("/pages/rejected/lock")
        c.post("/pages/rejected/printed", json={"run_no": 1})
        c.post("/pages/rejected/inspection", json={"run_no": 1, "ok": False, "reason": "污"})

    with make_client("print_complete") as c2:
        rep = c2.post("/admin/reconcile").json()
        assert rep["dismantled"] == []
        reasons = {k["page_id"]: k["reason"] for k in rep["kept"]}
        assert reasons["printing"] == service.RC_KEEP_PRINTING
        assert reasons["rejected"] == service.RC_KEEP_REJECTED
        st = c2.get("/status").json()
        assert st["inventory"]["甲"]["held"] == 3  # 1（印中）+ 2（退样留版）
        assert {p["page_id"]: p["locked"] for p in st["pages"]} == {
            "printing": True, "rejected": True}
