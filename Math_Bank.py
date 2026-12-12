from __future__ import annotations

import difflib
import html
import gzip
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
import zipfile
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
LESSON_BOOK_DIR = UPLOAD_DIR / "lesson_books"
LESSON_BOOK_DIR.mkdir(exist_ok=True)

# ---------------------------- offline web assets ----------------------------

STATIC_DIR = BASE_DIR / "static"
VENDOR_DIR = STATIC_DIR / "vendor"
BOOTSTRAP_LOCAL = VENDOR_DIR / "bootstrap" / "bootstrap.min.css"
MATHJAX_LOCAL = VENDOR_DIR / "mathjax" / "tex-svg-full.js"
PDFJS_LOCAL = VENDOR_DIR / "pdfjs" / "pdf.min.js"
PDFJS_WORKER_LOCAL = VENDOR_DIR / "pdfjs" / "pdf.worker.min.js"

BOOTSTRAP_URL = "https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css"
MATHJAX_URL = "https://cdn.jsdelivr.net/npm/mathjax@3.2.2/es5/tex-svg-full.js"
PDFJS_URL = "https://cdn.jsdelivr.net/npm/pdfjs-dist@3.11.174/build/pdf.min.js"
PDFJS_WORKER_URL = "https://cdn.jsdelivr.net/npm/pdfjs-dist@3.11.174/build/pdf.worker.min.js"


def _download_asset(url: str, destination: Path) -> bool:
    """Download an asset once. Existing local files are never downloaded again."""
    if destination.exists() and destination.stat().st_size > 0:
        return True

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".tmp")
    try:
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
    pdfjs_ok = _download_asset(PDFJS_URL, PDFJS_LOCAL)
    pdfjs_worker_ok = _download_asset(PDFJS_WORKER_URL, PDFJS_WORKER_LOCAL)
    if not (bootstrap_ok and mathjax_ok and pdfjs_ok and pdfjs_worker_ok):
        missing = []
        if not bootstrap_ok:
            missing.append("Bootstrap")
        if not mathjax_ok:
            missing.append("MathJax")
        if not (pdfjs_ok and pdfjs_worker_ok):
            missing.append("PDF.js")
        print(
            "[MathBank] Offline assets not fully cached: " + ", ".join(missing)
            + ". Start the program once while connected to the internet; it will retry automatically."
        )


ensure_offline_assets()

app = Flask(__name__)
app.secret_key = os.environ.get("MATHBANK_SECRET", "dev-secret-change-me")
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024

ALLOWED_IMAGES = {"png", "jpg", "jpeg", "gif", "webp", "pdf"}
INCLUDEGRAPHICS_RE = re.compile(
    r"\\includegraphics(?:\[(?P<options>[^\]]*)\])?\{(?P<path>[^}]+)\}"
)

UNIVERSITY_TAG_SEED = {
    "Foundations and Logic": [
        "Set Theory", "Mathematical Logic", "Axiomatic Systems", "Model Theory", "Proof Theory",
    ],
    "Algebra": [
        "Linear Algebra", "Abstract Algebra", "Group Theory", "Ring Theory", "Field Theory",
        "Representation Theory", "Homological Algebra", "Category Theory",
    ],
    "Analysis": [
        "Mathematical Analysis", "Real Analysis", "Complex Analysis", "Functional Analysis",
        "Harmonic Analysis", "Ordinary Differential Equations", "Partial Differential Equations",
    ],
    "Geometry": [
        "Analytic Geometry", "Differential Geometry", "Riemannian Geometry", "Algebraic Geometry",
        "Projective Geometry", "Symplectic Geometry",
    ],
    "Topology": [
        "General Topology", "Algebraic Topology", "Differential Topology", "Geometric Topology",
    ],
    "Number Theory": [
        "Elementary Number Theory", "Algebraic Number Theory", "Analytic Number Theory",
        "Arithmetic Geometry", "Diophantine Equations",
    ],
    "Discrete and Combinatorial Mathematics": [
        "Combinatorics", "Graph Theory", "Discrete Structures", "Coding Theory", "Design Theory",
    ],
    "Probability and Statistics": [
        "Probability Theory", "Stochastic Processes", "Mathematical Statistics",
        "Regression and Time Series", "Bayesian Statistics", "Stochastic Analysis",
    ],
    "Computational Mathematics": [
        "Numerical Analysis", "Numerical Linear Algebra", "Scientific Computing",
        "Symbolic Computation", "Optimization Algorithms",
    ],
    "Applied Mathematics": [
        "Operations Research and Optimization", "Dynamical Systems", "Control Theory",
        "Mathematical Modeling", "Mathematical Physics", "Mathematical Finance",
        "Mathematical Biology", "Information Theory and Cryptography",
    ],
}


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
        name TEXT NOT NULL,
        bank TEXT NOT NULL DEFAULT 'high_school',
        description TEXT NOT NULL DEFAULT '',
        UNIQUE(bank, name)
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
        bank TEXT NOT NULL DEFAULT 'high_school',
        source_id INTEGER,
        source_detail TEXT NOT NULL DEFAULT '',
        question_latex TEXT NOT NULL,
        answer_latex TEXT NOT NULL DEFAULT '',
        hint_latex TEXT NOT NULL DEFAULT '',
        remark_latex TEXT NOT NULL DEFAULT '',
        outlook_latex TEXT NOT NULL DEFAULT '',
        exercise_latex TEXT NOT NULL DEFAULT '',
        answer_complete INTEGER NOT NULL DEFAULT 0,
        hint_complete INTEGER NOT NULL DEFAULT 0,
        remark_complete INTEGER NOT NULL DEFAULT 0,
        outlook_complete INTEGER NOT NULL DEFAULT 0,
        exercise_complete INTEGER NOT NULL DEFAULT 0,
        answer_default_visible INTEGER NOT NULL DEFAULT 0,
        difficulty INTEGER,
        answer_space_lines INTEGER NOT NULL DEFAULT 0,
        answer_space_pages INTEGER NOT NULL DEFAULT 0,
        blank_space_lines INTEGER NOT NULL DEFAULT 0,
        blank_space_pages INTEGER NOT NULL DEFAULT 0,
        answer_layout_mode TEXT NOT NULL DEFAULT 'simple',
        answer_layout_json TEXT NOT NULL DEFAULT '',
        score_structure TEXT NOT NULL DEFAULT '',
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

    CREATE TABLE IF NOT EXISTS university_tags (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL COLLATE NOCASE,
        parent_id INTEGER,
        level INTEGER NOT NULL,
        is_visible INTEGER NOT NULL DEFAULT 1,
        UNIQUE(parent_id, name),
        FOREIGN KEY(parent_id) REFERENCES university_tags(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS problem_university_tag_links (
        problem_id INTEGER NOT NULL,
        tag_id INTEGER NOT NULL,
        PRIMARY KEY(problem_id, tag_id),
        FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE,
        FOREIGN KEY(tag_id) REFERENCES university_tags(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS problem_university_leaf_tags (
        problem_id INTEGER PRIMARY KEY,
        parent_tag_id INTEGER NOT NULL,
        name TEXT NOT NULL COLLATE NOCASE,
        FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE,
        FOREIGN KEY(parent_tag_id) REFERENCES university_tags(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS images (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        problem_id INTEGER NOT NULL,
        path TEXT NOT NULL,
        original_name TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS lessons (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL DEFAULT '未命名教案',
        content_latex TEXT NOT NULL DEFAULT '',
        content_format TEXT NOT NULL DEFAULT 'latex',
        contents_name TEXT NOT NULL DEFAULT '目录',
        figure_name TEXT NOT NULL DEFAULT '图',
        table_name TEXT NOT NULL DEFAULT '表',
        references_name TEXT NOT NULL DEFAULT '参考文献',
        book_path TEXT NOT NULL DEFAULT '',
        book_original_name TEXT NOT NULL DEFAULT '',
        book_page INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS lesson_books (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        lesson_id INTEGER NOT NULL,
        book_path TEXT NOT NULL UNIQUE,
        book_original_name TEXT NOT NULL,
        book_page INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        FOREIGN KEY(lesson_id) REFERENCES lessons(id) ON DELETE CASCADE
    );
    CREATE INDEX IF NOT EXISTS lesson_books_lesson ON lesson_books(lesson_id);
    """

    with db() as conn:
        conn.executescript(schema)
        existing_columns = {
            r["name"] for r in conn.execute("PRAGMA table_info(problems)").fetchall()
        }

        migrations = [
            ("bank", "TEXT NOT NULL DEFAULT 'high_school'"),
            ("answer_space_lines", "INTEGER NOT NULL DEFAULT 0"),
            ("answer_space_pages", "INTEGER NOT NULL DEFAULT 0"),
            ("blank_space_lines", "INTEGER NOT NULL DEFAULT 0"),
            ("blank_space_pages", "INTEGER NOT NULL DEFAULT 0"),
            ("answer_layout_mode", "TEXT NOT NULL DEFAULT 'simple'"),
            ("answer_layout_json", "TEXT NOT NULL DEFAULT ''"),
            ("hint_latex", "TEXT NOT NULL DEFAULT ''"),
            ("remark_latex", "TEXT NOT NULL DEFAULT ''"),
            ("outlook_latex", "TEXT NOT NULL DEFAULT ''"),
            ("exercise_latex", "TEXT NOT NULL DEFAULT ''"),
            ("score_structure", "TEXT NOT NULL DEFAULT ''"),
        ]
        for column, declaration in migrations:
            if column not in existing_columns:
                conn.execute(f"ALTER TABLE problems ADD COLUMN {column} {declaration}")
                existing_columns.add(column)

        # Preserve the previous meaning of populated optional sections when
        # introducing their explicit completion checkboxes.
        completion_migrations = [
            ("hint_complete", "hint_latex"),
            ("remark_complete", "remark_latex"),
            ("outlook_complete", "outlook_latex"),
            ("exercise_complete", "exercise_latex"),
        ]
        for completion_column, content_column in completion_migrations:
            if completion_column not in existing_columns:
                conn.execute(
                    f"ALTER TABLE problems ADD COLUMN {completion_column} "
                    "INTEGER NOT NULL DEFAULT 0"
                )
                conn.execute(
                    f"""UPDATE problems
                        SET {completion_column} = CASE
                            WHEN TRIM(COALESCE({content_column}, '')) <> '' THEN 1
                            ELSE 0
                        END"""
                )
                existing_columns.add(completion_column)

        source_columns = {
            r["name"] for r in conn.execute("PRAGMA table_info(sources)").fetchall()
        }
        if "bank" not in source_columns:
            conn.execute(
                "ALTER TABLE sources ADD COLUMN bank TEXT NOT NULL DEFAULT 'high_school'"
            )
            conn.execute(
                """UPDATE sources SET bank='university'
                   WHERE id IN (SELECT DISTINCT source_id FROM problems
                                WHERE bank='university' AND source_id IS NOT NULL)
                     AND id NOT IN (SELECT DISTINCT source_id FROM problems
                                    WHERE bank='high_school' AND source_id IS NOT NULL)"""
            )

        source_name_is_globally_unique = any(
            index["unique"]
            and [
                item["name"]
                for item in conn.execute(
                    f"PRAGMA index_info('{index['name']}')"
                ).fetchall()
            ] == ["name"]
            for index in conn.execute("PRAGMA index_list('sources')").fetchall()
        )
        if source_name_is_globally_unique:
            # Older databases made source names unique across the whole app.
            # Rebuild only this small lookup table so the same name may be used
            # independently in the high-school and university banks.
            conn.commit()
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.executescript(
                """
                CREATE TABLE sources_rebuild (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    bank TEXT NOT NULL DEFAULT 'high_school',
                    description TEXT NOT NULL DEFAULT '',
                    UNIQUE(bank, name)
                );
                INSERT INTO sources_rebuild(id,name,bank,description)
                    SELECT id,name,bank,description FROM sources;
                DROP TABLE sources;
                ALTER TABLE sources_rebuild RENAME TO sources;
                """
            )
            conn.execute("PRAGMA foreign_keys=ON")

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

        lesson_columns = {
            r["name"] for r in conn.execute("PRAGMA table_info(lessons)").fetchall()
        }
        lesson_migrations = [
            ("content_format", "TEXT NOT NULL DEFAULT 'latex'"),
            ("contents_name", "TEXT NOT NULL DEFAULT '目录'"),
            ("figure_name", "TEXT NOT NULL DEFAULT '图'"),
            ("table_name", "TEXT NOT NULL DEFAULT '表'"),
            ("references_name", "TEXT NOT NULL DEFAULT '参考文献'"),
            ("book_path", "TEXT NOT NULL DEFAULT ''"),
            ("book_original_name", "TEXT NOT NULL DEFAULT ''"),
            ("book_page", "INTEGER NOT NULL DEFAULT 1"),
        ]
        for column, declaration in lesson_migrations:
            if column not in lesson_columns:
                conn.execute(f"ALTER TABLE lessons ADD COLUMN {column} {declaration}")

        # Move existing attachments once, retaining the file and reading page.
        conn.execute("""INSERT OR IGNORE INTO lesson_books
            (lesson_id,book_path,book_original_name,book_page,created_at)
            SELECT id,book_path,book_original_name,book_page,created_at
            FROM lessons WHERE book_path<>''""")
        conn.execute("""UPDATE lessons SET book_path='',book_original_name='',book_page=1
            WHERE book_path<>''""")

        if conn.execute("SELECT COUNT(*) FROM university_tags").fetchone()[0] == 0:
            for root_name, child_names in UNIVERSITY_TAG_SEED.items():
                cur = conn.execute(
                    "INSERT INTO university_tags(name,parent_id,level) VALUES (?,NULL,1)",
                    (root_name,),
                )
                root_id = cur.lastrowid
                for child_name in child_names:
                    conn.execute(
                        "INSERT INTO university_tags(name,parent_id,level) VALUES (?,?,2)",
                        (child_name, root_id),
                    )


init_db()

PROBLEM_BANKS = {
    "high_school": "高中题库",
    "university": "大学题库",
}


def sources_for_bank(bank):
    return rows(
        "SELECT * FROM sources WHERE bank=? ORDER BY name",
        (normalise_problem_bank(bank),),
    )


def normalise_problem_bank(value, default="high_school"):
    value = str(value or "").strip()
    return value if value in PROBLEM_BANKS else default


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


def university_tag_tree(visible_only=False):
    query = "SELECT * FROM university_tags"
    if visible_only:
        query += " WHERE is_visible=1"
    raw = [dict(item) for item in rows(query + " ORDER BY name COLLATE NOCASE")]
    by_parent = {}
    for item in raw:
        by_parent.setdefault(item["parent_id"], []).append(item)
    result = []

    def visit(parent_id, parent_path="", depth=1):
        for item in by_parent.get(parent_id, []):
            path = f"{parent_path} › {item['name']}" if parent_path else item["name"]
            enriched = {**item, "level": depth, "depth": depth, "path": path}
            result.append(enriched)
            visit(item["id"], path, depth + 1)

    visit(None)
    return result


def problem_university_tags(problem_id, visible_only=False):
    selected = {
        item["tag_id"]
        for item in rows(
            "SELECT tag_id FROM problem_university_tag_links WHERE problem_id=?",
            (problem_id,),
        )
    }
    result = [
        item for item in university_tag_tree(visible_only=visible_only)
        if item["id"] in selected
    ]
    leaf = row(
        "SELECT parent_tag_id,name FROM problem_university_leaf_tags WHERE problem_id=?",
        (problem_id,),
    )
    if leaf:
        result = [
            {
                **item,
                "path": (
                    f"{item['path']} › {leaf['name']}"
                    if item["id"] == leaf["parent_tag_id"] else item["path"]
                ),
            }
            for item in result
        ]
    return result


def problem_university_leaf_tag(problem_id):
    return row(
        "SELECT parent_tag_id,name FROM problem_university_leaf_tags WHERE problem_id=?",
        (problem_id,),
    )


def university_tag_descendant_ids(tag_id):
    result = rows(
        """WITH RECURSIVE descendants(id) AS (
               SELECT id FROM university_tags WHERE id=?
               UNION ALL
               SELECT t.id FROM university_tags t JOIN descendants d ON t.parent_id=d.id
           ) SELECT id FROM descendants""",
        (tag_id,),
    )
    return [item["id"] for item in result]


def problem_images(problem_id):
    return rows("SELECT * FROM images WHERE problem_id=? ORDER BY id", (problem_id,))


def problem_title_suggestions():
    return [
        item["title"]
        for item in rows(
            """SELECT title, MAX(updated_at) AS last_used
               FROM problems
               WHERE trim(title)<>''
               GROUP BY title COLLATE NOCASE
               ORDER BY last_used DESC, title COLLATE NOCASE"""
        )
    ]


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


def latex_images_for_pdf(raw: str, problem_id=None, preserve_lines=False) -> str:
    r"""Rewrite problem-body \includegraphics references to safe real paths.

    If an image cannot be resolved, emit a visible placeholder instead of
    aborting the whole XeLaTeX compilation.
    """
    if not raw:
        return ""
    if not preserve_lines:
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

    def replace_image(match):
        result = repl(match)
        if preserve_lines:
            result += "\n" * (match.group(0).count("\n") - result.count("\n"))
        return result

    return INCLUDEGRAPHICS_RE.sub(replace_image, raw)


def overleaf_image_filename(raw_path: str, problem_id=None) -> str:
    """Return the original image basename expected inside ``Figure/``."""
    raw = (raw_path or "").strip().strip('"').strip("'").replace("\\", "/")
    resolved = resolve_problem_image(problem_id, raw)
    if resolved is not None:
        try:
            stored_path = resolved.relative_to(UPLOAD_DIR.resolve()).as_posix()
        except ValueError:
            stored_path = ""
        if stored_path:
            image = row(
                "SELECT original_name FROM images WHERE path=? ORDER BY id LIMIT 1",
                (stored_path,),
            )
            if image and image["original_name"]:
                return Path(str(image["original_name"]).replace("\\", "/")).name
        return resolved.name
    return Path(raw).name or raw


def latex_images_for_export(raw: str, problem_id=None) -> str:
    r"""Use image basenames so ``\graphicspath{{Figure/}}`` resolves them."""
    if not raw:
        return ""

    def repl(match):
        options = (match.group("options") or "").strip()
        filename = overleaf_image_filename(match.group("path"), problem_id)
        option_text = f"[{options}]" if options else ""
        return rf"\includegraphics{option_text}{{{filename}}}"

    return INCLUDEGRAPHICS_RE.sub(repl, str(raw))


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

    def remove_answers(source):
        result = []
        i = 0
        command = r"\ans{"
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
            i = j
        return "".join(result)

    raw = remove_answers(raw)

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

    def replace_captions(source):
        result = []
        cursor = 0
        pattern = re.compile(r"\\caption\*?\s*(?:\[[^\]]*\]\s*)?\{")
        while True:
            match = pattern.search(source, cursor)
            if not match:
                result.append(source[cursor:])
                break
            result.append(source[cursor:match.start()])
            content_start = match.end()
            depth = 1
            position = content_start
            while position < len(source) and depth:
                if source[position] == "{":
                    depth += 1
                elif source[position] == "}":
                    depth -= 1
                position += 1
            if depth:
                result.append(source[match.start():])
                break
            content = source[content_start:position - 1]
            key = f"@@CAPTION{len(placeholders)}@@"
            placeholders[key] = (
                '<div class="small text-secondary text-center mt-2">'
                + latex_to_html(content)
                + "</div>"
            )
            result.append(key)
            cursor = position
        return "".join(result)

    raw = replace_captions(raw)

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

    # Protect MathJax input before the prose converter turns LaTeX ``\\``
    # into HTML line breaks. This is essential for align/matrix-style rows.
    # It also makes text-mode \eqref{...} usable in browser previews.
    def math_placeholder(tex, display=False):
        key = f"@@MATH{len(placeholders)}@@"
        tag = "div" if display else "span"
        css = "math-display" if display else "math-inline"
        placeholders[key] = f'<{tag} class="{css}">{html.escape(tex)}</{tag}>'
        return key

    math_environment_re = re.compile(
        r"\\begin\{(?P<env>align\*?|alignat\*?|equation\*?|gather\*?|multline\*?)\}"
        r".*?\\end\{(?P=env)\}",
        re.DOTALL,
    )
    text = math_environment_re.sub(lambda m: math_placeholder(m.group(0), True), text)
    text = re.sub(
        r"\\\[.*?\\\]",
        lambda m: math_placeholder(m.group(0), True),
        text,
        flags=re.DOTALL,
    )
    text = re.sub(
        r"(?<!\\)\$\$.*?(?<!\\)\$\$",
        lambda m: math_placeholder(m.group(0), True),
        text,
        flags=re.DOTALL,
    )
    text = re.sub(
        r"\\\(.*?\\\)",
        lambda m: math_placeholder(m.group(0), False),
        text,
        flags=re.DOTALL,
    )
    text = re.sub(
        r"(?<!\\)\$(?!\$).*?(?<!\\)\$(?!\$)",
        lambda m: math_placeholder(m.group(0), False),
        text,
        flags=re.DOTALL,
    )
    text = re.sub(
        r"\\eqref\{([^{}]+)\}",
        lambda m: math_placeholder(rf"\(\eqref{{{m.group(1)}}}\)", False),
        text,
    )
    text = html.escape(text)

    for pattern, repl in [
        (r"\\textbf\{([^{}]*)\}", r"<strong>\1</strong>"),
        (r"\\textit\{([^{}]*)\}", r"<em>\1</em>"),
        (r"\\emph\{([^{}]*)\}", r"<em>\1</em>"),
        (r"\\underline\{([^{}]*)\}", r"<u>\1</u>"),
        (r"\\section\*?\{([^{}]*)\}", r"<h3>\1</h3>"),
        (r"\\subsection\*?\{([^{}]*)\}", r"<h4>\1</h4>"),
        (r"\\subsubsection\*?\{([^{}]*)\}", r"<h5>\1</h5>"),
        (r"\\paragraph\*?\{([^{}]*)\}", r"<div class=\"fw-semibold mt-3\">\1</div>"),
    ]:
        text = re.sub(pattern, repl, text)

    text = re.sub(
        r"\\begin\{(?:figure|table)\}(?:\[[^\]]*\])?|"
        r"\\end\{(?:figure|table)\}",
        "",
        text,
    )
    text = re.sub(r"\\(?:begin|end)\{(?:document|center|flushleft|flushright)\}", "", text)
    text = re.sub(r"\\(?:bigskip|medskip|smallskip|noindent|par)\b", " ", text)

    def enumerate_css(options):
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
        return css_class

    list_token_re = re.compile(
        r"\\begin\{(?P<begin>enumerate|itemize)\}"
        r"(?:\[(?P<options>[^\]]*)\])?"
        r"|\\end\{(?P<end>enumerate|itemize)\}"
        r"|\\item(?:\[[^\]]*\])?\s*"
    )

    def render_lists(source):
        """Render LaTeX lists while preserving enumitem resume counters."""
        output = []
        cursor = 0
        stack = []
        next_by_level = {}
        next_by_series = {}

        for match in list_token_re.finditer(source):
            output.append(source[cursor:match.start()])
            cursor = match.end()
            begin_kind = match.group("begin")
            end_kind = match.group("end")

            if begin_kind == "itemize":
                stack.append({"kind": "itemize", "count": 0})
                output.append('<ul class="latex-itemize">')
                continue

            if begin_kind == "enumerate":
                options = match.group("options") or ""
                level = sum(entry["kind"] == "enumerate" for entry in stack)
                resume_match = re.search(
                    r"(?:^|,)\s*resume\*?(?:\s*=\s*([A-Za-z][\w:.-]*))?\s*(?=,|$)",
                    options,
                )
                series_match = re.search(
                    r"(?:^|,)\s*series\s*=\s*([A-Za-z][\w:.-]*)\s*(?=,|$)",
                    options,
                )
                start_match = re.search(
                    r"(?:^|,)\s*start\s*=\s*(\d+)\s*(?=,|$)",
                    options,
                )
                series_name = series_match.group(1) if series_match else None
                if resume_match and resume_match.group(1):
                    series_name = resume_match.group(1)

                if start_match:
                    start_value = max(1, int(start_match.group(1)))
                elif resume_match and series_name:
                    start_value = next_by_series.get(series_name, 1)
                elif resume_match:
                    start_value = next_by_level.get(level, 1)
                else:
                    start_value = 1

                stack.append(
                    {
                        "kind": "enumerate",
                        "count": 0,
                        "level": level,
                        "start": start_value,
                        "series": series_name,
                    }
                )
                css_class = enumerate_css(options)
                output.append(
                    f'<ol class="{css_class}" start="{start_value}" '
                    f'style="--latex-start:{start_value - 1}">'
                )
                continue

            if end_kind:
                if stack and stack[-1]["kind"] == end_kind:
                    context = stack.pop()
                    if end_kind == "enumerate":
                        next_value = context["start"] + context["count"]
                        next_by_level[context["level"]] = next_value
                        if context["series"]:
                            next_by_series[context["series"]] = next_value
                output.append("</ol>" if end_kind == "enumerate" else "</ul>")
                continue

            if match.group(0).startswith(r"\item"):
                if stack:
                    stack[-1]["count"] += 1
                output.append("<li>")

        output.append(source[cursor:])
        return "".join(output)

    text = render_lists(text)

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


LATEX_EXPORT_BEGIN_RE = re.compile(r"\\begin\{[^{}]+\}")
LATEX_EXPORT_END_RE = re.compile(r"\\end\{[^{}]+\}")


def indent_latex_export(value: str) -> str:
    """Apply stable two-space indentation without changing LaTeX tokens."""
    output = []
    depth = 0
    for raw_line in str(value or "").strip().splitlines():
        line = raw_line.strip()
        if not line:
            if output and output[-1] != "":
                output.append("")
            continue

        opens = len(LATEX_EXPORT_BEGIN_RE.findall(line)) + (line == r"\[")
        closes = len(LATEX_EXPORT_END_RE.findall(line)) + (line == r"\]")
        leading_close = bool(re.match(r"^\\end\{[^{}]+\}", line) or line == r"\]")
        line_depth = max(0, depth - int(leading_close))
        output.append("  " * line_depth + line)
        depth = max(0, depth + opens - closes)

    while output and output[-1] == "":
        output.pop()
    return "\n".join(output)


def labelled_latex_export_block(label: str, value: str) -> str:
    content = indent_latex_export(value)
    if not content:
        return ""
    heading = rf"\textbf{{{label}:}}"
    first, separator, rest = content.partition("\n")
    if first.startswith((r"\begin{", r"\[")):
        return heading + "\n" + content
    return heading + " " + first + (("\n" + rest) if separator else "")


def build_problem_export_fragment(
    problem,
    *,
    include_answers=True,
    include_hint=True,
    include_remark=True,
    include_exercise=True,
    include_outlook=True,
    show_scores=False,
    include_source=True,
) -> str:
    """Build the qitem-based LaTeX fragment used by single and batch export."""
    problem = dict(problem)
    problem_id = problem.get("id")

    def export_images(value):
        return latex_images_for_export(value or "", problem_id)

    source_parts = [
        str(problem.get("source_name") or "").strip(),
        str(problem.get("source_detail") or "").strip(),
    ]
    source_text = " · ".join(part for part in source_parts if part)
    question_source = export_images(problem.get("question_latex"))
    if show_scores and problem.get("score_structure"):
        try:
            question_source = annotate_latex_scores(
                question_source,
                parse_score_structure(problem.get("score_structure")),
            )
        except ValueError:
            pass
    question = indent_latex_export(question_source)
    question_probe = re.sub(r"\A(?:\s+|%[^\n]*(?:\n|\Z))*", "", question)
    header = r"\qitem"
    if include_source and source_text:
        header += rf"\text{{[{latex_escape_text(source_text)}]}}"
        if question and not question_probe.startswith((r"\begin{", r"\[")):
            header += r"\\"

    blocks = [header + (("\n" + question) if question else "")]

    if include_hint:
        block = labelled_latex_export_block(
            "Hint", export_images(problem.get("hint_latex"))
        )
        if block:
            blocks.append(block)

    if include_answers:
        block = labelled_latex_export_block(
            "Idea", export_images(problem.get("answer_latex"))
        )
        if block:
            blocks.append(block)
    else:
        answer_space, fills_page = render_answer_space_latex(problem)
        if answer_space:
            blocks.append(
                indent_latex_export(export_images("\n".join(answer_space)))
            )
        if fills_page and (include_remark or include_exercise or include_outlook):
            blocks.append(r"\newpage")

    for enabled, label, field in (
        (include_remark, "Remark", "remark_latex"),
        (include_exercise, "Exercise", "exercise_latex"),
        (include_outlook, "Outlook", "outlook_latex"),
    ):
        if not enabled:
            continue
        block = labelled_latex_export_block(
            label, export_images(problem.get(field))
        )
        if block:
            blocks.append(block)

    blocks.append(r"\clearpage")
    return "\n\n".join(blocks) + "\n"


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


def render_answer_space_latex(problem):
    """Return the saved answer-area commands and whether they fill the page."""
    if (problem.get("answer_layout_mode") or "simple") == "advanced":
        return render_advanced_answer_layout(problem)

    result = []
    line_rows = max(0, int(problem.get("answer_space_lines") or 0))
    line_pages = max(0, int(problem.get("answer_space_pages") or 0))
    blank_rows = max(0, int(problem.get("blank_space_lines") or 0))
    blank_pages = max(0, int(problem.get("blank_space_pages") or 0))
    fills_page = False

    if line_pages:
        result.append(r"\FillAnswerPage")
        fills_page = True
        for _ in range(line_pages - 1):
            result.extend((r"\newpage", r"\FillAnswerPage"))
    elif line_rows:
        result.extend(r"\AnswerRule" for _ in range(line_rows))

    if blank_pages:
        if fills_page:
            result.append(r"\newpage")
        result.append(r"\FillBlankPage")
        fills_page = True
        for _ in range(blank_pages - 1):
            result.extend((r"\newpage", r"\FillBlankPage"))
    elif blank_rows:
        if fills_page:
            result.append(r"\newpage")
            fills_page = False
        result.extend(r"\BlankAnswerLine" for _ in range(blank_rows))

    return result, fills_page


LESSON_STATEMENT_ENVIRONMENTS = (
    {"name": "definition", "label": "Definition", "help": "定义"},
    {"name": "theorem", "label": "Theorem", "help": "定理"},
    {"name": "lemma", "label": "Lemma", "help": "引理"},
    {"name": "proposition", "label": "Proposition", "help": "命题"},
    {"name": "corollary", "label": "Corollary", "help": "推论"},
    {"name": "exercise", "label": "Exercise", "help": "练习"},
    {"name": "example", "label": "Example", "help": "例子"},
    {"name": "remark", "label": "Remark", "help": "备注"},
    {"name": "keypoint", "label": "Key Point", "help": "重点"},
    {"name": "homework", "label": "Homework", "help": "作业"},
)


def _latex_statement_environment_definitions():
    """Build independently registered environments sharing one section counter."""
    blocks = [
        r"\makeatletter",
        r"\newcounter{lessonstatement}[section]",
        r"\renewcommand{\thelessonstatement}{\thesection.\arabic{lessonstatement}}",
    ]
    for statement in LESSON_STATEMENT_ENVIRONMENTS:
        name = statement["name"]
        label = statement["label"]
        blocks.append(
            rf"""\newenvironment{{{name}}}{{%
  \refstepcounter{{lessonstatement}}%
  \def\@currentlabelname{{{label}}}%
  \par\noindent\textbf{{{label} \thelessonstatement:}}\enspace
}}{{\par\medskip}}"""
        )
    blocks.extend(
        (
            r"\makeatother",
            r"\newcommand{\statementref}[1]{\hyperref[#1]{\textcolor{blue}{\nameref*{#1}~\ref*{#1}}}}",
            r"\newcommand{\stref}[1]{\statementref{#1}}",
        )
    )
    return "\n".join(blocks) + "\n"


@app.context_processor
def inject_lesson_statement_environments():
    return {"lesson_statement_environments": LESSON_STATEMENT_ENVIRONMENTS}


def _latex_shared_preamble():
    r"""Shared LaTeX preamble used by BOTH PDF export and live validation.

    Add future ``\\usepackage``, ``\\use...library``, ``\\newcommand``,
    ``\\newenvironment`` and similar global LaTeX definitions here so the
    exported PDF and the live XeLaTeX checker always use the same setup.
    """
    return r"""\usepackage[margin=18mm]{geometry}
\usepackage{amsmath,amssymb,mathtools}
\usepackage{graphicx}
\usepackage{xcolor}
\usepackage{pgfplots}
\usepgfplotslibrary{fillbetween}
\pgfplotsset{compat=1.18}
\usepackage{tcolorbox}
\tcbuselibrary{breakable}
\usepackage{enumitem}

\setlist[enumerate]{
  topsep=0pt,
  partopsep=0pt,
  parsep=0pt,
  before=\vspace{-\parskip}
}

\newlist{choices}{enumerate}{1}
\setlist[choices]{
  label=(\Alph*),
  itemsep=0.3cm,
  topsep=0pt,
  parsep=0pt,
  leftmargin=*
}

\usepackage[normalem]{ulem}
\usepackage{amsthm}
\usepackage{booktabs,array,multicol}
\usepackage[hidelinks]{hyperref}
\setlength{\parindent}{0pt}
\setlength{\parskip}{5pt}
\pagestyle{plain}

\makeatletter
\long\def\@makecaption#1#2{%
  \vskip\abovecaptionskip
  \sbox\@tempboxa{#2}%
  \ifdim\wd\@tempboxa>\hsize
    #2\par
  \else
    \global\@minipagefalse
    \hb@xt@\hsize{\hfil\box\@tempboxa\hfil}%
  \fi
  \vskip\belowcaptionskip
}
\makeatother

\newcounter{question}
\newcommand{\qitem}{%
  \refstepcounter{question}%
  \par\noindent\textbf{Question \thequestion.}\hspace{0.6em}%
}
\newcommand{\qmarks}[1]{\makebox[\linewidth][r]{[#1]}}
\renewcommand{\i}{\text{i}}
\newcommand{\im}{\text{i}}
\newif\ifteacher
\teacherfalse
\newcommand{\ans}[1]{%
  \ifteacher
    \begingroup\color{red}#1\endgroup%
  \else
    % Student version keeps the complete answer layout, but prints it in white.
    \begingroup\color{white}#1\endgroup%
  \fi
}

\colorlet{answerlinecolor}{gray!45}
\newlength{\answerlinethickness}
\setlength{\answerlinethickness}{0.25pt}
\newlength{\answerlinegap}
\setlength{\answerlinegap}{0.6em}

\newcommand{\AnswerRule}{%
  \noindent\textcolor{answerlinecolor}{\rule{\linewidth}{\answerlinethickness}}%
  \par\vspace{\answerlinegap}%
}

\newcount\mathbankanswerlinecount
\newcommand{\AnswerLines}[1]{%
  \par\begingroup
  \mathbankanswerlinecount=#1\relax
  \loop\ifnum\mathbankanswerlinecount>0
    \AnswerRule
    \advance\mathbankanswerlinecount by -1
  \repeat
  \endgroup
}

\newcommand{\FillAnswerPage}{%
  \par
  \vbox to 0pt{}\nointerlineskip
  \leaders\vbox to \dimexpr\baselineskip+\answerlinegap\relax{%
    \hbox to \linewidth{\textcolor{answerlinecolor}{\rule{\linewidth}{\answerlinethickness}}\hfil}%
    \vfil
  }\vfill
  \null
}

\newcommand{\BlankAnswerLine}{%
  \par\vspace{\dimexpr\baselineskip+\answerlinegap\relax}%
}

\newcommand{\FillBlankPage}{%
  \par\vspace*{\fill}\null
}

\newcommand{\RuledAnswerBlock}[1]{%
  \par\noindent
  \vbox to #1{%
    \leaders\vbox to \dimexpr\baselineskip+\answerlinegap\relax{%
      \hbox to \linewidth{\textcolor{answerlinecolor}{\rule{\linewidth}{\answerlinethickness}}\hfil}%
      \vfil
    }\vfill
  }%
  \par
}

\newcommand{\BlankAnswerBlock}[1]{%
  \par\noindent\vbox to #1{\vfil}\par
}
""" + _latex_statement_environment_definitions()


def build_pdf_tex(
    selected,
    title,
    include_answers,
    show_difficulty=False,
    include_hint=False,
    include_remark=False,
    include_outlook=False,
    include_exercise=False,
    show_scores=False,
    include_source=True,
):
    media_root = UPLOAD_DIR.resolve().as_posix().rstrip("/") + "/"
    blocks = []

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

        style = PREVIEW_BOX_STYLES.get(box_kind, PREVIEW_BOX_STYLES["answer"])
        blocks.append(
            rf"\begin{{tcolorbox}}[breakable,title={{{latex_escape_text(label)}}},{style}]"
        )
        blocks.append(r"\noindent " + content)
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
        for p in part_questions:
            question_no += 1

            meta_items = []
            if include_source:
                source_text = " · ".join(
                    str(x).strip()
                    for x in (p.get("source_name"), p.get("source_detail"))
                    if str(x or "").strip()
                )
                if source_text:
                    meta_items.append(source_text)
            if show_difficulty and p.get("difficulty"):
                meta_items.append(f"Difficulty {p['difficulty']}")
            meta = " · ".join(meta_items)

            question_source = p.get("question_latex") or ""
            if show_scores and p.get("score_structure"):
                try:
                    question_source = annotate_latex_scores(
                        question_source,
                        parse_score_structure(p.get("score_structure")),
                    )
                except ValueError:
                    pass
            question_tex = latex_images_for_pdf(
                question_source, p.get("id")
            ).strip()
            block_probe = re.sub(
                r"\A(?:\s+|%[^\n]*(?:\n|\Z))*", "", question_tex
            )

            heading = rf"\noindent\textbf{{Question {question_no}.}}"
            if meta:
                heading += (
                    rf"\hspace{{0.6em}}\textcolor{{gray}}{{\small "
                    rf"{latex_escape_text(meta)}}}"
                )
            if block_probe.startswith(r"\begin{enumerate}"):
                heading += r"\par\vspace{.5\baselineskip}"
            else:
                heading += r"\par\vspace{-\parskip}"

            blocks.append(heading)
            if question_tex:
                # Keep the horizontal-mode guard on the same source paragraph
                # as ordinary text.  A separate ``\noindent`` block creates an
                # empty paragraph before a leading display such as ``\[...\]``.
                # Environments already establish the mode they need and should
                # therefore be emitted without the guard.
                if block_probe.startswith((r"\[", r"\begin{")):
                    blocks.append(question_tex)
                else:
                    blocks.append(r"\noindent " + question_tex)
            blocks.append(r"\par\smallskip")

            if include_hint:
                add_box("Hint", p.get("hint_latex"), "hint", p.get("id"))

            ends_with_full_page_area = False
            if include_answers:
                add_box("Answer", p.get("answer_latex"), "answer", p.get("id"))
            else:
                answer_space, ends_with_full_page_area = render_answer_space_latex(p)
                blocks.extend(answer_space)
                if ends_with_full_page_area and (
                    include_remark or include_outlook or include_exercise
                ):
                    blocks.append(r"\newpage")
                    ends_with_full_page_area = False

            if include_remark:
                add_box("Remark", p.get("remark_latex"), "remark", p.get("id"))
            if include_outlook:
                add_box("Outlook", p.get("outlook_latex"), "outlook", p.get("id"))
            if include_exercise:
                add_box("Exercise", p.get("exercise_latex"), "exercise", p.get("id"))

            # ``\FillAnswerPage`` and ``\FillBlankPage`` use stretchable
            # vertical space.  They need an explicit page boundary so TeX can
            # determine the remaining height and draw all requested rules.
            # Ordinary short questions deliberately get no forced page break.
            if ends_with_full_page_area:
                blocks.append(r"\newpage")

    body = "\n\n".join(blocks)

    shared_preamble = _latex_shared_preamble()
    return rf"""\documentclass[11pt,a4paper]{{ctexart}}
{shared_preamble}\graphicspath{{{{{media_root}}}}}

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

    shared_preamble = _latex_shared_preamble()
    prefix = rf"""\documentclass[11pt,a4paper]{{ctexart}}
{shared_preamble}\graphicspath{{{{{media_root}}}}}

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


PREVIEW_BOX_STYLES = {
    "answer": r"colback=gray!4,colframe=gray!45",
    "hint": r"colback=blue!4,colframe=blue!55!black",
    "remark": r"colback=orange!6,colframe=orange!70!black",
    "outlook": r"colback=violet!5,colframe=violet!65!black",
    "exercise": r"colback=green!4,colframe=green!50!black",
}

PREVIEW_FIELD_BOXES = {
    "answer_latex": ("Answer", "answer"),
    "hint_latex": ("Hint", "hint"),
    "remark_latex": ("Remark", "remark"),
    "outlook_latex": ("Outlook", "outlook"),
    "exercise_latex": ("Exercise", "exercise"),
}


def build_fragment_preview_tex(
    fragment, problem_id=None, teacher=False, field_name="", include_line_info=False
):
    """Build an export-faithful A4 preview and optionally return its source offset."""
    media_root = UPLOAD_DIR.resolve().as_posix().rstrip("/") + "/"
    body = latex_images_for_pdf(fragment or "", problem_id)
    if not body.strip():
        body = r"\mbox{}"
    mode_command = r"\teachertrue" if teacher else r"\teacherfalse"
    box = PREVIEW_FIELD_BOXES.get(field_name)
    if box:
        label, box_kind = box
        before_body = (
            rf"\begin{{tcolorbox}}[breakable,title={{{label}}},"
            + PREVIEW_BOX_STYLES[box_kind]
            + "]\n\\noindent "
        )
        after_body = "\n\\end{tcolorbox}"
    else:
        before_body = ""
        after_body = ""

    prefix = rf"""\documentclass[11pt,a4paper]{{ctexart}}
{_latex_shared_preamble()}\graphicspath{{{{{media_root}}}}}
{mode_command}
\begin{{document}}
"""
    prefix += before_body
    content_start_line = prefix.count("\n") + 1
    tex = prefix + body + after_body + "\n\\end{document}\n"
    if include_line_info:
        return tex, content_start_line, max(1, len((fragment or "").splitlines()))
    return tex


def preview_compile_error(exc):
    """Return one useful, compact XeLaTeX error for a preview response."""
    lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
    for index, line in enumerate(lines):
        if line.startswith("!") or "paper.tex:" in line:
            detail = lines[index + 1] if index + 1 < len(lines) else ""
            return (line + (" " + detail if detail else ""))[:800]
    return (lines[0] if lines else "XeLaTeX 编译失败。")[:800]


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


PREVIEW_SYNC_ROOT = Path(tempfile.gettempdir()) / "mathbank_preview_sync"


def _preview_synctex_command(engine):
    command = shutil.which("synctex")
    if command:
        return command
    sibling = Path(engine).with_name("synctex")
    return str(sibling) if sibling.exists() else None


def _clean_preview_sync_cache(max_age_seconds=3600):
    PREVIEW_SYNC_ROOT.mkdir(parents=True, exist_ok=True)
    now = datetime.now().timestamp()
    for path in PREVIEW_SYNC_ROOT.iterdir():
        try:
            if path.is_dir() and now - path.stat().st_mtime > max_age_seconds:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            continue


def compile_preview_pdf(tex_source, content_start_line, source_lines):
    """Compile a preview and retain its SyncTeX files for inverse search."""
    engine = shutil.which("xelatex")
    if not engine:
        raise RuntimeError(
            "未找到 xelatex。请先安装 MacTeX / TeX Live，并确保 xelatex 在 PATH 中。"
        )

    _clean_preview_sync_cache()
    token = uuid.uuid4().hex
    workdir = PREVIEW_SYNC_ROOT / token
    workdir.mkdir(parents=True)
    (workdir / "paper.tex").write_text(tex_source, encoding="utf-8")
    command = [
        engine,
        "-interaction=nonstopmode",
        "-halt-on-error",
        "-no-shell-escape",
        "-synctex=1",
        "paper.tex",
    ]
    try:
        for pass_number in (1, 2):
            proc = subprocess.run(
                command,
                cwd=workdir,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=60,
            )
            if proc.returncode != 0:
                raise RuntimeError(
                    f"XeLaTeX 第{pass_number}次编译失败：\n" + proc.stdout[-6000:]
                )
        pdf = workdir / "paper.pdf"
        if not pdf.exists():
            raise RuntimeError("XeLaTeX 未生成预览 PDF。")
        metadata = {
            "content_start_line": int(content_start_line),
            "source_line_count": max(1, len(source_lines)),
            "source_lines": source_lines or [""],
            "synctex": _preview_synctex_command(engine),
        }
        (workdir / "metadata.json").write_text(
            json.dumps(metadata, ensure_ascii=False), encoding="utf-8"
        )
        return pdf.read_bytes(), token
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        raise


def _normalise_preview_text(value):
    """Reduce rendered PDF text and LaTeX source to a comparable form."""
    value = str(value or "").lower()
    value = re.sub(r"%[^\n]*", "", value)
    value = re.sub(r"\\(?:begin|end)\s*\{[^{}]*\}", "", value)
    value = re.sub(r"\\(?:label|tag)\s*\{[^{}]*\}", "", value)
    value = re.sub(r"\\(?:notag|nonumber|left|right|displaystyle)\b", "", value)
    value = re.sub(r"\\([a-zA-Z]+)\*?", r"\1", value)
    value = value.replace("&", "").replace("{", "").replace("}", "")
    return "".join(ch for ch in value if ch.isalnum() or ch in "=<>+-*/^∞")


def _preview_text_matched_line(clicked_text, source_lines, fallback_line):
    target = _normalise_preview_text(clicked_text)
    if not target:
        return None
    matches = []
    for index, source in enumerate(source_lines, start=1):
        candidate = _normalise_preview_text(source)
        if not candidate:
            continue
        ratio = difflib.SequenceMatcher(None, target, candidate).ratio()
        if min(len(target), len(candidate)) >= 3 and (target in candidate or candidate in target):
            ratio = max(ratio, 0.88)
        proximity_penalty = min(abs(index - fallback_line), 30) * 0.002
        matches.append((ratio - proximity_penalty, ratio, index))
    if not matches:
        return None
    _adjusted, ratio, line = max(matches)
    threshold = 0.92 if len(target) <= 2 else 0.58
    return line if ratio >= threshold else None


def preview_source_line(token, page, x, y, clicked_text=""):
    """Resolve one PDF point to an editor line using inverse SyncTeX search."""
    if not re.fullmatch(r"[0-9a-f]{32}", token or ""):
        raise ValueError("预览标识无效。")
    workdir = PREVIEW_SYNC_ROOT / token
    metadata_path = workdir / "metadata.json"
    pdf_path = workdir / "paper.pdf"
    if not metadata_path.exists() or not pdf_path.exists():
        raise ValueError("预览已经过期，请先刷新预览。")
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    synctex = metadata.get("synctex")
    generated_line = None
    if synctex and Path(synctex).exists():
        result = subprocess.run(
            [synctex, "edit", "-o", f"{int(page)}:{float(x):.3f}:{float(y):.3f}:paper.pdf"],
            cwd=workdir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=15,
        )
        match = re.search(r"(?m)^Line:(\d+)\s*$", result.stdout)
        if match:
            generated_line = int(match.group(1))

    if generated_line is None:
        sync_path = workdir / "paper.synctex.gz"
        if not sync_path.exists():
            raise ValueError("预览缺少 SyncTeX 定位数据，请先刷新预览。")
        first_line = int(metadata["content_start_line"])
        last_line = first_line + int(metadata["source_line_count"]) - 1
        current_page = None
        leaf_candidates = []
        box_candidates = []
        with gzip.open(sync_path, "rt", encoding="utf-8", errors="replace") as stream:
            for raw_line in stream:
                stripped = raw_line.strip()
                page_match = re.fullmatch(r"\{(\d+)", stripped)
                if page_match:
                    current_page = int(page_match.group(1))
                    continue
                if stripped == "}":
                    current_page = None
                    continue
                if current_page != int(page):
                    continue
                node = re.match(r"^[^0-9-]*1,(\d+):(-?\d+),(-?\d+)", stripped)
                if not node:
                    continue
                source_line, source_x, source_y = map(int, node.groups())
                if first_line <= source_line <= last_line:
                    point_x = source_x / 65536.0
                    point_y = source_y / 65536.0
                    # Glyphs, glue, kern and math nodes follow the visible line
                    # closely.  Large h/v boxes often cover a whole align/list
                    # environment and otherwise pull clicks toward \begin{...}.
                    score = abs(point_y - float(y)) + 0.025 * abs(point_x - float(x))
                    candidate = (score, source_line)
                    if stripped[0] in {"x", "g", "k", "$"}:
                        leaf_candidates.append(candidate)
                    else:
                        box_candidates.append(candidate)
        candidates = leaf_candidates or box_candidates
        if not candidates:
            raise ValueError("这个位置没有对应的源码行，请双击文字或公式附近。")
        generated_line = min(candidates)[1]

    editor_line = generated_line - int(metadata["content_start_line"]) + 1
    line_count = int(metadata["source_line_count"])
    if editor_line < 1 or editor_line > line_count:
        raise ValueError("这个位置位于预览边框或页边距内，没有对应的源码行。")
    text_line = _preview_text_matched_line(
        clicked_text, metadata.get("source_lines") or [], editor_line
    )
    return text_line or editor_line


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


def clear_selection_score_adjustments():
    session.pop("selection_score_overrides", None)
    session.pop("selection_score_target", None)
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


def apply_selection_score_overrides(records):
    score_overrides = session.get("selection_score_overrides", {}) or {}
    for problem in records:
        adjusted = score_overrides.get(str(problem["id"]))
        if adjusted:
            problem["score_structure"] = adjusted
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


# ---------------------------- hierarchical scores ----------------------------

def parse_score_structure(raw, allow_empty=True):
    """Parse score trees such as ``(2,(4,1,2),6)`` into ints/lists."""
    text = str(raw or "").strip()
    if not text:
        if allow_empty:
            return None
        raise ValueError("分值结构不能为空。")
    position = 0
    leaf_count = 0

    def skip_space():
        nonlocal position
        while position < len(text) and text[position].isspace():
            position += 1

    def parse_node(depth=0):
        nonlocal position, leaf_count
        if depth > 10:
            raise ValueError("分值结构最多支持 10 层嵌套。")
        skip_space()
        if position < len(text) and text[position] == "(":
            position += 1
            children = [parse_node(depth + 1)]
            skip_space()
            while position < len(text) and text[position] == ",":
                position += 1
                children.append(parse_node(depth + 1))
                skip_space()
            if position >= len(text) or text[position] != ")":
                raise ValueError("分值结构的括号不完整。")
            position += 1
            if len(children) < 2:
                raise ValueError("一组小问至少要包含两个分值。")
            return children
        start = position
        while position < len(text) and text[position].isdigit():
            position += 1
        if start == position:
            raise ValueError(f"分值结构第 {position + 1} 个字符附近格式不正确。")
        value = int(text[start:position])
        if not 1 <= value <= 999:
            raise ValueError("每个已设置的评分单位必须在 1–999 之间。")
        leaf_count += 1
        if leaf_count > 100:
            raise ValueError("一题最多支持 100 个评分单位。")
        return value

    result = parse_node()
    skip_space()
    if position != len(text):
        raise ValueError(f"分值结构第 {position + 1} 个字符附近有多余内容。")
    return result


def format_score_structure(tree):
    if isinstance(tree, int):
        return str(tree)
    return "(" + ",".join(format_score_structure(x) for x in tree) + ")"


def score_total(tree):
    if tree is None:
        return 0
    if isinstance(tree, int):
        return tree
    return sum(score_total(x) for x in tree)


def replace_score_leaves(tree, values):
    iterator = iter(values)
    def rebuild(node):
        if isinstance(node, int):
            return next(iterator)
        return [rebuild(child) for child in node]
    return rebuild(tree)


SCORE_LIST_TOKEN_RE = re.compile(
    r"\\begin\{(?P<begin>enumerate|choices|itemize)\}(?:\[[^\]]*\])?"
    r"|\\end\{(?P<end>enumerate|choices|itemize)\}"
    r"|\\item(?:\[[^\]]*\])?"
)


def annotate_latex_scores(raw, tree):
    r"""Append ``\qmarks`` at the score tree's chosen list depth.

    A flat score list matches outer items even when those items contain nested
    lists. Nested score lists opt into marking the corresponding inner items.
    If author-written LaTeX cannot be matched safely, retain a right-aligned
    fallback instead of guessing positions and corrupting the question.
    """
    source = str(raw or "")
    if tree is None:
        return source

    def mark_line(value):
        # A source-code newline alone is only whitespace to TeX. Start a real
        # new paragraph so the right-aligned mark always occupies its own line,
        # including after a display equation or another vertical environment.
        return "\n" + rf"\par\noindent\qmarks{{{value}}}"

    if isinstance(tree, int):
        return source.rstrip() + mark_line(tree)

    def annotate_matching_list(fragment, children):
        tokens = list(SCORE_LIST_TOKEN_RE.finditer(fragment))
        # A question may interrupt an enumerate environment and later continue
        # it with ``resume``.  Treat all sibling list segments of the same kind
        # as one logical list while still excluding nested items.
        root_lists = []
        stack = []
        current = None
        malformed = False

        for token in tokens:
            begin_kind = token.group("begin")
            end_kind = token.group("end")
            if begin_kind:
                if not stack:
                    current = {
                        "kind": begin_kind,
                        "opening": token,
                        "items": [],
                        "closing": None,
                    }
                stack.append(begin_kind)
            elif end_kind:
                if not stack or stack[-1] != end_kind:
                    malformed = True
                    break
                stack.pop()
                if not stack and current is not None:
                    current["closing"] = token
                    root_lists.append(current)
                    current = None
            elif token.group(0).startswith(r"\item") and len(stack) == 1:
                current["items"].append(token)

        if malformed or stack or not root_lists:
            return None

        expected_count = len(children)
        kind_priority = {"enumerate": 0, "choices": 1, "itemize": 2}
        indexed_lists = list(enumerate(root_lists))

        # Prefer one outer list whose direct item count matches the number of
        # supplied scores. Nested items deliberately do not contribute here.
        exact_lists = [
            (index, entry) for index, entry in indexed_lists
            if len(entry["items"]) == expected_count
        ]
        if exact_lists:
            def nested_item_count(entry):
                inner = fragment[
                    entry["opening"].end():entry["closing"].start()
                ]
                all_items = sum(
                    token.group(0).startswith(r"\item")
                    for token in SCORE_LIST_TOKEN_RE.finditer(inner)
                )
                return max(0, all_items - len(entry["items"]))

            _, chosen = min(
                exact_lists,
                key=lambda pair: (
                    kind_priority[pair[1]["kind"]],
                    -nested_item_count(pair[1]),
                    pair[0],
                ),
            )
            matched_lists = [chosen]
        else:
            # An enumerate can be interrupted and continued with ``resume``.
            # Combine outer segments only when their direct items together
            # match the supplied score count.
            matched_lists = None
            for kind in ("enumerate", "choices", "itemize"):
                candidates = [entry for entry in root_lists if entry["kind"] == kind]
                if candidates and sum(len(entry["items"]) for entry in candidates) == expected_count:
                    matched_lists = candidates
                    break
            if matched_lists is None:
                return None

        logical_items = []
        for entry in matched_lists:
            item_tokens = entry["items"]
            closing = entry["closing"]
            for index, item_token in enumerate(item_tokens):
                body_end = (
                    item_tokens[index + 1].start()
                    if index + 1 < len(item_tokens)
                    else closing.start()
                )
                logical_items.append((item_token.end(), body_end))

        if len(logical_items) != len(children):
            return None

        replacements = []
        for (body_start, body_end), child in zip(logical_items, children):
            body = fragment[body_start:body_end]
            if isinstance(child, int):
                stripped_body = body.rstrip()
                marked = (
                    stripped_body
                    + mark_line(child)
                    + body[len(stripped_body):]
                )
            else:
                marked = annotate_matching_list(body, child)
                if marked is None:
                    return None
            replacements.append((body_start, body_end, marked))

        result = fragment
        for start, end, replacement in reversed(replacements):
            result = result[:start] + replacement + result[end:]
        return result

    annotated = annotate_matching_list(source, tree)
    if annotated is not None:
        return annotated
    structure = format_score_structure(tree)
    return source.rstrip() + mark_line(structure)


def adjusted_score_structures(records, target_total):
    """Allocate an exact integer total while retaining every tree's shape.

    Existing leaf scores remain the main weight. Difficulty contributes a mild
    +/-12% bias from level 1 to level 5. Unscored questions receive one
    provisional leaf worth twice their difficulty before scaling.
    """
    entries = []
    minimum_total = 0
    for problem in records:
        tree = parse_score_structure(problem.get("score_structure"))
        estimated = tree is None
        if tree is None:
            tree = max(2, int(problem.get("difficulty") or 3) * 2)
        leaves = []
        def collect(node):
            if isinstance(node, int):
                leaves.append(node)
            else:
                for child in node:
                    collect(child)
        collect(tree)
        minimum_total += len(leaves)
        difficulty = max(1, min(5, int(problem.get("difficulty") or 3)))
        factor = 1.0 + 0.06 * (difficulty - 3)
        entries.append({"problem": problem, "tree": tree, "leaves": leaves,
                        "factor": factor, "estimated": estimated})

    if target_total < minimum_total:
        raise ValueError(
            f"目标总分不能低于 {minimum_total}：当前共有 {minimum_total} 个评分单位，每个至少 1 分。"
        )
    if not entries:
        raise ValueError("还没有选择题目。")

    weighted = []
    for entry_index, entry in enumerate(entries):
        for leaf_index, base in enumerate(entry["leaves"]):
            # Reserve one point per leaf; distribute the remainder in roughly
            # the original proportions with a deliberately mild difficulty bias.
            weight = max(0.5, base - 1) * entry["factor"]
            weighted.append((entry_index, leaf_index, weight))
    remaining = target_total - minimum_total
    weight_sum = sum(item[2] for item in weighted)
    quotas = [remaining * item[2] / weight_sum for item in weighted]
    extras = [int(value) for value in quotas]
    left = remaining - sum(extras)
    order = sorted(
        range(len(weighted)),
        key=lambda i: (quotas[i] - extras[i], weighted[i][2]),
        reverse=True,
    )
    for i in order[:left]:
        extras[i] += 1

    allocated = [[1] * len(entry["leaves"]) for entry in entries]
    for flat_index, (entry_index, leaf_index, _) in enumerate(weighted):
        allocated[entry_index][leaf_index] += extras[flat_index]

    result = {}
    for index, entry in enumerate(entries):
        tree = replace_score_leaves(entry["tree"], allocated[index])
        result[int(entry["problem"]["id"])] = {
            "structure": format_score_structure(tree),
            "total": score_total(tree),
            "estimated": entry["estimated"],
        }
    return result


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
    bank = normalise_problem_bank(request.form.get("bank"))
    question = request.form.get("question_latex", "").strip()
    answer = request.form.get("answer_latex", "")
    hint = request.form.get("hint_latex", "")
    remark = request.form.get("remark_latex", "")
    outlook = request.form.get("outlook_latex", "")
    exercise = request.form.get("exercise_latex", "")
    source_raw = request.form.get("source_id", "").strip()
    source_detail = request.form.get("source_detail", "").strip()
    difficulty_raw = request.form.get("difficulty", "").strip()
    score_structure_raw = request.form.get("score_structure", "").strip()
    type_ids = checkbox_ids("type_ids")
    tag_ids = checkbox_ids("tag_ids") if bank == "high_school" else []
    university_tag_ids = checkbox_ids("university_tag_ids")[:1] if bank == "university" else []
    university_leaf_tag = " ".join(request.form.get("university_leaf_tag", "").strip().split())
    if len(university_leaf_tag) > 120:
        raise ValueError("最小的 University Tag 不能超过 120 个字符。")
    specific_tag_names = {
        tag_id: split_specific_tag_names(request.form.get(f"specific_tag_{tag_id}", ""))
        for tag_id in tag_ids
    }

    missing = []
    if not title:
        missing.append("名称")
    if not question:
        missing.append("题目")
    if not type_ids:
        missing.append("类型")
    if bank == "high_school" and not tag_ids:
        missing.append("Tag")
    if bank == "university" and not university_tag_ids:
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

    score_tree = parse_score_structure(score_structure_raw)
    score_structure = format_score_structure(score_tree) if score_tree is not None else ""

    if source_id is not None and not row(
        "SELECT id FROM sources WHERE id=? AND bank=?", (source_id, bank)
    ):
        raise ValueError("所选来源不属于当前题库，请重新选择。")
    if not validate_ids("problem_types", type_ids):
        raise ValueError("所选题目类型无效，请重新选择。")
    if tag_ids and not validate_ids("tags", tag_ids):
        raise ValueError("所选 Tag 无效，请重新选择。")
    if university_tag_ids and not validate_ids("university_tags", university_tag_ids):
        raise ValueError("所选大学数学 Tag 无效，请重新选择。")

    difficulty = int(difficulty_raw)
    answer_complete = 1 if request.form.get("answer_complete") else 0
    hint_complete = 1 if request.form.get("hint_complete") else 0
    remark_complete = 1 if request.form.get("remark_complete") else 0
    outlook_complete = 1 if request.form.get("outlook_complete") else 0
    exercise_complete = 1 if request.form.get("exercise_complete") else 0
    completion_fields = [
        ("答案", answer, answer_complete),
        ("Hint", hint, hint_complete),
        ("Remark", remark, remark_complete),
        ("Outlook", outlook, outlook_complete),
        ("Exercise", exercise, exercise_complete),
    ]
    for label, content, is_complete in completion_fields:
        if is_complete and not content.strip():
            raise ValueError(f"已勾选“{label} 已填写完整”，但内容为空。")

    answer_default = 1 if request.form.get("answer_default_visible") else 0
    enabled = 1 if request.form.get("enabled") else 0
    now = datetime.now().isoformat(timespec="seconds")

    with db() as conn:
        if problem_id is None:
            cur = conn.execute(
                """INSERT INTO problems
                   (title,bank,source_id,source_detail,question_latex,answer_latex,
                    hint_latex,remark_latex,outlook_latex,exercise_latex,answer_complete,
                    hint_complete,remark_complete,outlook_complete,exercise_complete,
                    answer_default_visible,difficulty,answer_space_lines,answer_space_pages,
                    blank_space_lines,blank_space_pages,answer_layout_mode,answer_layout_json,
                    score_structure,enabled,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    title,
                    bank,
                    source_id,
                    source_detail,
                    question,
                    answer,
                    hint,
                    remark,
                    outlook,
                    exercise,
                    answer_complete,
                    hint_complete,
                    remark_complete,
                    outlook_complete,
                    exercise_complete,
                    answer_default,
                    difficulty,
                    answer_space_lines,
                    answer_space_pages,
                    blank_space_lines,
                    blank_space_pages,
                    answer_layout_mode,
                    answer_layout_json,
                    score_structure,
                    enabled,
                    now,
                    now,
                ),
            )
            problem_id = cur.lastrowid
        else:
            conn.execute(
                """UPDATE problems SET
                   title=?,bank=?,source_id=?,source_detail=?,question_latex=?,answer_latex=?,
                   hint_latex=?,remark_latex=?,outlook_latex=?,exercise_latex=?,answer_complete=?,
                   hint_complete=?,remark_complete=?,outlook_complete=?,exercise_complete=?,
                   answer_default_visible=?,difficulty=?,answer_space_lines=?,answer_space_pages=?,
                   blank_space_lines=?,blank_space_pages=?,answer_layout_mode=?,answer_layout_json=?,
                   score_structure=?,enabled=?,updated_at=? WHERE id=?""",
                (
                    title,
                    bank,
                    source_id,
                    source_detail,
                    question,
                    answer,
                    hint,
                    remark,
                    outlook,
                    exercise,
                    answer_complete,
                    hint_complete,
                    remark_complete,
                    outlook_complete,
                    exercise_complete,
                    answer_default,
                    difficulty,
                    answer_space_lines,
                    answer_space_pages,
                    blank_space_lines,
                    blank_space_pages,
                    answer_layout_mode,
                    answer_layout_json,
                    score_structure,
                    enabled,
                    now,
                    problem_id,
                ),
            )
            conn.execute("DELETE FROM problem_type_links WHERE problem_id=?", (problem_id,))
            conn.execute("DELETE FROM problem_tag_links WHERE problem_id=?", (problem_id,))
            conn.execute("DELETE FROM problem_specific_tag_links WHERE problem_id=?", (problem_id,))
            conn.execute("DELETE FROM problem_university_tag_links WHERE problem_id=?", (problem_id,))
            conn.execute("DELETE FROM problem_university_leaf_tags WHERE problem_id=?", (problem_id,))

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
        for tag_id in university_tag_ids:
            conn.execute(
                "INSERT OR IGNORE INTO problem_university_tag_links(problem_id,tag_id) VALUES (?,?)",
                (problem_id, tag_id),
            )
        if bank == "university" and university_tag_ids and university_leaf_tag:
            conn.execute(
                """INSERT OR REPLACE INTO problem_university_leaf_tags
                   (problem_id,parent_tag_id,name) VALUES (?,?,?)""",
                (problem_id, university_tag_ids[0], university_leaf_tag),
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

def random_candidate_ids(type_id, difficulty, source_ids=None, tag_ids=None, specific_tag_ids=None, university_tag_ids=None, bank="all"):
    """Return enabled questions matching one quota cell and optional multi-select filters.

    Within one filter group (sources / big Tags / Specific Tags), selecting multiple
    values means OR. Different filter groups are combined with AND.
    """
    source_ids = [int(x) for x in (source_ids or [])]
    tag_ids = [int(x) for x in (tag_ids or [])]
    specific_tag_ids = [int(x) for x in (specific_tag_ids or [])]
    university_tag_ids = [int(x) for x in (university_tag_ids or [])]

    sql = """SELECT DISTINCT p.id
             FROM problems p
             JOIN problem_type_links ptl ON ptl.problem_id=p.id
             WHERE p.enabled=1 AND ptl.type_id=? AND p.difficulty=?"""
    params = [int(type_id), int(difficulty)]

    if bank in PROBLEM_BANKS:
        sql += " AND p.bank=?"
        params.append(bank)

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

    if university_tag_ids:
        expanded_university_tag_ids = sorted({
            descendant_id
            for tag_id in university_tag_ids
            for descendant_id in university_tag_descendant_ids(tag_id)
        })
        placeholders = ",".join("?" for _ in expanded_university_tag_ids)
        sql += f""" AND EXISTS (
            SELECT 1 FROM problem_university_tag_links putl
            WHERE putl.problem_id=p.id AND putl.tag_id IN ({placeholders})
        )"""
        params.extend(expanded_university_tag_ids)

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


# ---------------------------- routes ----------------------------

@app.route("/uploads/<path:filename>")
def uploaded_file(filename):
    return send_from_directory(UPLOAD_DIR, filename)


@app.route("/random-paper", methods=["GET", "POST"])
def random_paper():
    types = rows("SELECT * FROM problem_types ORDER BY name")
    sources = rows("SELECT * FROM sources ORDER BY bank, name")
    tags = rows("SELECT * FROM tags ORDER BY name")
    specific_tags = rows(
        """SELECT DISTINCT st.*, t.name AS tag_name
           FROM specific_tags st
           JOIN tags t ON t.id=st.tag_id
           JOIN problem_specific_tag_links l ON l.specific_tag_id=st.id
           ORDER BY t.name, st.name"""
    )
    university_tags = university_tag_tree(visible_only=True)

    form_counts = {}
    selected_sources = request.form.getlist("source_ids") if request.method == "POST" else []
    selected_tags = request.form.getlist("tag_ids") if request.method == "POST" else []
    selected_specific_tags = request.form.getlist("specific_tag_ids") if request.method == "POST" else []
    selected_university_tags = request.form.getlist("university_tag_ids") if request.method == "POST" else []
    selected_bank = request.form.get("bank", "all").strip() if request.method == "POST" else "all"
    if selected_bank not in {"all", *PROBLEM_BANKS}:
        selected_bank = "all"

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
            university_tag_ids = parse_multi_ids(selected_university_tags, "University Tag")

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
            if university_tag_ids:
                placeholders = ",".join("?" for _ in university_tag_ids)
                found = {int(r["id"]) for r in rows(f"SELECT id FROM university_tags WHERE id IN ({placeholders})", university_tag_ids)}
                if found != set(university_tag_ids):
                    raise ValueError("部分所选 University Tag 不存在，请重新选择。")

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
                        university_tag_ids=university_tag_ids,
                        bank=selected_bank,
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
            clear_selection_score_adjustments()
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
        university_tags=university_tags,
        form_counts=form_counts,
        selected_sources=selected_sources,
        selected_tags=selected_tags,
        selected_specific_tags=selected_specific_tags,
        selected_university_tags=selected_university_tags,
        selected_bank=selected_bank,
    )


def problem_bank_page(bank):
    bank = normalise_problem_bank(bank)
    q = request.args.get("q", "").strip()
    source = request.args.get("source", "").strip()
    ptype = request.args.get("type", "").strip()
    tag = request.args.get("tag", "").strip()
    specific_tag = request.args.get("specific_tag", "").strip()
    university_tag = request.args.get("university_tag", "").strip()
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
             WHERE p.enabled=1 AND p.bank=?"""
    params = [bank]
    if q:
        sql += """ AND (
            p.title LIKE ? OR p.source_detail LIKE ? OR p.question_latex LIKE ? OR
            p.answer_latex LIKE ? OR p.hint_latex LIKE ? OR p.remark_latex LIKE ? OR
            p.outlook_latex LIKE ? OR p.exercise_latex LIKE ? OR st.name LIKE ? OR
            EXISTS (
                SELECT 1 FROM problem_university_tag_links putl
                JOIN university_tags ut ON ut.id=putl.tag_id
                WHERE putl.problem_id=p.id AND ut.name LIKE ?
            ) OR EXISTS (
                SELECT 1 FROM problem_university_leaf_tags pult
                WHERE pult.problem_id=p.id AND pult.name LIKE ?
            )
        )"""
        token = f"%{q}%"
        params += [token] * 11
    if source == "none":
        sql += " AND p.source_id IS NULL"
    elif source:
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
            sql += " AND st.tag_id=?"
            params.append(tag)
    if university_tag:
        try:
            university_tag_ids = university_tag_descendant_ids(int(university_tag))
        except (TypeError, ValueError):
            university_tag_ids = []
        if university_tag_ids:
            placeholders = ",".join("?" for _ in university_tag_ids)
            sql += f""" AND EXISTS (
                SELECT 1 FROM problem_university_tag_links putl
                WHERE putl.problem_id=p.id AND putl.tag_id IN ({placeholders})
            )"""
            params.extend(university_tag_ids)
        else:
            sql += " AND 0"
    if difficulty:
        sql += " AND p.difficulty=?"
        params.append(difficulty)

    ps = rows(sql, params)
    enriched = []
    for p in ps:
        enriched.append(
            {
                **dict(p),
                "types": problem_types(p["id"]),
                "tags": problem_tags(p["id"], visible_only=True),
                "specific_tags": problem_specific_tags(p["id"], visible_only=True),
                "university_tags": problem_university_tags(p["id"], visible_only=True),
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
        enriched.sort(key=main_problem_natural_key)

    return render_template(
        "index.html",
        bank=bank,
        bank_title=PROBLEM_BANKS[bank],
        problems=enriched,
        sources=sources_for_bank(bank),
        types=rows("SELECT * FROM problem_types ORDER BY name"),
        tags=rows("SELECT * FROM tags ORDER BY name"),
        specific_tags=rows(
            """SELECT DISTINCT st.*, t.name AS tag_name
               FROM specific_tags st
               JOIN tags t ON t.id=st.tag_id
               JOIN problem_specific_tag_links l ON l.specific_tag_id=st.id
               ORDER BY t.name, st.name"""
        ),
        university_tags=university_tag_tree(visible_only=True),
        selected=set(selected_ids()),
        filters={
            "q": q,
            "source": source,
            "type": ptype,
            "tag": tag,
            "specific_tag": specific_tag,
            "university_tag": university_tag,
            "difficulty": difficulty,
            "sort": sort_by,
        },
    )


@app.route("/")
def index():
    return problem_bank_page("high_school")


@app.route("/university")
def university_bank():
    return problem_bank_page("university")


@app.route("/problem/new", methods=["GET", "POST"])
def problem_new():
    requested_bank = normalise_problem_bank(
        request.form.get("bank") if request.method == "POST" else request.args.get("bank")
    )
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
        bank=requested_bank,
        title_suggestions=problem_title_suggestions(),
        sources=rows("SELECT * FROM sources ORDER BY bank, name"),
        types=rows("SELECT * FROM problem_types ORDER BY name"),
        tags=rows("SELECT * FROM tags ORDER BY name"),
        specific_tags_by_parent=specific_tags_grouped(),
        university_tags=university_tag_tree(),
        selected_type_ids=set(checkbox_ids("type_ids")) if request.method == "POST" else set(),
        selected_tag_ids=set(checkbox_ids("tag_ids")) if request.method == "POST" else set(),
        selected_university_tag_ids=set(checkbox_ids("university_tag_ids")) if request.method == "POST" else set(),
        university_leaf_tag_value=request.form.get("university_leaf_tag", "") if request.method == "POST" else "",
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
        university_tags=problem_university_tags(problem_id, visible_only=True),
        question_html=latex_to_html(p["question_latex"]),
        answer_html=latex_to_html(p["answer_latex"]),
        hint_html=latex_to_html(p["hint_latex"]),
        remark_html=latex_to_html(p["remark_latex"]),
        outlook_html=latex_to_html(p["outlook_latex"]),
        exercise_html=latex_to_html(p["exercise_latex"]),
        is_selected=problem_id in selected_ids(),
    )


@app.route("/problem/<int:problem_id>/edit", methods=["GET", "POST"])
def problem_edit(problem_id):
    p = get_problem(problem_id)
    posted_type_ids = None
    posted_tag_ids = None
    posted_university_tag_ids = None
    if request.method == "POST":
        posted_type_ids = set(checkbox_ids("type_ids"))
        posted_tag_ids = set(checkbox_ids("tag_ids"))
        posted_university_tag_ids = set(checkbox_ids("university_tag_ids"))
        try:
            save_problem_from_form(problem_id)
            flash("题目已保存。", "success")
            return redirect(url_for("problem_edit", problem_id=problem_id))
        except ValueError as e:
            flash(str(e), "danger")

    existing_university_leaf_tag = problem_university_leaf_tag(problem_id)
    return render_template(
        "form.html",
        problem=p,
        bank=normalise_problem_bank(request.form.get("bank") if request.method == "POST" else p["bank"]),
        title_suggestions=problem_title_suggestions(),
        sources=rows("SELECT * FROM sources ORDER BY bank, name"),
        types=rows("SELECT * FROM problem_types ORDER BY name"),
        tags=rows("SELECT * FROM tags ORDER BY name"),
        specific_tags_by_parent=specific_tags_grouped(),
        university_tags=university_tag_tree(),
        selected_type_ids=(posted_type_ids if posted_type_ids is not None else {x["id"] for x in problem_types(problem_id)}),
        selected_tag_ids=(posted_tag_ids if posted_tag_ids is not None else {x["id"] for x in problem_tags(problem_id)}),
        selected_university_tag_ids=(posted_university_tag_ids if posted_university_tag_ids is not None else {x["id"] for x in problem_university_tags(problem_id)}),
        university_leaf_tag_value=(request.form.get("university_leaf_tag", "") if request.method == "POST" else (existing_university_leaf_tag["name"] if existing_university_leaf_tag else "")),
        specific_tag_values=(posted_specific_tag_values(posted_tag_ids) if posted_tag_ids is not None else problem_specific_tag_values(problem_id)),
        images=problem_images(problem_id),
    )


@app.post("/problem/export-fragment.tex")
def problem_export_fragment():
    field_names = (
        "title",
        "source_detail",
        "question_latex",
        "answer_latex",
        "hint_latex",
        "remark_latex",
        "exercise_latex",
        "outlook_latex",
    )
    problem = {name: request.form.get(name, "") for name in field_names}
    source_raw = request.form.get("source_id", "").strip()
    source = None
    if source_raw:
        try:
            source = row("SELECT name FROM sources WHERE id=?", (int(source_raw),))
        except ValueError:
            source = None
    problem["source_name"] = source["name"] if source else ""
    raw_problem_id = request.form.get("problem_id", "").strip()
    problem["id"] = None
    if raw_problem_id:
        try:
            problem["id"] = int(raw_problem_id)
        except ValueError:
            abort(400)
        get_problem(problem["id"])
    if sum(len(str(value or "")) for value in problem.values()) > 2_500_000:
        abort(413)

    tex = build_problem_export_fragment(
        problem, include_source=request.form.get("include_source_export") == "1"
    )
    filename = secure_filename(problem["title"].strip()) or "question"
    return send_file(
        io.BytesIO(tex.encode("utf-8")),
        mimetype="application/x-tex",
        as_attachment=True,
        download_name=f"{filename}_fragment.tex",
    )


@app.post("/problem/<int:problem_id>/delete")
def problem_delete(problem_id):
    problem = get_problem(problem_id)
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
    clear_selection_score_adjustments()
    flash("题目已删除。", "success")
    return redirect(url_for("university_bank" if problem["bank"] == "university" else "index"))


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


@app.post("/preview.pdf")
def preview_pdf():
    fragment = request.form.get("latex", "")
    field_name = request.form.get("field", "")
    if len(fragment) > 500_000:
        return jsonify({"ok": False, "message": "预览内容过长。"}), 400

    problem_id = None
    raw_problem_id = request.form.get("problem_id", "").strip()
    if raw_problem_id:
        try:
            problem_id = int(raw_problem_id)
        except ValueError:
            return jsonify({"ok": False, "message": "题目编号无效。"}), 400
        get_problem(problem_id)

    tex, content_start_line, source_line_count = build_fragment_preview_tex(
        fragment,
        problem_id=problem_id,
        teacher=request.form.get("teacher") in {"1", "true", "on"},
        field_name=field_name,
        include_line_info=True,
    )
    try:
        data, preview_token = compile_preview_pdf(
            tex, content_start_line, (fragment or "").splitlines() or [""]
        )
    except Exception as exc:
        return jsonify({"ok": False, "message": preview_compile_error(exc)}), 422

    response = send_file(
        io.BytesIO(data),
        mimetype="application/pdf",
        as_attachment=False,
        download_name="preview.pdf",
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-MathBank-Preview-Token"] = preview_token
    return response


@app.post("/preview/source-position")
def preview_source_position():
    payload = request.get_json(silent=True) or {}
    try:
        page = max(1, int(payload.get("page", 1)))
        x = max(0.0, float(payload.get("x", 0)))
        y = max(0.0, float(payload.get("y", 0)))
        line = preview_source_line(
            str(payload.get("token", "")),
            page,
            x,
            y,
            str(payload.get("text", "") or ""),
        )
        return jsonify({"ok": True, "line": line})
    except (TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        return jsonify({"ok": False, "message": str(exc)}), 422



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


# ---------------------------- lesson planner ----------------------------

LESSON_STARTER = r"""\section*{课题}
在这里填写本节课的课题。

\section{教学目标}
\begin{itemize}
\item 知识与技能：
\item 过程与方法：
\item 情感、态度与价值观：
\end{itemize}

\section{教学重点与难点}
\textbf{重点：}

\textbf{难点：}

\section{教学过程}
\subsection{导入}

\subsection{新课讲授}

\subsection{课堂练习}

\subsection{小结与作业}
"""

LESSON_NAME_DEFAULTS = {
    "contents_name": "目录",
    "references_name": "参考文献",
}

LESSON_NAME_COMMANDS = {
    "contents_name": "contentsname",
    "references_name": "refname",
}

LESSON_PREAMBLE = r"""
% Labels carry metadata, not visible leading spaces after an explicit line break.
\AddToHook{cmd/label/after}{\ignorespaces}
\makeatletter
\def\ps@lessonfooter{%
  \let\@mkboth\@gobbletwo
  \let\@oddhead\@empty
  \let\@evenhead\@empty
  \def\@oddfoot{\hfil\thepage\hfil}%
  \let\@evenfoot\@oddfoot
}
\let\ps@plain\ps@lessonfooter
\makeatother
\pagestyle{lessonfooter}
\ctexset{
  section={format=\Large\bfseries\raggedright},
  subsection={format=\large\bfseries\raggedright}
}
"""


def normalise_lesson_names(values):
    return {
        key: str(values.get(key, default) or "").strip() or default
        for key, default in LESSON_NAME_DEFAULTS.items()
    }


def lesson_problem_latex(raw, problem_id):
    """Use stable upload-relative image paths in a reusable lesson snippet."""
    def repl(match):
        options = (match.group("options") or "").strip()
        original = (match.group("path") or "").strip()
        resolved = resolve_problem_image(problem_id, original)
        if resolved is None:
            return match.group(0)
        try:
            path_text = resolved.relative_to(UPLOAD_DIR.resolve()).as_posix()
        except ValueError:
            path_text = resolved.as_posix()
        option_text = f"[{options}]" if options else ""
        return rf"\includegraphics{option_text}{{{path_text}}}"

    return INCLUDEGRAPHICS_RE.sub(repl, str(raw or ""))


def get_lesson(lesson_id):
    lesson = row("SELECT * FROM lessons WHERE id=?", (lesson_id,))
    if not lesson:
        abort(404)
    return lesson


def get_lesson_book(lesson_id, book_id=None):
    if book_id is None:
        return row("SELECT * FROM lesson_books WHERE lesson_id=? ORDER BY id LIMIT 1", (lesson_id,))
    book = row("SELECT * FROM lesson_books WHERE lesson_id=? AND id=?", (lesson_id, book_id))
    if not book:
        abort(404)
    return book


def lesson_book_path(lesson):
    """Resolve a server-created lesson book name without accepting path traversal."""
    name = Path(str(lesson["book_path"] or "")).name
    if not name:
        return None
    path = (LESSON_BOOK_DIR / name).resolve()
    if path.parent != LESSON_BOOK_DIR.resolve():
        return None
    return path


def delete_lesson_book(lesson):
    path = lesson_book_path(lesson)
    if path and path.exists():
        try:
            path.unlink()
        except OSError:
            pass


@app.route("/lessons")
def lessons():
    return render_template(
        "lessons.html",
        lessons=rows("""SELECT lessons.*, (SELECT COUNT(*) FROM lesson_books
            WHERE lesson_id=lessons.id) AS book_count
            FROM lessons ORDER BY updated_at DESC, id DESC"""),
    )


@app.post("/lesson/new")
def lesson_new():
    now = datetime.now().isoformat(timespec="seconds")
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO lessons(title,content_latex,created_at,updated_at) VALUES (?,?,?,?)",
            ("未命名教案", LESSON_STARTER, now, now),
        )
        lesson_id = cur.lastrowid
    return redirect(url_for("lesson_edit", lesson_id=lesson_id))


@app.route("/lesson/<int:lesson_id>/edit")
def lesson_edit(lesson_id):
    lesson = dict(get_lesson(lesson_id))
    books = rows("SELECT * FROM lesson_books WHERE lesson_id=? ORDER BY id", (lesson_id,))
    book = get_lesson_book(lesson_id, request.args.get("book_id"))
    if book:
        lesson.update({key: book[key] for key in ("book_path", "book_original_name", "book_page")})
        lesson["book_id"] = book["id"]
    return render_template(
        "lesson_editor.html",
        lesson=lesson,
        books=books,
        sources=rows("SELECT * FROM sources ORDER BY bank, name"),
        types=rows("SELECT * FROM problem_types ORDER BY name"),
        tags=rows("SELECT * FROM tags ORDER BY name"),
        university_tags=university_tag_tree(visible_only=True),
    )


@app.post("/lesson/<int:lesson_id>/book")
def lesson_book_upload(lesson_id):
    get_lesson(lesson_id)
    uploads = [file for file in request.files.getlist("book_pdf") if file.filename]
    if not uploads:
        flash("请选择一个或多个 PDF 文件。", "warning")
        return redirect(url_for("lesson_edit", lesson_id=lesson_id))
    # Validate the whole selection before writing any attachment.
    for uploaded in uploads:
        if Path(uploaded.filename).suffix.lower() != ".pdf" or uploaded.stream.read(5) != b"%PDF-":
            flash(f"{uploaded.filename} 不是有效的 PDF；本次所选文件均未导入。", "danger")
            return redirect(url_for("lesson_edit", lesson_id=lesson_id))
        uploaded.stream.seek(0)
    saved_paths = []
    now = datetime.now().isoformat(timespec="seconds")
    first_id = None
    try:
        with db() as conn:
            for uploaded in uploads:
                storage_name = f"lesson-{lesson_id}-{uuid.uuid4().hex}.pdf"
                destination = LESSON_BOOK_DIR / storage_name
                saved_paths.append(destination)
                uploaded.save(destination)
                cursor = conn.execute("""INSERT INTO lesson_books
                    (lesson_id,book_path,book_original_name,created_at) VALUES (?,?,?,?)""",
                    (lesson_id, storage_name, Path(uploaded.filename).name[:500], now))
                if first_id is None:
                    first_id = cursor.lastrowid
            conn.execute("UPDATE lessons SET updated_at=? WHERE id=?", (now, lesson_id))
    except Exception:
        for path in saved_paths:
            path.unlink(missing_ok=True)
        raise
    flash(f"已添加 {len(uploads)} 份 PDF。", "success")
    return redirect(url_for("lesson_edit", lesson_id=lesson_id, book_id=first_id))


@app.get("/lesson/<int:lesson_id>/book.pdf")
def lesson_book_file(lesson_id):
    get_lesson(lesson_id)
    lesson = get_lesson_book(lesson_id, request.args.get("book_id"))
    if not lesson:
        abort(404)
    path = lesson_book_path(lesson)
    if not path or not path.is_file():
        abort(404)
    response = send_file(
        path,
        mimetype="application/pdf",
        as_attachment=False,
        download_name=lesson["book_original_name"] or "book.pdf",
        conditional=True,
    )
    response.headers["Cache-Control"] = "private, max-age=3600"
    return response


@app.post("/api/lesson/<int:lesson_id>/book-page")
def lesson_book_page_save(lesson_id):
    get_lesson(lesson_id)
    payload = request.get_json(silent=True) or {}
    book = get_lesson_book(lesson_id, payload.get("book_id"))
    if not book:
        abort(404)
    try:
        page = max(1, min(100000, int(payload.get("page", 1))))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "message": "页码无效。"}), 400
    with db() as conn:
        conn.execute("UPDATE lesson_books SET book_page=? WHERE id=?", (page, book["id"]))
    return jsonify({"ok": True, "page": page})


@app.post("/lesson/<int:lesson_id>/book/delete")
def lesson_book_delete(lesson_id):
    get_lesson(lesson_id)
    book_id = request.form.get("book_id")
    if not book_id:
        abort(400)
    book = get_lesson_book(lesson_id, book_id)
    with db() as conn:
        conn.execute("DELETE FROM lesson_books WHERE id=?", (book["id"],))
        conn.execute(
            "UPDATE lessons SET updated_at=? WHERE id=?",
            (datetime.now().isoformat(timespec="seconds"), lesson_id),
        )
    delete_lesson_book(book)
    flash("书籍 PDF 已移除，笔记内容不受影响。", "success")
    return redirect(url_for("lesson_edit", lesson_id=lesson_id))


@app.post("/api/lesson/<int:lesson_id>/save")
def lesson_save(lesson_id):
    get_lesson(lesson_id)
    payload = request.get_json(silent=True) or {}
    title = str(payload.get("title", "")).strip() or "未命名教案"
    content = str(payload.get("content_latex", ""))
    content_format = str(payload.get("content_format", "latex")).strip().lower()
    if content_format not in {"latex", "markdown"}:
        content_format = "latex"
    names = normalise_lesson_names(payload)
    if (
        len(title) > 200
        or len(content) > 500_000
        or any(len(value) > 100 for value in names.values())
    ):
        return jsonify({"ok": False, "message": "标题、文档名称或教案内容过长。"}), 400
    now = datetime.now().isoformat(timespec="seconds")
    with db() as conn:
        conn.execute(
            """UPDATE lessons SET
                   title=?,content_latex=?,content_format=?,contents_name=?,references_name=?,updated_at=?
               WHERE id=?""",
            (
                title,
                content,
                content_format,
                names["contents_name"],
                names["references_name"],
                now,
                lesson_id,
            ),
        )
    return jsonify({"ok": True, "saved_at": now})


@app.get("/api/lesson/problems")
def lesson_problem_search():
    q = request.args.get("q", "").strip()
    source = request.args.get("source", "").strip()
    ptype = request.args.get("type", "").strip()
    tag = request.args.get("tag", "").strip()
    university_tag = request.args.get("university_tag", "").strip()
    difficulty = request.args.get("difficulty", "").strip()
    bank = request.args.get("bank", "all").strip()
    if bank not in {"all", *PROBLEM_BANKS}:
        bank = "all"
    sql = """SELECT DISTINCT p.*, s.name AS source_name
             FROM problems p
             LEFT JOIN sources s ON s.id=p.source_id
             LEFT JOIN problem_type_links ptl ON ptl.problem_id=p.id
             LEFT JOIN problem_tag_links pgl ON pgl.problem_id=p.id
             LEFT JOIN specific_tags st ON st.id IN (
                 SELECT specific_tag_id FROM problem_specific_tag_links WHERE problem_id=p.id
             )
             WHERE p.enabled=1"""
    params = []
    if bank in PROBLEM_BANKS:
        sql += " AND p.bank=?"
        params.append(bank)
    if q:
        token = f"%{q}%"
        sql += """ AND (
            p.title LIKE ? OR p.source_detail LIKE ? OR p.question_latex LIKE ? OR st.name LIKE ? OR
            EXISTS (
                SELECT 1 FROM problem_university_tag_links putl
                JOIN university_tags ut ON ut.id=putl.tag_id
                WHERE putl.problem_id=p.id AND ut.name LIKE ?
            ) OR EXISTS (
                SELECT 1 FROM problem_university_leaf_tags pult
                WHERE pult.problem_id=p.id AND pult.name LIKE ?
            )
        )"""
        params.extend([token] * 6)
    if source == "none":
        sql += " AND p.source_id IS NULL"
    elif source:
        sql += " AND p.source_id=?"
        params.append(source)
    if ptype:
        sql += " AND ptl.type_id=?"
        params.append(ptype)
    if tag:
        sql += " AND pgl.tag_id=?"
        params.append(tag)
    if university_tag:
        try:
            university_tag_ids = university_tag_descendant_ids(int(university_tag))
        except (TypeError, ValueError):
            university_tag_ids = []
        if university_tag_ids:
            placeholders = ",".join("?" for _ in university_tag_ids)
            sql += f""" AND EXISTS (
                SELECT 1 FROM problem_university_tag_links putl
                WHERE putl.problem_id=p.id AND putl.tag_id IN ({placeholders})
            )"""
            params.extend(university_tag_ids)
        else:
            sql += " AND 0"
    if difficulty:
        sql += " AND p.difficulty=?"
        params.append(difficulty)
    sql += " ORDER BY p.updated_at DESC, p.id DESC LIMIT 80"

    result = []
    for p in rows(sql, params):
        result.append({
            "id": p["id"],
            "title": p["title"],
            "source": p["source_name"] or "",
            "source_detail": p["source_detail"] or "",
            "difficulty": p["difficulty"],
            "bank": p["bank"],
            "bank_label": PROBLEM_BANKS.get(p["bank"], "高中题库"),
            "types": [x["name"] for x in problem_types(p["id"])],
            "university_tags": [x["path"] for x in problem_university_tags(p["id"], visible_only=True)],
            "question": lesson_problem_latex(p["question_latex"], p["id"]),
            "answer": lesson_problem_latex(p["answer_latex"], p["id"]),
            "hint": lesson_problem_latex(p["hint_latex"], p["id"]),
            "remark": lesson_problem_latex(p["remark_latex"], p["id"]),
            "outlook": lesson_problem_latex(p["outlook_latex"], p["id"]),
            "exercise": lesson_problem_latex(p["exercise_latex"], p["id"]),
            "preview_html": latex_to_html(
                lesson_problem_latex(p["question_latex"], p["id"])
            ),
        })
    return jsonify({"problems": result})


def build_lesson_tex(
    title,
    content_latex,
    teacher=False,
    document_names=None,
    portable_images=False,
    preview=False,
):
    """Build the single canonical TeX document for lesson preview/export."""
    if portable_images:
        body = latex_images_for_export(content_latex or "", None)
        graphics_path = r"\graphicspath{{Figure/}}"
    else:
        body = latex_images_for_pdf(content_latex or "", None, preserve_lines=True)
        media_root = UPLOAD_DIR.resolve().as_posix().rstrip("/") + "/"
        graphics_path = rf"\graphicspath{{{{{media_root}}}}}"
    mode_command = r"\teachertrue" if teacher else r"\teacherfalse"
    preview_geometry = r"\geometry{bottom=99mm}" if preview else ""
    names = normalise_lesson_names(document_names or {})
    name_commands = "\n".join(
        rf"\renewcommand{{\{LESSON_NAME_COMMANDS[key]}}}{{{latex_escape_text(value)}}}"
        for key, value in names.items()
    )
    return rf"""\documentclass[11pt,a4paper]{{ctexart}}
{_latex_shared_preamble()}{preview_geometry}{LESSON_PREAMBLE}{graphics_path}
{mode_command}
{name_commands}
\title{{{latex_escape_text(title or "教案")}}}
\date{{}}
\begin{{document}}
\setlength{{\parindent}}{{0pt}}
\maketitle
{body}
\end{{document}}
"""


@app.post("/lesson/<int:lesson_id>/preview.pdf")
def lesson_preview_pdf(lesson_id):
    get_lesson(lesson_id)
    title = request.form.get("title", "").strip() or "教案"
    content = request.form.get("latex", "")
    names = normalise_lesson_names(request.form)
    if (
        len(title) > 200
        or len(content) > 500_000
        or any(len(value) > 100 for value in names.values())
    ):
        return jsonify({"ok": False, "message": "标题、文档名称或教案内容过长。"}), 400
    tex = build_lesson_tex(
        title,
        content,
        teacher=request.form.get("teacher") in {"1", "true", "on"},
        document_names=names,
        preview=True,
    )
    try:
        content_start_line = tex[:tex.index("\\maketitle\n")].count("\n") + 2
        data, preview_token = compile_preview_pdf(
            tex, content_start_line, content.split("\n")
        )
    except Exception as exc:
        return jsonify({"ok": False, "message": preview_compile_error(exc)}), 422
    response = send_file(
        io.BytesIO(data),
        mimetype="application/pdf",
        as_attachment=False,
        download_name="lesson-preview.pdf",
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-MathBank-Preview-Token"] = preview_token
    return response


@app.get("/lesson/<int:lesson_id>/export.tex")
def lesson_export_tex(lesson_id):
    lesson = get_lesson(lesson_id)
    title = lesson["title"] or "教案"
    teacher = request.args.get("teacher") == "1"
    tex = build_lesson_tex(
        title,
        lesson["content_latex"],
        teacher=teacher,
        document_names=normalise_lesson_names(dict(lesson)),
        portable_images=True,
    )
    filename = (secure_filename(title) or "lesson") + ("_teacher" if teacher else "_student")
    return send_file(
        io.BytesIO(tex.encode("utf-8")),
        mimetype="application/x-tex",
        as_attachment=True,
        download_name=f"{filename}.tex",
    )


@app.get("/lesson/<int:lesson_id>/export.pdf")
def lesson_export_pdf(lesson_id):
    lesson = get_lesson(lesson_id)
    title = lesson["title"] or "教案"
    teacher = request.args.get("teacher") == "1"
    tex = build_lesson_tex(
        title,
        lesson["content_latex"],
        teacher=teacher,
        document_names=normalise_lesson_names(dict(lesson)),
    )
    try:
        data = compile_pdf(tex)
    except Exception as exc:
        return render_template("pdf_error.html", error=str(exc), tex=tex), 500
    filename = (secure_filename(title) or "lesson") + ("_teacher" if teacher else "_student")
    return send_file(io.BytesIO(data), mimetype="application/pdf", as_attachment=True, download_name=f"{filename}.pdf")


@app.get("/lesson/<int:lesson_id>/export-bundle.zip")
def lesson_export_bundle(lesson_id):
    lesson = get_lesson(lesson_id)
    title = lesson["title"] or "读书笔记"
    teacher = request.args.get("teacher") == "1"
    tex = build_lesson_tex(
        title,
        lesson["content_latex"],
        teacher=teacher,
        document_names=normalise_lesson_names(dict(lesson)),
    )
    try:
        notes_pdf = compile_pdf(tex)
    except Exception as exc:
        return render_template("pdf_error.html", error=str(exc), tex=tex), 500

    archive_folder = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", title).strip(" .")[:100] or "读书笔记"
    mode_name = "教师版" if teacher else "学生版"
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr(
            f"{archive_folder}/笔记_{mode_name}.pdf",
            notes_pdf,
            compress_type=zipfile.ZIP_DEFLATED,
        )
        books = rows("SELECT * FROM lesson_books WHERE lesson_id=? ORDER BY id", (lesson_id,))
        for index, book in enumerate(books, 1):
            book_path = lesson_book_path(book)
            if book_path and book_path.is_file():
                name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", book["book_original_name"]).strip(" .")[:150] or "book.pdf"
                archive.write(book_path, arcname=f"{archive_folder}/原书/{index:02d}_{name}",
                              compress_type=zipfile.ZIP_STORED)
    package.seek(0)
    filename = (secure_filename(title) or "reading-notes") + "_bundle.zip"
    return send_file(package, mimetype="application/zip", as_attachment=True, download_name=filename)


@app.post("/lesson/<int:lesson_id>/delete")
def lesson_delete(lesson_id):
    lesson = get_lesson(lesson_id)
    books = rows("SELECT * FROM lesson_books WHERE lesson_id=?", (lesson_id,))
    with db() as conn:
        conn.execute("DELETE FROM lessons WHERE id=?", (lesson_id,))
    for book in books:
        delete_lesson_book(book)
    flash("教案已删除。", "success")
    return redirect(url_for("lessons"))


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
    clear_selection_score_adjustments()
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
    clear_selection_score_adjustments()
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

    score_overrides = session.get("selection_score_overrides", {}) or {}
    base_total = 0
    current_total = 0
    unscored_count = 0
    for problem in records:
        base_tree = parse_score_structure(problem.get("score_structure"))
        if base_tree is None:
            unscored_count += 1
        else:
            base_total += score_total(base_tree)
        adjusted = score_overrides.get(str(problem["id"]))
        effective_tree = parse_score_structure(adjusted if adjusted else problem.get("score_structure"))
        problem["base_score_structure"] = problem.get("score_structure") or ""
        problem["effective_score_structure"] = format_score_structure(effective_tree) if effective_tree is not None else ""
        problem["effective_score_total"] = score_total(effective_tree)
        problem["score_adjusted"] = bool(adjusted)
        current_total += problem["effective_score_total"]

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
        base_score_total=base_total,
        current_score_total=current_total,
        unscored_count=unscored_count,
        score_target=session.get("selection_score_target", ""),
    )


@app.post("/selection/scores/adjust")
def selection_scores_adjust():
    records = selected_problem_records()
    try:
        target = int((request.form.get("target_total") or "").strip())
    except ValueError:
        flash("目标总分必须是整数。", "danger")
        return redirect(url_for("selection"))
    if not 1 <= target <= 10000:
        flash("目标总分必须在 1–10000 之间。", "danger")
        return redirect(url_for("selection"))
    try:
        adjusted = adjusted_score_structures(records, target)
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("selection"))
    session["selection_score_overrides"] = {
        str(problem_id): data["structure"] for problem_id, data in adjusted.items()
    }
    session["selection_score_target"] = target
    session.modified = True
    estimated_count = sum(1 for data in adjusted.values() if data["estimated"])
    note = f"其中 {estimated_count} 道未预设分值的题已按难度生成临时基础分。" if estimated_count else ""
    flash(f"分值已协调到 {target} 分。{note}", "success")
    return redirect(url_for("selection"))


@app.post("/selection/scores/reset")
def selection_scores_reset():
    session.pop("selection_score_overrides", None)
    session.pop("selection_score_target", None)
    session.modified = True
    flash("已恢复题库中保存的原始分值。", "success")
    return redirect(url_for("selection"))


@app.post("/selection/auto-sort")
def selection_auto_sort():
    records = selected_problem_records()
    if not records:
        flash("还没有选择题目。", "warning")
        return redirect(url_for("selection"))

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
    session.pop("selection_score_overrides", None)
    session.pop("selection_score_target", None)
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


@app.get("/selection/export-fragment.tex")
def selection_export_fragment():
    selected = apply_selection_score_overrides(selected_problem_records())
    if not selected:
        flash("请先选择至少一道题。", "danger")
        return redirect(url_for("selection"))

    options = {
        "include_answers": request.args.get("answers") == "1",
        "include_hint": request.args.get("hint") == "1",
        "include_remark": request.args.get("remark") == "1",
        "include_exercise": request.args.get("exercise") == "1",
        "include_outlook": request.args.get("outlook") == "1",
        "show_scores": request.args.get("show_scores") == "1",
        "include_source": request.args.get("include_source") == "1",
    }
    tex = "\n".join(
        build_problem_export_fragment(problem, **options) for problem in selected
    )
    title = request.args.get("title", "").strip()
    filename = secure_filename(title) or "selected_questions"
    return send_file(
        io.BytesIO(tex.encode("utf-8")),
        mimetype="application/x-tex",
        as_attachment=True,
        download_name=f"{filename}_fragment.tex",
    )


@app.route("/selection/export.pdf")
def export_pdf():
    selected = apply_selection_score_overrides(selected_problem_records())
    if not selected:
        flash("请先选择至少一道题。", "danger")
        return redirect(url_for("selection"))

    title = request.args.get("title", "自定义题目集").strip() or "自定义题目集"
    include_answers = request.args.get("answers") == "1"
    include_hint = request.args.get("hint") == "1"
    include_remark = request.args.get("remark") == "1"
    include_outlook = request.args.get("outlook") == "1"
    include_exercise = request.args.get("exercise") == "1"
    show_difficulty = request.args.get("show_difficulty") == "1"
    show_scores = request.args.get("show_scores") == "1"
    include_source = request.args.get("include_source") == "1"

    tex = build_pdf_tex(
        selected,
        title,
        include_answers,
        show_difficulty=show_difficulty,
        include_hint=include_hint,
        include_remark=include_remark,
        include_outlook=include_outlook,
        include_exercise=include_exercise,
        show_scores=show_scores,
        include_source=include_source,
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
    settings_bank = normalise_problem_bank(request.values.get("bank"))
    if request.method == "POST":
        kind = request.form.get("kind")
        name = request.form.get("name", "").strip()
        if kind == "university_tag" and name:
            parent_raw = request.form.get("parent_id", "").strip()
            try:
                parent_id = int(parent_raw) if parent_raw else None
            except ValueError:
                parent_id = None
            parent = row("SELECT * FROM university_tags WHERE id=?", (parent_id,)) if parent_id else None
            if parent_id and parent is None:
                flash("父级 Tag 不存在。", "danger")
            elif row(
                """SELECT id FROM university_tags
                   WHERE name=? COLLATE NOCASE
                     AND ((parent_id IS NULL AND ? IS NULL) OR parent_id=?)""",
                (name, parent_id, parent_id),
            ):
                flash("同一层级下已经存在这个名称。", "danger")
            else:
                with db() as conn:
                    conn.execute(
                        "INSERT INTO university_tags(name,parent_id,level) VALUES (?,?,?)",
                        (name, parent_id, min(int(parent["level"]) + 1, 4) if parent else 1),
                    )
                flash("大学数学 Tag 已添加。", "success")
            return redirect(url_for("settings_page", bank="university"))
        if kind in {"source", "type", "tag"} and name:
            table = {"source": "sources", "type": "problem_types", "tag": "tags"}[kind]
            try:
                with db() as conn:
                    if kind == "tag":
                        conn.execute(
                            "INSERT INTO tags(name,is_visible) VALUES (?,?)",
                            (name, 1 if request.form.get("is_visible") else 0),
                        )
                    elif kind == "source":
                        conn.execute(
                            "INSERT INTO sources(name,bank) VALUES (?,?)",
                            (name, settings_bank),
                        )
                    else:
                        conn.execute(f"INSERT INTO {table}(name) VALUES (?)", (name,))
                flash("已添加。", "success")
            except sqlite3.IntegrityError:
                flash("名称已存在。", "danger")
        return redirect(url_for("settings_page", bank=settings_bank))

    return render_template(
        "settings.html",
        sources=sources_for_bank(settings_bank),
        types=rows("SELECT * FROM problem_types ORDER BY name"),
        tags=rows("SELECT * FROM tags ORDER BY name"),
        university_tags=university_tag_tree(),
        bank=settings_bank,
    )


@app.post("/settings/tag/<int:tag_id>/toggle")
def tag_toggle(tag_id):
    with db() as conn:
        conn.execute("UPDATE tags SET is_visible=1-is_visible WHERE id=?", (tag_id,))
    return redirect(url_for("settings_page", bank="high_school"))


@app.post("/settings/university-tag/<int:tag_id>/toggle")
def university_tag_toggle(tag_id):
    with db() as conn:
        conn.execute("UPDATE university_tags SET is_visible=1-is_visible WHERE id=?", (tag_id,))
    return redirect(url_for("settings_page", bank="university"))


@app.post("/settings/<kind>/<int:item_id>/rename")
def settings_rename(kind, item_id):
    settings_bank = normalise_problem_bank(
        request.form.get("bank") or ("university" if kind == "university_tag" else "high_school")
    )
    name = request.form.get("name", "").strip()
    if not name:
        flash("名称不能为空。", "danger")
        return redirect(url_for("settings_page", bank=settings_bank))
    tables = {"source": "sources", "type": "problem_types", "tag": "tags", "university_tag": "university_tags"}
    table = tables.get(kind)
    if not table:
        abort(404)
    try:
        with db() as conn:
            if kind == "university_tag":
                current = conn.execute("SELECT parent_id FROM university_tags WHERE id=?", (item_id,)).fetchone()
                if current and conn.execute(
                    """SELECT id FROM university_tags WHERE id<>? AND name=? COLLATE NOCASE
                       AND ((parent_id IS NULL AND ? IS NULL) OR parent_id=?)""",
                    (item_id, name, current["parent_id"], current["parent_id"]),
                ).fetchone():
                    raise sqlite3.IntegrityError
            conn.execute(f"UPDATE {table} SET name=? WHERE id=?", (name, item_id))
        flash("名称已修改。", "success")
    except sqlite3.IntegrityError:
        flash("这个名称已经存在。", "danger")
    return redirect(url_for("settings_page", bank=settings_bank))


@app.post("/settings/<kind>/<int:item_id>/delete")
def settings_delete(kind, item_id):
    settings_bank = normalise_problem_bank(
        request.form.get("bank") or ("university" if kind == "university_tag" else "high_school")
    )
    tables = {"source": "sources", "type": "problem_types", "tag": "tags", "university_tag": "university_tags"}
    table = tables.get(kind)
    if not table:
        abort(404)
    with db() as conn:
        conn.execute(f"DELETE FROM {table} WHERE id=?", (item_id,))
    flash("已删除。", "success")
    return redirect(url_for("settings_page", bank=settings_bank))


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
textarea.latex-editor.optional{min-height:170px}.preview{min-height:72px;padding:1rem;border:1px dashed #cbd1d8;border-radius:10px;background:#fbfcfd;margin-top:.6rem;line-height:1.75}.preview.pdf-preview{height:520px;padding:0;overflow:auto;position:relative;background:#dfe3e8;border-style:solid}.pdf-preview-frame{display:block;width:100%;height:100%;min-height:420px;border:0;background:#fff}.problem-pdf-pages{display:grid;gap:12px;padding:260px 12px}.problem-pdf-page{display:block;width:100%;height:auto;background:#fff;box-shadow:0 2px 10px rgba(20,33,50,.2);cursor:text}.problem-pdf-page:hover{outline:2px solid rgba(13,110,253,.22);outline-offset:-2px}.pdf-preview-status{position:absolute;z-index:2;top:.65rem;left:50%;transform:translateX(-50%);max-width:calc(100% - 1.3rem);padding:.42rem .68rem;border-radius:.5rem;background:rgba(33,37,41,.88);color:#fff;font-size:.8rem;box-shadow:0 2px 8px rgba(0,0,0,.16)}.pdf-preview-status.error{left:.65rem;right:.65rem;transform:none;max-width:none;background:#fff1f2;color:#842029;border:1px solid #f1aeb5;white-space:pre-wrap}
.problem-image{text-align:center;margin:1rem 0}.missing{color:#b42318;background:#fff1f0;padding:.2rem .4rem;border-radius:5px}
.math-display{max-width:100%;overflow-x:auto;overflow-y:hidden;padding:.3rem 0}.math-inline{display:inline}
.latex-enumerate.lower-roman{list-style-type:lower-roman}.latex-enumerate.upper-roman{list-style-type:upper-roman}.latex-enumerate.lower-alpha{list-style-type:lower-alpha}.latex-enumerate.upper-alpha{list-style-type:upper-alpha}.latex-enumerate.decimal{list-style-type:decimal}.latex-enumerate.paren{list-style:none;counter-reset:latexitem var(--latex-start,0);padding-left:2rem}.latex-enumerate.paren>li{counter-increment:latexitem;position:relative}.latex-enumerate.lower-roman.paren>li::before{content:"(" counter(latexitem,lower-roman) ")";position:absolute;left:-2rem}.latex-enumerate.upper-roman.paren>li::before{content:"(" counter(latexitem,upper-roman) ")";position:absolute;left:-2rem}.latex-enumerate.lower-alpha.paren>li::before{content:"(" counter(latexitem,lower-alpha) ")";position:absolute;left:-2rem}.latex-enumerate.upper-alpha.paren>li::before{content:"(" counter(latexitem,upper-alpha) ")";position:absolute;left:-2rem}.latex-centerline{text-align:center;margin:.35rem 0}.latex-itemize{list-style-type:disc}
.imgthumb{width:90px;height:68px;object-fit:cover;border-radius:8px;border:1px solid #ddd}.sticky{position:sticky;top:1rem}.editor-sidebar{position:sticky;top:1rem;max-height:calc(100vh - 2rem);overflow-y:auto;overscroll-behavior:contain;scrollbar-gutter:stable}.required-star{color:#b42318;margin-left:.15rem}.status-row{display:flex;flex-wrap:wrap;gap:.35rem;margin-top:.55rem}.section-label{font-size:.78rem;letter-spacing:.02em;color:#6c757d;text-transform:uppercase}.foldbox{background:#fff;border:1px solid #e1e5ea;border-radius:14px;margin-bottom:1rem;overflow:hidden}.foldbox>summary{cursor:pointer;list-style:none;padding:1rem;font-weight:600;display:flex;align-items:center;justify-content:space-between}.foldbox>summary::-webkit-details-marker{display:none}.foldbox>summary::after{content:'展开';font-size:.82rem;font-weight:400;color:#6c757d}.foldbox[open]>summary::after{content:'收起'}.foldbox-body{border-top:1px solid #e9ecef;padding:1rem}
.lesson-shell{max-width:1800px}.lesson-workspace{display:grid;grid-template-columns:minmax(260px,1fr) 10px minmax(260px,1fr) 10px minmax(260px,1fr);align-items:stretch}.lesson-workspace-pane{min-width:0}.lesson-pane{height:calc(100vh - 150px);min-height:620px}.lesson-resizer{position:relative;cursor:col-resize;touch-action:none}.lesson-resizer::after{content:'';position:absolute;top:0;bottom:0;left:4px;width:2px;border-radius:2px;background:#cbd3dc;transition:background .15s,width .15s,left .15s}.lesson-resizer:hover::after,.lesson-resizer:focus-visible::after,body.lesson-resizing .lesson-resizer::after{left:3px;width:4px;background:#0d6efd}.lesson-resizer:focus-visible{outline:0}.lesson-scroll{height:100%;overflow:auto}.lesson-editor{height:100%;resize:none;border:0;border-radius:0;padding:1rem;font:14px/1.65 ui-monospace,SFMono-Regular,Menlo,monospace;outline:none}.lesson-editor:focus{box-shadow:inset 0 0 0 2px rgba(13,110,253,.2)}.lesson-preview{background:#fff;min-height:100%;padding:2.2rem;line-height:1.8;position:relative}.lesson-preview.pdf-preview{height:auto;min-height:100%;padding:0;background:#dfe3e8}.lesson-pdf-pages{display:grid;gap:16px;padding:16px;justify-items:center;min-width:max-content}.lesson-pdf-page{display:block;width:auto;height:auto;max-width:none;background:#fff;box-shadow:0 2px 10px rgba(20,33,50,.2)}.lesson-toolbar{background:#f8f9fa;border-bottom:1px solid #e1e5ea;padding:.55rem;display:flex;gap:.35rem}.lesson-toolbar-compact{flex-wrap:nowrap;overflow-x:auto;scrollbar-width:thin}.lesson-toolbar-compact>.btn{flex:0 0 auto}.lesson-toolbar-select{flex:0 0 155px;min-width:155px}.lesson-export-controls{display:flex;gap:.4rem;flex-wrap:nowrap}.lesson-page-tail{height:20vh;min-height:120px}.bank-card{border:1px solid #e1e5ea;border-radius:10px;padding:.75rem;background:#fff}.bank-card .latex{max-height:150px;overflow:auto;font-size:.92rem}.save-dot{width:8px;height:8px;border-radius:50%;display:inline-block;background:#198754}.save-dot.saving{background:#ffc107}.save-dot.error{background:#dc3545}.pdf-zoom-input{width:74px}
.lesson-preview-pane{display:flex;flex-direction:column}.lesson-preview-toolbar{flex-shrink:0}.lesson-preview-viewport{position:relative;flex:1;min-height:0}.lesson-preview-status{max-height:calc(100% - 1.3rem);overflow:auto;overflow-wrap:anywhere}
.lesson-workspace .lesson-pane{height:calc(120vh - 150px)}
.lesson-workspace .lesson-pdf-page{max-width:none;cursor:text}
.lesson-side-tabs{display:flex;gap:.35rem;padding:.55rem;background:#f8f9fa;border-bottom:1px solid #e1e5ea}.lesson-side-view{min-height:0;flex:1}.book-stage{min-height:0;flex:1;overflow:auto;background:#dfe3e8;padding:14px;text-align:center}.book-stage canvas{display:block;max-width:none;margin:0 auto;background:#fff;box-shadow:0 2px 10px rgba(20,33,50,.2)}.book-empty{margin:auto;padding:2rem;max-width:420px}.book-toolbar{padding:.55rem;border-top:1px solid #e1e5ea;background:#f8f9fa}.book-name{max-width:240px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.latex-autocomplete{position:fixed;z-index:1080;width:min(390px,calc(100vw - 24px));max-height:280px;overflow:auto;background:#fff;border:1px solid #b8c2cc;border-radius:9px;box-shadow:0 10px 30px rgba(20,33,50,.18);padding:4px}.latex-autocomplete-item{display:flex;gap:.8rem;align-items:baseline;width:100%;border:0;background:transparent;border-radius:6px;padding:.48rem .6rem;text-align:left}.latex-autocomplete-item.active{background:#e8f1ff}.latex-autocomplete-command{font:600 13px ui-monospace,SFMono-Regular,Menlo,monospace;color:#0d6efd;white-space:nowrap}.latex-autocomplete-help{font-size:12px;color:#6c757d;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
@media (max-width:991.98px){.editor-sidebar{position:static;max-height:none;overflow:visible}.lesson-workspace{display:block}.lesson-workspace-pane{margin-bottom:1rem}.lesson-resizer{display:none}.lesson-pane{height:auto;min-height:500px}.lesson-editor{min-height:500px}.lesson-scroll{max-height:700px}}
</style>
<script>window.MathJax={tex:{inlineMath:[['$','$'],['\\(','\\)']],displayMath:[['$$','$$'],['\\[','\\]']],processEscapes:true,tags:'ams',macros:{i:'\\text{i}',im:'\\text{i}'}},svg:{fontCache:'global'}};</script>
<script async src="{{ url_for('static', filename='vendor/mathjax/tex-svg-full.js') }}"></script>
</head>
<body>
<nav class="navbar bg-body-tertiary border-bottom mb-4"><div class="container">
<a class="navbar-brand fw-bold" href="{{ url_for('index') }}">MathBank</a>
<div class="d-flex flex-wrap gap-2"><a class="btn btn-outline-primary" href="{{ url_for('index') }}">高中题库</a><a class="btn btn-outline-primary" href="{{ url_for('university_bank') }}">大学题库</a><a class="btn btn-outline-success" href="{{ url_for('lessons') }}">教案</a><a class="btn btn-outline-dark" href="{{ url_for('random_paper') }}">随机组卷</a><a class="btn btn-outline-primary" href="{{ url_for('selection') }}">已选 <span id="selection-count" class="badge text-bg-primary">{{ session.get('selection',[])|length }}</span></a><a class="btn btn-outline-secondary" href="{{ url_for('settings_page') }}">分类 / Tag</a><a class="btn btn-primary" href="{{ url_for('problem_new') }}">新建题目</a></div>
{% if mathbank_runtime_enabled %}<form method="post" action="{{url_for('mathbank_exit')}}" class="ms-2" onsubmit="prepareMathbankExit(event);return false"><input type="hidden" name="token" value="{{mathbank_exit_token}}"><button class="btn btn-outline-danger" type="submit">保存并退出</button></form>{% endif %}
</div></nav>
<main class="container pb-5">
{% if mathbank_reload_error %}<div class="alert alert-warning" role="alert" style="white-space:pre-wrap">{{mathbank_reload_error}}</div>{% endif %}
{% with msgs=get_flashed_messages(with_categories=true) %}{% for cat,msg in msgs %}<div class="alert alert-{{cat}}">{{msg}}</div>{% endfor %}{% endwith %}
{% block content %}{% endblock %}</main>
<script>
async function prepareMathbankExit(event){
  event.preventDefault();const form=event.currentTarget,button=form.querySelector('button');
  const message=window.mathbankPrepareExit?'保存当前教案并退出 MathBank？':'请先保存页面上的编辑。现在退出并同步已保存的内容？';
  if(!confirm(message))return;button.disabled=true;
  try{if(window.mathbankPrepareExit&&!await window.mathbankPrepareExit()){alert('保存未成功，程序仍然保持运行，请重试。');return}form.submit()}
  catch(error){alert('保存未完成：'+error.message)}finally{button.disabled=false}
}
async function toggleSelection(id,btn){const fd=new FormData();const r=await fetch(`/selection/${id}/toggle`,{method:'POST',headers:{'X-Requested-With':'XMLHttpRequest'},body:fd});if(!r.ok)return;const d=await r.json();btn.className=d.selected?'btn btn-primary':'btn btn-outline-primary';btn.textContent=d.selected?'已选择':'选择';document.getElementById('selection-count').textContent=d.count}

const LESSON_STATEMENT_ENVIRONMENTS={{lesson_statement_environments|tojson}};
const LATEX_COMPLETIONS=[
  {key:'begin',label:'\\begin{}',help:'选择并插入一个 LaTeX 环境',snippet:'\\begin{__CURSOR__}'},
  {key:'item',label:'\\item',help:'添加一个列表项',snippet:'\\item __CURSOR__'},
  {key:'itemize',label:'\\begin{itemize}',help:'无序列表环境',snippet:'\\begin{itemize}\n  \\item __CURSOR__\n\\end{itemize}'},
  {key:'includegraphics',label:'\\includegraphics',help:'插入图片',snippet:'\\includegraphics[width=0.7\\textwidth]{__CURSOR__}'},
  {key:'enumerate',label:'\\begin{enumerate}',help:'编号列表环境',snippet:'\\begin{enumerate}\n  \\item __CURSOR__\n\\end{enumerate}'},
  {key:'enumalpha',label:'\\begin{enumerate}[(a)]',help:'a、b、c 小问',snippet:'\\begin{enumerate}[label=(\\alph*)]\n  \\item __CURSOR__\n\\end{enumerate}'},
  {key:'enumroman',label:'\\begin{enumerate}[(i)]',help:'i、ii、iii 小问',snippet:'\\begin{enumerate}[label=(\\roman*)]\n  \\item __CURSOR__\n\\end{enumerate}'},
  {key:'enumresume',label:'\\begin{enumerate}[resume]',help:'中断后继续原编号',snippet:'\\begin{enumerate}[resume]\n  \\item __CURSOR__\n\\end{enumerate}'},
  {key:'resume',label:'\\begin{enumerate}[resume]',help:'继续上一个编号列表',snippet:'\\begin{enumerate}[resume]\n  \\item __CURSOR__\n\\end{enumerate}'},
  {key:'series',label:'enumerate series / resume',help:'命名并续接指定列表',snippet:'\\begin{enumerate}[series=mylist]\n  \\item __CURSOR__\n\\end{enumerate}\n\n\\begin{enumerate}[resume=mylist]\n  \\item \n\\end{enumerate}'},
  {key:'choices',label:'\\begin{choices}',help:'选择题选项环境',snippet:'\\begin{choices}\n  \\item __CURSOR__\n\\end{choices}'},
  {key:'frac',label:'\\frac{}{}',help:'分数',snippet:'\\frac{__CURSOR__}{}'},
  {key:'sqrt',label:'\\sqrt{}',help:'平方根',snippet:'\\sqrt{__CURSOR__}'},
  {key:'textbf',label:'\\textbf{}',help:'粗体文字',snippet:'\\textbf{__CURSOR__}'},
  {key:'textit',label:'\\textit{}',help:'斜体文字',snippet:'\\textit{__CURSOR__}'},
  {key:'emph',label:'\\emph{}',help:'强调文字',snippet:'\\emph{__CURSOR__}'},
  {key:'underline',label:'\\underline{}',help:'下划线',snippet:'\\underline{__CURSOR__}'},
  {key:'textcolor',label:'\\textcolor{}{}',help:'彩色文字',snippet:'\\textcolor{red}{__CURSOR__}'},
  {key:'boxed',label:'\\boxed{}',help:'给公式加方框',snippet:'\\boxed{__CURSOR__}'},
  {key:'ans',label:'\\ans{}',help:'教师版红色答案',snippet:'\\ans{__CURSOR__}'},
  {key:'AnswerLines',label:'\\AnswerLines{行数}',help:'指定条数的灰色答题横线',snippet:'\\AnswerLines{__CURSOR__}'},
  {key:'qmarks',label:'\\qmarks{}',help:'右侧显示分值',snippet:'\\qmarks{__CURSOR__}'},
  {key:'section',label:'\\section{}',help:'章节标题',snippet:'\\section{__CURSOR__}'},
  {key:'subsection',label:'\\subsection{}',help:'小节标题',snippet:'\\subsection{__CURSOR__}'},
  {key:'subsubsection',label:'\\subsubsection{}',help:'三级标题',snippet:'\\subsubsection{__CURSOR__}'},
  {key:'paragraph',label:'\\paragraph{}',help:'段落标题',snippet:'\\paragraph{__CURSOR__}'},
  {key:'displaystyle',label:'\\displaystyle',help:'使用展示公式样式',snippet:'\\displaystyle '},
  {key:'displaymath',label:'\\[ ... \\]',help:'独立公式',snippet:'\\[\n  __CURSOR__\n\\]'},
  {key:'equation',label:'\\begin{equation*}',help:'独立公式环境',snippet:'\\begin{equation*}\n  __CURSOR__\n\\end{equation*}'},
  {key:'align',label:'\\begin{align*}',help:'多行对齐公式',snippet:'\\begin{align*}\n  __CURSOR__ &= \\\\\n\\end{align*}'},
  {key:'aligned',label:'\\begin{aligned}',help:'公式内多行对齐',snippet:'\\begin{aligned}\n  __CURSOR__ &= \\\\\n\\end{aligned}'},
  {key:'gather',label:'\\begin{gather*}',help:'多行居中公式',snippet:'\\begin{gather*}\n  __CURSOR__ \\\\\n\\end{gather*}'},
  {key:'cases',label:'\\begin{cases}',help:'分段或方程组',snippet:'\\begin{cases}\n  __CURSOR__ & \\\\\n\\end{cases}'},
  {key:'matrix',label:'\\begin{matrix}',help:'无括号矩阵',snippet:'\\begin{matrix}\n  __CURSOR__ &  \\\\\n   & \n\\end{matrix}'},
  {key:'pmatrix',label:'\\begin{pmatrix}',help:'圆括号矩阵',snippet:'\\begin{pmatrix}\n  __CURSOR__ &  \\\\\n   & \n\\end{pmatrix}'},
  {key:'bmatrix',label:'\\begin{bmatrix}',help:'方括号矩阵',snippet:'\\begin{bmatrix}\n  __CURSOR__ &  \\\\\n   & \n\\end{bmatrix}'},
  {key:'vmatrix',label:'\\begin{vmatrix}',help:'行列式',snippet:'\\begin{vmatrix}\n  __CURSOR__ &  \\\\\n   & \n\\end{vmatrix}'},
  {key:'array',label:'\\begin{array}',help:'数学数组',snippet:'\\begin{array}{cc}\n  __CURSOR__ &  \\\\\n   & \n\\end{array}'},
  {key:'center',label:'\\begin{center}',help:'居中环境',snippet:'\\begin{center}\n  __CURSOR__\n\\end{center}'},
  {key:'figure',label:'\\begin{figure}',help:'图片环境',snippet:'\\begin{figure}[htbp]\n  \\centering\n  \\includegraphics[width=0.7\\textwidth]{__CURSOR__}\n  \\caption{}\n  \\label{fig:}\n\\end{figure}'},
  {key:'tabular',label:'\\begin{tabular}',help:'表格环境',snippet:'\\begin{tabular}{cc}\n  __CURSOR__ &  \\\\\n   & \n\\end{tabular}'},
  {key:'label',label:'\\label{}',help:'设置交叉引用标签',snippet:'\\label{__CURSOR__}'},
  {key:'ref',label:'\\ref{}',help:'引用编号',snippet:'\\ref{__CURSOR__}'},
  {key:'eqref',label:'\\eqref{}',help:'引用公式编号',snippet:'\\eqref{__CURSOR__}'},
  {key:'statementref',label:'\\statementref{}',help:'引用定理、命题、引理等',snippet:'\\statementref{__CURSOR__}'},
  {key:'stref',label:'\\stref{}',help:'statementref 简写',snippet:'\\stref{__CURSOR__}'},
  {key:'tag',label:'\\tag{}',help:'手动设置公式编号',snippet:'\\tag{__CURSOR__}'},
  {key:'notag',label:'\\notag',help:'取消当前行编号',snippet:'\\notag'},
  {key:'nonumber',label:'\\nonumber',help:'取消当前行编号',snippet:'\\nonumber'},
  {key:'roman',label:'\\roman*',help:'小写罗马数字编号',snippet:'\\roman*'},
  {key:'Roman',label:'\\Roman{}',help:'大写罗马数字',snippet:'\\Roman{__CURSOR__}'},
  {key:'alph',label:'\\alph*',help:'小写字母编号',snippet:'\\alph*'},
  {key:'Alph',label:'\\Alph{}',help:'大写字母编号',snippet:'\\Alph{__CURSOR__}'},
  {key:'arabic',label:'\\arabic{}',help:'阿拉伯数字编号',snippet:'\\arabic{__CURSOR__}'},
  {key:'cite',label:'\\cite{}',help:'文献引用',snippet:'\\cite{__CURSOR__}'},
  {key:'teachertrue',label:'\\teachertrue',help:'显示教师答案',snippet:'\\teachertrue'},
  {key:'teacherfalse',label:'\\teacherfalse',help:'隐藏教师答案',snippet:'\\teacherfalse'},
  {key:'newpage',label:'\\newpage',help:'另起一页',snippet:'\\newpage'},
  {key:'newline',label:'\\\\',help:'强制换行',snippet:'\\\\'},
  {key:'noindent',label:'\\noindent',help:'取消段首缩进',snippet:'\\noindent '},
  {key:'vspace',label:'\\vspace{}',help:'添加竖直间距',snippet:'\\vspace{__CURSOR__cm}'},
  {key:'hspace',label:'\\hspace{}',help:'添加水平间距',snippet:'\\hspace{__CURSOR__cm}'},
  {key:'hfill',label:'\\hfill',help:'填充水平空间',snippet:'\\hfill '},
  {key:'centerline',label:'\\centerline{}',help:'单行居中',snippet:'\\centerline{__CURSOR__}'},
  {key:'left',label:'\\left( … \\right)',help:'自动伸缩括号',snippet:'\\left(__CURSOR__\\right)'},
  {key:'sum',label:'\\sum_{}^{}',help:'求和符号',snippet:'\\sum_{__CURSOR__}^{}'},
  {key:'prod',label:'\\prod_{}^{}',help:'连乘符号',snippet:'\\prod_{__CURSOR__}^{}'},
  {key:'int',label:'\\int_{}^{}',help:'积分符号',snippet:'\\int_{__CURSOR__}^{}'},
  {key:'lim',label:'\\lim_{}',help:'极限',snippet:'\\lim_{__CURSOR__}'},
  {key:'partial',label:'\\partial',help:'偏导符号',snippet:'\\partial'},
  {key:'infty',label:'\\infty',help:'无穷大',snippet:'\\infty'},
  {key:'cdot',label:'\\cdot',help:'乘点',snippet:'\\cdot'},
  {key:'times',label:'\\times',help:'乘号',snippet:'\\times'},
  {key:'leq',label:'\\leq',help:'小于等于',snippet:'\\leq'},
  {key:'geq',label:'\\geq',help:'大于等于',snippet:'\\geq'},
  {key:'neq',label:'\\neq',help:'不等于',snippet:'\\neq'},
  {key:'approx',label:'\\approx',help:'约等于',snippet:'\\approx'},
  {key:'in',label:'\\in',help:'属于',snippet:'\\in'},
  {key:'subseteq',label:'\\subseteq',help:'子集',snippet:'\\subseteq'},
  {key:'implies',label:'\\implies',help:'推出',snippet:'\\implies'},
  {key:'iff',label:'\\iff',help:'当且仅当',snippet:'\\iff'},
  {key:'forall',label:'\\forall',help:'任意',snippet:'\\forall'},
  {key:'exists',label:'\\exists',help:'存在',snippet:'\\exists'},
  {key:'alpha',label:'\\alpha',help:'希腊字母 α',snippet:'\\alpha'},
  {key:'beta',label:'\\beta',help:'希腊字母 β',snippet:'\\beta'},
  {key:'gamma',label:'\\gamma',help:'希腊字母 γ',snippet:'\\gamma'},
  {key:'delta',label:'\\delta',help:'希腊字母 δ',snippet:'\\delta'},
  {key:'theta',label:'\\theta',help:'希腊字母 θ',snippet:'\\theta'},
  {key:'lambda',label:'\\lambda',help:'希腊字母 λ',snippet:'\\lambda'},
  {key:'mu',label:'\\mu',help:'希腊字母 μ',snippet:'\\mu'},
  {key:'pi',label:'\\pi',help:'圆周率 π',snippet:'\\pi'},
  {key:'rho',label:'\\rho',help:'希腊字母 ρ',snippet:'\\rho'},
  {key:'sigma',label:'\\sigma',help:'希腊字母 σ',snippet:'\\sigma'},
  {key:'phi',label:'\\phi',help:'希腊字母 φ',snippet:'\\phi'},
  {key:'omega',label:'\\omega',help:'希腊字母 ω',snippet:'\\omega'},
  {key:'quad',label:'\\quad',help:'一个 em 的水平间距',snippet:'\\quad '},
  {key:'qquad',label:'\\qquad',help:'两个 em 的水平间距',snippet:'\\qquad '},
  {key:'enspace',label:'\\enspace',help:'半个 em 的水平间距',snippet:'\\enspace '},
  {key:'smallskip',label:'\\smallskip',help:'小段竖直间距',snippet:'\\smallskip\n'},
  {key:'medskip',label:'\\medskip',help:'中等竖直间距',snippet:'\\medskip\n'},
  {key:'bigskip',label:'\\bigskip',help:'较大竖直间距',snippet:'\\bigskip\n'},
  {key:'dfrac',label:'\\dfrac{}{}',help:'显示样式分数',snippet:'\\dfrac{__CURSOR__}{}'},
  {key:'tfrac',label:'\\tfrac{}{}',help:'文本样式分数',snippet:'\\tfrac{__CURSOR__}{}'},
  {key:'binom',label:'\\binom{}{}',help:'二项式系数',snippet:'\\binom{__CURSOR__}{}'},
  {key:'overline',label:'\\overline{}',help:'上划线',snippet:'\\overline{__CURSOR__}'},
  {key:'hat',label:'\\hat{}',help:'帽子重音',snippet:'\\hat{__CURSOR__}'},
  {key:'widehat',label:'\\widehat{}',help:'宽帽子重音',snippet:'\\widehat{__CURSOR__}'},
  {key:'bar',label:'\\bar{}',help:'短上划线',snippet:'\\bar{__CURSOR__}'},
  {key:'vec',label:'\\vec{}',help:'向量箭头',snippet:'\\vec{__CURSOR__}'},
  {key:'dot',label:'\\dot{}',help:'单点重音',snippet:'\\dot{__CURSOR__}'},
  {key:'ddot',label:'\\ddot{}',help:'双点重音',snippet:'\\ddot{__CURSOR__}'},
  {key:'overset',label:'\\overset{}{}',help:'在符号上方添加内容',snippet:'\\overset{__CURSOR__}{}'},
  {key:'underset',label:'\\underset{}{}',help:'在符号下方添加内容',snippet:'\\underset{__CURSOR__}{}'},
  {key:'mathrm',label:'\\mathrm{}',help:'数学环境中的正体',snippet:'\\mathrm{__CURSOR__}'},
  {key:'mathbf',label:'\\mathbf{}',help:'数学粗体',snippet:'\\mathbf{__CURSOR__}'},
  {key:'mathbb',label:'\\mathbb{}',help:'黑板粗体',snippet:'\\mathbb{__CURSOR__}'},
  {key:'mathcal',label:'\\mathcal{}',help:'花体字母',snippet:'\\mathcal{__CURSOR__}'},
  {key:'text',label:'\\text{}',help:'公式中插入普通文字',snippet:'\\text{__CURSOR__}'},
  {key:'abs',label:'\\left|…\\right|',help:'绝对值',snippet:'\\left|__CURSOR__\\right|'},
  {key:'norm',label:'\\left\\|…\\right\\|',help:'范数',snippet:'\\left\\|__CURSOR__\\right\\|'},
  {key:'ceil',label:'\\left\\lceil…\\right\\rceil',help:'向上取整',snippet:'\\left\\lceil __CURSOR__ \\right\\rceil'},
  {key:'floor',label:'\\left\\lfloor…\\right\\rfloor',help:'向下取整',snippet:'\\left\\lfloor __CURSOR__ \\right\\rfloor'},
  {key:'sin',label:'\\sin',help:'正弦',snippet:'\\sin '},
  {key:'cos',label:'\\cos',help:'余弦',snippet:'\\cos '},
  {key:'tan',label:'\\tan',help:'正切',snippet:'\\tan '},
  {key:'log',label:'\\log',help:'对数',snippet:'\\log '},
  {key:'ln',label:'\\ln',help:'自然对数',snippet:'\\ln '},
  {key:'exp',label:'\\exp',help:'指数函数',snippet:'\\exp '},
  {key:'max',label:'\\max',help:'最大值',snippet:'\\max '},
  {key:'min',label:'\\min',help:'最小值',snippet:'\\min '},
  {key:'det',label:'\\det',help:'行列式算子',snippet:'\\det '},
  {key:'gcd',label:'\\gcd',help:'最大公因数',snippet:'\\gcd '},
  {key:'cup',label:'\\cup',help:'集合并',snippet:'\\cup'},
  {key:'cap',label:'\\cap',help:'集合交',snippet:'\\cap'},
  {key:'setminus',label:'\\setminus',help:'集合差',snippet:'\\setminus'},
  {key:'emptyset',label:'\\emptyset',help:'空集',snippet:'\\emptyset'},
  {key:'notin',label:'\\notin',help:'不属于',snippet:'\\notin'},
  {key:'supseteq',label:'\\supseteq',help:'包含集合',snippet:'\\supseteq'},
  {key:'mathbbr',label:'\\mathbb{R}',help:'实数集',snippet:'\\mathbb{R}'},
  {key:'mathbbn',label:'\\mathbb{N}',help:'自然数集',snippet:'\\mathbb{N}'},
  {key:'mathbbz',label:'\\mathbb{Z}',help:'整数集',snippet:'\\mathbb{Z}'},
  {key:'mathbbq',label:'\\mathbb{Q}',help:'有理数集',snippet:'\\mathbb{Q}'},
  {key:'mathbbc',label:'\\mathbb{C}',help:'复数集',snippet:'\\mathbb{C}'},
  {key:'to',label:'\\to',help:'趋向或映射箭头',snippet:'\\to'},
  {key:'mapsto',label:'\\mapsto',help:'映射到',snippet:'\\mapsto'},
  {key:'rightarrow',label:'\\rightarrow',help:'右箭头',snippet:'\\rightarrow'},
  {key:'leftarrow',label:'\\leftarrow',help:'左箭头',snippet:'\\leftarrow'},
  {key:'leftrightarrow',label:'\\leftrightarrow',help:'双向箭头',snippet:'\\leftrightarrow'},
  {key:'doublerightarrow',label:'\\Rightarrow',help:'推出箭头',snippet:'\\Rightarrow'},
  {key:'doubleleftrightarrow',label:'\\Leftrightarrow',help:'等价箭头',snippet:'\\Leftrightarrow'},
  {key:'angle',label:'\\angle',help:'角符号',snippet:'\\angle'},
  {key:'triangle',label:'\\triangle',help:'三角形符号',snippet:'\\triangle'},
  {key:'parallel',label:'\\parallel',help:'平行',snippet:'\\parallel'},
  {key:'perp',label:'\\perp',help:'垂直',snippet:'\\perp'},
  {key:'ldots',label:'\\ldots',help:'底部省略号',snippet:'\\ldots'},
  {key:'cdots',label:'\\cdots',help:'居中省略号',snippet:'\\cdots'},
  {key:'vdots',label:'\\vdots',help:'竖直省略号',snippet:'\\vdots'},
  {key:'ddots',label:'\\ddots',help:'对角省略号',snippet:'\\ddots'},
];
LESSON_STATEMENT_ENVIRONMENTS.forEach(statement=>LATEX_COMPLETIONS.push({
  key:statement.name,
  label:`\\begin{${statement.name}}`,
  help:`${statement.label}（共享章节编号）`,
  snippet:`\\begin{${statement.name}}\n  \\label{${statement.name}:__CURSOR__}\n  \n\\end{${statement.name}}`,
}));

const LATEX_ENVIRONMENTS=[
  ...LESSON_STATEMENT_ENVIRONMENTS.map(statement=>({
    key:statement.name,
    help:`${statement.label}（共享章节编号）`,
    snippet:`${statement.name}}\n  \\label{${statement.name}:__CURSOR__}\n  \n\\end{${statement.name}}`,
  })),
  {key:'center',help:'居中环境',snippet:'center}\n  __CURSOR__\n\\end{center}'},
  {key:'flushleft',help:'左对齐环境',snippet:'flushleft}\n  __CURSOR__\n\\end{flushleft}'},
  {key:'flushright',help:'右对齐环境',snippet:'flushright}\n  __CURSOR__\n\\end{flushright}'},
  {key:'enumerate',help:'编号列表',snippet:'enumerate}\n  \\item __CURSOR__\n\\end{enumerate}'},
  {key:'itemize',help:'项目符号列表',snippet:'itemize}\n  \\item __CURSOR__\n\\end{itemize}'},
  {key:'description',help:'说明列表',snippet:'description}\n  \\item[__CURSOR__] \n\\end{description}'},
  {key:'choices',help:'选择题选项',snippet:'choices}\n  \\item __CURSOR__\n\\end{choices}'},
  {key:'equation',help:'带编号独立公式',snippet:'equation}\n  __CURSOR__\n\\end{equation}'},
  {key:'equation*',help:'不编号独立公式',snippet:'equation*}\n  __CURSOR__\n\\end{equation*}'},
  {key:'align',help:'带编号多行对齐公式',snippet:'align}\n  __CURSOR__ &= \\\\\n\\end{align}'},
  {key:'align*',help:'不编号多行对齐公式',snippet:'align*}\n  __CURSOR__ &= \\\\\n\\end{align*}'},
  {key:'aligned',help:'公式内部多行对齐',snippet:'aligned}\n  __CURSOR__ &= \\\\\n\\end{aligned}'},
  {key:'gather',help:'带编号多行居中公式',snippet:'gather}\n  __CURSOR__ \\\\\n\\end{gather}'},
  {key:'gather*',help:'不编号多行居中公式',snippet:'gather*}\n  __CURSOR__ \\\\\n\\end{gather*}'},
  {key:'cases',help:'分段函数或方程组',snippet:'cases}\n  __CURSOR__ & \\\\\n\\end{cases}'},
  {key:'matrix',help:'无括号矩阵',snippet:'matrix}\n  __CURSOR__ &  \\\\\n   & \n\\end{matrix}'},
  {key:'pmatrix',help:'圆括号矩阵',snippet:'pmatrix}\n  __CURSOR__ &  \\\\\n   & \n\\end{pmatrix}'},
  {key:'bmatrix',help:'方括号矩阵',snippet:'bmatrix}\n  __CURSOR__ &  \\\\\n   & \n\\end{bmatrix}'},
  {key:'vmatrix',help:'单竖线行列式',snippet:'vmatrix}\n  __CURSOR__ &  \\\\\n   & \n\\end{vmatrix}'},
  {key:'Vmatrix',help:'双竖线矩阵',snippet:'Vmatrix}\n  __CURSOR__ &  \\\\\n   & \n\\end{Vmatrix}'},
  {key:'array',help:'数学数组',snippet:'array}{cc}\n  __CURSOR__ &  \\\\\n   & \n\\end{array}'},
  {key:'tabular',help:'普通表格',snippet:'tabular}{cc}\n  __CURSOR__ &  \\\\\n   & \n\\end{tabular}'},
  {key:'figure',help:'浮动图片',snippet:'figure}[htbp]\n  \\centering\n  \\includegraphics[width=0.7\\textwidth]{__CURSOR__}\n  \\caption{}\n\\end{figure}'},
  {key:'minipage',help:'小页面区域',snippet:'minipage}{0.48\\textwidth}\n  __CURSOR__\n\\end{minipage}'},
  {key:'tcolorbox',help:'可分页彩色框',snippet:'tcolorbox}[breakable]\n  __CURSOR__\n\\end{tcolorbox}'},
  {key:'quote',help:'短引用',snippet:'quote}\n  __CURSOR__\n\\end{quote}'},
  {key:'quotation',help:'长引用',snippet:'quotation}\n  __CURSOR__\n\\end{quotation}'},
  {key:'verbatim',help:'原样代码文本',snippet:'verbatim}\n__CURSOR__\n\\end{verbatim}'},
  {key:'tikzpicture',help:'TikZ 绘图环境',snippet:'tikzpicture}\n  __CURSOR__\n\\end{tikzpicture}'},
];
const LATEX_AUTO_PAIRS=[
  {open:'\\left(',close:'\\right)'},
  {open:'\\left[',close:'\\right]'},
  {open:'\\(',close:'\\)'},
  {open:'\\[',close:'\\]'},
  {open:'(',close:')'},
  {open:'[',close:']'},
  {open:'{',close:'}'},
];
function latexCaretPoint(el,pos){const style=getComputedStyle(el),mirror=document.createElement('div');mirror.style.cssText='position:fixed;left:0;top:0;visibility:hidden;white-space:pre-wrap;overflow-wrap:break-word;';['fontFamily','fontSize','fontWeight','fontStyle','lineHeight','letterSpacing','textTransform','paddingTop','paddingRight','paddingBottom','paddingLeft','borderTopWidth','borderRightWidth','borderBottomWidth','borderLeftWidth','boxSizing'].forEach(k=>mirror.style[k]=style[k]);mirror.style.width=el.offsetWidth+'px';mirror.textContent=el.value.slice(0,pos);const marker=document.createElement('span');marker.textContent=el.value.slice(pos,pos+1)||' ';mirror.appendChild(marker);document.body.appendChild(mirror);const er=el.getBoundingClientRect(),point={left:er.left+marker.offsetLeft-el.scrollLeft,top:er.top+marker.offsetTop-el.scrollTop+(parseFloat(style.lineHeight)||20)};mirror.remove();return point}
function rankLatexMatches(entries,query){
  const needle=query.toLowerCase();
  return entries.map((entry,originalIndex)=>{
    const key=entry.key.toLowerCase();
    if(key===needle)return{entry,score:[0,0,0,key.length,originalIndex]};
    if(key.startsWith(needle))return{entry,score:[1,0,0,key.length,originalIndex]};
    const substringAt=key.indexOf(needle);
    if(substringAt>=0)return{entry,score:[2,substringAt,0,key.length,originalIndex]};
    let keyIndex=0,first=-1,last=-1,gaps=0;
    for(const char of needle){
      const foundAt=key.indexOf(char,keyIndex);
      if(foundAt<0)return null;
      if(first<0)first=foundAt;
      if(last>=0)gaps+=foundAt-last-1;
      last=foundAt;keyIndex=foundAt+1;
    }
    return{entry,score:[3,first,gaps,key.length,originalIndex]};
  }).filter(Boolean).sort((a,b)=>{
    for(let i=0;i<a.score.length;i++)if(a.score[i]!==b.score[i])return a.score[i]-b.score[i];
    return 0;
  }).map(x=>x.entry);
}
function attachLatexAutocomplete(el){
  if(el.dataset.latexAutocomplete)return;
  el.dataset.latexAutocomplete='1';
  let popup=null,items=[],active=0,tokenStart=0,tokenEnd=0,autoPairing=false,normalisingImaginaryUnit=false,choosingCompletion=false;
  const indentUnit='  ';
  function close(){popup?.remove();popup=null;items=[]}
  function notifyEditorChange(){el.dispatchEvent(new Event('input',{bubbles:true}))}
  function choose(index){
    if(!popup||!items[index])return;
    const picked=items[index],marker='__CURSOR__',at=picked.snippet.indexOf(marker),text=picked.snippet.replace(marker,'');
    el.setRangeText(text,tokenStart,tokenEnd,'end');
    const cursor=tokenStart+(at<0?text.length:at);
    el.setSelectionRange(cursor,cursor);
    close();el.focus();
    choosingCompletion=true;
    try{el.dispatchEvent(new Event('input',{bubbles:true}))}finally{choosingCompletion=false}
    if(!showReferenceLabels())close();
  }
  function paint(){if(!popup)return;[...popup.children].forEach((node,i)=>node.classList.toggle('active',i===active));popup.children[active]?.scrollIntoView({block:'nearest'})}
  function show(found,start,end){
    close();items=found.slice(0,12);if(!items.length)return;
    tokenStart=start;tokenEnd=end;active=0;
    popup=document.createElement('div');popup.className='latex-autocomplete';
    items.forEach((item,i)=>{const button=document.createElement('button');button.type='button';button.className='latex-autocomplete-item';button.innerHTML=`<span class="latex-autocomplete-command"></span><span class="latex-autocomplete-help"></span>`;button.children[0].textContent=item.label||item.key;button.children[1].textContent=item.help;button.addEventListener('mousedown',e=>{e.preventDefault();choose(i)});popup.appendChild(button)});
    document.body.appendChild(popup);const p=latexCaretPoint(el,el.selectionStart),w=390;popup.style.left=Math.max(8,Math.min(p.left,innerWidth-w-8))+'px';popup.style.top=Math.max(8,Math.min(p.top+4,innerHeight-popup.offsetHeight-8))+'px';paint();
  }
  function completeDelimiterPair(event){
    if(
      autoPairing
      ||event?.inputType!=='insertText'
      ||!event.data
      ||el.selectionStart!==el.selectionEnd
    )return false;
    const cursor=el.selectionStart,before=el.value.slice(0,cursor);
    const pair=LATEX_AUTO_PAIRS.find(x=>before.endsWith(x.open));
    if(
      !pair
      ||!pair.open.endsWith(event.data)
      ||el.value.slice(cursor).startsWith(pair.close)
    )return false;
    el.setRangeText(pair.close,cursor,cursor,'end');
    el.setSelectionRange(cursor,cursor);
    return true;
  }
  function normaliseImaginaryUnit(event){
    if(
      event?.type!=='input'
      ||el.selectionStart!==el.selectionEnd
    )return false;
    const cursor=el.selectionStart;
    const before=el.value.slice(0,cursor);
    const uppercaseAt=before.endsWith('\\Im')?cursor-2:before.endsWith('\\I')?cursor-1:-1;
    if(uppercaseAt<0)return false;
    el.setRangeText('i',uppercaseAt,uppercaseAt+1,'end');
    el.setSelectionRange(cursor,cursor);
    return true;
  }
  function labelsBeforeCursor(cursor){
    const editors=[...document.querySelectorAll('textarea.latex-editor,textarea.lesson-editor')];
    const activeIndex=editors.indexOf(el),seen=new Set(),labels=[];
    editors.forEach((editor,index)=>{
      if(activeIndex>=0&&index>activeIndex)return;
      const source=editor===el?editor.value.slice(0,cursor):editor.value;
      const pattern=/\\label\s*\{([^{}]+)\}/g;
      let match;
      while((match=pattern.exec(source))!==null){
        const value=match[1].trim();
        if(!value||seen.has(value))continue;
        seen.add(value);labels.push(value);
      }
    });
    return labels;
  }
  function showReferenceLabels(){
    const cursor=el.selectionStart,before=el.value.slice(0,cursor);
    const match=before.match(/\\([A-Za-z]*ref)\*?\s*\{([^{}]*)$/i);
    const hyperMatch=before.match(/\\hyperref\s*\[([^\[\]]*)$/i);
    const activeMatch=match||hyperMatch;
    if(!activeMatch)return false;
    const query=match?match[2]:hyperMatch[1];
    const closeCharacter=match?'}':']';
    const entries=labelsBeforeCursor(cursor-activeMatch[0].length).map(value=>({
      key:value,label:value,help:'此前定义的 label',snippet:match?value+'}__CURSOR__':value+']{__CURSOR__}'
    }));
    const found=rankLatexMatches(entries,query);
    const closingCharacter=el.value[cursor]===closeCharacter?1:0;
    show(found,cursor-query.length,cursor+closingCharacter);
    return true;
  }
  function update(event){
    if(choosingCompletion){close();return}
    if(normalisingImaginaryUnit){close();return}
    if(normaliseImaginaryUnit(event)){
      normalisingImaginaryUnit=true;
      el.dispatchEvent(new Event('input',{bubbles:true}));
      normalisingImaginaryUnit=false;
    }
    if(completeDelimiterPair(event)){
      autoPairing=true;
      el.dispatchEvent(new Event('input',{bubbles:true}));
      autoPairing=false;
    }
    if(showReferenceLabels())return;
    const cursor=el.selectionStart,before=el.value.slice(0,cursor);
    const environmentMatch=before.match(/\\begin\{([A-Za-z*]*)$/);
    if(environmentMatch){
      const query=environmentMatch[1].toLowerCase();
      const found=rankLatexMatches(LATEX_ENVIRONMENTS,query);
      const closingBrace=el.value[cursor]==='}'?1:0;
      show(found,cursor-environmentMatch[1].length,cursor+closingBrace);return;
    }
    const commandMatch=before.match(/\\([A-Za-z]*)$/);
    if(!commandMatch||!commandMatch[1]){close();return}
    const query=commandMatch[1].toLowerCase();
    if(query==='i'||query==='im'){close();return}
    const found=rankLatexMatches(LATEX_COMPLETIONS,query);
    show(found,cursor-commandMatch[0].length,cursor);
  }
  function changeIndent(outdent){
    const start=el.selectionStart,end=el.selectionEnd;
    const lineStart=el.value.lastIndexOf('\n',start-1)+1;

    if(start===end){
      if(!outdent){
        el.setRangeText(indentUnit,start,end,'end');
      }else{
        const linePrefix=el.value.slice(lineStart,start);
        const match=linePrefix.match(/^(?: {1,2}|\t)/);
        if(!match)return;
        const removed=match[0].length;
        el.setRangeText('',lineStart,lineStart+removed,'end');
        const cursor=Math.max(lineStart,start-removed);
        el.setSelectionRange(cursor,cursor);
      }
      notifyEditorChange();
      return;
    }

    let blockEnd=end;
    if(el.value[end-1]==='\n')blockEnd=end-1;
    const original=el.value.slice(lineStart,blockEnd);
    const lines=original.split('\n');
    const edits=[];
    let sourceOffset=0;
    const changed=lines.map(line=>{
      const absoluteLineStart=lineStart+sourceOffset;
      sourceOffset+=line.length+1;
      if(!outdent){
        edits.push({position:absoluteLineStart,removed:0,inserted:indentUnit.length});
        return indentUnit+line;
      }
      const match=line.match(/^(?: {1,2}|\t)/);
      if(!match)return line;
      edits.push({position:absoluteLineStart,removed:match[0].length,inserted:0});
      return line.slice(match[0].length);
    }).join('\n');

    function mapPosition(position){
      let mapped=position;
      edits.forEach(edit=>{
        if(edit.inserted&&edit.position<position) mapped+=edit.inserted;
        if(edit.removed&&edit.position<position){
          mapped-=Math.min(edit.removed,position-edit.position);
        }
      });
      return mapped;
    }

    el.setRangeText(changed,lineStart,blockEnd,'end');
    el.setSelectionRange(mapPosition(start),mapPosition(end));
    notifyEditorChange();
  }
  function insertIndentedNewline(){
    const start=el.selectionStart,end=el.selectionEnd;
    const lineStart=el.value.lastIndexOf('\n',start-1)+1;
    const nextBreak=el.value.indexOf('\n',end);
    const beforeLine=el.value.slice(lineStart,start);
    const afterLine=el.value.slice(end,nextBreak<0?el.value.length:nextBreak);
    const baseIndent=(beforeLine.match(/^[ \t]*/)||[''])[0];
    const trimmedBefore=beforeLine.trimEnd();
    const beginMatch=trimmedBefore.match(/\\begin\{([^{}]+)\}(?:\[[^\]]*\])?$/);
    const displayOpen=/\\\[$/.test(trimmedBefore);
    const matchingClose=beginMatch
      ? afterLine.trimStart().startsWith('\\end{'+beginMatch[1]+'}')
      : displayOpen&&afterLine.trimStart().startsWith('\\]');
    const innerIndent=(beginMatch||displayOpen)?indentUnit:'';
    let inserted='\n'+baseIndent+innerIndent;
    let cursor=start+inserted.length;
    if(matchingClose)inserted+='\n'+baseIndent;
    el.setRangeText(inserted,start,end,'end');
    el.setSelectionRange(cursor,cursor);
    notifyEditorChange();
  }
  function skipExistingCloser(event){
    const cursor=el.selectionStart;
    if(
      el.selectionStart===el.selectionEnd
      &&')]}'.includes(event.key)
      &&el.value[cursor]===event.key
    ){
      event.preventDefault();close();
      el.setSelectionRange(cursor+1,cursor+1);
      return true;
    }
    return false;
  }
  el.addEventListener('input',update);el.addEventListener('click',update);el.addEventListener('scroll',close);el.addEventListener('blur',()=>setTimeout(close,120));
  el.addEventListener('keydown',e=>{
    if(popup){
      if(e.key==='ArrowDown'){e.preventDefault();active=(active+1)%items.length;paint();return}
      if(e.key==='ArrowUp'){e.preventDefault();active=(active-1+items.length)%items.length;paint();return}
      if(e.key==='Enter'){e.preventDefault();choose(active);return}
      if(e.key==='Escape'){e.preventDefault();close();return}
    }
    if(e.key==='('&&!e.ctrlKey&&!e.metaKey&&!e.altKey){
      e.preventDefault();close();
      const start=el.selectionStart,end=el.selectionEnd,selected=el.value.slice(start,end);
      const before=el.value.slice(0,start);
      const pair=LATEX_AUTO_PAIRS.find(x=>x.open.endsWith(e.key)&&before.endsWith(x.open.slice(0,-1)));
      el.setRangeText('('+selected+pair.close,start,end,'end');
      el.setSelectionRange(start+1+selected.length,start+1+selected.length);
      notifyEditorChange();return;
    }
    if(skipExistingCloser(e))return;
    if(e.key==='Tab'){
      e.preventDefault();close();changeIndent(e.shiftKey);return;
    }
    if(e.key==='Enter'&&!e.shiftKey&&!e.ctrlKey&&!e.altKey&&!e.metaKey){
      e.preventDefault();close();insertIndentedNewline();
    }
  })
}
document.addEventListener('DOMContentLoaded',()=>document.querySelectorAll('textarea.latex-editor,textarea.lesson-editor').forEach(attachLatexAutocomplete));
</script>{% block scripts %}{% endblock %}</body></html>'''

INDEX = r'''{% extends "base.html" %}{% block title %}{{bank_title}} · MathBank{% endblock %}{% block content %}
<div class="d-flex justify-content-between align-items-center gap-3 mb-2"><h1 class="h3 mb-0">{{bank_title}}</h1><a class="btn btn-primary" href="{{url_for('problem_new',bank=bank)}}">＋ 新建{{'大学' if bank=='university' else '高中'}}题目</a></div>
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
<div class="col-lg-2"><select class="form-select" name="source"><option value="">全部来源</option><option value="none" {% if filters.source=='none' %}selected{% endif %}>None</option>{% for x in sources %}<option value="{{x.id}}" {% if filters.source==x.id|string %}selected{% endif %}>{{x.name}}</option>{% endfor %}</select></div>
<div class="col-lg-2"><select class="form-select" name="type"><option value="">全部题型</option>{% for x in types %}<option value="{{x.id}}" {% if filters.type==x.id|string %}selected{% endif %}>{{x.name}}</option>{% endfor %}</select></div>
{% if bank=='university' %}<div class="col-lg-4"><select class="form-select" name="university_tag"><option value="">All University Tags</option>{% for x in university_tags %}<option value="{{x.id}}" {% if filters.university_tag==x.id|string %}selected{% endif %}>{{'— ' * (x.depth-1)}}{{x.path}}</option>{% endfor %}</select></div>
{% else %}<div class="col-lg-2"><select class="form-select" name="tag" id="filterTag"><option value="">全部大 Tag</option>{% for x in tags %}<option value="{{x.id}}" {% if filters.tag==x.id|string %}selected{% endif %}>{{x.name}}{% if not x.is_visible %}（隐藏）{% endif %}</option>{% endfor %}</select></div>
<div class="col-lg-2"><select class="form-select" name="specific_tag" id="filterSpecificTag"><option value="">全部 Specific Tag</option>{% for x in specific_tags %}<option value="{{x.id}}" data-parent="{{x.tag_id}}" {% if filters.specific_tag==x.id|string %}selected{% endif %}>{{x.tag_name}} › {{x.name}}</option>{% endfor %}</select></div>{% endif %}
<div class="col-lg-1"><select class="form-select" name="difficulty"><option value="">难度</option>{% for n in ['1','2','3','4','5'] %}<option value="{{n}}" {% if filters.difficulty==n %}selected{% endif %}>{{n}}</option>{% endfor %}</select></div>
<div class="col-lg-1 d-grid"><button class="btn btn-dark">筛选</button></div></div></form>
<form class="d-flex justify-content-end align-items-center gap-2 mb-4" method="get">
<input type="hidden" name="q" value="{{filters.q}}"><input type="hidden" name="source" value="{{filters.source}}"><input type="hidden" name="type" value="{{filters.type}}">{% if bank=='university' %}<input type="hidden" name="university_tag" value="{{filters.university_tag}}">{% else %}<input type="hidden" name="tag" value="{{filters.tag}}"><input type="hidden" name="specific_tag" value="{{filters.specific_tag}}">{% endif %}<input type="hidden" name="difficulty" value="{{filters.difficulty}}">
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
<div class="meta mb-2">{% if p.source_name %}<span class="badge text-bg-light border">{{p.source_name}}</span>{% endif %}{% if p.source_detail %}<span class="text-secondary">{{p.source_detail}}</span>{% endif %}{% for x in p.types %}<span class="badge bg-info-subtle text-info-emphasis border border-info-subtle">{{x.name}}</span>{% endfor %}{% if bank=='university' %}{% for x in p.university_tags %}<span class="badge rounded-pill text-bg-secondary">{{x.path}}</span>{% endfor %}{% else %}{% for x in p.tags %}<span class="badge rounded-pill text-bg-secondary">#{{x.name}}</span>{% endfor %}{% for x in p.specific_tags %}<span class="badge rounded-pill bg-light text-dark border">{{x.tag_name}} › {{x.name}}</span>{% endfor %}{% endif %}{% if p.difficulty %}<span class="badge text-bg-warning">难度 {{p.difficulty}}</span>{% endif %}</div>
<div class="status-row">
{% if not p.answer_latex|trim %}<span class="badge text-bg-danger">Answer：无</span>{% elif p.answer_complete %}<span class="badge text-bg-success">Answer：完整</span>{% else %}<span class="badge text-bg-warning">Answer：未完成</span>{% endif %}
{% if not p.hint_latex|trim %}<span class="badge text-bg-light border text-secondary">Hint：无</span>{% elif p.hint_complete %}<span class="badge text-bg-success">Hint：完整</span>{% else %}<span class="badge text-bg-warning">Hint：未完成</span>{% endif %}
{% if not p.remark_latex|trim %}<span class="badge text-bg-light border text-secondary">Remark：无</span>{% elif p.remark_complete %}<span class="badge text-bg-success">Remark：完整</span>{% else %}<span class="badge text-bg-warning">Remark：未完成</span>{% endif %}
{% if not p.outlook_latex|trim %}<span class="badge text-bg-light border text-secondary">Outlook：无</span>{% elif p.outlook_complete %}<span class="badge text-bg-success">Outlook：完整</span>{% else %}<span class="badge text-bg-warning">Outlook：未完成</span>{% endif %}
{% if not p.exercise_latex|trim %}<span class="badge text-bg-light border text-secondary">Exercise：无</span>{% elif p.exercise_complete %}<span class="badge text-bg-success">Exercise：完整</span>{% else %}<span class="badge text-bg-warning">Exercise：未完成</span>{% endif %}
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
<div class="d-flex justify-content-between gap-3"><div><h1 class="h3">{{problem.title}}</h1><div class="meta">{% if problem.source_name %}<span class="badge text-bg-light border">{{problem.source_name}}</span>{% endif %}{% if problem.source_detail %}<span class="text-secondary">{{problem.source_detail}}</span>{% endif %}{% for x in types %}<span class="badge bg-info-subtle text-info-emphasis border border-info-subtle">{{x.name}}</span>{% endfor %}{% if problem.bank=='university' %}{% for x in university_tags %}<span class="badge rounded-pill text-bg-secondary">{{x.path}}</span>{% endfor %}{% else %}{% for x in tags %}<span class="badge rounded-pill text-bg-secondary">#{{x.name}}</span>{% endfor %}{% for x in specific_tags %}<span class="badge rounded-pill bg-light text-dark border">{{x.tag_name}} › {{x.name}}</span>{% endfor %}{% endif %}{% if problem.difficulty %}<span class="badge text-bg-warning">难度 {{problem.difficulty}}</span>{% endif %}</div>
<div class="status-row">{% if not problem.answer_latex|trim %}<span class="badge text-bg-danger">Answer：无</span>{% elif problem.answer_complete %}<span class="badge text-bg-success">Answer：完整</span>{% else %}<span class="badge text-bg-warning">Answer：未完成</span>{% endif %}{% if not problem.hint_latex|trim %}<span class="badge text-bg-light border text-secondary">Hint：无</span>{% elif problem.hint_complete %}<span class="badge text-bg-success">Hint：完整</span>{% else %}<span class="badge text-bg-warning">Hint：未完成</span>{% endif %}{% if not problem.remark_latex|trim %}<span class="badge text-bg-light border text-secondary">Remark：无</span>{% elif problem.remark_complete %}<span class="badge text-bg-success">Remark：完整</span>{% else %}<span class="badge text-bg-warning">Remark：未完成</span>{% endif %}{% if not problem.outlook_latex|trim %}<span class="badge text-bg-light border text-secondary">Outlook：无</span>{% elif problem.outlook_complete %}<span class="badge text-bg-success">Outlook：完整</span>{% else %}<span class="badge text-bg-warning">Outlook：未完成</span>{% endif %}{% if not problem.exercise_latex|trim %}<span class="badge text-bg-light border text-secondary">Exercise：无</span>{% elif problem.exercise_complete %}<span class="badge text-bg-success">Exercise：完整</span>{% else %}<span class="badge text-bg-warning">Exercise：未完成</span>{% endif %}</div>
</div><div class="d-flex gap-2"><button class="btn {% if is_selected %}btn-primary{% else %}btn-outline-primary{% endif %}" onclick="toggleSelection({{problem.id}},this)">{% if is_selected %}已选择{% else %}选择{% endif %}</button><a class="btn btn-outline-secondary" href="{{url_for('problem_edit',problem_id=problem.id)}}">编辑</a></div></div>
<section class="cardx mt-4 mb-3"><div class="section-label mb-2">题目</div><div class="latex">{{question_html|safe}}</div></section>
{% if problem.answer_latex %}<section class="cardx mb-3"><div class="d-flex justify-content-between align-items-center"><div><span class="section-label">答案</span> {% if problem.answer_complete %}<span class="badge text-bg-success ms-2">已完整</span>{% else %}<span class="badge text-bg-warning ms-2">未完成</span>{% endif %}</div><button id="ansBtn" class="btn btn-sm btn-outline-dark">{% if problem.answer_default_visible %}隐藏答案{% else %}显示答案{% endif %}</button></div><div id="ans" class="latex mt-3 {% if not problem.answer_default_visible %}d-none{% endif %}">{{answer_html|safe}}</div></section>{% endif %}
{% if problem.hint_latex %}<section class="cardx mb-3"><div><span class="section-label">Hint</span> {% if problem.hint_complete %}<span class="badge text-bg-success ms-2">已完整</span>{% else %}<span class="badge text-bg-warning ms-2">未完成</span>{% endif %}</div><div class="latex mt-2">{{hint_html|safe}}</div></section>{% endif %}
{% if problem.remark_latex %}<section class="cardx mb-3"><div><span class="section-label">Remark</span> {% if problem.remark_complete %}<span class="badge text-bg-success ms-2">已完整</span>{% else %}<span class="badge text-bg-warning ms-2">未完成</span>{% endif %}</div><div class="latex mt-2">{{remark_html|safe}}</div></section>{% endif %}
{% if problem.outlook_latex %}<section class="cardx mb-3"><div><span class="section-label">Outlook</span> {% if problem.outlook_complete %}<span class="badge text-bg-success ms-2">已完整</span>{% else %}<span class="badge text-bg-warning ms-2">未完成</span>{% endif %}</div><div class="latex mt-2">{{outlook_html|safe}}</div></section>{% endif %}
{% if problem.exercise_latex %}<section class="cardx"><div><span class="section-label">Exercise</span> {% if problem.exercise_complete %}<span class="badge text-bg-success ms-2">已完整</span>{% else %}<span class="badge text-bg-warning ms-2">未完成</span>{% endif %}</div><div class="latex mt-2">{{exercise_html|safe}}</div></section>{% endif %}
{% endblock %}{% block scripts %}<script>const b=document.getElementById('ansBtn'),a=document.getElementById('ans');if(b&&a)b.onclick=()=>{const h=a.classList.toggle('d-none');b.textContent=h?'显示答案':'隐藏答案'}</script>{% endblock %}'''

FORM = r'''{% extends "base.html" %}{% block title %}{% if problem %}编辑题目{% else %}新建题目{% endif %} · MathBank{% endblock %}{% block content %}
<div class="d-flex justify-content-between align-items-center gap-3 mb-3">
  <h1 class="h3 mb-0">{% if problem %}编辑题目{% else %}新建题目{% endif %} <span class="badge text-bg-light border fs-6">{{'大学题库' if bank=='university' else '高中题库'}}</span></h1>
  <div class="d-flex align-items-center gap-2"><div class="form-check me-1"><input class="form-check-input" type="checkbox" name="include_source_export" value="1" id="includeSourceSingle" form="problemForm" checked><label class="form-check-label small text-nowrap" for="includeSourceSingle">附带出处</label></div><button class="btn btn-outline-primary" type="submit" form="problemForm" formnovalidate formaction="{{url_for('problem_export_fragment')}}">导出 LaTeX</button><button class="btn btn-primary px-4" type="submit" form="problemForm">保存</button></div>
</div>
<form id="problemForm" method="post" enctype="multipart/form-data">{% if problem %}<input type="hidden" name="problem_id" value="{{problem.id}}">{% endif %}<div class="row g-3"><div class="col-lg-8">

<div class="cardx mb-3"><label class="form-label fw-semibold" for="problemTitle">题目名称<span class="required-star">*</span></label><input class="form-control" id="problemTitle" name="title" list="problemTitleSuggestions" autocomplete="off" required value="{{request.form.get('title', problem.title if problem else '')}}"><datalist id="problemTitleSuggestions">{% for title in title_suggestions %}<option value="{{title}}">{% endfor %}</datalist></div>

<div class="cardx mb-3"><div class="d-flex justify-content-between"><label class="form-label fw-semibold">题目 LaTeX<span class="required-star">*</span></label><button class="btn btn-sm btn-outline-secondary" type="button" onclick="preview('question_latex','qpreview')">刷新预览</button></div><textarea id="question_latex" class="latex-editor" name="question_latex" required>{{request.form.get('question_latex', problem.question_latex if problem else '')}}</textarea><div class="small text-secondary mt-2">预览</div><div id="qpreview" class="preview"></div></div>

<div class="cardx mb-3"><div class="d-flex justify-content-between"><label class="form-label fw-semibold">答案 LaTeX</label><button class="btn btn-sm btn-outline-secondary" type="button" onclick="preview('answer_latex','apreview')">刷新预览</button></div><textarea id="answer_latex" class="latex-editor" name="answer_latex">{{request.form.get('answer_latex', problem.answer_latex if problem else '')}}</textarea><div class="form-check mt-3"><input class="form-check-input" type="checkbox" name="answer_complete" id="answer_complete" {% if request.method=='POST' %}{% if request.form.get('answer_complete') %}checked{% endif %}{% elif problem and problem.answer_complete %}checked{% endif %}><label class="form-check-label fw-semibold" for="answer_complete">答案已填写完整</label></div><div class="small text-secondary mt-2">预览</div><div id="apreview" class="preview"></div></div>

<details class="foldbox"><summary><span>Hint LaTeX <span class="text-secondary fw-normal">（可选）</span></span></summary><div class="foldbox-body"><div class="d-flex justify-content-end mb-2"><button class="btn btn-sm btn-outline-secondary" type="button" onclick="preview('hint_latex','hpreview')">刷新预览</button></div><textarea id="hint_latex" class="latex-editor optional" name="hint_latex">{{request.form.get('hint_latex', problem.hint_latex if problem else '')}}</textarea><div class="form-check mt-3"><input class="form-check-input completion-checkbox" type="checkbox" name="hint_complete" id="hint_complete" data-content="hint_latex" {% if request.method=='POST' %}{% if request.form.get('hint_complete') %}checked{% endif %}{% elif problem and problem.hint_complete %}checked{% endif %}><label class="form-check-label fw-semibold" for="hint_complete">Hint 已填写完整</label></div><div class="small text-secondary mt-2">预览</div><div id="hpreview" class="preview"></div></div></details>

<details class="foldbox"><summary><span>Remark LaTeX <span class="text-secondary fw-normal">（可选）</span></span></summary><div class="foldbox-body"><div class="d-flex justify-content-end mb-2"><button class="btn btn-sm btn-outline-secondary" type="button" onclick="preview('remark_latex','rpreview')">刷新预览</button></div><textarea id="remark_latex" class="latex-editor optional" name="remark_latex">{{request.form.get('remark_latex', problem.remark_latex if problem else '')}}</textarea><div class="form-check mt-3"><input class="form-check-input completion-checkbox" type="checkbox" name="remark_complete" id="remark_complete" data-content="remark_latex" {% if request.method=='POST' %}{% if request.form.get('remark_complete') %}checked{% endif %}{% elif problem and problem.remark_complete %}checked{% endif %}><label class="form-check-label fw-semibold" for="remark_complete">Remark 已填写完整</label></div><div class="small text-secondary mt-2">预览</div><div id="rpreview" class="preview"></div></div></details>

<details class="foldbox"><summary><span>Outlook LaTeX <span class="text-secondary fw-normal">（可选）</span></span></summary><div class="foldbox-body"><div class="d-flex justify-content-end mb-2"><button class="btn btn-sm btn-outline-secondary" type="button" onclick="preview('outlook_latex','opreview')">刷新预览</button></div><textarea id="outlook_latex" class="latex-editor optional" name="outlook_latex">{{request.form.get('outlook_latex', problem.outlook_latex if problem else '')}}</textarea><div class="form-check mt-3"><input class="form-check-input completion-checkbox" type="checkbox" name="outlook_complete" id="outlook_complete" data-content="outlook_latex" {% if request.method=='POST' %}{% if request.form.get('outlook_complete') %}checked{% endif %}{% elif problem and problem.outlook_complete %}checked{% endif %}><label class="form-check-label fw-semibold" for="outlook_complete">Outlook 已填写完整</label></div><div class="small text-secondary mt-2">预览</div><div id="opreview" class="preview"></div></div></details>

<details class="foldbox"><summary><span>Exercise LaTeX <span class="text-secondary fw-normal">（可选）</span></span></summary><div class="foldbox-body"><div class="d-flex justify-content-end mb-2"><button class="btn btn-sm btn-outline-secondary" type="button" onclick="preview('exercise_latex','epreview')">刷新预览</button></div><textarea id="exercise_latex" class="latex-editor optional" name="exercise_latex">{{request.form.get('exercise_latex', problem.exercise_latex if problem else '')}}</textarea><div class="form-check mt-3"><input class="form-check-input completion-checkbox" type="checkbox" name="exercise_complete" id="exercise_complete" data-content="exercise_latex" {% if request.method=='POST' %}{% if request.form.get('exercise_complete') %}checked{% endif %}{% elif problem and problem.exercise_complete %}checked{% endif %}><label class="form-check-label fw-semibold" for="exercise_complete">Exercise 已填写完整</label></div><div class="small text-secondary mt-2">预览</div><div id="epreview" class="preview"></div></div></details>

<div class="cardx mb-3"><label class="form-label fw-semibold">上传图片</label><input class="form-control" type="file" name="images" multiple accept="image/*,.pdf"></div>

{% if problem %}<div class="cardx"><h2 class="h6">已上传图片</h2>{% for img in images %}<div class="d-flex gap-3 align-items-center border-top py-2">{% if not img.path.endswith('.pdf') %}<img class="imgthumb" src="{{url_for('uploaded_file',filename=img.path)}}">{% endif %}<div class="flex-grow-1"><code>\includegraphics[width=0.7\textwidth]{ {{- img.path -}} }</code><div class="small text-secondary">{{img.original_name}}</div></div><button type="submit" formnovalidate formaction="{{url_for('image_delete',image_id=img.id)}}" class="btn btn-sm btn-outline-danger">删除</button></div>{% else %}<div class="text-secondary">暂无图片。</div>{% endfor %}</div>{% endif %}
</div>

<div class="col-lg-4"><div class="cardx editor-sidebar">
<input type="hidden" id="problemBank" name="bank" value="{{bank}}">
{% set current_source=request.form.get('source_id', problem.source_id|string if problem and problem.source_id else '') %}
<label class="form-label fw-semibold">来源</label><select class="form-select mb-3" id="problemSource" name="source_id"><option value="" {% if not current_source %}selected{% endif %}>None</option>{% for x in sources if x.bank==bank %}<option value="{{x.id}}" {% if current_source==x.id|string %}selected{% endif %}>{{x.name}}</option>{% endfor %}</select>

<label class="form-label fw-semibold">来源细节</label><input class="form-control mb-3" id="sourceDetail" name="source_detail" value="{{request.form.get('source_detail', problem.source_detail if problem else '')}}" placeholder="STEP 2023 II Q5">

<label class="form-label fw-semibold">题目类型<span class="required-star">*</span></label><div class="mb-3" id="typeGroup">{% for x in types %}<div class="form-check"><input class="form-check-input" type="checkbox" name="type_ids" value="{{x.id}}" id="type{{x.id}}" {% if x.id in selected_type_ids %}checked{% endif %}><label class="form-check-label" for="type{{x.id}}">{{x.name}}</label></div>{% endfor %}</div>

<div id="highSchoolTags"><label class="form-label fw-semibold">高中 Tags<span class="required-star">*</span></label><div class="mb-3" id="tagGroup">
{% for x in tags %}<div class="border rounded p-2 mb-2 bg-white">
  <div class="form-check"><input class="form-check-input big-tag-checkbox" type="checkbox" name="tag_ids" value="{{x.id}}" id="tag{{x.id}}" {% if x.id in selected_tag_ids %}checked{% endif %}><label class="form-check-label fw-semibold" for="tag{{x.id}}">{{x.name}}{% if not x.is_visible %}（隐藏）{% endif %}</label></div>
  <div class="specific-tag-editor ms-4 mt-2" data-tag-id="{{x.id}}" {% if x.id not in selected_tag_ids %}hidden{% endif %}>
    <label class="form-label small mb-1">Specific Tag <span class="text-secondary">（可选）</span></label>
    <input class="form-control form-control-sm specific-tag-input" name="specific_tag_{{x.id}}" value="{{request.form.get('specific_tag_' ~ x.id, specific_tag_values.get(x.id, ''))}}" data-suggestion-list="specificTagList{{x.id}}" autocomplete="off" placeholder="例如 Factor Theorem">
    <div class="form-text">多个用逗号分隔。</div>
    <datalist id="specificTagList{{x.id}}">{% for st in specific_tags_by_parent.get(x.id, []) %}<option value="{{st.name}}">{% endfor %}</datalist>
  </div>
</div>{% endfor %}</div></div>

<div id="universityTags"><label class="form-label fw-semibold">University Mathematics Tags<span class="required-star">*</span></label><div class="mb-3">
<input type="hidden" name="university_tag_ids" id="universityTagValue" value="{{selected_university_tag_ids|first if selected_university_tag_ids else ''}}">
<div id="universityTagCascade"></div>
<div id="universityFourthTagChoice" class="ms-4 mt-2" hidden>
  <input class="form-control form-control-sm" id="universityLeafTag" name="university_leaf_tag" maxlength="120" value="{{university_leaf_tag_value}}" placeholder="Fourth Tag">
</div>
</div></div>

<label class="form-label fw-semibold">难度<span class="required-star">*</span></label><select class="form-select mb-3" name="difficulty" required><option value="">请选择难度</option>{% for n in [1,2,3,4,5] %}{% set current_diff=request.form.get('difficulty', problem.difficulty|string if problem and problem.difficulty else '') %}<option value="{{n}}" {% if current_diff==n|string %}selected{% endif %}>{{n}}</option>{% endfor %}</select>

<div class="border rounded p-3 mb-3 bg-light">
  <label class="form-label fw-semibold" for="score_structure">分值结构 <span class="text-secondary fw-normal">（可选）</span></label>
  <input class="form-control font-monospace" id="score_structure" name="score_structure" value="{{request.form.get('score_structure', problem.score_structure if problem else '')}}" placeholder="例如 (2,(4,1,2),6)">
  <div class="d-flex justify-content-between gap-2 mt-1"><div class="form-text mt-0">可只填外层总分；需要细分时再用嵌套括号。</div><div id="scoreTotalHint" class="small fw-semibold text-primary text-nowrap"></div></div>
</div>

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
{% block scripts %}<script src="{{ url_for('static', filename='vendor/pdfjs/pdf.min.js') }}"></script><script>
pdfjsLib.GlobalWorkerOptions.workerSrc={{url_for('static',filename='vendor/pdfjs/pdf.worker.min.js')|tojson}};
const exactPreviewUrl={{url_for('preview_pdf')|tojson}};
const previewSourcePositionUrl={{url_for('preview_source_position')|tojson}};
const previewProblemId={{problem.id if problem else 'null'}};
const previewTimers=new Map(),previewVersions=new Map();
function setPdfPreviewStatus(target,message,error=false){
  let status=target.querySelector('.pdf-preview-status');
  if(!message){status?.remove();return}
  if(!status){status=document.createElement('div');target.appendChild(status)}
  status.className='pdf-preview-status'+(error?' error':'');status.textContent=message;
}
function currentPdfPreviewPosition(target){
  const pages=[...target.querySelectorAll('.problem-pdf-page')],scrollTop=target.scrollTop;
  if(!pages.length)return{page:1,offset:scrollTop};
  let current=pages[0];
  for(const page of pages){if(page.offsetTop<=scrollTop+24)current=page;else break}
  return{page:Number(current.dataset.page)||1,offset:scrollTop-current.offsetTop};
}
function collectPdfTextRows(textContent,pageHeight){
  const rows=[];
  for(const item of textContent.items||[]){
    const value=String(item.str||'').trim();if(!value)continue;
    const x=Number(item.transform?.[4]||0),y=pageHeight-Number(item.transform?.[5]||0);
    let row=rows.find(candidate=>Math.abs(candidate.y-y)<=6);
    if(!row){row={y,items:[]};rows.push(row)}
    row.items.push({x,value});
  }
  return rows.map(row=>({y:row.y,text:row.items.sort((a,b)=>a.x-b.x).map(item=>item.value).join(' ')}));
}
async function jumpFromPdfPreview(event,editor,target,canvas){
  const token=target.dataset.previewToken;
  if(!token){setLatexCheckState?.(editor,'warning','<strong>无法定位：</strong> 请先刷新预览。');return}
  const rect=canvas.getBoundingClientRect();
  const x=(event.clientX-rect.left)/rect.width*Number(canvas.dataset.pdfWidth||0);
  const y=(event.clientY-rect.top)/rect.height*Number(canvas.dataset.pdfHeight||0);
  const rows=canvas._previewTextRows||[];
  const nearestRow=rows.reduce((best,row)=>!best||Math.abs(row.y-y)<Math.abs(best.y-y)?row:best,null);
  const clickedText=nearestRow&&Math.abs(nearestRow.y-y)<=14?nearestRow.text:'';
  setLatexCheckState?.(editor,'checking','<span>正在定位预览中的源码…</span>');
  try{
    const response=await fetch(previewSourcePositionUrl,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token,page:Number(canvas.dataset.page)||1,x,y,text:clickedText})});
    const data=await response.json();
    if(!response.ok||!data.ok)throw new Error(data.message||'无法定位源码。');
    const details=editor.closest('details');if(details)details.open=true;
    jumpToLatexLine(editor,Number(data.line));
    setLatexCheckState?.(editor,'ok','<strong>✓ 已从预览定位到第 '+Number(data.line)+' 行</strong>');
  }catch(error){
    setLatexCheckState?.(editor,'warning','<strong>预览定位失败：</strong> '+escapeLatexCheckHtml(error&&error.message?error.message:error));
  }
}
async function preview(src,target){
  const el=document.getElementById(src),t=document.getElementById(target);if(!el||!t)return;
  const version=(previewVersions.get(target)||0)+1;previewVersions.set(target,version);
  const latex=el.value||'';
  if(!latex.trim()){
    t.classList.remove('pdf-preview');
    t.innerHTML='<span class="text-secondary">没有可预览的内容。</span>';
    setLatexCheckState?.(el,'idle','<span class="latex-check-muted">LaTeX：空白内容，无需检查</span>');
    return;
  }
  t.classList.add('pdf-preview');setPdfPreviewStatus(t,'正在生成精确 PDF 预览…');
  setLatexCheckState?.(el,'checking','<span>LaTeX：正在生成精确预览…</span>');
  const fd=new FormData();fd.append('latex',latex);fd.append('field',src);if(previewProblemId)fd.append('problem_id',String(previewProblemId));
  try{
    const response=await fetch(exactPreviewUrl,{method:'POST',body:fd});
    if(previewVersions.get(target)!==version)return;
    if(!response.ok){
      let message='XeLaTeX 编译失败。';try{const data=await response.json();message=data.message||message}catch(_error){}
      setPdfPreviewStatus(t,'当前内容暂时无法编译；已保留上一次成功预览。\n'+message,true);
      setLatexCheckState?.(el,'error','<strong>✗ LaTeX 有错误</strong><div class="latex-check-message">'+escapeLatexCheckHtml(message)+'</div>');
      return;
    }
    const previewToken=response.headers.get('X-MathBank-Preview-Token')||'';
    const data=new Uint8Array(await response.arrayBuffer());if(previewVersions.get(target)!==version)return;
    const pdf=await pdfjsLib.getDocument({data}).promise;if(previewVersions.get(target)!==version){pdf.destroy();return}
    const pages=document.createElement('div');pages.className='problem-pdf-pages';
    const availableWidth=Math.max(280,t.clientWidth-24),pixelRatio=Math.min(devicePixelRatio||1,2);
    for(let pageNo=1;pageNo<=pdf.numPages;pageNo++){
      const page=await pdf.getPage(pageNo),baseViewport=page.getViewport({scale:1});
      const cssScale=availableWidth/baseViewport.width,renderViewport=page.getViewport({scale:cssScale*pixelRatio});
      const canvas=document.createElement('canvas');canvas.className='problem-pdf-page';canvas.dataset.page=String(pageNo);
      canvas.dataset.pdfWidth=String(baseViewport.width);canvas.dataset.pdfHeight=String(baseViewport.height);
      canvas.title='双击文字或公式可跳到对应的 LaTeX 源码';
      canvas.width=Math.ceil(renderViewport.width);canvas.height=Math.ceil(renderViewport.height);
      canvas.style.width=Math.round(renderViewport.width/pixelRatio)+'px';canvas.style.height=Math.round(renderViewport.height/pixelRatio)+'px';
      await page.render({canvasContext:canvas.getContext('2d'),viewport:renderViewport}).promise;
      if(previewVersions.get(target)!==version){pdf.destroy();return}
      canvas._previewTextRows=collectPdfTextRows(await page.getTextContent(),baseViewport.height);
      canvas.addEventListener('dblclick',event=>jumpFromPdfPreview(event,el,t,canvas));
      pages.appendChild(canvas);
    }
    const pageCount=pdf.numPages;pdf.destroy();
    const savedPosition=currentPdfPreviewPosition(t);
    t.querySelector('.pdf-preview-frame')?.remove();t.querySelector('.problem-pdf-pages')?.remove();t.insertBefore(pages,t.firstChild);
    t.dataset.previewToken=previewToken;
    const targetPage=pages.querySelector(`[data-page="${Math.min(savedPosition.page,pageCount)}"]`)||pages.firstElementChild;
    requestAnimationFrame(()=>{t.scrollTop=Math.max(0,targetPage.offsetTop+savedPosition.offset)});
    setPdfPreviewStatus(t,'');
    setLatexCheckState?.(el,'ok','<strong>✓ XeLaTeX 精确预览已生成</strong>');
  }catch(error){
    if(previewVersions.get(target)!==version)return;
    const message=error&&error.message?error.message:String(error);
    setPdfPreviewStatus(t,'预览请求失败；已保留上一次成功预览。\n'+message,true);
    setLatexCheckState?.(el,'warning','<strong>预览请求失败：</strong> '+escapeLatexCheckHtml(message));
  }
}
const previewPairs=[['question_latex','qpreview'],['answer_latex','apreview'],['hint_latex','hpreview'],['remark_latex','rpreview'],['outlook_latex','opreview'],['exercise_latex','epreview']];
const scoreInput=document.getElementById('score_structure'),scoreHint=document.getElementById('scoreTotalHint');
function updateScoreHint(){const values=(scoreInput.value.match(/\d+/g)||[]).map(Number);scoreHint.textContent=values.length?'合计 '+values.reduce((a,b)=>a+b,0)+' 分':''}
scoreInput.addEventListener('input',updateScoreHint);updateScoreHint();

const latexFieldNames = {
  question_latex: '题目',
  answer_latex: '答案',
  hint_latex: 'Hint',
  remark_latex: 'Remark',
  outlook_latex: 'Outlook',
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
  editor.focus({preventScroll: true});
  editor.setSelectionRange(start, end);
  const lineHeight = parseFloat(getComputedStyle(editor).lineHeight) || 22;
  if(typeof latexCaretPoint==='function'){
    const point=latexCaretPoint(editor,start),rect=editor.getBoundingClientRect();
    const desiredTop=rect.top+(editor.clientHeight-lineHeight)/2;
    editor.scrollTop=Math.max(0,editor.scrollTop+point.top-lineHeight-desiredTop);
  }else{
    const visibleHeight=Math.max(lineHeight,editor.clientHeight-lineHeight);
    editor.scrollTop=Math.max(0,(lineNo-1)*lineHeight-visibleHeight/2);
  }
  editor.scrollIntoView({behavior: 'smooth', block: 'center'});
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
  });
})();


function schedulePreview(src,target){
  const old=previewTimers.get(target);if(old)clearTimeout(old);
  previewVersions.set(target,(previewVersions.get(target)||0)+1);
  previewTimers.set(target,setTimeout(()=>preview(src,target),850));
}
previewPairs.forEach(([src,target])=>{
  const editor=document.getElementById(src);if(editor)editor.addEventListener('input',()=>schedulePreview(src,target));
});
document.querySelectorAll('details.foldbox').forEach(details=>details.addEventListener('toggle',()=>{
  if(!details.open)return;const editor=details.querySelector('textarea.latex-editor');
  const pair=previewPairs.find(([src])=>editor&&src===editor.id);if(pair&&!document.getElementById(pair[1]).querySelector('.problem-pdf-pages'))preview(pair[0],pair[1]);
}));
window.addEventListener('load',async()=>{
  for(const [src,target] of previewPairs.slice(0,2))await preview(src,target);
});

function updateSpecificTagEditors(){
  document.querySelectorAll('.big-tag-checkbox').forEach(cb=>{
    const editor=document.querySelector(`.specific-tag-editor[data-tag-id="${cb.value}"]`);
    if(editor)editor.hidden=!cb.checked;
  });
}
document.querySelectorAll('.big-tag-checkbox').forEach(cb=>cb.addEventListener('change',updateSpecificTagEditors));
updateSpecificTagEditors();

const problemSourceOptions=[{% for x in sources %}{id:{{x.id}},name:{{x.name|tojson}},bank:{{x.bank|tojson}}},{% endfor %}];
function rebuildProblemSources(bank){
  const source=document.getElementById('problemSource');
  if(!source)return;
  const current=source.value;
  source.innerHTML='';
  const none=document.createElement('option');none.value='';none.textContent='None';source.appendChild(none);
  problemSourceOptions.filter(item=>item.bank===bank).forEach(item=>{
    const option=document.createElement('option');option.value=String(item.id);option.textContent=item.name;source.appendChild(option);
  });
  if([...source.options].some(option=>option.value===current))source.value=current;
}
function updateBankTagPanels(){
  const bank=document.getElementById('problemBank')?.value;
  const high=document.getElementById('highSchoolTags'),university=document.getElementById('universityTags');
  if(high)high.hidden=bank==='university';
  if(university)university.hidden=bank!=='university';
  rebuildProblemSources(bank);
}
document.getElementById('problemBank')?.addEventListener('change',updateBankTagPanels);
updateBankTagPanels();

const universityTagData={{university_tags|tojson}};
const universityTagById=new Map(universityTagData.map(tag=>[Number(tag.id),tag]));
const universityTagValue=document.getElementById('universityTagValue');
const universityTagCascade=document.getElementById('universityTagCascade');
const universityFourthTagChoice=document.getElementById('universityFourthTagChoice');
const universityLeafTag=document.getElementById('universityLeafTag');
function universityPathTo(tagId){const path=[];let current=universityTagById.get(Number(tagId));while(current){path.unshift(Number(current.id));current=current.parent_id?universityTagById.get(Number(current.parent_id)):null}return path}
let universityTagPath=universityTagValue?.value?universityPathTo(Number(universityTagValue.value)):[];
function renderUniversityTagCascade(){
  if(!universityTagCascade||!universityTagValue)return;
  universityFourthTagChoice?.remove();
  universityTagCascade.innerHTML='';
  function renderLevel(parentId,level,host){
    const options=universityTagData.filter(tag=>(tag.parent_id===null?null:Number(tag.parent_id))===parentId);
    const selected=Number(universityTagPath[level-1]||0);
    options.forEach(tag=>{
      const row=document.createElement('div');row.className=level===1?'border rounded p-2 mb-2 bg-white':'py-1';
      const checkWrap=document.createElement('div'),input=document.createElement('input'),label=document.createElement('label');
      checkWrap.className='form-check';input.className='form-check-input';input.type='checkbox';input.id=`universityTagChoice${tag.id}`;input.checked=Number(tag.id)===selected;
      label.className='form-check-label'+(level===1?' fw-semibold':'');label.htmlFor=input.id;label.textContent=tag.name;
      input.addEventListener('change',()=>{const previous=universityTagPath[universityTagPath.length-1]||0;universityTagPath=universityTagPath.slice(0,level-1);if(input.checked)universityTagPath.push(Number(tag.id));if(previous!==Number(tag.id)&&universityLeafTag)universityLeafTag.value='';renderUniversityTagCascade()});
      checkWrap.append(input,label);row.appendChild(checkWrap);
      if(level===3&&input.checked&&universityFourthTagChoice)row.appendChild(universityFourthTagChoice);
      if(input.checked){const children=document.createElement('div');children.className='ms-4 mt-1';renderLevel(Number(tag.id),level+1,children);if(children.childElementCount)row.appendChild(children)}
      host.appendChild(row);
    });
  }
  renderLevel(null,1,universityTagCascade);
  const current=universityTagPath[universityTagPath.length-1]||'';universityTagValue.value=String(current);
  const canAddFourth=universityTagPath.length===3;
  if(universityFourthTagChoice)universityFourthTagChoice.hidden=!canAddFourth;
  if(!canAddFourth&&universityLeafTag)universityLeafTag.value='';
  if(universityLeafTag)universityLeafTag.disabled=!canAddFourth;
}
renderUniversityTagCascade();

function specificTagTokenAt(value,cursor){
  const isDelimiter=char=>char===','||char===';'||char==='，'||char==='；'||char==='\n';
  let segmentStart=Math.max(0,Math.min(cursor,value.length));
  let segmentEnd=segmentStart;
  while(segmentStart>0&&!isDelimiter(value[segmentStart-1]))segmentStart--;
  while(segmentEnd<value.length&&!isDelimiter(value[segmentEnd]))segmentEnd++;
  let start=segmentStart,end=segmentEnd;
  while(start<end&&/\s/.test(value[start]))start++;
  while(end>start&&/\s/.test(value[end-1]))end--;
  return {start,end,query:value.slice(start,end)};
}
function attachSpecificTagAutocomplete(input){
  const source=document.getElementById(input.dataset.suggestionList||'');
  const allOptions=source?[...source.options].map(option=>option.value).filter(Boolean):[];
  if(!allOptions.length)return;
  let popup=null,matches=[],active=0,range=null,choosingCompletion=false;
  function close(){popup?.remove();popup=null;matches=[];range=null;input.removeAttribute('aria-activedescendant')}
  function paint(){
    if(!popup)return;
    [...popup.children].forEach((node,index)=>node.classList.toggle('active',index===active));
    popup.children[active]?.scrollIntoView({block:'nearest'});
  }
  function choose(index){
    if(!matches[index]||!range)return;
    const picked=matches[index];
    input.setRangeText(picked,range.start,range.end,'end');
    const cursor=range.start+picked.length;
    input.setSelectionRange(cursor,cursor);
    choosingCompletion=true;
    close();input.focus();
    input.dispatchEvent(new Event('change',{bubbles:true}));
    choosingCompletion=false;close();
  }
  function position(){
    if(!popup)return;
    const rect=input.getBoundingClientRect();
    popup.style.width=Math.max(220,rect.width)+'px';
    popup.style.left=Math.max(8,Math.min(rect.left,innerWidth-popup.offsetWidth-8))+'px';
    popup.style.top=Math.max(8,Math.min(rect.bottom+4,innerHeight-popup.offsetHeight-8))+'px';
  }
  function update(){
    close();
    if(choosingCompletion)return;
    if(input.closest('.specific-tag-editor')?.hidden)return;
    range=specificTagTokenAt(input.value,input.selectionStart??input.value.length);
    const query=range.query.trim().toLocaleLowerCase();
    const elsewhere=(input.value.slice(0,range.start)+','+input.value.slice(range.end))
      .split(/[,;，；\n]+/).map(value=>value.trim().toLocaleLowerCase()).filter(Boolean);
    const alreadyChosen=new Set(elsewhere);
    matches=allOptions.filter(value=>{
      const normal=value.toLocaleLowerCase();
      return !alreadyChosen.has(normal)&&(!query||normal.includes(query));
    }).sort((a,b)=>{
      const aStarts=a.toLocaleLowerCase().startsWith(query)?0:1;
      const bStarts=b.toLocaleLowerCase().startsWith(query)?0:1;
      return aStarts-bStarts||a.localeCompare(b,'zh-CN');
    }).slice(0,12);
    if(!matches.length){range=null;return}
    active=0;
    popup=document.createElement('div');
    popup.className='latex-autocomplete';
    popup.setAttribute('role','listbox');
    matches.forEach((value,index)=>{
      const button=document.createElement('button');
      button.type='button';button.className='latex-autocomplete-item';button.setAttribute('role','option');
      const label=document.createElement('span');label.className='latex-autocomplete-command';label.textContent=value;
      button.appendChild(label);
      button.addEventListener('mousedown',event=>{event.preventDefault();choose(index)});
      popup.appendChild(button);
    });
    document.body.appendChild(popup);position();paint();
  }
  input.addEventListener('input',update);
  input.addEventListener('focus',update);
  input.addEventListener('click',update);
  input.addEventListener('blur',()=>setTimeout(close,120));
  input.addEventListener('keydown',event=>{
    if(!popup)return;
    if(event.key==='ArrowDown'){event.preventDefault();active=(active+1)%matches.length;paint();return}
    if(event.key==='ArrowUp'){event.preventDefault();active=(active-1+matches.length)%matches.length;paint();return}
    if(event.key==='Enter'){event.preventDefault();choose(active);return}
    if(event.key==='Escape'){event.preventDefault();close()}
  });
  input.addEventListener('scroll',close);
  window.addEventListener('resize',position);
}
document.querySelectorAll('.specific-tag-input').forEach(attachSpecificTagAutocomplete);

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
  const hasUniversityTag=Boolean(document.getElementById('universityTagValue')?.value);
  const bank=document.getElementById('problemBank')?.value||'high_school';
  if(!hasType){e.preventDefault();alert('题目类型为必填，请至少选择一个类型。');return;}
  if(bank==='high_school'&&!hasTag){e.preventDefault();alert('Tag 为必填，请至少选择一个 Tag。');return;}
  if(bank==='university'&&!hasUniversityTag){e.preventDefault();alert('Choose a University Mathematics Tag.');return;}
  if(document.getElementById('answer_complete').checked&&!document.getElementById('answer_latex').value.trim()){
    e.preventDefault();alert('已勾选“答案已填写完整”，但答案内容为空。');return;
  }
  for(const checkbox of document.querySelectorAll('.completion-checkbox')){
    const content=document.getElementById(checkbox.dataset.content);
    if(checkbox.checked&&!content?.value.trim()){
      e.preventDefault();alert(`已勾选“${checkbox.labels?.[0]?.textContent||'已填写完整'}”，但内容为空。`);return;
    }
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
  <h1 class="h3 mb-0">随机组卷</h1>
  <a class="btn btn-outline-secondary" href="{{url_for('selection')}}">查看当前已选题目</a>
</div>
<form method="post" id="randomPaperForm">
<div class="cardx mb-4">
  <div class="d-flex justify-content-between align-items-start gap-3 mb-3">
    <h2 class="h5 mb-0">可选筛选条件</h2>
    <button class="btn btn-sm btn-outline-secondary" type="button" id="clearRandomFilters">清空筛选</button>
  </div>
  <div class="mb-3"><label class="form-label fw-semibold" for="randomBank">题库范围</label><select class="form-select" id="randomBank" name="bank" style="max-width:280px"><option value="all" {% if selected_bank=='all' %}selected{% endif %}>全部题库</option><option value="high_school" {% if selected_bank=='high_school' %}selected{% endif %}>高中题库</option><option value="university" {% if selected_bank=='university' %}selected{% endif %}>大学题库</option></select><div class="form-text">选择“全部题库”时，可以同时抽取高中和大学题目。</div></div>
  <div class="row g-3">
    <div class="col-lg-4">
      <label class="form-label fw-semibold">来源 <span class="text-secondary fw-normal">（可多选）</span></label>
      <div class="border rounded p-2 random-filter-box" style="max-height:240px;overflow:auto">
        {% for x in sources %}<div class="form-check random-source-row" data-bank="{{x.bank}}"><input class="form-check-input random-source" type="checkbox" name="source_ids" value="{{x.id}}" id="randomSource{{x.id}}" {% if x.id|string in selected_sources %}checked{% endif %}><label class="form-check-label" for="randomSource{{x.id}}"><span class="badge text-bg-light border me-1">{{'大学' if x.bank=='university' else '高中'}}</span>{{x.name}}</label></div>{% else %}<div class="text-secondary small">还没有来源。</div>{% endfor %}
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
    <div class="col-12">
      <label class="form-label fw-semibold">University Mathematics Tags <span class="text-secondary fw-normal">（可多选，父级包含其全部子级）</span></label>
      <div class="border rounded p-2 random-filter-box" style="max-height:280px;overflow:auto">
        {% for x in university_tags %}<div class="form-check" style="margin-left:{{(x.depth-1)*18}}px"><input class="form-check-input random-university-tag" type="checkbox" name="university_tag_ids" value="{{x.id}}" id="randomUniversityTag{{x.id}}" {% if x.id|string in selected_university_tags %}checked{% endif %}><label class="form-check-label" for="randomUniversityTag{{x.id}}">{{x.name}} <span class="text-secondary small">L{{x.level}}</span></label></div>{% endfor %}
      </div>
    </div>
  </div>
  <div class="form-text mt-2">同一栏内多选按“任意一个”匹配；不同栏之间按“同时满足”匹配。例如来源选 TMUA、STEP，表示两者任一来源均可。</div>
</div>

<div class="cardx mb-4">
  <div class="d-flex justify-content-between align-items-end gap-3 mb-3"><h2 class="h5 mb-0">题型 × 难度题数</h2><button class="btn btn-sm btn-outline-secondary" type="button" id="clearRandomCounts">全部清零</button></div>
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
function syncRandomBankTags(){const bank=document.getElementById('randomBank').value,high=[...document.querySelectorAll('.random-tag,.random-specific')],university=[...document.querySelectorAll('.random-university-tag')];high.forEach(cb=>{cb.disabled=bank==='university';if(cb.disabled)cb.checked=false});university.forEach(cb=>{cb.disabled=bank==='high_school';if(cb.disabled)cb.checked=false});document.querySelectorAll('.random-source-row').forEach(row=>{const visible=bank==='all'||row.dataset.bank===bank;row.hidden=!visible;const cb=row.querySelector('.random-source');cb.disabled=!visible;if(!visible)cb.checked=false});refreshRandomSpecificTags()}
document.getElementById('randomBank').addEventListener('change',syncRandomBankTags);syncRandomBankTags();
const clearFilters=document.getElementById('clearRandomFilters');
if(clearFilters)clearFilters.addEventListener('click',()=>{
  document.querySelectorAll('.random-source,.random-tag,.random-specific,.random-university-tag').forEach(cb=>cb.checked=false);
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

LESSONS = r'''{% extends "base.html" %}{% block title %}教案 / 读书笔记 · MathBank{% endblock %}{% block content %}
<div class="d-flex justify-content-between align-items-start gap-3 mb-4">
  <div><h1 class="h3 mb-1">教案 / 读书笔记</h1><div class="text-secondary">导入书籍 PDF 后，同一份文档即可作为读书笔记使用。</div></div>
  <form method="post" action="{{url_for('lesson_new')}}"><button class="btn btn-success">＋ 新建文档</button></form>
</div>
<div class="row g-3">
{% for lesson in lessons %}<div class="col-md-6 col-xl-4"><article class="cardx h-100 d-flex flex-column">
  <h2 class="h5 mb-2"><a class="text-decoration-none" href="{{url_for('lesson_edit',lesson_id=lesson.id)}}">{{lesson.title}}</a>{% if lesson.book_count %} <span class="badge text-bg-primary">{{lesson.book_count}} 份 PDF</span>{% endif %}</h2>
  <div class="small text-secondary mb-3">最后保存：{{lesson.updated_at.replace('T',' ')}}</div>
  <div class="raw flex-grow-1 mb-3">{{lesson.content_latex|truncate(180)}}</div>
  <div class="d-flex gap-2"><a class="btn btn-sm btn-success flex-grow-1" href="{{url_for('lesson_edit',lesson_id=lesson.id)}}">继续编写</a><form method="post" action="{{url_for('lesson_delete',lesson_id=lesson.id)}}" onsubmit="return confirm('确定删除这份教案吗？')"><button class="btn btn-sm btn-outline-danger">删除</button></form></div>
</article></div>{% else %}<div class="col-12"><div class="alert alert-light border py-5 text-center"><div class="h5 mb-0">还没有教案</div></div></div>{% endfor %}
</div>{% endblock %}'''

LESSON_EDITOR = r'''{% extends "base.html" %}{% block title %}{{lesson.title}} · 教案{% endblock %}{% block content %}
</main><main class="container-fluid lesson-shell pb-4">
<div class="d-flex flex-wrap justify-content-between align-items-center gap-3 mb-3">
  <div class="d-flex align-items-center gap-3 flex-grow-1"><a class="btn btn-sm btn-outline-secondary" href="{{url_for('lessons')}}">← 文档列表</a><input class="form-control form-control-lg fw-semibold" id="lessonTitle" value="{{lesson.title}}" style="max-width:520px" aria-label="文档标题"><span class="small text-secondary text-nowrap"><span id="saveDot" class="save-dot"></span> <span id="saveStatus">已保存</span></span></div>
  <div class="d-flex flex-wrap gap-2"><select class="form-select" id="inputFormat" style="width:130px" aria-label="输入格式"><option value="latex" {% if lesson.content_format != 'markdown' %}selected{% endif %}>LaTeX</option><option value="markdown" {% if lesson.content_format == 'markdown' %}selected{% endif %}>Markdown</option></select><select class="form-select" id="lessonMode" style="width:160px"><option value="student">学生版（答案留空）</option><option value="teacher">教师版（红色答案）</option></select><button class="btn btn-outline-dark" id="checkLatex" type="button">检查 LaTeX</button><div class="lesson-export-controls"><select class="form-select" id="lessonExportType" aria-label="导出格式"><option value="pdf">PDF</option><option value="tex">LaTeX</option>{% if lesson.book_path %}<option value="bundle">资料包</option>{% endif %}</select><button class="btn btn-primary text-nowrap" id="lessonExport" type="button">导出</button></div></div>
</div>
<details class="cardx py-2 px-3 mb-3">
  <summary class="fw-semibold" style="cursor:pointer">文档名称</summary>
  <div class="d-flex gap-2 mt-3 mb-2"><button class="btn btn-sm btn-outline-secondary document-name-preset" type="button" data-preset="zh">中文</button><button class="btn btn-sm btn-outline-secondary document-name-preset" type="button" data-preset="en">English</button></div>
  <div class="row g-2">
    <div class="col-sm-6"><label class="form-label small mb-1" for="lessonContentsName">目录标题</label><input class="form-control form-control-sm lesson-name-input" id="lessonContentsName" name="contents_name" value="{{lesson.contents_name}}" maxlength="100"></div>
    <div class="col-sm-6"><label class="form-label small mb-1" for="lessonReferencesName">参考文献标题</label><input class="form-control form-control-sm lesson-name-input" id="lessonReferencesName" name="references_name" value="{{lesson.references_name}}" maxlength="100"></div>
  </div>
</details>
<div id="checkResult" class="alert py-2 small d-none"></div>
<div class="lesson-workspace" id="lessonWorkspace">
  <section class="lesson-workspace-pane"><div class="cardx p-0 overflow-hidden lesson-pane d-flex flex-column">
    <div class="lesson-toolbar lesson-toolbar-compact" id="latexToolbar">
      <button class="btn btn-sm btn-light border tool" data-tool="section">章节</button>
      <button class="btn btn-sm btn-light border tool" data-tool="subsection">小节</button>
      <button class="btn btn-sm btn-light border tool" data-tool="bold">粗体</button>
      <button class="btn btn-sm btn-outline-danger tool" data-tool="answer">答案</button>
      <button class="btn btn-sm btn-light border tool" data-tool="inlineMath">行内公式</button>
      <button class="btn btn-sm btn-light border tool" data-tool="displayMath">公式块</button>
      <select class="form-select form-select-sm lesson-toolbar-select" id="lessonExtraTool" aria-label="更多插入工具">
        <option value="">更多工具…</option>
        <optgroup label="定理环境">{% for statement in lesson_statement_environments %}<option value="statement-{{statement.name}}">{{statement.label}}</option>{% endfor %}</optgroup>
        <optgroup label="格式"><option value="italic">斜体</option><option value="underline">下划线</option><option value="answerlines">答题横线（行数）</option><option value="align">Align</option><option value="enumerate">编号列表</option><option value="itemize">项目列表</option></optgroup>
        <optgroup label="文档"><option value="statementref">引用定理 / 命题</option><option value="figure">图片</option><option value="table">表格</option><option value="contents">目录</option><option value="newpage">新页</option></optgroup>
      </select>
      <button class="btn btn-sm btn-outline-primary text-nowrap" id="insertExtraTool" type="button">插入</button>
    </div>
    <textarea id="lessonEditor" class="lesson-editor flex-grow-1" spellcheck="false">{{lesson.content_latex}}</textarea>
  </div></section>
  <div class="lesson-resizer" data-divider="0" role="separator" aria-orientation="vertical" aria-label="调整代码与预览宽度" tabindex="0" title="左右拖动；双击恢复等宽"></div>
  <section class="lesson-workspace-pane"><div class="cardx p-0 overflow-hidden lesson-pane lesson-preview-pane">
    <div class="lesson-preview-toolbar px-3 py-2 bg-light border-bottom d-flex flex-wrap align-items-center justify-content-between gap-2"><strong>笔记预览</strong><div class="d-flex align-items-center gap-2"><div class="input-group input-group-sm flex-nowrap" id="lessonZoomControls" style="width:auto"><button class="btn btn-outline-secondary" id="lessonPreviewZoomOut" type="button" aria-label="缩小笔记预览">−</button><input class="form-control text-center pdf-zoom-input" id="lessonPreviewZoom" type="number" min="10" max="500" step="any" value="100" aria-label="笔记预览缩放百分比"><span class="input-group-text">%</span><button class="btn btn-outline-secondary" id="lessonPreviewZoomIn" type="button" aria-label="放大笔记预览">＋</button></div><span class="small text-secondary text-nowrap" id="lessonPreviewFormat"><span id="lessonPreviewPage">第 1 页</span> · XeLaTeX</span></div></div>
    <div class="lesson-preview-viewport">
      <div class="lesson-scroll"><article id="lessonPreview" class="lesson-preview pdf-preview"></article></div>
      <div id="lessonPreviewStatus" class="pdf-preview-status lesson-preview-status" role="status" aria-live="polite" aria-atomic="true">正在生成精确 PDF 预览…</div>
    </div>
  </div></section>
  <div class="lesson-resizer" data-divider="1" role="separator" aria-orientation="vertical" aria-label="调整预览与书本宽度" tabindex="0" title="左右拖动；双击恢复等宽"></div>
  <aside class="lesson-workspace-pane"><div class="cardx p-0 overflow-hidden lesson-pane d-flex flex-column">
    <div class="lesson-side-tabs"><button class="btn btn-sm btn-dark side-tab" type="button" data-view="book">书籍 PDF</button><button class="btn btn-sm btn-light border side-tab" type="button" data-view="bank">题库 <span class="badge text-bg-light border" id="bankCount">0</span></button></div>
    <div id="bookView" class="lesson-side-view d-flex flex-column">
      {% if lesson.book_path %}
      <div class="p-2 border-bottom bg-white">
        <div class="d-flex align-items-center justify-content-between gap-2 mb-2"><select id="lessonBookSelect" class="form-select form-select-sm" aria-label="选择阅读的 PDF">{% for book in books %}<option value="{{url_for('lesson_edit',lesson_id=lesson.id,book_id=book.id)}}" {% if book.id==lesson.book_id %}selected{% endif %}>{{loop.index}}. {{book.book_original_name}}</option>{% endfor %}</select><form method="post" action="{{url_for('lesson_book_delete',lesson_id=lesson.id)}}" class="book-document-form" data-confirm="移除当前选中的 PDF 吗？其他文件和笔记会保留。"><input type="hidden" name="book_id" value="{{lesson.book_id}}"><button class="btn btn-sm btn-outline-danger text-nowrap">移除当前</button></form></div>
        <form method="post" action="{{url_for('lesson_book_upload',lesson_id=lesson.id)}}" enctype="multipart/form-data" class="d-flex gap-2 book-document-form"><input class="form-control form-control-sm" type="file" name="book_pdf" accept="application/pdf,.pdf" multiple required aria-label="选择一个或多个 PDF"><button class="btn btn-sm btn-outline-primary text-nowrap">添加 PDF</button></form>
        <div class="form-text">可一次选择多份 PDF，合计不超过 100 MB。每份文件独立记住页码。</div>
      </div>
      <div class="book-stage" id="bookStage"><canvas id="bookCanvas"></canvas></div>
      <div class="book-toolbar d-flex align-items-center justify-content-center gap-2 flex-wrap"><button class="btn btn-sm btn-outline-secondary" id="bookPrev" type="button">←</button><label class="small mb-0">第 <input class="form-control form-control-sm d-inline-block text-center" id="bookPage" type="number" min="1" value="{{lesson.book_page}}" style="width:72px"> / <span id="bookPageCount">…</span> 页</label><button class="btn btn-sm btn-outline-secondary" id="bookNext" type="button">→</button><div class="input-group input-group-sm flex-nowrap" style="width:auto"><button class="btn btn-outline-secondary" id="bookZoomOut" type="button" aria-label="缩小书籍 PDF">−</button><input class="form-control text-center pdf-zoom-input" id="bookZoom" type="number" min="10" max="500" step="any" value="100" aria-label="书籍 PDF 缩放百分比"><span class="input-group-text">%</span><button class="btn btn-outline-secondary" id="bookZoomIn" type="button" aria-label="放大书籍 PDF">＋</button></div></div>
      {% else %}
      <div class="book-empty text-center"><h2 class="h5">导入书籍或资料</h2><p class="text-secondary small">可一次选择多份 PDF，合计不超过 100 MB。导入后可切换阅读，每份文件独立记住页码。</p><form method="post" action="{{url_for('lesson_book_upload',lesson_id=lesson.id)}}" enctype="multipart/form-data" class="book-document-form"><input class="form-control mb-2" type="file" name="book_pdf" accept="application/pdf,.pdf" multiple required aria-label="选择一个或多个 PDF"><button class="btn btn-primary w-100">导入 PDF</button></form></div>
      {% endif %}
    </div>
    <div id="bankView" class="lesson-side-view d-none flex-column">
      <div class="p-3 border-bottom"><input id="bankQuery" class="form-control mb-2" placeholder="搜索标题、来源或题目内容"><select id="bankScope" class="form-select form-select-sm mb-2"><option value="all">全部题库</option><option value="high_school">高中题库</option><option value="university">大学题库</option></select>
        <div class="row g-2"><div class="col-6"><select id="bankSource" class="form-select form-select-sm"><option value="">全部来源</option><option value="none">None</option>{% for x in sources %}<option value="{{x.id}}" data-bank="{{x.bank}}">{{'大学 · ' if x.bank=='university' else '高中 · '}}{{x.name}}</option>{% endfor %}</select></div><div class="col-6"><select id="bankType" class="form-select form-select-sm"><option value="">全部题型</option>{% for x in types %}<option value="{{x.id}}">{{x.name}}</option>{% endfor %}</select></div><div class="col-6"><select id="bankTag" class="form-select form-select-sm"><option value="">全部高中 Tag</option>{% for x in tags %}<option value="{{x.id}}">{{x.name}}</option>{% endfor %}</select></div><div class="col-6"><select id="bankDifficulty" class="form-select form-select-sm"><option value="">全部难度</option>{% for n in [1,2,3,4,5] %}<option value="{{n}}">难度 {{n}}</option>{% endfor %}</select></div><div class="col-12"><select id="bankUniversityTag" class="form-select form-select-sm"><option value="">All University Tags</option>{% for x in university_tags %}<option value="{{x.id}}">{{'— ' * (x.depth-1)}}{{x.path}}</option>{% endfor %}</select></div></div>
        <div class="mt-2"><label class="small text-secondary">插入内容</label><select id="insertMode" class="form-select form-select-sm"><option value="question">仅题目</option><option value="answer">题目 + 答案</option><option value="full">完整材料（Hint / Remark 等）</option></select></div>
      </div>
      <div id="bankResults" class="lesson-scroll p-2 d-grid gap-2"><div class="text-secondary small p-3">正在读取题库…</div></div>
    </div>
  </div></aside>
</div>
{% endblock %}{% block scripts %}<script src="{{ url_for('static', filename='vendor/pdfjs/pdf.min.js') }}"></script><script>
pdfjsLib.GlobalWorkerOptions.workerSrc={{url_for('static',filename='vendor/pdfjs/pdf.worker.min.js')|tojson}};
const editor=document.getElementById('lessonEditor'), titleInput=document.getElementById('lessonTitle');
const preview=document.getElementById('lessonPreview'), saveDot=document.getElementById('saveDot'), saveStatus=document.getElementById('saveStatus');
const lessonPreviewPageLabel=document.getElementById('lessonPreviewPage');
const lessonPreviewScroll=preview.closest('.lesson-scroll');lessonPreviewScroll.style.overflowAnchor='none';
const lessonPreviewStatus=document.getElementById('lessonPreviewStatus');
const lessonPreviewZoom=document.getElementById('lessonPreviewZoom');
const lessonNameInputs=[...document.querySelectorAll('.lesson-name-input')];
let saveTimer=null, previewTimer=null, bankTimer=null, saveVersion=0,previewVersion=0;
let markdownRenderActive=false,markdownRenderPending=false,markdownBlocks=[],markdownNoteSpace=null;
let lessonPreviewRequestActive=false,lessonPreviewRequestPending=false;
let lessonMathQueue=Promise.resolve();
function queueLessonMath(work){
  const task=lessonMathQueue.catch(()=>{}).then(async()=>{
    if(window.MathJax?.startup?.promise)await window.MathJax.startup.promise;
    return work(window.MathJax);
  });
  lessonMathQueue=task.catch(()=>{});
  return task;
}
function normalisePdfZoom(input){const value=Number(input?.value);const percent=Math.max(10,Math.min(500,Number.isFinite(value)&&value>0?value:100));if(input)input.value=String(Math.round(percent*10)/10);return percent/100}
function adjustPdfZoom(input,delta){if(!input)return;input.value=String(Math.max(10,Math.min(500,(Number(input.value)||100)+delta)));input.dispatchEvent(new Event('change',{bubbles:true}))}
const bookView=document.getElementById('bookView'),bankView=document.getElementById('bankView');
const lessonWorkspace=document.getElementById('lessonWorkspace'),lessonPaneKey='mathbank.lesson-pane-ratios.v1';
function lessonPaneRatios(){try{const value=JSON.parse(localStorage.getItem(lessonPaneKey));if(Array.isArray(value)&&value.length===3&&value.every(x=>Number.isFinite(x)&&x>0))return value}catch(_error){}return[1,1,1]}
function applyLessonPaneRatios(ratios){const total=ratios.reduce((sum,value)=>sum+value,0)||3;lessonWorkspace.style.gridTemplateColumns=`${ratios[0]/total}fr 10px ${ratios[1]/total}fr 10px ${ratios[2]/total}fr`}
function saveLessonPaneRatios(widths){const total=widths.reduce((sum,value)=>sum+value,0)||1,ratios=widths.map(value=>value/total);try{localStorage.setItem(lessonPaneKey,JSON.stringify(ratios))}catch(_error){}applyLessonPaneRatios(ratios)}
function lessonPaneWidths(){return[...lessonWorkspace.querySelectorAll('.lesson-workspace-pane')].map(pane=>pane.getBoundingClientRect().width)}
function setLessonPaneWidths(widths){lessonWorkspace.style.gridTemplateColumns=`${widths[0]}px 10px ${widths[1]}px 10px ${widths[2]}px`}
function resizeLessonPanes(divider,delta,startWidths){const widths=[...startWidths],minWidth=Math.min(260,(lessonWorkspace.clientWidth-20)/3);if(divider===0){const change=Math.max(minWidth-widths[0],Math.min(delta,widths[1]-minWidth));widths[0]+=change;widths[1]-=change}else{const change=Math.max(minWidth-widths[1],Math.min(delta,widths[2]-minWidth));widths[1]+=change;widths[2]-=change}setLessonPaneWidths(widths);return widths}
applyLessonPaneRatios(lessonPaneRatios());
document.querySelectorAll('.lesson-resizer').forEach(handle=>{
  handle.addEventListener('pointerdown',event=>{if(event.button!==0)return;event.preventDefault();const divider=Number(handle.dataset.divider),startX=event.clientX,startWidths=lessonPaneWidths();let widths=startWidths;document.body.classList.add('lesson-resizing');handle.setPointerCapture?.(event.pointerId);const move=moveEvent=>{widths=resizeLessonPanes(divider,moveEvent.clientX-startX,startWidths)};const finish=()=>{window.removeEventListener('pointermove',move);window.removeEventListener('pointerup',finish);window.removeEventListener('pointercancel',finish);document.body.classList.remove('lesson-resizing');saveLessonPaneRatios(widths);window.renderBookPage?.();window.renderLessonPreviewAtZoom?.()};window.addEventListener('pointermove',move);window.addEventListener('pointerup',finish);window.addEventListener('pointercancel',finish)});
  handle.addEventListener('dblclick',()=>{try{localStorage.removeItem(lessonPaneKey)}catch(_error){}applyLessonPaneRatios([1,1,1]);window.renderBookPage?.();window.renderLessonPreviewAtZoom?.()});
  handle.addEventListener('keydown',event=>{if(!['ArrowLeft','ArrowRight'].includes(event.key))return;event.preventDefault();const delta=event.key==='ArrowLeft'?-24:24,widths=resizeLessonPanes(Number(handle.dataset.divider),delta,lessonPaneWidths());saveLessonPaneRatios(widths);window.renderBookPage?.();window.renderLessonPreviewAtZoom?.()});
});
document.querySelectorAll('.side-tab').forEach(button=>button.addEventListener('click',()=>{
  const showBook=button.dataset.view==='book';
  bookView.classList.toggle('d-none',!showBook);bookView.classList.toggle('d-flex',showBook);
  bankView.classList.toggle('d-none',showBook);bankView.classList.toggle('d-flex',!showBook);
  document.querySelectorAll('.side-tab').forEach(tab=>{const active=tab===button;tab.classList.toggle('btn-dark',active);tab.classList.toggle('btn-light',!active);tab.classList.toggle('border',!active)});
  if(showBook&&window.renderBookPage)window.renderBookPage();
}));
{% if lesson.book_path %}
const bookStage=document.getElementById('bookStage'),bookPageInput=document.getElementById('bookPage'),bookPageCount=document.getElementById('bookPageCount'),bookZoom=document.getElementById('bookZoom');
let bookCanvas=document.getElementById('bookCanvas');
let bookPdf=null,bookRenderVersion=0,bookSaveTimer=null,bookZoomTimer=null;
function saveBookPage(page){clearTimeout(bookSaveTimer);bookSaveTimer=setTimeout(()=>fetch({{url_for('lesson_book_page_save',lesson_id=lesson.id)|tojson}},{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({page,book_id:{{lesson.book_id}}})}).catch(()=>{}),350)}
window.flushBookPage=async function(){
  clearTimeout(bookSaveTimer);
  if(!bookPdf)return true;
  try{const response=await fetch({{url_for('lesson_book_page_save',lesson_id=lesson.id)|tojson}},{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({page:Math.max(1,Math.min(bookPdf.numPages,Number(bookPageInput.value)||1)),book_id:{{lesson.book_id}}})});return response.ok}catch(error){return false}
};
document.getElementById('lessonBookSelect').addEventListener('change',async event=>{
  const select=event.target,url=select.value;select.disabled=true;clearTimeout(saveTimer);
  if(await saveNow()&&await window.flushBookPage()){window.location.href=url;return}
  select.value={{url_for('lesson_edit',lesson_id=lesson.id,book_id=lesson.book_id)|tojson}};select.disabled=false;
  setSaveState('error','保存失败，暂未切换文件');
});
window.renderBookPage=async function(){
  if(!bookPdf||bookView.classList.contains('d-none'))return;
  const version=++bookRenderVersion,pageNo=Math.max(1,Math.min(bookPdf.numPages,Number(bookPageInput.value)||1));bookPageInput.value=pageNo;
  try{
    const page=await bookPdf.getPage(pageNo);if(version!==bookRenderVersion)return;
    const base=page.getViewport({scale:1}),fit=Math.max(0.2,(bookStage.clientWidth-28)/base.width),zoom=normalisePdfZoom(bookZoom),pixelRatio=Math.min(devicePixelRatio||1,2),viewport=page.getViewport({scale:fit*zoom*pixelRatio}),nextCanvas=document.createElement('canvas');
    nextCanvas.id='bookCanvas';nextCanvas.width=Math.ceil(viewport.width);nextCanvas.height=Math.ceil(viewport.height);nextCanvas.style.width=Math.round(viewport.width/pixelRatio)+'px';nextCanvas.style.height=Math.round(viewport.height/pixelRatio)+'px';
    await page.render({canvasContext:nextCanvas.getContext('2d'),viewport}).promise;if(version!==bookRenderVersion)return;
    bookCanvas.replaceWith(nextCanvas);bookCanvas=nextCanvas;saveBookPage(pageNo);
  }catch(error){if(version===bookRenderVersion){bookStage.innerHTML='<div class="alert alert-danger text-start">书籍 PDF 暂时无法显示。</div>'}}
};
pdfjsLib.getDocument({{url_for('lesson_book_file',lesson_id=lesson.id,book_id=lesson.book_id)|tojson}}).promise.then(pdf=>{bookPdf=pdf;bookPageCount.textContent=pdf.numPages;bookPageInput.max=pdf.numPages;bookPageInput.value=Math.min(pdf.numPages,Math.max(1,Number(bookPageInput.value)||1));window.renderBookPage()}).catch(()=>{bookStage.innerHTML='<div class="alert alert-danger text-start">书籍 PDF 读取失败，可以尝试重新导入。</div>'});
document.getElementById('bookPrev').addEventListener('click',()=>{bookPageInput.value=Math.max(1,(Number(bookPageInput.value)||1)-1);window.renderBookPage()});
document.getElementById('bookNext').addEventListener('click',()=>{bookPageInput.value=Math.min(bookPdf?.numPages||100000,(Number(bookPageInput.value)||1)+1);window.renderBookPage()});
bookPageInput.addEventListener('change',window.renderBookPage);
bookZoom.addEventListener('input',()=>{clearTimeout(bookZoomTimer);bookZoomTimer=setTimeout(window.renderBookPage,180)});
bookZoom.addEventListener('change',()=>{normalisePdfZoom(bookZoom);window.renderBookPage()});
document.getElementById('bookZoomOut').addEventListener('click',()=>adjustPdfZoom(bookZoom,-10));
document.getElementById('bookZoomIn').addEventListener('click',()=>adjustPdfZoom(bookZoom,10));
let bookResizeTimer=null;window.addEventListener('resize',()=>{clearTimeout(bookResizeTimer);bookResizeTimer=setTimeout(window.renderBookPage,250)});
{% endif %}
function currentLessonPreviewPosition(){
  const pages=[...preview.querySelectorAll('.lesson-pdf-page')],scrollTop=lessonPreviewScroll.scrollTop;
  if(!pages.length)return{page:1,offset:scrollTop};
  let current=pages[0];
  for(const page of pages){if(page.offsetTop<=scrollTop+24)current=page;else break}
  return{page:Number(current.dataset.page)||1,offset:Math.max(0,scrollTop-current.offsetTop)};
}
function updateLessonPreviewPageLabel(){const label=document.getElementById('lessonPreviewPage');if(label)label.textContent=`第 ${currentLessonPreviewPosition().page} 页`}
lessonPreviewScroll.addEventListener('scroll',updateLessonPreviewPageLabel,{passive:true});
function setSaveState(state,text){saveDot.className='save-dot '+state;saveStatus.textContent=text}
function lessonPayload(){const payload={title:titleInput.value,content_latex:editor.value,content_format:document.getElementById('inputFormat').value};lessonNameInputs.forEach(input=>payload[input.name]=input.value);return payload}
let lessonSaveQueue=Promise.resolve(true);
function saveNow(){const version=++saveVersion,payload=lessonPayload();setSaveState('saving','保存中…');const save=async()=>{try{const r=await fetch({{url_for('lesson_save',lesson_id=lesson.id)|tojson}},{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});if(!r.ok)throw new Error();if(version===saveVersion)setSaveState('','已自动保存');return true}catch(e){if(version===saveVersion)setSaveState('error','保存失败');return false}};lessonSaveQueue=lessonSaveQueue.then(save,save);return lessonSaveQueue}
function scheduleSave(){setSaveState('saving','等待保存…');clearTimeout(saveTimer);saveTimer=setTimeout(saveNow,650)}
function setLessonPreviewStatus(message,error=false){
  lessonPreviewStatus.className='pdf-preview-status lesson-preview-status'+(error?' error':'');
  lessonPreviewStatus.textContent=message||'';
  lessonPreviewStatus.hidden=!message;
}
function escapeMarkdownHtml(value){return String(value).replace(/[&<>"']/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]))}
function markdownInline(value){
  const math=[];
  value=value.replace(/\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\\\([\s\S]+?\\\)|(?<!\\)\$(?!\$)[^\n$]+?\$/g,match=>{const key=`@@MATH${math.length}@@`;math.push(match);return key});
  let html=escapeMarkdownHtml(value).replace(/`([^`]+)`/g,'<code>$1</code>').replace(/\*\*(.+?)\*\*/g,'<strong>$1</strong>').replace(/__(.+?)__/g,'<strong>$1</strong>').replace(/\*(.+?)\*/g,'<em>$1</em>').replace(/_(.+?)_/g,'<em>$1</em>');
  math.forEach((formula,index)=>{html=html.replace(`@@MATH${index}@@`,`<span>${escapeMarkdownHtml(formula)}</span>`)});
  return html;
}
function renderMarkdown(source){
  const lines=String(source).replace(/\r\n?/g,'\n').split('\n'),out=[];let i=0;
  while(i<lines.length){const line=lines[i];if(!line.trim()){i++;continue}
    if(/^\s*```/.test(line)){const code=[];i++;while(i<lines.length&&!/^\s*```/.test(lines[i]))code.push(lines[i++]);if(i<lines.length)i++;out.push(`<pre><code>${escapeMarkdownHtml(code.join('\n'))}</code></pre>`);continue}
    if(/^\s*\$\$/.test(line)){const math=[line.trim()];if(!/^\s*\$\$.*\$\$\s*$/.test(line)){i++;while(i<lines.length&&!/\$\$\s*$/.test(lines[i]))math.push(lines[i++]);if(i<lines.length)math.push(lines[i++].trim())}else i++;out.push(`<div>${escapeMarkdownHtml(math.join('\n'))}</div>`);continue}
    const heading=line.match(/^(#{1,6})\s+(.+)$/);if(heading){const n=heading[1].length;out.push(`<h${n}>${markdownInline(heading[2])}</h${n}>`);i++;continue}
    if(/^\s*(---+|\*\*\*+)\s*$/.test(line)){out.push('<hr>');i++;continue}
    if(/^\s*>/.test(line)){const quote=[];while(i<lines.length&&/^\s*>/.test(lines[i]))quote.push(lines[i++].replace(/^\s*>\s?/,''));out.push(`<blockquote>${quote.map(markdownInline).join('<br>')}</blockquote>`);continue}
    const list=line.match(/^\s*(?:[-+*]|\d+[.)])\s+(.+)$/);if(list){const tag=/^\s*\d/.test(line)?'ol':'ul',items=[];while(i<lines.length){const item=lines[i].match(/^\s*(?:[-+*]|\d+[.)])\s+(.+)$/);if(!item)break;items.push(`<li>${markdownInline(item[1])}</li>`);i++}out.push(`<${tag}>${items.join('')}</${tag}>`);continue}
    const para=[];while(i<lines.length&&lines[i].trim()&&!/^(#{1,6})\s/.test(lines[i])&&!/^\s*(?:```|>|(?:[-+*]|\d+[.)])\s+)/.test(lines[i])&&!/^\s*\$\$/.test(lines[i]))para.push(lines[i++]);out.push(`<p>${para.map(markdownInline).join('<br>')}</p>`);
  }
  return out.join('\n');
}
async function renderMarkdownPreview(){
  if(document.getElementById('inputFormat').value!=='markdown')return;
  if(markdownRenderActive){markdownRenderPending=true;return}
  markdownRenderActive=true;markdownRenderPending=false;
  try{
    await queueLessonMath(async math=>{
      if(document.getElementById('inputFormat').value!=='markdown')return;
      previewVersion++;previewPaintVersion++;previewCompiling=false;preview.classList.remove('pdf-preview');setLessonPreviewStatus('');
      const template=document.createElement('template');
      template.innerHTML=renderMarkdown(editor.value)||'<p class="text-secondary">Markdown 预览会显示在这里。</p>';
      const reusable=new Map();
      markdownBlocks.forEach(block=>{
        if(block.node.parentNode!==preview)return;
        if(!reusable.has(block.html))reusable.set(block.html,[]);
        reusable.get(block.html).push(block.node);
      });
      const changed=[];
      const nextBlocks=[...template.content.children].map(node=>{
        const html=node.outerHTML,old=reusable.get(html)?.shift();
        if(old)return{html,node:old};
        changed.push(node);return{html,node};
      });
      if(!markdownNoteSpace){
        markdownNoteSpace=document.createElement('div');markdownNoteSpace.setAttribute('aria-hidden','true');
        markdownNoteSpace.style.cssText='height:99mm;min-height:33vh;border-top:1px dashed #dee2e6;margin-top:1.5rem';
      }
      const keep=new Set(nextBlocks.map(block=>block.node));keep.add(markdownNoteSpace);
      const removed=[...preview.childNodes].filter(node=>!keep.has(node));
      if(removed.length)math?.typesetClear?.(removed.filter(node=>node.nodeType===1));
      removed.forEach(node=>node.remove());
      let cursor=preview.firstChild;
      nextBlocks.forEach(block=>{
        if(block.node!==cursor)preview.insertBefore(block.node,cursor);
        cursor=block.node.nextSibling;
      });
      if(preview.lastChild!==markdownNoteSpace)preview.appendChild(markdownNoteSpace);
      markdownBlocks=nextBlocks;
      document.getElementById('lessonPreviewFormat').textContent='Markdown · 实时预览';
      preview.style.zoom=String(normalisePdfZoom(lessonPreviewZoom));
      if(changed.length&&math?.typesetPromise)await math.typesetPromise(changed);
    });
  }catch(error){console.warn('Markdown preview rendering failed',error)}
  finally{
    markdownRenderActive=false;
    if(markdownRenderPending&&document.getElementById('inputFormat').value==='markdown'){
      markdownRenderPending=false;clearTimeout(previewTimer);previewTimer=setTimeout(renderMarkdownPreview,180);
    }
  }
}
function updateInputFormat(){
  const markdown=document.getElementById('inputFormat').value==='markdown';
  document.getElementById('latexToolbar').classList.toggle('d-none',markdown);
  document.getElementById('checkLatex').classList.toggle('d-none',markdown);
  document.querySelector('.lesson-export-controls').classList.toggle('d-none',markdown);
  if(markdown)renderMarkdownPreview();
  else{
    clearTimeout(previewTimer);markdownRenderPending=false;
    const oldBlocks=markdownBlocks.map(block=>block.node);markdownBlocks=[];
    queueLessonMath(math=>math?.typesetClear?.(oldBlocks));
    preview.style.zoom='1';preview.classList.add('pdf-preview');preview.innerHTML='';setLessonPreviewStatus('正在生成精确 PDF 预览…');document.getElementById('lessonPreviewFormat').innerHTML='<span id="lessonPreviewPage">第 1 页</span> · XeLaTeX';renderPreview();
  }
  scheduleSave();
}
let latestLessonPreviewData=null,latestLessonPreviewToken='',latestLessonPreviewSource='',previewPaintVersion=0,previewZoomTimer=null,previewCompiling=false;
async function jumpFromLessonPreview(event,canvas){
  const source=canvas._source,token=canvas.dataset.previewToken;
  if(!token||editor.value!==source){setLessonPreviewStatus('源码已修改，请等待新预览生成后再双击定位。');return}
  const rect=canvas.getBoundingClientRect();
  const x=(event.clientX-rect.left)/rect.width*Number(canvas.dataset.pdfWidth);
  const y=(event.clientY-rect.top)/rect.height*Number(canvas.dataset.pdfHeight);
  try{
    const response=await fetch({{url_for('preview_source_position')|tojson}},{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token,page:Number(canvas.dataset.page),x,y})});
    const result=await response.json();
    if(editor.value!==source||!canvas.isConnected)return;
    if(!response.ok||!result.ok)throw new Error(result.message||'无法定位源码。');
    const lines=source.split('\n'),line=Math.max(1,Math.min(lines.length,Number(result.line)||1));
    const start=lines.slice(0,line-1).reduce((total,text)=>total+text.length+1,0);
    editor.focus();editor.setSelectionRange(start,start+lines[line-1].length);
    // Mirror wrapping to scroll accurately even when a source line wraps on screen.
    const mirror=document.createElement('div'),style=getComputedStyle(editor);
    Object.assign(mirror.style,{position:'absolute',visibility:'hidden',boxSizing:'border-box',width:editor.clientWidth+'px',font:style.font,padding:style.padding,whiteSpace:'pre-wrap',overflowWrap:'break-word',tabSize:style.tabSize});
    mirror.textContent=source.slice(0,start);const marker=document.createElement('span');marker.textContent='\u200b';mirror.appendChild(marker);document.body.appendChild(mirror);
    editor.scrollTop=Math.max(0,marker.offsetTop-editor.clientHeight/2);mirror.remove();
    if(!previewCompiling)setLessonPreviewStatus('');
  }catch(error){setLessonPreviewStatus(error.message||'预览定位失败，请重新生成预览。',true)}
}
async function paintLessonPreviewPdf(data,expectedPreviewVersion){
  const paintVersion=++previewPaintVersion;
  const pdf=await pdfjsLib.getDocument({data:data.slice(0)}).promise;
  if(expectedPreviewVersion!==previewVersion||paintVersion!==previewPaintVersion){pdf.destroy();return false}
  const pages=document.createElement('div');pages.className='lesson-pdf-pages';
  const availableWidth=Math.max(280,lessonPreviewScroll.clientWidth-32),zoom=normalisePdfZoom(lessonPreviewZoom);
  for(let pageNo=1;pageNo<=pdf.numPages;pageNo++){
    const page=await pdf.getPage(pageNo),baseViewport=page.getViewport({scale:1});
    const cssScale=availableWidth/baseViewport.width*zoom;
    const cssWidth=baseViewport.width*cssScale,cssHeight=baseViewport.height*cssScale;
    // Supersample text, while bounding each canvas at high zoom levels.
    const pixelRatio=Math.min(Math.max(window.devicePixelRatio||1,2),3,Math.sqrt(16000000/(cssWidth*cssHeight)),8192/Math.max(cssWidth,cssHeight));
    const renderViewport=page.getViewport({scale:cssScale*pixelRatio});
    const canvas=document.createElement('canvas');canvas.className='lesson-pdf-page';canvas.dataset.page=String(pageNo);
    canvas.dataset.pdfWidth=String(baseViewport.width);canvas.dataset.pdfHeight=String(baseViewport.height);
    canvas.dataset.previewToken=latestLessonPreviewToken;canvas._source=latestLessonPreviewSource;
    canvas.title='双击文字或公式，跳到对应的 LaTeX 源码行';
    canvas.addEventListener('dblclick',event=>jumpFromLessonPreview(event,canvas));
    canvas.width=Math.ceil(renderViewport.width);canvas.height=Math.ceil(renderViewport.height);
    canvas.style.width=Math.round(renderViewport.width/pixelRatio)+'px';canvas.style.height=Math.round(renderViewport.height/pixelRatio)+'px';
    await page.render({canvasContext:canvas.getContext('2d'),viewport:renderViewport}).promise;
    if(expectedPreviewVersion!==previewVersion||paintVersion!==previewPaintVersion){pdf.destroy();return false}
    pages.appendChild(canvas);
  }
  const pageCount=pdf.numPages;pdf.destroy();
  const savedPosition=currentLessonPreviewPosition(),previousPages=preview.querySelector('.lesson-pdf-pages');
  preview.querySelector('.pdf-preview-frame')?.remove();
  if(previousPages)previousPages.replaceWith(pages);else preview.insertBefore(pages,preview.firstChild);
  const targetPage=pages.querySelector(`[data-page="${Math.min(savedPosition.page,pageCount)}"]`);
  if(previousPages&&targetPage)lessonPreviewScroll.scrollTop=targetPage.offsetTop+Math.min(savedPosition.offset,targetPage.offsetHeight-1);
  requestAnimationFrame(updateLessonPreviewPageLabel);
  return true;
}
window.renderLessonPreviewAtZoom=async function(){
  if(document.getElementById('inputFormat').value==='markdown'){preview.style.zoom=String(normalisePdfZoom(lessonPreviewZoom));return}
  if(!latestLessonPreviewData||previewCompiling)return;
  setLessonPreviewStatus('正在调整预览大小…');
  const expectedPreviewVersion=previewVersion;
  try{if(await paintLessonPreviewPdf(latestLessonPreviewData,expectedPreviewVersion)&&expectedPreviewVersion===previewVersion)setLessonPreviewStatus('')}
  catch(error){if(expectedPreviewVersion===previewVersion)setLessonPreviewStatus('调整预览大小失败。\n'+(error&&error.message?error.message:String(error)),true)}
};
lessonPreviewZoom.addEventListener('input',()=>{clearTimeout(previewZoomTimer);previewZoomTimer=setTimeout(window.renderLessonPreviewAtZoom,180)});
lessonPreviewZoom.addEventListener('change',()=>{normalisePdfZoom(lessonPreviewZoom);window.renderLessonPreviewAtZoom()});
document.getElementById('lessonPreviewZoomOut').addEventListener('click',()=>adjustPdfZoom(lessonPreviewZoom,-10));
document.getElementById('lessonPreviewZoomIn').addEventListener('click',()=>adjustPdfZoom(lessonPreviewZoom,10));
let lessonPreviewResizeTimer=null;window.addEventListener('resize',()=>{clearTimeout(lessonPreviewResizeTimer);lessonPreviewResizeTimer=setTimeout(window.renderLessonPreviewAtZoom,250)});
async function renderPreview(){
  if(document.getElementById('inputFormat').value==='markdown'){renderMarkdownPreview();return}
  if(lessonPreviewRequestActive){lessonPreviewRequestPending=true;return}
  lessonPreviewRequestActive=true;lessonPreviewRequestPending=false;
  const version=++previewVersion;previewPaintVersion++;previewCompiling=true;setLessonPreviewStatus('正在用 XeLaTeX 生成精确预览…');
  const source=editor.value;
  const fd=new FormData();fd.append('title',titleInput.value);fd.append('latex',source);fd.append('teacher',document.getElementById('lessonMode').value==='teacher'?'1':'0');
  lessonNameInputs.forEach(input=>fd.append(input.name,input.value));
  try{
    const response=await fetch({{url_for('lesson_preview_pdf',lesson_id=lesson.id)|tojson}},{method:'POST',body:fd});
    if(version!==previewVersion)return;
    if(!response.ok){let message='XeLaTeX 编译失败。';try{const data=await response.json();message=data.message||message}catch(_error){}previewCompiling=false;setLessonPreviewStatus('当前内容暂时无法编译；已保留上一次成功预览。\n'+message,true);return}
    const data=new Uint8Array(await response.arrayBuffer());if(version!==previewVersion)return;
    latestLessonPreviewData=data;latestLessonPreviewToken=response.headers.get('X-MathBank-Preview-Token')||'';latestLessonPreviewSource=source;
    const painted=await paintLessonPreviewPdf(data,version);if(version!==previewVersion)return;
    previewCompiling=false;if(painted)setLessonPreviewStatus('');
  }catch(error){if(version!==previewVersion)return;previewCompiling=false;setLessonPreviewStatus('预览请求失败；已保留上一次成功预览。\n'+(error&&error.message?error.message:String(error)),true)}
  finally{
    lessonPreviewRequestActive=false;
    if(lessonPreviewRequestPending&&document.getElementById('inputFormat').value!=='markdown'){
      lessonPreviewRequestPending=false;clearTimeout(previewTimer);previewTimer=setTimeout(renderPreview,180);
    }
  }
}
function scheduleLessonPreview(){previewVersion++;clearTimeout(previewTimer);previewTimer=setTimeout(renderPreview,document.getElementById('inputFormat').value==='markdown'?180:850)}
function changed(){scheduleSave();scheduleLessonPreview()}
editor.addEventListener('input',changed);titleInput.addEventListener('input',()=>{scheduleSave();scheduleLessonPreview()});
lessonNameInputs.forEach(input=>input.addEventListener('input',changed));
const documentNamePresets={zh:{contents_name:'目录',references_name:'参考文献'},en:{contents_name:'Contents',references_name:'References'}};
document.querySelectorAll('.document-name-preset').forEach(button=>button.addEventListener('click',()=>{const preset=documentNamePresets[button.dataset.preset];lessonNameInputs.forEach(input=>input.value=preset[input.name]);changed()}));
const lessonToolSnippets={
  section:'\\section{__CURSOR__}',
  subsection:'\\subsection{__CURSOR__}',
  bold:'\\textbf{__CURSOR__}',
  italic:'\\textit{__CURSOR__}',
  underline:'\\underline{__CURSOR__}',
  answerlines:'\\AnswerLines{__CURSOR__}',
  answer:'\\ans{__CURSOR__}',
  inlineMath:'\\(__CURSOR__\\)',
  displayMath:'\\[\n  __CURSOR__\n\\]',
  align:'\\begin{align*}\n  __CURSOR__ &= \n\\end{align*}',
  enumerate:'\\begin{enumerate}\n  \\item __CURSOR__\n\\end{enumerate}',
  itemize:'\\begin{itemize}\n  \\item __CURSOR__\n\\end{itemize}',
  figure:'\\begin{figure}[htbp]\n  \\centering\n  \\includegraphics[width=0.7\\textwidth]{__CURSOR__}\n  \\caption{}\n\\end{figure}',
  table:'\\begin{table}[htbp]\n  \\centering\n  \\begin{tabular}{cc}\n    __CURSOR__ & \\\\\n  \\end{tabular}\n  \\caption{}\n\\end{table}',
  contents:'\\tableofcontents\n__CURSOR__',
  statementref:'\\statementref{__CURSOR__}',
  newpage:'\\newpage\n__CURSOR__'
};
LESSON_STATEMENT_ENVIRONMENTS.forEach(statement=>{
  lessonToolSnippets[`statement-${statement.name}`]=`\\begin{${statement.name}}\n  \\label{${statement.name}:__CURSOR__}\n  \n\\end{${statement.name}}`;
});
function insertLessonTool(toolName){
  const snippet=lessonToolSnippets[toolName];if(!snippet)return;
  const start=editor.selectionStart,end=editor.selectionEnd,selected=editor.value.slice(start,end),marker='__CURSOR__';
  const markerAt=snippet.indexOf(marker),text=snippet.replace(marker,selected);
  editor.setRangeText(text,start,end,'end');
  const cursor=start+(markerAt<0?text.length:markerAt+selected.length);
  editor.setSelectionRange(cursor,cursor);editor.focus();editor.dispatchEvent(new Event('input',{bubbles:true}));
}
document.querySelectorAll('.tool').forEach(button=>button.addEventListener('click',()=>insertLessonTool(button.dataset.tool)));
document.getElementById('insertExtraTool').addEventListener('click',()=>{const select=document.getElementById('lessonExtraTool');if(!select.value){select.focus();return}insertLessonTool(select.value)});
function latexText(s){const map={'\\':'\\textbackslash{}','{':'\\{','}':'\\}','_':'\\_','&':'\\&','%':'\\%','#':'\\#','$':'\\$'};return [...String(s||'')].map(ch=>map[ch]??ch).join('')}
function makeSnippet(p,mode){let out=`\\subsection*{例题：${latexText(p.title)}}\n`;if(p.source||p.source_detail)out+=`\\textit{${latexText([p.source,p.source_detail].filter(Boolean).join(' · '))}}\n\n`;out+=(p.question||'');if(mode==='answer'||mode==='full'){out+='\n\n\\ans{\\paragraph{解答}\n'+(p.answer||'（暂无答案）')+'\n}'}if(mode==='full'){[['提示',p.hint],['备注',p.remark],['拓展',p.outlook],['课后练习',p.exercise]].forEach(([label,value])=>{if(value)out+=`\n\n\\paragraph{${label}}\n${value}`})}return '\n\n'+out+'\n\n'}
function insertProblem(p){const text=makeSnippet(p,document.getElementById('insertMode').value),pos=editor.selectionStart;editor.setRangeText(text,pos,editor.selectionEnd,'end');editor.focus();editor.dispatchEvent(new Event('input'))}
function esc(s){const d=document.createElement('div');d.textContent=String(s??'');return d.innerHTML}
async function loadBank(){
  const qs=new URLSearchParams({bank:document.getElementById('bankScope').value,q:document.getElementById('bankQuery').value,source:document.getElementById('bankSource').value,type:document.getElementById('bankType').value,tag:document.getElementById('bankTag').value,university_tag:document.getElementById('bankUniversityTag').value,difficulty:document.getElementById('bankDifficulty').value});
  const box=document.getElementById('bankResults');
  const oldCards=[...box.children];queueLessonMath(math=>math?.typesetClear?.(oldCards));
  box.innerHTML='<div class="text-secondary small p-3">正在搜索…</div>';
  try{const r=await fetch('/api/lesson/problems?'+qs),d=await r.json();document.getElementById('bankCount').textContent=d.problems.length;box.innerHTML='';d.problems.forEach(p=>{const card=document.createElement('article');card.className='bank-card';const universityTags=(p.university_tags||[]).map(tag=>`<span class="badge text-bg-light border">${esc(tag)}</span>`).join(' ');card.innerHTML=`<div class="d-flex justify-content-between gap-2"><div><strong>${esc(p.title)}</strong><div class="small text-secondary"><span class="badge text-bg-light border">${esc(p.bank_label)}</span> ${esc([p.source,p.source_detail].filter(Boolean).join(' · '))}${p.difficulty?' · 难度 '+p.difficulty:''}</div>${universityTags?`<div class="mt-1">${universityTags}</div>`:''}</div><button class="btn btn-sm btn-success flex-shrink-0">插入</button></div><details class="mt-2"><summary class="small text-primary">预览题目</summary><div class="latex mt-2"></div></details>`;card.querySelector('button').onclick=()=>insertProblem(p);
      const details=card.querySelector('details');let bodyRendered=false;
      details.addEventListener('toggle',()=>{
        if(!details.open||bodyRendered)return;
        bodyRendered=true;
        queueLessonMath(async math=>{
          if(!card.isConnected){bodyRendered=false;return}
          const body=details.querySelector('.latex');body.innerHTML=p.preview_html;
          if(math?.typesetPromise)await math.typesetPromise([body]);
        }).catch(()=>{bodyRendered=false});
      });
      box.appendChild(card)});if(!d.problems.length)box.innerHTML='<div class="text-secondary small p-3">没有符合条件的题目。</div>';}catch(e){box.innerHTML='<div class="text-danger small p-3">题库读取失败。</div>'}
}
document.getElementById('bankQuery').addEventListener('input',()=>{clearTimeout(bankTimer);bankTimer=setTimeout(loadBank,300)});['bankSource','bankType','bankTag','bankUniversityTag','bankDifficulty'].forEach(id=>document.getElementById(id).addEventListener('change',loadBank));
function syncLessonTagFilters(){const bank=document.getElementById('bankScope').value,high=document.getElementById('bankTag'),university=document.getElementById('bankUniversityTag'),source=document.getElementById('bankSource');if(bank==='high_school'){university.value='';university.disabled=true;high.disabled=false}else if(bank==='university'){high.value='';high.disabled=true;university.disabled=false}else{high.disabled=false;university.disabled=false}if(source){[...source.options].forEach(option=>{if(option.dataset.bank)option.hidden=bank!=='all'&&option.dataset.bank!==bank});const selected=source.options[source.selectedIndex];if(selected?.dataset.bank&&bank!=='all'&&selected.dataset.bank!==bank)source.value=''}}
document.getElementById('bankScope').addEventListener('change',()=>{syncLessonTagFilters();loadBank()});syncLessonTagFilters();
document.getElementById('checkLatex').onclick=async()=>{const box=document.getElementById('checkResult');box.className='alert alert-info py-2 small';box.textContent='正在检查…';const r=await fetch({{url_for('latex_check')|tojson}},{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({latex:editor.value,field:'lesson'})}),d=await r.json();box.className='alert py-2 small '+(d.ok?'alert-success':'alert-danger');box.textContent=d.ok?d.message:((d.line?'第 '+d.line+' 行：':'')+d.message+(d.code_line?'｜'+d.code_line:''))};
document.getElementById('lessonMode').addEventListener('change',renderPreview);
document.getElementById('inputFormat').addEventListener('change',updateInputFormat);
const lessonExportUrls={pdf:{{url_for('lesson_export_pdf',lesson_id=lesson.id)|tojson}},tex:{{url_for('lesson_export_tex',lesson_id=lesson.id)|tojson}}{% if lesson.book_path %},bundle:{{url_for('lesson_export_bundle',lesson_id=lesson.id)|tojson}}{% endif %}};
window.mathbankPrepareExit=async()=>{clearTimeout(saveTimer);saveTimer=null;if(!await saveNow())return false;if(window.flushBookPage&&!await window.flushBookPage())return false;return true};
document.getElementById('lessonExport').onclick=async()=>{clearTimeout(saveTimer);if(!await saveNow())return;const teacher=document.getElementById('lessonMode').value==='teacher',kind=document.getElementById('lessonExportType').value,url=lessonExportUrls[kind]||lessonExportUrls.pdf;window.location.href=url+(teacher?'?teacher=1':'?teacher=0')};
document.querySelectorAll('.book-document-form').forEach(form=>form.addEventListener('submit',async event=>{event.preventDefault();if(form.dataset.confirm&&!confirm(form.dataset.confirm))return;const files=form.querySelector('input[type="file"]')?.files;if(files&&[...files].reduce((total,file)=>total+file.size,0)>100*1024*1024-65536){alert('本次文件合计过大，请分批导入（每批小于 100 MB）。');return}clearTimeout(saveTimer);if(await saveNow()){if(window.flushBookPage&&!await window.flushBookPage()){setSaveState('error','页码保存失败，请重试');return}form.submit()}}));
window.addEventListener('beforeunload',()=>{if(saveTimer)navigator.sendBeacon?.({{url_for('lesson_save',lesson_id=lesson.id)|tojson}},new Blob([JSON.stringify(lessonPayload())],{type:'application/json'}))});
if(document.getElementById('inputFormat').value==='markdown')updateInputFormat();else renderPreview();loadBank();
</script>{% endblock %}'''

SELECTION = r'''{% extends "base.html" %}{% block title %}已选题目 · MathBank{% endblock %}{% block content %}
<div class="d-flex justify-content-between align-items-start gap-3"><div><h1 class="h3">已选题目</h1><div class="text-secondary">{{problems|length}} 道题</div></div>{% if problems %}<form method="post" action="{{url_for('selection_clear')}}"><button class="btn btn-outline-danger">清空</button></form>{% endif %}</div>
{% if problems %}
<div class="row g-3 mt-4 mb-4">
  <div class="col-xl-7"><form method="post" action="{{url_for('selection_auto_sort')}}" class="cardx h-100">
    <div class="d-flex flex-wrap justify-content-between align-items-center gap-3">
      <div><h2 class="h5 mb-1">自动排序</h2><div class="small text-secondary">按来源细节中的数字自然排序。</div></div>
      <button class="btn btn-primary" type="submit">自动排序</button>
    </div>
    {% if selected_sources %}
    <details class="mt-3">
      <summary class="fw-semibold" style="cursor:pointer">来源优先级（可选）</summary>
      <div class="small text-secondary mt-2 mb-2">数字越小越靠前；留空则不设置。</div>
      <div class="row g-2">{% for source in selected_sources %}<div class="col-md-6"><div class="input-group input-group-sm"><span class="input-group-text flex-grow-1 justify-content-start">{{source.name}}</span><input class="form-control" style="max-width:90px" type="number" min="1" step="1" name="source_priority_{{source.id}}" placeholder="留空"></div></div>{% endfor %}</div>
    </details>
    {% endif %}
  </form></div>
  <div class="col-xl-5"><div class="cardx h-100"><h2 class="h5">总分协调</h2><div class="d-flex justify-content-between mb-1"><span class="text-secondary">题库原始总分</span><strong>{{base_score_total}} 分</strong></div><div class="d-flex justify-content-between mb-3"><span class="text-secondary">当前组卷总分</span><strong class="text-primary">{{current_score_total}} 分</strong></div>
    {% if unscored_count %}<div class="alert alert-warning py-2 small">有 {{unscored_count}} 道题未预设分值。协调时会先按“难度 × 2”生成临时基础分。</div>{% endif %}
    <form method="post" action="{{url_for('selection_scores_adjust')}}"><label class="form-label">目标总分</label><div class="input-group"><input class="form-control" type="number" min="1" max="10000" step="1" name="target_total" value="{{score_target}}" placeholder="例如 100" required><span class="input-group-text">分</span><button class="btn btn-success">自动协调</button></div></form>
    <div class="form-text mt-2">保持已填写的评分层级；每个评分单位至少 1 分。</div>
    {% if score_target %}<form method="post" action="{{url_for('selection_scores_reset')}}" class="mt-2"><button class="btn btn-sm btn-outline-secondary w-100">恢复原始分值</button></form>{% endif %}
  </div></div>
</div>
<div class="row g-4 mt-1"><div class="col-lg-8">
{% for group in groups %}<section class="cardx mb-4">
<div class="d-flex justify-content-between align-items-center gap-3 mb-3"><div><h2 class="h5 mb-1">Part {{ 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'[loop.index0] if loop.index0 < 26 else loop.index }}: {{group.type_name}}</h2><div class="small text-secondary">{{group.problems|length}} 道题</div></div>
<form method="post" action="{{url_for('selection_type_position',type_id=group.type_id)}}" class="d-flex align-items-center gap-2"><span class="small text-secondary">Part 调到</span><input class="form-control form-control-sm" style="width:76px" type="number" min="1" max="{{groups|length}}" name="position" value="{{group.part_position}}"><button class="btn btn-sm btn-outline-secondary">调整</button></form></div>
{% for p in group.problems %}<div class="rowx d-flex align-items-center gap-3 mb-2"><div class="fw-bold">Q{{p.global_no}}</div><div class="flex-grow-1"><a class="text-decoration-none fw-semibold" href="{{url_for('problem_detail',problem_id=p.id)}}">{{p.title}}</a><div class="small text-secondary"><span class="badge text-bg-light border">{{'大学题库' if p.bank=='university' else '高中题库'}}</span> {{p.source_detail or ''}}</div><div class="mt-1">{% if p.effective_score_structure %}<span class="badge {% if p.score_adjusted %}text-bg-success{% else %}text-bg-light border text-dark{% endif %}">分值 {{p.effective_score_structure}}＝{{p.effective_score_total}} 分{% if p.score_adjusted %}（已协调）{% endif %}</span>{% else %}<span class="badge text-bg-warning">未设置分值</span>{% endif %}</div></div><form method="post" action="{{url_for('selection_problem_position',problem_id=p.id)}}" class="d-flex align-items-center gap-2"><span class="small text-secondary">本 Part 第</span><input class="form-control form-control-sm" style="width:76px" type="number" min="1" max="{{group.problems|length}}" name="position" value="{{p.local_position}}"><button class="btn btn-sm btn-outline-secondary">调整</button></form><form method="post" action="{{url_for('selection_toggle',problem_id=p.id)}}"><input type="hidden" name="next" value="{{url_for('selection')}}"><button class="btn btn-sm btn-outline-danger">移除</button></form></div>{% endfor %}
</section>{% endfor %}</div>
<div class="col-lg-4"><div class="sticky">
<div class="cardx"><h2 class="h5">导出</h2><form method="get"><label class="form-label">标题 / 文件名</label><input class="form-control mb-3" name="title" value="自定义题目集">
<div class="form-check mb-2"><input class="form-check-input" type="checkbox" name="include_source" value="1" id="include_source" checked><label class="form-check-label" for="include_source">附带题目出处</label></div>
<div class="form-check mb-2"><input class="form-check-input" type="checkbox" name="answers" value="1" id="answers"><label class="form-check-label" for="answers">包含答案（LaTeX 中显示为 Idea）</label></div>
<div class="form-check mb-2"><input class="form-check-input" type="checkbox" name="hint" value="1" id="export_hint"><label class="form-check-label" for="export_hint">包含 Hint</label></div>
<div class="form-check mb-2"><input class="form-check-input" type="checkbox" name="remark" value="1" id="export_remark"><label class="form-check-label" for="export_remark">包含 Remark</label></div>
<div class="form-check mb-2"><input class="form-check-input" type="checkbox" name="exercise" value="1" id="export_exercise"><label class="form-check-label" for="export_exercise">包含 Exercise</label></div>
<div class="form-check mb-3"><input class="form-check-input" type="checkbox" name="outlook" value="1" id="export_outlook"><label class="form-check-label" for="export_outlook">包含 Outlook</label></div>
<div class="small text-secondary mb-3">不包含答案时，两种导出都会保留每道题设置的横线或空白答题区。</div>
<div class="border-top pt-3"><div class="form-check mb-2"><input class="form-check-input" type="checkbox" name="show_scores" value="1" id="show_scores" checked><label class="form-check-label" for="show_scores">显示分值（PDF 与 LaTeX）</label></div>
<div class="form-check mb-3"><input class="form-check-input" type="checkbox" name="show_difficulty" value="1" id="show_difficulty"><label class="form-check-label" for="show_difficulty">显示难度（仅 PDF）</label></div>
</div><div class="d-grid gap-2"><button class="btn btn-primary" type="submit" formaction="{{url_for('export_pdf')}}">导出 PDF</button><button class="btn btn-outline-primary" type="submit" formaction="{{url_for('selection_export_fragment')}}">导出 LaTeX</button></div></form></div></div></div>
{% else %}<div class="alert alert-light border mt-4">还没有选择题目。</div>{% endif %}
{% endblock %}'''

SETTINGS = r'''{% extends "base.html" %}{% block title %}{{'大学' if bank=='university' else '高中'}}分类 / Tag · MathBank{% endblock %}{% block content %}
<div class="d-flex flex-wrap justify-content-between align-items-center gap-3 mb-4"><h1 class="h3 mb-0">{{'大学' if bank=='university' else '高中'}}分类 / Tag</h1><div class="btn-group"><a class="btn {% if bank=='high_school' %}btn-dark{% else %}btn-outline-dark{% endif %}" href="{{url_for('settings_page',bank='high_school')}}">高中</a><a class="btn {% if bank=='university' %}btn-dark{% else %}btn-outline-dark{% endif %}" href="{{url_for('settings_page',bank='university')}}">大学</a></div></div>
{% if bank=='high_school' %}<div class="row g-4">
<div class="col-lg-4"><div class="cardx"><h2 class="h5">高中来源</h2><form method="post" class="mb-3"><input type="hidden" name="bank" value="high_school"><input type="hidden" name="kind" value="source"><div class="d-flex gap-2"><input class="form-control" name="name" placeholder="例如 STEP" required><button class="btn btn-primary">添加</button></div></form>{% for x in sources %}<div class="border-top py-2"><form method="post" action="{{url_for('settings_rename',kind='source',item_id=x.id)}}" class="d-flex gap-2 mb-2"><input type="hidden" name="bank" value="high_school"><input class="form-control form-control-sm" name="name" value="{{x.name}}"><button class="btn btn-sm btn-outline-primary">保存</button></form><form method="post" action="{{url_for('settings_delete',kind='source',item_id=x.id)}}"><input type="hidden" name="bank" value="high_school"><button class="btn btn-sm btn-outline-danger" onclick="return confirm('确定删除来源 {{x.name}} 吗？')">删除</button></form></div>{% else %}<div class="text-secondary small">暂无来源；题目中仍可选择 None。</div>{% endfor %}</div></div>
<div class="col-lg-4"><div class="cardx"><h2 class="h5">题目类型</h2><form method="post" class="mb-3"><input type="hidden" name="bank" value="high_school"><input type="hidden" name="kind" value="type"><div class="d-flex gap-2"><input class="form-control" name="name" placeholder="例如 单选题" required><button class="btn btn-primary">添加</button></div></form>{% for x in types %}<div class="border-top py-2"><form method="post" action="{{url_for('settings_rename',kind='type',item_id=x.id)}}" class="d-flex gap-2 mb-2"><input class="form-control form-control-sm" name="name" value="{{x.name}}"><button class="btn btn-sm btn-outline-primary">保存</button></form><form method="post" action="{{url_for('settings_delete',kind='type',item_id=x.id)}}"><button class="btn btn-sm btn-outline-danger" onclick="return confirm('确定删除题目类型 {{x.name}} 吗？')">删除</button></form></div>{% endfor %}</div></div>
<div class="col-lg-4"><div class="cardx"><h2 class="h5">Tags</h2><form method="post" class="mb-3"><input type="hidden" name="bank" value="high_school"><input type="hidden" name="kind" value="tag"><div class="d-flex gap-2"><input class="form-control" name="name" placeholder="例如 易错" required><button class="btn btn-primary">添加</button></div><div class="form-check mt-2"><input class="form-check-input" type="checkbox" name="is_visible" id="vis" checked><label for="vis" class="form-check-label">前台显示</label></div></form>{% for x in tags %}<div class="border-top py-2"><form method="post" action="{{url_for('settings_rename',kind='tag',item_id=x.id)}}" class="d-flex gap-2 mb-2"><input class="form-control form-control-sm" name="name" value="{{x.name}}"><button class="btn btn-sm btn-outline-primary">保存</button></form><div class="d-flex gap-2"><form method="post" action="{{url_for('tag_toggle',tag_id=x.id)}}"><button class="btn btn-sm {% if x.is_visible %}btn-outline-success{% else %}btn-outline-secondary{% endif %}">{% if x.is_visible %}显示{% else %}隐藏{% endif %}</button></form><form method="post" action="{{url_for('settings_delete',kind='tag',item_id=x.id)}}"><button class="btn btn-sm btn-outline-danger" onclick="return confirm('确定删除 Tag {{x.name}} 吗？')">删除</button></form></div></div>{% endfor %}</div></div>
</div>{% else %}<div class="row g-4"><div class="col-lg-4"><div class="cardx"><h2 class="h5">大学来源</h2><form method="post" class="mb-3"><input type="hidden" name="bank" value="university"><input type="hidden" name="kind" value="source"><div class="d-flex gap-2"><input class="form-control" name="name" placeholder="例如 Textbook" required><button class="btn btn-primary">添加</button></div></form>{% for x in sources %}<div class="border-top py-2"><form method="post" action="{{url_for('settings_rename',kind='source',item_id=x.id)}}" class="d-flex gap-2 mb-2"><input type="hidden" name="bank" value="university"><input class="form-control form-control-sm" name="name" value="{{x.name}}"><button class="btn btn-sm btn-outline-primary">保存</button></form><form method="post" action="{{url_for('settings_delete',kind='source',item_id=x.id)}}"><input type="hidden" name="bank" value="university"><button class="btn btn-sm btn-outline-danger" onclick="return confirm('确定删除来源 {{x.name}} 吗？')">删除</button></form></div>{% else %}<div class="text-secondary small">暂无来源；题目中仍可选择 None。</div>{% endfor %}</div></div><div class="col-lg-8"><div class="cardx"><div class="d-flex justify-content-between align-items-center gap-3 mb-3"><h2 class="h5 mb-0">University Mathematics Tags</h2><span class="badge text-bg-light border">{{university_tags|length}}</span></div>
<form method="post" class="row g-2 align-items-end mb-4"><input type="hidden" name="bank" value="university"><input type="hidden" name="kind" value="university_tag"><div class="col-lg-5"><label class="form-label small">Tag name</label><input class="form-control" name="name" required></div><div class="col-lg-5"><label class="form-label small">Parent tag</label><select class="form-select" name="parent_id"><option value="">Top level</option>{% for x in university_tags %}<option value="{{x.id}}">{{'— ' * (x.depth-1)}}{{x.path}}</option>{% endfor %}</select></div><div class="col-lg-2 d-grid"><button class="btn btn-primary">Add</button></div></form>
{% for x in university_tags %}<div class="border-top py-2" style="padding-left:{{(x.depth-1)*20}}px"><div class="d-flex flex-wrap align-items-center gap-2"><form method="post" action="{{url_for('settings_rename',kind='university_tag',item_id=x.id)}}" class="d-flex gap-2 flex-grow-1"><input class="form-control form-control-sm" name="name" value="{{x.name}}"><button class="btn btn-sm btn-outline-primary">Save</button></form><form method="post" action="{{url_for('university_tag_toggle',tag_id=x.id)}}"><button class="btn btn-sm {% if x.is_visible %}btn-outline-success{% else %}btn-outline-secondary{% endif %}">{% if x.is_visible %}Visible{% else %}Hidden{% endif %}</button></form><form method="post" action="{{url_for('settings_delete',kind='university_tag',item_id=x.id)}}"><button class="btn btn-sm btn-outline-danger" onclick="return confirm('Delete {{x.path}}?')">Delete</button></form></div></div>{% endfor %}
</div></div></div>{% endif %}{% endblock %}'''

PDF_ERROR = r'''{% extends "base.html" %}{% block title %}PDF 导出失败 · MathBank{% endblock %}{% block content %}<h1 class="h3">PDF 导出失败</h1><div class="alert alert-danger"><pre style="white-space:pre-wrap">{{error}}</pre></div><p>下面是本次生成的完整 LaTeX，方便定位错误：</p><textarea class="form-control font-monospace" rows="28">{{tex}}</textarea>{% endblock %}'''

app.jinja_loader = DictLoader(
    {
        "base.html": BASE,
        "index.html": INDEX,
        "detail.html": DETAIL,
        "form.html": FORM,
        "random_paper.html": RANDOM_PAPER,
        "lessons.html": LESSONS,
        "lesson_editor.html": LESSON_EDITOR,
        "selection.html": SELECTION,
        "settings.html": SETTINGS,
        "pdf_error.html": PDF_ERROR,
    }
)


if __name__ == "__main__":
    from mathbank_runtime import run_mathbank
    run_mathbank(app)
