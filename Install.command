#!/bin/sh
set -eu
cd "$(dirname "$0")"
for executable in python3.13 python3.12 python3.11 python3.10 python3; do
    if command -v "$executable" >/dev/null 2>&1; then
        exec "$executable" install_mathbank.py "$@"
    fi
done
echo "请先安装 Python 3.11 或更新版本。"
exit 1
