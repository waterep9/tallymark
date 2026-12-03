PY ?= .venv/Scripts/python.exe
PORT ?= 8080
DB ?= data/tallymark.db

.PHONY: help install test lint run seed settle reconcile bench scenarios docker-build docker-up clean

help:
	@echo "install     创建虚拟环境并安装依赖"
	@echo "test        运行全部单元/集成测试"
	@echo "lint        pyflakes 静态检查"
	@echo "seed        写入演示数据（账户/计量项/价目表/事件）"
	@echo "run         启动 HTTP 服务（含后台 worker）"
	@echo "settle      结算上月账期"
	@echo "reconcile   对上月账期做三方对账"
	@echo "bench       基础压测"
	@echo "scenarios   故障与并发演练"

install:
	python -m venv .venv
	$(PY) -m pip install --proxy "" -e ".[dev]"

test:
	$(PY) -m pytest tests

lint:
	$(PY) -m pyflakes src tests scripts

seed:
	$(PY) -m tallymark.cli --db $(DB) seed

run:
	$(PY) -m tallymark.cli --db $(DB) serve --port $(PORT)

settle:
	$(PY) -m tallymark.cli --db $(DB) settle

reconcile:
	$(PY) -m tallymark.cli --db $(DB) reconcile

bench:
	$(PY) scripts/bench.py --base-url http://127.0.0.1:$(PORT)

scenarios:
	$(PY) scripts/scenarios.py --base-url http://127.0.0.1:$(PORT)

docker-build:
	docker compose build

docker-up:
	docker compose up -d
