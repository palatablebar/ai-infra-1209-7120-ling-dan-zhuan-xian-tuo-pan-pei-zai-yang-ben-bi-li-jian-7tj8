# 零担专线托盘配载推荐 A/B 分流与熔断规格契约

## 1. 数据契约与单位约定

### 1.1 零担托盘配载请求 (`PalletLoadRequest`)
- `request_id` (`str`, 非空): 调度单据唯一标识。
- `unit_key` (`str`, 非空): 确定性分流单元键（如运单号或专线客户聚合键）。
- `weight_kg` (`float`, `> 0`): 货物毛重，单位千克（kg）。
- `volume_m3` (`float`, `> 0`): 货物体积，单位立方米（m³）。
- `fragility_grade` (`str`, `{"LOW", "MEDIUM", "HIGH", "ULTRA"}`): 易碎等级。
- `crush_limit_kg` (`float`, `> 0`): 托盘顶部抗压极限载荷（kg）。
- `origin_hub` / `dest_hub` (`str`, 非空): 起止分拨枢纽编码。
- `vehicle_type` (`str`): 车厢规格标识（如 `9.6m_box`、`13.5m_semi`、`17.5m_flat`）。
- `request_ts_utc` (`str`): ISO-8601 时间戳（支持 `Z` 与 `±HH:MM` 偏移），解析阶段统一归算至 UTC 秒级对象。
- `risk_logits` (`tuple[float, ...]`): 风险模型原始分值向量 `[正常配载, 挤压风险, 倾倒移位, 理赔飙升]`，长度至少为 2。
- `is_padding` (`bool`, 默认 `False`): 拼批对齐占位标记，批量推理时完全隔离而不影响同批有效样本。

### 1.2 正交层与基点分配 (`LayerTrafficPlan`)
- 总流量刻度固定为 `TOTAL_BPS = 10000`（1 基点 = 0.01%）。
- 变体权重通过 `Decimal` 按比例缩放后采用 Hamilton 最大余额法取整分配，保证所有变体 `bps` 之和严格等于 `10000`。
- 有效窗口统一定义为 UTC 严格半开区间 `[start_utc, end_utc)`，满足 `start_utc < end_utc`；两区间重叠判定条件为 `a_start < b_end and b_start < a_end`。

## 2. 核心数学公式与数值容限

### 2.1 确定性哈希分桶
- 对每一正交层 $L$ 与有效请求单元键 $u$，计算：
  $$h(L, u) = \text{int}(\text{SHA256}(\text{salt}_L \parallel \text{":"} \parallel u)[:16], 16) \bmod 10000$$
- 单条分配与乱序混长短拼批分配对同一 `(L, u)` 产出严格相同的 `bucket_bps` 与命中变体。

### 2.2 Welford 单趟在线均值与方差
- 给定观测序列 $x_1, \dots, x_n$：
  $$\mu_k = \mu_{k-1} + \frac{x_k - \mu_{k-1}}{k}, \quad M_{2,k} = M_{2,k-1} + (x_k - \mu_{k-1})(x_k - \mu_k)$$
- 样本方差（或总体方差）取 `max(0.0, M2 / denom)`，标准差计算将防护常数 `eps` 置于平方根内部：
  $$\sigma = \sqrt{\max(0.0, \text{var}) + \varepsilon}$$

### 2.3 SRM 卡方检验
- 对配置期望基点 $p_i = \text{bps}_i / 10000$ 与总样本 $N = \sum O_i$，期望计数 $E_i = N \cdot p_i$：
  $$\chi^2 = \sum_{i=1}^{k} \frac{(O_i - E_i)^2}{E_i}$$
- 通过纯标准库正则化上不完全 Gamma 函数 $Q(\frac{k-1}{2}, \frac{\chi^2}{2})$ 计算 p 值，当 $p < \alpha_{\text{srm}}$ 时判定发生 SRM 失衡。

### 2.4 极值平移 LogSumExp / Softmax 与自由能 OOD 拒识
- 给定温度参数 $T > 0$ 与原始 logits $z_1, \dots, z_m$，令 $s_i = z_i / T$，$m = \max_j s_j$：
  $$\text{LSE}(z/T) = m + \ln \sum_{i=1}^{m} \exp(s_i - m), \quad P_i = \frac{\exp(s_i - m)}{\sum_j \exp(s_j - m)}$$
- 在 `±500` 极端输入区间内，相对 70 位 `Decimal` 高精度参考实现的最大绝对误差 `< 1e-6`。
- Helmholtz 自由能定义为 $E(z) = -T \cdot \text{LSE}(z / T)$；当 $E(z) > \tau_{\text{energy}}$ 或物理载重/体积/抗压边界越界时，触发 `OOD_REJECTED` 原因码并强制切换至保守基线配载策略。

## 3. 退化状态与原因码表

| 状态/原因码 | 触发条件 | 处理策略 |
|---|---|---|
| `OK` | 请求合法、分流与护栏正常 | 正常下发实验配载变体 |
| `OOD_REJECTED` | 自由能超阈值或物理载重/体积/抗压越界 | 拒绝激进策略并退化为保守基线方案 |
| `BREAKER_OPEN` | 货损理赔率或挤压破损率超熔断阈值 | 拦截实验流量并回切安全版本 |
| `SRM_IMBALANCE` | 实测分流比例卡方检验 $p < \alpha_{\text{srm}}$ | 标记失衡并阻止不置信的 Uplift 结论 |
| `EMPTY_BUCKET` | 评估桶样本数为 0 | 返回空状态结果码，不参与均值差与除零运算 |
| `ZERO_CLAIM_BUCKET` | 桶样本数 $> 0$ 且理赔率为 0 | 显式标注零理赔正常桶并独立给出区间状态 |
| `STALE_VERSION` | 写入版本与当前生效版本不一致 | SQLite `BEGIN IMMEDIATE` 事务立即回滚并拒绝覆盖 |
| `WINDOW_OVERLAP` | 同域/同层两实验 UTC 半开窗相交 | 阻止并行生效并产出区间冲突详情 |
| `CLAIM_DUPLICATE` | 同一 `claim_id` 的并发重传或重启补送再次送达 | 仅首条有效回执入账，重复返回原 `seq_id/entry_hash`，计数不增加 |
| `TAMPERED_EVIDENCE` | 裁决证据序列与链核验发现的篡改序列相交 | 裁决置 `TAINTED`、`trip_allowed=False`，熔断路径直接拦截且不切换断路器状态 |
| `VERIFICATION_BACKLOG_OVERFLOW` | 待验积压超过 `provisional_limit` | 系统暂停采信（`SUSPENDED`），批量验账追上后恢复 |
| `PENDING_AGE_EXCEEDED` | 最旧待验回执年龄超过 `max_pending_age_seconds` | 判定验账停滞，暂停采信并触发追验 |
| `PROVISIONAL_VERDICT` | 积压处于同步预算与暂发预算之间 | 立即产出 `PROVISIONAL` 裁决（带水位与链凭证），默认不驱动熔断 |

## 4. 专线理赔回执凭证化失衡判定 (`claim_receipt_guard`)

### 4.1 理赔回执契约 (`ClaimReceipt`)
- `claim_id` (`str`, 非空): 同一笔理赔的全局唯一标识，即幂等键；接受 `claim_no/claim_number/claim_code/理赔单号` 等别名。
- `scope_key` (`str`, 默认 `ALL`): 专线/线路作用域，接受 `line_id/route_id/line_code/专线` 等别名。
- `bucket_key` (`str`, 默认 `UNATTRIBUTED`): 回执归因的分流桶/变体，接受 `bucket/variant_id/arm/变体/桶` 等别名。
- `is_claim` (`bool`, 默认 `True`)、`claim_amount` (`float`, 有限且 `>= 0`)、`occurred_at_utc` / `received_at_utc` (ISO-8601，归算 UTC 秒级)、`receipt_id`、`experiment_id`、`layer_id`、`source`。
- 未知字段原样保留进规范化哈希载荷，任何字段改动都会使重算摘要失配。

### 4.2 幂等入账与哈希链
- 每笔 `claim_id` 在 SQLite `claim_receipts.claim_id UNIQUE` 上只允许一行；服务内 `RLock` 串行化链头读改写，唯一索引作为跨线程/跨进程兜底；`IntegrityError` 回滚后回查原记录并返回 `DUPLICATE`。
- 链摘要：
  $$h_k = \text{SHA256}(h_{k-1}\parallel k\parallel \operatorname{canonicalJSON}(payload_k))$$
  创世 `h_0 = "0"*64`；插入、链头 `(head_seq, head_hash, total_count, pending_count)` 与 `(scope,bucket)` 增量 Welford 桶统计在同一 `BEGIN IMMEDIATE` 事务提交。
- 首条**有效**回执在入账事务内即更新桶计数，下一次 `adjudicate` 立即包含它（不等待批量验账）。
- 重启后从持久化链元数据与桶统计表恢复，无需重放全量台账；重放的已存在 `claim_id` 全部判定为重复。

### 4.3 凭证化失衡裁决 (`ImbalanceVerdict`)
- 对裁决作用域聚合 `(scope,bucket)` 增量统计（`scope=ALL` 时跨线路求和并用 Chan 合并 Welford），以 `expected_bps`（调用参数 > 策略配置 > 观测桶等权兜底）复用 §2.3 Pearson 卡方与正则上不完全 Gamma 求 p 值；`p < alpha` 且 `N >= min_samples` 判 `IMBALANCE`，样本不足为 `INSUFFICIENT_SAMPLE`，单桶为 `BALANCED + SINGLE_BUCKET_NO_SRM`。
- 凭证束 `EvidenceBundle` 含 `seq_min/seq_max`、回执数与去重理赔数、链头 `(seq,hash)`、边界条目哈希、已验水位、全部 `tampered_seqs`、统计指纹与卡方/p 值；裁决同时持久化其精确 `evidence_seq_ids`，支持篡改后的精确影响传播。
- 裁决状态/姿态：`mode ∈ {CONFIRMED, PROVISIONAL, SUSPENDED}` 与 `status ∈ {BALANCED, IMBALANCE, INSUFFICIENT_SAMPLE, TAINTED, SUSPENDED}`；`should_trip = trip_allowed and trip_recommended`。

### 4.4 自适应验账调度（系统决定暂发与暂停）
策略 `VerificationPolicy` 依据实时 `pending_count` 与最旧待验年龄 `age` 决策：

| 条件（按序） | 姿态 | 系统行为 |
|---|---|---|
| 链已知被篡改（全局快照） | `SUSPEND / CHAIN_TAMPER_QUARANTINE` | 准入快照暂停；逐裁决仍按证据交集精确隔离 |
| `pending == 0` | `CONFIRM` | 直接产出 `CONFIRMED` |
| `age > max_pending_age_seconds` | `SUSPEND / PENDING_AGE_EXCEEDED` | 暂停采信并追验 |
| `pending <= sync_confirm_limit` | `SYNC_VERIFY` | 当场分批核验全部待验行后产出 `CONFIRMED` |
| `pending <= provisional_limit` | `PROVISIONAL` | 立即暂发 `PROVISIONAL` 裁决，后台/批量验账追平后可晋升 `CONFIRMED`；默认 `provisional_trip_allowed=False` |
| 否则 | `SUSPEND / VERIFICATION_BACKLOG_OVERFLOW` | 暂停采信，待复核范围不再扩大；`reconcile_pending()` 追验后恢复 |

### 4.5 篡改发现与熔断隔离
- `verify_chain()` 以每批 1000 行流式扫描：逐条校验前驱链接与重算摘要，并核对链元数据；收集全部失配序列 `tampered_seqs` 与连续区间 `compromised_ranges`，返回首个断点 `broken_at_seq`。
- 核验后自动传播污染：凡持久化裁决的 `evidence_seq_ids` 与 `tampered_seqs` 相交，置 `tainted=True / status=TAINTED / trip_allowed=False` 并回写。
- 熔断对接 `apply_to_breaker()` / 协调器 `/api/ab/receipts`：`should_trip=False` 的裁决直接返回 `NO_TRIP` 与阻断原因，**不调用**断路器状态机与版本注册；被篡改作用域的裁决绝不触发熔断，证据序列不相交的其他作用域裁决不受影响、仍可正常触发 `registry.trip_and_isolate`。

### 4.6 十倍台账规模不变量
- 摄入热路径为 O(1) 摊还：`claim_id` 唯一索引点查、显式序列插入、计数器/元数据更新与定长桶统计 UPSERT；待验计数由元数据表事务维护（避免 `COUNT(*) ... PENDING` 随台账线性扫描）；去重不依赖内存集合。
- 链核验与链查询分批流式，内存占用与批大小相关而非台账总量。
- 规模基准 `python -m pallet_load_ab.claim_receipt_guard.scale_bench compare`（或 CLI `receipt-bench`）在 1x/10x 台账、相同负载下以独立进程测量 p99 延迟与 `ru_maxrss`，断言 `p99_ratio <= 2` 且 `rss_ratio <= 2`；默认参数（2000 vs 20000 台账、500 同负载）实测 p99 比率约 1.0–1.3、RSS 比率约 1.1。
