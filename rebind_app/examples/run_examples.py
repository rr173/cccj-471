#!/usr/bin/env python3
"""可运行本地例子：多帖、双叶转向、实装后订正。

在本仓库根目录运行：
    python3 examples/run_examples.py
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

from rebind.db import connect          # noqa: E402
from rebind.server import make_handler  # noqa: E402
from rebind.service import RebindService  # noqa: E402


# ---------------- 最小 HTTP 客户端 ----------------
class Client:
    def __init__(self, base):
        self.base = base

    def call(self, method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def get(self, path):
        return self.call("GET", path)

    def post(self, path, body):
        return self.call("POST", path, body)


def banner(text):
    print("\n" + "=" * 72)
    print(text)
    print("=" * 72)


def show(title, status, payload, keys=None):
    print(f"\n--- {title}  [HTTP {status}]")
    if keys:
        payload = {k: payload.get(k) for k in keys}
    print(json.dumps(payload, ensure_ascii=False, indent=2))


# ---------------- 例一：多帖 ----------------
def scenario_multi_fascicle(c):
    banner("例一：多帖书 —— 同一物更正、补证排除候选、回执幂等、两位装订师占位")
    spec = {
        "title": "例一·多帖手稿（两帖：2 层 + 1 层）",
        "fascicles": [{"seq": 1, "layers": 2}, {"seq": 2, "layers": 1}],
        # B 被误登记为两个条码 B 与 B-dup（同一实物两种条码）
        "objects": ["A", "B", "B-dup", "C"],
        "allowed_orders": [
            {"fascicle_seq": 1, "layers": ["A", "B-dup"]},
            {"fascicle_seq": 1, "layers": ["B-dup", "A"]},
            {"fascicle_seq": 2, "layers": ["C"]},
        ],
        "evidence": [
            {"source": "original_inspection",
             "note": "原装检查：帖1 读位1 是 A 的第一叶正面",
             "candidates": [{"object": "A", "leaf": "leaf1", "side": "recto",
                             "fascicle_seq": 1, "position": 1}]},
        ],
    }
    st, book = c.post("/books", spec)
    bid = book["id"]
    show("建档（B 被重复登记 → 每个实物无法恰好出现一次）→ 待查", st, book,
         keys=["id", "status", "status_label", "interpretation_count"])

    st, r = c.post(f"/books/{bid}/merges", {"duplicate": "B-dup", "canonical": "B"})
    show("同一物更正：B-dup 并入 B", st, r,
         keys=["status", "status_label", "interpretation_count"])

    st, r = c.post(f"/books/{bid}/evidence", {
        "source": "disbinding",
        "note": "拆帖记录：帖1 读位5 是 B 的第二叶正面（B 为内层正常朝向）",
        "candidates": [{"object": "B", "leaf": "leaf2", "side": "recto",
                        "fascicle_seq": 1, "position": 5}]})
    show("补证一（排除 B 的翻折候选）", st, r, keys=["status_label", "interpretation_count"])

    st, r = c.post(f"/books/{bid}/evidence", {
        "source": "original_inspection",
        "note": "原装检查：帖2 读位2 是 C 的第一叶反面（C 正常朝向）",
        "candidates": [{"object": "C", "leaf": "leaf1", "side": "verso",
                        "fascicle_seq": 2, "position": 2}]})
    show("补证二（排除 C 的翻折候选）→ 全部位置确定", st, r,
         keys=["status_label", "interpretation_count"])

    # 拆出修裱：记录实体与拆出位置
    st, r1 = c.post(f"/books/{bid}/removals", {
        "object": "B", "fascicle_seq": 1, "layer": 2, "orientation": "normal",
        "removed_by": "binder-zhang", "idempotency_key": "rm-B-001"})
    show("拆出 B 修裱 → 回执", st, r1,
         keys=["receipt_id", "object", "fascicle_seq", "layer", "orientation", "positions"])

    st, r1b = c.post(f"/books/{bid}/removals", {
        "object": "B", "fascicle_seq": 1, "layer": 2, "orientation": "normal",
        "removed_by": "binder-zhang", "idempotency_key": "rm-B-001"})
    show("重复同一拆出请求 → 取回原回执", st, r1b, keys=["receipt_id", "replayed"])
    assert r1b["receipt_id"] == r1["receipt_id"] and r1b["replayed"]

    st, r2 = c.post(f"/books/{bid}/removals", {
        "object": "C", "fascicle_seq": 2, "layer": 1, "orientation": "normal",
        "removed_by": "binder-li", "idempotency_key": "rm-C-001"})
    show("拆出 C 修裱 → 回执", st, r2, keys=["receipt_id", "object"])

    # 修裱站完成记录（各自可信）
    st, _ = c.post(f"/books/{bid}/repairs", {
        "object": "B", "station": "修裱站-1", "idempotency_key": "rp-B-001"})
    st, _ = c.post(f"/books/{bid}/repairs", {
        "object": "C", "station": "修裱站-1", "idempotency_key": "rp-C-001"})
    print("\n--- 修裱站完成记录：B、C 均已修好  [HTTP 201]")

    # 锁定：zhang 先锁 B；li 再锁同一归还位置 → 冲突
    st, lock_b = c.post(f"/books/{bid}/locks", {
        "binder": "binder-zhang", "placements": [{"object": "B"}]})
    show("zhang 锁定 B 的归还位置", st, lock_b)

    st, conflict = c.post(f"/books/{bid}/locks", {
        "binder": "binder-li", "placements": [{"object": "B"}]})
    show("li 试图占用同一归还位置 → 409", st, conflict)
    assert st == 409

    # 已确定的位置可分开处理：zhang 实装 B；li 另行锁定并实装 C
    st, inst_b = c.post(f"/books/{bid}/installations",
                        {"binder": "binder-zhang", "objects": ["B"]})
    show("zhang 实装 B", st, inst_b)
    st, lock_c = c.post(f"/books/{bid}/locks", {
        "binder": "binder-li", "placements": [{"object": "C"}]})
    show("li 锁定 C（与 B 分开处理）", st, lock_c)
    st, inst_c = c.post(f"/books/{bid}/installations",
                        {"binder": "binder-li", "objects": ["C"]})
    show("li 实装 C", st, inst_c)

    st, receipts = c.get(f"/books/{bid}/receipts")
    show("查询旧回执", st, receipts,
         keys=["receipts"])
    st, ret = c.get(f"/books/{bid}/returnable")
    show("当前剩余可归还安排（应已无剩余）", st, ret)
    assert ret["items"] == []
    return bid


# ---------------- 例二：双叶转向 ----------------
def scenario_fold_reversal(c):
    banner("例二：双叶转向 —— 书脊翻折反转同一双叶的内外读位")
    spec = {
        "title": "例二·单帖手稿（2 层）",
        "fascicles": [{"seq": 1, "layers": 2}],
        "objects": ["X", "Y"],
        "allowed_orders": [{"fascicle_seq": 1, "layers": ["X", "Y"]}],
        "evidence": [
            {"source": "original_inspection",
             "note": "原装检查：读位1 是 X 的第二叶正面 —— 书脊翻折，X 内外读位对调",
             "candidates": [{"object": "X", "leaf": "leaf2", "side": "recto",
                             "fascicle_seq": 1, "position": 1}]},
        ],
    }
    st, book = c.post("/books", spec)
    bid = book["id"]
    show("建档：X 被证据定为翻折；Y 朝向未定 → 2 个合规解释", st, book,
         keys=["id", "status_label", "interpretation_count"])

    st, interps = c.get(f"/books/{bid}/interpretations")
    show("当前合规解释（注意 X 的内外读位已反转：leaf2 在 1/2，leaf1 在 7/8）",
         st, interps)

    # 拆出并修好 X、Y
    for obj, key in (("X", "rm-X-001"), ("Y", "rm-Y-001")):
        c.post(f"/books/{bid}/removals", {
            "object": obj, "fascicle_seq": 1, "layer": 1 if obj == "X" else 2,
            "orientation": "flipped" if obj == "X" else "normal",
            "removed_by": "binder-zhang", "idempotency_key": key})
        c.post(f"/books/{bid}/repairs", {
            "object": obj, "station": "修裱站-2", "idempotency_key": "rp-" + obj})
    print("\n--- X、Y 均已拆出并修好  [HTTP 201]")

    st, bad = c.post(f"/books/{bid}/locks", {
        "binder": "binder-zhang", "placements": [{"object": "Y"}]})
    show("Y 朝向未确定 → 锁定被拒（附当前候选）", st, bad)
    assert st == 422

    st, r = c.post(f"/books/{bid}/evidence", {
        "source": "disbinding",
        "note": "拆帖记录：读位3 是 Y 的第一叶正面（Y 正常朝向）",
        "candidates": [{"object": "Y", "leaf": "leaf1", "side": "recto",
                        "fascicle_seq": 1, "position": 3}]})
    show("补证排除 Y 的翻折候选 → 只剩 1 个合规解释", st, r,
         keys=["status_label", "interpretation_count"])

    st, locks = c.post(f"/books/{bid}/locks", {
        "binder": "binder-zhang", "placements": [{"object": "X"}, {"object": "Y"}]})
    show("X（翻折）与 Y（正常）均可锁定", st, locks)

    st, inst = c.post(f"/books/{bid}/installations",
                      {"binder": "binder-zhang", "objects": ["X", "Y"]})
    show("实装 X、Y", st, inst)
    return bid


# ---------------- 例三：实装后订正 ----------------
def scenario_post_install_correction(c):
    banner("例三：实装后订正 —— 解锁未实装、实装不自动拆、矛盾待查")
    spec = {
        "title": "例三·两帖各 1 层",
        "fascicles": [{"seq": 1, "layers": 1}, {"seq": 2, "layers": 1}],
        "objects": ["D", "E"],
        "allowed_orders": [
            {"fascicle_seq": 1, "layers": ["D"]},
            {"fascicle_seq": 2, "layers": ["E"]},
        ],
        "evidence": [
            {"source": "original_inspection", "note": "帖1 读位1 是 D 的第一叶正面",
             "candidates": [{"object": "D", "leaf": "leaf1", "side": "recto",
                             "fascicle_seq": 1, "position": 1}]},
            {"source": "original_inspection", "note": "帖2 读位1 是 E 的第一叶正面",
             "candidates": [{"object": "E", "leaf": "leaf1", "side": "recto",
                             "fascicle_seq": 2, "position": 1}]},
        ],
    }
    st, book = c.post("/books", spec)
    bid = book["id"]
    show("建档：D、E 均确定为正常朝向", st, book,
         keys=["id", "status_label", "interpretation_count"])

    for obj, fs in (("D", 1), ("E", 2)):
        c.post(f"/books/{bid}/removals", {
            "object": obj, "fascicle_seq": fs, "layer": 1, "orientation": "normal",
            "removed_by": "binder-zhang", "idempotency_key": f"rm-{obj}-001"})
        c.post(f"/books/{bid}/repairs", {
            "object": obj, "station": "修裱站-1", "idempotency_key": f"rp-{obj}-001"})
    st, _ = c.post(f"/books/{bid}/locks", {
        "binder": "binder-zhang", "placements": [{"object": "D"}, {"object": "E"}]})
    st, _ = c.post(f"/books/{bid}/installations",
                   {"binder": "binder-zhang", "objects": ["D"]})
    print("\n--- D 已实装；E 已锁定但未实装  [HTTP 201]")

    # 订正一：E 的证据改为翻折 → 影响已锁未实装的 E → 解除该锁
    st, ev_list = c.get(f"/books/{bid}/evidence")
    ev_by_note = {e["note"]: e for e in ev_list["evidence"]}
    e_d = next(e for e in ev_list["evidence"] if "D 的第一叶" in e["note"])
    e_e = next(e for e in ev_list["evidence"] if "E 的第一叶" in e["note"])

    st, corr = c.post(f"/books/{bid}/evidence/{e_e['evidence_id']}/corrections", {
        "remove": [e_e["candidates"][0]["candidate_id"]],
        "add": [{"object": "E", "leaf": "leaf2", "side": "recto",
                 "fascicle_seq": 2, "position": 1}]})
    show("订正 E 的证据（改为第二叶正面在读位1，即翻折）→ 解除 E 的未实装锁",
         st, corr, keys=["status_label", "interpretation_count", "released_locks"])
    assert corr["released_locks"], "E 的未实装锁应被解除"

    # 订正二：D 的证据改为翻折 → D 已实装，不得自动拆掉 → 标人核
    st, corr2 = c.post(f"/books/{bid}/evidence/{e_d['evidence_id']}/corrections", {
        "remove": [e_d["candidates"][0]["candidate_id"]],
        "add": [{"object": "D", "leaf": "leaf2", "side": "recto",
                 "fascicle_seq": 1, "position": 1}]})
    show("订正 D 的证据（同样应为翻折）→ D 已实装，不自动拆", st, corr2,
         keys=["status_label", "interpretation_count"])

    st, review = c.get(f"/books/{bid}/review")
    show("需人核对的实装位置与当前允许候选", st, review)
    assert review["needs_human_review"], "D 应被标记需人核对"

    # 矛盾：补一条不可能成立的证据 → 待查，不选任一解释
    st, bad = c.post(f"/books/{bid}/evidence", {
        "source": "other",
        "note": "误录：称读位1 是 D 的第一叶反面（读位1 只会是正面）",
        "candidates": [{"object": "D", "leaf": "leaf1", "side": "verso",
                        "fascicle_seq": 1, "position": 1}]})
    show("补入矛盾证据 → 待查", st, bad, keys=["status", "status_label", "interpretation_count"])
    assert bad["status"] == "pending"

    st, ret = c.get(f"/books/{bid}/returnable")
    show("待查期间的可归还安排（不选任一解释）", st, ret,
         keys=["status_label", "note"])

    # 订正掉矛盾证据 → 恢复（同一订正中移除误录候选、补入与当前解释一致的候选）
    bad_eid = bad["evidence_id"]
    st, ev_now = c.get(f"/books/{bid}/evidence")
    bad_ev = next(e for e in ev_now["evidence"] if e["evidence_id"] == bad_eid)
    st, fixed = c.post(f"/books/{bid}/evidence/{bad_eid}/corrections", {
        "remove": [bad_ev["candidates"][0]["candidate_id"]],
        "add": [{"object": "D", "leaf": "leaf2", "side": "verso",
                 "fascicle_seq": 1, "position": 2}]})
    show("订正误录证据（移除矛盾候选）→ 恢复正常", st, fixed,
         keys=["status_label", "interpretation_count"])
    assert fixed["status"] == "ok"

    st, review2 = c.get(f"/books/{bid}/review")
    show("人核清单仍在（实装叶始终不自动拆）", st, review2)
    return bid


def main():
    db_path = os.path.join(tempfile.mkdtemp(prefix="rebind-demo-"), "demo.db")
    service = RebindService(connect(db_path))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    print(f"本地服务已启动: http://127.0.0.1:{port}  (db={db_path})")

    c = Client(f"http://127.0.0.1:{port}")
    try:
        scenario_multi_fascicle(c)
        scenario_fold_reversal(c)
        scenario_post_install_correction(c)
    finally:
        httpd.shutdown()
        httpd.server_close()
    print("\n全部示例运行完毕。")


if __name__ == "__main__":
    main()
