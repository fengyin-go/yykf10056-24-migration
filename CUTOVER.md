# 新版数据库单位迁移与实收核对联（切换期业务链路）

部署新版数据库时，把存量**称重**与**亩产**记录迁移到带明确单位的标准记录
（标准单位：**公斤**；换算系数固定：1 斤/市斤 = 0.5 公斤，1 公斤 = 1 公斤），
兼容历史写法 `450斤` 与 `225公斤`。本目录之外的实现位于
`backend/app/cutover/`，前端控制台位于 `frontend/src/views/CutoverView.vue`
（导航「单位迁移核对」，路由 `/cutover`），新增通用模块「称重记录」`/weighing`。

## 1. 演练场景的稳定标识（首次启动幂等种子）

| 角色 | 原编号（身份锚点） | 车辆 | 地块 | 历史原值 | 单位 | 起点状态 |
| --- | --- | --- | --- | --- | --- | --- |
| 车 A | `OLD-SCALE-A-0450` | 车A | `FIEL-AREA-01`（6 亩） | `450` | **斤** | 旧页面已提交、旧端处理中 |
| 车 B | `NEW-W-B-225KG` | 车B | `FIEL-AREA-01` | `225` | **公斤** | 新页面已提交，台账 `STOR-B-225KG` 待确认 |
| 第三单 C | `OLD-SLIP-C-450-NU` | 车C | `FIEL-AREA-01`（待核实） | `450` | **无单位** | `单位待核`，续核凭据 `VERIFY-C-450-003` |
| 现有已入库车 | `STOR-HIST-D-1280` / `STOR-HIST-E-960` | 车D/车E | — | 1280 / 960 | 公斤 | 部署前已确认，迁移/回滚不得消失 |
| 存量亩产 | `CROP-LEGACY-3600JIN` | — | `FIEL-AREA-01` | `3600斤`（=1800公斤，6 亩→300 公斤/亩） | 斤 | 已确认历史记录 |

`450斤 × 0.5 = 225公斤` 与车 B 原生 `225公斤` **数值相同但车次身份不同**。
系统以 `(地块 + 车辆 + 原编号)` 组成的 `trip_key` 区分，绝不按换算值匹配。

## 2. 必须守住的业务规则（均有断言覆盖）

1. **原值留档、换算一次**：票单的 `raw_value/raw_unit/raw_text` 只写一次；
   换算快照（系数、公式、标准公斤）首次计算后复用。重复迁移/重复确认不会
   把已确认的 `225公斤` 再当 `斤` 换算一次（核对联行带 `conversion_reused`）。
2. **串单守卫**：仓储签收时，请求声称的 `ticket_no` 必须与台账关联原编号一致；
   用车 B 的 `225` 去签 A（或反向）返回 `{ok:false}` 且不写入，A 台账保持待确认。
   实收净重与核对联标准值不一致同样拒绝。
3. **无单位旧秤单不进正式亩产**：C 只生成「单位待核」联行与续核凭据，
   不生成 `weighing` 标准记录；`/api/cutover/yield/official` 把它列入
   `excluded_pending`。`verify` 支持 `dry-run`（`commit:false`）预览，
   必须带正确 token 且 `commit:true` 才落账。
4. **相近值不并单**：C 的无单位 `450` 与 A 的 `450斤` 数值相近，
   但原编号/车辆/来源不同，系统不为其补单位、不并入 A 单。
5. **新旧入口收敛同一台账**：旧仓储岗用 A 原编号申请入库
   `POST /api/legacy/storage/apply`、收获安排凭联对账
   `POST /api/cutover/harvest/reconcile`、原页面通用动作
   `POST /api/storage/{id}/actions {"action":"确认入库"}` 都收敛到
   同一 `storage` 台账行（按 `ticket_no/原编号/登记编号` 解析），重复调用幂等。
6. **确认结果回写**：仓储签收在一个 SQLite 事务内回写仓储台账、核对联行
   （`已签收`）、收获安排（`实际净重公斤/实收确认状态=仓储已签收（结果已回写）`、
   状态→已确认）、称重标准记录（→已确认）与车次档案；审计表 `co_audit` 可按
   原编号照查全过程。
7. **中断可恢复/可回滚**：迁移按项提交检查点并支持 `fault_after` 注入中断；
   `resume` 幂等补齐；`rollback` 用批次开始前的备份还原
   `weighing/storage/harvest/cropyield` 模块 JSON 与全部车次快照，
   作废当次核对联，已入库历史车与脚手架记录不受影响。
8. **回滚后重提 A**：`POST /api/legacy/tickets` 按原编号幂等接收，
   历史原值不被覆盖、不产生第二张 A 单；随后重新迁移→收获对账即可完成该车闭环。

## 3. HTTP 接口一览（前缀 `/api`）

切换域（新版）：

| 方法路径 | 作用 |
| --- | --- |
| `GET /cutover/status` | 迁移域总览（计数、最新批次/联、单位系数） |
| `GET /cutover/tickets?vehicle=&plot_id=&status=&unit_state=&keyword=` | 车次秤单列表 |
| `GET /cutover/tickets/{ticket_no}` | 车次详情（原值、换算快照、链路、事件） |
| `POST /cutover/migrate` | 执行迁移；body `{"fault_after":1}` 可在第 N 项后注入中断 |
| `GET /cutover/runs`、`GET /cutover/runs/{id}` | 迁移批次与检查点 |
| `POST /cutover/runs/{id}/resume` | 从检查点恢复完成（幂等） |
| `POST /cutover/runs/{id}/rollback` | 回滚到迁移前备份 |
| `GET /cutover/sheets`、`GET /cutover/sheets/latest`、`GET /cutover/sheets/{no}` | 核对联列表/最新/全文 JSON |
| `GET /cutover/sheets/{no}/print?format=text\|markdown` | 可打印核对联（含每行换算式与串单警示） |
| `POST /cutover/harvest/reconcile` | 收获安排凭联办理车次对账，body `{"ticket_no":"..."}` |
| `POST /cutover/storage/{storage_id}/confirm` | 仓储按台账 id 签收，body `{"ticket_no":声称原编号}`（身份守卫） |
| `POST /cutover/storage/confirm` | 按车次原编号签收 |
| `POST /cutover/tickets/{no}/legacy-recheck` | 用旧号复查（五项检查） |
| `GET /cutover/tickets/{no}/verify-credential` | 第三单续核凭据与单位预览 |
| `POST /cutover/tickets/{no}/verify` | 续核；`{"token","unit","commit":false}` 预览，`commit:true` 落账 |
| `POST /cutover/sync-legacy` | 把旧入口已确认台账幂等带入新版回写 |
| `GET /cutover/yield/official?plot_id=FIEL-AREA-01` | 正式亩产口径（仅已签收且单位明确车次，排除待核单） |
| `GET /cutover/audit?ticket_no=` | 审计留痕 |

旧入口（原页面/旧仓储端）：

| 方法路径 | 作用 |
| --- | --- |
| `POST /legacy/tickets` | 原页面提交/重新提交车次（按 `ticket_no` 幂等，保护原值） |
| `POST /legacy/storage/apply` | 旧仓储岗用 A 的原编号实际申请入库 |
| `POST /legacy/storage/{storage_id}/confirm` | 旧入口实收确认（同一套守卫与回写） |

通用资源接口原样可用：`GET/POST /api/weighing`、`POST /api/harvest/{id}/actions`
（动作 `实收对账`）、`POST /api/storage/{id}/actions`（动作 `确认入库`，
关联车次时自动走切换域链路）。所有动作回执遵循
`{ok, message, entry?}` 约定；业务拒绝为 HTTP 200 + `ok:false`，
资源不存在为 404。

## 4. 推荐操作时序（即验收剧本）

```bash
# 一键端到端核对（脚本自启三个临时库后端，87 条断言）
./verify/run.sh
# 或：python3 -I /workspace/verify/scenario_check.py
```

脚本相位：

- **A 回滚主线（含兼容别名 A16）**：种子状态核对 → `migrate(fault_after=1)` 中断（仅 A 入联）
  → `rollback` 恢复 → `POST /legacy/tickets` 按原号重提 A（幂等）
  → 全量 `migrate` 出联 → 再次 `migrate` 验证换算复用 →
  旧号申请入库 → 收获对账 → B 新版签收回写 → 三类串单/错重守卫 →
  A 正确签收 → 旧号复查 → 原页面通用动作 → C 凭据/dry-run →
  正式亩产 `450kg / 6亩 = 75.00 公斤/亩` → 最终可查性与核对联落盘。
- **B 恢复线**：`migrate(fault_after=2)` → `resume` 补齐 → 重复 resume 幂等
  → 回滚已完成批次并核对台账不丢。
- **C 纯旧页面线**：仅用 `/api/storage` 通用登记（登记编号=A 原编号、
  重量 `450斤`）与 `/api/storage/{id}/actions 确认入库`、
  `/api/harvest/{id}/actions 实收对账`，验证通用入口同样接入身份链路。

最近一次运行结果：**87/87 断言通过（exit 0）**，核对联样例落盘在
`verify/out/实收单位转换核对联.txt` 与 `.md`（服务端 `print` 接口生成）。

## 5. 本地启动

```bash
cd backend && ./run.sh                 # http://127.0.0.1:8000 （默认库 runtime/workbench.sqlite3）
cd frontend && npm run dev             # http://127.0.0.1:5173 ，/api 代理到 8000
```

首次启动会自动建表并幂等写入本文件第 1 节的场景数据；删除
`backend/runtime/workbench.sqlite3` 可回到全新种子。前端 `npm run build`
（含 `vue-tsc` 严格类型检查）已通过。

## 6. 实现结构

```text
backend/app/cutover/
├── units.py        # Decimal 精确单位解析/换算（斤=0.5kg 等），缺单位即拒绝
├── repository.py   # 共用 sqlite 文件的切换域表：co_tickets/co_sheets/co_runs/co_audit/co_backups
├── scenario.py     # 叙事场景幂等种子（A/B/C、D/E、收获/亩产/称重对象）
├── service.py      # 迁移/核对联/对账/签收守卫/回写/恢复回滚/续核/亩产口径/联文渲染
└── router.py       # /api/cutover、/api/legacy 两组路由
backend/app/services/weighing.py      # 新版称重通用模块（登记即算标准公斤并归并车次）
backend/app/services/storage.py       # 关联车次的「确认入库」改走统一守卫链路
backend/app/services/harvest.py       # 新增「实收对账」动作
frontend/src/views/CutoverView.vue    # 迁移控制台（批次/车次/核对联/亩产/续核/守卫演练）
frontend/src/api/cutover.ts           # 控制台接口封装
verify/scenario_check.py              # 三相位 87 条端到端断言（标准库，自启服务）
verify/run.sh                         # 一键运行
```
