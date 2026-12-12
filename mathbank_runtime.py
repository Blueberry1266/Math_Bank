"""A single-process local server with explicit save-and-exit behavior."""
from __future__ import annotations

import hashlib
import importlib.util
import os
import secrets
import signal
import sys
import threading
import webbrowser
from pathlib import Path

from flask import Flask, abort, render_template_string, request
from werkzeug.serving import make_server

from mathbank_sync import SyncResult, sync_to_github

EXIT_PAGE = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{ title }} · MathBank</title>
<style>body{font:16px/1.7 system-ui;background:#f7f8fa;color:#20242a;margin:0}
main{max-width:680px;margin:12vh auto;padding:32px;background:white;border-radius:16px}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit}
button,a{display:inline-block;padding:10px 16px;margin:8px 8px 0 0}button{cursor:pointer}</style>
<main><h1>{{ title }}</h1><pre>{{ message }}</pre>
{% if failed %}<form method="post" action="{{ url_for('mathbank_exit') }}">
<input type="hidden" name="token" value="{{ token }}">
<button name="action" value="sync">重试同步并退出</button>
<button name="action" value="local">仅保存在本机并退出</button>
</form><a href="{{ url_for('index') }}">返回题库</a>
{% else %}<p>现在可以关闭这个页面。</p>{% endif %}</main></html>"""


class ExitController:
    def __init__(self, root: Path):
        self.root = root
        self.token = secrets.token_urlsafe(32)
        self.server = None
        self.sync_finished = False
        self.last_result = None
        self.reload_error = ""
        self.stopping = threading.Event()

    def stop(self):
        if not self.stopping.is_set() and self.server is not None:
            self.stopping.set()
            threading.Thread(target=self.server.shutdown, daemon=True).start()

    def save(self) -> SyncResult:
        self.last_result = sync_to_github(self.root)
        self.sync_finished = self.last_result.ok
        return self.last_result

    def register(self, app):
        @app.context_processor
        def exit_context():
            return {
                "mathbank_runtime_enabled": True,
                "mathbank_exit_token": self.token,
                "mathbank_reload_error": self.reload_error,
            }

        @app.after_request
        def fresh_html(response):
            if response.mimetype == "text/html":
                response.headers["Cache-Control"] = "no-store"
            return response

        @app.post("/mathbank/save-and-exit", endpoint="mathbank_exit")
        def exit_view():
            token = request.form.get("token", "")
            if not secrets.compare_digest(token, self.token):
                abort(403)
            if request.form.get("action") == "local":
                result = SyncResult(True, False, "内容已保存在这台电脑上，本次未同步到 GitHub。")
                self.sync_finished = True
            else:
                result = self.save()
            page = render_template_string(
                EXIT_PAGE, title="已保存并退出" if result.ok else "GitHub 更新未完成",
                message=result.message, failed=not result.ok, token=self.token,
            )
            if result.ok:
                self.stop()
            return page, 200 if result.ok else 503


class ReloadingApplication:
    """Load changed application code between requests on the serial local server."""

    def __init__(self, app, control):
        self.app = app
        self.control = control
        self.source = control.root / "Math_Bank.py"
        self.last_digest = hashlib.sha256(self.source.read_bytes()).digest()
        self.module_name = f"_mathbank_reloaded_{id(self):x}"

    def reload_if_changed(self):
        try:
            source = self.source.read_bytes()
            digest = hashlib.sha256(source).digest()
            if digest == self.last_digest:
                return
            self.last_digest = digest
            # Compile the exact bytes read, avoiding stale timestamp-based .pyc files.
            code = compile(source, str(self.source), "exec")
            spec = importlib.util.spec_from_file_location(self.module_name, self.source)
            module = importlib.util.module_from_spec(spec)
            previous = sys.modules.get(self.module_name)
            sys.modules[self.module_name] = module
            try:
                exec(code, module.__dict__)
                app = module.app
                if not isinstance(app, Flask):
                    raise TypeError("Math_Bank.py 未提供有效的 Flask 应用。")
                self.control.register(app)
            except Exception:
                if previous is None:
                    sys.modules.pop(self.module_name, None)
                else:
                    sys.modules[self.module_name] = previous
                raise
            self.app = app
            self.control.reload_error = ""
            print("MathBank 已加载最新代码。", flush=True)
        except Exception as exc:
            if isinstance(exc, OSError):
                self.last_digest = None
            message = "代码更新未能加载，当前继续使用上一版。\n" + f"{type(exc).__name__}: {exc}"
            if self.control.reload_error != message:
                print(message, flush=True)
            self.control.reload_error = message

    def __call__(self, environ, start_response):
        accept = environ.get("HTTP_ACCEPT", "")
        if (
            environ.get("REQUEST_METHOD") in {"GET", "HEAD"}
            and not environ.get("PATH_INFO", "").startswith("/static/")
            and (not accept or "text/html" in accept)
        ):
            self.reload_if_changed()
        return self.app(environ, start_response)


def run_mathbank(app):
    root = Path(app.root_path).resolve()
    control = ExitController(root)
    control.register(app)
    port = int(os.environ.get("MATHBANK_PORT", "5000"))
    # Serial requests ensure all data-writing requests have finished before exit sync.
    application = ReloadingApplication(app, control)
    server = make_server("127.0.0.1", port, application, threaded=False)
    control.server = server
    old_handlers = {}
    if threading.current_thread() is threading.main_thread():
        for name in ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK"):
            signum = getattr(signal, name, None)
            if signum is not None:
                old_handlers[signum] = signal.getsignal(signum)
                signal.signal(signum, lambda *_: control.stop())
    url = "http://127.0.0.1:" + str(server.server_port)
    print("MathBank 已启动：" + url, flush=True)
    print("修改 Math_Bank.py 后刷新网页即可加载最新代码。", flush=True)
    print("使用页面右上角的“保存并退出”按钮完成保存和 GitHub 同步。", flush=True)
    if os.environ.get("MATHBANK_NO_BROWSER") != "1":
        timer = threading.Timer(0.5, webbrowser.open, args=(url,))
        timer.daemon = True
        timer.start()
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
        if not control.sync_finished:
            result = control.save()
            print(result.message, flush=True)
        for signum, previous in old_handlers.items():
            signal.signal(signum, previous)
