# 契约与算法规格说明 (`SPEC.md`)

## 1. 数据类型与单位契约
- **时间窗口**：所有灌装与吹扫窗口统一归一为整数 UTC Unix 秒 `[start_ts, end_ts)`，满足 `start_ts < end_ts`。重叠判定公式为 `a.start_ts < b.end_ts and b.start_ts < a.end_ts`。
- **金属离子浓度**：使用 `decimal.Decimal` 精确换算至 `ppt`（parts per trillion）：
  - `ppt`：`* 1`
  - `ppb`：`* 1000`
  - `ppm`：`* 1000000`
  - 拒绝负数、`NaN`、`Inf`、空字符串或未知单位。
- **洁净度规范等级**（由高到低）：
  1. `SEMI_G5_10PPT`（单离子上限 `10.0 ppt`，总金属离子上限 `35.0 ppt`）
  2. `SEMI_G4_100PPT`（单离子上限 `100.0 ppt`，总金属离子上限 `300.0 ppt`）
  3. `SEMI_G3_1PPB`（单离子上限 `1000.0 ppt`，总金属离子上限 `2500.0 ppt`）
  4. `SEMI_G2_10PPB`（单离子上限 `10000.0 ppt`，总金属离子上限 `25000.0 ppt`）

## 2. 别名等价折叠算法
- 将化学等级别名集合与专用化学品别名集合建模为无向等价图。
- 对任意边列表执行并查集（Union-Find）连通分量归并，每个分量选取预定义优先级最高的标准等级键（若同级则取字典序最小键）作为规范代表元。
- 不变式：对输入别名声明列表或增量事件列表进行任意置换，生成的规范等级标识完全一致。

## 3. 多路检索 RRF 秩融合公式
- 通道 1（洁净等级与 DISS 接头倒排得分）：基于等级匹配度、专用化学品匹配、站台吻合度与槽车有效容积对数权重打分。
- 通道 2（稀疏氮封遥测标签相似度）：基于稀疏特征向量余弦相似度 `cos(q_tags, d_tags)` 与氮封露点贴合度打分。
- 融合公式：
  $$\text{RRF}(d) = \sum_{c \in \{\text{inv}, \text{telemetry}\}} \frac{w_c}{k + \text{rank}_c(d)}, \quad k = 60$$
- 若某槽车在对应通道未召回，则不参与该通道累加；同分时按 `slot_id` 升序确定性决胜。

## 4. Welford 单趟稳健标准化与批不变性评分
- 给定同一请求内的非补齐（`is_pad == False`）候选向量集合 $\{x_1, \dots, x_m\}$，对每个数值特征维 $j$ 执行 Welford 单趟归约：
  - $\mu_t = \mu_{t-1} + \frac{x_t - \mu_{t-1}}{t}$
  - $M_{2,t} = M_{2,t-1} + (x_t - \mu_{t-1})(x_t - \mu_t)$
  - $\sigma^2 = \frac{M_2}{m}$（总体方差），标准化值 $z_i = \frac{x_i - \mu}{\sqrt{\sigma^2 + \varepsilon}}$（当 $\sigma^2 \le 10^{-12}$ 时直接归零 $z_i = 0.0$）。
- 数值容限：在基准偏置 $10^5$ 叠加 $10^{-3}$ 微小扰动条件下，相对双精度中心化参考值的绝对误差 $< 10^{-9}$。
- 批不变性：`batch=1` 单条请求打分与 `batch=8` 混合长度补齐批次中对应请求的非补齐行得分最大绝对误差 $< 10^{-12}$。

## 5. 离线评测退化分桶状态码
- `OK`：相关集非空且预测列表非空。
- `EMPTY_RELEVANT_SET`：标注相关集为空，指标安全置 `0.0`，不计入有效均值分母并单独计数。
- `EMPTY_PREDICTIONS`：模型未返回任何候选，指标记 `0.0` 并单独计数。
- `ALL_NEGATIVE_BUCKET`：候选集全部为负样本或已撤排槽车，统计假阳性拦截情况而不虚报准确率。

## 6. 原子事务与配置哈希传播
- `tanker_epoch_vault` 在 SQLite WAL `BEGIN IMMEDIATE` 事务内检验 `WHERE lock_id = 1 AND epoch_version = ?`，版本号不匹配时返回 `STALE_EPOCH_CONFLICT`。
- 每次世代推进或回滚均重新计算 `config_hash`（SHA-256），并同步失效 `ppt_grade_slot_idx`、`fill_berth_search`、`ultrapure_index_ledger` 三路缓存。
