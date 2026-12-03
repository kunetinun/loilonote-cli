#!/usr/bin/env bash
# Wrapper script for loilonote CLI (macOS / Linux)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PYTHONIOENCODING=utf-8
python3 "$SCRIPT_DIR/loilonote.py" "$@"