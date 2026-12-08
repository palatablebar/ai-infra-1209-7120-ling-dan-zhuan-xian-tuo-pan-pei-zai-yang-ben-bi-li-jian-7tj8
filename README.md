> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# pallet_load_ab · 零担专线托盘配载推荐正交分流与货损理赔率熔断引擎

`pallet_load_ab` 面向零担（LTL）专线配载调度场景，提供纯 Python 3.11 标准库实现的确定性正交实验分流、互斥域优先级仲裁、SRM 卡方检验、Welford 货损理赔率监控、校准自由能 OOD 拒识熔断、装载率提升评估以及 SQLite WAL 事务版本注册与哈希链台账功能。

## 核心子系统

- `pallet_req_router`：零担托盘配载请求规范化解析与 SHA-256 盐值确定性哈希分桶（支持单条与混长短拼批一致分流）。
- `stack_ortho_matrix`：正交实验层与互斥实验域管理，显式优先级顺序无关仲裁、UTC 半开区间 `[start, end)` 重叠校验，以及基于 `Decimal` 最大余额法精确守恒 `10000` 基点分配，绑定 `config_hash` 缓存。
- `srm_claim_monitor`：样本比例失衡（SRM）Pearson 卡方检验与 Welford 单趟在线均值方差归约，防范大常数偏移灾难性抵消与零方差除零。
- `damage_breaker_gate`：货损理赔率与挤压破损率护栏状态机（`CLOSED` / `HALF_OPEN` / `OPEN`），使用极值平移 LogSumExp/Softmax 稳定处理极端风险分值，并基于温度校准与自由能门限拒识 OOD 异常流量，绑定 `config_hash` 缓存。
- `freight_uplift_eval`：评估各分流桶的车厢装载率提升（Uplift）、95% 置信区间与货损指标，显式区分空样本桶与零理赔桶。
- `pallet_exp_registry`：基于 SQLite WAL `BEGIN IMMEDIATE` 事务乐观锁管理实验版本发布、熔断与回切，更新 `config_hash` 并广播失效下游三模块缓存。
- `ltl_ab_ledger`：SHA-256 哈希链审计台账，绑定 `config_hash` 缓存，支持整链完整性核验与 `fsync + os.replace` 原子 JSON 导出。
- `claim_receipt_guard`：专线理赔回执护栏。以 `claim_id` 为幂等键做并发重传/重启补送 exactly-once 入账（SQLite `UNIQUE` 索引 + 进程锁 + 持久化链头），首条有效回执同事务写入哈希链与增量桶统计并立即参与 SRM 失衡判定；裁决携带序列区间、链头哈希与统计指纹等凭证。内置自适应验账策略（`CONFIRMED` 内联核验 / `PROVISIONAL` 暂发判定 / `SUSPENDED` 暂停采信），流式全链核验精确定位被篡改序列并按证据交集污染历史与新裁决，受污染裁决 `trip_allowed=False` 且无法触发熔断，互不相交的干净作用域仍可正常熔断。热路径 O(1)、链扫描分批流式，台账十倍时 p99 尾延迟与峰值内存实测均不超过 2 倍（`cli receipt-bench`）。
- `pallet_oos_probe`：离线校验多组正交分流批不变性、OOD 拒判率及空桶/零理赔桶安全评估。

## 快速运行

### 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 运行 CLI 子命令

```bash
PYTHONPATH=src python3 -m pallet_load_ab.cli demo
PYTHONPATH=src python3 -m pallet_load_ab.cli degraded
PYTHONPATH=src python3 -m pallet_load_ab.cli assign --input sample_data/pallet_ab_requests.json
PYTHONPATH=src python3 -m pallet_load_ab.cli breaker --input sample_data/claim_guardrail_dirty.json
PYTHONPATH=src python3 -m pallet_load_ab.cli eval --input sample_data/pallet_oos_cases.json --mode probe
PYTHONPATH=src python3 -m pallet_load_ab.cli receipts --input sample_data/claim_receipts.json
PYTHONPATH=src python3 -m pallet_load_ab.cli receipt-demo
PYTHONPATH=src python3 -m pallet_load_ab.cli receipt-bench
```

`receipts` 读取的样例包含 60 条与 5000/3000/2000 基点精确匹配的有效回执及 6 条重传，输出 `accepted=60 / duplicates=6 / rejected=0` 与 `BALANCED CONFIRMED` 凭证化裁决；`receipt-demo` 串联幂等、失衡、篡改定位、污染裁决禁止熔断、干净作用域恢复熔断、暂发/暂停策略与重启补送全链路（16 项断言）。

### 启动 HTTP JSON API（容器端口 8000 / 宿主机映射 19620）

```bash
PYTHONPATH=src python3 -m pallet_load_ab.server --host 0.0.0.0 --port 8000
```

主要接口：
- `GET /healthz`、`GET /routes`
- `POST /api/ab/assign`、`POST /api/ab/guardrail`、`POST /api/ab/trip`
- `GET /api/exp/state`、`POST /api/exp/publish`、`POST /api/exp/rollback`
- `POST /api/eval/uplift`、`GET /api/ledger/chain`
- `POST /api/ab/receipts/ingest`、`POST /api/ab/receipts/adjudicate`、`POST /api/ab/receipts`
- `GET /api/ledger/receipt-chain`、`POST /api/ledger/receipt-verify`

### Docker Compose 启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:19620/healthz
docker compose down --remove-orphans
```

## 文档索引

- [系统设计文档](docs/DESIGN.md)
- [数据契约与算法规范](docs/SPEC.md)
