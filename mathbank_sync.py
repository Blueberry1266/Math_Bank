"""Local, explicitly configured GitHub backup for MathBank."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

CONFIG_NAME = ".mathbank-sync.json"
LOCAL_DIR = ".mathbank-local"
SOURCE_PATHS = (
    "Math_Bank.py", "mathbank_sync.py", "mathbank_runtime.py",
    "mathbank_environment.py", "install_mathbank.py", "start_mathbank.py",
    "requirements.txt", "tex-requirements.txt", "README.md", ".gitignore",
    "Install.command", "Start.command", "Install.bat", "Start.bat", "static", "tests",
)
DATA_PATHS = ("mathbank.sqlite3", "uploads")


class SyncError(RuntimeError):
    pass


@dataclass
class SyncResult:
    ok: bool
    enabled: bool
    message: str
    committed: bool = False


def _git(root: Path, *args: str, check: bool = True, timeout: int = 90):
    env = os.environ.copy()
    env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o ConnectTimeout=15")
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args], env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=False,
        )
    except FileNotFoundError as exc:
        raise SyncError("未找到 Git。请先安装 Git，再配置 GitHub 同步。") from exc
    except subprocess.TimeoutExpired as exc:
        raise SyncError("GitHub 连接超时。本地内容仍已保存，可在联网后重试。") from exc
    if check and result.returncode:
        detail = (result.stderr or result.stdout).strip()[-1800:]
        raise SyncError(detail or "Git 操作失败，本地内容仍已保存。")
    return result


def validate_github_url(url: str) -> str:
    url = url.strip()
    patterns = (
        r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/?",
        r"git@github\.com:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+",
    )
    if not any(re.fullmatch(pattern, url) for pattern in patterns):
        raise SyncError("请使用不含密码或令牌的 github.com HTTPS 或 SSH 仓库地址。")
    return url.rstrip("/")


def _atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(path)


def load_config(root: Path) -> Optional[dict]:
    path = root / CONFIG_NAME
    if not path.exists():
        return None
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("Expected an object")
        if config.get("enabled") is not True:
            return None
        validate_github_url(config["url"])
        if not isinstance(config["branch"], str) or not config["branch"]:
            raise ValueError("Missing branch")
        return config
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SyncError("本机 GitHub 同步配置损坏，请重新运行 connect 命令。") from exc


def _repo_root(root: Path) -> None:
    result = _git(root, "rev-parse", "--show-toplevel", check=False)
    if result.returncode or Path(result.stdout.strip()).resolve() != root.resolve():
        raise SyncError("当前项目尚未关联本地 Git 仓库，请先运行 connect 命令。")


def connect_github(root: Path, url: str, branch: Optional[str] = None,
                   name: Optional[str] = None, email: Optional[str] = None) -> str:
    """Attach existing remote history without replacing local files or pushing."""
    root = root.resolve()
    url = validate_github_url(url)
    advertised = _git(root, "ls-remote", "--symref", url, "HEAD")
    if branch is None:
        branch = "main"
        for line in advertised.stdout.splitlines():
            if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD"):
                branch = line.split("\t", 1)[0].removeprefix("ref: refs/heads/")
                break
    _git(root, "check-ref-format", "--branch", branch)
    existing = _git(root, "rev-parse", "--show-toplevel", check=False)
    if existing.returncode == 0:
        _repo_root(root)
        if _git(root, "diff", "--cached", "--quiet", check=False).returncode:
            raise SyncError("仓库中已有暂存的修改。请先处理这些修改，再连接自动同步。")
        current_remote = _git(root, "remote", "get-url", "origin", check=False)
        if current_remote.returncode == 0 and current_remote.stdout.strip() != url:
            raise SyncError("现有 origin 指向其他仓库；未更改它，请先确认仓库地址。")
    else:
        _git(root, "init", "-b", branch)
        current_remote = _git(root, "remote", "get-url", "origin", check=False)
    if current_remote.returncode:
        _git(root, "remote", "add", "origin", url)
    if name:
        _git(root, "config", "--local", "user.name", name)
    if email:
        _git(root, "config", "--local", "user.email", email)
    for setting in ("user.name", "user.email"):
        if not _git(root, "config", "--get", setting, check=False).stdout.strip():
            raise SyncError("请先设置 Git 提交姓名和邮箱，或在 connect 命令中传入 --name 和 --email。")
    head = _git(root, "rev-parse", "--verify", "HEAD", check=False)
    remote_branch = _git(root, "ls-remote", "--heads", "origin", "refs/heads/" + branch)
    if remote_branch.stdout.strip():
        _git(root, "fetch", "origin", "+refs/heads/" + branch + ":refs/remotes/origin/" + branch)
        if head.returncode:
            # A new local repository adopts history; --mixed leaves every working file intact.
            _git(root, "symbolic-ref", "HEAD", "refs/heads/" + branch)
            _git(root, "reset", "--mixed", "refs/remotes/origin/" + branch)
    if _git(root, "symbolic-ref", "--short", "HEAD").stdout.strip() != branch:
        raise SyncError("当前分支与目标分支不同；请先切换分支，再配置同步。")
    # Ignore this machine's opt-in even before the project's .gitignore is committed.
    git_dir = Path(_git(root, "rev-parse", "--absolute-git-dir").stdout.strip())
    excludes = git_dir / "info" / "exclude"
    excludes.parent.mkdir(parents=True, exist_ok=True)
    text = excludes.read_text(encoding="utf-8") if excludes.exists() else ""
    for pattern in ("/" + CONFIG_NAME, "/" + LOCAL_DIR + "/"):
        if pattern not in text.splitlines():
            text += "\n" + pattern + "\n"
    excludes.write_text(text, encoding="utf-8")
    _atomic_json(root / CONFIG_NAME, {
        "enabled": True, "url": url, "branch": branch, "include_data": True,
    })
    return "已在本机启用退出同步。首次保存并退出时会提交并推送到 " + url


def _paths_to_stage(root: Path, include_data: bool) -> list[str]:
    tracked = _git(root, "ls-files", "-z").stdout.split("\0")
    scopes = SOURCE_PATHS + (DATA_PATHS if include_data else ())
    paths = []
    for scope in scopes:
        if (root / scope).exists() or any(p == scope or p.startswith(scope + "/") for p in tracked):
            paths.append(scope)
    return paths


def _check_sizes(root: Path, scopes: list[str]) -> None:
    for scope in scopes:
        path = root / scope
        entries = path.rglob("*") if path.is_dir() else [path]
        for entry in entries:
            if entry.is_file() and not entry.is_symlink() and entry.stat().st_size > 100 * 1024 * 1024:
                raise SyncError("文件超过 GitHub 普通仓库的单文件限制：" + str(entry.relative_to(root)))


def _checkpoint_database(root: Path) -> None:
    database = root / "mathbank.sqlite3"
    if database.exists():
        connection = sqlite3.connect(str(database), timeout=15)
        try:
            busy, _, _ = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if busy:
                raise SyncError("题库仍被其他进程使用；本次未上传，请关闭其他实例后重试。")
        finally:
            connection.close()


def sync_to_github(root: Path) -> SyncResult:
    root = root.resolve()
    committed = False
    staged_by_us = False
    lock = None
    had_head = False
    try:
        config = load_config(root)
        if config is None:
            return SyncResult(True, False, "内容已保存在这台电脑上；本机尚未启用 GitHub 同步。")
        state = root / LOCAL_DIR
        state.mkdir(exist_ok=True)
        lock = state / "sync.lock"
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise SyncError("另一次同步正在进行，或上次同步被强制终止。请检查后重试。") from exc
        os.close(fd)
        _repo_root(root)
        if _git(root, "remote", "get-url", "origin").stdout.strip() != config["url"]:
            raise SyncError("origin 地址与本机配置不一致；未向新的地址上传。请重新运行 connect。")
        branch = config["branch"]
        if _git(root, "symbolic-ref", "--short", "HEAD").stdout.strip() != branch:
            raise SyncError("当前 Git 分支已改变，请切回配置的分支后重试。")
        git_dir = Path(_git(root, "rev-parse", "--absolute-git-dir").stdout.strip())
        if any((git_dir / name).exists() for name in ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD")):
            raise SyncError("Git 有尚未完成的合并操作，请处理后再同步。")
        if _git(root, "diff", "--cached", "--quiet", check=False).returncode:
            raise SyncError("仓库中已有手动暂存的修改。本次未自动提交，请先处理后重试。")
        had_head = _git(root, "rev-parse", "--verify", "HEAD", check=False).returncode == 0
        remote = _git(root, "ls-remote", "--heads", "origin", "refs/heads/" + branch)
        if remote.stdout.strip():
            _git(root, "fetch", "origin", "+refs/heads/" + branch + ":refs/remotes/origin/" + branch)
            if not had_head or _git(root, "merge-base", "--is-ancestor", "refs/remotes/origin/" + branch, "HEAD", check=False).returncode:
                raise SyncError("GitHub 上有本机尚未包含的更新。已保留本地内容；请先处理远端更新后重试。")
        scopes = _paths_to_stage(root, config.get("include_data", True))
        _check_sizes(root, scopes)
        if config.get("include_data", True):
            _checkpoint_database(root)
        if scopes:
            staged_by_us = True
            _git(root, "add", "--all", "--", *scopes)
        if _git(root, "diff", "--cached", "--quiet", check=False).returncode:
            message = "MathBank save " + datetime.now().astimezone().isoformat(timespec="seconds")
            _git(root, "commit", "-m", message)
            committed = True
        staged_by_us = False
        if not had_head and not committed:
            return SyncResult(True, True, "没有需要上传的内容。")
        # A normal push also retries commits retained after a previous network failure.
        _git(root, "push", "--set-upstream", "origin", "HEAD:refs/heads/" + branch)
        result = SyncResult(True, True, "本地内容已保存，GitHub 已更新。", committed)
    except (SyncError, OSError, sqlite3.Error) as exc:
        if staged_by_us:
            if had_head:
                _git(root, "reset", "--mixed", "HEAD", check=False)
            else:
                _git(root, "rm", "--cached", "-r", "--ignore-unmatch", ".", check=False)
        result = SyncResult(False, True, "本地内容已保留，GitHub 更新未完成：\n" + str(exc), committed)
    finally:
        if lock is not None:
            # Only remove a lock this invocation actually acquired.
            if 'fd' in locals():
                lock.unlink(missing_ok=True)
    try:
        _atomic_json(root / LOCAL_DIR / "sync-status.json", {
            **asdict(result), "time": datetime.now().astimezone().isoformat(),
        })
    except OSError:
        pass
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="MathBank 本机 GitHub 同步配置")
    sub = parser.add_subparsers(dest="command", required=True)
    connect = sub.add_parser("connect", help="关联仓库并只在本机启用同步")
    connect.add_argument("url")
    connect.add_argument("--branch")
    connect.add_argument("--name")
    connect.add_argument("--email")
    sub.add_parser("status")
    sub.add_parser("sync")
    sub.add_parser("disable")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    try:
        if args.command == "connect":
            print(connect_github(root, args.url, args.branch, args.name, args.email))
        elif args.command == "disable":
            (root / CONFIG_NAME).unlink(missing_ok=True)
            print("已关闭本机自动同步。")
        elif args.command == "sync":
            result = sync_to_github(root)
            print(result.message)
            return 0 if result.ok else 1
        else:
            config = load_config(root)
            print(json.dumps(config, ensure_ascii=False, indent=2) if config else "本机未启用自动同步。")
        return 0
    except SyncError as exc:
        print("配置未完成：" + str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
