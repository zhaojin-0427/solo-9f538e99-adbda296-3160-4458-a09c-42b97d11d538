#!/usr/bin/env python3
"""归字时机切换修复的真实进程端到端核对脚本（仅用标准库 + 项目依赖）。

它会用当前 Python 解释器按 Dockerfile 同款命令启动若干个 uvicorn 子进程，
使用独立临时 SQLite 库，依次验证：

  场景1 题面事故：inspection_pass 下印成（版留）-> 改 print_complete 沿用旧库
        重启 -> 启动对账先拆 -> 等字页可排可锁 -> 抽检通过不二次归字；
  场景2 旧库恢复：手工构造“已抽检 approved 但 lockup 仍在、held 未还”的库，
        启动即补还，原抽检结论保留，流水只一条；
  场景3 归字失败重试：制造 held 与锁版量不一致使归字违反 CHECK(held>=0)，
        失败回滚原状 -> 修复 -> 重试成功且只归一次；
  场景4 双向切换反向：print_complete -> inspection_pass（印成不归、通过才归、
        退样留版）-> 再切 print_complete（退样留版保留、重印沿用原版）。

用法：
    python scripts/verify_switch.py                 # 用当前解释器（需已装 requirements）
    python scripts/verify_switch.py --port-base 9111 --keep-workdir
退出码非 0 表示有断言失败。
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent


class Reporter:
    def __init__(self) -> None:
        self.results: list[tuple[str, bool, str]] = []

    def check(self, name: str, cond: bool, detail: str = "") -> None:
        self.results.append((name, bool(cond), detail))
        mark = "PASS" if cond else "FAIL"
        print(f"[{mark}] {name}" + (f" -- {detail}" if detail and not cond else ""), flush=True)

    def summary(self) -> int:
        failed = [n for n, ok, _ in self.results if not ok]
        print("\n================ 汇总 ================", flush=True)
        for name, ok, _ in self.results:
            print(f"{'OK ' if ok else 'XX '} {name}")
        print(f"\n共 {len(self.results)} 项，失败 {len(failed)} 项")
        return 1 if failed else 0


def http(base: str, method: str, path: str, body=None):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read().decode("utf-8")
            ctype = r.headers.get("Content-Type", "")
            if "application/json" in ctype:
                return r.status, json.loads(raw)
            return r.status, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"raw": raw}


def start_server(db_path: Path, policy: str, port: int, log_path: Path):
    env = os.environ.copy()
    env["PRINT_DB_PATH"] = str(db_path)
    env["RETURN_SORTS_ON"] = policy
    env["PYTHONPATH"] = str(APP_DIR) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    log = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(APP_DIR), env=env, stdout=log, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 40
    last: Exception | None = None
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                f"server exited early; log tail:\n{log_path.read_text(encoding='utf-8')[-2000:]}"
            )
        try:
            status, _ = http(base, "GET", "/status")
            if status == 200:
                return proc, base, log
        except Exception as e:  # 还没起来
            last = e
        time.sleep(0.4)
    proc.send_signal(signal.SIGTERM)
    raise RuntimeError(f"server not ready: {last}; log tail:\n{log_path.read_text(encoding='utf-8')[-2000:]}")


def stop_server(proc: subprocess.Popen, log) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except ProcessLookupError:
        pass
    log.close()
    time.sleep(0.5)


def fresh_db(workdir: Path, name: str) -> Path:
    p = workdir / name
    for ext in ("", "-wal", "-shm"):
        f = Path(str(p) + ext)
        if f.exists():
            f.unlink()
    return p


def seed_approved_leak(db_path: Path) -> None:
    """构造“旧版缺陷留下的库”：p1 已 approved，但 lockup 仍在、held 未还。"""
    sys.path.insert(0, str(APP_DIR))
    from app.database import connect, init_db  # noqa: E402

    conn = connect(str(db_path))
    try:
        init_db(conn)
        conn.execute("INSERT INTO sorts(char,total,held) VALUES('甲',2,2)")
        conn.execute("INSERT INTO pages(page_id,body,status) VALUES('p1','甲甲','approved')")
        conn.execute("INSERT INTO page_sorts(page_id,char,need) VALUES('p1','甲',2)")
        conn.execute("INSERT INTO lockups(page_id,locked_at) VALUES('p1','2026-01-01 00:00:00')")
        conn.execute("INSERT INTO lockup_sorts(page_id,char,qty) VALUES('p1','甲',2)")
        conn.execute(
            "INSERT INTO runs(page_id,run_no,status,result,created_at,printed_at,inspected_at)"
            " VALUES('p1',1,'approved','ok','2026-01-01 00:00:00','2026-01-01 01:00:00',"
            "'2026-01-01 02:00:00')"
        )
    finally:
        conn.close()


def set_held(db_path: Path, value: int, ch: str = "甲") -> None:
    raw = sqlite3.connect(str(db_path), timeout=30)
    try:
        raw.execute("UPDATE sorts SET held=? WHERE char=?", (value, ch))
        raw.commit()
    finally:
        raw.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="归字时机切换修复的真实进程核对")
    parser.add_argument("--port-base", type=int, default=8011, help="四个场景依次使用的起始端口")
    parser.add_argument("--workdir", default=None, help="工作目录（默认临时目录）")
    parser.add_argument("--keep-workdir", action="store_true", help="保留工作目录并打印路径")
    args = parser.parse_args()

    if args.workdir:
        workdir = Path(args.workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        keep = True
    else:
        workdir = Path(tempfile.mkdtemp(prefix="printshop-verify-"))
        keep = args.keep_workdir
    print(f"workdir: {workdir}")
    r = Reporter()
    pb = args.port_base

    # ===== 场景 1：题面事故（正向切换 + 启动先拆） =====
    print("\n=== 场景1：inspection_pass 印成 -> print_complete 旧库重启 ===", flush=True)
    db1 = fresh_db(workdir, "live1.db")
    proc, base, log = start_server(db1, "inspection_pass", pb, workdir / "s1-old.log")
    try:
        r.check("s1 /docs 可访问", http(base, "GET", "/docs")[0] == 200)
        r.check("s1 openapi 含 /admin/reconcile",
                 "/admin/reconcile" in http(base, "GET", "/openapi.json")[1]["paths"])
        http(base, "POST", "/sorts", {"sorts": {"甲": 2, "乙": 1}})
        http(base, "POST", "/pages", {"page_id": "p1", "body": "甲甲"})
        http(base, "POST", "/pages", {"page_id": "p2", "body": "甲乙"})
        s, rr = http(base, "POST", "/pages/p1/lock")
        r.check("s1 p1 锁版", s == 200 and rr["run_no"] == 1, str(rr))
        s, rr = http(base, "POST", "/pages/p1/printed", {"run_no": 1})
        r.check("s1 旧策略印成", s == 200 and rr["status"] == "printed")
        st = http(base, "GET", "/status")[1]
        r.check("s1 旧策略印成后活字仍锁 held=2", st["inventory"]["甲"]["held"] == 2,
                str(st["inventory"]))
    finally:
        stop_server(proc, log)

    proc, base, log = start_server(db1, "print_complete", pb, workdir / "s1-new.log")
    try:
        rep = http(base, "GET", "/admin/startup-reconcile")[1]["report"]
        r.check("s1 启动对账拆了 p1",
                len(rep["dismantled"]) == 1 and rep["dismantled"][0]["page_id"] == "p1"
                and rep["dismantled"][0]["reason"] == "print_complete_startup_dismantle"
                and rep["dismantled"][0]["distributed"] == {"甲": 2},
                json.dumps(rep, ensure_ascii=False))
        st = http(base, "GET", "/status")[1]
        p1 = next(p for p in st["pages"] if p["page_id"] == "p1")
        r.check("s1 重启后 held 归零、p1 待检且未锁",
                st["inventory"]["甲"]["held"] == 0
                and p1["status"] == "printed_out" and p1["locked"] is False)
        lb = {x["page_id"]: x for x in http(base, "GET", "/pages/lockable")[1]}
        r.check("s1 等字的 p2 现在可排",
                lb["p2"]["can_lock_now"] is True and lb["p2"]["shortages"] == {},
                json.dumps(lb.get("p2"), ensure_ascii=False))
        s, rr = http(base, "POST", "/pages/p2/lock")
        r.check("s1 p2 成功锁版（原事故卡点解除）", s == 200, str(rr))
        s, rr = http(base, "POST", "/pages/p1/inspection", {"run_no": 1, "ok": True})
        r.check("s1 p1 抽检通过结论提交", s == 200 and rr["status"] == "approved", str(rr))
        st = http(base, "GET", "/status")[1]
        r.check("s1 无二次归字：held 恰为 p2 所锁 甲1乙1",
                st["inventory"]["甲"]["held"] == 1 and st["inventory"]["乙"]["held"] == 1,
                str(st["inventory"]))
    finally:
        stop_server(proc, log)

    # ===== 场景 2：旧库 approved+locked 启动恢复 =====
    print("\n=== 场景2：旧库 approved+locked 启动恢复，保留结论 ===", flush=True)
    db2 = fresh_db(workdir, "live2.db")
    seed_approved_leak(db2)
    proc, base, log = start_server(db2, "print_complete", pb + 1, workdir / "s2.log")
    try:
        rep = http(base, "GET", "/admin/startup-reconcile")[1]["report"]
        r.check("s2 补还已通过抽检的 p1",
                rep["ok"] and len(rep["dismantled"]) == 1
                and rep["dismantled"][0]["reason"] == "approved_form_still_locked"
                and rep["dismantled"][0]["distributed"] == {"甲": 2},
                json.dumps(rep, ensure_ascii=False))
        runs = http(base, "GET", "/runs")[1]
        r.check("s2 原抽检结论保留 approved/ok",
                runs[0]["status"] == "approved" and runs[0]["result"] == "ok", str(runs))
        st = http(base, "GET", "/status")[1]
        r.check("s2 活字归还 held=0", st["inventory"]["甲"]["held"] == 0)
        http(base, "POST", "/pages", {"page_id": "p2", "body": "甲甲"})
        lb = {x["page_id"]: x for x in http(base, "GET", "/pages/lockable")[1]}
        r.check("s2 p2 可排", lb["p2"]["can_lock_now"] is True)
        r.check("s2 p2 锁版成功", http(base, "POST", "/pages/p2/lock")[0] == 200)
        rep2 = http(base, "POST", "/admin/reconcile")[1]
        r.check("s2 重试对账幂等（无重复归字）",
                rep2["dismantled"] == [] and rep2["failed"] == [])
        ev = http(base, "GET", "/events?limit=500")[1]
        n = sum(1 for e in ev if e["kind"] == "reconcile_return" and e["page_id"] == "p1")
        r.check("s2 reconcile_return 流水仅 1 条", n == 1, f"count={n}")
    finally:
        stop_server(proc, log)

    # ===== 场景 3：归字失败 -> 原状 -> 修复 -> 重试一次 =====
    print("\n=== 场景3：归字失败后的重试 ===", flush=True)
    db3 = fresh_db(workdir, "live3.db")
    proc, base, log = start_server(db3, "inspection_pass", pb + 2, workdir / "s3-old.log")
    try:
        http(base, "POST", "/sorts", {"sorts": {"甲": 2}})
        http(base, "POST", "/pages", {"page_id": "p1", "body": "甲甲"})
        http(base, "POST", "/pages/p1/lock")
        http(base, "POST", "/pages/p1/printed", {"run_no": 1})
    finally:
        stop_server(proc, log)

    set_held(db3, 1)  # 人为不一致：退 2 枚会违反 held>=0
    proc, base, log = start_server(db3, "print_complete", pb + 2, workdir / "s3-new.log")
    try:
        startup = http(base, "GET", "/admin/startup-reconcile")[1]["report"]
        r.check("s3 启动对账捕获失败",
                len(startup["failed"]) == 1 and startup["failed"][0]["page_id"] == "p1",
                json.dumps(startup["failed"], ensure_ascii=False))
        rep = http(base, "POST", "/admin/reconcile")[1]
        r.check("s3 手动重试仍失败且报告 failed",
                rep["ok"] is False and len(rep["failed"]) == 1)
        st = http(base, "GET", "/status")[1]
        r.check("s3 失败后原状保留（held=1、版仍锁）",
                st["inventory"]["甲"]["held"] == 1
                and next(p for p in st["pages"] if p["page_id"] == "p1")["locked"] is True)
        set_held(db3, 2)
        rep = http(base, "POST", "/admin/reconcile")[1]
        r.check("s3 修复后重试成功归字",
                rep["ok"] and [d["page_id"] for d in rep["dismantled"]] == ["p1"]
                and rep["dismantled"][0]["distributed"] == {"甲": 2},
                json.dumps(rep, ensure_ascii=False))
        st = http(base, "GET", "/status")[1]
        r.check("s3 库存正确归还 held=0、版已拆",
                st["inventory"]["甲"]["held"] == 0
                and next(p for p in st["pages"] if p["page_id"] == "p1")["locked"] is False)
        rep = http(base, "POST", "/admin/reconcile")[1]
        r.check("s3 再次重试空转，不二次归字",
                rep["dismantled"] == [] and rep["failed"] == [])
        ev = http(base, "GET", "/events?limit=500")[1]
        n = sum(1 for e in ev if e["kind"] == "reconcile_return" and e["page_id"] == "p1")
        r.check("s3 成功归字流水仅 1 条（重试只归一次）", n == 1, f"count={n}")
    finally:
        stop_server(proc, log)

    # ===== 场景 4：反向切换 + 退样留版跨策略沿用 =====
    print("\n=== 场景4：双向切换（反向）与退样留版跨策略沿用 ===", flush=True)
    db4 = fresh_db(workdir, "live4.db")
    proc, base, log = start_server(db4, "print_complete", pb + 3, workdir / "s4-a.log")
    try:
        http(base, "POST", "/sorts", {"sorts": {"甲": 3}})
        http(base, "POST", "/pages", {"page_id": "x", "body": "甲甲"})
        http(base, "POST", "/pages", {"page_id": "d", "body": "甲"})
        r.check("s4-a x 锁版", http(base, "POST", "/pages/x/lock")[0] == 200)
        r.check("s4-a x 印成", http(base, "POST", "/pages/x/printed", {"run_no": 1})[0] == 200)
        r.check("s4-a print_complete 印成即归字 held=0",
                http(base, "GET", "/status")[1]["inventory"]["甲"]["held"] == 0)
        r.check("s4-a x 抽检通过",
                http(base, "POST", "/pages/x/inspection", {"run_no": 1, "ok": True})[0] == 200)
    finally:
        stop_server(proc, log)

    proc, base, log = start_server(db4, "inspection_pass", pb + 3, workdir / "s4-b.log")
    try:
        rep = http(base, "GET", "/admin/startup-reconcile")[1]["report"]
        r.check("s4-b 切回 inspection_pass 启动对账无拆版", rep["dismantled"] == [])
        r.check("s4-b d 锁版", http(base, "POST", "/pages/d/lock")[0] == 200)
        r.check("s4-b d 印成", http(base, "POST", "/pages/d/printed", {"run_no": 1})[0] == 200)
        st = http(base, "GET", "/status")[1]
        r.check("s4-b inspection_pass 印成后版仍锁 held=1",
                st["inventory"]["甲"]["held"] == 1
                and next(p for p in st["pages"] if p["page_id"] == "d")["locked"] is True)
        r.check("s4-b d 退样",
                http(base, "POST", "/pages/d/inspection",
                     {"run_no": 1, "ok": False, "reason": "错字"})[0] == 200)
        st = http(base, "GET", "/status")[1]
        r.check("s4-b 退样后原版保留 held=1、状态 rejected",
                st["inventory"]["甲"]["held"] == 1
                and next(p for p in st["pages"] if p["page_id"] == "d")["status"] == "rejected")
    finally:
        stop_server(proc, log)

    proc, base, log = start_server(db4, "print_complete", pb + 3, workdir / "s4-c.log")
    try:
        rep = http(base, "GET", "/admin/startup-reconcile")[1]["report"]
        kept = {k["page_id"]: k["reason"] for k in rep["kept"]}
        r.check("s4-c 再切 print_complete：退样留版不被拆",
                rep["dismantled"] == [] and kept.get("d") == "rejected_form_retained",
                json.dumps(rep, ensure_ascii=False))
        ready = next(x for x in http(base, "GET", "/reprints")[1] if x["page_id"] == "d")
        r.check("s4-c /reprints 判断有版可直接开印",
                ready["form_intact"] is True and ready["can_start"] is True
                and ready["mode"] == "reuse_existing_form")
        rr = http(base, "POST", "/pages/d/reprint")[1]
        held_now = http(base, "GET", "/status")[1]["inventory"]["甲"]["held"]
        r.check("s4-c 重印沿用原版、开第 2 印次、不领新字",
                rr["mode"] == "reuse_existing_form" and rr["run_no"] == 2 and held_now == 1,
                str(rr))
        r.check("s4-c 第2印次印成",
                http(base, "POST", "/pages/d/printed", {"run_no": 2})[0] == 200)
        r.check("s4-c 新印次按 print_complete 印成归字 held=0",
                http(base, "GET", "/status")[1]["inventory"]["甲"]["held"] == 0)
        r.check("s4-c 第2印次抽检通过",
                http(base, "POST", "/pages/d/inspection", {"run_no": 2, "ok": True})[0] == 200)
    finally:
        stop_server(proc, log)

    rc = r.summary()
    if not keep and rc == 0:
        import shutil
        shutil.rmtree(workdir, ignore_errors=True)
    elif keep:
        print(f"工作目录已保留：{workdir}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
