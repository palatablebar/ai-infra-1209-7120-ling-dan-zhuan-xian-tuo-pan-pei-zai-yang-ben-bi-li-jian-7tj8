# 零担专线托盘配载推荐正交分流与货损理赔率熔断系统设计文档

## 1. 项目定位与核心目标

- **应用领域**：AI/ML - 搜索与推荐（在线实验分流、多目标护栏与离线评估）
- **工程定位**：围绕零担（LTL）专线配载调度场景构建纯 Python 3.11 标准库后端分流与熔断服务，通过 SQLite WAL 事务持久化和 SHA-256 哈希链审计台账维持多模块版本一致。
- **目标场景**：专线配载调度员、配载算法工程师与风控值班员在线执行托盘推荐实验分流、监控样本比例失衡（SRM）与货损理赔率，并在异常飙升时自动触发熔断回切。

## 2. 系统模块划分与调用入口

| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `pallet_req_router` | 零担配载请求解析规范化与 SHA-256 盐值确定性哈希分桶 | `POST /api/ab/assign` / `CLI assign` | `src/pallet_load_ab/pallet_req_router/service.py` | `tests/test_pallet_req_router.py` |
| `stack_ortho_matrix` | 正交层与互斥域仲裁、UTC 半开窗校验、最大余额流量分配与配置缓存 | `POST /api/ab/assign` / `GET /api/exp/state` | `src/pallet_load_ab/stack_ortho_matrix/service.py` | `tests/test_stack_ortho_matrix.py` |
| `srm_claim_monitor` | SRM Pearson 卡方检验与 Welford 单趟在线理赔率均值方差统计 | `POST /api/ab/guardrail` / `CLI breaker` | `src/pallet_load_ab/srm_claim_monitor/service.py` | `tests/test_srm_claim_monitor.py` |
| `damage_breaker_gate` | 平移 LogSumExp/Softmax 风险分值校准、自由能 OOD 拒识与熔断状态机 | `POST /api/ab/guardrail` / `POST /api/ab/trip` | `src/pallet_load_ab/damage_breaker_gate/service.py` | `tests/test_damage_breaker_gate.py` |
| `freight_uplift_eval` | 装载率提升评估、置信区间计算与空样本桶/零理赔桶安全判别 | `POST /api/eval/uplift` / `CLI eval` | `src/pallet_load_ab/freight_uplift_eval/service.py` | `tests/test_freight_uplift_eval.py` |
| `pallet_exp_registry` | 基于 SQLite WAL 乐观锁发布/熔断/回切版本并广播失效下游缓存 | `POST /api/exp/publish` / `POST /api/exp/rollback` | `src/pallet_load_ab/pallet_exp_registry/service.py` | `tests/test_pallet_exp_registry.py` |
| `ltl_ab_ledger` | SHA-256 哈希链分流与熔断台账、绑定配置缓存与原子 JSON 导出 | `GET /api/ledger/chain` | `src/pallet_load_ab/ltl_ab_ledger/service.py` | `tests/test_ltl_ab_ledger.py` |
| `claim_receipt_guard` | 专线理赔回执 exactly-once 入账、哈希链凭证化 SRM 失衡判定、自适应验账姿态、篡改精确隔离与熔断门控、十倍台账规模控制 | `POST /api/ab/receipts` / `CLI receipts` / `receipt-demo` / `receipt-bench` | `src/pallet_load_ab/claim_receipt_guard/service.py` | `tests/test_claim_receipt_guard.py` |
| `pallet_oos_probe` | 离线校验分流批不变性、OOD 拒判率与空桶/零理赔桶安全评估 | `CLI eval --mode probe` | `src/pallet_load_ab/pallet_oos_probe/service.py` | `tests/test_pallet_oos_probe.py` |

## 3. 关键边界条件与防错设计

| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 混长短拼批与填充请求分流 | 批内耦合统计或位置序号扰动导致分流桶漂移 | 仅基于不可变分流单元键与层盐值独立哈希计算基点，隔离占位样本 | `src/pallet_load_ab/pallet_req_router/service.py` | `tests/test_pallet_req_router.py` |
| 多实验同域冲突与窗口重叠 | 规则输入顺序决定仲裁结果，或新旧窗口重叠双生效 | 按显式优先级和确定性标识排序仲裁；UTC 归一后校验 `[start, end)` 重叠 | `src/pallet_load_ab/stack_ortho_matrix/service.py` | `tests/test_stack_ortho_matrix.py` |
| 流量比例离散化尾差 | 浮点比例取整后总和不等于 `10000` 基点 | 采用 `Decimal` 计算配额后使用 Hamilton 最大余额法补齐至精确 `10000` 基点 | `src/pallet_load_ab/stack_ortho_matrix/service.py` | `tests/test_stack_ortho_matrix.py` |
| 大常数偏移与零方差理赔率 | `E[x^2]-E[x]^2` 出现负方差或全常数输入触发除零 | 单趟 Welford 在线累计 `mean` 与 `M2`，并将 `eps` 置于开方内部 | `src/pallet_load_ab/srm_claim_monitor/service.py` | `tests/test_srm_claim_monitor.py` |
| 极端风险 Logits 与域外请求 | 指数上溢产生 `NaN/Inf` 或对异常货重高置信放行 | 极值平移 LogSumExp/Softmax 配合温度校准、自由能阈值及物理包线双重拒识 | `src/pallet_load_ab/damage_breaker_gate/service.py` | `tests/test_damage_breaker_gate.py` |
| 空样本桶与零理赔桶评估 | 空桶均值/方差或零控制均值计算引发 `ZeroDivisionError` | 显式划分 `EMPTY_BUCKET`、`ZERO_CLAIM_BUCKET` 与 `ACTIVE_BUCKET` 三态语义 | `src/pallet_load_ab/freight_uplift_eval/service.py` | `tests/test_freight_uplift_eval.py` |
| 并发版本写入与陈旧缓存复用 | 旧版本号覆盖生效配置，或下游仍读取过时配置缓存 | `BEGIN IMMEDIATE` 校验期望版本号并更新 `config_hash` 广播失效三下游缓存 | `src/pallet_load_ab/pallet_exp_registry/service.py` | `tests/test_pallet_exp_registry.py` |
| 回执并发重传与重启补送 | 同一笔理赔被重复计数，失衡统计被放大 | `claim_id UNIQUE` 索引 + 服务 `RLock` 串行链头事务 + 持久化链元数据/桶统计；重复返回原凭证，重启无需重放即恢复计数 | `src/pallet_load_ab/claim_receipt_guard/store.py`、`service.py` | `tests/test_claim_receipt_guard.py::TestExactlyOnceIngestion` |
| 首条回执的时效与验账成本矛盾 | 逐笔全量验账拖慢配载；延迟验账使待复核范围膨胀 | 入账即 O(1) 链式摘要与增量统计并参与裁决；策略按 pending 数/年龄在 `CONFIRMED` 内联核验、`PROVISIONAL` 暂发、`SUSPENDED` 暂停采信间自适应切换，批量验账追平后晋升 | `src/pallet_load_ab/claim_receipt_guard/contracts.py` (`VerificationPolicy`) | `tests/test_claim_receipt_guard.py::TestAdaptiveVerificationPolicy` |
| 台账被篡改后污染熔断 | 被改动账目支撑的失衡裁决误触发熔断 | 流式全链核验枚举全部失配序列；按裁决精确 `evidence_seq_ids` 交集传播 `TAINTED`；污染裁决在熔断对接处直接 `NO_TRIP`，不触碰断路器/版本；不相交作用域不受影响 | `src/pallet_load_ab/claim_receipt_guard/service.py` | `tests/test_claim_receipt_guard.py::TestTamperContainment` |
| 台账十倍增长的尾延迟/内存 | 全量加载或 `COUNT(PENDING)` 线性扫描使 p99 与 RSS 超翻倍 | 热路径仅走唯一索引点查与计数器元数据；链扫描 `fetchmany` 流式；内存只持有定长桶聚合与批窗口；子进程基准校验 10x 台账同负载 p99/RSS 比率 ≤ 2 | `src/pallet_load_ab/claim_receipt_guard/{store,scale_bench}.py` | `tests/test_claim_receipt_guard.py::TestScaleInvariant` |

## 4. 核心一致性与工程不变式

- **版本单调与传播一致性**：配置版本在 SQLite WAL 事务内严格递增，发布、熔断与回切均生成新 `config_hash` 并同步清理 `stack_ortho_matrix`、`damage_breaker_gate`、`ltl_ab_ledger` 的绑定缓存。
- **幂等与确定性重放**：相同 `unit_key`、`layer_salt` 与 `config_hash` 在单条和任意长度乱序批次下始终输出完全一致的实验分流方案；哈希链台账按顺序校验前后摘要，确保审计记录不可篡改。
- **理赔回执 exactly-once 与凭证化裁决**：同一 `claim_id` 在并发重传与进程重启补送下只计一份；首条有效回执先入账、后参与判定，裁决必须携带可独立核验的链锚点与统计指纹。
- **篡改隔离优先于熔断动作**：链核验发现的篡改序列按裁决证据精确传播污染；任何 `TAINTED` / `SUSPENDED` / 未授权 `PROVISIONAL` 裁决都不得触发断路器或版本隔离，干净作用域的裁决不受牵连。
- **规模线性可控**：回执摄入热路径不随台账规模做全表扫描或全量驻留；十倍台账、相同负载下 p99 尾延迟与峰值内存至多翻倍（基准自动化校验）。

## 5. 当前范围与运行边界

- 纯 Python 3.11 标准库离线运行，无第三方依赖与外部模型服务调用。
- 已知非目标范围：不包含三维装箱几何求解器或实时车联网 GPS 轨迹接入，专注配载推荐分流、护栏熔断与评估对账核心链条。
