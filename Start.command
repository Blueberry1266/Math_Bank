#!/bin/sh
set -eu
cd "$(dirname "$0")"
if [ -x .venv/bin/python ]; then
    exec .venv/bin/python start_mathbank.py "$@"
fi
echo "请先运行 Install.command。"
exit 1
