# 版房活字排印调度（FastAPI + SQLite）

模拟活字版房的排印调度：版房活字数不足以同时排完整册，系统告诉印工
**哪些页现在能排**、退样后**待重印页能否开印**，并保证并发锁版绝不超领活字。

## 领域规则（对应题面）

| 题面要求 | 实现 |
| --- | --- |
| 只排同一字号 | 库存按「字」记枚数，不区分字号（调用方保证来稿同字号） |
| 空白不占字 | 建页时以 `str.isspace` 逐字剔除，仅统计实义字符，响应返回 `blank_excluded` |
| 锁版一次领齐，重字按出现次数领 | 整页 `need` 同时满足才锁，任一字不足整页不锁（`app/service.py::_draw_sorts`） |
| 两页并发也不能超领 | 写事务一律 `BEGIN IMMEDIATE`，SQLite 库级写锁串行化，后到者在同事务内复查余量 |
| 拆版归字时机二选一 | `RETURN_SORTS_ON`：`print_complete`（默认，印成即拆版归字）/ `inspection_pass`（抽检通过才拆版） |
| 退样有版用原版重印 | 重印先查 `lockups`：版在则 `reuse_existing_form`，不领新字 |
| 拆过就重新领字，缺字则等 | 版不在则按 `need` 重领；不足返回 409 `waiting_for_sorts` 并附缺字表，其他在版页照印 |
| 重印另开印次，回报带印次 | 每页 `run_no` 递增；印成/抽检都必须带 `run_no` |
| 旧回报不得动当前版或再次归字 | 印次状态机校验：非 `printing` 拒收印成、非 `printed` 拒收抽检，归字只随当前有效回报发生一次 |
| SQLite 保存锁版和印次，重启接着办 | 全部状态落盘；建表 `IF NOT EXISTS`，重启后接口照常工作 |

### 页/印次状态机

- 页：`set` →（报印成）`printed_out` →（抽检）`approved` 或 `rejected`；
  `rejected` 重印开印后回到 `set`。
- 印次：`printing` → `printed` → `approved` / `rejected`。重印是**新印次**，旧印次定格不变。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 即可在 Swagger UI 上逐项演示
```

SQLite 文件存于命名卷 `printshop-data`（容器内 `/data/printshop.db`）。
切换归字时机：改 `docker-compose.yml` 的 `RETURN_SORTS_ON` 后重启容器。

本地无 Docker 时：

```bash
pip install -r requirements.txt
PRINT_DB_PATH=./printshop.db uvicorn app.main:app --reload
```

## 接口

| 方法 路径 | 说明 |
| --- | --- |
| `POST /sorts` | 登记/增补各字活字枚数（不得调到低于已锁存量） |
| `POST /pages` | 登记页正文，逐字统计需字、剥离空白 |
| `GET /pages/lockable` | **现在可排的页**，附每页缺字表 |
| `POST /pages/{id}/lock` | 锁版：一次领齐并开第 1 印次 |
| `POST /pages/{id}/printed` | 报印成，body 带 `run_no` |
| `POST /pages/{id}/inspection` | 报抽检 `{run_no, ok, reason?}` |
| `GET /reprints` | **待重印页能否开印**（有版/缺字一目了然） |
| `POST /pages/{id}/reprint` | 请印重印，另开印次；缺字 409 等待 |
| `GET /status` | 总览：库存、页状态、可排页、重印就绪度、印次 |
| `GET /runs?page_id=` | 印次清单 |
| `GET /events` | 流水审计（锁版/领字/归字/抽检/重印） |
| `POST /admin/reset` | 演示清场 |

错误统一为 `{error, code, detail}`，业务冲突 HTTP 409、资料缺失 404、入参 422。

## 演示与自测

```bash
bash scripts/demo.sh           # 对运行中的服务跑完整剧本（争字→退样→缺字等待→重印→迟报拒收）
pytest                         # 10 个用例：含并发争字、两种归字策略、迟报、重启持久化
```

## 目录

```
app/main.py       FastAPI 路由与异常映射
app/service.py    领域逻辑（事务、领字/归字、状态机、查询）
app/database.py   SQLite 连接（autocommit + BEGIN IMMEDIATE）与建表
app/schemas.py    Pydantic 模型
tests/            pytest 全流程用例
scripts/demo.sh   /docs 之外的命令行端到端剧本
```
