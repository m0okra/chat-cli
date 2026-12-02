# -*- coding: utf-8 -*-
"""Flask 薄适配层：静态页面、状态快照、动作队列与 SSE。

本模块只会在 ``--webui`` 路径导入。HTTP 线程不持有 Session，更不会直接
修改 preset 或写 JSONL；动作执行统一由 ``SessionController.pump()`` 完成。
"""

from __future__ import annotations

import ipaddress
import json
import logging
import queue
import threading
import time
from pathlib import Path

from flask import Flask, Response, jsonify, request
from werkzeug.serving import WSGIRequestHandler, make_server

from ..control import Action, SessionController


STATIC_DIR = Path(__file__).resolve().parent / "static"

# 绑定这些地址时服务对全网卡可达，但浏览器点不开通配地址本身。
WILDCARD_HOSTS = frozenset({"", "0.0.0.0", "::"})


def is_loopback_host(host: str) -> bool:
    """`localhost` 与 127.0.0.0/8、`::1` 都算只在本机可达。"""
    if host.strip().lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def public_url(host: str, port: int) -> str:
    """给浏览器用的地址：通配地址换成回环，IPv6 字面量补方括号。"""
    if host in {"", "0.0.0.0"}:
        display = "127.0.0.1"
    elif host == "::":
        display = "::1"
    else:
        display = host
    if ":" in display:
        display = f"[{display}]"
    return f"http://{display}:{port}/"


class _QuietRequestHandler(WSGIRequestHandler):
    """不向 stderr 打访问日志；TUI 的备用屏幕不接受任何直接写入。"""

    def log(self, type, message, *args) -> None:  # noqa: A002 - Werkzeug 的签名
        return None

    def log_error(self, format, *args) -> None:  # noqa: A002
        return None

    def log_message(self, format, *args) -> None:  # noqa: A002
        return None


class _ForwardLogHandler(logging.Handler):
    """把 Flask 的应用日志转成共享通知，不落到终端。"""

    def __init__(self, controller: SessionController) -> None:
        super().__init__(logging.WARNING)
        self.controller = controller

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
            if record.exc_info and record.exc_info[1] is not None:
                exc = record.exc_info[1]
                message += f" · {type(exc).__name__}: {exc}"
            level = "error" if record.levelno >= logging.ERROR else "warning"
            self.controller.notify_background(f"[WebUI] {message}", level=level)
        except Exception:
            # 日志通道本身不能反过来制造异常或写终端。
            pass


def create_app(controller: SessionController, web_server=None) -> Flask:
    app = Flask(__name__, static_folder=None)
    app.config["web_server"] = web_server
    # Flask 默认 lastResort handler 会直接写 stderr；统一改走控制器通知。
    app.logger.handlers.clear()
    app.logger.propagate = False
    app.logger.setLevel(logging.WARNING)
    app.logger.addHandler(_ForwardLogHandler(controller))
    werkzeug_logger = logging.getLogger("werkzeug")
    werkzeug_logger.handlers.clear()
    werkzeug_logger.addHandler(logging.NullHandler())
    werkzeug_logger.propagate = False
    werkzeug_logger.setLevel(logging.CRITICAL)

    @app.after_request
    def no_store(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/")
    def index():
        return Response((STATIC_DIR / "index.html").read_bytes(), mimetype="text/html; charset=utf-8")

    @app.get("/static/<path:name>")
    def static_resource(name: str):
        # 显式白名单目录，Flask 的 safe_join 负责拒绝 ../ 等路径穿越。
        from flask import send_from_directory
        return send_from_directory(STATIC_DIR, name)

    @app.get("/api/state")
    def state():
        client_id = request.args.get("client_id", "")
        if request.args.get("new_client") == "1":
            client_id = controller.new_client()
        elif not controller.has_client(client_id):
            return jsonify({"ok": False, "status": 400, "message": "client_id 无效，请重新建立标签页身份"}), 400
        snapshot = controller.snapshot(client_id)
        if request.args.get("include_sessions") == "1":
            snapshot["saved_sessions"] = controller.sessions()
        server = app.config["web_server"]
        if server is not None:
            # 侧栏按实际绑定地址交代暴露范围；create_app 单独调用时（测试）没有这一项。
            snapshot["web"] = {
                "host": server.host, "url": server.url,
                "loopback": server.loopback, "wildcard": server.wildcard,
            }
        return jsonify(snapshot)

    @app.get("/api/sessions")
    def sessions():
        return jsonify({"version": controller.version, "sessions": controller.sessions()})

    @app.post("/api/actions")
    def actions():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"ok": False, "status": 400, "message": "请求必须是 JSON 对象"}), 400
        client_id = payload.get("client_id")
        if not isinstance(client_id, str) or not controller.has_client(client_id):
            return jsonify({"ok": False, "status": 400, "message": "无效 client_id，请刷新页面"}), 400
        name = payload.get("action")
        if not isinstance(name, str) or not name:
            return jsonify({"ok": False, "status": 400, "message": "缺少 action"}), 400
        operation_id = payload.get("operation_id", "")
        if not isinstance(operation_id, str):
            return jsonify({"ok": False, "status": 400, "message": "operation_id 必须是字符串"}), 400
        data = payload.get("payload", {})
        if not isinstance(data, dict):
            return jsonify({"ok": False, "status": 400, "message": "payload 必须是对象"}), 400
        result = controller.submit(Action(name, data, client_id, operation_id))
        if result.status == 202:
            # 测试客户端与应用主线程是同一个线程；生产服务由 TUI/plain/
            # web-only 的主循环调用 pump，HTTP worker 永远不执行这里。
            if not getattr(controller, "_pump_thread", None) or threading.current_thread() is controller._pump_thread:
                controller.pump()
        return jsonify(result.to_dict()), result.status

    @app.get("/api/events")
    def events():
        raw_last = request.headers.get("Last-Event-ID", request.args.get("last_event_id", "0"))
        try:
            last_event_id = max(0, int(raw_last))
        except (TypeError, ValueError):
            last_event_id = 0
        server: WebServer | None = app.config["web_server"]
        client_id = request.args.get("client_id") or None
        token, outbox, _replay = controller.bus.subscribe(last_event_id, client_id=client_id)

        def stream():
            try:
                yield "retry: 2000\n\n"
                while server is None or not server.stopped.is_set():
                    try:
                        event = outbox.get(timeout=15.0)
                    except queue.Empty:
                        yield ": heartbeat\n\n"
                        continue
                    data = json.dumps(event["data"], ensure_ascii=False, separators=(",", ":"))
                    yield f"id: {event['id']}\nevent: {event['type']}\ndata: {data}\n\n"
                    if event["type"] in {"process_exit", "web_server_stopped"}:
                        break
            finally:
                controller.bus.unsubscribe(token)

        return Response(stream(), mimetype="text/event-stream", headers={
            "Cache-Control": "no-cache", "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        })

    return app


class WebServer:
    """WSGI 服务；默认只绑定回环地址，host/port 可覆盖。端口占用时构造直接失败。"""

    def __init__(self, controller: SessionController, port: int = 8765, host: str = "127.0.0.1") -> None:
        self.controller = controller
        self.host = host
        self.port = port
        self.wildcard = host in WILDCARD_HOSTS
        self.loopback = is_loopback_host(host)
        self.url = public_url(host, port)
        self.stopped = threading.Event()
        self.error: BaseException | None = None
        self.app = create_app(controller, web_server=self)
        controller.bind_web_server(self)
        self._server = make_server(
            host, port, self.app, threaded=True, request_handler=_QuietRequestHandler
        )
        self._thread = threading.Thread(target=self._serve, name="webui-server", daemon=True)

    def _serve(self) -> None:
        try:
            self._server.serve_forever()
        except BaseException as exc:  # 运行中异常仅停止 Web，保留终端会话
            self.error = exc
            self.stopped.set()
            self.controller.publish("web_server_stopped", {"message": f"Web 服务异常退出：{exc}"})
            self.controller.notify_background(
                f"[WebUI 已停止] {type(exc).__name__}: {exc}", level="error"
            )

    def start(self) -> None:
        self._thread.start()
        # serve_forever 已开始运行才宣布启动成功；绑定冲突在构造函数已抛出。
        time.sleep(0)

    def stop(self) -> None:
        if not self.stopped.is_set():
            self.controller.publish("web_server_stopped", {"message": "Web 服务已停止；终端会话仍保留"})
            self.stopped.set()
        self._server.shutdown()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=3.0)
