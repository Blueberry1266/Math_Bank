"""Start using this project's virtual environment and configured TeX tools."""
from __future__ import annotations

import argparse
import os
import runpy
import sys
from pathlib import Path

from mathbank_environment import tool_environment


def main() -> int:
    root = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="启动 MathBank")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--port", type=int, default=5000)
    args = parser.parse_args()
    environment = tool_environment(root)
    if args.no_browser:
        environment["MATHBANK_NO_BROWSER"] = "1"
    if not 0 <= args.port <= 65535:
        parser.error("端口号必须在 0 到 65535 之间。")
    environment["MATHBANK_PORT"] = str(args.port)
    venv_dir = root / ".venv"
    python = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.exists():
        print("请先运行 install_mathbank.py 安装项目依赖。", file=sys.stderr)
        return 1
    if Path(sys.prefix).resolve() != venv_dir.resolve():
        os.execve(str(python), [str(python), str(Path(__file__)), *sys.argv[1:]], environment)
    os.environ.update(environment)
    try:
        import flask
    except ImportError:
        print("Python 依赖未安装完整，请重新运行 install_mathbank.py。", file=sys.stderr)
        return 1
    os.chdir(root)
    runpy.run_path(str(root / "Math_Bank.py"), run_name="__main__")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
