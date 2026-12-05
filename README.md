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
| 切换时机/旧库重启自动对账 | 启动即跑 `reconcile_forms`：已抽检通过仍锁的版**补归字且保留原结论**；切到 `print_complete` 时印成待检旧版**启动先拆**；印中版、退样留版不动（详见下节） |
| 归字幂等、失败可重试 | 归字以 `lockups` 实际存在为准，拆版即删版；`POST /admin/reconcile` 每版独立事务，失败回滚原状，重复调用不二次归字 |
| 退样有版用原版重印 | 重印先查 `lockups`：版在则 `reuse_existing_form`，不领新字 |
| 拆过就重新领字，缺字则等 | 版不在则按 `need` 重领；不足返回 409 `waiting_for_sorts` 并附缺字表，其他在版页照印 |
| 重印另开印次，回报带印次 | 每页 `run_no` 递增；印成/抽检都必须带 `run_no` |
| 旧回报不得动当前版或再次归字 | 印次状态机校验：非 `printing` 拒收印成、非 `printed` 拒收抽检，归字只随当前有效回报发生一次 |
| SQLite 保存锁版和印次，重启接着办 | 全部状态落盘；建表 `IF NOT EXISTS`，重启后接口照常工作 |

### 页/印次状态机

- 页：`set` →（报印成）`printed_out` →（抽检）`approved` 或 `rejected`；
  `rejected` 重印开印后回到 `set`。
- 印次：`printing` → `printed` → `approved` / `rejected`。重印是**新印次**，旧印次定格不变。

## 策略切换与旧库恢复（归字时机修复）

**事故原型**：旧策略 `inspection_pass` 下某页已印成（版仍锁、活字 `held` 未退），
把 `RETURN_SORTS_ON` 改成 `print_complete` 并沿用同一 SQLite 卷重启；该页后来抽检
通过时，旧代码只按“当前策略”决定是否归字——新策略是 `print_complete`，抽检分支
便跳过归字，于是版永远锁着、`held` 不回落，下一页凑不齐字锁不了版。

**修复原则：归字以“版是否还在”为事实，策略只决定常规触发点；启动对账把切换
途中和旧库遗留的状态收敛到正确终态。**

### 选用的拆版时机

切到 `print_complete` 后，对“**已印成且还在等抽检**”的旧版，本实现选用题面
允许的第一种时机：**启动时先拆**（`reason=print_complete_startup_dismantle`），
让等字的页立刻能排；该页后续抽检结论照常提交，若退样则按“版已拆 → 按库存
重新领字”办理（与 `print_complete` 新流程完全一致）。另一条兜底是：抽检通过
事务内只要发现版仍锁着，就把结论与归字在**同一事务**提交
（`return_note=legacy_or_switched_form_returned_at_approval`）。

### 启动对账规则（`reconcile_forms`，启动时自动执行）

| 页状态 | 版（lockup） | 当前策略 | 启动处理 |
| --- | --- | --- | --- |
| `approved`（抽检已通过） | 在 | 任意 | **无条件补拆归字**（`approved_form_still_locked`），`runs/pages` 原抽检结论不动 |
| `printed_out` / `inspection_in`（印成待检） | 在 | `print_complete` | **启动先拆**（`print_complete_startup_dismantle`） |
| `printed_out` / `inspection_in` | 在 | `inspection_pass` | 保留，等抽检通过再拆 |
| `rejected`（退样） | 在 | 任意 | **保留原版**（`rejected_form_retained`），重印走 `reuse_existing_form` |
| `set`（印中/重印开印） | 在 | 任意 | **保留**（`printing_form_kept`），在制页不受影响 |
| 任意 | 已不在 | 任意 | 跳过（已归字） |

每个版一个 `BEGIN IMMEDIATE` 事务：`lockup_sorts` 退 `held`、删 `lockups`/
`lockup_sorts`、写 `reconcile_return` 流水**同事务入账**；对账本身另写一条
`reconcile_run` 汇总流水。单版失败只回滚该版并进入报告 `failed`，其余版照常
处理；服务不因对账失败而启动失败。

### 失败重试与“只归一次”

- `POST /admin/reconcile`（可选 `?page_id=p1`）手动跑同一套对账，返回
  `{dismantled, kept, failed, ok}`；`GET /admin/startup-reconcile` 看本次启动报告。
- 归字函数幂等：成功即删版，重试时查不到 `lockup_sorts` 就不动 `held`；
  即使第一次归字因库存约束等失败而整体回滚，原状也保留，排除故障后重试只会
  把该版归一次（流水 `reconcile_return` 每页仅一条成功记录）。

### Docker Compose 双向切换实测步骤

```bash
docker compose up --build            # 默认 print_complete；打开 http://localhost:8000/docs
# 方向一：切到抽检归字再切回（compose 已支持宿主环境变量覆盖）
RETURN_SORTS_ON=inspection_pass docker compose up -d   # 重建容器、沿用 printshop-data 卷
bash scripts/demo.sh                 # 或在 /docs 逐项调用
RETURN_SORTS_ON=print_complete  docker compose up -d   # 切回；启动日志可见 startup reconcile
docker compose logs printshop | grep -E 'startup reconcile|启动拆版'
# 旧库恢复/重试：
curl -sS -X POST http://localhost:8000/admin/reconcile | python3 -m json.tool
curl -sS http://localhost:8000/admin/startup-reconcile | python3 -m json.tool
```

也可直接改 `docker-compose.yml` 里的 `RETURN_SORTS_ON` 后 `docker compose up -d`
（原 README 的方式仍然有效）。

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
| `GET /events` | 流水审计（锁版/领字/归字/抽检/重印/对账） |
| `POST /admin/reset` | 演示清场 |
| `POST /admin/reconcile[?page_id=]` | 归字对账与失败重试：补还应归未归的版，返回 dismantled/kept/failed 报告 |
| `GET /admin/startup-reconcile` | 查看本次进程启动的对账报告 |

错误统一为 `{error, code, detail}`，业务冲突 HTTP 409、资料缺失 404、入参 422。

## 演示与自测

```bash
bash scripts/demo.sh           # 对运行中的服务跑完整剧本（争字→退样→缺字等待→重印→迟报拒收）
pytest                         # 17 个用例：含并发争字、两种归字策略、迟报、重启持久化、
                               # 策略双向切换、旧库 approved 漏归恢复、归字失败重试幂等
```

`tests/test_policy_switch_recovery.py` 专门覆盖本次修复的 7 个场景；
`python scripts/verify_switch.py` 用真实 uvicorn 子进程（与 Dockerfile CMD 同款）
跑 4 个场景共 33 项断言：题面事故正向切换、旧库 approved 漏归恢复、归字失败
重试幂等、反向双向切换与退样留版沿用。

## 目录

```
app/main.py       FastAPI 路由与异常映射
app/service.py    领域逻辑（事务、领字/归字、状态机、查询）
app/database.py   SQLite 连接（autocommit + BEGIN IMMEDIATE）与建表
app/schemas.py    Pydantic 模型
tests/            pytest 全流程用例
scripts/demo.sh   /docs 之外的命令行端到端剧本
```
