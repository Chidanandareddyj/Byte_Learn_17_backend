#!/bin/bash
set -e
export PORT=${PORT:-8000}
# Single process: the in-process FIFO queue cannot be shared across --workers.
exec uvicorn main:app --host 0.0.0.0 --port "$PORT"
