PYTHON ?= python3
SERVER_DIR ?= apps/server
COMPOSE := docker compose -f deploy/compose/docker-compose.yml

.PHONY: install test test-offline server-test integration-test web-build web-test web-check web-typecheck client-test client-typecheck client-integration core-test architecture-test package build up down restart logs status

install:
	$(PYTHON) -m pip install -e 'apps/server[test]'

test: test-offline

test-offline: server-test integration-test

server-test:
	@set -e; for file in "$(SERVER_DIR)"/tests/test_*.py; do \
	  $(PYTHON) -BI "$$file"; \
	done

integration-test:
	@set -e; for file in tests/integration/test_*.py tests/contracts/test_*.py; do \
	  $(PYTHON) -BI "$$file"; \
	done

client-test:
	npm test -w @quark-vod/sdk

client-typecheck:
	npm run typecheck -w @quark-vod/sdk -w @quark-vod/player -w @quark-vod/ui

client-integration:
	VOD_TEST_CLIENT_SDK=1 $(PYTHON) -BI tests/contracts/test_client_api.py

core-test:
	cargo test --manifest-path core/Cargo.toml --workspace --locked

architecture-test: client-typecheck client-test client-integration core-test

web-typecheck:
	npm run typecheck -w @quark-vod/admin

web-build:
	npm run build -w @quark-vod/admin

web-check:
	npm run check -w @quark-vod/admin

web-test:
	npm test -w @quark-vod/admin

package:
	$(PYTHON) -m build apps/server --outdir "$(CURDIR)/dist"

build:
	$(COMPOSE) build quark-vod

up:
	$(COMPOSE) up -d

down:
	$(COMPOSE) down

restart:
	$(COMPOSE) restart quark-vod

logs:
	$(COMPOSE) logs --tail 100 -f quark-vod

status:
	$(COMPOSE) ps

-include Makefile.homelab
