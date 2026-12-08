# 本地运行

当前项目为 Python 3.11 纯标准库工程（零第三方依赖），当前执行环境不提供 Docker，无需创建 `.venv`，也不要运行 `pip` / `uv install` 或 `docker compose`。

直接运行测试（0 秒启动）：

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

若当前环境已预装 `pytest`，也可直接运行：

```sh
PYTHONPATH=src python3 -m pytest -q
```

请优先使用仓库自带的 CLI 子命令（如 `demo`/`run`、`bench`、`fuzz`/`fault-replay`）进行终端探测、压测与对抗验证；启动服务时直接沿用 README 里的本地命令，去掉 `docker compose exec -T app`。

理赔回执护栏专项（对应需求：幂等入账、凭证化失衡判定、篡改隔离、自适应验账、十倍台账规模）：

```sh
PYTHONPATH=src python3 -m pallet_load_ab.cli receipts --input sample_data/claim_receipts.json
PYTHONPATH=src python3 -m pallet_load_ab.cli receipt-demo          # 16 项端到端断言
PYTHONPATH=src python3 -m pallet_load_ab.cli receipt-bench         # 1x vs 10x 台账 p99/RSS ≤ 2x
PYTHONPATH=src python3 -m pytest tests/test_claim_receipt_guard.py -q
```
