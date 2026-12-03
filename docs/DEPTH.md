# 深度登记 · 新能源钣喷件急配召回引擎

- 领域：AI/ML - 搜索与推荐
- 规模：精简
- 核心机制：围绕新能源事故车定损钣喷件急配与厂端缺陷批次召回禁售联动场景，实现 VIN 车架解析与重复业务键冲突归因、BM25 原厂件号词法与车架适配召回、严格历史时间窗防穿越共现召回与掩码批不变推理、SQLite WAL 仓配库存乐观锁与双向互换件一致性核验、缺陷批次强拦截与替代链环检测/摘要缓存失效、RRF 分位数尺度不变融合叠加 IPS 曝光去偏，以及绑定上游版本快照的急配审计台账与原子导出。
- 使用者与场景：事故车定损配件调度员在录入碰撞定损单后，实时获取剔除缺陷召回批次、优先区域急配仓并附带替代件建议与版本追溯的急配清单。

## 功能模块

| 模块 | 使用者动作 | 入口 | 核心文件 | 测试 |
|---|---|---|---|---|
| M1 VIN 与定损损伤解析 | 校验 17 位 VIN、清洗脏行并对重复业务键冲突做确定性归因与导出 | `POST /api/v1/dispatch` | `src/auto_body_part_recall/vin_damage_parser/models.py` `src/auto_body_part_recall/vin_damage_parser/facade.py` | `tests/test_vin_damage_parser.py` |
| M2 原厂件号词法与适配召回 | 执行 BM25 件号/俗称倒排召回与车架平台部位匹配，安全处理零命中与空正样本 | `POST /api/v1/dispatch` | `src/auto_body_part_recall/oem_lexical_recall/models.py` `src/auto_body_part_recall/oem_lexical_recall/facade.py` | `tests/test_oem_lexical_recall.py` |
| M3 历史定损共现召回 | 严格在历史截断窗内拟合事故部位共现特征，并通过有效掩码保证单条与拼批一致 | `POST /api/v1/dispatch/batch` | `src/auto_body_part_recall/defect_cooccur_recall/models.py` `src/auto_body_part_recall/defect_cooccur_recall/facade.py` | `tests/test_defect_cooccur_recall.py` |
| M4 区域仓配库存同步 | 在 SQLite WAL 中持久化区域库存与停发状态，执行双向互换边核验与乐观锁更新 | `POST /api/v1/stock/sync` | `src/auto_body_part_recall/warehouse_stock_sync/models.py` `src/auto_body_part_recall/warehouse_stock_sync/facade.py` | `tests/test_warehouse_stock_sync.py` |
| M5 缺陷批次召回强拦截 | 发布并检索缺陷批次禁售表，拦截循环替代链并在上游版本或配置变动时失效缓存 | `POST /api/v1/recall-lots/publish` | `src/auto_body_part_recall/recall_lot_blocker/models.py` `src/auto_body_part_recall/recall_lot_blocker/facade.py` | `tests/test_recall_lot_blocker.py` |
| M6 三路融合与急配时效排序 | 对词法/适配/共现三路异构分数做 RRF 分位数校准、IPS 曝光去偏与急配时效排序 | `POST /api/v1/dispatch` | `src/auto_body_part_recall/urgency_rank_merger/models.py` `src/auto_body_part_recall/urgency_rank_merger/facade.py` | `tests/test_urgency_rank_merger.py` |
| M7 急配审计台账与原子导出 | 持久化仓配版本、黑名单摘要、阻断明细与冲突记录并支持原子 JSON 归档导出 | `POST /api/v1/audit/export` | `src/auto_body_part_recall/claim_fulfill_audit/models.py` `src/auto_body_part_recall/claim_fulfill_audit/facade.py` | `tests/test_claim_fulfill_audit.py` |
| M8 钣喷急配多级替代出单 | 断供件多级替代路径召回、规则版本快照不混用、逐节点平台/年款闸门、底漆补漆 vs 原漆调拨 ETA、双单交车时限 EDF 裁定与唯一补漆工位独占承诺及依据回执 | `POST /api/v1/paint/urgent-orders/issue` `POST /api/v1/paint/drill` | `src/auto_body_part_recall/paint_urgent_dispatch/{rules,resolver,allocator,facade,drill}.py` | `tests/test_paint_urgent_dispatch.py` |

## 陷阱登记

| TRAP | 现象 | 朴素实现会怎样 | 本项目处理 | 处理位置 | 测试 |
|---|---|---|---|---|---|
| TRAP-14 | 同一事故定损单中 `(claim_id, oem_part_no, panel_side)` 重复出现但损伤等级或漆面不同 | 后写静默覆盖或整张定损单直接报错丢弃 | 按定损员级别、更新时间、损伤等级、行号确定性仲裁，记录 `winning_reason` 与 `diff_fields` 并支持原子导出冲突表 | `src/auto_body_part_recall/vin_damage_parser/facade.py:106` | `tests/test_vin_damage_parser.py::TestVinDamageParser::test_trap14_duplicate_business_key_conflict_attributed_and_exported` |
| TRAP-43 | 非新能源无关查询零命中或离线评估桶内全部样本无正例 | 计算 Precision/Recall/PR-AUC/F1 除零抛出 `ZeroDivisionError` 或给出虚假高分 | 返回 `NO_CANDIDATE_HIT` / `EMPTY_QUERY` / `EMPTY_POSITIVE_SET` 显式状态码、空集计数与安全 PR-AUC/宏微 F1 | `src/auto_body_part_recall/oem_lexical_recall/facade.py:217` | `tests/test_oem_lexical_recall.py::TestOemLexicalRecall::test_trap43_evaluator_handles_all_negative_bucket_without_zero_division` |
| TRAP-42 | 共现召回矩阵混入 `cutoff_utc` 之后的未来结案定损单 | 全量统计 IDF 与共现频次导致未来信息穿越到历史评估与线上特征 | `fit_historical_snapshot` 在统计前严格过滤 `settled_utc >= cutoff_utc`，注入未来记录绝不改变历史特征与得分 | `src/auto_body_part_recall/defect_cooccur_recall/facade.py:72` | `tests/test_defect_cooccur_recall.py::TestDefectCooccurRecall::test_trap42_mutating_future_records_does_not_alter_historical_features_or_scores` |
| TRAP-53 | 短定损单与长定损单拼批补零推理时共现得分与单条推理不一致 | 补零位置参与分母归一化或跨样本统计污染导致拼批结果漂移 | `score_batch` 补齐 `PAD_TOKEN` 后在每层严格按 `valid_mask == 1` 聚合，`batch=1` 与 `batch=8` 误差 `<1e-6` | `src/auto_body_part_recall/defect_cooccur_recall/facade.py:121` | `tests/test_defect_cooccur_recall.py::TestDefectCooccurRecall::test_trap53_batch1_equals_mixed_length_batch8_inference` |
| TRAP-21 | 互换件或套件伴随映射仅录入 `A->B` 而缺失反向边 `B->A` | 单向查询漏报反向可替代件，急配替代链路静默失效 | `audit_bidirectional_links` 扫描全库输出 `MissingReverseEdge` 缺边清单并提供一键回补修复 | `src/auto_body_part_recall/warehouse_stock_sync/facade.py:276` | `tests/test_warehouse_stock_sync.py::TestWarehouseStockSync::test_trap21_asymmetric_one_way_interchange_link_detected_and_repaired` |
| TRAP-26 | 多个区域仓同步终端并发上报库存，陈旧版本请求后到 | 无条件覆盖最新库存或解除已下发的停发状态 | 事务内强校验快照级与行级 `expected_version`，旧版本抛出 `StaleStockRevisionError`（HTTP `409`）回滚拒绝 | `src/auto_body_part_recall/warehouse_stock_sync/facade.py:98` | `tests/test_warehouse_stock_sync.py::TestWarehouseStockSync::test_trap26_optimistic_lock_advances_version_and_rejects_stale_commit` |
| TRAP-54 | 发布循环替代链或更新缺陷批次/配置/库存版本后仍复用旧拦截缓存 | 替代解析陷入死循环或线上继续放行已宣布召回的缺陷件批次 | `verify_replacement_dag` 拦截循环替代（HTTP `422`）；缓存键绑定代码、配置哈希、黑名单摘要与库存版本，变动即自动失效重建 | `src/auto_body_part_recall/recall_lot_blocker/facade.py:27` | `tests/test_recall_lot_blocker.py::TestRecallLotBlocker::test_trap54_publishing_new_recall_lot_immediately_invalidates_stale_cache` |
| TRAP-50 | BM25、车架适配与历史共现原始量纲直接相加且忽略头部曝光位置偏置 | 数值范围大的通道垄断排序，历史靠后槽位的改良替代件长期被压制 | 采用尺度不变的 RRF + 分位数校准融合并叠加 IPS 逆倾向加权纠偏，单路放大 500 倍排序不变且尾部优质件排序提升 | `src/auto_body_part_recall/urgency_rank_merger/facade.py:24` | `tests/test_urgency_rank_merger.py::TestUrgencyRankMerger::test_trap50_positive_scale_multiplication_on_one_channel_preserves_exact_ranking_and_scores` |
| TRAP-61 | 厂端替代与双向互换规则并发更新后旧关系未失效，同一张单混用新旧边 | 旧规则边仍被遍历，或一次解析中部分边来自 v1、部分来自 v2，回执不可追溯 | 规则整表发布为不可变 `RuleSnapshot`（版本+SHA-256+邻接表）并在锁内原子替换 active；批次绑定唯一快照，边携带 `rule_version`，回执写 `rule_pin`；`expected_version` CAS 冲突 409；持旧快照的在途解析在发布后结果逐边不变 | `src/auto_body_part_recall/paint_urgent_dispatch/rules.py` `facade.py` | `tests/test_paint_urgent_dispatch.py::TestRuleVersionConcurrency::test_publish_swaps_active_graph_and_pinned_snapshot_never_mixes` |
| TRAP-62 | 多级替代路上某节点不适配车辆平台或年款，仅校验末端库存即放行 | 跨平台/跨年款件即使末端有货也被推荐，造成装不上或适配事故 | 路径枚举后对每个节点执行平台包含与年款集合/区间闸门，严格模式缺适配数据失败关闭；首个失败节点记 `blocking_node`，整条路径入 `rejected_paths` 并附末端批次库存证据 | `src/auto_body_part_recall/paint_urgent_dispatch/resolver.py:evaluate_order` | `tests/test_paint_urgent_dispatch.py::TestFitmentGates::test_platform_and_year_mismatch_paths_blocked_despite_stock` |
| TRAP-63 | 用"底漆件先到仓"代替"补漆后能交车"判断，忽略补漆工时可能反超调拨原漆 | 把到仓最早的底漆路线当最快，回执承诺晚于交车时限 | 统一工序时间轴计算 `ready_utc=max(到仓,工位可用)+补漆工时(+安装)`，原漆路线免补漆；按 `ready_utc` 与 deadline 余量裁决；反转场景（底漆 1h 到+10h 补漆 19:00 完工 vs 原漆 6h 调拨 14:00）正确改选调拨 | `src/auto_body_part_recall/paint_urgent_dispatch/resolver.py:_build_timeline` | `tests/test_paint_urgent_dispatch.py::TestTimingTradeoff::test_primer_arrives_first_but_long_paint_makes_transfer_faster` |
| TRAP-64 | 两张单同时提交争抢唯一补漆工位与同一有限批次，朴素实现各自选最优导致重复承诺/超卖 | 工位被许诺给两张单、qty=1 批次被分配两次，回执无法兑现 | 候选声明 WORKSTATION（整批独占）与 STOCK_LOT（qty 容量）资源；穷举满足资源约束的分配并按 EDF 字典序目标（出单数→最早时限单完工→跳数/ID）选优；生成工位承诺与库存分配台账及落选归因 | `src/auto_body_part_recall/paint_urgent_dispatch/allocator.py:adjudicate_batch` | `tests/test_paint_urgent_dispatch.py::TestWorkstationAndStockAdjudication::test_edf_awards_exclusive_booth_to_earlier_deadline_order` `test_single_lot_qty_one_is_allocated_to_earlier_deadline_order` |
| TRAP-65 | 回执推荐超时、命中召回或资源无承诺的路线 | 调度员据回执出单后无法兑现，急配承诺失效 | 仅过全部硬闸门且进入全局最优分配的候选才成为 `selected_route`；否则单状态 `UNFULFILLABLE`、批次 `PARTIAL/NO_FULFILLABLE`，回执保留全部拒绝码与中文依据 | `src/auto_body_part_recall/paint_urgent_dispatch/facade.py:_build_basis` | `tests/test_paint_urgent_dispatch.py::TestLotGatesAndUnfulfillableReceipt::test_recalled_and_halted_terminal_lots_are_never_selected` |

## 对账与不变量规则

- 缺陷批次零放行不变量：在 `strict_lot_blocking=true` 模式下，任何命中 `recall_blacklist` 的 `(oem_part_no, lot_code)` 绝不会出现在 `recommended_items` 中，且必在 `blocked_events` 留下公告号与缺陷说明。
- 时间窗单调防穿越不变量：在固定 `cutoff_utc` 下，增删任意 `settled_utc >= cutoff_utc` 的记录，历史共现 IDF 与单条召回得分保持逐位一致。
- 尺度与批大小不变性：单路召回分乘以任意正倍数融合排名与校准分不变；`batch=1` 与 `batch=8` 混长拼批得分误差 `<1e-6`。
- 原子导出与 WAL 持久化不变量：所有库存变更与审计回执写入 SQLite WAL，重启实例可完整重载；JSON 归档与冲突表经临时文件 `fsync` + `os.replace` 原子落盘并校验 SHA-256。
- M8 规则快照一致性不变量：任意一张单/一个批次的全部路径边必须且只能来自同一个 `RuleSnapshot` 版本；规则发布后 active 立即切换为新版本，旧快照仍可按版本复算，但新解析不再出现已删除的旧关系；并发发布的 CAS 旧版本被拒绝且不改 active。
- M8 兑现性不变量：进入回执 `selected_route` 的路线必须同时满足规则快照一致、路径每个节点平台/年款适配、末端批次数量>0 且非召回/停发、`ready_utc <= delivery_deadline_utc`，并且其工位独占与批次容量声明在本批分配台账中无冲突；任一不满足则该单为 `UNFULFILLABLE`，回执不得给出推荐路线。同一工位在一个批次的 `workstation_promises` 中至多出现一次。

## 已知不覆盖

- 当前版本聚焦纯后端配件召回与缺陷件阻断，不包含保险理赔影像识别、承运商实时 GPS 轨迹订阅及 Web 展示界面。
