> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# clean_barrel_index — 半导体超纯桶装槽车档期增量索引与析出撤单回滚引擎

面向电子特化物流调度员的纯标准库后端索引与召回服务：实时摄取超纯 PFA 桶（200L/1000L）与 ISO 槽车档期增量流，按 ppt 金属离子洁净等级、DISS 接头与专线化学品构建倒排段，在发生金属离子析出超标时通过半开时间窗墓碑与 SQLite WAL 事务世代锁完成原子切换或撤单回滚。

## 核心能力

- **增量摄取与别名等价折叠（`tanker_delta_intake`）**：化学纯度等级与电子特化品别名并查集规范化（与输入顺序无关），`ppt`/`ppb`/`ppm` 精密单位换算与畸形值拦截，UTC 时区归一及序号幂等去重。
- **档期入库回执与洁净分级（`tanker_slot_receipt`）**：每份原检/部分复检生成带分级结论的入库回执；分级全程使用 `Decimal` 精确换算与限值比较，刚超限的检测值不会因 float 舍入塌回限值而误判达标；支持只更正一项的部分复检与原检其余项按判据溯源合并；SQLite 持久化每档期修订栅栏，服务重启后晚到原记录（旧 revision）或重试（同 revision）都不能把复检更正的档位放回检索；限值切换/回滚时存量档期回执与倒排检索按新生效限值重新定级。
- **洁净等级倒排段索引（`ppt_grade_slot_idx`）**：按实测洁净分级 `purity_tier`、`diss_valve`、`chemical_service` 与灌装站台建倒排段，支持写时复制原子段合并与 `config_hash` 绑定查询缓存。
- **析出超标撤单与快照恢复（`leach_abort_revoker`）**：ICP-MS 金属离子析出超标自动生成撤单墓碑，严格按 UTC 半开区间 `[start, end)` 判定氮封吹扫与灌装窗口冲突，并支持按世代号快照回滚。
- **多路灌装槽车检索（`fill_berth_search`）**：融合洁净等级倒排匹配与稀疏氮封/设备遥测标签匹配，采用纯秩倒数融合（RRF）消除跨通道量纲偏差，绑定 `config_hash` 缓存。
- **批不变纯度稳健评分（`drum_purity_scorer`）**：单趟 Welford 方差与 Z-Score 归一化抵御 `1e5` 大偏置消除与零方差退化，并在混合长度补齐批次下保持与单条评分一致。
- **原子世代控制与级联失效（`tanker_epoch_vault`）**：基于 SQLite WAL `BEGIN IMMEDIATE` 乐观版本锁推进或回滚世代，校验配置 DAG 无环并广播更新 `config_hash`。
- **哈希链发布台账与原子导出（`ultrapure_index_ledger`）**：SHA-256 哈希链审计日志，支持临时文件 `fsync` + `os.replace` 原子 JSON 导出及不可写路径内存降级。
- **离线检索质量评测（`tanker_quality_eval`）**：计算 MRR、NDCG@k、Recall@k，显式区分并统计空相关集、空预测集与全负样本桶。

## 快速运行

仅依赖 Python 3.11 标准库，无需安装任何第三方包：

```bash
# 运行全部单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# CLI 演示完整增量摄取、检索、析出撤单与回滚流程
PYTHONPATH=src python3 -m clean_barrel_index.cli demo

# CLI 演示脏数据拦截与不可写路径降级保护
PYTHONPATH=src python3 -m clean_barrel_index.cli degraded

# 验收：同一档期原检 + 部分复检回执、舍入边界、重启栅栏、限值切换/回滚
PYTHONPATH=src python3 scripts/receipt_recheck_scenario.py

# 启动 HTTP API 服务（默认监听 8000，Compose 映射至宿主机 20008）
PYTHONPATH=src python3 -m clean_barrel_index.server
```

## CLI 子命令

- `demo`：加载 `configs/` 与 `sample_data/` 运行完整发布、析出撤单与回滚演示并输出 JSON。
- `degraded`：演示畸形 ppt/ppb 拒收、过期版本拦截以及不可写路径内存降级。
- `search`：按 `--grade`、`--diss`、`--chemical`、`--tags`、`--window-start`、`--window-end` 检索可用槽车。
- `epoch`：查看或切换/回滚世代视图（`--action status|switch|rollback`）。
- `receipt`：按 `--slot-id` 查询档期入库回执与当前洁净分级（不带则列出全部最新回执，可加 `--tanker-id`）。
- `eval`：运行离线评估样例并输出 MRR、NDCG@k、Recall@k 与空集/全负桶统计。

## HTTP API 路由

- `GET /healthz`：健康检查与当前生效世代/降级状态
- `GET /routes`：全部路由清单
- `POST /api/tankers/deltas`：增量槽车档期摄取（响应内含每条记录的入库回执与洁净分级；部分复检传 `report_kind:"PARTIAL_RECHECK"` 且只带更正项）
- `GET /api/tankers/receipts?slot_id=...`：查询某档期全部原检/复检回执及按当前限值重算的洁净分级（不带 `slot_id` 则列出全部最新回执，可加 `tanker_id`）
- `GET /api/tankers/receipts/<slot_id>`：同上的路径形式
- `POST /api/tankers/receipts/query`：按 `{"slot_ids":[...]}` 批量查询当前分级
- `POST /api/tankers/rechecks`：单条原检/部分复检报告入库（`{"record": {...}}` 或 `{"records": [...]}`）
- `GET /api/segments/status`：倒排段与缓存统计
- `POST /api/leach/revoke`：登记金属析出超标撤单墓碑
- `POST /api/leach/restore`：恢复指定世代墓碑快照
- `POST /api/berths/search`：多路召回检索可灌装槽车
- `POST /api/purity/score`：批不变纯度稳健打分
- `GET /api/epoch/current`：查询当前世代与 `config_hash`
- `POST /api/epoch/advance`：带乐观版本锁推进新世代
- `POST /api/epoch/rollback`：带乐观版本锁回滚历史世代
- `GET /api/ledger/entries`：查询哈希链发布台账
- `POST /api/ledger/export`：原子导出台账 JSON
- `POST /api/eval/run`：执行离线检索评测

## 档期入库回执与洁净分级语义

调度员关心的不是申报等级，而是实测值在**当前生效限值**下能支撑的最高洁净等级。`tanker_slot_receipt` 把这条链路固化为可审计回执：

1. **精确边界**：浓度先以 `Decimal`（60 位精度）换算到 ppt，分级比较全程使用 `Decimal` 与策略限值解析值，不经过 float 比较。例如 `0.0100000000000000005 ppb` 精确等于 `10.0000000000000005 ppt`，float 会舍入成 `10.0`，精确判定仍为刚越过 G5 单离子上限（`> 10.0`），该档期只能定到 G4；限值恰好相等（`== 10.0`）仍判达标。
2. **回执即分级结果**：每份回执包含 `declared_tier`（申报规范等级）、`assessed_tier`/`cleanliness_tier`（实测定级）、`grade_decision`（`CONFIRMED`/`DOWNGRADED`/`UPGRADED`/`BELOW_MIN_GRADE`）、`release_tier`、逐项判据 `actual_text/limit_text/passed`、被否决的更严档位 `blocking_*` 与人类可读 `basis`。申报过高的车会以实测低档进入倒排段，因此 G4 缺口检索能命中，而 `strict_tier=true` 的 G5 检索不再放行。
3. **部分复检按判据合并、来源可溯**：`report_kind:"PARTIAL_RECHECK"` 的载荷只需携带被更正的一项（也支持 `corrections` 字典/列表与 `readings` 容器）；其余判据从该档期最近的完整/合并基线继承，回执 `criteria_provenance` 记录每项数值来自哪个 revision、哪类报告。没有基线的部分复检会以 `PARTIAL_RECHECK_WITHOUT_BASELINE` 拒收，避免在证据不全时静默拼接放行。
4. **修订栅栏与重启持久化**：回执事件与每档期权威聚合写入同一个 SQLite WAL（`slot_receipts`/`slot_aggregates` 表，不可写路径降级内存）。每档期只接受严格更大的 `delta_seq`：旧 revision 的晚到原记录标记 `STALE_LATE_RECORD` 且不触碰聚合与索引；同 revision 同载荷的重试返回 `IDEMPOTENT_REPLAY` 原回执；同 revision 不同内容返回 `REVISION_CONFLICT`。服务重启时从聚合重建倒排段并按恢复出的世代策略重新定级，晚到原记录/重试均无法把复检改过的档位放回检索。
5. **限值切换与回滚**：`POST /api/epoch/advance` 的 `policy_overrides.purity_tier_limits_ppt` 支持按档位/判据深合并（只收紧一项也生效）；提交前对全部存量档期按新限值重新分级并暂存，随原子段合并发布，随后广播失效检索/索引/台账缓存并同步撤单器阈值。`POST /api/epoch/rollback` 恢复目标世代策略与索引快照（重启后内存快照缺失时改由持久回执聚合按回滚限值重建），因此存量档期的回执查询（始终按当前策略重算）与检索档位同时反映新生效限值。

完整故事（原检 G5 → 单项复检踩边界改判 G4 → 补 G4 缺口 → 重启/晚到/重试栅栏 → 限值收紧改判 G3 → 回滚恢复 G4 → 再次重启）可运行：

```bash
PYTHONPATH=src python3 scripts/receipt_recheck_scenario.py
```

对应测试见 `tests/test_tanker_slot_receipt.py`（12 个用例，覆盖精确舍入边界、降级补档、部分复检溯源、重启栅栏、限值切换/回滚与 HTTP 路由）。
