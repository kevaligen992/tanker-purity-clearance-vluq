> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# clean_barrel_index — 半导体超纯桶装槽车档期增量索引与析出撤单回滚引擎

面向电子特化物流调度员的纯标准库后端索引与召回服务：实时摄取超纯 PFA 桶（200L/1000L）与 ISO 槽车档期增量流，按 ppt 金属离子洁净等级、DISS 接头与专线化学品构建倒排段，在发生金属离子析出超标时通过半开时间窗墓碑与 SQLite WAL 事务世代锁完成原子切换或撤单回滚。

## 核心能力

- **增量摄取与别名等价折叠（`tanker_delta_intake`）**：化学纯度等级与电子特化品别名并查集规范化（与输入顺序无关），`ppt`/`ppb`/`ppm` 精密单位换算与畸形值拦截，UTC 时区归一及序号幂等去重。
- **洁净等级倒排段索引（`ppt_grade_slot_idx`）**：按 `purity_tier`、`diss_valve`、`chemical_service` 与灌装站台建倒排段，支持写时复制原子段合并与 `config_hash` 绑定查询缓存。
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

# 启动 HTTP API 服务（默认监听 8000，Compose 映射至宿主机 20008）
PYTHONPATH=src python3 -m clean_barrel_index.server
```

## CLI 子命令

- `demo`：加载 `configs/` 与 `sample_data/` 运行完整发布、析出撤单与回滚演示并输出 JSON。
- `degraded`：演示畸形 ppt/ppb 拒收、过期版本拦截以及不可写路径内存降级。
- `search`：按 `--grade`、`--diss`、`--chemical`、`--tags`、`--window-start`、`--window-end` 检索可用槽车。
- `epoch`：查看或切换/回滚世代视图（`--action status|switch|rollback`）。
- `eval`：运行离线评估样例并输出 MRR、NDCG@k、Recall@k 与空集/全负桶统计。

## HTTP API 路由

- `GET /healthz`：健康检查与当前生效世代/降级状态
- `GET /routes`：全部路由清单
- `POST /api/tankers/deltas`：增量槽车档期摄取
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
