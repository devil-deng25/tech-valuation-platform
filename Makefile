.PHONY: help setup data etl test lint dq goldens api perf ac02 ac03 ac06 check docker clean
PYTHON ?= .venv/bin/python
PIP ?= .venv/bin/pip

help:
	@echo "make setup    创建 venv 并安装依赖（含开发依赖）"
	@echo "make data     离线复现数据层：refresh_lpr → DQ → clean（不联网）"
	@echo "make etl      定时 ETL 同款：联网抓取 LPR 快照 → DQ 严格门禁 → 可复现校验"
	@echo "make goldens  重生成黄金用例（数据版本变更后必须执行）"
	@echo "make test     全量 pytest"
	@echo "make lint     ruff 静态检查"
	@echo "make dq       DQ 严格门禁（存在未豁免 high 级问题时失败）"
	@echo "make perf     AC-05 压测（默认 500 次 / 50 并发）"
	@echo "make ac02     AC-02 故障演练（进程级 14 类 × 3 次，含 SIGKILL）"
	@echo "make ac03     AC-03 反思演练（10 类 × 3 变体 + 63 组误报检查）"
	@echo "make ac06     AC-06 端到端演练（真实浏览器 20 轮，纯表单 + 报告渲染）"
	@echo "make check    lint + dq + test（CI 同款）"
	@echo "make api      本地启动 API（http://127.0.0.1:8000/docs）"
	@echo "make docker   构建并拉起容器（需 docker compose）"

setup:
	python3 -m venv .venv
	$(PIP) install -q --upgrade pip
	$(PIP) install -q -e packages/engine -e services/api
	$(PIP) install -q "pytest>=8" "httpx>=0.27" "ruff>=0.6"

data:
	$(PYTHON) scripts/refresh_lpr.py
	$(PYTHON) scripts/run_dq_pipeline.py --strict

etl:
	$(PYTHON) scripts/refresh_lpr.py --fetch
	$(PYTHON) scripts/run_dq_pipeline.py --strict
	$(PYTHON) scripts/check_data_reproducible.py

goldens:
	$(PYTHON) scripts/generate_golden_cases.py

test:
	$(PYTHON) -m pytest -p no:warnings

lint:
	$(PYTHON) -m ruff check .

dq:
	$(PYTHON) scripts/run_dq_pipeline.py --strict

perf:
	$(PYTHON) scripts/perf_ac05.py --total 500 --concurrency 50 --workers 1

ac02:
	$(PYTHON) scripts/ac02_fault_injection.py --trials 3

ac03:
	$(PYTHON) scripts/ac03_reflection.py

ac06:
	$(PYTHON) scripts/e2e_ac06.py --trials 20

check: lint data test
	@echo "✅ lint + data + tests 全部通过"

api:
	PYTHONPATH=services/api $(PYTHON) -m uvicorn app.main:app --reload --port 8000

docker:
	docker compose up --build

clean:
	rm -rf .pytest_cache .ruff_cache **/__pycache__ var/*.db var/*.db-wal var/*.db-shm
