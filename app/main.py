"""FastAPI 入口。

环境变量
--------
PRINT_DB_PATH       SQLite 文件路径，默认 /data/printshop.db（持久卷挂载点）
RETURN_SORTS_ON     拆版归字时机：
                    print_complete（默认）报印成即拆版归字；
                    inspection_pass     等抽检通过再拆版归字。

启动时（lifespan）自动执行 service.reconcile_forms 对账：切换时机或沿用
旧库重启后，把“已抽检通过仍锁着”的活字补还（保留原结论），并按新策略
收敛印成待检的旧版；印中版与退样留版保留。归字失败可用
POST /admin/reconcile 重试（每版独立事务、幂等只归一次）。
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from . import service
from .database import connect, init_db
from .schemas import InspectionIn, PageIn, PrintedIn, SortsIn
from .service import DomainError

DB_PATH = os.environ.get("PRINT_DB_PATH", "/data/printshop.db")
RETURN_POLICY = os.environ.get("RETURN_SORTS_ON", service.RETURN_PRINT)
if RETURN_POLICY not in (service.RETURN_PRINT, service.RETURN_INSPECT):
    RETURN_POLICY = service.RETURN_PRINT


def current_return_policy() -> str:
    """每次启动/请求读取环境变量并归一化，非法值回退默认 print_complete。"""
    policy = os.environ.get("RETURN_SORTS_ON", RETURN_POLICY)
    return policy if policy in (service.RETURN_PRINT, service.RETURN_INSPECT) else service.RETURN_PRINT


def get_db(request: Request):
    """每请求一个连接，响应结束即关；写事务由 service 层 BEGIN IMMEDIATE。"""
    conn = connect(request.app.state.db_path)
    try:
        yield conn
    finally:
        conn.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.db_path = os.environ.get("PRINT_DB_PATH", DB_PATH)
    app.state.return_policy = current_return_policy()
    conn = connect(app.state.db_path)
    try:
        init_db(conn)  # 建表 IF NOT EXISTS：重启后库内锁版、印次原样接着办
        # 切换归字时机 / 沿用旧库重启后的启动对账：
        # 补还“已抽检通过仍锁着”的活字、按新策略收敛印成待检旧版；
        # 每版独立事务，失败只回滚该版并在报告中留痕，不影响启动与其他版。
        try:
            report = service.reconcile_forms(
                conn, app.state.return_policy, trigger="startup"
            )
            app.state.startup_reconcile = report
            print(
                f"[printshop] startup reconcile policy={app.state.return_policy} "
                f"dismantled={len(report['dismantled'])} kept={len(report['kept'])} "
                f"failed={len(report['failed'])}",
                flush=True,
            )
            for item in report["dismantled"]:
                print(
                    f"[printshop] 启动拆版归字 page={item['page_id']} "
                    f"reason={item['reason']} distributed={item['distributed']}",
                    flush=True,
                )
            for item in report["failed"]:
                print(
                    f"[printshop] 启动对账失败 page={item['page_id']} "
                    f"code={item['code']} error={item['error']}；原状保留，"
                    f"可 POST /admin/reconcile 重试（归字幂等，只归一次）",
                    flush=True,
                )
        except Exception:  # 对账本身的意外错误不应阻止服务启动
            import traceback
            traceback.print_exc()
            app.state.startup_reconcile = None
    finally:
        conn.close()
    yield


def create_app() -> FastAPI:
    app = FastAPI(
        title="版房活字排印调度",
        version="1.0.0",
        description=(
            "模拟活字版房排印：锁版一次领齐活字、重字按出现次数领，"
            "并发不超领；印成抽检、退样重印（有版用原版、拆过重领、缺字则等）。\n\n"
            f"当前拆版归字时机：**{RETURN_POLICY}**（环境变量 RETURN_SORTS_ON 可切换）。\n\n"
            "切换时机并沿用旧库重启时，启动自动对账：已抽检通过仍锁的版补归字并保留结论；"
            "切到 print_complete 后印成待检的旧版启动先拆；印中版、退样留版保留。"
            "归字失败可 `POST /admin/reconcile` 重试，每版独立事务、幂等只归一次。"
        ),
        lifespan=lifespan,
    )

    @app.exception_handler(DomainError)
    async def domain_error_handler(_: Request, exc: DomainError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": str(exc), "code": exc.code, "detail": exc.extra or None},
        )

    @app.post("/sorts", tags=["资料"])
    def upsert_sorts(payload: SortsIn, conn=Depends(get_db)) -> dict[str, Any]:
        """登记/增补各字活字枚数（同名字按新枚数覆盖，但不得低于已锁存量）。"""
        service.upsert_sorts(conn, payload.sorts)
        return {"sorts": payload.sorts}

    @app.post("/pages", tags=["资料"])
    def register_page(payload: PageIn, conn=Depends(get_db)) -> dict[str, Any]:
        """登记一页正文：只排同一字号，空白不占字，逐字统计需用量。"""
        return service.register_page(conn, payload.page_id, payload.body)

    @app.get("/status", tags=["调度"])
    def status(conn=Depends(get_db)) -> dict[str, Any]:
        """总览：库存（总量/已锁/空余）、各页状态与需字、可排页、待重印页能否开印、印次。"""
        return service.get_status(conn)

    @app.get("/pages/lockable", tags=["调度"])
    def lockable(conn=Depends(get_db)) -> list[dict[str, Any]]:
        """列出现在可排的页（活字余量一次领得齐者），并附缺字表。"""
        return service.list_lockable(conn)

    @app.get("/reprints", tags=["调度"])
    def reprints(conn=Depends(get_db)) -> list[dict[str, Any]]:
        """待重印页能否开印：有版直接开；拆过则看重新领字是否缺字。"""
        return service.reprint_readiness(conn)

    @app.post("/pages/{page_id}/lock", tags=["排印"])
    def lock(page_id: str, conn=Depends(get_db)) -> dict[str, Any]:
        """锁版：一次领齐全页活字并开第 1 印次；两页并发争字时后到者不超领。"""
        return service.lock_page(conn, page_id)

    @app.post("/pages/{page_id}/printed", tags=["排印"])
    def printed(page_id: str, payload: PrintedIn, conn=Depends(get_db)) -> dict[str, Any]:
        """报印成（带印次）。默认策略此时拆版归字；旧印次回报拒收。"""
        return service.report_printed(conn, page_id, payload.run_no, app.state.return_policy)

    @app.post("/pages/{page_id}/inspection", tags=["排印"])
    def inspection(page_id: str, payload: InspectionIn, conn=Depends(get_db)) -> dict[str, Any]:
        """报抽检结论（带印次）。退样保留原版；inspection_pass 策略下通过时拆版归字。"""
        return service.report_inspection(
            conn, page_id, payload.run_no, payload.ok, payload.reason, app.state.return_policy
        )

    @app.post("/pages/{page_id}/reprint", tags=["排印"])
    def reprint(page_id: str, conn=Depends(get_db)) -> dict[str, Any]:
        """退样页请印重印，另开印次；有版用原版，拆过重新领字，缺字 409 等待。"""
        return service.request_reprint(conn, page_id)

    @app.get("/runs", tags=["查询"])
    def runs(page_id: str | None = None, conn=Depends(get_db)) -> list[dict[str, Any]]:
        """印次清单，可按页过滤。"""
        return service.list_runs(conn, page_id)

    @app.get("/events", tags=["查询"])
    def events(limit: int = 100, conn=Depends(get_db)) -> list[dict[str, Any]]:
        """流水事件（锁版、印成、归字、抽检、重印），用于核对旧回报未改动当前版。"""
        return service.list_events(conn, limit)

    @app.post("/admin/reset", tags=["管理"])
    def reset(conn=Depends(get_db)) -> dict[str, str]:
        """演示清场：清空全部业务数据（SQLite 文件保留）。"""
        service.reset_all(conn)
        return {"status": "reset"}

    @app.post("/admin/reconcile", tags=["管理"])
    def reconcile(page_id: str | None = None, conn=Depends(get_db)) -> dict[str, Any]:
        """归字对账 / 失败重试：按版的实际状态结清应归未归的活字。

        - 已抽检通过仍锁版：补拆归字，原抽检结论不变；
        - print_complete 下印成待检的旧版：启动时机已先拆，此处同样收敛；
        - 印中版、退样保留的原版：只记录 kept，绝不拆。
        每版独立事务，失败项在 ``failed`` 中返回且原状保留；重复调用幂等，
        已拆版不会第二次归字。可选 ``?page_id=p1`` 只对账单页。
        """
        return service.reconcile_forms(
            conn, app.state.return_policy, trigger="admin", page_id=page_id
        )

    @app.get("/admin/startup-reconcile", tags=["管理"])
    def startup_reconcile(request: Request) -> dict[str, Any]:
        """查看本次进程启动时的对账报告（无则返回 null 报告）。"""
        return {"report": getattr(request.app.state, "startup_reconcile", None)}

    return app


app = create_app()
