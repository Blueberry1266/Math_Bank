from __future__ import annotations

import html
import io
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
import urllib.request
from datetime import datetime
from pathlib import Path

from flask import (
    Flask,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    url_for,
)
from jinja2 import DictLoader
from werkzeug.utils import secure_filename

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "mathbank.sqlite3"
UPLOAD_DIR = BASE_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)

# ---------------------------- offline web assets ----------------------------

STATIC_DIR = BASE_DIR / "static"
VENDOR_DIR = STATIC_DIR / "vendor"
BOOTSTRAP_LOCAL = VENDOR_DIR / "bootstrap" / "bootstrap.min.css"
MATHJAX_LOCAL = VENDOR_DIR / "mathjax" / "tex-svg-full.js"

BOOTSTRAP_URL = "https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css"
MATHJAX_URL = "https://cdn.jsdelivr.net/npm/mathjax@3.2.2/es5/tex-svg-full.js"


def _download_asset(url: str, destination: Path) -> bool:
    """Download an asset once. Existing local files are never downloaded again."""
    if destination.exists() and destination.stat().st_size > 0:
        return True

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".tmp")
    try:
        # First try Python itself.
        with urllib.request.urlopen(url, timeout=15) as response, temporary.open("wb") as f:
            shutil.copyfileobj(response, f)
        temporary.replace(destination)
        return True
    except Exception:
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass

    # macOS includes curl, and this fallback also helps Python installations
    # whose certificate store is not configured correctly.
    try:
        result = subprocess.run(
            ["curl", "-L", "--fail", "--silent", "--show-error", url, "-o", str(temporary)],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
        if result.returncode == 0 and temporary.exists() and temporary.stat().st_size > 0:
            temporary.replace(destination)
            return True
    except Exception:
        pass

    try:
        if temporary.exists():
            temporary.unlink()
    except OSError:
        pass
    return False


def ensure_offline_assets() -> None:
    """Cache browser dependencies locally on the first online launch."""
    bootstrap_ok = _download_asset(BOOTSTRAP_URL, BOOTSTRAP_LOCAL)
    mathjax_ok = _download_asset(MATHJAX_URL, MATHJAX_LOCAL)
    if not (bootstrap_ok and mathjax_ok):
        missing = []
        if not bootstrap_ok:
            missing.append("Bootstrap")
        if not mathjax_ok:
            missing.append("MathJax")
        print(
            "[MathBank] Offline assets not fully cached: " + ", ".join(missing)
            + ". Start the program once while connected to the internet; it will retry automatically."
        )


ensure_offline_assets()

app = Flask(__name__)
app.secret_key = os.environ.get("MATHBANK_SECRET", "dev-secret-change-me")
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024

ALLOWED_IMAGES = {"png", "jpg", "jpeg", "gif", "webp", "pdf"}
INCLUDEGRAPHICS_RE = re.compile(
    r"\\includegraphics(?:\[(?P<options>[^\]]*)\])?\{(?P<path>[^}]+)\}"
)


# ---------------------------- database ----------------------------

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    schema = r"""
    CREATE TABLE IF NOT EXISTS sources (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        description TEXT NOT NULL DEFAULT ''
    );

    CREATE TABLE IF NOT EXISTS problem_types (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        description TEXT NOT NULL DEFAULT ''
    );

    CREATE TABLE IF NOT EXISTS tags (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        is_visible INTEGER NOT NULL DEFAULT 1
    );

    CREATE TABLE IF NOT EXISTS specific_tags (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tag_id INTEGER NOT NULL,
        name TEXT NOT NULL COLLATE NOCASE,
        UNIQUE(tag_id, name),
        FOREIGN KEY(tag_id) REFERENCES tags(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS problems (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        source_id INTEGER,
        source_detail TEXT NOT NULL DEFAULT '',
        question_latex TEXT NOT NULL,
        answer_latex TEXT NOT NULL DEFAULT '',
        hint_latex TEXT NOT NULL DEFAULT '',
        remark_latex TEXT NOT NULL DEFAULT '',
        exercise_latex TEXT NOT NULL DEFAULT '',
        answer_complete INTEGER NOT NULL DEFAULT 0,
        answer_default_visible INTEGER NOT NULL DEFAULT 0,
        difficulty INTEGER,
        answer_space_lines INTEGER NOT NULL DEFAULT 0,
        answer_space_pages INTEGER NOT NULL DEFAULT 0,
        blank_space_lines INTEGER NOT NULL DEFAULT 0,
        blank_space_pages INTEGER NOT NULL DEFAULT 0,
        answer_layout_mode TEXT NOT NULL DEFAULT 'simple',
        answer_layout_json TEXT NOT NULL DEFAULT '',
        enabled INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY(source_id) REFERENCES sources(id) ON DELETE SET NULL
    );

    CREATE TABLE IF NOT EXISTS problem_type_links (
        problem_id INTEGER NOT NULL,
        type_id INTEGER NOT NULL,
        PRIMARY KEY(problem_id, type_id),
        FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE,
        FOREIGN KEY(type_id) REFERENCES problem_types(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS problem_tag_links (
        problem_id INTEGER NOT NULL,
        tag_id INTEGER NOT NULL,
        PRIMARY KEY(problem_id, tag_id),
        FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE,
        FOREIGN KEY(tag_id) REFERENCES tags(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS problem_specific_tag_links (
        problem_id INTEGER NOT NULL,
        specific_tag_id INTEGER NOT NULL,
        PRIMARY KEY(problem_id, specific_tag_id),
        FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE,
        FOREIGN KEY(specific_tag_id) REFERENCES specific_tags(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS images (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        problem_id INTEGER NOT NULL,
        path TEXT NOT NULL,
        original_name TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE
    );
    """

    with db() as conn:
        conn.executescript(schema)
        existing_columns = {
            r["name"] for r in conn.execute("PRAGMA table_info(problems)").fetchall()
        }

        migrations = [
            ("answer_space_lines", "INTEGER NOT NULL DEFAULT 0"),
            ("answer_space_pages", "INTEGER NOT NULL DEFAULT 0"),
            ("blank_space_lines", "INTEGER NOT NULL DEFAULT 0"),
            ("blank_space_pages", "INTEGER NOT NULL DEFAULT 0"),
            ("answer_layout_mode", "TEXT NOT NULL DEFAULT 'simple'"),
            ("answer_layout_json", "TEXT NOT NULL DEFAULT ''"),
            ("hint_latex", "TEXT NOT NULL DEFAULT ''"),
            ("remark_latex", "TEXT NOT NULL DEFAULT ''"),
            ("exercise_latex", "TEXT NOT NULL DEFAULT ''"),
        ]
        for column, declaration in migrations:
            if column not in existing_columns:
                conn.execute(f"ALTER TABLE problems ADD COLUMN {column} {declaration}")
                existing_columns.add(column)

        # Backward-compatible migration: old questions with a non-empty answer
        # are treated as complete once, so upgrading does not mark the entire
        # existing bank as unfinished.
        if "answer_complete" not in existing_columns:
            conn.execute(
                "ALTER TABLE problems ADD COLUMN answer_complete INTEGER NOT NULL DEFAULT 0"
            )
            conn.execute(
                """UPDATE problems
                   SET answer_complete = CASE
                       WHEN TRIM(COALESCE(answer_latex, '')) <> '' THEN 1
                       ELSE 0
                   END"""
            )


init_db()


def rows(query, params=()):
    with db() as conn:
        return conn.execute(query, params).fetchall()


def row(query, params=()):
    with db() as conn:
        return conn.execute(query, params).fetchone()


def problem_types(problem_id):
    return rows(
        """SELECT t.* FROM problem_types t
           JOIN problem_type_links l ON l.type_id=t.id
           WHERE l.problem_id=? ORDER BY t.name""",
        (problem_id,),
    )


def problem_tags(problem_id, visible_only=False):
    extra = " AND t.is_visible=1" if visible_only else ""
    return rows(
        f"""SELECT t.* FROM tags t
           JOIN problem_tag_links l ON l.tag_id=t.id
           WHERE l.problem_id=? {extra} ORDER BY t.name""",
        (problem_id,),
    )


def problem_specific_tags(problem_id, visible_only=False):
    extra = " AND t.is_visible=1" if visible_only else ""
    return rows(
        f"""SELECT st.*, t.name AS tag_name, t.is_visible AS tag_visible
           FROM specific_tags st
           JOIN tags t ON t.id=st.tag_id
           JOIN problem_specific_tag_links l ON l.specific_tag_id=st.id
           WHERE l.problem_id=? {extra}
           ORDER BY t.name, st.name""",
        (problem_id,),
    )


def specific_tags_grouped():
    grouped = {}
    for st in rows("SELECT st.*, t.name AS tag_name FROM specific_tags st JOIN tags t ON t.id=st.tag_id ORDER BY t.name, st.name"):
        grouped.setdefault(st["tag_id"], []).append(st)
    return grouped


def problem_specific_tag_values(problem_id):
    grouped = {}
    for st in problem_specific_tags(problem_id):
        grouped.setdefault(st["tag_id"], []).append(st["name"])
    return {tag_id: ", ".join(names) for tag_id, names in grouped.items()}


SPECIFIC_TAG_SPLIT_RE = re.compile(r"[,;\n，；]+")


def split_specific_tag_names(raw):
    names = []
    seen = set()
    for part in SPECIFIC_TAG_SPLIT_RE.split(raw or ""):
        name = " ".join(part.strip().split())
        if not name:
            continue
        if len(name) > 120:
            raise ValueError("Specific Tag 单项不能超过 120 个字符。")
        key = name.casefold()
        if key not in seen:
            seen.add(key)
            names.append(name)
    return names


def posted_specific_tag_values(tag_ids):
    return {tag_id: request.form.get(f"specific_tag_{tag_id}", "") for tag_id in tag_ids}


def problem_images(problem_id):
    return rows("SELECT * FROM images WHERE problem_id=? ORDER BY id", (problem_id,))


def get_problem(problem_id):
    p = row(
        """SELECT p.*, s.name AS source_name
           FROM problems p LEFT JOIN sources s ON s.id=p.source_id
           WHERE p.id=?""",
        (problem_id,),
    )
    if not p:
        abort(404)
    return p


# ---------------------------- latex/html ----------------------------

def media_path(rel: str) -> Path | None:
    rel = rel.replace("\\", "/").lstrip("/")
    if ".." in Path(rel).parts:
        return None
    candidate = (UPLOAD_DIR / rel).resolve()
    try:
        candidate.relative_to(UPLOAD_DIR.resolve())
    except ValueError:
        return None
    return candidate


def resolve_problem_image(problem_id, raw_path: str) -> Path | None:
    r"""Resolve an \includegraphics path used inside a problem.

    Supports current stored paths as well as older/manual references such as
    ``Figure/TMUA 2016 S1 Q12 F1`` (no extension, spaces in the name).  The
    latter are matched against this problem's uploaded image original names.
    """
    raw = (raw_path or "").strip().strip('"').strip("'").replace("\\", "/")
    if not raw:
        return None

    raw_obj = Path(raw)
    direct_candidates = []
    if raw_obj.is_absolute():
        direct_candidates.append(raw_obj)
    else:
        direct_candidates.extend([UPLOAD_DIR / raw, BASE_DIR / raw])

    # LaTeX permits omitted image extensions, so try the image extensions we
    # accept when the literal path has no suffix.
    expanded = []
    for candidate in direct_candidates:
        expanded.append(candidate)
        if not candidate.suffix:
            expanded.extend(candidate.with_suffix(f".{ext}") for ext in ALLOWED_IMAGES)
    for candidate in expanded:
        try:
            if candidate.exists() and candidate.is_file():
                return candidate.resolve()
        except OSError:
            pass

    if problem_id is None:
        return None

    # Match old/manual LaTeX names against the images already attached to the
    # same question.  We compare full names, basenames and stems, case-folded.
    wanted_full = raw.casefold().lstrip("./")
    wanted_name = Path(raw).name.casefold()
    wanted_stem = Path(raw).stem.casefold()
    for img in rows(
        "SELECT path, original_name FROM images WHERE problem_id=? ORDER BY id",
        (int(problem_id),),
    ):
        stored = str(img["path"] or "").replace("\\", "/")
        original = str(img["original_name"] or "")
        candidates = {
            stored.casefold().lstrip("./"),
            Path(stored).name.casefold(),
            Path(stored).stem.casefold(),
            original.casefold(),
            Path(original).name.casefold(),
            Path(original).stem.casefold(),
        }
        if wanted_full in candidates or wanted_name in candidates or wanted_stem in candidates:
            actual = (UPLOAD_DIR / stored).resolve()
            if actual.exists() and actual.is_file():
                return actual
    return None


def clean_latex_block_start(raw: str) -> str:
    r"""Remove invalid line-break commands from the start of a LaTeX block.

    Besides ordinary whitespace, pasted material can contain invisible Unicode
    characters (BOM / zero-width spaces) before a leading ``\\``.  Those
    characters are invisible in the editor but prevented the older cleaner from
    recognising the break.  Leading comments are preserved while the first
    real line is cleaned.
    """
    if not raw:
        return ""

    text = str(raw)
    invisible = " \t\r\n\v\f\ufeff\u200b\u200c\u200d\u2060\xa0"

    # Preserve leading LaTeX comment lines, but inspect the first real content
    # after them.  A leading ``\\`` there is still invalid in vertical mode.
    prefix = ""
    while True:
        text = text.lstrip(invisible)
        if not text.startswith("%"):
            break
        newline_pos = text.find("\n")
        if newline_pos < 0:
            return prefix + text
        prefix += text[: newline_pos + 1]
        text = text[newline_pos + 1 :]

    leading_break = re.compile(
        r"^(?:(?:\\par\s*)?(?:\\\\(?:\[[^\]]*\])?|\\(?:newline|linebreak)(?:\[[^\]]*\])?)\s*)+"
    )
    text = leading_break.sub("", text.lstrip(invisible))
    return prefix + text


def latex_images_for_pdf(raw: str, problem_id=None) -> str:
    r"""Rewrite problem-body \includegraphics references to safe real paths.

    If an image cannot be resolved, emit a visible placeholder instead of
    aborting the whole XeLaTeX compilation.
    """
    if not raw:
        return ""
    raw = clean_latex_block_start(raw)

    def repl(match):
        options = (match.group("options") or "").strip()
        original = (match.group("path") or "").strip()
        resolved = resolve_problem_image(problem_id, original)
        if resolved is None:
            label = latex_escape_text(f"Image not found: {original}")
            return rf"\fbox{{\textcolor{{red}}{{\small {label}}}}}"
        option_text = f"[{options}]" if options else ""
        absolute = resolved.as_posix()
        return rf"\includegraphics{option_text}{{\detokenize{{{absolute}}}}}"

    return INCLUDEGRAPHICS_RE.sub(repl, raw)


def image_width(options: str | None) -> str:
    if not options:
        return "70%"
    m = re.search(r"width\s*=\s*([0-9.]+)\\textwidth", options)
    if m:
        return f"{max(10, min(100, float(m.group(1)) * 100)):g}%"
    return "70%"


def latex_to_html(raw: str) -> str:
    if not raw:
        return ""

    placeholders = {}

    # Support \centerline{...} with nested braces.
    def replace_centerlines(source):
        result = []
        i = 0
        command = r"\centerline{"
        while i < len(source):
            start = source.find(command, i)
            if start == -1:
                result.append(source[i:])
                break
            result.append(source[i:start])
            content_start = start + len(command)
            depth = 1
            j = content_start
            while j < len(source) and depth > 0:
                if source[j] == "{":
                    depth += 1
                elif source[j] == "}":
                    depth -= 1
                j += 1
            if depth != 0:
                result.append(source[start:])
                break
            inner = source[content_start:j - 1]
            key = f"@@CENTER{len(placeholders)}@@"
            placeholders[key] = (
                f'<div class="latex-centerline">{latex_to_html(inner)}</div>'
            )
            result.append(key)
            i = j
        return "".join(result)

    raw = replace_centerlines(raw)

    def image_repl(m):
        key = f"@@IMG{len(placeholders)}@@"
        rel = m.group("path").strip().replace("\\", "/").lstrip("/")
        path = media_path(rel)
        if path and path.exists():
            url = url_for("uploaded_file", filename=rel)
            placeholders[key] = (
                f'<figure class="problem-image"><img src="{html.escape(url)}" '
                f'style="max-width:{image_width(m.group("options"))};height:auto"></figure>'
            )
        else:
            placeholders[key] = (
                f'<span class="missing">[图片未找到：{html.escape(rel)}]</span>'
            )
        return key

    text = INCLUDEGRAPHICS_RE.sub(image_repl, raw)
    text = html.escape(text)

    for pattern, repl in [
        (r"\\textbf\{([^{}]*)\}", r"<strong>\1</strong>"),
        (r"\\textit\{([^{}]*)\}", r"<em>\1</em>"),
        (r"\\emph\{([^{}]*)\}", r"<em>\1</em>"),
        (r"\\underline\{([^{}]*)\}", r"<u>\1</u>"),
        (r"\\section\*?\{([^{}]*)\}", r"<h3>\1</h3>"),
        (r"\\subsection\*?\{([^{}]*)\}", r"<h4>\1</h4>"),
    ]:
        text = re.sub(pattern, repl, text)

    def enumerate_repl(match):
        options = match.group("options") or ""
        css_class = "latex-enumerate decimal"
        if r"\Roman" in options:
            css_class = "latex-enumerate upper-roman"
        elif r"\roman" in options:
            css_class = "latex-enumerate lower-roman"
        elif r"\Alph" in options:
            css_class = "latex-enumerate upper-alpha"
        elif r"\alph" in options:
            css_class = "latex-enumerate lower-alpha"
        if re.search(r"label\s*=\s*\(", options):
            css_class += " paren"
        return f'<ol class="{css_class}">'

    text = re.sub(
        r"\\begin\{enumerate\}(?:\[(?P<options>[^\]]*)\])?",
        enumerate_repl,
        text,
    )
    text = text.replace(r"\end{enumerate}", "</ol>")
    text = re.sub(
        r"\\begin\{itemize\}(?:\[[^\]]*\])?",
        '<ul class="latex-itemize">',
        text,
    )
    text = text.replace(r"\end{itemize}", "</ul>")
    text = re.sub(r"\\item(?:\[[^\]]*\])?\s*", "<li>", text)

    text = text.replace(r"\\", "<br>")
    text = re.sub(r"\n{2,}", "<br><br>", text)
    text = text.replace("\n", " ")

    for key, value in placeholders.items():
        text = text.replace(key, value)
    return text


def latex_escape_text(value: str) -> str:
    mapping = {
        "\\": r"\textbackslash{}", "{": r"\{", "}": r"\}",
        "#": r"\#", "$": r"\$", "%": r"\%", "&": r"\&",
        "_": r"\_", "^": r"\textasciicircum{}", "~": r"\textasciitilde{}",
    }
    return "".join(mapping.get(ch, ch) for ch in value)


def parse_answer_layout_json(raw: str, problem_id=None):
    """Validate and canonicalise the optional advanced answer-area layout."""
    raw = (raw or "").strip()
    if not raw:
        return {"version": 1, "pages": []}

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("高级答题区设置格式损坏，请重新打开高级设置后保存。") from exc

    if not isinstance(data, dict):
        raise ValueError("高级答题区设置格式无效。")
    pages = data.get("pages", [])
    if not isinstance(pages, list) or len(pages) > 20:
        raise ValueError("高级答题区最多支持 20 页。")

    cleaned_pages = []
    for page_no, page in enumerate(pages, 1):
        if not isinstance(page, dict):
            raise ValueError(f"高级答题区第 {page_no} 页格式无效。")
        blocks = page.get("blocks", [])
        if not isinstance(blocks, list) or len(blocks) > 20:
            raise ValueError(f"高级答题区第 {page_no} 页最多支持 20 个区域。")

        cleaned_blocks = []
        for block_no, block in enumerate(blocks, 1):
            if not isinstance(block, dict):
                raise ValueError(f"第 {page_no} 页第 {block_no} 个区域格式无效。")

            block_type = str(block.get("type", "")).strip().lower()
            if block_type not in {"lines", "blank", "image"}:
                raise ValueError(f"第 {page_no} 页第 {block_no} 个区域类型无效。")

            size_mode = str(block.get("size_mode", "remaining")).strip().lower()
            allowed_modes = {"remaining", "cm", "percent"}
            if size_mode not in allowed_modes:
                raise ValueError(f"第 {page_no} 页第 {block_no} 个区域高度设置无效。")
            if block_type == "image" and size_mode == "remaining":
                raise ValueError("图片区域不能使用“填满剩余空间”，请设置厘米或页面百分比。")

            cleaned = {"type": block_type, "size_mode": size_mode}
            if size_mode != "remaining":
                try:
                    value = float(block.get("value", 0))
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"第 {page_no} 页第 {block_no} 个区域高度必须是数字。") from exc
                if size_mode == "cm":
                    if not (0.5 <= value <= 25):
                        raise ValueError("固定高度必须在 0.5 cm 到 25 cm 之间。")
                else:
                    if not (1 <= value <= 100):
                        raise ValueError("页面百分比必须在 1% 到 100% 之间。")
                cleaned["value"] = round(value, 3)

            if block_type == "image":
                try:
                    image_id = int(block.get("image_id", 0))
                except (TypeError, ValueError):
                    image_id = 0
                if image_id <= 0:
                    raise ValueError(f"第 {page_no} 页第 {block_no} 个图片区域尚未选择图片。")
                if problem_id is None:
                    raise ValueError("新题目的高级布局如需图片，请先保存题目并上传图片，再回来选择图片。")
                if not row("SELECT id FROM images WHERE id=? AND problem_id=?", (image_id, problem_id)):
                    raise ValueError(f"第 {page_no} 页第 {block_no} 个图片区域引用的图片不存在。")
                try:
                    rotation = int(block.get("rotation", 0))
                except (TypeError, ValueError):
                    rotation = 0
                if rotation not in {0, 90, -90, 180}:
                    raise ValueError("图片旋转只支持 0°、90°、-90° 或 180°。")
                cleaned["image_id"] = image_id
                cleaned["rotation"] = rotation

            cleaned_blocks.append(cleaned)

        remaining_positions = [
            i for i, block in enumerate(cleaned_blocks)
            if block.get("size_mode") == "remaining"
        ]
        if len(remaining_positions) > 1:
            raise ValueError(f"第 {page_no} 页只能有一个“填满剩余空间”的区域。")
        if remaining_positions and remaining_positions[0] != len(cleaned_blocks) - 1:
            raise ValueError(f"第 {page_no} 页的“填满剩余空间”区域必须放在最后。")

        cleaned_pages.append({"blocks": cleaned_blocks})

    return {"version": 1, "pages": cleaned_pages}


def answer_layout_height_tex(block):
    mode = block.get("size_mode")
    value = float(block.get("value", 0) or 0)
    if mode == "cm":
        return f"{value:g}cm"
    if mode == "percent":
        return f"{value / 100:g}\\textheight"
    return None


def render_advanced_answer_layout(problem):
    """Return (latex blocks, final_page_is_filled_to_bottom)."""
    raw = problem.get("answer_layout_json") or ""
    try:
        layout = json.loads(raw) if raw.strip() else {"pages": []}
    except json.JSONDecodeError:
        layout = {"pages": []}

    pages = layout.get("pages", []) if isinstance(layout, dict) else []
    if not isinstance(pages, list):
        return [], False

    result = []
    final_fills_remaining = False
    for page_index, page in enumerate(pages):
        if page_index > 0:
            result.append(r"\newpage")
        blocks = page.get("blocks", []) if isinstance(page, dict) else []
        if not isinstance(blocks, list):
            continue

        for block in blocks:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            mode = block.get("size_mode")
            height = answer_layout_height_tex(block)

            if block_type == "lines":
                if mode == "remaining":
                    result.append(r"\FillAnswerPage")
                elif height:
                    result.append(rf"\RuledAnswerBlock{{{height}}}")
            elif block_type == "blank":
                if mode == "remaining":
                    result.append(r"\FillBlankPage")
                elif height:
                    result.append(rf"\BlankAnswerBlock{{{height}}}")
            elif block_type == "image" and height:
                try:
                    image_id = int(block.get("image_id", 0))
                except (TypeError, ValueError):
                    image_id = 0
                img = row(
                    "SELECT * FROM images WHERE id=? AND problem_id=?",
                    (image_id, problem.get("id")),
                )
                if not img:
                    result.append(r"\fbox{\textcolor{red}{Advanced layout image missing}}")
                    continue
                try:
                    rotation = int(block.get("rotation", 0))
                except (TypeError, ValueError):
                    rotation = 0
                rel = str(img["path"]).replace("\\", "/")
                opts = [
                    rf"height={height}",
                    r"width=\linewidth",
                    r"keepaspectratio",
                ]
                if rotation:
                    # Rotate around the image centre.  With graphicx, putting
                    # angle before the size constraints can make the rotated
                    # temporary box have a zero width/height for -90/180 degree
                    # rotations, which triggers "Package graphics Error:
                    # Division by 0".  origin=c keeps the rotated bounding box
                    # well-defined before the height/width constraints are applied.
                    opts.insert(0, f"angle={rotation}")
                    opts.insert(0, "origin=c")
                result.append(
                    r"\par\noindent\makebox[\linewidth][c]{"
                    + rf"\includegraphics[{','.join(opts)}]{{\detokenize{{{rel}}}}}"
                    + r"}\par"
                )

        final_fills_remaining = bool(
            blocks
            and isinstance(blocks[-1], dict)
            and blocks[-1].get("size_mode") == "remaining"
        )

    return result, final_fills_remaining


def build_pdf_tex(
    selected,
    title,
    include_answers,
    show_difficulty=False,
    include_hint=False,
    include_remark=False,
    include_exercise=False,
):
    media_root = UPLOAD_DIR.resolve().as_posix().rstrip("/") + "/"
    blocks = []

    def ruled_lines(n):
        n = max(0, int(n or 0))
        return "\n".join(r"\AnswerRule" for _ in range(n))

    def blank_lines(n):
        n = max(0, int(n or 0))
        return "\n".join(r"\BlankAnswerLine" for _ in range(n))

    def part_label(index):
        index += 1
        chars = []
        while index:
            index, rem = divmod(index - 1, 26)
            chars.append(chr(ord("A") + rem))
        return "".join(reversed(chars))

    def add_box(label, content, box_kind="answer", problem_id=None):
        content = latex_images_for_pdf(content or "", problem_id).strip()
        if not content:
            return

        box_styles = {
            "answer": r"colback=gray!4,colframe=gray!45",
            "hint": r"colback=blue!4,colframe=blue!55!black",
            "remark": r"colback=orange!6,colframe=orange!70!black",
            "exercise": r"colback=green!4,colframe=green!50!black",
        }
        style = box_styles.get(box_kind, box_styles["answer"])
        blocks.append(
            rf"\begin{{tcolorbox}}[breakable,title={{{latex_escape_text(label)}}},{style}]"
        )
        # Enter horizontal mode before user-authored content.  This is a final
        # guard against pasted leading line-break commands that may be hidden
        # behind unusual Unicode characters or comments.
        blocks.append(r"\noindent")
        blocks.append(content)
        blocks.append(r"\end{tcolorbox}")

    grouped = {}
    part_order = []
    for p in selected:
        type_name = p.get("type_name") or "未分类"
        if type_name not in grouped:
            grouped[type_name] = []
            part_order.append(type_name)
        grouped[type_name].append(p)

    question_no = 0
    for part_index, type_name in enumerate(part_order):
        if part_index > 0:
            blocks.append(r"\newpage")

        blocks.append(
            rf"\noindent{{\Large\bfseries Part {part_label(part_index)}: "
            rf"{latex_escape_text(type_name)}}}\par\bigskip"
        )

        part_questions = grouped[type_name]
        for local_index, p in enumerate(part_questions):
            question_no += 1

            # Preserve v8 behaviour: every question after the first one in a
            # Part starts on a fresh page, with or without answers.
            if local_index > 0:
                blocks.append(r"\newpage")

            meta_items = [x for x in [p.get("source_detail")] if x]
            if show_difficulty and p.get("difficulty"):
                meta_items.append(f"Difficulty {p['difficulty']}")
            meta = " · ".join(meta_items)

            heading = rf"\noindent\textbf{{Question {question_no}.}}"
            if meta:
                heading += (
                    rf"\hspace{{0.6em}}\textcolor{{gray}}{{\small "
                    rf"{latex_escape_text(meta)}}}"
                )
            heading += r"\par\medskip"

            blocks.append(heading)
            question_tex = latex_images_for_pdf(
                p.get("question_latex") or "", p.get("id")
            ).strip()
            if question_tex:
                # ``\noindent`` deliberately puts TeX into horizontal mode.
                # Therefore even a malformed pasted block that still begins
                # with ``\\`` cannot trigger "There's no line here to end".
                blocks.append(r"\noindent")
                blocks.append(question_tex)
            blocks.append(r"\par\smallskip")

            # Export order is always:
            # Question -> Hint -> Answer/answer space -> Remark -> Exercise.
            if include_hint:
                add_box("Hint", p.get("hint_latex"), "hint", p.get("id"))

            if include_answers:
                add_box("Answer", p.get("answer_latex"), "answer", p.get("id"))
            else:
                use_advanced = (p.get("answer_layout_mode") or "simple") == "advanced"
                if use_advanced:
                    advanced_blocks, final_fills_remaining = render_advanced_answer_layout(p)
                    blocks.extend(advanced_blocks)
                    if final_fills_remaining and (include_remark or include_exercise):
                        blocks.append(r"\newpage")
                else:
                    line_rows = int(p.get("answer_space_lines") or 0)
                    line_pages = int(p.get("answer_space_pages") or 0)
                    blank_rows = int(p.get("blank_space_lines") or 0)
                    blank_pages = int(p.get("blank_space_pages") or 0)

                    # Ruled answer area. Within this area, page count takes
                    # precedence over row count, matching the previous behaviour.
                    used_full_page_area = False
                    if line_pages > 0:
                        blocks.append(r"\FillAnswerPage")
                        used_full_page_area = True
                        for _ in range(line_pages - 1):
                            blocks.append(r"\newpage")
                            blocks.append(r"\FillAnswerPage")
                    elif line_rows > 0:
                        blocks.append(ruled_lines(line_rows))

                    # Pure blank answer area. It may be used instead of, or after,
                    # the ruled area. One blank row uses the same vertical pitch as
                    # one ruled answer row but contains no visible rule.
                    if blank_pages > 0:
                        if used_full_page_area:
                            blocks.append(r"\newpage")
                        blocks.append(r"\FillBlankPage")
                        used_full_page_area = True
                        for _ in range(blank_pages - 1):
                            blocks.append(r"\newpage")
                            blocks.append(r"\FillBlankPage")
                    elif blank_rows > 0:
                        if used_full_page_area:
                            blocks.append(r"\newpage")
                            used_full_page_area = False
                        blocks.append(blank_lines(blank_rows))

                    # Do not squeeze Remark / Exercise into a page deliberately
                    # reserved as a full-page answer area.
                    if used_full_page_area and (include_remark or include_exercise):
                        blocks.append(r"\newpage")

            if include_remark:
                add_box("Remark", p.get("remark_latex"), "remark", p.get("id"))
            if include_exercise:
                add_box("Exercise", p.get("exercise_latex"), "exercise", p.get("id"))

    body = "\n\n".join(blocks)

    return rf"""\documentclass[11pt,a4paper]{{ctexart}}
\usepackage[margin=18mm]{{geometry}}
\usepackage{{amsmath,amssymb,mathtools}}
\usepackage{{graphicx}}
\usepackage{{xcolor}}
\usepackage{{pgfplots}}
\usepgfplotslibrary{{fillbetween}}
\pgfplotsset{{compat=1.18}}
\usepackage{{tcolorbox}}
\tcbuselibrary{{breakable}}
\usepackage{{enumitem}}

\newlist{{choices}}{{enumerate}}{{1}}
\setlist[choices]{{
  label=(\Alph*).,
  itemsep=0.3cm,
  topsep=0pt,
  parsep=0pt,
  leftmargin=*
}}

\usepackage[normalem]{{ulem}}
\setlength{{\parindent}}{{0pt}}
\setlength{{\parskip}}{{5pt}}
\graphicspath{{{{{media_root}}}}}

\newcommand{{\AnswerRule}}{{%
  \noindent\textcolor{{gray!55}}{{\rule{{\linewidth}}{{0.35pt}}}}%
  \par\vspace{{0.29\baselineskip}}%
}}

\newcommand{{\FillAnswerPage}}{{%
  \par
  \vbox to 0pt{{}}\nointerlineskip
  \leaders\vbox to 1.29\baselineskip{{%
    \hbox to \linewidth{{\textcolor{{gray!55}}{{\rule{{\linewidth}}{{0.35pt}}}}\hfil}}%
    \vfil
  }}\vfill
  \null
}}

\newcommand{{\BlankAnswerLine}}{{%
  \par\vspace{{1.29\baselineskip}}%
}}

\newcommand{{\FillBlankPage}}{{%
  \par\vspace*{{\fill}}\null
}}

\newcommand{{\RuledAnswerBlock}}[1]{{%
  \par\noindent
  \vbox to #1{{%
    \leaders\vbox to 1.29\baselineskip{{%
      \hbox to \linewidth{{\textcolor{{gray!55}}{{\rule{{\linewidth}}{{0.35pt}}}}\hfil}}%
      \vfil
    }}\vfill
  }}%
  \par
}}

\newcommand{{\BlankAnswerBlock}}[1]{{%
  \par\noindent\vbox to #1{{\vfil}}\par
}}

\begin{{document}}
\begin{{center}}{{\LARGE\bfseries {latex_escape_text(title)}}}\end{{center}}
\bigskip
{body}
\end{{document}}
"""



# ---------------------------- live LaTeX validation ----------------------------

def _build_latex_check_document(fragment):
    """Wrap one editor fragment in the same basic LaTeX environment used by PDF export."""
    media_root = UPLOAD_DIR.resolve().as_posix().rstrip("/") + "/"

    prefix = rf"""\documentclass[11pt,a4paper]{{ctexart}}
\usepackage[margin=18mm]{{geometry}}
\usepackage{{amsmath,amssymb,mathtools}}
\usepackage{{graphicx}}
\usepackage{{xcolor}}
\usepackage{{tcolorbox}}
\tcbuselibrary{{breakable}}
\usepackage{{enumitem}}

\newlist{{choices}}{{enumerate}}{{1}}
\setlist[choices]{{
  label=(\Alph*).,
  itemsep=0.3cm,
  topsep=0pt,
  parsep=0pt,
  leftmargin=*
}}

\usepackage[normalem]{{ulem}}
\setlength{{\parindent}}{{0pt}}
\setlength{{\parskip}}{{5pt}}
\graphicspath{{{{{media_root}}}}}

% Keep the PDF-export helper commands available during validation as well.
\newcommand{{\AnswerRule}}{{%
  \noindent\textcolor{{gray!55}}{{\rule{{\linewidth}}{{0.35pt}}}}%
  \par\vspace{{0.29\baselineskip}}%
}}
\newcommand{{\FillAnswerPage}}{{%
  \par
  \vbox to 0pt{{}}\nointerlineskip
  \leaders\vbox to 1.29\baselineskip{{%
    \hbox to \linewidth{{\textcolor{{gray!55}}{{\rule{{\linewidth}}{{0.35pt}}}}\hfil}}%
    \vfil
  }}\vfill
  \null
}}
\newcommand{{\BlankAnswerLine}}{{%
  \par\vspace{{1.29\baselineskip}}%
}}
\newcommand{{\FillBlankPage}}{{%
  \par\vspace*{{\fill}}\null
}}
\newcommand{{\RuledAnswerBlock}}[1]{{%
  \par\noindent
  \vbox to #1{{%
    \leaders\vbox to 1.29\baselineskip{{%
      \hbox to \linewidth{{\textcolor{{gray!55}}{{\rule{{\linewidth}}{{0.35pt}}}}\hfil}}%
      \vfil
    }}\vfill
  }}%
  \par
}}
\newcommand{{\BlankAnswerBlock}}[1]{{%
  \par\noindent\vbox to #1{{\vfil}}\par
}}

\begin{{document}}
% MATHBANK-CONTENT-START
"""
    # First line of the user's fragment in the generated .tex file.
    content_start_line = prefix.count("\n") + 1

    suffix = r"""
% MATHBANK-CONTENT-END
\end{document}
"""
    return prefix + fragment + suffix, content_start_line


def _extract_latex_error(log_text, fragment, content_start_line):
    """Extract a concise XeLaTeX error and map generated line -> editor line."""
    log_text = (log_text or "").replace("\r\n", "\n").replace("\r", "\n")

    tex_line = None
    message = ""

    # With -file-line-error XeLaTeX normally gives:
    # check.tex:42: Undefined control sequence.
    matches = list(
        re.finditer(
            r"(?m)^(?:.*[/\\\\])?check\\.tex:(\\d+):\\s*(.+?)\\s*$",
            log_text,
        )
    )
    if matches:
        m = matches[-1]
        tex_line = int(m.group(1))
        message = m.group(2).strip()

    # Fallback: classic TeX "! Undefined control sequence." + "l.42 ..."
    if not message:
        bang = re.search(r"(?m)^!\\s*(.+?)\\s*$", log_text)
        if bang:
            message = bang.group(1).strip()
        line_match = re.search(r"(?m)^l\\.(\\d+)\\s", log_text)
        if line_match:
            tex_line = int(line_match.group(1))

    if not message:
        useful = [x.strip() for x in log_text.splitlines() if x.strip()]
        message = useful[-1] if useful else "XeLaTeX 编译失败，但没有解析到具体错误信息。"

    fragment_lines = fragment.splitlines() or [""]
    field_line = None
    code_line = ""

    if tex_line is not None:
        candidate = tex_line - content_start_line + 1
        if 1 <= candidate <= len(fragment_lines):
            field_line = candidate
            code_line = fragment_lines[candidate - 1]

    log_lines = log_text.splitlines()
    excerpt = ""
    marker_index = None
    if tex_line is not None:
        patterns = (f"check.tex:{tex_line}:", f"l.{tex_line} ")
        for i, line in enumerate(log_lines):
            if any(pattern in line for pattern in patterns):
                marker_index = i
                break
    if marker_index is None:
        for i, line in enumerate(log_lines):
            if line.startswith("!"):
                marker_index = i
                break
    if marker_index is not None:
        start = max(0, marker_index - 1)
        end = min(len(log_lines), marker_index + 5)
        excerpt = "\n".join(log_lines[start:end]).strip()

    return {
        "message": message,
        "line": field_line,
        "generated_line": tex_line,
        "code_line": code_line,
        "detail": excerpt,
    }


def check_latex_fragment(fragment):
    """Compile one editor fragment with XeLaTeX and return a JSON-safe result."""
    fragment = str(fragment or "")

    if not fragment.strip():
        return {
            "ok": True,
            "available": True,
            "empty": True,
            "message": "空白内容，无需检查。",
            "line": None,
            "code_line": "",
            "detail": "",
        }

    if len(fragment) > 200_000:
        return {
            "ok": False,
            "available": True,
            "empty": False,
            "message": "LaTeX 内容过长，实时检查上限为 200000 个字符。",
            "line": None,
            "code_line": "",
            "detail": "",
        }

    engine = shutil.which("xelatex")
    if not engine:
        return {
            "ok": False,
            "available": False,
            "empty": False,
            "message": "未找到 xelatex，无法进行实时 LaTeX 检查。",
            "line": None,
            "code_line": "",
            "detail": "请确认 TinyTeX / TeX Live / MacTeX 的 xelatex 已加入 PATH。",
        }

    tex_source, content_start_line = _build_latex_check_document(fragment)

    with tempfile.TemporaryDirectory(prefix="mathbank_latex_check_") as tmp:
        tmp_path = Path(tmp)
        tex_path = tmp_path / "check.tex"
        tex_path.write_text(tex_source, encoding="utf-8")

        command = [
            engine,
            "-interaction=nonstopmode",
            "-halt-on-error",
            "-file-line-error",
            "-no-shell-escape",
            "check.tex",
        ]

        try:
            proc = subprocess.run(
                command,
                cwd=tmp_path,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                timeout=15,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "available": True,
                "empty": False,
                "message": "XeLaTeX 检查超时。可能存在无限展开、异常宏或特别耗时的代码。",
                "line": None,
                "code_line": "",
                "detail": "",
            }
        except OSError as exc:
            return {
                "ok": False,
                "available": False,
                "empty": False,
                "message": "无法启动 xelatex。",
                "line": None,
                "code_line": "",
                "detail": str(exc),
            }

        if proc.returncode == 0:
            return {
                "ok": True,
                "available": True,
                "empty": False,
                "message": "LaTeX 检查通过。",
                "line": None,
                "code_line": "",
                "detail": "",
            }

        error = _extract_latex_error(
            proc.stdout,
            fragment=fragment,
            content_start_line=content_start_line,
        )
        error.update({"ok": False, "available": True, "empty": False})
        return error



def compile_pdf(tex_source):
    engine = shutil.which("xelatex")
    if not engine:
        raise RuntimeError(
            "未找到 xelatex。请先安装 MacTeX / TeX Live，并确保 xelatex 在 PATH 中。"
        )

    with tempfile.TemporaryDirectory(prefix="mathbank_") as tmp:
        tmp = Path(tmp)
        (tmp / "paper.tex").write_text(tex_source, encoding="utf-8")
        command = [
            engine,
            "-interaction=nonstopmode",
            "-halt-on-error",
            "-no-shell-escape",
            "paper.tex",
        ]
        proc1 = subprocess.run(
            command,
            cwd=tmp,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=60,
        )
        if proc1.returncode != 0:
            raise RuntimeError("XeLaTeX 第一次编译失败：\n" + proc1.stdout[-6000:])

        proc2 = subprocess.run(
            command,
            cwd=tmp,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=60,
        )
        pdf = tmp / "paper.pdf"
        if proc2.returncode != 0 or not pdf.exists():
            raise RuntimeError("XeLaTeX 第二次编译失败：\n" + proc2.stdout[-6000:])
        return pdf.read_bytes()


# ---------------------------- helpers ----------------------------

def selected_ids():
    return [int(x) for x in session.get("selection", [])]


def save_selected(ids):
    ids = list(dict.fromkeys(int(x) for x in ids))
    session["selection"] = ids
    overrides = session.get("selection_type_overrides", {}) or {}
    valid = {str(problem_id) for problem_id in ids}
    session["selection_type_overrides"] = {
        str(k): int(v) for k, v in overrides.items() if str(k) in valid
    }
    session.modified = True


def save_selection_type_overrides(mapping):
    session["selection_type_overrides"] = {str(int(k)): int(v) for k, v in mapping.items()}
    session.modified = True


def primary_problem_type(problem_id):
    types = problem_types(problem_id)
    if types:
        return {"id": int(types[0]["id"]), "name": types[0]["name"]}
    return {"id": 0, "name": "未分类"}


def selected_problem_records():
    ids = selected_ids()
    if not ids:
        return []

    found = {}
    placeholders = ",".join("?" * len(ids))
    for p in rows(
        f"""SELECT p.*, s.name AS source_name FROM problems p
            LEFT JOIN sources s ON s.id=p.source_id
            WHERE p.id IN ({placeholders})""",
        ids,
    ):
        found[p["id"]] = p

    records = []
    for problem_id in ids:
        if problem_id not in found:
            continue
        p = dict(found[problem_id])
        override_type_id = (session.get("selection_type_overrides", {}) or {}).get(str(problem_id))
        ptype = None
        if override_type_id is not None:
            try:
                override_type_id = int(override_type_id)
            except (TypeError, ValueError):
                override_type_id = None
        if override_type_id is not None:
            linked = row(
                """SELECT t.id, t.name FROM problem_types t
                   JOIN problem_type_links l ON l.type_id=t.id
                   WHERE l.problem_id=? AND t.id=?""",
                (problem_id, override_type_id),
            )
            if linked:
                ptype = {"id": int(linked["id"]), "name": linked["name"]}
        if ptype is None:
            ptype = primary_problem_type(problem_id)
        p["type_id"] = ptype["id"]
        p["type_name"] = ptype["name"]
        records.append(p)
    return records


def grouped_selection(records):
    groups = []
    by_type = {}
    for p in records:
        type_id = p["type_id"]
        if type_id not in by_type:
            group = {
                "type_id": type_id,
                "type_name": p["type_name"],
                "problems": [],
            }
            by_type[type_id] = group
            groups.append(group)
        by_type[type_id]["problems"].append(p)

    global_no = 1
    for part_index, group in enumerate(groups, 1):
        group["part_position"] = part_index
        for local_index, p in enumerate(group["problems"], 1):
            p["local_position"] = local_index
            p["global_no"] = global_no
            global_no += 1
    return groups


def flatten_selection_groups(groups):
    return [p["id"] for group in groups for p in group["problems"]]


def natural_sort_key(text):
    """Human/natural sort key: Q2 < Q10, 2016 < 2017, S1 < S2."""
    parts = re.split(r"(\d+)", str(text or "").casefold())
    return tuple((0, int(part)) if part.isdigit() else (1, part) for part in parts if part != "")


def checkbox_ids(name):
    out = []
    for x in request.form.getlist(name):
        try:
            out.append(int(x))
        except (TypeError, ValueError):
            pass
    return out


def validate_ids(table, ids):
    if not ids:
        return False
    placeholders = ",".join("?" * len(ids))
    found = rows(f"SELECT id FROM {table} WHERE id IN ({placeholders})", ids)
    return len(found) == len(set(ids))


def save_upload(file):
    if not file or not file.filename:
        return None
    original = file.filename
    name = secure_filename(original)
    if not name or "." not in name:
        raise ValueError("图片文件名无效")
    ext = name.rsplit(".", 1)[1].lower()
    if ext not in ALLOWED_IMAGES:
        raise ValueError(f"不支持 .{ext} 文件")
    now = datetime.now()
    folder = Path("problem_images") / f"{now:%Y}" / f"{now:%m}"
    (UPLOAD_DIR / folder).mkdir(parents=True, exist_ok=True)
    stored = f"{uuid.uuid4().hex[:10]}_{name}"
    rel = (folder / stored).as_posix()
    file.save(UPLOAD_DIR / rel)
    return rel, original


def save_problem_from_form(problem_id=None):
    title = request.form.get("title", "").strip()
    question = request.form.get("question_latex", "").strip()
    answer = request.form.get("answer_latex", "")
    hint = request.form.get("hint_latex", "")
    remark = request.form.get("remark_latex", "")
    exercise = request.form.get("exercise_latex", "")
    source_raw = request.form.get("source_id", "").strip()
    source_detail = request.form.get("source_detail", "").strip()
    difficulty_raw = request.form.get("difficulty", "").strip()
    type_ids = checkbox_ids("type_ids")
    tag_ids = checkbox_ids("tag_ids")
    specific_tag_names = {
        tag_id: split_specific_tag_names(request.form.get(f"specific_tag_{tag_id}", ""))
        for tag_id in tag_ids
    }

    missing = []
    if not title:
        missing.append("名称")
    if not question:
        missing.append("题目")
    if not source_raw:
        missing.append("来源")
    if not source_detail:
        missing.append("来源细节")
    if not type_ids:
        missing.append("类型")
    if not tag_ids:
        missing.append("Tag")
    if difficulty_raw not in {"1", "2", "3", "4", "5"}:
        missing.append("难度")

    try:
        source_id = int(source_raw) if source_raw else None
    except ValueError:
        source_id = None
        if "来源" not in missing:
            missing.append("来源")

    try:
        answer_space_lines = max(
            0, min(100, int(request.form.get("answer_space_lines", "0") or 0))
        )
        answer_space_pages = max(
            0, min(20, int(request.form.get("answer_space_pages", "0") or 0))
        )
        blank_space_lines = max(
            0, min(100, int(request.form.get("blank_space_lines", "0") or 0))
        )
        blank_space_pages = max(
            0, min(20, int(request.form.get("blank_space_pages", "0") or 0))
        )
    except ValueError:
        raise ValueError("答题空间大小必须填写非负整数。")

    answer_layout_mode = (request.form.get("answer_layout_mode") or "simple").strip()
    if answer_layout_mode not in {"simple", "advanced"}:
        answer_layout_mode = "simple"
    raw_answer_layout = request.form.get("answer_layout_json", "")
    if answer_layout_mode == "advanced":
        answer_layout = parse_answer_layout_json(raw_answer_layout, problem_id=problem_id)
        answer_layout_json = json.dumps(answer_layout, ensure_ascii=False, separators=(",", ":"))
    else:
        # Keep the previously configured advanced layout so switching back to
        # simple mode does not destroy it. POSTed JSON is also retained on a
        # newly created question.
        if raw_answer_layout.strip():
            try:
                answer_layout = parse_answer_layout_json(raw_answer_layout, problem_id=problem_id)
                answer_layout_json = json.dumps(answer_layout, ensure_ascii=False, separators=(",", ":"))
            except ValueError:
                answer_layout_json = raw_answer_layout
        elif problem_id is not None:
            existing_layout = row("SELECT answer_layout_json FROM problems WHERE id=?", (problem_id,))
            answer_layout_json = (existing_layout["answer_layout_json"] if existing_layout else "") or ""
        else:
            answer_layout_json = ""

    if missing:
        raise ValueError("以下项目为必填：" + "、".join(missing) + "。")

    if not row("SELECT id FROM sources WHERE id=?", (source_id,)):
        raise ValueError("所选来源不存在，请重新选择。")
    if not validate_ids("problem_types", type_ids):
        raise ValueError("所选题目类型无效，请重新选择。")
    if not validate_ids("tags", tag_ids):
        raise ValueError("所选 Tag 无效，请重新选择。")

    difficulty = int(difficulty_raw)
    answer_complete = 1 if request.form.get("answer_complete") else 0
    if answer_complete and not answer.strip():
        raise ValueError("已勾选“答案已填写完整”，但答案内容为空。")

    answer_default = 1 if request.form.get("answer_default_visible") else 0
    enabled = 1 if request.form.get("enabled") else 0
    now = datetime.now().isoformat(timespec="seconds")

    with db() as conn:
        if problem_id is None:
            cur = conn.execute(
                """INSERT INTO problems
                   (title,source_id,source_detail,question_latex,answer_latex,
                    hint_latex,remark_latex,exercise_latex,answer_complete,
                    answer_default_visible,difficulty,answer_space_lines,answer_space_pages,
                    blank_space_lines,blank_space_pages,answer_layout_mode,answer_layout_json,
                    enabled,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    title,
                    source_id,
                    source_detail,
                    question,
                    answer,
                    hint,
                    remark,
                    exercise,
                    answer_complete,
                    answer_default,
                    difficulty,
                    answer_space_lines,
                    answer_space_pages,
                    blank_space_lines,
                    blank_space_pages,
                    answer_layout_mode,
                    answer_layout_json,
                    enabled,
                    now,
                    now,
                ),
            )
            problem_id = cur.lastrowid
        else:
            conn.execute(
                """UPDATE problems SET
                   title=?,source_id=?,source_detail=?,question_latex=?,answer_latex=?,
                   hint_latex=?,remark_latex=?,exercise_latex=?,answer_complete=?,
                   answer_default_visible=?,difficulty=?,answer_space_lines=?,answer_space_pages=?,
                   blank_space_lines=?,blank_space_pages=?,answer_layout_mode=?,answer_layout_json=?,
                   enabled=?,updated_at=? WHERE id=?""",
                (
                    title,
                    source_id,
                    source_detail,
                    question,
                    answer,
                    hint,
                    remark,
                    exercise,
                    answer_complete,
                    answer_default,
                    difficulty,
                    answer_space_lines,
                    answer_space_pages,
                    blank_space_lines,
                    blank_space_pages,
                    answer_layout_mode,
                    answer_layout_json,
                    enabled,
                    now,
                    problem_id,
                ),
            )
            conn.execute("DELETE FROM problem_type_links WHERE problem_id=?", (problem_id,))
            conn.execute("DELETE FROM problem_tag_links WHERE problem_id=?", (problem_id,))
            conn.execute("DELETE FROM problem_specific_tag_links WHERE problem_id=?", (problem_id,))

        for type_id in type_ids:
            conn.execute(
                "INSERT OR IGNORE INTO problem_type_links(problem_id,type_id) VALUES (?,?)",
                (problem_id, type_id),
            )
        for tag_id in tag_ids:
            conn.execute(
                "INSERT OR IGNORE INTO problem_tag_links(problem_id,tag_id) VALUES (?,?)",
                (problem_id, tag_id),
            )

        for tag_id, names in specific_tag_names.items():
            for name in names:
                conn.execute(
                    "INSERT OR IGNORE INTO specific_tags(tag_id,name) VALUES (?,?)",
                    (tag_id, name),
                )
                st = conn.execute(
                    "SELECT id FROM specific_tags WHERE tag_id=? AND name=? COLLATE NOCASE",
                    (tag_id, name),
                ).fetchone()
                conn.execute(
                    "INSERT OR IGNORE INTO problem_specific_tag_links(problem_id,specific_tag_id) VALUES (?,?)",
                    (problem_id, st["id"]),
                )

        # Remove abandoned small tags after edits; tags still used by any question are kept.
        conn.execute(
            "DELETE FROM specific_tags WHERE id NOT IN (SELECT specific_tag_id FROM problem_specific_tag_links)"
        )

        for f in request.files.getlist("images"):
            if not f.filename:
                continue
            rel, original = save_upload(f)
            conn.execute(
                "INSERT INTO images(problem_id,path,original_name,created_at) VALUES (?,?,?,?)",
                (problem_id, rel, original, now),
            )
    return problem_id


# ---------------------------- random paper ----------------------------

def random_candidate_ids(type_id, difficulty, source_ids=None, tag_ids=None, specific_tag_ids=None):
    """Return enabled questions matching one quota cell and optional multi-select filters.

    Within one filter group (sources / big Tags / Specific Tags), selecting multiple
    values means OR. Different filter groups are combined with AND.
    """
    source_ids = [int(x) for x in (source_ids or [])]
    tag_ids = [int(x) for x in (tag_ids or [])]
    specific_tag_ids = [int(x) for x in (specific_tag_ids or [])]

    sql = """SELECT DISTINCT p.id
             FROM problems p
             JOIN problem_type_links ptl ON ptl.problem_id=p.id
             WHERE p.enabled=1 AND ptl.type_id=? AND p.difficulty=?"""
    params = [int(type_id), int(difficulty)]

    if source_ids:
        placeholders = ",".join("?" for _ in source_ids)
        sql += f" AND p.source_id IN ({placeholders})"
        params.extend(source_ids)

    if tag_ids:
        placeholders = ",".join("?" for _ in tag_ids)
        sql += f""" AND EXISTS (
            SELECT 1 FROM problem_tag_links pgl
            WHERE pgl.problem_id=p.id AND pgl.tag_id IN ({placeholders})
        )"""
        params.extend(tag_ids)

    if specific_tag_ids:
        placeholders = ",".join("?" for _ in specific_tag_ids)
        sql += f""" AND EXISTS (
            SELECT 1 FROM problem_specific_tag_links pstl
            WHERE pstl.problem_id=p.id AND pstl.specific_tag_id IN ({placeholders})
        )"""
        params.extend(specific_tag_ids)

    return [int(r["id"]) for r in rows(sql, params)]


def random_quota_match(quotas):
    """Assign distinct questions to quota slots with randomized bipartite matching."""
    slots = []
    for quota_index, quota in enumerate(quotas):
        candidates = list(dict.fromkeys(int(x) for x in quota["candidates"]))
        random.shuffle(candidates)
        for _ in range(int(quota["count"])):
            slots.append({"quota": quota_index, "candidates": candidates})

    random.shuffle(slots)
    slots.sort(key=lambda slot: len(slot["candidates"]))
    problem_to_slot = {}
    slot_to_problem = {}

    def augment(slot_index, seen_problems):
        for problem_id in slots[slot_index]["candidates"]:
            if problem_id in seen_problems:
                continue
            seen_problems.add(problem_id)
            previous = problem_to_slot.get(problem_id)
            if previous is None or augment(previous, seen_problems):
                problem_to_slot[problem_id] = slot_index
                slot_to_problem[slot_index] = problem_id
                return True
        return False

    for slot_index in range(len(slots)):
        if not augment(slot_index, set()):
            return None

    result = {i: [] for i in range(len(quotas))}
    for slot_index, problem_id in slot_to_problem.items():
        result[slots[slot_index]["quota"]].append(problem_id)
    for ids in result.values():
        random.shuffle(ids)
    return result


def optional_int(value, field_name):
    value = (value or "").strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        raise ValueError(f"{field_name}无效，请重新选择。")


# ---------------------------- routes ----------------------------

@app.route("/uploads/<path:filename>")
def uploaded_file(filename):
    return send_from_directory(UPLOAD_DIR, filename)


@app.route("/random-paper", methods=["GET", "POST"])
def random_paper():
    types = rows("SELECT * FROM problem_types ORDER BY name")
    sources = rows("SELECT * FROM sources ORDER BY name")
    tags = rows("SELECT * FROM tags ORDER BY name")
    specific_tags = rows(
        """SELECT DISTINCT st.*, t.name AS tag_name
           FROM specific_tags st
           JOIN tags t ON t.id=st.tag_id
           JOIN problem_specific_tag_links l ON l.specific_tag_id=st.id
           ORDER BY t.name, st.name"""
    )

    form_counts = {}
    selected_sources = request.form.getlist("source_ids") if request.method == "POST" else []
    selected_tags = request.form.getlist("tag_ids") if request.method == "POST" else []
    selected_specific_tags = request.form.getlist("specific_tag_ids") if request.method == "POST" else []

    if request.method == "POST":
        try:
            def parse_multi_ids(values, field_name):
                parsed = []
                for value in values:
                    value = (value or "").strip()
                    if not value:
                        continue
                    try:
                        parsed.append(int(value))
                    except ValueError:
                        raise ValueError(f"{field_name}无效，请重新选择。")
                return list(dict.fromkeys(parsed))

            source_ids = parse_multi_ids(selected_sources, "来源")
            tag_ids = parse_multi_ids(selected_tags, "Tag")
            specific_tag_ids = parse_multi_ids(selected_specific_tags, "Specific Tag")

            if source_ids:
                placeholders = ",".join("?" for _ in source_ids)
                found = {int(r["id"]) for r in rows(f"SELECT id FROM sources WHERE id IN ({placeholders})", source_ids)}
                if found != set(source_ids):
                    raise ValueError("部分所选来源不存在，请重新选择。")
            if tag_ids:
                placeholders = ",".join("?" for _ in tag_ids)
                found = {int(r["id"]) for r in rows(f"SELECT id FROM tags WHERE id IN ({placeholders})", tag_ids)}
                if found != set(tag_ids):
                    raise ValueError("部分所选 Tag 不存在，请重新选择。")
            if specific_tag_ids:
                placeholders = ",".join("?" for _ in specific_tag_ids)
                selected_st = rows(
                    f"SELECT id, tag_id FROM specific_tags WHERE id IN ({placeholders})",
                    specific_tag_ids,
                )
                found = {int(r["id"]) for r in selected_st}
                if found != set(specific_tag_ids):
                    raise ValueError("部分所选 Specific Tag 不存在，请重新选择。")
                if tag_ids:
                    invalid = [r for r in selected_st if int(r["tag_id"]) not in set(tag_ids)]
                    if invalid:
                        raise ValueError("所选 Specific Tag 中有项目不属于当前选择的大 Tag，请重新选择。")

            quotas = []
            type_order = {int(t["id"]): i for i, t in enumerate(types)}
            for t in types:
                type_id = int(t["id"])
                for difficulty in range(1, 6):
                    field = f"count_{type_id}_{difficulty}"
                    raw = (request.form.get(field, "0") or "0").strip()
                    form_counts[field] = raw
                    try:
                        count = int(raw)
                    except ValueError:
                        raise ValueError(f"{t['name']} · 难度 {difficulty} 的题数必须是整数。")
                    if count < 0 or count > 100:
                        raise ValueError(f"{t['name']} · 难度 {difficulty} 的题数必须在 0–100 之间。")
                    if count == 0:
                        continue
                    candidates = random_candidate_ids(
                        type_id,
                        difficulty,
                        source_ids=source_ids,
                        tag_ids=tag_ids,
                        specific_tag_ids=specific_tag_ids,
                    )
                    quotas.append({
                        "type_id": type_id,
                        "type_name": t["name"],
                        "difficulty": difficulty,
                        "count": count,
                        "candidates": candidates,
                        "type_order": type_order[type_id],
                    })

            if not quotas:
                raise ValueError("请至少在一个“题型 × 难度”格子中填写大于 0 的题数。")

            shortages = [q for q in quotas if len(q["candidates"]) < q["count"]]
            if shortages:
                detail = "；".join(
                    f"{q['type_name']} · 难度 {q['difficulty']}：需要 {q['count']}，符合条件 {len(q['candidates'])}"
                    for q in shortages
                )
                raise ValueError("题库数量不足：" + detail + "。")

            matched = random_quota_match(quotas)
            if matched is None:
                raise ValueError(
                    "各项单独看都有足够题目，但由于同一道题同时属于多个题型，无法在不重复用题的情况下满足全部配额。"
                    "请减少部分题数或放宽来源 / Tag 条件。"
                )

            ordered_quota_indices = sorted(
                range(len(quotas)),
                key=lambda i: (quotas[i]["type_order"], quotas[i]["difficulty"]),
            )
            selected = []
            overrides = {}
            for quota_index in ordered_quota_indices:
                for problem_id in matched[quota_index]:
                    selected.append(problem_id)
                    overrides[problem_id] = quotas[quota_index]["type_id"]

            save_selected(selected)
            save_selection_type_overrides(overrides)
            flash(f"随机组卷完成：共抽取 {len(selected)} 道题。", "success")
            return redirect(url_for("selection"))
        except ValueError as e:
            flash(str(e), "danger")

    return render_template(
        "random_paper.html",
        types=types,
        sources=sources,
        tags=tags,
        specific_tags=specific_tags,
        form_counts=form_counts,
        selected_sources=selected_sources,
        selected_tags=selected_tags,
        selected_specific_tags=selected_specific_tags,
    )


@app.route("/")
def index():
    q = request.args.get("q", "").strip()
    source = request.args.get("source", "").strip()
    ptype = request.args.get("type", "").strip()
    tag = request.args.get("tag", "").strip()
    specific_tag = request.args.get("specific_tag", "").strip()
    difficulty = request.args.get("difficulty", "").strip()
    sort_by = request.args.get("sort", "source_detail").strip()
    if sort_by not in {"source_detail", "difficulty", "type"}:
        sort_by = "source_detail"

    sql = """SELECT DISTINCT p.*, s.name AS source_name
             FROM problems p
             LEFT JOIN sources s ON s.id=p.source_id
             LEFT JOIN problem_type_links ptl ON ptl.problem_id=p.id
             LEFT JOIN problem_tag_links pgl ON pgl.problem_id=p.id
             LEFT JOIN problem_specific_tag_links pstl ON pstl.problem_id=p.id
             LEFT JOIN specific_tags st ON st.id=pstl.specific_tag_id
             WHERE p.enabled=1"""
    params = []
    if q:
        sql += """ AND (
            p.title LIKE ? OR p.source_detail LIKE ? OR p.question_latex LIKE ? OR
            p.answer_latex LIKE ? OR p.hint_latex LIKE ? OR p.remark_latex LIKE ? OR
            p.exercise_latex LIKE ? OR st.name LIKE ?
        )"""
        token = f"%{q}%"
        params += [token] * 8
    if source:
        sql += " AND p.source_id=?"
        params.append(source)
    if ptype:
        sql += " AND ptl.type_id=?"
        params.append(ptype)
    if tag:
        sql += " AND pgl.tag_id=?"
        params.append(tag)
    if specific_tag:
        sql += " AND pstl.specific_tag_id=?"
        params.append(specific_tag)
        if tag:
            # If both levels are selected, require the Specific Tag to belong to that big Tag.
            sql += " AND st.tag_id=?"
            params.append(tag)
    if difficulty:
        sql += " AND p.difficulty=?"
        params.append(difficulty)

    # Main-page sorting intentionally uses PDF natural ordering.
    # SQL only filters here. Python sorts afterward using natural_sort_key,
    # exactly like the PDF auto-sort path, so Q2 < Q10.
    ps = rows(sql, params)
    enriched = []
    for p in ps:
        enriched.append(
            {
                **dict(p),
                "types": problem_types(p["id"]),
                "tags": problem_tags(p["id"], visible_only=True),
                "specific_tags": problem_specific_tags(p["id"], visible_only=True),
            }
        )

    def main_problem_natural_key(problem):
        return (
            natural_sort_key(problem.get("source_detail") or ""),
            natural_sort_key(problem.get("title") or ""),
            int(problem["id"]),
        )

    if sort_by == "difficulty":
        enriched.sort(
            key=lambda problem: (
                int(problem.get("difficulty") or 10**9),
                *main_problem_natural_key(problem),
            )
        )
    elif sort_by == "type":
        enriched.sort(
            key=lambda problem: (
                natural_sort_key(
                    problem["types"][0]["name"] if problem.get("types") else ""
                ),
                *main_problem_natural_key(problem),
            )
        )
    else:
        # Same default key as selection_auto_sort() / PDF ordering.
        enriched.sort(key=main_problem_natural_key)

    return render_template(
        "index.html",
        problems=enriched,
        sources=rows("SELECT * FROM sources ORDER BY name"),
        types=rows("SELECT * FROM problem_types ORDER BY name"),
        tags=rows("SELECT * FROM tags ORDER BY name"),
        specific_tags=rows(
            """SELECT DISTINCT st.*, t.name AS tag_name
               FROM specific_tags st
               JOIN tags t ON t.id=st.tag_id
               JOIN problem_specific_tag_links l ON l.specific_tag_id=st.id
               ORDER BY t.name, st.name"""
        ),
        selected=set(selected_ids()),
        filters={
            "q": q,
            "source": source,
            "type": ptype,
            "tag": tag,
            "specific_tag": specific_tag,
            "difficulty": difficulty,
            "sort": sort_by,
        },
    )


@app.route("/problem/new", methods=["GET", "POST"])
def problem_new():
    if request.method == "POST":
        try:
            pid = save_problem_from_form()
            flash("题目已创建。", "success")
            return redirect(url_for("problem_edit", problem_id=pid))
        except ValueError as e:
            flash(str(e), "danger")
    return render_template(
        "form.html",
        problem=None,
        sources=rows("SELECT * FROM sources ORDER BY name"),
        types=rows("SELECT * FROM problem_types ORDER BY name"),
        tags=rows("SELECT * FROM tags ORDER BY name"),
        specific_tags_by_parent=specific_tags_grouped(),
        selected_type_ids=set(checkbox_ids("type_ids")) if request.method == "POST" else set(),
        selected_tag_ids=set(checkbox_ids("tag_ids")) if request.method == "POST" else set(),
        specific_tag_values=posted_specific_tag_values(checkbox_ids("tag_ids")) if request.method == "POST" else {},
        images=[],
    )


@app.route("/problem/<int:problem_id>")
def problem_detail(problem_id):
    p = get_problem(problem_id)
    return render_template(
        "detail.html",
        problem=p,
        types=problem_types(problem_id),
        tags=problem_tags(problem_id, visible_only=True),
        specific_tags=problem_specific_tags(problem_id, visible_only=True),
        question_html=latex_to_html(p["question_latex"]),
        answer_html=latex_to_html(p["answer_latex"]),
        hint_html=latex_to_html(p["hint_latex"]),
        remark_html=latex_to_html(p["remark_latex"]),
        exercise_html=latex_to_html(p["exercise_latex"]),
        is_selected=problem_id in selected_ids(),
    )


@app.route("/problem/<int:problem_id>/edit", methods=["GET", "POST"])
def problem_edit(problem_id):
    get_problem(problem_id)
    posted_type_ids = None
    posted_tag_ids = None
    if request.method == "POST":
        posted_type_ids = set(checkbox_ids("type_ids"))
        posted_tag_ids = set(checkbox_ids("tag_ids"))
        try:
            save_problem_from_form(problem_id)
            flash("题目已保存。", "success")
            return redirect(url_for("problem_edit", problem_id=problem_id))
        except ValueError as e:
            flash(str(e), "danger")

    p = get_problem(problem_id)
    return render_template(
        "form.html",
        problem=p,
        sources=rows("SELECT * FROM sources ORDER BY name"),
        types=rows("SELECT * FROM problem_types ORDER BY name"),
        tags=rows("SELECT * FROM tags ORDER BY name"),
        specific_tags_by_parent=specific_tags_grouped(),
        selected_type_ids=(posted_type_ids if posted_type_ids is not None else {x["id"] for x in problem_types(problem_id)}),
        selected_tag_ids=(posted_tag_ids if posted_tag_ids is not None else {x["id"] for x in problem_tags(problem_id)}),
        specific_tag_values=(posted_specific_tag_values(posted_tag_ids) if posted_tag_ids is not None else problem_specific_tag_values(problem_id)),
        images=problem_images(problem_id),
    )


@app.post("/problem/<int:problem_id>/delete")
def problem_delete(problem_id):
    get_problem(problem_id)
    for image in problem_images(problem_id):
        path = media_path(image["path"])
        if path and path.exists():
            path.unlink()
    with db() as conn:
        conn.execute("DELETE FROM problems WHERE id=?", (problem_id,))
        conn.execute(
            "DELETE FROM specific_tags WHERE id NOT IN (SELECT specific_tag_id FROM problem_specific_tag_links)"
        )
    save_selected([x for x in selected_ids() if x != problem_id])
    flash("题目已删除。", "success")
    return redirect(url_for("index"))


@app.post("/image/<int:image_id>/delete")
def image_delete(image_id):
    img = row("SELECT * FROM images WHERE id=?", (image_id,))
    if not img:
        abort(404)
    path = media_path(img["path"])
    if path and path.exists():
        path.unlink()
    with db() as conn:
        conn.execute("DELETE FROM images WHERE id=?", (image_id,))
    flash("图片已删除。", "success")
    return redirect(url_for("problem_edit", problem_id=img["problem_id"]))


@app.post("/preview")
def preview():
    return jsonify({"html": latex_to_html(request.form.get("latex", ""))})



@app.post("/latex/check")
def latex_check():
    payload = request.get_json(silent=True)
    if isinstance(payload, dict):
        fragment = payload.get("latex", "")
        field_name = str(payload.get("field", "") or "")
    else:
        fragment = request.form.get("latex", "")
        field_name = request.form.get("field", "")

    result = check_latex_fragment(fragment)
    result["field"] = field_name
    return jsonify(result)


@app.post("/selection/select-many")
def selection_select_many():
    requested_ids = []
    for value in request.form.getlist("problem_ids"):
        try:
            problem_id = int(value)
        except (TypeError, ValueError):
            continue
        if problem_id > 0 and problem_id not in requested_ids:
            requested_ids.append(problem_id)

    valid_ids = []
    if requested_ids:
        placeholders = ",".join("?" * len(requested_ids))
        valid_set = {
            int(r["id"])
            for r in rows(
                f"SELECT id FROM problems WHERE enabled=1 AND id IN ({placeholders})",
                requested_ids,
            )
        }
        valid_ids = [problem_id for problem_id in requested_ids if problem_id in valid_set]

    before = selected_ids()
    before_set = set(before)
    save_selected(before + valid_ids)
    added = sum(problem_id not in before_set for problem_id in valid_ids)
    flash(
        f"已全选当前筛选结果：新增 {added} 道题，共已选择 {len(selected_ids())} 道题。",
        "success",
    )

    next_url = request.form.get("next", "").strip()
    if not next_url.startswith("/") or next_url.startswith("//"):
        next_url = url_for("index")
    return redirect(next_url)


@app.post("/selection/<int:problem_id>/toggle")
def selection_toggle(problem_id):
    get_problem(problem_id)
    ids = selected_ids()
    if problem_id in ids:
        ids.remove(problem_id)
        selected = False
    else:
        ids.append(problem_id)
        selected = True
    overrides = session.get("selection_type_overrides", {}) or {}
    overrides.pop(str(problem_id), None)
    session["selection_type_overrides"] = overrides
    save_selected(ids)
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({"selected": selected, "count": len(ids)})
    return redirect(request.form.get("next") or url_for("index"))


@app.route("/selection")
def selection():
    records = selected_problem_records()
    valid_ids = [p["id"] for p in records]
    if valid_ids != selected_ids():
        save_selected(valid_ids)
    groups = grouped_selection(records)

    # Only show source-priority controls for sources that actually occur
    # in the current selection. Priority is optional.
    selected_sources = []
    seen_source_ids = set()
    for p in records:
        source_id = p.get("source_id")
        if source_id is None or source_id in seen_source_ids:
            continue
        seen_source_ids.add(source_id)
        selected_sources.append({"id": int(source_id), "name": p.get("source_name") or "未命名来源"})
    selected_sources.sort(key=lambda x: natural_sort_key(x["name"]))

    return render_template(
        "selection.html",
        problems=records,
        groups=groups,
        selected_sources=selected_sources,
    )


@app.post("/selection/auto-sort")
def selection_auto_sort():
    records = selected_problem_records()
    if not records:
        flash("还没有选择题目。", "warning")
        return redirect(url_for("selection"))

    # Source priority is deliberately optional. Blank fields mean that no
    # source priority is imposed. When at least one priority is supplied,
    # explicitly prioritised sources come first; unnumbered sources follow.
    source_priorities = {}
    for p in records:
        source_id = p.get("source_id")
        if source_id is None or source_id in source_priorities:
            continue
        raw = request.form.get(f"source_priority_{source_id}", "").strip()
        if not raw:
            continue
        try:
            value = int(raw)
        except ValueError:
            continue
        if value > 0:
            source_priorities[int(source_id)] = value

    groups = grouped_selection(records)

    def problem_key(problem):
        detail_key = natural_sort_key(problem.get("source_detail") or "")
        if not source_priorities:
            # Default behaviour: natural numeric order of source details.
            return (detail_key, natural_sort_key(problem.get("title") or ""), int(problem["id"]))

        source_id = problem.get("source_id")
        if source_id in source_priorities:
            source_key = (0, source_priorities[source_id])
        else:
            source_key = (1, 10**9)
        return (
            source_key,
            natural_sort_key(problem.get("source_name") or ""),
            detail_key,
            natural_sort_key(problem.get("title") or ""),
            int(problem["id"]),
        )

    # Preserve the user's Part order; only sort questions within each Part.
    for group in groups:
        group["problems"].sort(key=problem_key)

    save_selected(flatten_selection_groups(groups))
    if source_priorities:
        flash("已自动排序：先按你设置的来源优先级，再按来源细节中的数字自然排序。", "success")
    else:
        flash("已自动排序：按来源细节中的数字自然排序（例如 Q2 在 Q10 前）。", "success")
    return redirect(url_for("selection"))


@app.post("/selection/clear")
def selection_clear():
    save_selected([])
    save_selection_type_overrides({})
    return redirect(url_for("selection"))


@app.post("/selection/problem/<int:problem_id>/position")
def selection_problem_position(problem_id):
    records = selected_problem_records()
    groups = grouped_selection(records)
    try:
        target = int(request.form.get("position", "1"))
    except ValueError:
        target = 1

    changed = False
    for group in groups:
        items = group["problems"]
        current_index = next(
            (i for i, p in enumerate(items) if p["id"] == problem_id), None
        )
        if current_index is None:
            continue
        target_index = max(0, min(len(items) - 1, target - 1))
        item = items.pop(current_index)
        items.insert(target_index, item)
        changed = True
        break
    if changed:
        save_selected(flatten_selection_groups(groups))
    return redirect(url_for("selection"))


@app.post("/selection/type/<int:type_id>/position")
def selection_type_position(type_id):
    records = selected_problem_records()
    groups = grouped_selection(records)
    current_index = next(
        (i for i, group in enumerate(groups) if group["type_id"] == type_id), None
    )
    if current_index is None:
        return redirect(url_for("selection"))
    try:
        target = int(request.form.get("position", "1"))
    except ValueError:
        target = 1
    target_index = max(0, min(len(groups) - 1, target - 1))
    group = groups.pop(current_index)
    groups.insert(target_index, group)
    save_selected(flatten_selection_groups(groups))
    return redirect(url_for("selection"))


@app.route("/selection/export.pdf")
def export_pdf():
    ids = selected_ids()
    if not ids:
        flash("请先选择至少一道题。", "danger")
        return redirect(url_for("selection"))

    selected = selected_problem_records()
    title = request.args.get("title", "自定义题目集").strip() or "自定义题目集"
    include_answers = request.args.get("answers") == "1"
    include_hint = request.args.get("hint") == "1"
    include_remark = request.args.get("remark") == "1"
    include_exercise = request.args.get("exercise") == "1"
    show_difficulty = request.args.get("show_difficulty") == "1"

    tex = build_pdf_tex(
        selected,
        title,
        include_answers,
        show_difficulty=show_difficulty,
        include_hint=include_hint,
        include_remark=include_remark,
        include_exercise=include_exercise,
    )

    try:
        data = compile_pdf(tex)
    except RuntimeError as e:
        return render_template("pdf_error.html", error=str(e), tex=tex), 500

    return send_file(
        io.BytesIO(data),
        as_attachment=True,
        download_name="question_set.pdf",
        mimetype="application/pdf",
    )


@app.route("/settings", methods=["GET", "POST"])
def settings_page():
    if request.method == "POST":
        kind = request.form.get("kind")
        name = request.form.get("name", "").strip()
        if kind in {"source", "type", "tag"} and name:
            table = {"source": "sources", "type": "problem_types", "tag": "tags"}[kind]
            try:
                with db() as conn:
                    if kind == "tag":
                        conn.execute(
                            "INSERT INTO tags(name,is_visible) VALUES (?,?)",
                            (name, 1 if request.form.get("is_visible") else 0),
                        )
                    else:
                        conn.execute(f"INSERT INTO {table}(name) VALUES (?)", (name,))
                flash("已添加。", "success")
            except sqlite3.IntegrityError:
                flash("名称已存在。", "danger")
        return redirect(url_for("settings_page"))

    return render_template(
        "settings.html",
        sources=rows("SELECT * FROM sources ORDER BY name"),
        types=rows("SELECT * FROM problem_types ORDER BY name"),
        tags=rows("SELECT * FROM tags ORDER BY name"),
    )


@app.post("/settings/tag/<int:tag_id>/toggle")
def tag_toggle(tag_id):
    with db() as conn:
        conn.execute("UPDATE tags SET is_visible=1-is_visible WHERE id=?", (tag_id,))
    return redirect(url_for("settings_page"))


@app.post("/settings/<kind>/<int:item_id>/rename")
def settings_rename(kind, item_id):
    name = request.form.get("name", "").strip()
    if not name:
        flash("名称不能为空。", "danger")
        return redirect(url_for("settings_page"))
    tables = {"source": "sources", "type": "problem_types", "tag": "tags"}
    table = tables.get(kind)
    if not table:
        abort(404)
    try:
        with db() as conn:
            conn.execute(f"UPDATE {table} SET name=? WHERE id=?", (name, item_id))
        flash("名称已修改。", "success")
    except sqlite3.IntegrityError:
        flash("这个名称已经存在。", "danger")
    return redirect(url_for("settings_page"))


@app.post("/settings/<kind>/<int:item_id>/delete")
def settings_delete(kind, item_id):
    tables = {"source": "sources", "type": "problem_types", "tag": "tags"}
    table = tables.get(kind)
    if not table:
        abort(404)
    with db() as conn:
        conn.execute(f"DELETE FROM {table} WHERE id=?", (item_id,))
    flash("已删除。", "success")
    return redirect(url_for("settings_page"))


# ---------------------------- templates ----------------------------

BASE = r'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{% block title %}MathBank{% endblock %}</title>
<link href="{{ url_for('static', filename='vendor/bootstrap/bootstrap.min.css') }}" rel="stylesheet">
<style>
body{background:#f7f8fa}.cardx,.filterx,.rowx{background:#fff;border:1px solid #e1e5ea;border-radius:14px;padding:1rem}
.meta{display:flex;flex-wrap:wrap;gap:.4rem;align-items:center}.latex{font-size:1.07rem;line-height:1.8}
.raw{white-space:pre-wrap;font:13px ui-monospace,SFMono-Regular,Menlo,monospace;color:#505965}
textarea.latex-editor{width:100%;min-height:220px;font:14px ui-monospace,SFMono-Regular,Menlo,monospace;padding:.8rem;border:1px solid #ced4da;border-radius:8px}
textarea.latex-editor.optional{min-height:170px}.preview{min-height:72px;padding:1rem;border:1px dashed #cbd1d8;border-radius:10px;background:#fbfcfd;margin-top:.6rem;line-height:1.75}
.problem-image{text-align:center;margin:1rem 0}.missing{color:#b42318;background:#fff1f0;padding:.2rem .4rem;border-radius:5px}
.latex-enumerate.lower-roman{list-style-type:lower-roman}.latex-enumerate.upper-roman{list-style-type:upper-roman}.latex-enumerate.lower-alpha{list-style-type:lower-alpha}.latex-enumerate.upper-alpha{list-style-type:upper-alpha}.latex-enumerate.decimal{list-style-type:decimal}.latex-enumerate.paren{list-style:none;counter-reset:latexitem;padding-left:2rem}.latex-enumerate.paren>li{counter-increment:latexitem;position:relative}.latex-enumerate.lower-roman.paren>li::before{content:"(" counter(latexitem,lower-roman) ")";position:absolute;left:-2rem}.latex-enumerate.upper-roman.paren>li::before{content:"(" counter(latexitem,upper-roman) ")";position:absolute;left:-2rem}.latex-enumerate.lower-alpha.paren>li::before{content:"(" counter(latexitem,lower-alpha) ")";position:absolute;left:-2rem}.latex-enumerate.upper-alpha.paren>li::before{content:"(" counter(latexitem,upper-alpha) ")";position:absolute;left:-2rem}.latex-centerline{text-align:center;margin:.35rem 0}.latex-itemize{list-style-type:disc}
.imgthumb{width:90px;height:68px;object-fit:cover;border-radius:8px;border:1px solid #ddd}.sticky{position:sticky;top:1rem}.editor-sidebar{position:sticky;top:1rem;max-height:calc(100vh - 2rem);overflow-y:auto;overscroll-behavior:contain;scrollbar-gutter:stable}.required-star{color:#b42318;margin-left:.15rem}.status-row{display:flex;flex-wrap:wrap;gap:.35rem;margin-top:.55rem}.section-label{font-size:.78rem;letter-spacing:.02em;color:#6c757d;text-transform:uppercase}.foldbox{background:#fff;border:1px solid #e1e5ea;border-radius:14px;margin-bottom:1rem;overflow:hidden}.foldbox>summary{cursor:pointer;list-style:none;padding:1rem;font-weight:600;display:flex;align-items:center;justify-content:space-between}.foldbox>summary::-webkit-details-marker{display:none}.foldbox>summary::after{content:'展开';font-size:.82rem;font-weight:400;color:#6c757d}.foldbox[open]>summary::after{content:'收起'}.foldbox-body{border-top:1px solid #e9ecef;padding:1rem}
@media (max-width:991.98px){.editor-sidebar{position:static;max-height:none;overflow:visible}}
</style>
<script>window.MathJax={tex:{inlineMath:[['$','$'],['\\(','\\)']],displayMath:[['$$','$$'],['\\[','\\]']],processEscapes:true},svg:{fontCache:'global'}};</script>
<script async src="{{ url_for('static', filename='vendor/mathjax/tex-svg-full.js') }}"></script>
</head>
<body>
<nav class="navbar bg-body-tertiary border-bottom mb-4"><div class="container">
<a class="navbar-brand fw-bold" href="{{ url_for('index') }}">MathBank</a>
<div class="d-flex gap-2"><a class="btn btn-outline-dark" href="{{ url_for('random_paper') }}">随机组卷</a><a class="btn btn-outline-primary" href="{{ url_for('selection') }}">已选 <span id="selection-count" class="badge text-bg-primary">{{ session.get('selection',[])|length }}</span></a><a class="btn btn-outline-secondary" href="{{ url_for('settings_page') }}">分类 / Tag</a><a class="btn btn-primary" href="{{ url_for('problem_new') }}">新建题目</a></div>
</div></nav>
<main class="container pb-5">
{% with msgs=get_flashed_messages(with_categories=true) %}{% for cat,msg in msgs %}<div class="alert alert-{{cat}}">{{msg}}</div>{% endfor %}{% endwith %}
{% block content %}{% endblock %}</main>
<script>
async function toggleSelection(id,btn){const fd=new FormData();const r=await fetch(`/selection/${id}/toggle`,{method:'POST',headers:{'X-Requested-With':'XMLHttpRequest'},body:fd});if(!r.ok)return;const d=await r.json();btn.className=d.selected?'btn btn-primary':'btn btn-outline-primary';btn.textContent=d.selected?'已选择':'选择';document.getElementById('selection-count').textContent=d.count}
</script>{% block scripts %}{% endblock %}</body></html>'''

INDEX = r'''{% extends "base.html" %}{% block title %}总题库 · MathBank{% endblock %}{% block content %}
<h1 class="h3">总题库</h1>
<div class="d-flex justify-content-between align-items-center gap-3 mb-3">
  <div class="text-secondary">当前筛选：{{problems|length}} 道题</div>
  <form method="post" action="{{url_for('selection_select_many')}}" class="m-0">
    {% for p in problems %}<input type="hidden" name="problem_ids" value="{{p.id}}">{% endfor %}
    <input type="hidden" name="next" value="{{request.full_path}}">
    <button class="btn btn-outline-primary" type="submit" {% if not problems %}disabled{% endif %}>全选当前筛选结果</button>
  </form>
</div>
<form class="filterx mb-3" method="get"><input type="hidden" name="sort" value="{{filters.sort}}"><div class="row g-2">
<div class="col-lg-2"><input class="form-control" name="q" value="{{filters.q}}" placeholder="搜索题目 / 内容"></div>
<div class="col-lg-2"><select class="form-select" name="source"><option value="">全部来源</option>{% for x in sources %}<option value="{{x.id}}" {% if filters.source==x.id|string %}selected{% endif %}>{{x.name}}</option>{% endfor %}</select></div>
<div class="col-lg-2"><select class="form-select" name="type"><option value="">全部题型</option>{% for x in types %}<option value="{{x.id}}" {% if filters.type==x.id|string %}selected{% endif %}>{{x.name}}</option>{% endfor %}</select></div>
<div class="col-lg-2"><select class="form-select" name="tag" id="filterTag"><option value="">全部大 Tag</option>{% for x in tags %}<option value="{{x.id}}" {% if filters.tag==x.id|string %}selected{% endif %}>{{x.name}}{% if not x.is_visible %}（隐藏）{% endif %}</option>{% endfor %}</select></div>
<div class="col-lg-2"><select class="form-select" name="specific_tag" id="filterSpecificTag"><option value="">全部 Specific Tag</option>{% for x in specific_tags %}<option value="{{x.id}}" data-parent="{{x.tag_id}}" {% if filters.specific_tag==x.id|string %}selected{% endif %}>{{x.tag_name}} › {{x.name}}</option>{% endfor %}</select></div>
<div class="col-lg-1"><select class="form-select" name="difficulty"><option value="">难度</option>{% for n in ['1','2','3','4','5'] %}<option value="{{n}}" {% if filters.difficulty==n %}selected{% endif %}>{{n}}</option>{% endfor %}</select></div>
<div class="col-lg-1 d-grid"><button class="btn btn-dark">筛选</button></div></div></form>
<form class="d-flex justify-content-end align-items-center gap-2 mb-4" method="get">
<input type="hidden" name="q" value="{{filters.q}}"><input type="hidden" name="source" value="{{filters.source}}"><input type="hidden" name="type" value="{{filters.type}}"><input type="hidden" name="tag" value="{{filters.tag}}"><input type="hidden" name="specific_tag" value="{{filters.specific_tag}}"><input type="hidden" name="difficulty" value="{{filters.difficulty}}">
<label class="small text-secondary mb-0" for="sortSelect">排序方式</label>
<select class="form-select form-select-sm" id="sortSelect" name="sort" style="width:190px">
<option value="source_detail" {% if filters.sort=='source_detail' %}selected{% endif %}>来源细节（默认）</option>
<option value="difficulty" {% if filters.sort=='difficulty' %}selected{% endif %}>难度</option>
<option value="type" {% if filters.sort=='type' %}selected{% endif %}>题目类型</option>
</select>
<button class="btn btn-sm btn-outline-dark" type="submit">排序</button>
</form>
<div class="d-grid gap-3">
{% for p in problems %}
<article class="cardx"><div class="d-flex justify-content-between gap-3"><div class="flex-grow-1">
<h2 class="h5"><a class="text-decoration-none" href="{{url_for('problem_detail',problem_id=p.id)}}">{{p.title}}</a></h2>
<div class="meta mb-2">{% if p.source_name %}<span class="badge text-bg-light border">{{p.source_name}}</span>{% endif %}{% if p.source_detail %}<span class="text-secondary">{{p.source_detail}}</span>{% endif %}{% for x in p.types %}<span class="badge bg-info-subtle text-info-emphasis border border-info-subtle">{{x.name}}</span>{% endfor %}{% for x in p.tags %}<span class="badge rounded-pill text-bg-secondary">#{{x.name}}</span>{% endfor %}{% for x in p.specific_tags %}<span class="badge rounded-pill bg-light text-dark border">{{x.tag_name}} › {{x.name}}</span>{% endfor %}{% if p.difficulty %}<span class="badge text-bg-warning">难度 {{p.difficulty}}</span>{% endif %}</div>
<div class="status-row">
{% if not p.answer_latex|trim %}<span class="badge text-bg-danger">Answer：无</span>{% elif p.answer_complete %}<span class="badge text-bg-success">Answer：完整</span>{% else %}<span class="badge text-bg-warning">Answer：未完成</span>{% endif %}
<span class="badge {% if p.hint_latex|trim %}text-bg-success{% else %}text-bg-light border text-secondary{% endif %}">Hint：{% if p.hint_latex|trim %}有{% else %}无{% endif %}</span>
<span class="badge {% if p.remark_latex|trim %}text-bg-success{% else %}text-bg-light border text-secondary{% endif %}">Remark：{% if p.remark_latex|trim %}有{% else %}无{% endif %}</span>
<span class="badge {% if p.exercise_latex|trim %}text-bg-success{% else %}text-bg-light border text-secondary{% endif %}">Exercise：{% if p.exercise_latex|trim %}有{% else %}无{% endif %}</span>
</div>
<div class="raw mt-2">{{p.question_latex|truncate(230)}}</div></div>
<div class="d-flex flex-column gap-2"><button class="btn {% if p.id in selected %}btn-primary{% else %}btn-outline-primary{% endif %}" onclick="toggleSelection({{p.id}},this)">{% if p.id in selected %}已选择{% else %}选择{% endif %}</button><a class="btn btn-outline-secondary" href="{{url_for('problem_edit',problem_id=p.id)}}">编辑</a></div>
</div></article>
{% else %}<div class="alert alert-light border">没有符合条件的题目。</div>{% endfor %}</div>
{% endblock %}
{% block scripts %}<script>
const filterTag=document.getElementById('filterTag');
const filterSpecific=document.getElementById('filterSpecificTag');
if(filterTag&&filterSpecific){
  const allSpecific=[...filterSpecific.options].slice(1).map(o=>({value:o.value,parent:o.dataset.parent,text:o.textContent,selected:o.selected}));
  function refreshSpecificFilter(reset=false){
    const parent=filterTag.value;
    const current=reset?'':filterSpecific.value;
    filterSpecific.innerHTML='<option value="">全部 Specific Tag</option>';
    allSpecific.filter(x=>!parent||x.parent===parent).forEach(x=>{
      const o=document.createElement('option');o.value=x.value;o.textContent=x.text;if(x.value===current)o.selected=true;filterSpecific.appendChild(o);
    });
    if(current&&![...filterSpecific.options].some(o=>o.value===current))filterSpecific.value='';
  }
  filterTag.addEventListener('change',()=>refreshSpecificFilter(true));
  refreshSpecificFilter(false);
}
</script>{% endblock %}'''

DETAIL = r'''{% extends "base.html" %}{% block title %}{{problem.title}} · MathBank{% endblock %}{% block content %}
<div class="d-flex justify-content-between gap-3"><div><h1 class="h3">{{problem.title}}</h1><div class="meta">{% if problem.source_name %}<span class="badge text-bg-light border">{{problem.source_name}}</span>{% endif %}{% if problem.source_detail %}<span class="text-secondary">{{problem.source_detail}}</span>{% endif %}{% for x in types %}<span class="badge bg-info-subtle text-info-emphasis border border-info-subtle">{{x.name}}</span>{% endfor %}{% for x in tags %}<span class="badge rounded-pill text-bg-secondary">#{{x.name}}</span>{% endfor %}{% for x in specific_tags %}<span class="badge rounded-pill bg-light text-dark border">{{x.tag_name}} › {{x.name}}</span>{% endfor %}{% if problem.difficulty %}<span class="badge text-bg-warning">难度 {{problem.difficulty}}</span>{% endif %}</div>
<div class="status-row">{% if not problem.answer_latex|trim %}<span class="badge text-bg-danger">Answer：无</span>{% elif problem.answer_complete %}<span class="badge text-bg-success">Answer：完整</span>{% else %}<span class="badge text-bg-warning">Answer：未完成</span>{% endif %}<span class="badge {% if problem.hint_latex|trim %}text-bg-success{% else %}text-bg-light border text-secondary{% endif %}">Hint：{% if problem.hint_latex|trim %}有{% else %}无{% endif %}</span><span class="badge {% if problem.remark_latex|trim %}text-bg-success{% else %}text-bg-light border text-secondary{% endif %}">Remark：{% if problem.remark_latex|trim %}有{% else %}无{% endif %}</span><span class="badge {% if problem.exercise_latex|trim %}text-bg-success{% else %}text-bg-light border text-secondary{% endif %}">Exercise：{% if problem.exercise_latex|trim %}有{% else %}无{% endif %}</span></div>
</div><div class="d-flex gap-2"><button class="btn {% if is_selected %}btn-primary{% else %}btn-outline-primary{% endif %}" onclick="toggleSelection({{problem.id}},this)">{% if is_selected %}已选择{% else %}选择{% endif %}</button><a class="btn btn-outline-secondary" href="{{url_for('problem_edit',problem_id=problem.id)}}">编辑</a></div></div>
<section class="cardx mt-4 mb-3"><div class="section-label mb-2">题目</div><div class="latex">{{question_html|safe}}</div></section>
{% if problem.answer_latex %}<section class="cardx mb-3"><div class="d-flex justify-content-between align-items-center"><div><span class="section-label">答案</span> {% if problem.answer_complete %}<span class="badge text-bg-success ms-2">已完整</span>{% else %}<span class="badge text-bg-warning ms-2">未完成</span>{% endif %}</div><button id="ansBtn" class="btn btn-sm btn-outline-dark">{% if problem.answer_default_visible %}隐藏答案{% else %}显示答案{% endif %}</button></div><div id="ans" class="latex mt-3 {% if not problem.answer_default_visible %}d-none{% endif %}">{{answer_html|safe}}</div></section>{% endif %}
{% if problem.hint_latex %}<section class="cardx mb-3"><div class="section-label mb-2">Hint</div><div class="latex">{{hint_html|safe}}</div></section>{% endif %}
{% if problem.remark_latex %}<section class="cardx mb-3"><div class="section-label mb-2">Remark</div><div class="latex">{{remark_html|safe}}</div></section>{% endif %}
{% if problem.exercise_latex %}<section class="cardx"><div class="section-label mb-2">Exercise</div><div class="latex">{{exercise_html|safe}}</div></section>{% endif %}
{% endblock %}{% block scripts %}<script>const b=document.getElementById('ansBtn'),a=document.getElementById('ans');if(b&&a)b.onclick=()=>{const h=a.classList.toggle('d-none');b.textContent=h?'显示答案':'隐藏答案'}</script>{% endblock %}'''

FORM = r'''{% extends "base.html" %}{% block title %}{% if problem %}编辑题目{% else %}新建题目{% endif %} · MathBank{% endblock %}{% block content %}
<div class="d-flex justify-content-between align-items-center gap-3 mb-3">
  <h1 class="h3 mb-0">{% if problem %}编辑题目{% else %}新建题目{% endif %}</h1>
  <button class="btn btn-primary px-4" type="submit" form="problemForm">保存</button>
</div>
<form id="problemForm" method="post" enctype="multipart/form-data"><div class="row g-3"><div class="col-lg-8">

<div class="cardx mb-3"><label class="form-label fw-semibold">题目名称<span class="required-star">*</span></label><input class="form-control" name="title" required value="{{request.form.get('title', problem.title if problem else '')}}"></div>

<div class="cardx mb-3"><div class="d-flex justify-content-between"><label class="form-label fw-semibold">题目 LaTeX<span class="required-star">*</span></label><button class="btn btn-sm btn-outline-secondary" type="button" onclick="preview('question_latex','qpreview')">刷新预览</button></div><textarea id="question_latex" class="latex-editor" name="question_latex" required>{{request.form.get('question_latex', problem.question_latex if problem else '')}}</textarea><div class="small text-secondary mt-2">预览</div><div id="qpreview" class="preview"></div></div>

<div class="cardx mb-3"><div class="d-flex justify-content-between"><label class="form-label fw-semibold">答案 LaTeX</label><button class="btn btn-sm btn-outline-secondary" type="button" onclick="preview('answer_latex','apreview')">刷新预览</button></div><textarea id="answer_latex" class="latex-editor" name="answer_latex">{{request.form.get('answer_latex', problem.answer_latex if problem else '')}}</textarea><div class="form-check mt-3"><input class="form-check-input" type="checkbox" name="answer_complete" id="answer_complete" {% if request.method=='POST' %}{% if request.form.get('answer_complete') %}checked{% endif %}{% elif problem and problem.answer_complete %}checked{% endif %}><label class="form-check-label fw-semibold" for="answer_complete">答案已填写完整</label><div class="form-text">答案可以暂时留空或只写一部分；只有确认已经写完时才勾选。</div></div><div class="small text-secondary mt-2">预览</div><div id="apreview" class="preview"></div></div>

<details class="foldbox"><summary><span>Hint LaTeX <span class="text-secondary fw-normal">（可选）</span></span></summary><div class="foldbox-body"><div class="d-flex justify-content-end mb-2"><button class="btn btn-sm btn-outline-secondary" type="button" onclick="preview('hint_latex','hpreview')">刷新预览</button></div><textarea id="hint_latex" class="latex-editor optional" name="hint_latex">{{request.form.get('hint_latex', problem.hint_latex if problem else '')}}</textarea><div class="small text-secondary mt-2">预览</div><div id="hpreview" class="preview"></div></div></details>

<details class="foldbox"><summary><span>Remark LaTeX <span class="text-secondary fw-normal">（可选）</span></span></summary><div class="foldbox-body"><div class="d-flex justify-content-end mb-2"><button class="btn btn-sm btn-outline-secondary" type="button" onclick="preview('remark_latex','rpreview')">刷新预览</button></div><textarea id="remark_latex" class="latex-editor optional" name="remark_latex">{{request.form.get('remark_latex', problem.remark_latex if problem else '')}}</textarea><div class="small text-secondary mt-2">预览</div><div id="rpreview" class="preview"></div></div></details>

<details class="foldbox"><summary><span>Exercise LaTeX <span class="text-secondary fw-normal">（可选）</span></span></summary><div class="foldbox-body"><div class="d-flex justify-content-end mb-2"><button class="btn btn-sm btn-outline-secondary" type="button" onclick="preview('exercise_latex','epreview')">刷新预览</button></div><textarea id="exercise_latex" class="latex-editor optional" name="exercise_latex">{{request.form.get('exercise_latex', problem.exercise_latex if problem else '')}}</textarea><div class="small text-secondary mt-2">预览</div><div id="epreview" class="preview"></div></div></details>

<div class="cardx mb-3"><label class="form-label fw-semibold">上传图片</label><input class="form-control" type="file" name="images" multiple accept="image/*,.pdf"><div class="form-text">保存后会生成可直接复制进 LaTeX 的 includegraphics 代码。</div></div>

{% if problem %}<div class="cardx"><h2 class="h6">已上传图片</h2>{% for img in images %}<div class="d-flex gap-3 align-items-center border-top py-2">{% if not img.path.endswith('.pdf') %}<img class="imgthumb" src="{{url_for('uploaded_file',filename=img.path)}}">{% endif %}<div class="flex-grow-1"><code>\includegraphics[width=0.7\textwidth]{ {{- img.path -}} }</code><div class="small text-secondary">{{img.original_name}}</div></div><button type="submit" formnovalidate formaction="{{url_for('image_delete',image_id=img.id)}}" class="btn btn-sm btn-outline-danger">删除</button></div>{% else %}<div class="text-secondary">暂无图片。</div>{% endfor %}</div>{% endif %}
</div>

<div class="col-lg-4"><div class="cardx editor-sidebar">
<label class="form-label fw-semibold">来源<span class="required-star">*</span></label><select class="form-select mb-3" name="source_id" required><option value="">请选择来源</option>{% for x in sources %}{% set current_source=request.form.get('source_id', problem.source_id|string if problem and problem.source_id else '') %}<option value="{{x.id}}" {% if current_source==x.id|string %}selected{% endif %}>{{x.name}}</option>{% endfor %}</select>

<label class="form-label fw-semibold">来源细节<span class="required-star">*</span></label><input class="form-control mb-3" name="source_detail" required value="{{request.form.get('source_detail', problem.source_detail if problem else '')}}" placeholder="STEP 2023 II Q5">

<label class="form-label fw-semibold">题目类型<span class="required-star">*</span></label><div class="mb-3" id="typeGroup">{% for x in types %}<div class="form-check"><input class="form-check-input" type="checkbox" name="type_ids" value="{{x.id}}" id="type{{x.id}}" {% if x.id in selected_type_ids %}checked{% endif %}><label class="form-check-label" for="type{{x.id}}">{{x.name}}</label></div>{% endfor %}</div>

<label class="form-label fw-semibold">Tags<span class="required-star">*</span></label><div class="mb-3" id="tagGroup">
{% for x in tags %}<div class="border rounded p-2 mb-2 bg-white">
  <div class="form-check"><input class="form-check-input big-tag-checkbox" type="checkbox" name="tag_ids" value="{{x.id}}" id="tag{{x.id}}" {% if x.id in selected_tag_ids %}checked{% endif %}><label class="form-check-label fw-semibold" for="tag{{x.id}}">{{x.name}}{% if not x.is_visible %}（隐藏）{% endif %}</label></div>
  <div class="specific-tag-editor ms-4 mt-2" data-tag-id="{{x.id}}" {% if x.id not in selected_tag_ids %}hidden{% endif %}>
    <label class="form-label small mb-1">Specific Tag <span class="text-secondary">（可选）</span></label>
    <input class="form-control form-control-sm" name="specific_tag_{{x.id}}" value="{{request.form.get('specific_tag_' ~ x.id, specific_tag_values.get(x.id, ''))}}" list="specificTagList{{x.id}}" placeholder="例如 Factor Theorem">
    <div class="form-text">属于 {{x.name}} 的进一步分类；多个可用逗号分隔。</div>
    <datalist id="specificTagList{{x.id}}">{% for st in specific_tags_by_parent.get(x.id, []) %}<option value="{{st.name}}">{% endfor %}</datalist>
  </div>
</div>{% endfor %}</div>

<label class="form-label fw-semibold">难度<span class="required-star">*</span></label><select class="form-select mb-3" name="difficulty" required><option value="">请选择难度</option>{% for n in [1,2,3,4,5] %}{% set current_diff=request.form.get('difficulty', problem.difficulty|string if problem and problem.difficulty else '') %}<option value="{{n}}" {% if current_diff==n|string %}selected{% endif %}>{{n}}</option>{% endfor %}</select>

{% set advanced_on = request.form.get('answer_layout_mode') == 'advanced' if request.method=='POST' else (problem and problem.answer_layout_mode == 'advanced') %}
<div class="border rounded p-3 mb-3 bg-light" id="answerSpacePanel">
  <div class="d-flex justify-content-between align-items-center gap-2 mb-3">
    <div class="fw-semibold">答题空间 <span class="text-secondary fw-normal">（可选）</span></div>
    <button class="btn btn-sm btn-outline-primary" type="button" id="advancedLayoutButton">高级设置</button>
  </div>

  <div id="simpleAnswerSpace" class="{% if advanced_on %}opacity-50{% endif %}">
    <div class="border rounded p-3 mb-3 bg-white">
      <div class="fw-semibold mb-2">横线答题区</div>
      <label class="form-label small">灰色答题横线（行）</label>
      <input id="answer_space_lines" class="form-control mb-2" type="number" min="0" max="100" step="1" name="answer_space_lines" value="{{request.form.get('answer_space_lines', problem.answer_space_lines if problem else 0)}}">
      <label class="form-label small">横线答题区（页）</label>
      <input id="answer_space_pages" class="form-control" type="number" min="0" max="20" step="1" name="answer_space_pages" value="{{request.form.get('answer_space_pages', problem.answer_space_pages if problem else 0)}}">
      <div class="form-text">页数 &gt; 0 时，本区域优先按页数生成。</div>
    </div>
    <div class="border rounded p-3 bg-white">
      <div class="fw-semibold mb-2">纯空白答题区</div>
      <label class="form-label small">纯空白（行）</label>
      <input id="blank_space_lines" class="form-control mb-2" type="number" min="0" max="100" step="1" name="blank_space_lines" value="{{request.form.get('blank_space_lines', problem.blank_space_lines if problem else 0)}}">
      <label class="form-label small">纯空白（页）</label>
      <input id="blank_space_pages" class="form-control" type="number" min="0" max="20" step="1" name="blank_space_pages" value="{{request.form.get('blank_space_pages', problem.blank_space_pages if problem else 0)}}">
      <div class="form-text">横线区和纯空白区都为 0 时不留答题空间。</div>
    </div>
  </div>

  <div id="advancedLayoutPanel" class="border rounded p-3 mt-3 bg-white" {% if not advanced_on %}hidden{% endif %}>
    <div class="form-check mb-2">
      <input class="form-check-input" type="checkbox" name="answer_layout_mode" value="advanced" id="answer_layout_mode" {% if advanced_on %}checked{% endif %}>
      <label class="form-check-label fw-semibold" for="answer_layout_mode">使用高级答题区布局</label>
    </div>
    <div class="small text-secondary mb-3">启用后，高级布局会替代上面的简单“行数 / 页数”设置；简单设置不会被删除。</div>
    <div class="alert alert-light border py-2 small mb-3">
      Page 1 直接接在题目（以及导出的 Hint）后面；从 Page 2 开始自动新起一页。<br>
      “填满剩余空间”最适合第一页面题目后自动铺横线，也适合整页横线或整页空白。
    </div>
    {% if not problem %}<div class="alert alert-warning py-2 small">如需在高级布局中放图片，请先保存题目并上传图片，再回来选择图片。横线和空白布局可以直接设置。</div>{% endif %}
    <textarea name="answer_layout_json" id="answer_layout_json" hidden>{{request.form.get('answer_layout_json', problem.answer_layout_json if problem else '')}}</textarea>
    <div id="layoutPages"></div>
    <button class="btn btn-sm btn-outline-primary mt-2" type="button" id="addLayoutPage">＋ 添加页面</button>
  </div>
</div>

<div class="form-check mb-2"><input class="form-check-input" type="checkbox" name="answer_default_visible" id="adv" {% if request.method=='POST' %}{% if request.form.get('answer_default_visible') %}checked{% endif %}{% elif problem and problem.answer_default_visible %}checked{% endif %}><label class="form-check-label" for="adv">答案默认展开</label></div>
<div class="form-check mb-3"><input class="form-check-input" type="checkbox" name="enabled" id="enabled" {% if request.method=='POST' %}{% if request.form.get('enabled') %}checked{% endif %}{% elif not problem or problem.enabled %}checked{% endif %}><label class="form-check-label" for="enabled">启用题目</label></div>
{% if problem %}<button type="submit" formnovalidate formaction="{{url_for('problem_delete',problem_id=problem.id)}}" class="btn btn-outline-danger w-100 mt-2" onclick="return confirm('确定删除？')">删除题目</button>{% endif %}
</div></div></div></form>
{% endblock %}
{% block scripts %}<script>
async function preview(src,target){const el=document.getElementById(src);if(!el)return;const fd=new FormData();fd.append('latex',el.value);const r=await fetch('{{url_for("preview")}}',{method:'POST',body:fd});const d=await r.json();const t=document.getElementById(target);t.innerHTML=d.html;if(window.MathJax&&MathJax.typesetPromise)await MathJax.typesetPromise([t])}
const previewPairs=[['question_latex','qpreview'],['answer_latex','apreview'],['hint_latex','hpreview'],['remark_latex','rpreview'],['exercise_latex','epreview']];

// ---------------- live XeLaTeX checking ----------------
const latexFieldNames = {
  question_latex: '题目',
  answer_latex: '答案',
  hint_latex: 'Hint',
  remark_latex: 'Remark',
  exercise_latex: 'Exercise'
};

const latexCheckTimers = new Map();
const latexCheckVersions = new Map();

function ensureLatexCheckBox(editor) {
  let box = document.getElementById(editor.id + '_latex_check');
  if (box) return box;
  box = document.createElement('div');
  box.id = editor.id + '_latex_check';
  box.className = 'latex-check-box mt-2';
  box.innerHTML = '<span class="latex-check-muted">LaTeX：等待检查</span>';
  editor.insertAdjacentElement('afterend', box);
  return box;
}

function setLatexCheckState(editor, kind, htmlText) {
  const box = ensureLatexCheckBox(editor);
  const classes = {
    idle: 'latex-check-box latex-check-idle mt-2',
    checking: 'latex-check-box latex-check-checking mt-2',
    ok: 'latex-check-box latex-check-ok mt-2',
    error: 'latex-check-box latex-check-error mt-2',
    warning: 'latex-check-box latex-check-warning mt-2'
  };
  box.className = classes[kind] || classes.idle;
  box.innerHTML = htmlText;

  editor.classList.remove('latex-source-error', 'latex-source-ok');
  if (kind === 'error') editor.classList.add('latex-source-error');
  if (kind === 'ok') editor.classList.add('latex-source-ok');
}

function escapeLatexCheckHtml(value) {
  return String(value == null ? '' : value)
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#039;');
}

function jumpToLatexLine(editor, lineNo) {
  lineNo = Number(lineNo || 0);
  if (!editor || lineNo < 1) return;
  const lines = editor.value.split('\n');
  let start = 0;
  for (let i = 1; i < lineNo && i <= lines.length; i++) {
    start += lines[i - 1].length + 1;
  }
  const end = start + (lines[lineNo - 1] || '').length;
  editor.focus();
  editor.setSelectionRange(start, end);
  const lineHeight = parseFloat(getComputedStyle(editor).lineHeight) || 22;
  editor.scrollTop = Math.max(0, (lineNo - 3) * lineHeight);
}

async function checkLatexEditor(editor, immediate = false) {
  if (!editor) return;
  const oldTimer = latexCheckTimers.get(editor.id);
  if (oldTimer) clearTimeout(oldTimer);

  const version = (latexCheckVersions.get(editor.id) || 0) + 1;
  latexCheckVersions.set(editor.id, version);

  const run = async () => {
    if (latexCheckVersions.get(editor.id) !== version) return;
    const value = editor.value || '';
    if (!value.trim()) {
      setLatexCheckState(editor, 'idle', '<span class="latex-check-muted">LaTeX：空白内容，无需检查</span>');
      return;
    }

    setLatexCheckState(editor, 'checking', '<span>LaTeX：正在用 XeLaTeX 检查…</span>');

    try {
      const response = await fetch('{{ url_for("latex_check") }}', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({field: editor.id, latex: value})
      });

      if (latexCheckVersions.get(editor.id) !== version) return;
      if (!response.ok) {
        setLatexCheckState(editor, 'warning', '<strong>LaTeX 检查服务返回错误。</strong>');
        return;
      }

      const data = await response.json();
      if (!data.available) {
        setLatexCheckState(
          editor,
          'warning',
          '<strong>无法自动检查：</strong> ' + escapeLatexCheckHtml(data.message || '未找到 XeLaTeX。') +
          (data.detail ? '<div class="latex-check-detail">' + escapeLatexCheckHtml(data.detail) + '</div>' : '')
        );
        return;
      }

      if (data.ok) {
        setLatexCheckState(
          editor,
          data.empty ? 'idle' : 'ok',
          data.empty ? '<span class="latex-check-muted">LaTeX：空白内容，无需检查</span>' : '<strong>✓ LaTeX 检查通过</strong>'
        );
        return;
      }

      const label = latexFieldNames[editor.id] || editor.id;
      let html = '<strong>✗ ' + escapeLatexCheckHtml(label) + ' LaTeX 有错误</strong>';
      if (data.line) html += ' · 第 <strong>' + Number(data.line) + '</strong> 行';
      html += '<div class="latex-check-message">' + escapeLatexCheckHtml(data.message || 'XeLaTeX 编译失败。') + '</div>';
      if (data.code_line) html += '<pre class="latex-check-code">' + escapeLatexCheckHtml(data.code_line) + '</pre>';
      if (data.line) {
        html += '<button type="button" class="btn btn-sm btn-outline-danger mt-1 latex-jump-btn">跳到第 ' + Number(data.line) + ' 行</button>';
      }
      if (data.detail) {
        html += '<details class="mt-2"><summary>查看 XeLaTeX 详细信息</summary><pre class="latex-check-detail-pre">' + escapeLatexCheckHtml(data.detail) + '</pre></details>';
      }

      setLatexCheckState(editor, 'error', html);
      const jumpButton = ensureLatexCheckBox(editor).querySelector('.latex-jump-btn');
      if (jumpButton && data.line) {
        jumpButton.addEventListener('click', () => jumpToLatexLine(editor, data.line));
      }
    } catch (error) {
      if (latexCheckVersions.get(editor.id) !== version) return;
      setLatexCheckState(
        editor,
        'warning',
        '<strong>LaTeX 检查请求失败：</strong> ' + escapeLatexCheckHtml(error && error.message ? error.message : error)
      );
    }
  };

  if (immediate) await run();
  else latexCheckTimers.set(editor.id, setTimeout(run, 850));
}

async function checkAllLatexEditors() {
  const editors = [...document.querySelectorAll('textarea.latex-editor')];
  const button = document.getElementById('checkAllLatexButton');
  if (button) {
    button.disabled = true;
    button.textContent = '正在检查…';
  }

  // Sequential on purpose: avoid launching five XeLaTeX processes at once.
  for (const editor of editors) await checkLatexEditor(editor, true);

  if (button) {
    button.disabled = false;
    button.textContent = '检查全部 LaTeX';
  }

  const firstError = editors.find(x => x.classList.contains('latex-source-error'));
  if (firstError) firstError.scrollIntoView({behavior: 'smooth', block: 'center'});
}

(function initLiveLatexChecking() {
  const editors = [...document.querySelectorAll('textarea.latex-editor')];
  if (!editors.length) return;

  const style = document.createElement('style');
  style.textContent = `
    .latex-check-box { border-radius: .55rem; padding: .55rem .7rem; font-size: .875rem; line-height: 1.35; border: 1px solid transparent; }
    .latex-check-idle { background: #f8f9fa; border-color: #dee2e6; color: #6c757d; }
    .latex-check-checking { background: #eef6ff; border-color: #b6d4fe; color: #084298; }
    .latex-check-ok { background: #edf8f1; border-color: #badbcc; color: #0f5132; }
    .latex-check-error { background: #fff1f2; border-color: #f1aeb5; color: #842029; }
    .latex-check-warning { background: #fff8e6; border-color: #ffecb5; color: #664d03; }
    .latex-source-error { border-color: #dc3545 !important; box-shadow: 0 0 0 .16rem rgba(220,53,69,.10); }
    .latex-source-ok { border-color: #a3cfbb !important; }
    .latex-check-message { margin-top: .3rem; font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; }
    .latex-check-code, .latex-check-detail-pre { margin: .4rem 0 0; padding: .55rem; white-space: pre-wrap; overflow-wrap: anywhere; background: rgba(255,255,255,.70); border: 1px solid rgba(0,0,0,.08); border-radius: .4rem; color: inherit; font-size: .82rem; }
    .latex-check-detail { margin-top: .3rem; }
    .latex-check-muted { color: #6c757d; }
    .latex-check-toolbar { display: flex; justify-content: flex-end; margin-bottom: .75rem; }
  `;
  document.head.appendChild(style);

  const form = document.getElementById('problemForm') || editors[0].closest('form');
  if (form) {
    const toolbar = document.createElement('div');
    toolbar.className = 'latex-check-toolbar';
    toolbar.innerHTML = '<button id="checkAllLatexButton" type="button" class="btn btn-sm btn-outline-primary">检查全部 LaTeX</button>';
    const firstColumn = form.querySelector('.col-lg-8') || form;
    firstColumn.insertBefore(toolbar, firstColumn.firstChild);
    document.getElementById('checkAllLatexButton').addEventListener('click', checkAllLatexEditors);
  }

  editors.forEach(editor => {
    ensureLatexCheckBox(editor);
    editor.addEventListener('input', () => checkLatexEditor(editor, false));
  });
})();


let timer;function schedule(){clearTimeout(timer);timer=setTimeout(()=>previewPairs.forEach(([s,t])=>preview(s,t)),450)}
previewPairs.forEach(([s])=>{const e=document.getElementById(s);if(e)e.addEventListener('input',schedule)});
window.addEventListener('load',()=>previewPairs.forEach(([s,t])=>preview(s,t)));

function updateSpecificTagEditors(){
  document.querySelectorAll('.big-tag-checkbox').forEach(cb=>{
    const editor=document.querySelector(`.specific-tag-editor[data-tag-id="${cb.value}"]`);
    if(editor)editor.hidden=!cb.checked;
  });
}
document.querySelectorAll('.big-tag-checkbox').forEach(cb=>cb.addEventListener('change',updateSpecificTagEditors));
updateSpecificTagEditors();

const uploadedImages = [
{% for img in images %}{id:{{img.id}}, name:{{img.original_name|tojson}}},{% endfor %}
];
const layoutTextarea=document.getElementById('answer_layout_json');
const layoutPagesEl=document.getElementById('layoutPages');
const modeCheckbox=document.getElementById('answer_layout_mode');
const advancedPanel=document.getElementById('advancedLayoutPanel');
const simplePanel=document.getElementById('simpleAnswerSpace');
let layoutState={version:1,pages:[]};
try{
  const parsed=JSON.parse(layoutTextarea.value||'{}');
  if(parsed&&Array.isArray(parsed.pages))layoutState={version:1,pages:parsed.pages};
}catch(_e){}
if(!layoutState.pages.length)layoutState.pages=[{blocks:[{type:'lines',size_mode:'remaining'}]}];

function syncLayout(){layoutTextarea.value=JSON.stringify(layoutState)}
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function heightModeOptions(type,current){
  const modes=type==='image'?[['percent','页面百分比'],['cm','固定厘米']]:[['remaining','填满剩余空间'],['percent','页面百分比'],['cm','固定厘米']];
  return modes.map(([v,n])=>`<option value="${v}" ${v===current?'selected':''}>${n}</option>`).join('');
}
function imageOptions(current){
  let out='<option value="">请选择已上传图片</option>';
  uploadedImages.forEach(img=>{out+=`<option value="${img.id}" ${Number(current)===Number(img.id)?'selected':''}>${esc(img.name)}</option>`});
  return out;
}
function blockName(type){return type==='lines'?'横线':type==='blank'?'空白':'图片'}
function normaliseBlock(block){
  if(!['lines','blank','image'].includes(block.type))block.type='lines';
  if(block.type==='image'&&block.size_mode==='remaining'){block.size_mode='percent';block.value=40}
  if(!['remaining','percent','cm'].includes(block.size_mode))block.size_mode=block.type==='image'?'percent':'remaining';
  if(block.size_mode!=='remaining'&&(!Number.isFinite(Number(block.value))||Number(block.value)<=0))block.value=block.size_mode==='percent'?40:8;
  if(block.type==='image'&&![-90,0,90,180].includes(Number(block.rotation)))block.rotation=0;
}
function renderLayout(){
  layoutPagesEl.innerHTML='';
  layoutState.pages.forEach((page,pi)=>{
    if(!Array.isArray(page.blocks))page.blocks=[];
    const card=document.createElement('div');
    card.className='border rounded p-2 mb-3';
    card.innerHTML=`<div class="d-flex justify-content-between align-items-center gap-2 mb-2"><div><span class="fw-semibold">Page ${pi+1}</span>${pi===0?'<span class="small text-secondary ms-2">接在题目后</span>':'<span class="small text-secondary ms-2">自动新页</span>'}</div><div class="btn-group btn-group-sm"><button type="button" class="btn btn-outline-secondary page-up" ${pi===0?'disabled':''}>↑</button><button type="button" class="btn btn-outline-secondary page-down" ${pi===layoutState.pages.length-1?'disabled':''}>↓</button><button type="button" class="btn btn-outline-danger page-delete">删除页</button></div></div><div class="layout-blocks"></div><div class="d-flex flex-wrap gap-1 mt-2"><button type="button" class="btn btn-sm btn-outline-secondary add-lines">＋横线</button><button type="button" class="btn btn-sm btn-outline-secondary add-blank">＋空白</button><button type="button" class="btn btn-sm btn-outline-secondary add-image">＋图片</button></div>`;
    card.querySelector('.page-up').onclick=()=>{[layoutState.pages[pi-1],layoutState.pages[pi]]=[layoutState.pages[pi],layoutState.pages[pi-1]];renderLayout()};
    card.querySelector('.page-down').onclick=()=>{[layoutState.pages[pi+1],layoutState.pages[pi]]=[layoutState.pages[pi],layoutState.pages[pi+1]];renderLayout()};
    card.querySelector('.page-delete').onclick=()=>{if(layoutState.pages.length===1){layoutState.pages[0].blocks=[]}else layoutState.pages.splice(pi,1);renderLayout()};
    card.querySelector('.add-lines').onclick=()=>{page.blocks.push({type:'lines',size_mode:'remaining'});renderLayout()};
    card.querySelector('.add-blank').onclick=()=>{page.blocks.push({type:'blank',size_mode:'remaining'});renderLayout()};
    card.querySelector('.add-image').onclick=()=>{page.blocks.push({type:'image',size_mode:'percent',value:40,image_id:'',rotation:0});renderLayout()};
    const blocksEl=card.querySelector('.layout-blocks');
    page.blocks.forEach((block,bi)=>{
      normaliseBlock(block);
      const box=document.createElement('div');
      box.className='border rounded p-2 mb-2 bg-light';
      const sizeValue=block.size_mode==='remaining'?'':block.value;
      box.innerHTML=`<div class="d-flex justify-content-between align-items-center mb-2"><span class="small fw-semibold">区域 ${bi+1} · ${blockName(block.type)}</span><div class="btn-group btn-group-sm"><button type="button" class="btn btn-outline-secondary block-up" ${bi===0?'disabled':''}>↑</button><button type="button" class="btn btn-outline-secondary block-down" ${bi===page.blocks.length-1?'disabled':''}>↓</button><button type="button" class="btn btn-outline-danger block-delete">删除</button></div></div><div class="row g-2"><div class="col-12"><label class="form-label small mb-1">类型</label><select class="form-select form-select-sm block-type"><option value="lines" ${block.type==='lines'?'selected':''}>横线</option><option value="blank" ${block.type==='blank'?'selected':''}>空白</option><option value="image" ${block.type==='image'?'selected':''}>图片</option></select></div><div class="col-7"><label class="form-label small mb-1">高度</label><select class="form-select form-select-sm block-mode">${heightModeOptions(block.type,block.size_mode)}</select></div><div class="col-5 value-wrap" ${block.size_mode==='remaining'?'hidden':''}><label class="form-label small mb-1 value-label">${block.size_mode==='cm'?'厘米':'百分比'}</label><div class="input-group input-group-sm"><input class="form-control block-value" type="number" step="0.5" min="0.5" value="${esc(sizeValue)}"><span class="input-group-text value-unit">${block.size_mode==='cm'?'cm':'%'}</span></div></div></div><div class="image-options mt-2" ${block.type==='image'?'':'hidden'}><label class="form-label small mb-1">图片</label><select class="form-select form-select-sm block-image mb-2">${imageOptions(block.image_id)}</select><label class="form-label small mb-1">旋转</label><select class="form-select form-select-sm block-rotation"><option value="0" ${Number(block.rotation)===0?'selected':''}>不旋转</option><option value="90" ${Number(block.rotation)===90?'selected':''}>顺时针 90°</option><option value="-90" ${Number(block.rotation)===-90?'selected':''}>逆时针 90°</option><option value="180" ${Number(block.rotation)===180?'selected':''}>180°</option></select></div>`;
      box.querySelector('.block-up').onclick=()=>{[page.blocks[bi-1],page.blocks[bi]]=[page.blocks[bi],page.blocks[bi-1]];renderLayout()};
      box.querySelector('.block-down').onclick=()=>{[page.blocks[bi+1],page.blocks[bi]]=[page.blocks[bi],page.blocks[bi+1]];renderLayout()};
      box.querySelector('.block-delete').onclick=()=>{page.blocks.splice(bi,1);renderLayout()};
      box.querySelector('.block-type').onchange=e=>{block.type=e.target.value;normaliseBlock(block);renderLayout()};
      box.querySelector('.block-mode').onchange=e=>{block.size_mode=e.target.value;normaliseBlock(block);renderLayout()};
      const valueInput=box.querySelector('.block-value');if(valueInput)valueInput.oninput=e=>{block.value=Number(e.target.value);syncLayout()};
      const imageInput=box.querySelector('.block-image');if(imageInput)imageInput.onchange=e=>{block.image_id=e.target.value?Number(e.target.value):'';syncLayout()};
      const rotationInput=box.querySelector('.block-rotation');if(rotationInput)rotationInput.onchange=e=>{block.rotation=Number(e.target.value);syncLayout()};
      blocksEl.appendChild(box);
    });
    layoutPagesEl.appendChild(card);
  });
  syncLayout();
}
function updateModeVisual(){
  const on=!!modeCheckbox.checked;
  simplePanel.classList.toggle('opacity-50',on);
  if(on)advancedPanel.hidden=false;
}
document.getElementById('advancedLayoutButton').onclick=()=>{advancedPanel.hidden=!advancedPanel.hidden};
modeCheckbox.onchange=updateModeVisual;
document.getElementById('addLayoutPage').onclick=()=>{layoutState.pages.push({blocks:[]});renderLayout()};
renderLayout();updateModeVisual();

document.getElementById('problemForm').addEventListener('submit',function(e){
  const submitter=e.submitter;
  if(submitter&&submitter.hasAttribute('formnovalidate'))return;
  syncLayout();
  const hasType=[...document.querySelectorAll('input[name="type_ids"]')].some(x=>x.checked);
  const hasTag=[...document.querySelectorAll('input[name="tag_ids"]')].some(x=>x.checked);
  if(!hasType){e.preventDefault();alert('题目类型为必填，请至少选择一个类型。');return;}
  if(!hasTag){e.preventDefault();alert('Tag 为必填，请至少选择一个 Tag。');return;}
  if(document.getElementById('answer_complete').checked&&!document.getElementById('answer_latex').value.trim()){
    e.preventDefault();alert('已勾选“答案已填写完整”，但答案内容为空。');return;
  }
  if(modeCheckbox.checked){
    for(let pi=0;pi<layoutState.pages.length;pi++){
      const blocks=layoutState.pages[pi].blocks||[];
      const remaining=blocks.map((b,i)=>b.size_mode==='remaining'?i:-1).filter(i=>i>=0);
      if(remaining.length>1|| (remaining.length===1&&remaining[0]!==blocks.length-1)){
        e.preventDefault();alert(`Page ${pi+1} 的“填满剩余空间”只能有一个，并且必须放在最后。`);return;
      }
      for(let bi=0;bi<blocks.length;bi++){
        const b=blocks[bi];
        if(b.type==='image'&&!b.image_id){e.preventDefault();alert(`Page ${pi+1} 的图片区域尚未选择图片。`);return;}
        if(b.type==='image'&&b.size_mode==='remaining'){e.preventDefault();alert('图片区域不能使用“填满剩余空间”。');return;}
      }
    }
  }
});
</script>{% endblock %}'''

RANDOM_PAPER = r'''{% extends "base.html" %}{% block title %}随机组卷 · MathBank{% endblock %}{% block content %}
<div class="d-flex justify-content-between align-items-start gap-3 mb-4">
  <div><h1 class="h3 mb-1">随机组卷</h1><div class="text-secondary">在表格中填写各题型、各难度需要的题数。0 表示不抽取；来源和 Tag 均可不限制。</div></div>
  <a class="btn btn-outline-secondary" href="{{url_for('selection')}}">查看当前已选题目</a>
</div>
<form method="post" id="randomPaperForm">
<div class="cardx mb-4">
  <div class="d-flex justify-content-between align-items-start gap-3 mb-3">
    <div><h2 class="h5 mb-1">可选筛选条件</h2><div class="text-secondary small">三个筛选项都支持多选；不勾选表示不限。</div></div>
    <button class="btn btn-sm btn-outline-secondary" type="button" id="clearRandomFilters">清空筛选</button>
  </div>
  <div class="row g-3">
    <div class="col-lg-4">
      <label class="form-label fw-semibold">来源 <span class="text-secondary fw-normal">（可多选）</span></label>
      <div class="border rounded p-2 random-filter-box" style="max-height:240px;overflow:auto">
        {% for x in sources %}<div class="form-check"><input class="form-check-input random-source" type="checkbox" name="source_ids" value="{{x.id}}" id="randomSource{{x.id}}" {% if x.id|string in selected_sources %}checked{% endif %}><label class="form-check-label" for="randomSource{{x.id}}">{{x.name}}</label></div>{% else %}<div class="text-secondary small">还没有来源。</div>{% endfor %}
      </div>
    </div>
    <div class="col-lg-4">
      <label class="form-label fw-semibold">大 Tag <span class="text-secondary fw-normal">（可多选）</span></label>
      <div class="border rounded p-2 random-filter-box" id="randomTagBox" style="max-height:240px;overflow:auto">
        {% for x in tags %}<div class="form-check"><input class="form-check-input random-tag" type="checkbox" name="tag_ids" value="{{x.id}}" id="randomTag{{x.id}}" {% if x.id|string in selected_tags %}checked{% endif %}><label class="form-check-label" for="randomTag{{x.id}}">{{x.name}}{% if not x.is_visible %}（隐藏）{% endif %}</label></div>{% else %}<div class="text-secondary small">还没有 Tag。</div>{% endfor %}
      </div>
    </div>
    <div class="col-lg-4">
      <label class="form-label fw-semibold">Specific Tag <span class="text-secondary fw-normal">（可多选）</span></label>
      <div class="border rounded p-2 random-filter-box" id="randomSpecificTagBox" style="max-height:240px;overflow:auto">
        {% for x in specific_tags %}<div class="form-check random-specific-row" data-parent="{{x.tag_id}}"><input class="form-check-input random-specific" type="checkbox" name="specific_tag_ids" value="{{x.id}}" id="randomSpecific{{x.id}}" {% if x.id|string in selected_specific_tags %}checked{% endif %}><label class="form-check-label" for="randomSpecific{{x.id}}">{{x.tag_name}} › {{x.name}}</label></div>{% else %}<div class="text-secondary small">还没有 Specific Tag。</div>{% endfor %}
      </div>
    </div>
  </div>
  <div class="form-text mt-2">同一栏内多选按“任意一个”匹配；不同栏之间按“同时满足”匹配。例如来源选 TMUA、STEP，表示两者任一来源均可。</div>
</div>

<div class="cardx mb-4">
  <div class="d-flex justify-content-between align-items-end gap-3 mb-3"><div><h2 class="h5 mb-1">题型 × 难度题数</h2><div class="text-secondary small">这是随机组卷唯一必须设置的部分。至少一个格子的题数必须大于 0。</div></div><button class="btn btn-sm btn-outline-secondary" type="button" id="clearRandomCounts">全部清零</button></div>
  <div class="table-responsive">
    <table class="table table-bordered align-middle mb-0">
      <thead class="table-light"><tr><th style="min-width:150px">题型</th>{% for difficulty in [1,2,3,4,5] %}<th class="text-center" style="min-width:110px">难度 {{difficulty}}</th>{% endfor %}<th class="text-center" style="min-width:90px">小计</th></tr></thead>
      <tbody>
      {% for t in types %}<tr><th class="fw-semibold">{{t.name}}</th>{% for difficulty in [1,2,3,4,5] %}{% set field='count_' ~ t.id ~ '_' ~ difficulty %}<td><input class="form-control text-center random-count" type="number" min="0" max="100" step="1" name="{{field}}" value="{{form_counts.get(field,'0')}}" data-row="{{t.id}}"></td>{% endfor %}<td class="text-center fw-semibold"><span class="row-total" data-row-total="{{t.id}}">0</span></td></tr>{% else %}<tr><td colspan="7" class="text-secondary text-center py-4">还没有题目类型，请先到“分类 / Tag”添加题型。</td></tr>{% endfor %}
      </tbody>
      <tfoot class="table-light"><tr><th>总题数</th><td colspan="5"></td><th class="text-center"><span id="grandTotal">0</span></th></tr></tfoot>
    </table>
  </div>
</div>

<div class="d-flex justify-content-between align-items-center gap-3">
  <div class="text-secondary small">生成后会<strong>替换</strong>当前“已选题目”，随后自动进入顺序调整和 PDF 导出页面。同一道题不会重复抽取。</div>
  <button class="btn btn-primary px-4" {% if not types %}disabled{% endif %}>随机生成试卷</button>
</div>
</form>
{% endblock %}
{% block scripts %}<script>
const randomTagChecks=[...document.querySelectorAll('.random-tag')];
const randomSpecificRows=[...document.querySelectorAll('.random-specific-row')];
function refreshRandomSpecificTags(){
  const selectedParents=new Set(randomTagChecks.filter(x=>x.checked).map(x=>x.value));
  randomSpecificRows.forEach(row=>{
    const visible=selectedParents.size===0||selectedParents.has(row.dataset.parent);
    row.style.display=visible?'':'none';
    if(!visible){const cb=row.querySelector('.random-specific');if(cb)cb.checked=false;}
  });
}
randomTagChecks.forEach(cb=>cb.addEventListener('change',refreshRandomSpecificTags));
refreshRandomSpecificTags();
const clearFilters=document.getElementById('clearRandomFilters');
if(clearFilters)clearFilters.addEventListener('click',()=>{
  document.querySelectorAll('.random-source,.random-tag,.random-specific').forEach(cb=>cb.checked=false);
  refreshRandomSpecificTags();
});
function updateRandomTotals(){
  let grand=0;
  document.querySelectorAll('.row-total').forEach(el=>{let total=0;document.querySelectorAll(`.random-count[data-row="${el.dataset.rowTotal}"]`).forEach(inp=>{total+=Math.max(0,parseInt(inp.value||'0',10)||0)});el.textContent=total;grand+=total});
  const g=document.getElementById('grandTotal');if(g)g.textContent=grand;
}
document.querySelectorAll('.random-count').forEach(inp=>inp.addEventListener('input',updateRandomTotals));
const clearBtn=document.getElementById('clearRandomCounts');if(clearBtn)clearBtn.addEventListener('click',()=>{document.querySelectorAll('.random-count').forEach(inp=>inp.value=0);updateRandomTotals()});
updateRandomTotals();
</script>{% endblock %}'''

SELECTION = r'''{% extends "base.html" %}{% block title %}已选题目 · MathBank{% endblock %}{% block content %}
<div class="d-flex justify-content-between align-items-start gap-3"><div><h1 class="h3">已选题目</h1><div class="text-secondary">{{problems|length}} 道题；按题型分 Part。可以直接调整 Part 顺序，以及每个 Part 内题目的位置。PDF 中题号始终全局连续：Question 1, Question 2, Question 3, ...</div></div>{% if problems %}<form method="post" action="{{url_for('selection_clear')}}"><button class="btn btn-outline-danger">清空</button></form>{% endif %}</div>
{% if problems %}
<form method="post" action="{{url_for('selection_auto_sort')}}" class="cardx mt-4 mb-3">
  <div class="d-flex flex-wrap justify-content-between align-items-center gap-3">
    <div>
      <h2 class="h5 mb-1">自动排序</h2>
      <div class="small text-secondary">默认按来源细节中的数字自然排序，例如 Q2 在 Q10 前、TMUA 2016 S2 Q8 在 TMUA 2017 S1 Q2 前。来源优先级完全可选。</div>
    </div>
    <button class="btn btn-primary" type="submit">自动排序</button>
  </div>
  {% if selected_sources %}
  <details class="mt-3">
    <summary class="fw-semibold" style="cursor:pointer">来源优先级（可选）</summary>
    <div class="small text-secondary mt-2 mb-2">只有需要指定某个来源先或后时才填写。数字越小越靠前；全部留空时完全不按来源设优先级。</div>
    <div class="row g-2">
      {% for source in selected_sources %}
      <div class="col-md-6 col-xl-4">
        <div class="input-group input-group-sm">
          <span class="input-group-text flex-grow-1 justify-content-start">{{source.name}}</span>
          <input class="form-control" style="max-width:90px" type="number" min="1" step="1" name="source_priority_{{source.id}}" placeholder="留空">
        </div>
      </div>
      {% endfor %}
    </div>
  </details>
  {% endif %}
</form>
<div class="row g-4 mt-1"><div class="col-lg-8">
{% for group in groups %}<section class="cardx mb-4">
<div class="d-flex justify-content-between align-items-center gap-3 mb-3"><div><h2 class="h5 mb-1">Part {{ 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'[loop.index0] if loop.index0 < 26 else loop.index }}: {{group.type_name}}</h2><div class="small text-secondary">{{group.problems|length}} 道题</div></div>
<form method="post" action="{{url_for('selection_type_position',type_id=group.type_id)}}" class="d-flex align-items-center gap-2"><span class="small text-secondary">Part 调到</span><input class="form-control form-control-sm" style="width:76px" type="number" min="1" max="{{groups|length}}" name="position" value="{{group.part_position}}"><button class="btn btn-sm btn-outline-secondary">调整</button></form></div>
{% for p in group.problems %}<div class="rowx d-flex align-items-center gap-3 mb-2"><div class="fw-bold">Q{{p.global_no}}</div><div class="flex-grow-1"><a class="text-decoration-none fw-semibold" href="{{url_for('problem_detail',problem_id=p.id)}}">{{p.title}}</a><div class="small text-secondary">{{p.source_detail or ''}}</div></div><form method="post" action="{{url_for('selection_problem_position',problem_id=p.id)}}" class="d-flex align-items-center gap-2"><span class="small text-secondary">本 Part 第</span><input class="form-control form-control-sm" style="width:76px" type="number" min="1" max="{{group.problems|length}}" name="position" value="{{p.local_position}}"><button class="btn btn-sm btn-outline-secondary">调整</button></form><form method="post" action="{{url_for('selection_toggle',problem_id=p.id)}}"><input type="hidden" name="next" value="{{url_for('selection')}}"><button class="btn btn-sm btn-outline-danger">移除</button></form></div>{% endfor %}
</section>{% endfor %}</div>
<div class="col-lg-4"><div class="cardx sticky"><h2 class="h5">导出 PDF</h2><form method="get" action="{{url_for('export_pdf')}}"><label class="form-label">标题</label><input class="form-control mb-3" name="title" value="自定义题目集">
<div class="form-check mb-2"><input class="form-check-input" type="checkbox" name="answers" value="1" id="answers"><label class="form-check-label" for="answers">包含答案</label></div>
<div class="form-check mb-2"><input class="form-check-input" type="checkbox" name="hint" value="1" id="export_hint"><label class="form-check-label" for="export_hint">包含 Hint</label></div>
<div class="form-check mb-2"><input class="form-check-input" type="checkbox" name="remark" value="1" id="export_remark"><label class="form-check-label" for="export_remark">包含 Remark</label></div>
<div class="form-check mb-2"><input class="form-check-input" type="checkbox" name="exercise" value="1" id="export_exercise"><label class="form-check-label" for="export_exercise">包含 Exercise</label></div>
<div class="form-check mb-3"><input class="form-check-input" type="checkbox" name="show_difficulty" value="1" id="show_difficulty"><label class="form-check-label" for="show_difficulty">显示难度</label></div>
<button class="btn btn-primary w-100">导出 PDF</button></form></div></div></div>
{% else %}<div class="alert alert-light border mt-4">还没有选择题目。</div>{% endif %}
{% endblock %}'''

SETTINGS = r'''{% extends "base.html" %}{% block title %}分类 / Tag · MathBank{% endblock %}{% block content %}
<h1 class="h3 mb-4">分类 / Tag</h1><div class="row g-4">
<div class="col-lg-4"><div class="cardx"><h2 class="h5">来源</h2><form method="post" class="mb-3"><input type="hidden" name="kind" value="source"><div class="d-flex gap-2"><input class="form-control" name="name" placeholder="例如 STEP" required><button class="btn btn-primary">添加</button></div></form>{% for x in sources %}<div class="border-top py-2"><form method="post" action="{{url_for('settings_rename',kind='source',item_id=x.id)}}" class="d-flex gap-2 mb-2"><input class="form-control form-control-sm" name="name" value="{{x.name}}"><button class="btn btn-sm btn-outline-primary">保存</button></form><form method="post" action="{{url_for('settings_delete',kind='source',item_id=x.id)}}"><button class="btn btn-sm btn-outline-danger" onclick="return confirm('确定删除来源 {{x.name}} 吗？')">删除</button></form></div>{% endfor %}</div></div>
<div class="col-lg-4"><div class="cardx"><h2 class="h5">题目类型</h2><form method="post" class="mb-3"><input type="hidden" name="kind" value="type"><div class="d-flex gap-2"><input class="form-control" name="name" placeholder="例如 单选题" required><button class="btn btn-primary">添加</button></div></form>{% for x in types %}<div class="border-top py-2"><form method="post" action="{{url_for('settings_rename',kind='type',item_id=x.id)}}" class="d-flex gap-2 mb-2"><input class="form-control form-control-sm" name="name" value="{{x.name}}"><button class="btn btn-sm btn-outline-primary">保存</button></form><form method="post" action="{{url_for('settings_delete',kind='type',item_id=x.id)}}"><button class="btn btn-sm btn-outline-danger" onclick="return confirm('确定删除题目类型 {{x.name}} 吗？')">删除</button></form></div>{% endfor %}</div></div>
<div class="col-lg-4"><div class="cardx"><h2 class="h5">Tags</h2><form method="post" class="mb-3"><input type="hidden" name="kind" value="tag"><div class="d-flex gap-2"><input class="form-control" name="name" placeholder="例如 易错" required><button class="btn btn-primary">添加</button></div><div class="form-check mt-2"><input class="form-check-input" type="checkbox" name="is_visible" id="vis" checked><label for="vis" class="form-check-label">前台显示</label></div></form>{% for x in tags %}<div class="border-top py-2"><form method="post" action="{{url_for('settings_rename',kind='tag',item_id=x.id)}}" class="d-flex gap-2 mb-2"><input class="form-control form-control-sm" name="name" value="{{x.name}}"><button class="btn btn-sm btn-outline-primary">保存</button></form><div class="d-flex gap-2"><form method="post" action="{{url_for('tag_toggle',tag_id=x.id)}}"><button class="btn btn-sm {% if x.is_visible %}btn-outline-success{% else %}btn-outline-secondary{% endif %}">{% if x.is_visible %}显示{% else %}隐藏{% endif %}</button></form><form method="post" action="{{url_for('settings_delete',kind='tag',item_id=x.id)}}"><button class="btn btn-sm btn-outline-danger" onclick="return confirm('确定删除 Tag {{x.name}} 吗？')">删除</button></form></div></div>{% endfor %}</div></div>
</div>{% endblock %}'''

PDF_ERROR = r'''{% extends "base.html" %}{% block title %}PDF 导出失败 · MathBank{% endblock %}{% block content %}<h1 class="h3">PDF 导出失败</h1><div class="alert alert-danger"><pre style="white-space:pre-wrap">{{error}}</pre></div><p>下面是本次生成的完整 LaTeX，方便定位错误：</p><textarea class="form-control font-monospace" rows="28">{{tex}}</textarea>{% endblock %}'''

app.jinja_loader = DictLoader(
    {
        "base.html": BASE,
        "index.html": INDEX,
        "detail.html": DETAIL,
        "form.html": FORM,
        "random_paper.html": RANDOM_PAPER,
        "selection.html": SELECTION,
        "settings.html": SETTINGS,
        "pdf_error.html": PDF_ERROR,
    }
)


if __name__ == "__main__":
    app.run(debug=True)
