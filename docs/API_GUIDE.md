# HTTP 与 CLI 接口手册

## 1. HTTP JSON API（默认容器端口 `8000`，宿主机映射 `18328`）

| 方法 | 路径 | 说明 | 常见错误码 |
|---|---|---|---|
| `GET` | `/healthz` | 探活并返回 WAL 模式、库存/黑名单版本与配置摘要 | — |
| `GET` | `/diagnostics` | 返回表行数、双向链接审计、黑名单缓存计数与历史窗口摘要 | — |
| `GET` | `/routes` | 列出全部已注册路由 | — |
| `GET` | `/api/v1/stock/links/audit` | 执行双向件号映射核验并返回缺边清单 | — |
| `GET` | `/api/v1/audit/receipts` | 查询最近调度回执（支持 `limit`、`claim_id` 或 `receipt_id`） | `404` |
| `POST` | `/api/v1/dispatch` | 单张事故车定损单多路召回、禁售阻断与急配排序 | `400` |
| `POST` | `/api/v1/dispatch/batch` | 批量定损单调度（保持单条与拼批得分一致） | `400` |
| `POST` | `/api/v1/stock/sync` | 提交区域仓库存更新（需提供 `expected_snapshot_version`） | `400` / `409` |
| `POST` | `/api/v1/recall-lots/publish` | 发布缺陷批次黑名单并触发缓存失效重建 | `400` / `422` |
| `POST` | `/api/v1/audit/export` | 原子导出调度审计 JSON 归档并返回 SHA-256 校验值 | `400` |
| `POST` | `/api/v1/paint/urgent-orders/issue` | M8 钣喷急配多级替代出单：规则快照绑定、逐节点适配闸门、ETA 测算、双单时限/工位裁定，返回可兑现回执与依据 | `400` / `409` / `422` |
| `POST` | `/api/v1/paint/drill` | M8 运行四幕验收演练（双单裁定/规则并发/适配陷阱/时效反转）并原子导出报告 | — |
| `GET` | `/api/v1/substitution-rules/active` | M8 返回当前生效的厂端替代+双向互换规则快照（版本/摘要/边）与版本历史 | — |
| `POST` | `/api/v1/substitution-rules/publish` | M8 发布完整新规则表（立即替换 active、旧关系失效），支持 `expected_version` CAS | `400` / `409` / `422` |

### M8 出单请求体（`/api/v1/paint/urgent-orders/issue`）

自包含文档可直接使用仓库场景 `sample_data/paint_urgent_scenario.json`（含 `now_utc/options/parts/stock/blocked_lots/workstations/rules/orders`）。
只传 `{"orders": [...]}` 的薄批次会复用服务启动时播种的 M8 场景规则与参考数据。
响应顶层关键字段：`status`（`ISSUED/PARTIAL/NO_FULFILLABLE`）、`batch_id`、`rule_snapshot`
（`rule_snapshot_version/digest`）、`edf_deadline_order`、`workstation_promises[]`（每工位至多一条）、
`stock_allocations[]`、`adjudication_log[]`、`receipts[]`（每单 `selected_route`、
`workstation_assignment`、`stock_allocation`、`decision_basis[]`、`candidate_routes[]`、
`rejected_routes[]`、`rejected_paths[]`、`rule_pin`）。

## 2. CLI 子命令（`python3 -m auto_body_part_recall.main_cli`）

- `serve [--host HOST] [--port PORT]`：启动多线程 JSON HTTP 服务。
- `dispatch [--claim-file PATH | --vin ... --oem ...]`：对单张定损单执行召回与禁售拦截。
- `batch-dispatch --input-file PATH [--top-k K]`：批量运行定损单列表。
- `sync-stock --expected-version N --updates-file PATH`：带乐观锁提交仓配库存增量。
- `publish-recall --blacklist-file PATH [--replace-all]`：发布厂端缺陷批次禁售表。
- `drill-dirty`：一键演练重复键冲突、空命中、单向边检测修复、陈旧锁拒绝与循环替代拦截。
- `paint-issue --input-file PATH [--export]`：M8 对钣喷急配场景文档执行多级替代召回与双单时限/工位裁定，输出可兑现回执；`--export` 原子归档到 `runtime/exports/paint_urgent_issue_receipt.json`。
- `paint-drill`：M8 四幕验收演练（双单 EDF+工位独占、规则并发更新不混用、平台/年款逐节点闸门、底漆/调拨时效反转），输出 14 项自检与完整回执，并导出 `paint_urgent_drill.json` 与 `paint_urgent_headline_receipt.json`。
- `paint-publish-rules --rules-file PATH [--expected-version N]`：M8 发布厂端替代/双向互换规则完整快照（CAS 旧版本返回 409、厂端环返回 422）。
- `audit-trail [--limit N] [--claim-id ID] [--export-archive]`：查看诊断与历史回执并可选导出归档。
