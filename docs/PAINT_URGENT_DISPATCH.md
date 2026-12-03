# M8 · 钣喷急配多级替代出单与工位/时限裁定

> 对应需求：把**断供件的多级替代召回**接入钣喷急配出单，回执只给**能兑现**的推荐结果；
> 厂端替代与双向互换规则并发更新后旧关系立即失效、同一张单不混用新旧关系；
> 替代路上任一节点不适配车辆平台/年款时，末端有货也不放行；
> 本仓原漆件断供时，底漆件虽先到仓，但补漆总时长可能晚于调拨原漆件；
> 两张单同时提交时按交车时限裁定路径，同一补漆工位只能许给一张单，回执交代依据。

代码：`src/auto_body_part_recall/paint_urgent_dispatch/`
场景：`sample_data/paint_urgent_scenario.json`
测试：`tests/test_paint_urgent_dispatch.py`（24 个用例）

## 1. 领域对象与输入文档

出单入口接受一个 JSON 文档（CLI `paint-issue --input-file`、HTTP `POST /api/v1/paint/urgent-orders/issue`、
`PaintUrgentDispatchService.issue_document`）：

| 字段 | 含义 |
|---|---|
| `now_utc` | 批次时钟（同时提交单的默认 `submitted_utc`） |
| `options` | `max_hops`（默认 4）、`strict_fitment`（默认 true）、`default_paint_hours`（默认 4）、`workstation_exclusive_promise`（默认 true） |
| `parts[]` | 节点适配目录：`oem_part_no`、`platform_code`/`compatible_platforms`、`fitment_years` 或 `year_ranges`、`paint_group`、可选 `paint_required`/`paint_hours` |
| `stock[]` | 末端批次：`warehouse_id`、`oem_part_no`、`lot_code`、`available_qty`、`stock_status`(`ACTIVE/DEPLETED/HALTED`)、`lead_time_hours`（到本仓在途/调拨小时） |
| `blocked_lots[]` | 厂端缺陷批次黑名单 `(oem_part_no, lot_code)`，命中即 `LOT_RECALL_BLACKLIST` |
| `workstations[]` | 补漆工位：`workstation_id`、`warehouse_id`（所属钣喷厂/本仓）、`capacity`、`default_paint_hours`、`available_at_utc`、`exclusive_promise` |
| `rules[]` | 规则表（每次发布为一个**完整快照**）：`rule_type` 取 `FACTORY_SUBSTITUTION`（厂端有向替代）或 `INTERCHANGE`（双向互换，别名 `BIDIRECTIONAL_SWAP` 等）；字段 `source_part/target_part`、可选 `rule_id`、`bidirectional` |
| `orders[]` | 同时提交的急配单：`order_id`、`vin`（可选，用于推导平台/年款）、`platform_code`、`model_year`、`serving_warehouse_id`（本仓）、`demand_part_no`（断供原漆件）、`paint_code`（目标漆面）、`submitted_utc`、`delivery_deadline_utc`（交车时限，必填）、`qty`、可选 `paint_duration_hours`、`workstation_id` |

引擎长驻服务（HTTP 服务、`paint-drill`）在启动时把 `sample_data/paint_urgent_scenario.json`
的 `rules` 发布为注册表 v1，并以其 `parts/stock/workstations/blocked_lots/options` 作为
**薄批次请求**（只传 `orders`）的回退参考数据。

## 2. 规则版本快照与"不混用新旧关系"

- `SubstitutionRuleRegistry.publish(rules, expected_version=...)` 在锁内把整表归一化、
  校验厂端有向链无环（`RuleGraphCycleError` → HTTP 422）、展开双向边、计算 SHA-256 摘要，
  生成不可变 `RuleSnapshot(version, digest, published_utc, rules, directed_edges, adjacency)`
  并**原子替换 active**；旧快照保留在历史中可供带版本回执复核。
- 可选 `expected_version` 实现并发 CAS：版本不符抛 `RuleVersionConflictError`（HTTP 409），
  本次发布不落任何改动。
- 一次批处理在开始时取**一个**快照引用并下传解析器；路径上每条 `DirectedEdge` 都带
  `rule_version`，回执 `rule_pin = {rule_snapshot_version, rule_snapshot_digest, ...}`。
  即使发布在解析中途发生，在途批次仍完整使用旧快照；新请求立即使用新快照——
  旧关系对新解析立即失效，同一张单/同一批不会出现半截 v1 半截 v2 的边。
- 双向互换规则展开为 `FORWARD` 与 `REVERSE` 两条有向边；图中对称环由
  简单路径 DFS 的 visited 守卫终止，多级链最长 `max_hops`。

## 3. 多级路径召回与逐节点硬闸门

`MultiLevelPathResolver` 从 `demand_part_no` 出发枚举所有**简单路径**（含零跳需求件自身节点，
即本仓断供时的跨仓调拨），每条路径按顺序执行：

1. **目录存在**：任一节点不在 `parts` 目录 → `PART_CATALOG_MISSING`，路径进 `rejected_paths`。
2. **平台适配**：节点 `platform_codes` 必须包含订单 `platform_code`（支持 `*`/`ALL`/`EV-GENERIC` 通配）
   → 否则 `FITMENT_PLATFORM_MISMATCH`，记录 `blocking_node`。
3. **年款适配**：订单 `model_year` 必须落在节点 `fitment_years` 或 `year_ranges`；
   目录缺年款数据在严格模式下按 `FITMENT_DATA_MISSING` 失败关闭 → `FITMENT_YEAR_MISMATCH`。
   **只要路径上有一个节点不过闸，整条路径拒绝**；审计记录里仍附上末端批次库存证据，
   明确"末端有货也不放行"。
4. **末端批次闸门**：末端件的每个批次分别核验召回黑名单（`LOT_RECALL_BLACKLIST`）、
   仓停发（`LOT_WAREHOUSE_HALTED`）、零库存/DEPLETED（`LOT_ZERO_QTY`）。
5. **时效闸门**：按真实工序计算最早可交付时刻，晚于交车时限 → 候选保留在
   `rejected_routes` 并带 `DEADLINE_MISSED`（回执不把超时路线当作推荐）。

只有全部闸门通过的 `RouteCandidate` 才进入全局裁定。

## 4. 时效模型：先到仓 ≠ 先交付

对每条候选路线生成 `Timeline`：

```
part_arrival_utc = submitted_utc + lot.lead_time_hours            # 调拨/在途到本仓
paint_required   = 末端件为底漆/E-coat，或漆面组与订单 paint_code 不一致
paint_start_utc  = max(part_arrival_utc, workstation.available_at_utc)
paint_end_utc    = paint_start_utc + paint_hours                  # 补漆（工位占用区间）
ready_utc        = (paint_end_utc if 补漆 else part_arrival_utc) + installation_hours
slack_hours      = delivery_deadline_utc - ready_utc               # 正=有余量
```

补漆工时优先级：订单 `paint_duration_hours` > 件 `paint_hours` > 工位 `default_paint_hours`
> 全局 `options.default_paint_hours`。因此"底漆 1h 到仓 + 补漆 10h"完全可能晚于
"原漆件调拨 6h 直达"——`timing_inversion_drill` 用该数据证明引擎按 `ready_utc` 而非到仓先后选择。

## 5. 双单同刻的全局裁定与工位独占

`adjudicate_batch` 把每单的可行候选（含 `STOCK_LOT` 与 `WORKSTATION` 资源声明）组成分配问题：

- 资源约束：同一 `(warehouse, part, lot)` 的承诺件数之和 ≤ `available_qty`；
  `workstation_exclusive_promise=true` 时同一工位在整批中**最多许诺给一张单**
  （业务上唯一补漆工位的急配时段只放一个承诺）。
- 目标（确定性 EDF 字典序）：① 最大化出单数；② 订单按交车时限升序
  （`deadline, submitted, order_id`）排列，对最早时限单优先选 `total_offset_hours` 最小的路线，
  再依次裁定后续单；③ 跳数、`route_id` 做确定性平局裁决。
- 候选组合数 ≤ 200,000 时穷举最优；超大批退化为 EDF 贪心（逐单取首个资源可容候选），
  回执 `summary.search_mode` 标明模式与评估组合数。
- 裁定后为每个落选但单独可行的候选写 `selection_notes`：工位被谁占用
  （`WORKSTATION_EXCLUSIVE_PROMISE` + `competing_order_id`）、批次容量被谁消耗
  （`STOCK_LOT_QTY_CAPACITY`）或被本单更优路线取代；每单 `decision_basis` 用中文
  逐条交代 EDF 名次、断供证据、被拦截路径、选中路径与边的规则版本、末端批次、
  到仓/补漆/完工时刻与时限余量、资源竞争归因和"可兑现"结论。

批次状态：全部出单 `ISSUED`、部分 `PARTIAL`、全不可兑现 `NO_FULFILLABLE`；
不可兑现单仍返回完整候选/拒绝审计与依据，绝不输出无法兑现的推荐。

## 6.  canonical 场景的预期裁定（`paint_urgent_scenario.json`）

时钟 `2026-12-03T08:00Z`，本仓 `WH-SH-01`：需求件 `PS-FB-WHITE-01` 本地零库存
（`LOT-PS-LOCAL-OUT` DEPLETED）且另一本地批次 `LOT-PS-LOCAL-RC` 命中召回 `BUL-PS-0901`。

| 单 | 交车时限 | 关键候选时效 | 裁定 |
|---|---|---|---|
| `CLM-PS-A-001` | 15:00（7h） | 底漆互换路线：底漆 09:00 到仓 + 补漆 4h → **13:00 完工**；NJ 原漆调拨 lead 8h → 16:00 超时；R1 厂替 18:00、R1C 二级链 20:00 均超时；跨平台/年款路径被闸门拦截 | **A 获唯一工位 PT-BOOTH-01（09:00–13:00），走底漆+补漆，13:00 交付，余量 2h** |
| `CLM-PS-B-002` | 20:00（12h） | 底漆路线 13:00（与 A 争工位）；NJ 原漆批次 `LOT-PS-ORIG-NJ`（qty 1）调拨 8h → **16:00**；R1 18:00、R1C 20:00 | **B 走零跳调拨原漆件 NJ 批次，16:00 交付，余量 4h；工位独占给 EDF 优先的 A**；B 的底漆候选带 `WORKSTATION_EXCLUSIVE_PROMISE` 归因 |

演练四幕（`paint-drill` / `POST /api/v1/paint/drill`）的 14 项自检全部为真：
双单出单、工位恰好一个承诺、EDF 首单按时、回执依据完整；规则 v1→v2 并发更新后旧边消失、
新解析用 v2、持 v1 的在途解析不变且边版本全为 1、陈旧 CAS 被 409 拒绝；
平台/年款陷阱路径在末端有货（qty 10/2）时仍被拦且整单 `UNFULFILLABLE`；
时效反转幕选出更快的调拨原漆路线。

## 7. 接口与运行

```sh
# 一键验收演练（四幕 + 原子导出 JSON 回执到 runtime/exports/）
PYTHONPATH=src python3 -m auto_body_part_recall.main_cli --runtime-dir /tmp/abpr_m8 paint-drill

# 对场景文档出单并归档回执
PYTHONPATH=src python3 -m auto_body_part_recall.main_cli \
  --runtime-dir /tmp/abpr_m8 paint-issue \
  --input-file sample_data/paint_urgent_scenario.json --export

# HTTP
PYTHONPATH=src python3 -m auto_body_part_recall.main_cli serve --host 0.0.0.0 --port 8000
curl -X POST localhost:8000/api/v1/paint/urgent-orders/issue \
  -H 'Content-Type: application/json' --data @sample_data/paint_urgent_scenario.json
curl localhost:8000/api/v1/substitution-rules/active
curl -X POST localhost:8000/api/v1/substitution-rules/publish -d '{"rules":[...]}'
curl -X POST localhost:8000/api/v1/paint/drill
```

错误码：规则 CAS 冲突 `409 RULE_VERSION_CONFLICT`；厂端替代环 `422 SUBSTITUTION_RULE_GRAPH_CYCLE`；
请求体非法 `400 INVALID_REQUEST`。

## 8. 与既有 7 模块的关系

M8 是独立可测的数据驱动子包（仅依赖标准库与 `vin_damage_parser` 的 VIN 推导），
同时由 `AutoBodyPartRecallEngine` 持有长驻注册表与场景种子，复用同一 `runtime_dir`
的原子导出工具与 HTTP 网关/CLI 风格；M4 的双向互换语义、M5 的缺陷批次强阻断与
TRAP-54 版本失效思想在 M8 中以"规则快照 + 逐节点闸门 + 资源裁定"的方式在出单环节落地，
不改动 M1–M7 既有行为（全量 72 个测试保持通过）。
