#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
exec .venv/bin/python -m uvicorn arcade.server:create_production_app --factory --host 127.0.0.1 --port 8790 --no-access-log
