"""A single-process local server with explicit save-and-exit behavior."""
from __future__ import annotations

import os
import secrets
import signal
import threading
import webbrowser
from pathlib import Path

from flask import abort, render_template_string, request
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
            return {"mathbank_runtime_enabled": True, "mathbank_exit_token": self.token}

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


def run_mathbank(app):
    root = Path(app.root_path).resolve()
    control = ExitController(root)
    control.register(app)
    port = int(os.environ.get("MATHBANK_PORT", "5000"))
    # Serial requests ensure all data-writing requests have finished before exit sync.
    server = make_server("127.0.0.1", port, app, threaded=False)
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
