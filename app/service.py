"""领域逻辑：活字库存、锁版、印次、抽检、拆版归字。

约定
----
* 只排同一字号：库存按「字」记枚数，不区分字号（调用方保证来稿同字号）。
* 空白不占字：建页时用 str.isspace 逐字剔除，只统计实义字符。
* 锁版一次领齐，重字按出现次数领：need 为每字出现次数，整页同时满足才锁。
* 写操作全程 BEGIN IMMEDIATE：两页并发争字时，库级写锁串行化，
  后到者在同一事务内复查余量，绝不会超领。
* 拆版归字时机二选一（app.state.return_policy）：
  - print_complete（默认）：报印成即拆版归字；
  - inspection_pass       ：等抽检通过再拆版，抽检不合格则版仍在。
* 切换时机/沿用旧库重启时由 reconcile_forms 启动对账收敛：
  已抽检通过却仍锁的版无条件补归字（保留原结论）；切到 print_complete 时
  印成待检的旧版启动即拆；印中版与退样留版保留。归字幂等，失败可重试且只归一次。
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from typing import Any

# 页状态
SET = "set"                      # 待排/在制（含已锁版待印）
PRINTED_OUT = "printed_out"      # 已印成，待抽检
INSPECTION_IN = "inspection_in"  # 抽检中（保留态，当前流程直接给结论，预留）
APPROVED = "approved"            # 抽检通过
REJECTED = "rejected"            # 退样

# 印次状态
R_PRINTING = "printing"
R_PRINTED = "printed"
R_INSPECTION = "inspection_in"
R_APPROVED = "approved"
R_REJECTED = "rejected"

RETURN_PRINT = "print_complete"
RETURN_INSPECT = "inspection_pass"


class DomainError(Exception):
    def __init__(self, status_code: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.extra = extra or {}


def count_needs(body: str) -> Counter[str]:
    """正文拆字：空白不占字，其余逐字计数（重字按出现次数）。"""
    return Counter(ch for ch in body if not ch.isspace())


def log_event(conn: sqlite3.Connection, kind: str, detail: dict[str, Any],
              page_id: str | None = None, run_id: int | None = None) -> None:
    conn.execute(
        "INSERT INTO events(kind, page_id, run_id, detail) VALUES (?,?,?,?)",
        (kind, page_id, run_id, json.dumps(detail, ensure_ascii=False)),
    )


# ---------- 基础资料 ----------

def upsert_sorts(conn: sqlite3.Connection, inventory: dict[str, int]) -> dict[str, int]:
    """登记/增补活字枚数。键不得为空白；只允许上调到不低于已锁存量。"""
    for ch, qty in inventory.items():
        if not ch or ch.isspace():
            raise DomainError(422, "blank_char", "空白不占字，不能作为活字登记")
        if qty < 0:
            raise DomainError(422, "negative_qty", f"字 {ch!r} 枚数不能为负")
    with conn:  # BEGIN IMMEDIATE 由 _tx 统一；这里事务保护 upsert
        conn.execute("BEGIN IMMEDIATE")
        for ch, qty in inventory.items():
            row = conn.execute("SELECT total, held FROM sorts WHERE char=?", (ch,)).fetchone()
            if row is None:
                conn.execute("INSERT INTO sorts(char,total,held) VALUES(?,?,0)", (ch, qty))
            else:
                if qty < row["held"]:
                    raise DomainError(
                        409, "below_held",
                        f"字 {ch!r} 已锁 {row['held']} 枚，总量不能调到 {qty}",
                    )
                conn.execute("UPDATE sorts SET total=? WHERE char=?", (qty, ch))
        log_event(conn, "sorts_upsert", {"inventory": inventory})
    return inventory


def register_page(conn: sqlite3.Connection, page_id: str, body: str) -> dict[str, Any]:
    needs = count_needs(body)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM pages WHERE page_id=?", (page_id,)).fetchone():
            raise DomainError(409, "page_exists", f"页 {page_id} 已存在")
        conn.execute(
            "INSERT INTO pages(page_id, body, status) VALUES(?,?,?)",
            (page_id, body, SET),
        )
        conn.executemany(
            "INSERT INTO page_sorts(page_id,char,need) VALUES(?,?,?)",
            [(page_id, ch, n) for ch, n in sorted(needs.items())],
        )
        log_event(conn, "page_registered",
                  {"body_len": len(body), "needs": dict(needs)}, page_id)
    return {"page_id": page_id, "needs": dict(needs), "blank_excluded": len(body) - sum(needs.values())}


# ---------- 余量与可排判断 ----------

def _free_sorts(conn: sqlite3.Connection) -> dict[str, dict[str, int]]:
    rows = conn.execute("SELECT char,total,held FROM sorts").fetchall()
    return {r["char"]: {"total": r["total"], "held": r["held"], "free": r["total"] - r["held"]}
            for r in rows}


def _page_needs(conn: sqlite3.Connection, page_id: str) -> dict[str, int]:
    rows = conn.execute("SELECT char,need FROM page_sorts WHERE page_id=?", (page_id,)).fetchall()
    return {r["char"]: r["need"] for r in rows}


def _shortages(needs: dict[str, int], free: dict[str, dict[str, int]]) -> dict[str, int]:
    """返回缺字表：字 -> 还差几枚（未登记的字视为库存 0）。"""
    out: dict[str, int] = {}
    for ch, need in needs.items():
        avail = free.get(ch, {}).get("free", 0)
        if avail < need:
            out[ch] = need - avail
    return out


def list_lockable(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """现在可排的页：状态为 set、尚未锁版、且活字余量一次领得齐。"""
    free = _free_sorts(conn)
    pages = conn.execute(
        "SELECT page_id FROM pages WHERE status=? ORDER BY page_id", (SET,)
    ).fetchall()
    result = []
    for p in pages:
        pid = p["page_id"]
        if conn.execute("SELECT 1 FROM lockups WHERE page_id=?", (pid,)).fetchone():
            continue  # 已锁版，不算“可排”
        needs = _page_needs(conn, pid)
        short = _shortages(needs, free)
        result.append({
            "page_id": pid,
            "can_lock_now": not short,
            "needs": needs,
            "shortages": short,
        })
    return result


# ---------- 锁版 / 重印 ----------

def _draw_sorts(conn: sqlite3.Connection, page_id: str, needs: dict[str, int]) -> None:
    """在已持有 IMMEDIATE 写锁的事务内领字；任一字不足整页不锁。"""
    shortages = _shortages(needs, _free_sorts(conn))
    if shortages:
        raise DomainError(409, "insufficient_sorts",
                          f"页 {page_id} 活字不足，不能锁版",
                          {"shortages": shortages})
    conn.execute("INSERT INTO lockups(page_id) VALUES(?)", (page_id,))
    conn.executemany(
        "INSERT INTO lockup_sorts(page_id,char,qty) VALUES(?,?,?)",
        [(page_id, ch, n) for ch, n in sorted(needs.items())],
    )
    for ch, n in needs.items():
        conn.execute("UPDATE sorts SET held=held+? WHERE char=?", (n, ch))


def _open_run(conn: sqlite3.Connection, page_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(run_no),0)+1 AS next_no FROM runs WHERE page_id=?", (page_id,)
    ).fetchone()
    run_no = row["next_no"]
    cur = conn.execute(
        "INSERT INTO runs(page_id,run_no,status) VALUES(?,?,?)",
        (page_id, run_no, R_PRINTING),
    )
    return int(cur.lastrowid)


def lock_page(conn: sqlite3.Connection, page_id: str) -> dict[str, Any]:
    """首次锁版：一次领齐活字并开第 1 印次。"""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        page = conn.execute("SELECT status FROM pages WHERE page_id=?", (page_id,)).fetchone()
        if page is None:
            raise DomainError(404, "page_not_found", f"页 {page_id} 不存在")
        if page["status"] != SET:
            raise DomainError(409, "page_not_set",
                              f"页 {page_id} 当前状态 {page['status']}，不能新锁版")
        if conn.execute("SELECT 1 FROM lockups WHERE page_id=?", (page_id,)).fetchone():
            raise DomainError(409, "already_locked", f"页 {page_id} 已锁版")
        needs = _page_needs(conn, page_id)
        _draw_sorts(conn, page_id, needs)
        run_id = _open_run(conn, page_id)
        log_event(conn, "locked", {"needs": needs, "run_id": run_id}, page_id, run_id)
    return _run_view(conn, run_id)


def request_reprint(conn: sqlite3.Connection, page_id: str) -> dict[str, Any]:
    """退样后请求重印：有版用原版；拆过则重新领字，缺字则等。"""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        page = conn.execute("SELECT * FROM pages WHERE page_id=?", (page_id,)).fetchone()
        if page is None:
            raise DomainError(404, "page_not_found", f"页 {page_id} 不存在")
        if page["status"] != REJECTED:
            raise DomainError(409, "not_rejected",
                              f"页 {page_id} 状态 {page['status']}，仅退样页可请印重印")
        has_lockup = conn.execute(
            "SELECT 1 FROM lockups WHERE page_id=?", (page_id,)
        ).fetchone() is not None

        if has_lockup:
            run_id = _open_run(conn, page_id)
            conn.execute("UPDATE pages SET status=?, reject_reason=NULL WHERE page_id=?",
                         (SET, page_id))
            log_event(conn, "reprint_reuse_form",
                      {"reason": "原版未拆，直接重印", "run_id": run_id}, page_id, run_id)
            return {"started": True, "mode": "reuse_existing_form", **_run_view(conn, run_id)}

        needs = _page_needs(conn, page_id)
        shortages = _shortages(needs, _free_sorts(conn))
        if shortages:
            log_event(conn, "reprint_waiting",
                      {"reason": "版已拆，重新领字但缺字", "shortages": shortages}, page_id)
            raise DomainError(409, "waiting_for_sorts",
                              f"页 {page_id} 版已拆，重新领字缺字，等待补字",
                              {"shortages": shortages, "started": False})
        _draw_sorts(conn, page_id, needs)
        run_id = _open_run(conn, page_id)
        conn.execute("UPDATE pages SET status=?, reject_reason=NULL WHERE page_id=?",
                     (SET, page_id))
        log_event(conn, "reprint_redraw",
                  {"reason": "版已拆，重新领字锁版", "needs": needs, "run_id": run_id},
                  page_id, run_id)
        return {"started": True, "mode": "redraw_sorts", **_run_view(conn, run_id)}


# ---------- 印成 / 抽检 ----------

def _get_run(conn: sqlite3.Connection, page_id: str, run_no: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM runs WHERE page_id=? AND run_no=?", (page_id, run_no)
    ).fetchone()
    if row is None:
        raise DomainError(404, "run_not_found",
                          f"页 {page_id} 第 {run_no} 印次不存在")
    return row


def _return_form_sorts(conn: sqlite3.Connection, page_id: str) -> dict[str, int]:
    """事务内拆版归字：按锁版明细逐字退回 held 并删版。

    幂等：版已拆（lockup_sorts 无明细）时返回 {}，不触碰 held；
    lockups 行无论有无明细都会删除。同一版的归字即使重试多次，
    库存也只变动一次（删版与退 held 在同一事务内）。调用方须已持有写事务。
    """
    rows = conn.execute(
        "SELECT char,qty FROM lockup_sorts WHERE page_id=?", (page_id,)
    ).fetchall()
    returned = {r["char"]: r["qty"] for r in rows}
    for r in rows:
        conn.execute("UPDATE sorts SET held=held-? WHERE char=?", (r["qty"], r["char"]))
    conn.execute("DELETE FROM lockup_sorts WHERE page_id=?", (page_id,))
    conn.execute("DELETE FROM lockups WHERE page_id=?", (page_id,))
    return returned


def _distribute_sorts(conn: sqlite3.Connection, page_id: str) -> dict[str, int]:
    """兼容旧调用名：拆版归字（实现见 _return_form_sorts，幂等）。"""
    return _return_form_sorts(conn, page_id)


# ---------- 切换归字时机 / 旧库对账恢复 ----------

# 对账拆版原因码（写入流水 detail.reason）
RC_APPROVED_LOCKED = "approved_form_still_locked"        # 抽检已通过，版却仍锁：旧流程漏归字
RC_PRINTED_SWITCH = "print_complete_startup_dismantle"   # 切到印成归字：印成待检旧版启动先拆
RC_KEEP_PRINTING = "printing_form_kept"                  # 印中的版（含重印沿用原版）保留
RC_KEEP_REJECTED = "rejected_form_retained"              # 退样已留的原版继续保留
RC_KEEP_AWAIT_INSPECT = "awaiting_inspection_form_kept"  # 抽检归字策略下，待检版留到通过再拆


def reconcile_forms(conn: sqlite3.Connection, return_policy: str, *,
                     trigger: str = "startup", page_id: str | None = None) -> dict[str, Any]:
    """启动/手动对账：把“按页状态就该归字、却仍锁着”的版一次结清。

    每个版一个独立 ``BEGIN IMMEDIATE`` 事务：拆版 + 库存 held 回退 + 流水
    同事务入账；单版失败只回滚该版并记入 ``failed``，库内原状保留，可原样
    重试。归字完全以 lockups/lockup_sorts 的实际存在为准，成功即删版，
    所以重复调用不会重复归字（重试只归一次）。

    收敛规则：
      * 页已 ``approved`` 而版仍在 —— 任何策略下抽检通过都应已归字，
        属切换/旧版遗留漏归，无条件补拆，runs/pages 的原抽检结论不动；
      * 页 ``printed_out``/``inspection_in``（印成待检）且当前策略为
        ``print_complete`` —— 启动时先拆，让等字的页先排；此后抽检结论
        照常提交，若退样则按“拆过就按库存重领”办理；
      * 同上状态但策略为 ``inspection_pass`` —— 留版，等抽检通过再拆；
      * 页 ``rejected`` 且版在 —— 退样时留下的原版，继续保留，重印直接沿用；
      * 页 ``set`` 且版在 —— 印中的版（首印或重印沿用原版），继续保留。
    """
    report: dict[str, Any] = {
        "policy": return_policy,
        "trigger": trigger,
        "dismantled": [],
        "kept": [],
        "failed": [],
    }
    if page_id is None:
        rows = conn.execute("SELECT page_id FROM lockups ORDER BY page_id").fetchall()
    else:
        rows = conn.execute(
            "SELECT page_id FROM lockups WHERE page_id=? ORDER BY page_id", (page_id,)
        ).fetchall()

    for row in rows:
        pid = row["page_id"]
        try:
            item = _reconcile_one_form(conn, pid, return_policy, trigger)
        except Exception as exc:  # 单版失败不拖垮整批；该版事务已回滚，原状保留
            report["failed"].append({
                "page_id": pid,
                "code": getattr(exc, "code", None) or type(exc).__name__,
                "error": str(exc),
            })
            continue
        bucket = "dismantled" if item["action"] == "dismantled" else "kept"
        report[bucket].append(item)

    # 对账本身也留一条流水（autocommit 连接下裸 INSERT 即单语句提交）
    log_event(conn, "reconcile_run", {
        "trigger": trigger,
        "policy": return_policy,
        "dismantled": [x["page_id"] for x in report["dismantled"]],
        "kept": [x["page_id"] for x in report["kept"]],
        "failed": report["failed"],
    })
    report["ok"] = not report["failed"]
    return report


def _reconcile_one_form(conn: sqlite3.Connection, page_id: str,
                        return_policy: str, trigger: str) -> dict[str, Any]:
    """单版对账事务；返回该版处理结果。失败时由调用方捕获，事务回滚。"""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute(
            "SELECT 1 FROM lockups WHERE page_id=?", (page_id,)
        ).fetchone():
            return {"page_id": page_id, "action": "skipped", "reason": "already_dismantled"}

        page = conn.execute(
            "SELECT status FROM pages WHERE page_id=?", (page_id,)
        ).fetchone()
        status = page["status"] if page is not None else None

        if status == APPROVED:
            reason = RC_APPROVED_LOCKED
        elif status in (PRINTED_OUT, INSPECTION_IN) and return_policy == RETURN_PRINT:
            reason = RC_PRINTED_SWITCH
        elif status == REJECTED:
            return {"page_id": page_id, "action": "kept", "status": status,
                    "reason": RC_KEEP_REJECTED}
        elif status == SET:
            return {"page_id": page_id, "action": "kept", "status": status,
                    "reason": RC_KEEP_PRINTING}
        elif status in (PRINTED_OUT, INSPECTION_IN):
            return {"page_id": page_id, "action": "kept", "status": status,
                    "reason": RC_KEEP_AWAIT_INSPECT}
        else:
            return {"page_id": page_id, "action": "kept", "status": status,
                    "reason": f"unknown_status_{status}"}

        returned = _return_form_sorts(conn, page_id)
        log_event(conn, "reconcile_return", {
            "reason": reason,
            "trigger": trigger,
            "policy": return_policy,
            "status_before": status,
            "distributed": returned,
        }, page_id)
        return {"page_id": page_id, "action": "dismantled", "status": status,
                "reason": reason, "distributed": returned}


def report_printed(conn: sqlite3.Connection, page_id: str, run_no: int,
                   return_policy: str) -> dict[str, Any]:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        run = _get_run(conn, page_id, run_no)
        if run["status"] != R_PRINTING:
            # 旧回报：不动当前版、不再次归字
            raise DomainError(409, "run_not_open",
                              f"印次 {run_no} 状态为 {run['status']}，拒收印成回报",
                              {"current_status": run["status"]})
        conn.execute(
            "UPDATE runs SET status=?, printed_at=datetime('now') WHERE run_id=?",
            (R_PRINTED, run["run_id"]),
        )
        conn.execute("UPDATE pages SET status=? WHERE page_id=?", (PRINTED_OUT, page_id))
        detail: dict[str, Any] = {"run_no": run_no}
        if return_policy == RETURN_PRINT:
            returned = _return_form_sorts(conn, page_id)
            detail["distributed"] = returned or None
            detail["policy"] = RETURN_PRINT
            detail["return_note"] = "print_complete_policy"
        else:
            detail["distributed"] = None
            detail["policy"] = RETURN_INSPECT
            detail["return_note"] = "wait_for_inspection_pass"
        log_event(conn, "printed", detail, page_id, run["run_id"])
    return _run_view(conn, run["run_id"])


def report_inspection(conn: sqlite3.Connection, page_id: str, run_no: int,
                      ok: bool, reason: str | None, return_policy: str) -> dict[str, Any]:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        run = _get_run(conn, page_id, run_no)
        if run["status"] != R_PRINTED:
            raise DomainError(409, "run_not_awaiting_inspection",
                              f"印次 {run_no} 状态为 {run['status']}，不能抽检",
                              {"current_status": run["status"]})
        if ok:
            conn.execute(
                "UPDATE runs SET status=?,result='ok',inspected_at=datetime('now') WHERE run_id=?",
                (R_APPROVED, run["run_id"]),
            )
            conn.execute("UPDATE pages SET status=? WHERE page_id=?", (APPROVED, page_id))
            detail: dict[str, Any] = {"run_no": run_no, "result": "ok",
                                      "policy": return_policy}
            # 归字以“版是否还在”为准，而不是只看当前策略字符串：
            # inspection_pass 常规在此时拆；若该印次是旧时机下印成、中途
            # 切换策略或旧库遗留导致版仍锁，抽检通过是终态，必须在本事务内
            # 一并拆版归字（结论 + 库存 + 流水同提交）。版已拆则幂等空归字，
            # 绝不会第二次归还。
            had_lockup = conn.execute(
                "SELECT 1 FROM lockups WHERE page_id=?", (page_id,)
            ).fetchone() is not None
            returned = _return_form_sorts(conn, page_id)
            detail["distributed"] = returned or None
            if had_lockup and return_policy == RETURN_INSPECT:
                detail["return_note"] = "inspection_pass_policy"
            elif had_lockup:
                detail["return_note"] = "legacy_or_switched_form_returned_at_approval"
            else:
                detail["return_note"] = "form_already_dismantled"
            log_event(conn, "inspection_approved", detail, page_id, run["run_id"])
        else:
            conn.execute(
                "UPDATE runs SET status=?,result='rejected',reject_reason=?,"
                "inspected_at=datetime('now') WHERE run_id=?",
                (R_REJECTED, reason, run["run_id"]),
            )
            conn.execute("UPDATE pages SET status=?,reject_reason=? WHERE page_id=?",
                         (REJECTED, reason, page_id))
            # 退样不拆版：版在就用原版重印；若此前印成时已拆，则重印时重新领字
            log_event(conn, "inspection_rejected",
                      {"run_no": run_no, "reason": reason,
                       "form_intact": conn.execute(
                           "SELECT 1 FROM lockups WHERE page_id=?", (page_id,)).fetchone() is not None},
                      page_id, run["run_id"])
    return _run_view(conn, run["run_id"])


# ---------- 查询 ----------

def _run_view(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    r = conn.execute("SELECT run_id,page_id,run_no,status,result,reject_reason,"
                     "created_at,printed_at,inspected_at FROM runs WHERE run_id=?",
                     (run_id,)).fetchone()
    return dict(r)


def reprint_readiness(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """待重印页能否开印。"""
    free = _free_sorts(conn)
    out = []
    for p in conn.execute("SELECT * FROM pages WHERE status=? ORDER BY page_id", (REJECTED,)):
        pid = p["page_id"]
        has_lockup = conn.execute(
            "SELECT 1 FROM lockups WHERE page_id=?", (pid,)).fetchone() is not None
        item: dict[str, Any] = {
            "page_id": pid,
            "reject_reason": p["reject_reason"],
            "form_intact": has_lockup,
        }
        if has_lockup:
            item.update(can_start=True, mode="reuse_existing_form", shortages={})
        else:
            short = _shortages(_page_needs(conn, pid), free)
            item.update(can_start=not short, mode="redraw_sorts", shortages=short)
        out.append(item)
    return out


def get_status(conn: sqlite3.Connection) -> dict[str, Any]:
    inventory = _free_sorts(conn)
    pages = []
    for p in conn.execute("SELECT * FROM pages ORDER BY page_id"):
        pid = p["page_id"]
        locked = conn.execute(
            "SELECT 1 FROM lockups WHERE page_id=?", (pid,)).fetchone() is not None
        pages.append({
            "page_id": pid,
            "status": p["status"],
            "reject_reason": p["reject_reason"],
            "locked": locked,
            "needs": _page_needs(conn, pid),
        })
    runs = [dict(r) for r in conn.execute(
        "SELECT run_id,page_id,run_no,status,result,reject_reason FROM runs ORDER BY run_id")]
    return {
        "inventory": inventory,
        "pages": pages,
        "lockable_pages": list_lockable(conn),
        "reprint_readiness": reprint_readiness(conn),
        "runs": runs,
    }


def list_runs(conn: sqlite3.Connection, page_id: str | None = None) -> list[dict[str, Any]]:
    if page_id:
        rows = conn.execute(
            "SELECT * FROM runs WHERE page_id=? ORDER BY run_no", (page_id,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM runs ORDER BY run_id").fetchall()
    return [dict(r) for r in rows]


def list_events(conn: sqlite3.Connection, limit: int = 100) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id,at,kind,page_id,run_id,detail FROM events ORDER BY id DESC LIMIT ?",
        (limit,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["detail"] = json.loads(d["detail"])
        except (TypeError, json.JSONDecodeError):
            pass
        out.append(d)
    return out


def reset_all(conn: sqlite3.Connection) -> None:
    """演示用清场：删尽库内数据（文件保留）。"""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for t in ("events", "runs", "lockup_sorts", "lockups", "page_sorts", "pages", "sorts"):
            conn.execute(f"DELETE FROM {t}")
        log_event(conn, "reset", {})
