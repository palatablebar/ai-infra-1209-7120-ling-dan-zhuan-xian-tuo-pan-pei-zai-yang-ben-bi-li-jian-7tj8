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
