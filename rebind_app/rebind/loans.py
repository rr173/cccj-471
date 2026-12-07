"""借展交接对账业务层。

模型：
- 出借馆（lender）就已建档的书开立借展单，登记本次全部保管方；开单即占用这些书，
  结案才一次性释放。占用期间不得再开单，也不得走馆内拆出接口开始新拆修。
- 每个交接号由交出方、接收方各上传一份记录（双方、整批清单、每册直接前序交接号，
  起点用 "START"）。两份内容一致才构成双边一致记录；单方/内容不符只留痕，不移交任何书。
- 对账每次全量重算（幂等、与补传顺序无关）：
  双边一致且未作废 → 结构校验（前序存在/未作废/含该册/接收方=交出方/起点交出方=出借馆）
  → 同前序冲突检测（整批记冲突）→ 自起点按前序链整批采信（缺失/环/作废/冲突接不上不跳过）。
- 出借馆可作废误报交接号（保留原记录与原因），补报用新号。
- 每册都实际交出并回到出借馆、且全单无等待/冲突记录时方可结案，保存快照并释放占用。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from .service import ServiceError

START = "START"


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class LoanService:
    def __init__(self, conn, mu):
        self.conn = conn
        self.mu = mu  # 与 RebindService 共享同一把锁，保证开单/拆出/补传/作废/结案串行化

    # ---------------- 基础读取 ----------------
    def _custodian_row(self, custodian_id):
        row = self.conn.execute(
            "SELECT * FROM loan_custodians WHERE id=?", (custodian_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "custodian_not_found", f"保管方 {custodian_id} 不存在")
        return row

    def _custodian_by_name(self, name):
        return self.conn.execute(
            "SELECT * FROM loan_custodians WHERE name=?", (name,)).fetchone()

    def _order_row(self, order_id):
        row = self.conn.execute(
            "SELECT * FROM loan_orders WHERE id=?", (order_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "loan_order_not_found", f"借展单 {order_id} 不存在")
        return row

    def _order_book_ids(self, order_id):
        return [r["book_id"] for r in self.conn.execute(
            "SELECT book_id FROM loan_order_books WHERE order_id=? ORDER BY id", (order_id,))]

    def _order_custodian_ids(self, order_id):
        return {r["custodian_id"] for r in self.conn.execute(
            "SELECT custodian_id FROM loan_order_custodians WHERE order_id=?", (order_id,))}

    def is_book_loaned(self, book_id):
        """该书是否处于任一未结案借展单的占用中。"""
        row = self.conn.execute(
            "SELECT 1 FROM loan_order_books ob"
            " JOIN loan_orders o ON o.id=ob.order_id"
            " WHERE ob.book_id=? AND o.status='open' LIMIT 1", (book_id,)).fetchone()
        return row is not None

    # ---------------- 保管方建档 ----------------
    def register_custodian(self, spec):
        with self.mu:
            name = (spec or {}).get("name")
            if not name or not isinstance(name, str):
                raise ServiceError(400, "name_required", "须给出保管方名称 name")
            existing = self._custodian_by_name(name)
            if existing is not None:  # 同名重送取回原登记
                return {"custodian_id": existing["id"], "name": existing["name"],
                        "created_at": existing["created_at"], "replayed": True}
            cur = self.conn.execute(
                "INSERT INTO loan_custodians(name, created_at) VALUES (?,?)", (name, _now()))
            self.conn.commit()
            row = self.conn.execute(
                "SELECT * FROM loan_custodians WHERE id=?", (cur.lastrowid,)).fetchone()
            return {"custodian_id": row["id"], "name": row["name"],
                    "created_at": row["created_at"], "replayed": False}

    def list_custodians(self):
        with self.mu:
            rows = self.conn.execute(
                "SELECT * FROM loan_custodians ORDER BY id").fetchall()
            return {"custodians": [dict(r) for r in rows]}

    # ---------------- 开单 ----------------
    def create_order(self, spec, party_id):
        with self.mu:
            lender = self._custodian_row(party_id)  # 持 X-Party-Id 者即出借馆
            book_ids = (spec or {}).get("books") or []
            if not isinstance(book_ids, list) or not book_ids:
                raise ServiceError(400, "books_required", "借展单须含至少一册书 books")
            if len(set(book_ids)) != len(book_ids):
                raise ServiceError(400, "duplicate_book", "书单内书号重复")
            custodian_ids = spec.get("custodians") or []
            if not isinstance(custodian_ids, list) or not custodian_ids:
                raise ServiceError(400, "custodians_required", "须登记本次参与的保管方")
            custodian_ids = list(dict.fromkeys(custodian_ids))
            for cid in custodian_ids:
                self._custodian_row(cid)
            if lender["id"] not in custodian_ids:
                raise ServiceError(400, "lender_must_be_custodian",
                                   "出借馆必须是单内登记的保管方之一")

            blocked = []
            not_in_place = []
            for bid in book_ids:
                brow = self.conn.execute(
                    "SELECT * FROM books WHERE id=?", (bid,)).fetchone()
                if brow is None:
                    raise ServiceError(404, "book_not_found", f"书 {bid} 未建档")
                # 只有所有指定书的折叶都还在书内才能开单
                objs = self.conn.execute(
                    "SELECT barcode, state FROM objects WHERE book_id=?", (bid,)).fetchall()
                if not objs:
                    not_in_place.append({"book_id": bid, "out_objects": []})
                elif any(o["state"] != "in_place" for o in objs):
                    not_in_place.append({
                        "book_id": bid,
                        "out_objects": [o["barcode"] for o in objs if o["state"] != "in_place"]})
                if self.is_book_loaned(bid):
                    blocked.append(bid)
            if not_in_place:
                raise ServiceError(422, "leaves_not_all_in_place",
                                   "只有所有指定书的折叶都还在书内（in_place）才能开单",
                                   {"books": not_in_place})
            if blocked:
                raise ServiceError(409, "book_already_on_loan",
                                   "借展期间同一本书不能再开借展单", {"books": blocked})

            cur = self.conn.execute(
                "INSERT INTO loan_orders(lender_id, status, note, created_at) VALUES (?,?,?,?)",
                (lender["id"], "open", (spec.get("note") or ""), _now()))
            order_id = cur.lastrowid
            for bid in book_ids:
                self.conn.execute(
                    "INSERT INTO loan_order_books(order_id, book_id) VALUES (?,?)", (order_id, bid))
            for cid in custodian_ids:
                self.conn.execute(
                    "INSERT INTO loan_order_custodians(order_id, custodian_id, is_lender)"
                    " VALUES (?,?,?)", (order_id, cid, 1 if cid == lender["id"] else 0))
            self.conn.commit()
            return self.get_order(order_id, party_id, created=True)

    # ---------------- 交接记录上传 ----------------
    def _validate_items(self, order_id, items, order_book_ids):
        if not isinstance(items, list) or not items:
            raise ServiceError(400, "items_required", "交接记录须含整批书清单 items")
        norm = []
        seen = set()
        for it in items:
            if not isinstance(it, dict):
                raise ServiceError(400, "bad_item", "每个清单项须为对象")
            bid = it.get("book_id")
            prev = it.get("prev_handover_no")
            if not isinstance(bid, int):
                raise ServiceError(400, "bad_item", "book_id 须为整数")
            if bid not in order_book_ids:
                raise ServiceError(422, "book_not_in_order", f"书 {bid} 不在本借展单清单内")
            if bid in seen:
                raise ServiceError(400, "duplicate_book", f"书 {bid} 在清单中重复")
            if not isinstance(prev, str) or not prev:
                raise ServiceError(400, "bad_prev", "每册须给出直接前序交接号（起点用 START）")
            seen.add(bid)
            norm.append({"book_id": bid, "prev_handover_no": prev})
        norm.sort(key=lambda x: x["book_id"])  # 书单顺序不影响对账
        return norm

    def _canonical_payload(self, from_id, to_id, norm_items):
        return json.dumps(
            {"from_id": from_id, "to_id": to_id,
             "items": [{"book_id": x["book_id"], "prev_handover_no": x["prev_handover_no"]}
                       for x in norm_items]},
            ensure_ascii=False, sort_keys=True)

    def upload_handover(self, order_id, handover_no, spec, party_id):
        with self.mu:
            order = self._order_row(order_id)
            uploader = self._custodian_row(party_id)
            if not isinstance(handover_no, str) or not handover_no:
                raise ServiceError(400, "handover_no_required", "须给出交接号 handover_no")

            from_id = (spec or {}).get("from_id")
            to_id = spec.get("to_id")
            if not isinstance(from_id, int) or not isinstance(to_id, int):
                raise ServiceError(400, "bad_parties", "须给出整数 from_id / to_id")
            order_custs = self._order_custodian_ids(order_id)
            if from_id not in order_custs or to_id not in order_custs:
                raise ServiceError(422, "party_not_in_order",
                                   "交出方和接收方必须是本单登记的保管方")
            if from_id == to_id:
                raise ServiceError(400, "same_party", "交出方和接收方必须是不同保管方")
            if uploader["id"] not in (from_id, to_id):
                raise ServiceError(403, "uploader_not_party",
                                   "只有该交接的交出方或接收方可以上传本号记录")

            order_books = self._order_book_ids(order_id)
            norm_items = self._validate_items(order_id, spec.get("items"), order_books)
            canonical = self._canonical_payload(from_id, to_id, norm_items)

            hv = self.conn.execute(
                "SELECT * FROM loan_handovers WHERE order_id=? AND handover_no=?",
                (order_id, handover_no)).fetchone()
            replayed = False
            new_handover = hv is None
            if hv is not None:
                if hv["voided"]:
                    raise ServiceError(409, "handover_voided",
                                       "该交接号已作废，补报请使用新号")
                mine = self.conn.execute(
                    "SELECT * FROM loan_handover_records WHERE handover_id=? AND uploader_id=?",
                    (hv["id"], uploader["id"])).fetchone()
                if mine is not None:
                    # 原样重送取回同一登记结果；同一方不能用重送改写内容
                    if mine["payload_json"] == canonical:
                        replayed = True
                    else:
                        raise ServiceError(409, "record_conflict",
                                           "同一方不能用重送改写已登记的交接内容")
                else:
                    # 第二份记录只能由该号登记的另一方上传
                    other = self.conn.execute(
                        "SELECT * FROM loan_handover_records WHERE handover_id=?",
                        (hv["id"],)).fetchone()
                    if uploader["id"] not in (other["from_id"], other["to_id"]) \
                            or uploader["id"] == other["uploader_id"]:
                        raise ServiceError(403, "uploader_not_party",
                                           "上传方不是该交接号登记的交出/接收另一方")
            else:
                if order["status"] == "closed":
                    raise ServiceError(409, "order_closed",
                                       "借展单已结案，新记录不能再改动该单（原样重送除外）")
                cur = self.conn.execute(
                    "INSERT INTO loan_handovers(order_id, handover_no, created_at)"
                    " VALUES (?,?,?)", (order_id, handover_no, _now()))
                hv = self.conn.execute(
                    "SELECT * FROM loan_handovers WHERE id=?", (cur.lastrowid,)).fetchone()

            existing = self.conn.execute(
                "SELECT 1 FROM loan_handover_records WHERE handover_id=? AND uploader_id=?",
                (hv["id"], uploader["id"])).fetchone()
            if existing is None:
                self.conn.execute(
                    "INSERT INTO loan_handover_records(handover_id, uploader_id, from_id, to_id,"
                    " payload_json, created_at) VALUES (?,?,?,?,?,?)",
                    (hv["id"], uploader["id"], from_id, to_id, canonical, _now()))
                # 清单按交接号存一份（首份记录的声明）；双方不一致由 payload 比对标记
                if new_handover:
                    for it in norm_items:
                        self.conn.execute(
                            "INSERT INTO loan_handover_items(handover_id, book_id, prev_handover_no)"
                            " VALUES (?,?,?)", (hv["id"], it["book_id"], it["prev_handover_no"]))

            recon = self._reconcile(order_id)
            self.conn.commit()
            out = recon["handovers"][handover_no]
            out["handover_no"] = handover_no
            out["replayed"] = replayed
            return out

    # ---------------- 作废 ----------------
    def void_handover(self, order_id, handover_no, spec, party_id):
        with self.mu:
            order = self._order_row(order_id)
            lender = self._custodian_row(party_id)
            if order["status"] == "closed":
                raise ServiceError(409, "order_closed", "借展单已结案，不能再作废记录")
            if lender["id"] != order["lender_id"]:
                raise ServiceError(403, "only_lender_voids", "只有出借馆可以作废交接号")
            reason = (spec or {}).get("reason")
            if not reason:
                raise ServiceError(400, "reason_required", "作废须给出原因 reason")
            hv = self.conn.execute(
                "SELECT * FROM loan_handovers WHERE order_id=? AND handover_no=?",
                (order_id, handover_no)).fetchone()
            if hv is None:
                raise ServiceError(404, "handover_not_found", f"交接号 {handover_no} 不存在")
            if hv["voided"]:
                raise ServiceError(409, "already_voided", "该交接号已作废")
            self.conn.execute(
                "UPDATE loan_handovers SET voided=1, void_reason=?, voided_at=? WHERE id=?",
                (reason, _now(), hv["id"]))
            recon = self._reconcile(order_id)
            self.conn.commit()
            out = recon["handovers"][handover_no]
            out["handover_no"] = handover_no
            return out

    # ---------------- 对账引擎（全量重算） ----------------
    def _reconcile(self, order_id):
        order = self._order_row(order_id)
        lender_id = order["lender_id"]
        order_books = self._order_book_ids(order_id)

        names = {r["id"]: r["name"] for r in self.conn.execute(
            "SELECT id, name FROM loan_custodians").fetchall()}

        hs = self.conn.execute(
            "SELECT * FROM loan_handovers WHERE order_id=? ORDER BY id", (order_id,)).fetchall()
        records_of = {}
        items_of = {}
        for h in hs:
            records_of[h["handover_no"]] = self.conn.execute(
                "SELECT * FROM loan_handover_records WHERE handover_id=? ORDER BY id",
                (h["id"],)).fetchall()
            items_of[h["handover_no"]] = [dict(r) for r in self.conn.execute(
                "SELECT book_id, prev_handover_no FROM loan_handover_items"
                " WHERE handover_id=? ORDER BY book_id", (h["id"],)).fetchall()]
        h_by_no = {h["handover_no"]: h for h in hs}

        # 1) 双边一致：恰好两份、上传方恰为登记的交出/接收双方、规范化内容完全相同
        bilateral = set()
        mismatch = {}
        for no, h in h_by_no.items():
            if h["voided"]:
                continue
            recs = records_of[no]
            if len(recs) == 2:
                r1, r2 = recs
                if {r1["uploader_id"], r2["uploader_id"]} == {r1["from_id"], r1["to_id"]} \
                        and r1["payload_json"] == r2["payload_json"]:
                    bilateral.add(no)
                else:
                    mismatch[no] = "content_mismatch"
            elif len(recs) == 1:
                mismatch[no] = "single_party"

        eligible = set(bilateral)

        # 2) 冲突：两条合格记录为任意一册引用同一个前序 → 两个整批都记冲突
        refs = {}  # (book_id, prev_no) -> [handover_no]
        for no in eligible:
            for it in items_of[no]:
                refs.setdefault((it["book_id"], it["prev_handover_no"]), []).append(no)
        conflicted = set()
        conflict_detail = {}
        for (_bid, _prev), nos in refs.items():
            if len(nos) > 1:
                for no in nos:
                    conflicted.add(no)
                    conflict_detail.setdefault(no, []).append(
                        {"book_id": _bid, "prev_handover_no": _prev,
                         "competing_handovers": sorted(nos)})

        # 3) 前序结构校验（缺失/作废/不含该册/前序接收方≠本次交出方/起点交出方非出借馆）
        invalid = {}
        for no in eligible:
            sender = records_of[no][0]["from_id"]
            for it in items_of[no]:
                bid, prev_no = it["book_id"], it["prev_handover_no"]
                if prev_no == START:
                    if sender != lender_id:
                        invalid.setdefault(no, []).append(
                            {"book_id": bid, "prev_handover_no": START,
                             "reason": "start_not_from_lender"})
                    continue
                prev = h_by_no.get(prev_no)
                if prev is None:
                    invalid.setdefault(no, []).append(
                        {"book_id": bid, "prev_handover_no": prev_no, "reason": "missing"})
                elif prev["voided"]:
                    invalid.setdefault(no, []).append(
                        {"book_id": bid, "prev_handover_no": prev_no, "reason": "voided"})
                else:
                    if bid not in {x["book_id"] for x in items_of[prev_no]}:
                        invalid.setdefault(no, []).append(
                            {"book_id": bid, "prev_handover_no": prev_no,
                             "reason": "prev_missing_book"})
                        continue
                    if records_of[prev_no][0]["to_id"] != sender:
                        invalid.setdefault(no, []).append(
                            {"book_id": bid, "prev_handover_no": prev_no,
                             "reason": "receiver_mismatch",
                             "prev_receiver_id": records_of[prev_no][0]["to_id"],
                             "sender_id": sender})

        # 4) 自起点按前序链整批采信：每册前序须是其当前最后已采信交接，或尚未使用的起点。
        #    冲突/结构不合格不参与；环中的记录前序永远不会被采信，自然悬空（不跳过前序）。
        accepted = set()
        used_starts = set()
        progress = True
        while progress:
            progress = False
            for no in sorted(eligible):
                if no in accepted or no in conflicted or no in invalid:
                    continue
                ok = True
                for it in items_of[no]:
                    bid, prev_no = it["book_id"], it["prev_handover_no"]
                    if prev_no == START:
                        if (bid, START) in used_starts:
                            ok = False
                            break
                    elif prev_no not in accepted:
                        ok = False  # 前序未采信（含环）
                        break
                if ok:
                    accepted.add(no)
                    for it in items_of[no]:
                        if it["prev_handover_no"] == START:
                            used_starts.add((it["book_id"], START))
                    progress = True

        # 5) 各册最后可确认保管方：沿已采信链（按交接号入库顺序）推进
        custody = {}
        for bid in order_books:
            custody[bid] = {"custodian_id": lender_id,
                            "custodian": names.get(lender_id),
                            "handover_no": START, "accepted_seq": []}
        for no in sorted(accepted, key=lambda x: h_by_no[x]["id"]):
            recv = records_of[no][0]["to_id"]
            for it in items_of[no]:
                custody[it["book_id"]] = {
                    "custodian_id": recv, "custodian": names.get(recv),
                    "handover_no": no,
                    "accepted_seq": custody[it["book_id"]]["accepted_seq"] + [no]}

        # 6) 组装每个交接号的状态视图
        handovers = {}
        counts = {"accepted": 0, "conflict": 0, "voided": 0, "pending": 0}
        for no, h in h_by_no.items():
            if h["voided"]:
                status, reason = "voided", None
            elif no in conflicted:
                status, reason = "conflict", "predecessor_conflict"
            elif no in accepted:
                status, reason = "accepted", None
            else:
                status = "pending"
                if no in mismatch:
                    reason = mismatch[no]
                elif no in invalid:
                    reason = "broken_predecessor"
                else:
                    reason = "awaiting_predecessor"
            counts[status] += 1
            handovers[no] = {
                "handover_no": no,
                "status": status,
                "status_reason": reason,
                "void_reason": h["void_reason"] or None,
                "voided_at": h["voided_at"],
                "bilateral": no in bilateral,
                "conflicts": conflict_detail.get(no, []),
                "broken": invalid.get(no, []),
                "records": [self._record_view(r, names, items_of[no])
                            for r in records_of[no]],
            }

        return {
            "order_id": order_id,
            "status": order["status"],
            "counts": counts,
            "handovers": handovers,
            "custody": [{"book_id": bid, **custody[bid]} for bid in order_books],
        }

    def _record_view(self, record, names, items):
        return {
            "uploader_id": record["uploader_id"],
            "uploader": names.get(record["uploader_id"]),
            "from_id": record["from_id"], "from": names.get(record["from_id"]),
            "to_id": record["to_id"], "to": names.get(record["to_id"]),
            "items": items,
            "created_at": record["created_at"],
        }

    # ---------------- 查询 ----------------
    def list_orders(self, party_id=None):
        with self.mu:
            if party_id is not None:
                self._custodian_row(party_id)
            rows = self.conn.execute(
                "SELECT id FROM loan_orders ORDER BY id").fetchall()
            return {"orders": [{"order_id": r["id"],
                                "status": self._order_row(r["id"])["status"]} for r in rows]}

    def get_order(self, order_id, party_id=None, created=False):
        with self.mu:
            order = self._order_row(order_id)
            if party_id is not None:
                self._custodian_row(party_id)
            lender = self._custodian_row(order["lender_id"])
            recon = self._reconcile(order_id)

            blockers = []
            for c in recon["custody"]:
                if not c["accepted_seq"]:
                    blockers.append({"book_id": c["book_id"],
                                     "reason": "book_never_transferred"})
                elif c["custodian_id"] != lender["id"]:
                    blockers.append({"book_id": c["book_id"],
                                     "reason": "not_back_at_lender",
                                     "custodian": c["custodian"]})
            if recon["counts"]["conflict"]:
                blockers.append({"reason": "conflicted_handovers",
                                 "handovers": sorted(
                                     n for n, v in recon["handovers"].items()
                                     if v["status"] == "conflict")})
            if recon["counts"]["pending"]:
                blockers.append({"reason": "pending_handovers",
                                 "handovers": sorted(
                                     n for n, v in recon["handovers"].items()
                                     if v["status"] == "pending")})
            can_close = not blockers

            cust_rows = self.conn.execute(
                "SELECT c.id, c.name, oc.is_lender FROM loan_order_custodians oc"
                " JOIN loan_custodians c ON c.id=oc.custodian_id"
                " WHERE oc.order_id=? ORDER BY c.id", (order_id,)).fetchall()
            no_order = [r["handover_no"] for r in self.conn.execute(
                "SELECT handover_no FROM loan_handovers WHERE order_id=? ORDER BY id",
                (order_id,)).fetchall()]
            out = {
                "order_id": order_id,
                "status": order["status"],
                "note": order["note"],
                "created_at": order["created_at"],
                "closed_at": order["closed_at"],
                "lender": {"custodian_id": lender["id"], "name": lender["name"]},
                "custodians": [{"custodian_id": r["id"], "name": r["name"],
                                "is_lender": bool(r["is_lender"])} for r in cust_rows],
                "books": [{"book_id": b} for b in self._order_book_ids(order_id)],
                "reconciliation": {
                    "counts": recon["counts"],
                    "can_close": can_close,
                    "close_blockers": blockers,
                    "custody": recon["custody"],
                    "handovers": [recon["handovers"][n] for n in no_order],
                },
            }
            closure = self.conn.execute(
                "SELECT * FROM loan_order_closures WHERE order_id=?", (order_id,)).fetchone()
            if closure is not None:
                out["closure"] = json.loads(closure["result_json"])
            if created:
                out["created"] = True
            return out

    # ---------------- 结案 ----------------
    def close_order(self, order_id, party_id):
        with self.mu:
            order = self._order_row(order_id)
            lender = self._custodian_row(party_id)
            if lender["id"] != order["lender_id"]:
                raise ServiceError(403, "only_lender_closes", "只有出借馆可以结案")
            if order["status"] == "closed":
                raise ServiceError(409, "order_closed", "借展单已结案")
            view = self.get_order(order_id, party_id)
            if not view["reconciliation"]["can_close"]:
                raise ServiceError(422, "close_preconditions_unmet",
                                   "尚有书未回出借馆，或仍有等待/冲突的记录，不能结案",
                                   {"blockers": view["reconciliation"]["close_blockers"]})
            snapshot = {
                "closed_at": _now(),
                "counts": view["reconciliation"]["counts"],
                "custody": view["reconciliation"]["custody"],
                "handovers": view["reconciliation"]["handovers"],
            }
            self.conn.execute(
                "INSERT INTO loan_order_closures(order_id, result_json, created_at)"
                " VALUES (?,?,?)", (order_id, json.dumps(snapshot, ensure_ascii=False),
                                    snapshot["closed_at"]))
            self.conn.execute(
                "UPDATE loan_orders SET status='closed', closed_at=?, close_result_json=?"
                " WHERE id=?",
                (snapshot["closed_at"], json.dumps(snapshot, ensure_ascii=False), order_id))
            self.conn.commit()  # 一次释放全单的馆藏占用（status=closed 即解除占用）
            return self.get_order(order_id, party_id)
