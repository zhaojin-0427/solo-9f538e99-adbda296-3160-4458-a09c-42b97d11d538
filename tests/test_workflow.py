"""核心业务流程测试。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier


def test_blank_not_counted_and_repeat_chars(client):
    # 空白不占字；重字按出现次数
    client.post("/sorts", json={"sorts": {"天": 2, "地": 1}})
    r = client.post("/pages", json={"page_id": "p1", "body": "天 地\t天\n"})
    assert r.status_code == 200
    data = r.json()
    assert data["needs"] == {"天": 2, "地": 1}
    assert data["blank_excluded"] == 3  # 空格/制表/换行均不占字


def test_full_happy_flow_print_complete_policy(client):
    client.post("/sorts", json={"sorts": {"甲": 2, "乙": 1}})
    client.post("/pages", json={"page_id": "p1", "body": "甲乙甲"})

    r = client.get("/pages/lockable")
    assert r.json()[0]["can_lock_now"] is True

    r = client.post("/pages/p1/lock")
    assert r.status_code == 200
    assert r.json()["run_no"] == 1 and r.json()["status"] == "printing"

    st = client.get("/status").json()
    assert st["inventory"]["甲"]["held"] == 2
    assert st["inventory"]["甲"]["free"] == 0

    # 印成 -> 默认策略立即拆版归字
    r = client.post("/pages/p1/printed", json={"run_no": 1})
    assert r.json()["status"] == "printed"
    st = client.get("/status").json()
    assert st["inventory"]["甲"]["held"] == 0
    assert st["pages"][0]["locked"] is False
    assert st["pages"][0]["status"] == "printed_out"

    r = client.post("/pages/p1/inspection", json={"run_no": 1, "ok": True})
    assert r.json()["status"] == "approved"
    assert client.get("/status").json()["pages"][0]["status"] == "approved"


def test_concurrent_lock_no_overdraw(client):
    """两页争字：甲只有 3 枚，两页各需 2 枚，只可能一页锁成功。"""
    client.post("/sorts", json={"sorts": {"甲": 3}})
    client.post("/pages", json={"page_id": "a", "body": "甲甲"})
    client.post("/pages", json={"page_id": "b", "body": "甲甲"})

    barrier = Barrier(2)
    results = []

    def lock(pid):
        barrier.wait()  # 尽量同时发，逼出并发
        return client.post(f"/pages/{pid}/lock")

    with ThreadPoolExecutor(max_workers=2) as pool:
        for resp in pool.map(lock, ["a", "b"]):
            results.append(resp)

    codes = sorted(r.status_code for r in results)
    assert codes == [200, 409]
    err = next(r for r in results if r.status_code == 409).json()
    assert err["code"] == "insufficient_sorts"
    assert err["detail"]["shortages"] == {"甲": 1}

    st = client.get("/status").json()
    assert st["inventory"]["甲"]["held"] == 2  # 绝不超领
    locked = [p["page_id"] for p in st["pages"] if p["locked"]]
    assert len(locked) == 1


def test_lockable_list_reflects_shortage(client):
    client.post("/sorts", json={"sorts": {"甲": 1}})
    client.post("/pages", json={"page_id": "a", "body": "甲"})
    client.post("/pages", json={"page_id": "b", "body": "甲甲"})
    lockable = {x["page_id"]: x for x in client.get("/pages/lockable").json()}
    assert lockable["a"]["can_lock_now"] is True
    assert lockable["b"]["can_lock_now"] is False
    assert lockable["b"]["shortages"] == {"甲": 1}

    # a 锁走唯一一枚后，谁都不能再锁
    client.post("/pages/a/lock")
    lockable = {x["page_id"]: x for x in client.get("/pages/lockable").json()}
    assert "a" not in lockable
    assert lockable["b"]["shortages"] == {"甲": 2}


def test_reject_then_redraw_after_distribution(client):
    """默认策略：印成即拆版归字；退样后重印须重新领字，缺字则等。"""
    client.post("/sorts", json={"sorts": {"甲": 2}})
    client.post("/pages", json={"page_id": "p1", "body": "甲甲"})
    client.post("/pages/p1/lock")
    client.post("/pages/p1/printed", json={"run_no": 1})  # 拆版归字
    r = client.post("/pages/p1/inspection", json={"run_no": 1, "ok": False, "reason": "墨色不匀"})
    assert r.json()["status"] == "rejected"

    # 另起一页把活字占走，制造缺字
    client.post("/pages", json={"page_id": "p2", "body": "甲甲"})
    client.post("/pages/p2/lock")

    rep = client.get("/reprints").json()[0]
    assert rep["form_intact"] is False and rep["can_start"] is False
    assert rep["shortages"] == {"甲": 2}

    r = client.post("/pages/p1/reprint")
    assert r.status_code == 409 and r.json()["code"] == "waiting_for_sorts"

    # p2 印成归字，p1 即可重领重印，另开第 2 印次
    client.post("/pages/p2/printed", json={"run_no": 1})
    r = client.post("/pages/p1/reprint")
    assert r.status_code == 200
    body = r.json()
    assert body["started"] is True and body["mode"] == "redraw_sorts"
    assert body["run_no"] == 2
    runs = client.get("/runs", params={"page_id": "p1"}).json()
    assert [x["run_no"] for x in runs] == [1, 2]


def test_reject_reuse_form_under_inspection_pass_policy(make_client):
    """inspection_pass 策略：抽检通过才拆版；退样时版在，重印用原版、不领新字。"""
    with make_client("inspection_pass") as client:
        client.post("/sorts", json={"sorts": {"甲": 2}})
        client.post("/pages", json={"page_id": "p1", "body": "甲甲"})
        client.post("/pages/p1/lock")
        client.post("/pages/p1/printed", json={"run_no": 1})
        # 版未拆：活字仍锁着
        st = client.get("/status").json()
        assert st["inventory"]["甲"]["held"] == 2
        assert st["pages"][0]["locked"] is True

        client.post("/pages/p1/inspection", json={"run_no": 1, "ok": False, "reason": "错字"})
        rep = client.get("/reprints").json()[0]
        assert rep["form_intact"] is True and rep["can_start"] is True

        r = client.post("/pages/p1/reprint")
        assert r.json()["mode"] == "reuse_existing_form"
        assert r.json()["run_no"] == 2
        st = client.get("/status").json()
        assert st["inventory"]["甲"]["held"] == 2  # 未新领字

        client.post("/pages/p1/printed", json={"run_no": 2})
        r = client.post("/pages/p1/inspection", json={"run_no": 2, "ok": True})
        assert r.json()["status"] == "approved"
        st = client.get("/status").json()
        assert st["inventory"]["甲"]["held"] == 0  # 通过才归字


def test_late_reports_do_not_touch_current_form(client):
    """旧印次的迟报：拒收，且不动当前版、不再次归字。"""
    client.post("/sorts", json={"sorts": {"甲": 2}})
    client.post("/pages", json={"page_id": "p1", "body": "甲甲"})
    client.post("/pages/p1/lock")
    client.post("/pages/p1/printed", json={"run_no": 1})
    client.post("/pages/p1/inspection", json={"run_no": 1, "ok": False, "reason": "糊版"})
    client.post("/pages/p1/reprint")  # 第 2 印次开印

    # 第 1 印次的迟到印成回报
    r = client.post("/pages/p1/printed", json={"run_no": 1})
    assert r.status_code == 409 and r.json()["code"] == "run_not_open"

    # 第 2 印次正常印成并通过；再补第 1 印次抽检同样拒收
    client.post("/pages/p1/printed", json={"run_no": 2})
    r = client.post("/pages/p1/inspection", json={"run_no": 1, "ok": True})
    assert r.status_code == 409 and r.json()["code"] == "run_not_awaiting_inspection"

    r = client.post("/pages/p1/inspection", json={"run_no": 2, "ok": True})
    assert r.status_code == 200
    st = client.get("/status").json()
    assert st["inventory"]["甲"]["held"] == 0  # 只归字一次


def test_restart_persists_state(make_client, db_path):
    """重启后接着办：锁版与印次均在 SQLite 内。"""
    with make_client() as c1:
        c1.post("/sorts", json={"sorts": {"甲": 2}})
        c1.post("/pages", json={"page_id": "p1", "body": "甲甲"})
        c1.post("/pages/p1/lock")
        c1.post("/pages/p1/printed", json={"run_no": 1})
        st = c1.get("/status").json()
        assert st["pages"][0]["status"] == "printed_out"

    # 新 app 实例指向同一个 SQLite 文件，等同进程重启
    with make_client() as c2:
        st = c2.get("/status").json()
        assert st["inventory"]["甲"]["total"] == 2
        assert st["pages"][0]["status"] == "printed_out"
        runs = c2.get("/runs").json()
        assert runs[0]["run_no"] == 1 and runs[0]["status"] == "printed"
        # 接着办：抽检通过
        r = c2.post("/pages/p1/inspection", json={"run_no": 1, "ok": True})
        assert r.json()["status"] == "approved"


def test_other_pages_keep_printing_during_reject(client):
    """退样只影响该页：其他在版页照印。"""
    client.post("/sorts", json={"sorts": {"甲": 2, "乙": 1}})
    client.post("/pages", json={"page_id": "p1", "body": "甲甲"})
    client.post("/pages", json={"page_id": "p2", "body": "乙"})
    client.post("/pages/p1/lock")
    client.post("/pages/p2/lock")
    client.post("/pages/p1/printed", json={"run_no": 1})
    client.post("/pages/p1/inspection", json={"run_no": 1, "ok": False, "reason": "污损"})

    # p2 不受影响，照印
    r = client.post("/pages/p2/printed", json={"run_no": 1})
    assert r.status_code == 200
    r = client.post("/pages/p2/inspection", json={"run_no": 1, "ok": True})
    assert r.json()["status"] == "approved"


def test_sorts_cannot_drop_below_held(client):
    client.post("/sorts", json={"sorts": {"甲": 2}})
    client.post("/pages", json={"page_id": "p1", "body": "甲甲"})
    client.post("/pages/p1/lock")
    r = client.post("/sorts", json={"sorts": {"甲": 1}})
    assert r.status_code == 409 and r.json()["code"] == "below_held"
