"""HTTP 后端（仅标准库）。

运行：
    python -m rebind.server --db /tmp/rebind.db --host 127.0.0.1 --port 8080

数字阅览的工作人员接口（母图/图版/授权/发布）需请求头 X-Staff-Token，
令牌由 --staff-token 或环境变量 REBIND_STAFF_TOKEN 配置（默认 dev-staff-token）；
公开接口只有 /versions/{id}/image.png（发布后的阅览图）。
"""
import argparse
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .db import connect
from .exhibit import ExhibitService
from .loans import LoanService
from .service import RebindService, ServiceError
from .viewer import ViewerService

DEFAULT_STAFF_TOKEN = "dev-staff-token"


def make_handler(service, viewer=None, staff_token=None, loans=None, exhibit=None):
    if staff_token is None:
        staff_token = os.environ.get("REBIND_STAFF_TOKEN", DEFAULT_STAFF_TOKEN)

    class Handler(BaseHTTPRequestHandler):
        server_version = "RebindHTTP/1.1"

        # ---- 工具 ----
        def _send(self, status, obj):
            body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(self, status, data, content_type, headers=None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _read_json(self):
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return {}
            try:
                return json.loads(self.rfile.read(length).decode("utf-8"))
            except json.JSONDecodeError:
                raise ServiceError(400, "bad_json", "请求体不是合法 JSON")

        def _is_staff(self):
            return self.headers.get("X-Staff-Token") == staff_token

        def _party_id(self):
            raw = self.headers.get("X-Party-Id")
            if raw is None:
                raise ServiceError(401, "party_id_required",
                                   "借展接口须带 X-Party-Id 头表明保管方身份")
            try:
                return int(raw)
            except (TypeError, ValueError):
                raise ServiceError(400, "bad_party_id", "X-Party-Id 须为整数保管方 id")

        def log_message(self, fmt, *args):  # 静默访问日志
            pass

        # ---- 路由 ----
        def _dispatch(self, method):
            path = urlparse(self.path).path.rstrip("/") or "/"
            # (方法, 路径, 处理器, 访问级别)
            #   open      原有业务接口
            #   staff     仅工作人员（X-Staff-Token），JSON 请求体
            #   staff_raw 仅工作人员，处理器自行读取请求体（支持 image/png 原始上传）
            #   png       公开，返回 image/png 字节流
            routes = [
                ("POST",   r"^/books$",                                  self.h_create_book,        "open"),
                ("GET",    r"^/books/(\d+)$",                            self.h_get_book,           "open"),
                ("GET",    r"^/books/(\d+)/interpretations$",            self.h_interpretations,    "open"),
                ("POST",   r"^/books/(\d+)/merges$",                     self.h_merge,              "open"),
                ("POST",   r"^/books/(\d+)/evidence$",                   self.h_add_evidence,       "open"),
                ("GET",    r"^/books/(\d+)/evidence$",                   self.h_list_evidence,      "open"),
                ("POST",   r"^/books/(\d+)/evidence/(\d+)/corrections$", self.h_correct_evidence,   "open"),
                ("POST",   r"^/books/(\d+)/removals$",                   self.h_removal,            "open"),
                ("POST",   r"^/books/(\d+)/repairs$",                    self.h_repair,             "open"),
                ("POST",   r"^/books/(\d+)/locks$",                      self.h_locks,              "open"),
                ("GET",    r"^/books/(\d+)/locks$",                      self.h_list_locks,         "open"),
                ("POST",   r"^/books/(\d+)/installations$",              self.h_installations,      "open"),
                ("GET",    r"^/books/(\d+)/receipts$",                   self.h_receipts,           "open"),
                ("GET",    r"^/books/(\d+)/returnable$",                 self.h_returnable,         "open"),
                ("GET",    r"^/books/(\d+)/review$",                     self.h_review,             "open"),
            ]
            if viewer is not None:
                routes += [
                    ("POST", r"^/books/(\d+)/masters$",                  self.h_register_master,    "staff_raw"),
                    ("GET",  r"^/books/(\d+)/masters$",                  self.h_list_masters,       "staff"),
                    ("GET",  r"^/books/(\d+)/masters/(\d+)/rights$",     self.h_rights_status,      "staff"),
                    ("POST", r"^/books/(\d+)/rights/open$",              self.h_rights_open,        "staff"),
                    ("POST", r"^/books/(\d+)/rights/revoke$",            self.h_rights_revoke,      "staff"),
                    ("POST", r"^/books/(\d+)/plates$",                   self.h_create_plate,       "staff"),
                    ("GET",  r"^/books/(\d+)/plates$",                   self.h_list_plates,        "staff"),
                    ("GET",  r"^/books/(\d+)/plates/(\d+)$",             self.h_get_plate,          "staff"),
                    ("POST", r"^/books/(\d+)/plates/(\d+)/publish$",     self.h_publish,            "staff"),
                    ("GET",  r"^/books/(\d+)/versions$",                 self.h_list_versions,      "staff"),
                    ("GET",  r"^/versions/(\d+)/image\.png$",            self.h_version_image,      "png"),
                    ("GET",  r"^/versions/(\d+)/image$",                 self.h_version_image,      "png"),
                ]
            if loans is not None:
                routes += [
                    # 借展交接对账：custodian 建档本身不要求身份；其余 party 接口走 X-Party-Id
                    ("POST", r"^/custodians$",                  self.h_register_custodian, "open"),
                    ("GET",  r"^/custodians$",                  self.h_list_custodians,    "open"),
                    ("POST", r"^/loan-orders$",                 self.h_create_loan_order,  "party"),
                    ("GET",  r"^/loan-orders/(\d+)$",           self.h_get_loan_order,     "party"),
                    ("GET",  r"^/loan-orders$",                 self.h_list_loan_orders,   "party"),
                    ("POST", r"^/loan-orders/(\d+)/handovers/([A-Za-z0-9_.:-]+)$",
                                                                  self.h_upload_handover,    "party"),
                    ("POST", r"^/loan-orders/(\d+)/handovers/([A-Za-z0-9_.:-]+)/void$",
                                                                  self.h_void_handover,      "party"),
                    ("POST", r"^/loan-orders/(\d+)/close$",     self.h_close_loan_order,   "party"),
                ]
            if exhibit is not None:
                # 展陈许可：全部接口沿用工作人员权限（X-Staff-Token）
                routes += [
                    ("POST", r"^/books/(\d+)/light-limit$",
                                                                  self.h_register_light_limit,  "staff"),
                    ("GET",  r"^/books/(\d+)/light-limit$",
                                                                  self.h_get_light_limit,        "staff"),
                    ("GET",  r"^/light-limits$",                 self.h_list_light_limits,      "staff"),
                    ("POST", r"^/books/(\d+)/light-measurements$",
                                                                  self.h_register_measurement,   "staff"),
                    ("GET",  r"^/books/(\d+)/light-measurements$",
                                                                  self.h_list_measurements,      "staff"),
                    ("POST", r"^/books/(\d+)/light-measurements/([A-Za-z0-9_.:-]+)/corrections$",
                                                                  self.h_correct_measurement,    "staff"),
                    ("POST", r"^/exhibit-applications$",        self.h_create_exhibit_app,      "staff"),
                    ("GET",  r"^/exhibit-applications$",         self.h_list_exhibit_apps,       "staff"),
                    ("GET",  r"^/exhibit-applications/(\d+)$",  self.h_get_exhibit_app,         "staff"),
                    ("POST", r"^/exhibit-applications/(\d+)/cancel$",
                                                                  self.h_cancel_exhibit_app,     "staff"),
                    ("POST", r"^/exhibit-applications/(\d+)/issue$",
                                                                  self.h_issue_exhibit_permit,   "staff"),
                    ("GET",  r"^/exhibit-permits$",              self.h_list_exhibit_permits,    "staff"),
                    ("GET",  r"^/exhibit-permits/(\d+)$",       self.h_get_exhibit_permit,      "staff"),
                ]
            try:
                for m, pattern, fn, access in routes:
                    if m != method:
                        continue
                    match = re.match(pattern, path)
                    if not match:
                        continue
                    if access in ("staff", "staff_raw") and not self._is_staff():
                        raise ServiceError(403, "forbidden",
                                           "仅工作人员可用：请发送有效的 X-Staff-Token 头")
                    if access == "party":
                        self._party_id()  # 强制携带并校验 X-Party-Id
                    groups = list(match.groups())
                    if access == "png":
                        data, headers = fn(*(int(g) for g in groups))
                        self._send_bytes(200, data, "image/png", headers)
                        return
                    if access == "staff_raw":
                        status, payload = fn(*(int(g) for g in groups))
                    elif method == "POST":
                        # 借展交接号是字符串，其余 POST 捕获组均为数字 id
                        args = [g if isinstance(g, str) and not g.isdigit() else int(g)
                                for g in groups]
                        status, payload = fn(*args, self._read_json())
                    else:
                        status, payload = fn(*(int(g) for g in groups))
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

        # ---- 各端点（原有业务） ----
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

        # ---- 各端点（数字阅览） ----
        def h_register_master(self, book_id):
            # 支持两种形态：image/png 原始请求体（元数据走查询串），或 JSON + png_base64
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype == "image/png":
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                query = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
                return 201, viewer.register_master(book_id, {}, raw_png=raw, query=query)
            return 201, viewer.register_master(book_id, self._read_json())

        def h_list_masters(self, book_id):
            return 200, viewer.list_masters(book_id)

        def h_rights_status(self, book_id, master_id):
            return 200, viewer.rights_status(book_id, master_id)

        def h_rights_open(self, book_id, spec):
            return 200, viewer.change_rights(book_id, "open", spec)

        def h_rights_revoke(self, book_id, spec):
            return 200, viewer.change_rights(book_id, "revoke", spec)

        def h_create_plate(self, book_id, spec):
            return 201, viewer.create_plate(book_id, spec)

        def h_list_plates(self, book_id):
            return 200, viewer.list_plates(book_id)

        def h_get_plate(self, book_id, plate_id):
            return 200, viewer.get_plate(book_id, plate_id)

        def h_publish(self, book_id, plate_id, spec):
            return 201, viewer.publish(book_id, plate_id)

        def h_list_versions(self, book_id):
            return 200, viewer.list_versions(book_id)

        def h_version_image(self, version_id):
            data, meta = viewer.render_version_image(version_id)
            headers = {
                # 撤回后旧版号内容会变，禁止缓存
                "Cache-Control": "no-store",
                "X-Version-Id": str(meta["version_id"]),
                "X-Publish-Epoch": str(meta["epoch"]),
            }
            return data, headers

        # ---- 各端点（借展交接对账） ----
        def h_register_custodian(self, spec):
            return 201, loans.register_custodian(spec)

        def h_list_custodians(self):
            return 200, loans.list_custodians()

        def h_create_loan_order(self, spec):
            return 201, loans.create_order(spec, self._party_id())

        def h_get_loan_order(self, order_id):
            return 200, loans.get_order(order_id, self._party_id())

        def h_list_loan_orders(self):
            return 200, loans.list_orders(self._party_id())

        def h_upload_handover(self, order_id, handover_no, spec):
            out = loans.upload_handover(order_id, handover_no, spec, self._party_id())
            return (200 if out.get("replayed") else 201), out

        def h_void_handover(self, order_id, handover_no, spec):
            return 200, loans.void_handover(order_id, handover_no, spec, self._party_id())

        def h_close_loan_order(self, order_id, spec):
            return 200, loans.close_order(order_id, self._party_id())

        # ---- 各端点（展陈许可 / 光照滚动窗口） ----
        def h_register_light_limit(self, book_id, spec):
            out = exhibit.register_limit(book_id, spec)
            return (200 if out.get("replayed") else 201), out

        def h_get_light_limit(self, book_id):
            return 200, exhibit.get_limit(book_id)

        def h_list_light_limits(self):
            return 200, exhibit.list_limits()

        def h_register_measurement(self, book_id, spec):
            out = exhibit.register_measurement(book_id, spec)
            return (200 if out.get("replayed") else 201), out

        def h_list_measurements(self, book_id):
            return 200, exhibit.list_measurements(book_id)

        def h_correct_measurement(self, book_id, record_id, spec):
            return 200, exhibit.correct_measurement(book_id, record_id, spec)

        def h_create_exhibit_app(self, spec):
            return 201, exhibit.create_application(spec)

        def h_list_exhibit_apps(self):
            return 200, exhibit.list_applications()

        def h_get_exhibit_app(self, app_id):
            return 200, exhibit.get_application(app_id)

        def h_cancel_exhibit_app(self, app_id, spec):
            return 200, exhibit.cancel_application(app_id, spec)

        def h_issue_exhibit_permit(self, app_id, spec):
            out = exhibit.issue_application(app_id, spec)
            return (200 if out.get("replayed") else 201), out

        def h_list_exhibit_permits(self):
            return 200, exhibit.list_permits()

        def h_get_exhibit_permit(self, permit_id):
            return 200, exhibit.get_permit(permit_id)

    return Handler


def main(argv=None):
    parser = argparse.ArgumentParser(description="线装手稿拆帖修裱与装回核对 HTTP 后端（含数字阅览）")
    parser.add_argument("--db", default="rebind.db", help="SQLite 数据库文件路径")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--staff-token", default=None,
                        help="工作人员令牌（默认取环境变量 REBIND_STAFF_TOKEN，否则 dev-staff-token）")
    args = parser.parse_args(argv)

    service = RebindService(connect(args.db))
    viewer = ViewerService(service.conn, service.mu)
    loans = LoanService(service.conn, service.mu)
    exhibit = ExhibitService(service.conn, service.mu)
    service.loans = loans  # 馆内拆出接口据此拦截借展占用
    httpd = ThreadingHTTPServer((args.host, args.port),
                                make_handler(service, viewer, staff_token=args.staff_token,
                                             loans=loans, exhibit=exhibit))
    token_note = "（默认开发令牌，生产请用 --staff-token 或 REBIND_STAFF_TOKEN 覆盖）" \
        if not args.staff_token and "REBIND_STAFF_TOKEN" not in os.environ else ""
    print(f"listening on http://{args.host}:{args.port}  (db={args.db})  工作人员令牌已启用{token_note}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
