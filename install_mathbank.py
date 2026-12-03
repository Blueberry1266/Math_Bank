"""Install Python dependencies and TeX, then test the actual MathBank preamble."""
from __future__ import annotations

import argparse
import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import venv
from pathlib import Path

from mathbank_environment import find_tool, tool_environment

ROOT = Path(__file__).resolve().parent
UNIX_INSTALLER = "https://tinytex.yihui.org/install-bin-unix.sh"
WINDOWS_INSTALLER = "https://tinytex.yihui.org/install-bin-windows.bat"


def run(command, env=None, cwd=None, timeout=None):
    print("运行：" + subprocess.list2cmdline([str(arg) for arg in command]), flush=True)
    subprocess.run([str(arg) for arg in command], env=env, cwd=cwd,
                   check=True, timeout=timeout)


def preamble_from_source(root: Path) -> str:
    tree = ast.parse((root / "Math_Bank.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "_latex_shared_preamble":
            for statement in node.body:
                if isinstance(statement, ast.Return):
                    # The literal package/macro preamble is followed by generated
                    # theorem definitions. Read the static prefix without importing
                    # the app, which would create or migrate its database.
                    value_node = statement.value
                    while isinstance(value_node, ast.BinOp) and isinstance(value_node.op, ast.Add):
                        value_node = value_node.left
                    value = ast.literal_eval(value_node)
                    if isinstance(value, str):
                        return value
    raise RuntimeError("没有找到当前程序的 LaTeX 宏包定义，未进行安装验证。")


def compile_test(root: Path, engine: str) -> tuple[bool, str]:
    local = root / ".mathbank-local"
    local.mkdir(exist_ok=True)
    document = (
        r"\documentclass[11pt,a4paper]{ctexart}" + "\n" + preamble_from_source(root)
        + "\n" + r"\begin{document}MathBank 安装测试：$\int_0^1 x^2\,dx=\frac13$."
        + r"\begin{tcolorbox}[breakable]中文、数学公式和 PDF 导出环境正常。\end{tcolorbox}"
        + r"\begin{tikzpicture}\begin{axis}\addplot {x^2};\end{axis}\end{tikzpicture}"
        + r"\end{document}" + "\n"
    )
    with tempfile.TemporaryDirectory(prefix="tex-check-", dir=local) as temporary:
        directory = Path(temporary)
        (directory / "check.tex").write_text(document, encoding="utf-8")
        result = subprocess.run(
            [engine, "-interaction=nonstopmode", "-halt-on-error", "-no-shell-escape", "check.tex"],
            cwd=directory, env=tool_environment(root), capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=120,
        )
        output = result.stdout + "\n" + result.stderr
        (local / "installation-tex.log").write_text(output, encoding="utf-8")
        return result.returncode == 0 and (directory / "check.pdf").exists(), output[-2500:]


def download_installer(url: str, destination: Path) -> None:
    try:
        with urllib.request.urlopen(url, timeout=60) as response, destination.open("wb") as output:
            shutil.copyfileobj(response, output)
    except Exception:
        curl = shutil.which("curl")
        if curl is None:
            raise RuntimeError("安装程序下载失败，请检查网络连接和 Python 的 HTTPS 证书。")
        run([curl, "--fail", "--location", "--show-error", "--output", destination, url], timeout=120)


def install_tinytex(root: Path) -> None:
    env = tool_environment(root)
    env["TINYTEX_INSTALLER"] = "TinyTeX-1"
    with tempfile.TemporaryDirectory(prefix="mathbank-tinytex-") as temporary:
        directory = Path(temporary)
        if os.name == "nt":
            installer = directory / "install-bin-windows.bat"
            download_installer(WINDOWS_INSTALLER, installer)
            run(["cmd.exe", "/d", "/c", str(installer)], cwd=directory, env=env)
        else:
            installer = directory / "install-bin-unix.sh"
            download_installer(UNIX_INSTALLER, installer)
            # The launcher locates TeX itself, so global PATH changes are unnecessary.
            run(["sh", installer, "--no-path"], cwd=directory, env=env)


def run_tlmgr(root: Path, manager: str, *args: str) -> None:
    command = [manager, *args]
    if os.name == "nt" and manager.lower().endswith((".bat", ".cmd")):
        command = ["cmd.exe", "/d", "/c", *command]
    run(command, env=tool_environment(root))


def ensure_tex(root: Path) -> str:
    engine = find_tool("xelatex", root)
    if engine:
        ok, _ = compile_test(root, engine)
        if ok:
            print("已有 XeLaTeX 通过编译检查，直接使用。")
            return engine
    manager = find_tool("tlmgr", root)
    if engine is None and manager is None:
        print("未找到 TeX 环境，开始安装官方 TinyTeX。首次安装需要联网。")
        install_tinytex(root)
        manager = find_tool("tlmgr", root)
    if manager is None:
        raise RuntimeError("已有 XeLaTeX 未通过编译检查，且未找到 tlmgr。请修复现有 TeX 环境后重试。")
    packages = []
    for line in (root / "tex-requirements.txt").read_text(encoding="utf-8").splitlines():
        value = line.split("#", 1)[0].strip()
        if value:
            packages.append(value)
    run_tlmgr(root, manager, "update", "--self")
    run_tlmgr(root, manager, "install", *packages)
    engine = find_tool("xelatex", root)
    if engine is None:
        raise RuntimeError("安装后仍未找到 XeLaTeX。请检查 TinyTeX 安装输出。")
    ok, detail = compile_test(root, engine)
    if not ok:
        raise RuntimeError("LaTeX 编译检查未通过，详情见 .mathbank-local/installation-tex.log：\n" + detail)
    return engine


def main() -> int:
    parser = argparse.ArgumentParser(description="安装 MathBank 的 Python 和 LaTeX 依赖")
    parser.add_argument("--python-only", action="store_true", help="只安装 Python 依赖")
    parser.add_argument("--github", help="在这台电脑上关联并启用指定 GitHub 仓库的退出同步")
    parser.add_argument("--name", help="Git 提交姓名（仅写入本地仓库）")
    parser.add_argument("--email", help="Git 提交邮箱（仅写入本地仓库）")
    args = parser.parse_args()
    if sys.version_info < (3, 9):
        print("请先安装 Python 3.9 或更新版本，建议使用 Python 3.11 或更新版本。")
        return 1
    try:
        venv_dir = ROOT / ".venv"
        python = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if not python.exists():
            print("创建项目专用 Python 环境……", flush=True)
            venv.EnvBuilder(with_pip=True).create(venv_dir)
        run([python, "-m", "pip", "install", "-r", ROOT / "requirements.txt"])
        if not args.python_only:
            engine = ensure_tex(ROOT)
            local = ROOT / ".mathbank-local"
            local.mkdir(exist_ok=True)
            (local / "environment.json").write_text(
                json.dumps({"tex_bin": str(Path(engine).parent)}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        if args.github:
            from mathbank_sync import connect_github
            print(connect_github(ROOT, args.github, name=args.name, email=args.email))
        print("安装完成。启动命令：", flush=True)
        print(subprocess.list2cmdline([str(python), str(ROOT / "start_mathbank.py")]))
        return 0
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print("安装未完成：" + str(exc), file=sys.stderr)
        print("已经安装的部分会保留；修复问题后可以重新运行此脚本。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
