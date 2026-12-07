"""HTTP 后端（仅标准库）。

运行：
    python -m rebind.server --db /tmp/rebind.db --host 127.0.0.1 --port 8080
"""
import argparse
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from .db import connect
from .service import RebindService, ServiceError


def make_handler(service):
    class Handler(BaseHTTPRequestHandler):
        server_version = "RebindHTTP/1.0"

        # ---- 工具 ----
        def _send(self, status, obj):
            body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self):
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return {}
            try:
                return json.loads(self.rfile.read(length).decode("utf-8"))
            except json.JSONDecodeError:
                raise ServiceError(400, "bad_json", "请求体不是合法 JSON")

        def log_message(self, fmt, *args):  # 静默访问日志
            pass

        # ---- 路由 ----
        def _dispatch(self, method):
            path = urlparse(self.path).path.rstrip("/") or "/"
            routes = [
                ("POST",   r"^/books$",                                  self.h_create_book),
                ("GET",    r"^/books/(\d+)$",                            self.h_get_book),
                ("GET",    r"^/books/(\d+)/interpretations$",            self.h_interpretations),
                ("POST",   r"^/books/(\d+)/merges$",                     self.h_merge),
                ("POST",   r"^/books/(\d+)/evidence$",                   self.h_add_evidence),
                ("GET",    r"^/books/(\d+)/evidence$",                   self.h_list_evidence),
                ("POST",   r"^/books/(\d+)/evidence/(\d+)/corrections$", self.h_correct_evidence),
                ("POST",   r"^/books/(\d+)/removals$",                   self.h_removal),
                ("POST",   r"^/books/(\d+)/repairs$",                    self.h_repair),
                ("POST",   r"^/books/(\d+)/locks$",                      self.h_locks),
                ("GET",    r"^/books/(\d+)/locks$",                      self.h_list_locks),
                ("POST",   r"^/books/(\d+)/installations$",              self.h_installations),
                ("GET",    r"^/books/(\d+)/receipts$",                   self.h_receipts),
                ("GET",    r"^/books/(\d+)/returnable$",                 self.h_returnable),
                ("GET",    r"^/books/(\d+)/review$",                     self.h_review),
            ]
            try:
                for m, pattern, fn in routes:
                    if m != method:
                        continue
                    match = re.match(pattern, path)
                    if match:
                        ids = [int(g) for g in match.groups()]
                        spec = self._read_json() if method == "POST" else None
                        status, payload = fn(*ids, spec) if method == "POST" else fn(*ids)
                        self._send(status, payload)
                        return
                self._send(404, {"error": {"code": "not_found",
                                           "message": f"无此路由: {method} {path}", "details": {}}})
            except ServiceError as e:
                self._send(e.status, e.payload())
            except Exception as e:  # noqa: BLE001
                self._send(500, {"error": {"code": "internal", "message": str(e), "details": {}}})

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        # ---- 各端点 ----
        def h_create_book(self, spec):
            return 201, service.create_book(spec)

        def h_get_book(self, book_id):
            return 200, service.get_book(book_id)

        def h_interpretations(self, book_id):
            return 200, service.list_interpretations(book_id)

        def h_merge(self, book_id, spec):
            return 200, service.merge_objects(book_id, spec)

        def h_add_evidence(self, book_id, spec):
            return 201, service.add_evidence(book_id, spec)

        def h_list_evidence(self, book_id):
            return 200, service.list_evidence(book_id)

        def h_correct_evidence(self, book_id, evidence_id, spec):
            return 200, service.correct_evidence(book_id, evidence_id, spec)

        def h_removal(self, book_id, spec):
            out = service.create_removal(book_id, spec)
            return (200 if out.get("replayed") else 201), out

        def h_repair(self, book_id, spec):
            out = service.create_repair(book_id, spec)
            return (200 if out.get("replayed") else 201), out

        def h_locks(self, book_id, spec):
            return 201, service.create_locks(book_id, spec)

        def h_list_locks(self, book_id):
            return 200, service.list_locks(book_id)

        def h_installations(self, book_id, spec):
            return 201, service.create_installations(book_id, spec)

        def h_receipts(self, book_id):
            return 200, service.list_receipts(book_id)

        def h_returnable(self, book_id):
            return 200, service.returnable(book_id)

        def h_review(self, book_id):
            return 200, service.review(book_id)

    return Handler


def main(argv=None):
    parser = argparse.ArgumentParser(description="线装手稿拆帖修裱与装回核对 HTTP 后端")
    parser.add_argument("--db", default="rebind.db", help="SQLite 数据库文件路径")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)

    service = RebindService(connect(args.db))
    httpd = ThreadingHTTPServer((args.host, args.port), make_handler(service))
    print(f"listening on http://{args.host}:{args.port}  (db={args.db})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
