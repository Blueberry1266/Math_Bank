"""Locate TeX without requiring a global PATH change."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path


def tool_environment(root: Path) -> dict:
    env = os.environ.copy()
    directories = []
    settings = root / ".mathbank-local" / "environment.json"
    if settings.exists():
        try:
            configured = json.loads(settings.read_text(encoding="utf-8")).get("tex_bin")
            if configured:
                directories.append(Path(configured))
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    home = Path.home()
    bases = [home / "Library" / "TinyTeX", home / ".TinyTeX"]
    for key in ("APPDATA", "LOCALAPPDATA", "ProgramData"):
        if env.get(key):
            bases.append(Path(env[key]) / "TinyTeX")
    for base in bases:
        if (base / "bin").is_dir():
            directories.extend(sorted((base / "bin").iterdir()))
    directories.append(Path("/Library/TeX/texbin"))
    prefixes = [str(path) for path in directories if path.is_dir()]
    env["PATH"] = os.pathsep.join(prefixes + [env.get("PATH", "")])
    return env


def find_tool(name: str, root: Path):
    return shutil.which(name, path=tool_environment(root)["PATH"])
