# ──────────────────────────────────────────────
#  NSSA 443 · Network Lab — project commands
# ──────────────────────────────────────────────

SHELL     := /bin/bash
APP       := app.py
PORT      := 8501
PID_FILE  := .streamlit.pid
STREAMLIT := .venv/bin/streamlit

.PHONY: start stop restart status logs install test clean help

## ── Lifecycle ────────────────────────────────

start: ## Start the Streamlit app (background)
	@mkdir -p logs; \
	if [[ ! -x $(STREAMLIT) ]]; then \
		echo "ERROR: Streamlit is not installed. Run 'make install' first."; \
		exit 1; \
	fi; \
	if [[ -f $(PID_FILE) ]]; then \
		pid=$$(<$(PID_FILE)); \
		args=$$(ps -p "$$pid" -o args= 2>/dev/null || true); \
		if [[ "$$pid" =~ ^[0-9]+$$ ]] && kill -0 "$$pid" 2>/dev/null && [[ "$$(readlink /proc/$$pid/cwd 2>/dev/null)" == "$(CURDIR)" && "$$args" == *streamlit* && "$$args" == *"run $(APP)"* ]]; then \
			echo "OK: Already running (PID $$pid) -> http://127.0.0.1:$(PORT)"; \
			exit 0; \
		fi; \
		rm -f $(PID_FILE); \
	fi; \
	for pid in $$(pgrep -x streamlit 2>/dev/null || true); do \
		args=$$(ps -p "$$pid" -o args= 2>/dev/null || true); \
		if [[ "$$(readlink /proc/$$pid/cwd 2>/dev/null)" == "$(CURDIR)" && "$$args" == *"run $(APP)"* ]]; then \
			echo "$$pid" > $(PID_FILE); \
			echo "OK: Adopted running app (PID $$pid) -> http://127.0.0.1:$(PORT)"; \
			exit 0; \
		fi; \
	done; \
	if curl -fsS --max-time 1 "http://127.0.0.1:$(PORT)/healthz" >/dev/null 2>&1; then \
		echo "ERROR: Port $(PORT) is already serving an app that was not started by this Makefile."; \
		exit 1; \
	fi; \
	echo "Starting Streamlit on port $(PORT) ..."; \
	nohup setsid $(STREAMLIT) run $(APP) --server.port $(PORT) > logs/streamlit.log 2>&1 & \
		pid=$$!; \
		echo "$$pid" > $(PID_FILE); \
		for attempt in {1..30}; do \
			if curl -fsS --max-time 1 "http://127.0.0.1:$(PORT)/healthz" >/dev/null 2>&1; then \
				echo "OK: Running (PID $$pid) -> http://127.0.0.1:$(PORT)"; \
				exit 0; \
			fi; \
			if ! kill -0 "$$pid" 2>/dev/null; then \
				echo "ERROR: Streamlit exited during startup. See logs/streamlit.log."; \
				rm -f $(PID_FILE); \
				exit 1; \
			fi; \
			sleep 1; \
		done; \
		echo "ERROR: Streamlit did not become ready within 30 seconds. See logs/streamlit.log."; \
		kill -TERM -- "-$$pid" 2>/dev/null || true; \
		rm -f $(PID_FILE); \
		exit 1

stop: ## Stop the running app
	@if [[ ! -f $(PID_FILE) ]]; then \
		for pid in $$(pgrep -x streamlit 2>/dev/null || true); do \
			args=$$(ps -p "$$pid" -o args= 2>/dev/null || true); \
			if [[ "$$(readlink /proc/$$pid/cwd 2>/dev/null)" == "$(CURDIR)" && "$$args" == *"run $(APP)"* ]]; then \
				echo "$$pid" > $(PID_FILE); \
				break; \
			fi; \
		done; \
	fi; \
	if [[ ! -f $(PID_FILE) ]]; then \
		echo "App is not running."; \
		exit 0; \
	fi; \
	pid=$$(<$(PID_FILE)); \
	if [[ ! "$$pid" =~ ^[0-9]+$$ ]] || ! kill -0 "$$pid" 2>/dev/null; then \
		echo "App is not running; removed stale PID file."; \
		rm -f $(PID_FILE); \
		exit 0; \
	fi; \
	args=$$(ps -p "$$pid" -o args= 2>/dev/null || true); \
	if [[ "$$(readlink /proc/$$pid/cwd 2>/dev/null)" != "$(CURDIR)" || "$$args" != *streamlit* || "$$args" != *"run $(APP)"* ]]; then \
		echo "ERROR: PID $$pid is not this Streamlit app; refusing to stop it."; \
		exit 1; \
	fi; \
	echo "Stopping app (PID $$pid) ..."; \
	kill -TERM -- "-$$pid" 2>/dev/null || kill -TERM "$$pid" 2>/dev/null || true; \
	for attempt in {1..20}; do \
		state=$$(ps -p "$$pid" -o stat= 2>/dev/null || true); \
		if [[ -z "$$state" || "$$state" == Z* ]]; then break; fi; \
		sleep 0.5; \
	done; \
	state=$$(ps -p "$$pid" -o stat= 2>/dev/null || true); \
	if [[ -n "$$state" && "$$state" != Z* ]]; then \
		kill -KILL -- "-$$pid" 2>/dev/null || kill -KILL "$$pid" 2>/dev/null || true; \
	fi; \
	rm -f $(PID_FILE); \
	echo "OK: Stopped."

restart: stop start ## Restart the app

status: ## Check whether the app is running
	@if [[ -f $(PID_FILE) ]]; then \
		pid=$$(<$(PID_FILE)); \
		args=$$(ps -p "$$pid" -o args= 2>/dev/null || true); \
		state=$$(ps -p "$$pid" -o stat= 2>/dev/null || true); \
		if [[ "$$pid" =~ ^[0-9]+$$ ]] && [[ -n "$$state" && "$$state" != Z* ]] && [[ "$$(readlink /proc/$$pid/cwd 2>/dev/null)" == "$(CURDIR)" && "$$args" == *streamlit* && "$$args" == *"run $(APP)"* ]]; then \
			echo "OK: Running (PID $$pid) -> http://127.0.0.1:$(PORT)"; \
			exit 0; \
		fi; \
		rm -f $(PID_FILE); \
	fi; \
	echo "Not running."

logs: ## Tail the Streamlit log
	@tail -f logs/streamlit.log

## ── Dev helpers ──────────────────────────────

install: ## Install / sync project dependencies
	uv sync

test: ## Run the test suite
	uv run pytest

clean: ## Remove caches, logs and generated artifacts (preserves output/)
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	rm -rf .pytest_cache dist logs ansible/host_vars ansible/rendered
	rm -f .streamlit.pid ansible/inventory.yml ansible/manifest.json ansible/requirements.yaml

## ── Help ─────────────────────────────────────

help: ## Show this help
	@grep -E '^[a-z_-]+:.*##' $(MAKEFILE_LIST) | \
		awk -F ':.*## ' '{printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

.DEFAULT_GOAL := help
