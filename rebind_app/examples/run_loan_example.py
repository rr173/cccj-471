#!/usr/bin/env python3
"""借展交接对账 HTTP 复现例子。

场景（对应任务描述）：
  出借馆 L 把三册手稿（书 1/2/3）交巡展，登记保管方：L=出借馆、C=押运方、A=甲馆、B=乙馆。
  中途整批交接、分别交不同场馆；双方在现场各留一份记录，回网后乱序补传。

演示要点：
  1. 开单前折叶必须全部在书内；开单后占用：禁再开单、禁馆内拆出；
  2. 单方记录 / 内容不符记录不移交任何书；原样重送幂等、改写被拒；
  3. 乱序补传也能对上：双边一致 + 每册前序（接收方=交出方、起点交出方=出借馆）才采信；
  4. 两条记录为同一册引用同一前序 -> 两个整批都记冲突；作废误报号（留痕）后新号补报恢复；
  5. 前序缺失/接不上的记录悬空 pending，不跳过前序；
  6. 查询区分 accepted/conflict/voided/pending，并给出各册最后可确认保管方与对应交接；
  7. 全部回出借馆且无等待/冲突记录后结案，一次性释放占用；结案后可查询、可原样重送；
  8. 重启服务后状态延续；并发补传/作废结果一致。

在仓库根目录运行：
    python3 examples/run_loan_example.py
等价的手工 curl 步骤见仓库 README「借展交接对账」一节。
"""
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rebind.db import connect              # noqa: E402
from rebind.loans import START             # noqa: E402
from rebind.server import make_handler     # noqa: E402
from rebind.service import RebindService   # noqa: E402


class Client:
    def __init__(self, base, party=None):
        self.base, self.party = base, party

    def call(self, method, path, body=None):
        headers = {"Content-Type": "application/json"}
        if self.party is not None:
            headers["X-Party-Id"] = str(self.party)
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def get(self, path):
        return self.call("GET", path)

    def post(self, path, body=None):
        return self.call("POST", path, body)


def banner(t):
    print("\n" + "=" * 74 + f"\n{t}\n" + "=" * 74)


def show(title, st, payload, keys=None):
    print(f"\n--- {title}  [HTTP {st}]")
    if keys and isinstance(payload, dict):
        payload = {k: payload.get(k) for k in keys}
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def hstatus(view, no):
    for h in view["reconciliation"]["handovers"]:
        if h["handover_no"] == no:
            return h["status"], h
    raise KeyError(no)


def custody(view, bid):
    return next(c for c in view["reconciliation"]["custody"] if c["book_id"] == bid)


def start_server(db_path):
    service = RebindService(connect(db_path))
    from rebind.loans import LoanService
    loans = LoanService(service.conn, service.mu)
    service.loans = loans
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, loans=loans))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, httpd.server_address[1], loans


def main():
    db_path = os.path.join(tempfile.mkdtemp(prefix="rebind-loan-http-"), "loan.db")
    httpd, port, _ = start_server(db_path)
    base = f"http://127.0.0.1:{port}"
    print(f"本地服务: {base}  (db={db_path})；借展接口身份走 X-Party-Id 头")

    # ---- 身份：保管方建档 ----
    banner("1) 保管方建档（每个保管方一个 id，之后凭 X-Party-Id 表明身份）")
    ids = {}
    for name in ("出借馆", "押运方", "甲馆", "乙馆"):
        st, r = Client(base).post("/custodians", {"name": name})
        assert st == 201, r
        ids[name] = r["custodian_id"]
    L, C, A, B = (ids[n] for n in ("出借馆", "押运方", "甲馆", "乙馆"))
    print("保管方 id:", ids)
    st, r = Client(base, L).post("/custodians", {"name": "甲馆"})  # 同名重送
    assert st == 201 and r["replayed"] is True

    # ---- 建三册书（沿用建档接口） ----
    books = []
    for i in (1, 2, 3):
        st, r = Client(base).post("/books", {
            "title": f"巡展手稿{i}",
            "fascicles": [{"seq": 1, "layers": 1}],
            "objects": [f"OBJ-{i}"],
            "allowed_orders": [{"fascicle_seq": 1, "layers": [f"OBJ-{i}"]}],
        })
        assert st == 201, r
        books.append(r["id"])
    b1, b2, b3 = books

    # ---- 开单与占用 ----
    banner("2) 出借馆开借展单（登记参与保管方）；占用期间禁再开单、禁馆内拆出")
    st, order = Client(base, L).post("/loan-orders", {
        "books": books, "custodians": [L, C, A, B], "note": "2026 巡展"})
    assert st == 201, order
    oid = order["order_id"]
    print(f"借展单 {oid} 已开立，出借馆是每册的起始保管方（custody.handover_no=START）")

    st, r = Client(base, L).post("/loan-orders", {"books": [b1], "custodians": [L, A]})
    show("同一本书再开单 -> 409 book_already_on_loan", st, r["error"])
    assert st == 409 and r["error"]["code"] == "book_already_on_loan"
    st, r = Client(base).post(f"/books/{b1}/removals", {
        "idempotency_key": "rm-1", "object": "OBJ-1", "fascicle_seq": 1,
        "layer": 1, "orientation": "normal"})
    show("借展期间走馆内拆出 -> 409 book_on_loan", st, r["error"])
    assert st == 409 and r["error"]["code"] == "book_on_loan"

    def up(no, uploader, frm, to, items):
        return Client(base, uploader).post(
            f"/loan-orders/{oid}/handovers/{no}",
            {"from_id": frm, "to_id": to,
             "items": [{"book_id": b, "prev_handover_no": p} for b, p in items]})

    # ---- 单方不移交 ----
    banner("3) H1 只到交出方一份：单方记录不移交，三册保管方仍是出借馆（START）")
    st, r = up("H1", L, L, C, [(b1, START), (b2, START), (b3, START)])
    assert st == 201
    st, view = Client(base, L).get(f"/loan-orders/{oid}")
    stt, h1 = hstatus(view, "H1")
    show("H1 单方记录", st, h1, keys=["handover_no", "status", "status_reason", "bilateral"])
    assert stt == "pending" and h1["status_reason"] == "single_party"
    assert custody(view, b1)["handover_no"] == START

    # ---- 乱序补传：先登记后段 H3 ----
    banner("4) 乱序补传：先登记 H3（C->B 的书2，前序 H2），前序未齐 -> 悬空 pending")
    st, _ = up("H3", C, C, B, [(b2, "H2")])
    st, _ = up("H3", B, C, B, [(b2, "H2")])
    st, view = Client(base, L).get(f"/loan-orders/{oid}")
    assert hstatus(view, "H3")[0] == "pending"
    assert custody(view, b2)["handover_no"] == START

    # ---- H1 第二份（接收方，清单顺序故意打乱）-> 采信 ----
    banner("5) H1 接收方补第二份（书单顺序不同不影响对账）-> 双边一致，整批采信")
    st, r = up("H1", C, L, C, [(b3, START), (b1, START), (b2, START)])
    show("H1 双方齐备", st, r, keys=["handover_no", "status", "replayed"])
    assert st == 201 and r["status"] == "accepted"
    st, r = up("H1", L, L, C, [(b1, START), (b2, START), (b3, START)])
    show("原样重送 -> 取回同一登记（replayed=true）", st, r, keys=["status", "replayed"])
    assert st == 200 and r["replayed"] is True
    st, r = up("H1", L, L, C, [(b1, START), (b2, START)])
    show("同一方改写内容 -> 409 record_conflict", st, r["error"])
    assert st == 409 and r["error"]["code"] == "record_conflict"

    # ---- H2：C->A，书1/书3 ----
    banner("6) H2（C->A，书1/书3，前序 H1）采信；H3 前序 H2 不含书2 -> 接不上")
    up("H2", C, C, A, [(b1, "H1"), (b3, "H1")])
    up("H2", A, C, A, [(b3, "H1"), (b1, "H1")])
    st, view = Client(base, L).get(f"/loan-orders/{oid}")
    assert hstatus(view, "H2")[0] == "accepted"
    show("各册最后可确认保管方", st, view["reconciliation"]["custody"])
    assert custody(view, b1)["custodian"] == "甲馆"
    stt, h3 = hstatus(view, "H3")
    assert stt == "pending" and any(x["reason"] == "prev_missing_book" for x in h3["broken"])

    # ---- 内容不符 ----
    banner("7) H4 双方清单不一致：内容不符不移交，书1 仍停在 H2")
    up("H4", C, C, A, [(b1, "H2")])
    up("H4", A, C, A, [(b1, "H2"), (b3, "H2")])
    st, view = Client(base, L).get(f"/loan-orders/{oid}")
    stt, h4 = hstatus(view, "H4")
    show("H4 内容不符", st, h4, keys=["handover_no", "status", "status_reason"])
    assert stt == "pending" and h4["status_reason"] == "content_mismatch"
    assert custody(view, b1)["handover_no"] == "H2"

    # ---- 同前序冲突 ----
    banner("8) H5 与 H6 都让书1 从 H2 走出：两个整批都记 conflict，即使彼此清单不同")
    up("H5", A, A, C, [(b1, "H2"), (b3, "H2")])
    up("H5", C, A, C, [(b3, "H2"), (b1, "H2")])
    up("H6", A, A, B, [(b1, "H2")])
    up("H6", B, A, B, [(b1, "H2")])
    st, view = Client(base, L).get(f"/loan-orders/{oid}")
    show("冲突状态", st, {"H5": hstatus(view, "H5")[0], "H6": hstatus(view, "H6")[0],
                         "书1保管": custody(view, b1)})
    assert hstatus(view, "H5")[0] == "conflict" and hstatus(view, "H6")[0] == "conflict"
    assert custody(view, b1)["handover_no"] == "H2"

    # ---- 作废 H6，留痕；H5 解除冲突并采信；新号 H9 补报 ----
    banner("9) 出借馆作废误报号 H6（保留原记录与原因）；H5 随即恢复采信，补报用新号 H9")
    st, r = Client(base, C).post(f"/loan-orders/{oid}/handovers/H6/void", {"reason": "x"})
    show("非出借馆作废 -> 403", st, r["error"])
    assert st == 403
    st, r = Client(base, L).post(f"/loan-orders/{oid}/handovers/H6/void",
                                 {"reason": "现场重复登记"})
    show("作废 H6", st, r, keys=["handover_no", "status", "void_reason", "records"])
    assert st == 200 and r["status"] == "voided" and len(r["records"]) == 2
    st, view = Client(base, L).get(f"/loan-orders/{oid}")
    assert hstatus(view, "H5")[0] == "accepted"
    up("H9", C, C, B, [(b1, "H5")])
    up("H9", B, C, B, [(b1, "H5")])
    st, view = Client(base, L).get(f"/loan-orders/{oid}")
    assert hstatus(view, "H9")[0] == "accepted"
    assert custody(view, b1)["custodian"] == "乙馆"

    # ---- 全部回馆 ----
    banner("10) 作废错误的 H3 并用新号补报书2 链路；三册全部实际交回出借馆")
    Client(base, L).post(f"/loan-orders/{oid}/handovers/H3/void", {"reason": "前序登记错误"})
    # 书3：随 H5 已在 C -> H12 回 L
    up("H12", C, C, L, [(b3, "H5")]); up("H12", L, C, L, [(b3, "H5")])
    # 书1：B(H9) -> C(H13) -> L(H14)
    up("H13", B, B, C, [(b1, "H9")]); up("H13", C, B, C, [(b1, "H9")])
    up("H14", C, C, L, [(b1, "H13")]); up("H14", L, C, L, [(b1, "H13")])
    # 书2：C(H1) -> B(H15) -> C(H16) -> L(H17)
    up("H15", C, C, B, [(b2, "H1")]); up("H15", B, C, B, [(b2, "H1")])
    up("H16", B, B, C, [(b2, "H15")]); up("H16", C, B, C, [(b2, "H15")])
    up("H17", C, C, L, [(b2, "H16")]); up("H17", L, C, L, [(b2, "H16")])
    st, view = Client(base, L).get(f"/loan-orders/{oid}")
    show("三册最后保管方（应都回出借馆）", st, view["reconciliation"]["custody"])
    for bid in books:
        c = custody(view, bid)
        assert c["custodian_id"] == L and c["handover_no"] != START

    # ---- 待处理记录未清不能结案 ----
    banner("11) 仍有内容不符的 H4 悬着 -> 不能结案；作废后满足结案条件")
    st, r = Client(base, L).post(f"/loan-orders/{oid}/close", {})
    show("提前结案 -> 422，附 blockers", st, r["error"]["details"])
    assert st == 422 and r["error"]["code"] == "close_preconditions_unmet"
    Client(base, L).post(f"/loan-orders/{oid}/handovers/H4/void", {"reason": "内容不符误报"})
    st, view = Client(base, L).get(f"/loan-orders/{oid}")
    assert view["reconciliation"]["can_close"] is True

    # ---- 结案：保存快照、一次释放占用 ----
    banner("12) 结案：保存最终对账快照并一次释放全单占用")
    st, closed = Client(base, L).post(f"/loan-orders/{oid}/close", {})
    show("结案结果（计数 + 快照）", st, {
        "status": closed["status"], "closed_at": closed["closed_at"],
        "counts": closed["reconciliation"]["counts"],
        "closure_keys": sorted(closed["closure"].keys())})
    assert st == 200 and closed["status"] == "closed"
    # 占用释放：同一本书可以再开单
    st, o2 = Client(base, L).post("/loan-orders", {"books": [b2], "custodians": [L, A]})
    assert st == 201
    # 结案后：可查询、可原样重送；新记录/作废被拒
    st, _ = Client(base, L).get(f"/loan-orders/{oid}")
    assert st == 200
    st, r = up("H1", L, L, C, [(b1, START), (b2, START), (b3, START)])
    assert st == 200 and r["replayed"] is True
    st, r = up("H99", L, L, C, [(b1, START)])
    show("结案后新记录 -> 409 order_closed", st, r["error"])
    assert st == 409 and r["error"]["code"] == "order_closed"

    # ---- 并发补传/作废 ----
    banner("13) 并发：两线程交叉补传/作废同一批号，结束后状态自洽（全量重算、无残缺态）")
    st, o3 = Client(base, L).post("/loan-orders", {
        "books": [b1, b3], "custodians": [L, C, A]})
    o3id = o3["order_id"]

    def cl(party):
        return Client(base, party)

    def worker1():
        cl(L).post(f"/loan-orders/{o3id}/handovers/P1", {"from_id": L, "to_id": C,
            "items": [{"book_id": b1, "prev_handover_no": START},
                      {"book_id": b3, "prev_handover_no": START}]})
        cl(C).post(f"/loan-orders/{o3id}/handovers/P2", {"from_id": C, "to_id": A,
            "items": [{"book_id": b1, "prev_handover_no": "P1"},
                      {"book_id": b3, "prev_handover_no": "P1"}]})
        cl(L).post(f"/loan-orders/{o3id}/handovers/P2/void", {"reason": "并发作废"})

    def worker2():
        cl(C).post(f"/loan-orders/{o3id}/handovers/P1", {"from_id": L, "to_id": C,
            "items": [{"book_id": b3, "prev_handover_no": START},
                      {"book_id": b1, "prev_handover_no": START}]})
        cl(A).post(f"/loan-orders/{o3id}/handovers/P2", {"from_id": C, "to_id": A,
            "items": [{"book_id": b3, "prev_handover_no": "P1"},
                      {"book_id": b1, "prev_handover_no": "P1"}]})
        cl(L).post(f"/loan-orders/{o3id}/handovers/P1", {"from_id": L, "to_id": C,
            "items": [{"book_id": b1, "prev_handover_no": START},
                      {"book_id": b3, "prev_handover_no": START}]})  # 原样重送

    t1, t2 = threading.Thread(target=worker1), threading.Thread(target=worker2)
    t1.start(); t2.start(); t1.join(); t2.join()
    st, view = Client(base, L).get(f"/loan-orders/{o3id}")
    summary = {h["handover_no"]: h["status"] for h in view["reconciliation"]["handovers"]}
    show("并发结束后的对账态", st, summary)
    assert summary == {"P1": "accepted", "P2": "voided"}

    # ---- 重启续办 ----
    banner("14) 重启服务（同一 SQLite）：借展单状态与对账结果延续，可继续办理并结案")
    httpd.shutdown(); httpd.server_close()
    httpd, port, _ = start_server(db_path)
    base = f"http://127.0.0.1:{port}"
    st, view = Client(base, L).get(f"/loan-orders/{oid}")
    assert st == 200 and view["status"] == "closed" and view["closure"]
    print(f"--- 重启后旧单 {oid} 仍为 closed，快照在；o3({o3id}) 继续")
    up3 = lambda no, upl, frm, to, items: Client(base, upl).post(
        f"/loan-orders/{o3id}/handovers/{no}",
        {"from_id": frm, "to_id": to,
         "items": [{"book_id": b, "prev_handover_no": p} for b, p in items]})
    up3("Q1", C, C, A, [(b1, "P1"), (b3, "P1")])
    up3("Q1", A, C, A, [(b3, "P1"), (b1, "P1")])
    up3("Q2", A, A, L, [(b1, "Q1"), (b3, "Q1")])
    up3("Q2", L, A, L, [(b1, "Q1"), (b3, "Q1")])
    st, closed3 = Client(base, L).post(f"/loan-orders/{o3id}/close", {})
    assert st == 200 and closed3["status"] == "closed"
    show("重启后续办并结案", st, {"order_id": o3id, "status": closed3["status"],
                                 "counts": closed3["reconciliation"]["counts"]})

    httpd.shutdown(); httpd.server_close()
    print("\n借展交接对账 HTTP 例子运行完毕，全部断言通过。")


if __name__ == "__main__":
    main()
