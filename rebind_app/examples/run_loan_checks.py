#!/usr/bin/env python3
"""借展交接对账的服务层自检（不经 HTTP，直接驱动 LoanService/RebindService）。

覆盖：开单占用（折叶在书内才允许）、占用期间禁开单/禁拆出、双方一致才移交、
乱序补传、单方/内容不符不移交、原样重送幂等且禁止改写、同前序冲突整批标记、
缺失/环/作废接不上不跳过、作废保留记录并用新号补报、各册最后保管方、
结案条件与一次性释放、结案后查询与重送、并发一致性、重启后续办。
"""
import os
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rebind.db import connect                # noqa: E402
from rebind.loans import LoanService, START  # noqa: E402
from rebind.service import RebindService, ServiceError  # noqa: E402


def mk_book(conn, bid_title, barcodes):
    conn.execute("INSERT INTO books(id,title,status,created_at) VALUES (?,?,?,?)",
                 (None, bid_title, "ok", "t"))
    bid = conn.execute("SELECT last_insert_rowid() i").fetchone()["i"]
    conn.execute("INSERT INTO fascicles(book_id,seq,layers) VALUES (?,?,?)", (bid, 1, 1))
    for bc in barcodes:
        conn.execute("INSERT INTO objects(book_id,barcode,state,created_at) VALUES (?,?,?,?)",
                     (bid, bc, "in_place", "t"))
    conn.commit()
    return bid


def expect_error(fn, code):
    try:
        fn()
    except ServiceError as e:
        assert e.code == code, f"期望 {code}，实际 {e.code}: {e.message}"
        return e
    raise AssertionError(f"期望错误 {code}，但调用成功")


def status_of(view, no):
    for h in view["reconciliation"]["handovers"]:
        if h["handover_no"] == no:
            return h["status"], h
    raise KeyError(no)


def custody_of(view, bid):
    for c in view["reconciliation"]["custody"]:
        if c["book_id"] == bid:
            return c
    raise KeyError(bid)


def main():
    db_path = os.path.join(tempfile.mkdtemp(prefix="rebind-loan-"), "loan.db")
    conn = connect(db_path)
    svc = RebindService(conn)
    loans = LoanService(conn, svc.mu)
    svc.loans = loans

    # 保管方：1 出借馆，2 押运，3 甲馆，4 乙馆
    lender = loans.register_custodian({"name": "出借馆"})["custodian_id"]
    carrier = loans.register_custodian({"name": "押运方"})["custodian_id"]
    venue_a = loans.register_custodian({"name": "甲馆"})["custodian_id"]
    venue_b = loans.register_custodian({"name": "乙馆"})["custodian_id"]
    assert (lender, carrier, venue_a, venue_b) == (1, 2, 3, 4)
    # 同名重送取回
    assert loans.register_custodian({"name": "甲馆"})["replayed"] is True

    b1 = mk_book(conn, "书一", ["L1", "L2"])
    b2 = mk_book(conn, "书二", ["L3"])
    b3 = mk_book(conn, "书三", ["L4"])

    # ---- 开单：折叶不在书内则拒绝 ----
    conn.execute("UPDATE objects SET state='out_for_repair' WHERE barcode='L4'")
    conn.commit()
    expect_error(lambda: loans.create_order(
        {"books": [b1, b3], "custodians": [lender, carrier, venue_a]}, lender),
        "leaves_not_all_in_place")
    conn.execute("UPDATE objects SET state='in_place' WHERE barcode='L4'")
    conn.commit()

    order = loans.create_order(
        {"books": [b1, b2, b3], "custodians": [lender, carrier, venue_a, venue_b],
         "note": "巡展"}, lender)
    oid = order["order_id"]
    assert order["lender"]["custodian_id"] == lender

    # 占用期间：不能再开单、不能馆内拆出
    expect_error(lambda: loans.create_order(
        {"books": [b1], "custodians": [lender, venue_a]}, lender), "book_already_on_loan")
    expect_error(lambda: svc.create_removal(b1, {
        "idempotency_key": "k1", "object": "L1", "fascicle_seq": 1,
        "layer": 1, "orientation": "normal"}), "book_on_loan")

    def up(no, uploader, frm, to, items):
        return loans.upload_handover(
            oid, no, {"from_id": frm, "to_id": to,
                      "items": [{"book_id": b, "prev_handover_no": p} for b, p in items]},
            uploader)

    # 非本单保管方 / 非交接双方上传被拒
    expect_error(lambda: up("X", venue_b, lender, carrier, [(b1, START)]),
                 "uploader_not_party")

    # ---- H1：lender->carrier 三册，起点；先只来单方 ----
    h1_items = [(b1, START), (b2, START), (b3, START)]
    up("H1", lender, lender, carrier, h1_items)
    view = loans.get_order(oid, lender)
    st, h1 = status_of(view, "H1")
    assert st == "pending" and h1["status_reason"] == "single_party"
    # 单方记录不移交：保管方仍是出借馆
    assert custody_of(view, b1)["custodian_id"] == lender
    assert custody_of(view, b1)["handover_no"] == START

    # ---- 乱序补传：先传 H3（carrier->venue_b，前序 H2），再补齐 ----
    up("H3", carrier, carrier, venue_b, [(b2, "H2")])
    up("H3", venue_b, carrier, venue_b, [(b2, "H2")])  # 第二份，前序缺失 -> 悬空
    view = loans.get_order(oid, lender)
    st, _ = status_of(view, "H3")
    assert st == "pending"
    assert custody_of(view, b2)["handover_no"] == START

    # H1 第二份（接收方上传，清单顺序打乱也应一致）
    up("H1", carrier, lender, carrier, [(b3, START), (b1, START), (b2, START)])
    view = loans.get_order(oid, lender)
    assert status_of(view, "H1")[0] == "accepted"
    assert custody_of(view, b1)["custodian_id"] == carrier
    assert custody_of(view, b1)["handover_no"] == "H1"
    assert custody_of(view, b2)["custodian_id"] == carrier

    # 原样重送：取回同一结果；改写内容被拒
    r = up("H1", lender, lender, carrier, h1_items)
    assert r["replayed"] is True and r["status"] == "accepted"
    expect_error(lambda: up("H1", lender, lender, carrier, [(b1, START), (b2, START)]),
                 "record_conflict")

    # ---- H2：carrier->venue_a，b1/b3，前序 H1 ----
    up("H2", carrier, carrier, venue_a, [(b1, "H1"), (b3, "H1")])
    up("H2", venue_a, carrier, venue_a, [(b3, "H1"), (b1, "H1")])
    view = loans.get_order(oid, lender)
    assert status_of(view, "H2")[0] == "accepted"
    assert custody_of(view, b1)["custodian_id"] == venue_a
    assert custody_of(view, b3)["custodian_id"] == venue_a
    # H3 前序 H2 仍缺 b2（H2 不含 b2）-> broken
    st, h3 = status_of(view, "H3")
    assert st == "pending" and h3["status_reason"] == "broken_predecessor"
    assert any(x["reason"] == "prev_missing_book" for x in h3["broken"])

    # ---- 内容不符：H4 双方清单不一致 -> 不移交 ----
    up("H4", carrier, carrier, venue_a, [(b1, "H2")])
    up("H4", venue_a, carrier, venue_a, [(b1, "H2"), (b3, "H2")])
    view = loans.get_order(oid, lender)
    st, h4 = status_of(view, "H4")
    assert st == "pending" and h4["status_reason"] == "content_mismatch"
    assert custody_of(view, b1)["handover_no"] == "H2"

    # ---- 同前序冲突：H5 与 H6 都让 b1 从 H2 走出 -> 两整批冲突 ----
    up("H5", venue_a, venue_a, carrier, [(b1, "H2"), (b3, "H2")])
    up("H5", carrier, venue_a, carrier, [(b3, "H2"), (b1, "H2")])
    up("H6", venue_a, venue_a, venue_b, [(b1, "H2")])
    up("H6", venue_b, venue_a, venue_b, [(b1, "H2")])
    view = loans.get_order(oid, lender)
    assert status_of(view, "H5")[0] == "conflict"
    assert status_of(view, "H6")[0] == "conflict"
    # 冲突不移交
    assert custody_of(view, b1)["handover_no"] == "H2"
    assert view["reconciliation"]["counts"]["conflict"] == 2

    # ---- 环：H7<->H8 互引，永远悬空 ----
    up("H7", venue_a, venue_a, carrier, [(b3, "H8")])
    up("H7", carrier, venue_a, carrier, [(b3, "H8")])
    up("H8", carrier, carrier, venue_a, [(b3, "H7")])
    up("H8", venue_a, carrier, venue_a, [(b3, "H7")])
    view = loans.get_order(oid, lender)
    assert status_of(view, "H7")[0] == "pending"
    assert status_of(view, "H8")[0] == "pending"

    # ---- 作废误报号 H6（出借馆操作），保留记录与原因；新号 H9 补报 ----
    expect_error(lambda: loans.void_handover(oid, "H6", {"reason": "误报"}, carrier),
                 "only_lender_voids")
    loans.void_handover(oid, "H6", {"reason": "现场重复登记"}, lender)
    view = loans.get_order(oid, lender)
    st, h6 = status_of(view, "H6")
    assert st == "voided" and h6["void_reason"] == "现场重复登记"
    assert len(h6["records"]) == 2  # 原记录保留
    # 作废后不能再往该号补传（用交接一方身份也不行）
    expect_error(lambda: up("H6", venue_b, venue_a, venue_b, [(b1, "H2")]),
                 "handover_voided")
    # H5 仍与 H6 冲突吗？H6 已作废、不再合格 -> H5 解除冲突（但其 b1 前序 H2 仍有效，可采信）
    view = loans.get_order(oid, lender)
    assert status_of(view, "H5")[0] == "accepted", view["reconciliation"]
    assert custody_of(view, b1)["custodian_id"] == carrier
    assert custody_of(view, b1)["handover_no"] == "H5"

    # 新号 H9 补报 b1：venue_b 实际从 carrier 收到（前序 H5）
    up("H9", carrier, carrier, venue_b, [(b1, "H5")])
    up("H9", venue_b, carrier, venue_b, [(b1, "H5")])
    view = loans.get_order(oid, lender)
    assert status_of(view, "H9")[0] == "accepted"
    assert custody_of(view, b1)["custodian_id"] == venue_b

    # 起点交出方必须是出借馆：坏起点放到结案后的独立小单验证（本单起点已被 H1 占用，
    # 同册再引用 START 会按同前序冲突处理）

    # ---- 把三册都送回出借馆 ----
    # b3: venue_a(H2) 已随 H5 到 carrier -> H12 carrier->lender（前序 H5）
    up("H12", carrier, carrier, lender, [(b3, "H5")])
    up("H12", lender, carrier, lender, [(b3, "H5")])
    # b1: venue_b(H9) -> carrier(H13) -> lender(H14)
    up("H13", venue_b, venue_b, carrier, [(b1, "H9")])
    up("H13", carrier, venue_b, carrier, [(b1, "H9")])
    up("H14", carrier, carrier, lender, [(b1, "H13")])
    up("H14", lender, carrier, lender, [(b1, "H13")])
    # b2: 修正 H3（原 H3 因 H2 不含 b2 而 broken）。真实链路是 carrier 从 H1 持有 b2，
    #     出借馆作废 H3，用 H15 新号补报 carrier->venue_b，再 H16/H17 回馆
    loans.void_handover(oid, "H3", {"reason": "前序登记错误"}, lender)
    up("H15", carrier, carrier, venue_b, [(b2, "H1")])
    up("H15", venue_b, carrier, venue_b, [(b2, "H1")])
    up("H16", venue_b, venue_b, carrier, [(b2, "H15")])
    up("H16", carrier, venue_b, carrier, [(b2, "H15")])
    up("H17", carrier, carrier, lender, [(b2, "H16")])
    up("H17", lender, carrier, lender, [(b2, "H16")])

    view = loans.get_order(oid, lender)
    for bid in (b1, b2, b3):
        c = custody_of(view, bid)
        assert c["custodian_id"] == lender and c["handover_no"] != START, (bid, c)

    # 仍有 pending（H4 内容不符、H7/H8 环）-> 不能结案
    assert view["reconciliation"]["can_close"] is False
    expect_error(lambda: loans.close_order(oid, lender), "close_preconditions_unmet")

    # 清理：作废 H4、H7、H8（误报/无效记录）
    for no, reason in [("H4", "内容不符误报"), ("H7", "环录错误"),
                       ("H8", "环录错误")]:
        loans.void_handover(oid, no, {"reason": reason}, lender)
    view = loans.get_order(oid, lender)
    assert view["reconciliation"]["counts"]["pending"] == 0
    assert view["reconciliation"]["counts"]["conflict"] == 0
    assert view["reconciliation"]["can_close"] is True

    # 结案前占用仍在；结案后释放
    assert loans.is_book_loaned(b1) is True
    closed = loans.close_order(oid, lender)
    assert closed["status"] == "closed" and closed["closure"] is not None
    assert loans.is_book_loaned(b1) is False
    # 释放后可开新单、可拆出
    o2 = loans.create_order({"books": [b1], "custodians": [lender, venue_a]}, lender)
    assert o2["order_id"] != oid
    loans.void_handover  # noop ref
    # 第二单也结案以便后续重启检查
    up2 = lambda no, upl, frm, to, items: loans.upload_handover(
        o2["order_id"], no,
        {"from_id": frm, "to_id": to,
         "items": [{"book_id": b, "prev_handover_no": p} for b, p in items]}, upl)
    up2("K1", lender, lender, venue_a, [(b1, START)])
    up2("K1", venue_a, lender, venue_a, [(b1, START)])
    up2("K2", venue_a, venue_a, lender, [(b1, "K1")])
    up2("K2", lender, venue_a, lender, [(b1, "K1")])
    loans.close_order(o2["order_id"], lender)

    # ---- 独立小单：起点引用的交出方不是出借馆 -> 结构不合格，不采信 ----
    o4 = loans.create_order(
        {"books": [b3], "custodians": [lender, carrier, venue_a]}, lender)["order_id"]
    up4 = lambda no, upl, frm, to, prev: loans.upload_handover(
        o4, no, {"from_id": frm, "to_id": to,
                 "items": [{"book_id": b3, "prev_handover_no": prev}]}, upl)
    up4("B1", venue_a, venue_a, carrier, START)
    up4("B1", carrier, venue_a, carrier, START)
    view = loans.get_order(o4, lender)
    st, b1v = status_of(view, "B1")
    assert st == "pending" and b1v["status_reason"] == "broken_predecessor"
    assert any(x["reason"] == "start_not_from_lender" for x in b1v["broken"])
    assert custody_of(view, b3)["custodian_id"] == lender  # 未移交
    loans.void_handover(o4, "B1", {"reason": "起点错误"}, lender)
    # 正确链路后结案
    up4("B2", lender, lender, carrier, START)
    up4("B2", carrier, lender, carrier, START)
    up4("B3", carrier, carrier, lender, "B2")
    up4("B3", lender, carrier, lender, "B2")
    loans.close_order(o4, lender)
    assert loans.get_order(o4, lender)["status"] == "closed"

    # 结案后：仍可查询、可原样重送；新记录/作废被拒
    assert loans.get_order(oid, lender)["status"] == "closed"
    r = up("H1", lender, lender, carrier, h1_items)
    assert r["replayed"] is True
    expect_error(lambda: up("H99", lender, lender, carrier, [(b1, START)]),
                 "order_closed")
    expect_error(lambda: loans.void_handover(oid, "H1", {"reason": "x"}, lender),
                 "order_closed")

    # ---- 并发：并行补传/作废，结束后重算结果必须自洽（无异常、计数守恒）----
    o3 = loans.create_order(
        {"books": [b2, b3], "custodians": [lender, carrier, venue_a]}, lender)["order_id"]

    def worker(args_seq):
        for fn in args_seq:
            try:
                fn()
            except ServiceError:
                pass

    seq1 = [
        lambda: loans.upload_handover(o3, "C1", {"from_id": lender, "to_id": carrier,
            "items": [{"book_id": b2, "prev_handover_no": START},
                      {"book_id": b3, "prev_handover_no": START}]}, lender),
        lambda: loans.upload_handover(o3, "C2", {"from_id": carrier, "to_id": venue_a,
            "items": [{"book_id": b2, "prev_handover_no": "C1"},
                      {"book_id": b3, "prev_handover_no": "C1"}]}, carrier),
        lambda: loans.void_handover(o3, "C2", {"reason": "并发作废测试"}, lender),
    ]
    seq2 = [
        lambda: loans.upload_handover(o3, "C1", {"from_id": lender, "to_id": carrier,
            "items": [{"book_id": b3, "prev_handover_no": START},
                      {"book_id": b2, "prev_handover_no": START}]}, carrier),
        lambda: loans.upload_handover(o3, "C2", {"from_id": carrier, "to_id": venue_a,
            "items": [{"book_id": b3, "prev_handover_no": "C1"},
                      {"book_id": b2, "prev_handover_no": "C1"}]}, venue_a),
        lambda: loans.upload_handover(o3, "C3", {"from_id": lender, "to_id": carrier,
            "items": [{"book_id": b2, "prev_handover_no": START}]}, lender),
    ]
    t1, t2 = threading.Thread(target=worker, args=(seq1,)), threading.Thread(target=worker, args=(seq2,))
    t1.start(); t2.start(); t1.join(); t2.join()
    # 补齐 C3 的接收方记录，使其成为双边一致记录
    loans.upload_handover(o3, "C3", {"from_id": lender, "to_id": carrier,
        "items": [{"book_id": b2, "prev_handover_no": START}]}, carrier)
    view = loans.get_order(o3, lender)
    hs = {h["handover_no"]: h["status"] for h in view["reconciliation"]["handovers"]}
    # C3 与 C1 同为 b2 引用 START -> 两个整批都记冲突（即使 C3 只有单方时不构成，
    # 双方补齐后立即冲突；C2 作废落库即终态）
    assert hs["C2"] == "voided"
    assert status_of(view, "C3")[0] == "conflict"
    assert status_of(view, "C1")[0] == "conflict"
    # 作废误报 C3 后 C1 恢复采信，o3 可继续办理
    loans.void_handover(o3, "C3", {"reason": "并发误报"}, lender)
    view = loans.get_order(o3, lender)
    assert status_of(view, "C1")[0] == "accepted"

    # ---- 重启：用同一数据库新建服务，状态延续 ----
    conn2 = connect(db_path)
    svc2 = RebindService(conn2)
    loans2 = LoanService(conn2, svc2.mu)
    svc2.loans = loans2
    again = loans2.get_order(oid, lender)
    assert again["status"] == "closed"
    assert again["closure"]["custody"] and loans2.is_book_loaned(b1) is False
    assert loans2.get_order(o3, lender)["status"] == "open"
    # 重启后继续办理 o3：把 b2/b3 经 venue_a 送回出借馆后结案
    up2 = lambda no, upl, frm, to, items: loans2.upload_handover(
        o3, no, {"from_id": frm, "to_id": to,
                 "items": [{"book_id": b, "prev_handover_no": p} for b, p in items]}, upl)
    up2("D1", carrier, carrier, venue_a, [(b2, "C1"), (b3, "C1")])
    up2("D1", venue_a, carrier, venue_a, [(b3, "C1"), (b2, "C1")])
    up2("D2", venue_a, venue_a, lender, [(b2, "D1"), (b3, "D1")])
    up2("D2", lender, venue_a, lender, [(b2, "D1"), (b3, "D1")])
    loans2.close_order(o3, lender)
    assert loans2.get_order(o3, lender)["status"] == "closed"

    print("借展对账服务层自检全部通过。")


if __name__ == "__main__":
    main()
