# 半导体超纯桶装槽车档期增量索引与析出撤单回滚系统 设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐
- 工程定位：面向电子特化化学品物流调度的增量倒排索引、多路秩融合检索与世代原子切换回滚引擎，基于 Python 3.11 纯标准库与 SQLite WAL 事务实现。
- 目标场景：电子特化调度员在 PFA 200L 桶、1000L IBC 周转箱与 20KL ISO 槽车档期实时增删、DISS 专用接头校验、金属离子析出超标紧急撤单及世代回滚过程中，保障检索结果严格受控、可回放与批不变。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `tanker_delta_intake` | 增量槽车档期摄取、等价类别名折叠、ppt/ppb 换算与畸形拒收 | `POST /api/tankers/deltas` / `cli demo` | `src/clean_barrel_index/tanker_delta_intake/service.py` | `tests/test_tanker_delta_intake.py` |
| `tanker_slot_receipt` | 入库回执与 Decimal 精确洁净分级、部分复检单项合并与证据溯源、SQLite 修订栅栏（重启防回退）、限值切换/回滚全量重定级 | `GET /api/tankers/receipts` / `POST /api/tankers/rechecks` / `cli receipt` / `scripts/receipt_recheck_scenario.py` | `src/clean_barrel_index/tanker_slot_receipt/service.py` | `tests/test_tanker_slot_receipt.py` |
| `ppt_grade_slot_idx` | 洁净等级/DISS接头/专车化学品倒排段构建、原子合并与配置哈希缓存 | `GET /api/segments/status` | `src/clean_barrel_index/ppt_grade_slot_idx/service.py` | `tests/test_ppt_grade_slot_idx.py` |
| `leach_abort_revoker` | ICP-MS 金属离子析出超标撤单墓碑、半开时间窗校验与快照还原 | `POST /api/leach/revoke` / `POST /api/leach/restore` | `src/clean_barrel_index/leach_abort_revoker/service.py` | `tests/test_leach_abort_revoker.py` |
| `fill_berth_search` | 倒排等级匹配与稀疏氮封遥测匹配 RRF 多路召回及配置哈希缓存 | `POST /api/berths/search` / `cli search` | `src/clean_barrel_index/fill_berth_search/service.py` | `tests/test_fill_berth_search.py` |
| `drum_purity_scorer` | 单趟 Welford 特征标准化与批不变候选槽车纯度评分 | `POST /api/purity/score` | `src/clean_barrel_index/drum_purity_scorer/service.py` | `tests/test_drum_purity_scorer.py` |
| `tanker_epoch_vault` | SQLite WAL `BEGIN IMMEDIATE` 乐观锁世代切换回滚与下游失效广播 | `POST /api/epoch/advance` / `POST /api/epoch/rollback` / `cli epoch` | `src/clean_barrel_index/tanker_epoch_vault/service.py` | `tests/test_tanker_epoch_vault.py` |
| `ultrapure_index_ledger` | SHA-256 哈希链发布/回滚台账与临时文件原子导出 | `GET /api/ledger/entries` / `POST /api/ledger/export` | `src/clean_barrel_index/ultrapure_index_ledger/service.py` | `tests/test_ultrapure_index_ledger.py` |
| `tanker_quality_eval` | 离线 MRR、NDCG@k、Recall@k 评测及空集/全负样本分桶统计 | `POST /api/eval/run` / `cli eval` | `src/clean_barrel_index/tanker_quality_eval/service.py` | `tests/test_tanker_quality_eval.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 多源纯度别名与输入乱序 | 同一纯度等级因别名书写顺序不同折叠成不同规范键 | 采用并查集等价类合并与固定等级序列/字典序代表元规则 | `src/clean_barrel_index/tanker_delta_intake/service.py` | `tests/test_tanker_delta_intake.py` |
| 相邻氮封吹扫与灌装窗口 | 闭区间判定将边界相接的安全档期误判为撤单冲突 | 全链路统一采用 UTC 半开区间 `[start, end)` 重叠条件 | `src/clean_barrel_index/leach_abort_revoker/service.py` | `tests/test_leach_abort_revoker.py` |
| 并发世代推进与回滚覆盖 | 陈旧客户端基于过期版本覆写最新槽车世代视图 | SQLite WAL `BEGIN IMMEDIATE` 事务内原子校验 `expected_version` | `src/clean_barrel_index/tanker_wal_store.py` | `tests/test_tanker_epoch_vault.py` |
| 大基准偏置与常数遥测特征 | 朴素平方均值公式出现负方差 `NaN` 或零方差除零异常 | 单趟 Welford 在线归约并在 `sqrt(var + eps)` 内加稳定项 | `src/clean_barrel_index/drum_purity_scorer/service.py` | `tests/test_drum_purity_scorer.py` |
| 异构多路召回量纲悬殊 | 倒排原始分放大千倍后垄断排序结果 | 采用纯秩倒数融合 RRF 与确定性 `slot_id` 决胜 | `src/clean_barrel_index/fill_berth_search/service.py` | `tests/test_fill_berth_search.py` |
| 混合长度动态补齐批推理 | `batch=8` 补齐占位行污染单条样本归一化统计量与排序 | 逐请求剥离 `is_pad` 占位后独立归约与评分 | `src/clean_barrel_index/drum_purity_scorer/service.py` | `tests/test_drum_purity_scorer.py` |
| 世代切换后下游陈旧缓存 | 槽车已撤排但查询与台账仍返回旧世代缓存结果 | 世代提交更新 `config_hash` 并同步广播失效三路下游缓存 | `src/clean_barrel_index/tanker_epoch_vault/service.py` | `tests/test_tanker_epoch_vault.py` |
| 边界检测值换算舍入翻转 | 刚超限的 ppt/ppb 值经 float 换算/比较后塌回限值，误判达标放行 | 浓度以 60 位精度 `Decimal` 换算并保留精确字符串，分级与限值全部 `Decimal` 严格比较（`actual <= limit` 达标，严格大于即超限） | `tanker_slot_receipt/grading.py`、`tanker_delta_intake/service.py` | `tests/test_tanker_slot_receipt.py` |
| 重启后晚到原记录/重试回退复检档位 | 内存序号水位丢失后旧 revision 原记录或同 revision 重试覆盖复检结论 | SQLite `slot_receipts`/`slot_aggregates` 持久化每档期权威修订；严格更大 revision 才应用，旧修订记 `STALE_LATE_RECORD`，同修订同载荷幂等重放，启动时重建倒排段 | `tanker_slot_receipt/service.py`、`tanker_wal_store.py` | `tests/test_tanker_slot_receipt.py` |
| 限值切换/回滚后存量回执与检索不一致 | 分级在摄取时冻结为申报档，限值变更后存量档期仍按旧档检索 | 分级引擎以当前世代策略为输入；世代推进提交前对全部聚合按新限值重定级并随原子合并发布，回滚恢复策略/快照（重启缺失时由聚合重建），回执查询始终按当前策略重算 | `tanker_epoch_vault/service.py`、`tanker_slot_receipt/service.py`、`pipeline.py` | `tests/test_tanker_slot_receipt.py` |
| 部分复检只更正一项 | 等整份报告延误档期；把缺失项默认 0 或盲目沿用旧值会误放行 | 稀疏部分复检按判据合并到最近基线并记录每项证据来源；无基线拒收；合并后仍走全判据精确分级，只按实测档位放行 | `tanker_slot_receipt/service.py` | `tests/test_tanker_slot_receipt.py` |
| 离线评测空正样本与全负桶 | 空相关集或无预测结果触发 `ZeroDivisionError` 或虚高分 | 显式区分 `EMPTY_RELEVANT_SET`、`EMPTY_PREDICTIONS`、`ALL_NEGATIVE_BUCKET` | `src/clean_barrel_index/tanker_quality_eval/service.py` | `tests/test_tanker_quality_eval.py` |

## 4. 核心一致性与工程不变式
- **模块解耦与无环依赖**：8 个领域子包仅经公开 `contracts.py` 与 `service.py` 衔接，顶层 `pipeline.py` 负责串联编排，依赖图保持严格有向无环。
- **不可写路径降级保护**：当 SQLite 路径或账本导出目录被普通文件阻塞或无写权限时，自动降级至内存存储与内存导出载荷，并附带显式降级状态码。
- **批不变与确定性**：在固定输入与策略哈希下，无论是单条调度请求还是混合补齐批次，槽车纯度得分与排序位次完全一致。

## 5. 当前范围与运行边界
- 本系统完全运行于 Python 3.11 标准库离线环境，不依赖外部数据库中间件、消息队列或深度学习框架。
- 非目标范围：不包含现场灌装站 PLC 阀组硬件驱动协议及物理槽罐车 GPS 车载硬件通信。
