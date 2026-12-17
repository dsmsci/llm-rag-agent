SHELL := /bin/bash
.DEFAULT_GOAL := up

COMPOSE ?= docker compose
export GIT_COMMIT := $(shell git rev-parse --short HEAD 2>/dev/null || echo source)
VERSION := $(or $(CONFIG),baseline)
CONCURRENCY ?= 4
EXEC = $(COMPOSE) exec -T --user "$$(id -u):$$(id -g)" agent python -m
TEST_STACK = $(COMPOSE) -p nimbusdesk-contract --profile test

.PHONY: env up health seed rebuild-memory test release-check eval load down clean

env:
	python3 scripts/init_env.py $(if $(CONFIG),--config "$(CONFIG)")

up: env
	$(COMPOSE) up --build --wait --wait-timeout 1800

health:
	$(EXEC) nimbus.client health

seed:
	$(COMPOSE) exec -T agent python -m nimbus.seed

rebuild-memory:
	$(COMPOSE) exec -T agent python -m nimbus.seed --rebuild-memory

test: env
	@set -eo pipefail; \
	  $(TEST_STACK) build tests; \
	  trap '$(TEST_STACK) down --volumes' EXIT; \
	  $(TEST_STACK) up --wait --wait-timeout 120 test-db; \
	  $(TEST_STACK) run --rm --no-deps -T tests 2>&1 | tee results/tests.txt; \
	  printf 'Passed on revision %s\n' "$(GIT_COMMIT)" >> results/tests.txt

ifneq (,$(wildcard reports/evidence/*))
	$(COMPOSE) run --rm --build --no-deps -T agent python -m nimbus.bench.report --check
endif

release-check: test

eval:
	$(EXEC) nimbus.evaluate --config "$(VERSION)"

load:
	$(EXEC) nimbus.bench.load --config "$(VERSION)" --concurrency "$(CONCURRENCY)"
	$(EXEC) nimbus.bench.report --load-config "$(VERSION)"

down:
	$(COMPOSE) down

clean:
	$(COMPOSE) down --volumes
	$(TEST_STACK) down --volumes
