# 技术规格说明（SPEC）

## 1. 业务目标与运行约束

- 角色：事故车定损配件调度员。
- 输入：新能源事故车 VIN、损伤钣喷件清单、区域仓配库存增量以及厂端缺陷批次召回禁售表。
- 输出：完成三路召回融合、缺陷批次强阻断、可用替代件兜底并绑定上游版本快照的结构化急配清单与审计回执。
- 运行环境：Python 3.11 纯标准库，无第三方 pip 依赖，兼容 Apple Silicon (`arm64`) 与 `amd64` 容器镜像。

## 2. 7 模块职责与依赖拓扑

1. `M1` (`vin_damage_parser`)：校验 17 位 VIN（排除 `I/O/Q`）并推导车架平台，清洗定损行，对 `(claim_id, oem_part_no, panel_side)` 冲突行执行确定性仲裁并输出可导出的冲突表。
2. `M2` (`oem_lexical_recall`)：构建原厂件号、俗称与漆面部位 BM25 倒排索引与车架适配通道；提供 `evaluate_recall_bucket` 处理空正样本与零命中查询，避免除零异常。
3. `M3` (`defect_cooccur_recall`)：严格使用 `[cutoff_utc - lookback_days, cutoff_utc)` 内的历史结案定损单拟合共现统计量，并通过有效掩码保证单条与混长拼批推理得分完全一致。
4. `M4` (`warehouse_stock_sync`)：以 SQLite WAL 持久化区域仓配库存批次、停发状态及 `INTERCHANGE`/`KIT_COMPANION` 双向关联边，支持版本号乐观锁更新与单向缺边扫描修复。
5. `M5` (`recall_lot_blocker`)：维护缺陷批次黑名单与替代件指向图，发布前校验 DAG 无环，并以 `code_version + config_hash + blacklist_version + blacklist_digest + stock_snapshot_version + strict_lot_blocking` 构造缓存失效键。
6. `M6` (`urgency_rank_merger`)：将词法 BM25、车架适配、历史共现三路异构分数统一转换为 RRF 与分位数校准分，按历史展示槽位施加 IPS 逆倾向加权纠偏，结合急配等级与区域仓时效输出最终排序。
7. `M7` (`claim_fulfill_audit`)：将每次调度结果连同库存快照版本、黑名单摘要、拦截明细与冲突记录写入 SQLite WAL，并支持原子临时文件替换导出 JSON 归档。
8. `M8` (`paint_urgent_dispatch`)：面向钣喷急配出单的断供件多级替代兑现引擎。维护厂端替代（有向）与双向互换（对称展开）规则的版本化不可变快照与 CAS 发布；在单一快照内枚举多级简单路径并对**每个节点**做平台/年款适配闸门与末端批次（库存/停发/召回）核验；按"在途到仓 + 底漆补漆工时"对"原漆件跨仓调拨"做诚实 ETA；对同刻提交的多张单以交车时限 EDF 字典序做资源感知最优分配，补漆工位整批独占许诺、批次库存按容量承诺，并在回执中给出选中路线、资源台账与逐条中文依据。详见 `docs/PAINT_URGENT_DISPATCH.md`。

## 3. 核心工程陷阱登记表（8 条）

| 编号 | 陷阱场景 | 落地模块 | 实现策略与验证方式 |
|---|---|---|---|
| `TRAP-14` | 重复业务键取值冲突 | M1 `vin_damage_parser` | 按定损员级别、更新时间、损伤等级、行号确定性裁决，记录 `winning_reason` 与 `diff_fields` 并支持原子导出冲突表 |
| `TRAP-43` | 极度失衡或空正样本除零崩溃 | M2 `oem_lexical_recall` | 空查询返回 `EMPTY_QUERY`，零命中返回 `NO_CANDIDATE_HIT`，全负样本桶返回 `EMPTY_POSITIVE_SET` 且 PR-AUC/宏微 F1 归零不抛异常 |
| `TRAP-42` | 历史特征统计未来数据穿越 | M3 `defect_cooccur_recall` | 拟合共现矩阵与 IDF 前严格过滤 `settled_utc >= cutoff_utc` 记录，注入未来定损单绝不改变历史特征与得分 |
| `TRAP-53` | 混长动态补零批推理与单条不一致 | M3 `defect_cooccur_recall` | `score_batch` 对变长损伤列表补齐 `PAD_TOKEN` 后严格按 `valid_mask == 1` 聚合与归一化，`batch=1` 与 `batch=8` 误差 `<1e-9` |
| `TRAP-21` | 双向引用不一致（单向缺边） | M4 `warehouse_stock_sync` | `audit_bidirectional_links` 全量核验 `A->B` 是否存在对应 `B->A`，输出 `MissingReverseEdge` 缺边清单并支持自动回补 |
| `TRAP-26` | 陈旧提交覆盖最新库存 | M4 `warehouse_stock_sync` | `commit_stock_delta` 校验快照及行级 `expected_version`，旧版本抛出 `StaleStockRevisionError`（HTTP `409`）拒绝写入 |
| `TRAP-54` | 替代链环依赖与陈旧缓存复用 | M5 `recall_lot_blocker` | `verify_replacement_dag` 拦截循环替代（HTTP `422`）；任一上游配置/库存/黑名单版本变动自动失效重建缓存 |
| `TRAP-50` | 异构分数直接相加与曝光位置偏置 | M6 `urgency_rank_merger` | 采用 RRF + 分位数秩融合保证任意正倍率缩放不变，并以 IPS 逆倾向权重提升尾部高质替代件召回排序 |
| `TRAP-61` | 规则并发更新后旧替代关系仍被复用，或一张单拼接 v1 边与 v2 边 | M8 `paint_urgent_dispatch/rules.py` `facade.py` | 规则整表发布为带版本+SHA-256 摘要的不可变快照并原子替换 active；批次开始绑定唯一快照，每条路径边携带 `rule_version`，回执记录 `rule_pin`；可选 `expected_version` CAS 冲突返回 409；陈旧快照发布后仍可独立复算且边版本全一致 |
| `TRAP-62` | 替代路径中段件跨平台/年款不适配，但末端仓库有货，朴素实现按末端库存放行 | M8 `paint_urgent_dispatch/resolver.py` | 路径逐节点执行平台与年款闸门（严格模式缺适配数据失败关闭），任一节点不过即整条路径进 `rejected_paths` 并记录 `blocking_node` 与末端库存证据；演练中 qty=10/2 的陷阱末端仍被拒 |
| `TRAP-63` | 底漆件先到仓就被判定更快，忽略补漆工时；原漆调拨在途更长却无需补漆 | M8 `paint_urgent_dispatch/resolver.py` | 统一时间轴 `到仓=提交+lead_time`、`完工=max(到仓,工位可用)+paint_hours`（原漆免补漆）再加安装工时，按 `ready_utc` 与时限余量比较；时效反转场景（底漆 1h 到+10h 补漆 vs 原漆 6h 调拨）正确改选调拨 |
| `TRAP-64` | 两张同刻单都走补漆路线，唯一工位被重复许诺；同一批次库存被超卖 | M8 `paint_urgent_dispatch/allocator.py` | 资源声明（WORKSTATION 独占 / STOCK_LOT 容量）纳入分配约束；EDF 字典序目标（出单数→最早时限单最早完工→跳数/ID）求最优；工位承诺与库存分配写入台账，落选候选带 `WORKSTATION_EXCLUSIVE_PROMISE`/`STOCK_LOT_QTY_CAPACITY` 竞争归因 |
| `TRAP-65` | 回执推荐超时、被召回或资源无法承诺的"看起来有货"路线 | M8 `paint_urgent_dispatch/facade.py` | 仅全部硬闸门通过且通过全局资源裁定的候选进入 `selected_route`；不可兑现单返回 `UNFULFILLABLE`/`PARTIAL` 与完整拒绝码和中文依据，结论明确"可兑现"才可出单 |
