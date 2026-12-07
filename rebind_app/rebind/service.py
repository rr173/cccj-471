"""业务服务层：建档、同一物更正、证据维护、拆帖/修裱/锁定/实装工作流。"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone

from . import solver

LEAVES = solver.LEAVES
SIDES = solver.SIDES
ORIENTATIONS = solver.ORIENTATIONS

STATE_RANK = {"in_place": 0, "out_for_repair": 1, "repaired": 2, "installed": 3}
STATUS_LABEL = {"ok": "正常", "pending": "待查"}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ServiceError(Exception):
    def __init__(self, status, code, message, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}

    def payload(self):
        return {"error": {"code": self.code, "message": self.message, "details": self.details}}


class RebindService:
    def __init__(self, conn):
        self.conn = conn
        self.mu = threading.RLock()
        self.loans = None  # 由装配层注入 LoanService（借展占用查询）

    # ---------------- 基础读取 ----------------
    def _book_row(self, book_id):
        row = self.conn.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "book_not_found", f"书 {book_id} 不存在")
        return row

    def _fascicle_rows(self, book_id):
        return self.conn.execute(
            "SELECT * FROM fascicles WHERE book_id=? ORDER BY seq", (book_id,)
        ).fetchall()

    def _object_rows(self, book_id):
        return self.conn.execute(
            "SELECT * FROM objects WHERE book_id=? ORDER BY id", (book_id,)
        ).fetchall()

    def _object_by_barcode(self, book_id, barcode):
        row = self.conn.execute(
            "SELECT * FROM objects WHERE book_id=? AND barcode=?", (book_id, barcode)
        ).fetchone()
        if row is None:
            raise ServiceError(404, "object_not_found", f"条码 {barcode!r} 在书 {book_id} 中未登记")
        return row

    def _fasc_by_seq(self, book_id):
        return {f["seq"]: f for f in self._fascicle_rows(book_id)}

    # ---------------- 视图 ----------------
    def _placement_view(self, fasc_row, layer, orientation):
        return {
            "fascicle_seq": fasc_row["seq"],
            "layer": layer,
            "orientation": orientation,
            "positions": solver.placement_positions(fasc_row["layers"], layer, orientation),
        }

    def _placement_view_by_fid(self, book_id, fascicle_id, layer, orientation):
        fasc = self.conn.execute(
            "SELECT * FROM fascicles WHERE book_id=? AND id=?", (book_id, fascicle_id)
        ).fetchone()
        return self._placement_view(fasc, layer, orientation)

    def _lock_view(self, lk):
        obj = self.conn.execute("SELECT * FROM objects WHERE id=?", (lk["object_id"],)).fetchone()
        view = {
            "lock_id": lk["id"],
            "object": obj["barcode"] if obj else lk["object_id"],
            "binder": lk["binder"],
            "status": lk["status"],
            "created_at": lk["created_at"],
        }
        view.update(self._placement_view_by_fid(lk["book_id"], lk["fascicle_id"], lk["layer"], lk["orientation"]))
        if lk["status"] == "released":
            view["released_reason"] = lk["released_reason"]
        return view

    # ---------------- 合规解释 ----------------
    def _load_interpretations(self, book_id):
        fasc_rows = self._fascicle_rows(book_id)
        fascicles = [{"id": f["id"], "layers": f["layers"]} for f in fasc_rows]

        orders = {}
        for o in self.conn.execute("SELECT * FROM allowed_orders WHERE book_id=?", (book_id,)).fetchall():
            items = self.conn.execute(
                "SELECT layer, object_id FROM allowed_order_items WHERE order_id=?", (o["id"],)
            ).fetchall()
            orders.setdefault(o["fascicle_id"], []).append({it["layer"]: it["object_id"] for it in items})

        object_ids = {o["id"] for o in self._object_rows(book_id)}

        evidence = []
        for ev in self.conn.execute("SELECT id FROM evidence WHERE book_id=? ORDER BY id", (book_id,)).fetchall():
            cands = [
                {
                    "object_id": c["object_id"], "leaf": c["leaf"], "side": c["side"],
                    "fascicle_id": c["fascicle_id"], "position": c["position"],
                }
                for c in self.conn.execute(
                    "SELECT * FROM evidence_candidates WHERE evidence_id=?", (ev["id"],)
                ).fetchall()
            ]
            evidence.append(cands)

        try:
            interps = solver.enumerate_interpretations(fascicles, orders, object_ids, evidence)
        except solver.TooManyInterpretations:
            raise ServiceError(422, "too_many_interpretations", "合规解释数量超出上限，请先补充证据缩小范围")
        return fasc_rows, interps

    def _recompute(self, book_id):
        """重算合规解释：维护待查状态；解除受影响的未实装锁（实装一律不动）。"""
        fasc_rows, interps = self._load_interpretations(book_id)
        status = "ok" if interps else "pending"
        self.conn.execute("UPDATE books SET status=? WHERE id=?", (status, book_id))

        placements = solver.placements_by_object(interps)
        released = []
        for lk in self.conn.execute(
            "SELECT * FROM locks WHERE book_id=? AND status='active'", (book_id,)
        ).fetchall():
            cur = placements.get(lk["object_id"], set())
            keep = status == "ok" and cur == {(lk["fascicle_id"], lk["layer"], lk["orientation"])}
            if not keep:
                reason = "evidence_pending" if status == "pending" else "placement_changed"
                self.conn.execute(
                    "UPDATE locks SET status='released', released_reason=?, updated_at=? WHERE id=?",
                    (reason, _now(), lk["id"]),
                )
                released.append(self._lock_view(self.conn.execute(
                    "SELECT * FROM locks WHERE id=?", (lk["id"],)).fetchone()))
        return status, interps, released

    # ---------------- 建档 ----------------
    def _validate_candidate(self, fasc_by_seq, obj_ids, c):
        if not isinstance(c, dict):
            raise ServiceError(400, "bad_candidate", "候选须为对象")
        barcode, leaf, side = c.get("object"), c.get("leaf"), c.get("side")
        fseq, pos = c.get("fascicle_seq"), c.get("position")
        if barcode not in obj_ids:
            raise ServiceError(400, "bad_candidate", f"候选引用了未登记的实物 {barcode!r}")
        if leaf not in LEAVES:
            raise ServiceError(400, "bad_candidate", f"leaf 须为 {LEAVES} 之一")
        if side not in SIDES:
            raise ServiceError(400, "bad_candidate", f"side 须为 {SIDES} 之一")
        fasc = fasc_by_seq.get(fseq)
        if fasc is None:
            raise ServiceError(400, "bad_candidate", f"候选引用了不存在的帖 seq={fseq}")
        if not isinstance(pos, int) or not (1 <= pos <= 4 * fasc["layers"]):
            raise ServiceError(400, "bad_candidate", f"读位 {pos} 超出帖 seq={fseq} 的范围 1..{4 * fasc['layers']}")
        return {
            "object_id": obj_ids[barcode], "leaf": leaf, "side": side,
            "fascicle_id": fasc["id"], "position": pos,
        }

    def create_book(self, spec):
        with self.mu:
            title = (spec or {}).get("title") or "未命名"
            fasc_specs = spec.get("fascicles") or []
            if not fasc_specs:
                raise ServiceError(400, "fascicles_required", "必须给出帖结构")
            seqs = set()
            for f in fasc_specs:
                seq, layers = f.get("seq"), f.get("layers")
                if not isinstance(seq, int) or seq < 1:
                    raise ServiceError(400, "bad_fascicle", "帖 seq 须为正整数")
                if seq in seqs:
                    raise ServiceError(400, "bad_fascicle", f"帖 seq={seq} 重复")
                if not isinstance(layers, int) or layers < 1:
                    raise ServiceError(400, "bad_fascicle", "每帖 layers 须为正整数")
                seqs.add(seq)

            barcodes = spec.get("objects") or []
            if not barcodes:
                raise ServiceError(400, "objects_required", "必须登记实物条码")
            if len(set(barcodes)) != len(barcodes):
                raise ServiceError(400, "duplicate_barcode", "实物条码重复")

            orders_spec = spec.get("allowed_orders") or []
            if not orders_spec:
                raise ServiceError(400, "orders_required", "必须给出允许的装配顺序")

            cur = self.conn.execute(
                "INSERT INTO books(title, status, created_at) VALUES (?,?,?)",
                (title, "pending", _now()),
            )
            book_id = cur.lastrowid

            fasc_by_seq = {}
            for f in fasc_specs:
                c = self.conn.execute(
                    "INSERT INTO fascicles(book_id, seq, layers) VALUES (?,?,?)",
                    (book_id, f["seq"], f["layers"]),
                )
                fasc_by_seq[f["seq"]] = self.conn.execute(
                    "SELECT * FROM fascicles WHERE id=?", (c.lastrowid,)).fetchone()

            obj_ids = {}
            for bc in barcodes:
                c = self.conn.execute(
                    "INSERT INTO objects(book_id, barcode, state, created_at) VALUES (?,?,?,?)",
                    (book_id, bc, "in_place", _now()),
                )
                obj_ids[bc] = c.lastrowid

            for o in orders_spec:
                fasc = fasc_by_seq.get(o.get("fascicle_seq"))
                if fasc is None:
                    raise ServiceError(400, "bad_order", f"装配顺序引用了不存在的帖 seq={o.get('fascicle_seq')}")
                layers = o.get("layers") or []
                if len(layers) != fasc["layers"]:
                    raise ServiceError(400, "bad_order",
                                       f"帖 seq={fasc['seq']} 的装配顺序须恰好含 {fasc['layers']} 层")
                if len(set(layers)) != len(layers):
                    raise ServiceError(400, "bad_order", "同一装配顺序内实物不能重复")
                for bc in layers:
                    if bc not in obj_ids:
                        raise ServiceError(400, "bad_order", f"装配顺序引用了未登记的实物 {bc!r}")
                c = self.conn.execute(
                    "INSERT INTO allowed_orders(book_id, fascicle_id) VALUES (?,?)",
                    (book_id, fasc["id"]),
                )
                for i, bc in enumerate(layers, start=1):
                    self.conn.execute(
                        "INSERT INTO allowed_order_items(order_id, layer, object_id) VALUES (?,?,?)",
                        (c.lastrowid, i, obj_ids[bc]),
                    )

            for ev in (spec.get("evidence") or []):
                self._insert_evidence(book_id, fasc_by_seq, obj_ids, ev, log=False)

            status, interps, _ = self._recompute(book_id)
            self.conn.commit()
            out = self.get_book(book_id)
            out["created"] = True
            return out

    def _insert_evidence(self, book_id, fasc_by_seq, obj_ids, ev, log=True):
        source = ev.get("source") or "unknown"
        note = ev.get("note") or ""
        cands = ev.get("candidates")
        if cands is None or not isinstance(cands, list):
            raise ServiceError(400, "bad_evidence", "证据须含 candidates 列表")
        cur = self.conn.execute(
            "INSERT INTO evidence(book_id, source, note, created_at) VALUES (?,?,?,?)",
            (book_id, source, note, _now()),
        )
        eid = cur.lastrowid
        for c in cands:
            v = self._validate_candidate(fasc_by_seq, obj_ids, c)
            self.conn.execute(
                "INSERT INTO evidence_candidates(evidence_id, object_id, leaf, side, fascicle_id, position)"
                " VALUES (?,?,?,?,?,?)",
                (eid, v["object_id"], v["leaf"], v["side"], v["fascicle_id"], v["position"]),
            )
        if log:
            self._log_correction(book_id, "evidence_added", {"evidence_id": eid, "source": source, "note": note})
        return eid

    def _log_correction(self, book_id, kind, detail):
        self.conn.execute(
            "INSERT INTO corrections(book_id, kind, detail_json, created_at) VALUES (?,?,?,?)",
            (book_id, kind, json.dumps(detail, ensure_ascii=False), _now()),
        )

    # ---------------- 查询 ----------------
    def get_book(self, book_id):
        with self.mu:
            b = self._book_row(book_id)
            _, interps = self._load_interpretations(book_id)
            locks = self.conn.execute(
                "SELECT COUNT(*) c FROM locks WHERE book_id=? AND status='active'", (book_id,)).fetchone()["c"]
            inst = self.conn.execute(
                "SELECT COUNT(*) c FROM installations WHERE book_id=?", (book_id,)).fetchone()["c"]
            return {
                "id": b["id"],
                "title": b["title"],
                "status": b["status"],
                "status_label": STATUS_LABEL.get(b["status"], b["status"]),
                "fascicles": [
                    {"seq": f["seq"], "layers": f["layers"], "positions": 4 * f["layers"]}
                    for f in self._fascicle_rows(book_id)
                ],
                "objects": [
                    {"barcode": o["barcode"], "state": o["state"]} for o in self._object_rows(book_id)
                ],
                "interpretation_count": len(interps),
                "active_locks": locks,
                "installations": inst,
            }

    def list_interpretations(self, book_id, cap=20):
        with self.mu:
            self._book_row(book_id)
            fasc_rows, interps = self._load_interpretations(book_id)
            obj_bar = {o["id"]: o["barcode"] for o in self._object_rows(book_id)}
            views = []
            for interp in interps[:cap]:
                fasc_views = []
                for f in fasc_rows:
                    layers = []
                    for layer in sorted(interp[f["id"]]):
                        oid, ori = interp[f["id"]][layer]
                        v = {"layer": layer, "object": obj_bar[oid], "orientation": ori,
                             "positions": solver.placement_positions(f["layers"], layer, ori)}
                        layers.append(v)
                    fasc_views.append({"fascicle_seq": f["seq"], "layers": layers})
                views.append({"fascicles": fasc_views})
            return {"total": len(interps), "shown": len(views), "interpretations": views}

    def list_locks(self, book_id):
        with self.mu:
            self._book_row(book_id)
            rows = self.conn.execute(
                "SELECT * FROM locks WHERE book_id=? ORDER BY id", (book_id,)).fetchall()
            return {"locks": [self._lock_view(lk) for lk in rows]}

    def list_evidence(self, book_id):
        with self.mu:
            self._book_row(book_id)
            rows = self.conn.execute(
                "SELECT * FROM evidence WHERE book_id=? ORDER BY id", (book_id,)).fetchall()
            return {"evidence": [self._evidence_view(ev) for ev in rows]}

    # ---------------- 同一物更正 ----------------
    def merge_objects(self, book_id, spec):
        with self.mu:
            self._book_row(book_id)
            dup_bc, can_bc = spec.get("duplicate"), spec.get("canonical")
            if not dup_bc or not can_bc:
                raise ServiceError(400, "bad_merge", "须给出 duplicate 与 canonical 条码")
            if dup_bc == can_bc:
                raise ServiceError(400, "bad_merge", "两个条码相同，无需合并")
            dup = self._object_by_barcode(book_id, dup_bc)
            can = self._object_by_barcode(book_id, can_bc)
            dup_id, can_id = dup["id"], can["id"]

            for table in ("allowed_order_items", "evidence_candidates",
                          "removals", "repairs", "locks", "installations"):
                self.conn.execute(f"UPDATE {table} SET object_id=? WHERE object_id=?", (can_id, dup_id))

            # 同一装配顺序里同一实物出现两次 -> 该顺序失效；完全相同的顺序去重
            seen = set()
            for o in self.conn.execute("SELECT * FROM allowed_orders WHERE book_id=?", (book_id,)).fetchall():
                items = self.conn.execute(
                    "SELECT object_id FROM allowed_order_items WHERE order_id=? ORDER BY layer",
                    (o["id"],)).fetchall()
                objs = [it["object_id"] for it in items]
                key = (o["fascicle_id"], tuple(objs))
                if objs.count(can_id) > 1 or key in seen:
                    self.conn.execute("DELETE FROM allowed_orders WHERE id=?", (o["id"],))
                else:
                    seen.add(key)

            # 证据候选去重
            self.conn.execute(
                """DELETE FROM evidence_candidates
                   WHERE evidence_id IN (SELECT id FROM evidence WHERE book_id=?)
                     AND id NOT IN (SELECT MIN(id) FROM evidence_candidates
                                    GROUP BY evidence_id, object_id, leaf, side, fascicle_id, position)""",
                (book_id,))

            new_state = max((dup["state"], can["state"]), key=lambda s: STATE_RANK[s])
            self.conn.execute("UPDATE objects SET state=? WHERE id=?", (new_state, can_id))
            self.conn.execute("DELETE FROM objects WHERE id=?", (dup_id,))
            self._log_correction(book_id, "merge", {"duplicate": dup_bc, "canonical": can_bc})

            status, interps, released = self._recompute(book_id)
            self.conn.commit()
            return {
                "merged": {"duplicate": dup_bc, "canonical": can_bc},
                "status": status, "status_label": STATUS_LABEL[status],
                "interpretation_count": len(interps),
                "released_locks": released,
            }

    # ---------------- 补证与订正 ----------------
    def add_evidence(self, book_id, spec):
        with self.mu:
            self._book_row(book_id)
            fasc_by_seq = self._fasc_by_seq(book_id)
            obj_ids = {o["barcode"]: o["id"] for o in self._object_rows(book_id)}
            eid = self._insert_evidence(book_id, fasc_by_seq, obj_ids, spec or {})
            status, interps, released = self._recompute(book_id)
            self.conn.commit()
            return {
                "evidence_id": eid,
                "status": status, "status_label": STATUS_LABEL[status],
                "interpretation_count": len(interps),
                "released_locks": released,
            }

    def _evidence_view(self, ev_row):
        cands = []
        for c in self.conn.execute(
            "SELECT * FROM evidence_candidates WHERE evidence_id=? ORDER BY id", (ev_row["id"],)
        ).fetchall():
            obj = self.conn.execute("SELECT barcode FROM objects WHERE id=?", (c["object_id"],)).fetchone()
            fasc = self.conn.execute("SELECT seq FROM fascicles WHERE id=?", (c["fascicle_id"],)).fetchone()
            cands.append({
                "candidate_id": c["id"],
                "object": obj["barcode"] if obj else c["object_id"],
                "leaf": c["leaf"], "side": c["side"],
                "fascicle_seq": fasc["seq"] if fasc else None,
                "position": c["position"],
            })
        return {"evidence_id": ev_row["id"], "source": ev_row["source"],
                "note": ev_row["note"], "candidates": cands}

    def correct_evidence(self, book_id, evidence_id, spec):
        with self.mu:
            self._book_row(book_id)
            ev = self.conn.execute(
                "SELECT * FROM evidence WHERE id=? AND book_id=?", (evidence_id, book_id)).fetchone()
            if ev is None:
                raise ServiceError(404, "evidence_not_found", f"证据 {evidence_id} 不存在")

            removed = []
            for cid in (spec.get("remove") or []):
                row = self.conn.execute(
                    "SELECT * FROM evidence_candidates WHERE id=? AND evidence_id=?",
                    (cid, evidence_id)).fetchone()
                if row is None:
                    raise ServiceError(404, "candidate_not_found", f"候选 {cid} 不属于证据 {evidence_id}")
                self.conn.execute("DELETE FROM evidence_candidates WHERE id=?", (cid,))
                removed.append(cid)

            fasc_by_seq = self._fasc_by_seq(book_id)
            obj_ids = {o["barcode"]: o["id"] for o in self._object_rows(book_id)}
            added = 0
            for c in (spec.get("add") or []):
                v = self._validate_candidate(fasc_by_seq, obj_ids, c)
                self.conn.execute(
                    "INSERT INTO evidence_candidates(evidence_id, object_id, leaf, side, fascicle_id, position)"
                    " VALUES (?,?,?,?,?,?)",
                    (evidence_id, v["object_id"], v["leaf"], v["side"], v["fascicle_id"], v["position"]))
                added += 1

            self._log_correction(book_id, "evidence_corrected",
                                 {"evidence_id": evidence_id, "added": added, "removed": removed})
            status, interps, released = self._recompute(book_id)
            self.conn.commit()
            ev_now = self.conn.execute("SELECT * FROM evidence WHERE id=?", (evidence_id,)).fetchone()
            return {
                "evidence": self._evidence_view(ev_now),
                "status": status, "status_label": STATUS_LABEL[status],
                "interpretation_count": len(interps),
                "released_locks": released,
            }

    # ---------------- 拆出修裱（回执） ----------------
    def _receipt_view(self, rm, replayed):
        obj = self.conn.execute("SELECT * FROM objects WHERE id=?", (rm["object_id"],)).fetchone()
        fasc = self.conn.execute("SELECT * FROM fascicles WHERE id=?", (rm["fascicle_id"],)).fetchone()
        rep = self.conn.execute(
            "SELECT * FROM repairs WHERE object_id=? ORDER BY id DESC LIMIT 1", (rm["object_id"],)).fetchone()
        inst = self.conn.execute(
            "SELECT COUNT(*) c FROM installations WHERE object_id=?", (rm["object_id"],)).fetchone()["c"]
        return {
            "receipt_id": rm["id"],
            "book_id": rm["book_id"],
            "object": obj["barcode"] if obj else rm["object_id"],
            "object_state": obj["state"] if obj else "merged",
            "fascicle_seq": fasc["seq"] if fasc else None,
            "layer": rm["layer"],
            "orientation": rm["orientation"],
            "positions": json.loads(rm["positions_json"]),
            "removed_by": rm["removed_by"],
            "idempotency_key": rm["idempotency_key"],
            "created_at": rm["created_at"],
            "repair": ({"station": rep["station"], "created_at": rep["created_at"]} if rep else None),
            "installed": bool(inst),
            "replayed": replayed,
        }

    def create_removal(self, book_id, spec):
        with self.mu:
            self._book_row(book_id)
            key = (spec or {}).get("idempotency_key")
            if not key:
                raise ServiceError(400, "idempotency_key_required", "拆出请求须带 idempotency_key")
            existing = self.conn.execute(
                "SELECT * FROM removals WHERE book_id=? AND idempotency_key=?",
                (book_id, key)).fetchone()
            if existing:  # 重复请求取回原回执
                return self._receipt_view(existing, replayed=True)

            if self.loans is not None and self.loans.is_book_loaned(book_id):
                raise ServiceError(409, "book_on_loan",
                                   "该书处于借展占用中，借展期间不能通过馆内拆出接口开始新的拆修")

            barcode = spec.get("object")
            obj = self._object_by_barcode(book_id, barcode)
            if obj["state"] == "installed":
                raise ServiceError(409, "object_installed", f"实物 {barcode} 已实装，不能拆出")
            if obj["state"] in ("out_for_repair", "repaired"):
                open_rm = self.conn.execute(
                    "SELECT * FROM removals WHERE object_id=? ORDER BY id DESC LIMIT 1",
                    (obj["id"],)).fetchone()
                if open_rm is not None:
                    return self._receipt_view(open_rm, replayed=True)

            fasc = self._fasc_by_seq(book_id).get(spec.get("fascicle_seq"))
            if fasc is None:
                raise ServiceError(400, "bad_removal", "须给出有效的 fascicle_seq（拆出位置所在帖）")
            layer, orientation = spec.get("layer"), spec.get("orientation")
            if not isinstance(layer, int) or not (1 <= layer <= fasc["layers"]):
                raise ServiceError(400, "bad_removal", f"layer 须在 1..{fasc['layers']} 之间")
            if orientation not in ORIENTATIONS:
                raise ServiceError(400, "bad_removal", f"orientation 须为 {ORIENTATIONS} 之一")
            removed_by = spec.get("removed_by") or "unknown"

            positions = solver.placement_positions(fasc["layers"], layer, orientation)
            cur = self.conn.execute(
                "INSERT INTO removals(book_id, object_id, fascicle_id, layer, orientation,"
                " positions_json, removed_by, idempotency_key, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (book_id, obj["id"], fasc["id"], layer, orientation,
                 json.dumps(positions, ensure_ascii=False), removed_by, key, _now()),
            )
            self.conn.execute("UPDATE objects SET state='out_for_repair' WHERE id=?", (obj["id"],))
            self.conn.commit()
            rm = self.conn.execute("SELECT * FROM removals WHERE id=?", (cur.lastrowid,)).fetchone()
            return self._receipt_view(rm, replayed=False)

    def create_repair(self, book_id, spec):
        with self.mu:
            self._book_row(book_id)
            key = (spec or {}).get("idempotency_key")
            if not key:
                raise ServiceError(400, "idempotency_key_required", "修裱完成记录须带 idempotency_key")
            existing = self.conn.execute(
                "SELECT * FROM repairs WHERE book_id=? AND idempotency_key=?",
                (book_id, key)).fetchone()
            if existing:
                obj = self.conn.execute("SELECT * FROM objects WHERE id=?", (existing["object_id"],)).fetchone()
                return {"repair_id": existing["id"], "object": obj["barcode"],
                        "station": existing["station"], "state": "repaired",
                        "created_at": existing["created_at"], "replayed": True}

            barcode = spec.get("object")
            obj = self._object_by_barcode(book_id, barcode)
            if obj["state"] == "repaired":
                prev = self.conn.execute(
                    "SELECT * FROM repairs WHERE object_id=? ORDER BY id DESC LIMIT 1",
                    (obj["id"],)).fetchone()
                return {"repair_id": prev["id"], "object": barcode, "station": prev["station"],
                        "state": "repaired", "created_at": prev["created_at"], "replayed": True}
            if obj["state"] != "out_for_repair":
                raise ServiceError(409, "not_out_for_repair",
                                   f"实物 {barcode} 当前状态为 {obj['state']}，不在修裱流程中")
            station = spec.get("station") or "unknown"
            cur = self.conn.execute(
                "INSERT INTO repairs(book_id, object_id, station, idempotency_key, created_at)"
                " VALUES (?,?,?,?,?)",
                (book_id, obj["id"], station, key, _now()),
            )
            self.conn.execute("UPDATE objects SET state='repaired' WHERE id=?", (obj["id"],))
            self.conn.commit()
            return {"repair_id": cur.lastrowid, "object": barcode, "station": station,
                    "state": "repaired", "replayed": False}

    # ---------------- 锁定与实装 ----------------
    def create_locks(self, book_id, spec):
        with self.mu:
            self._book_row(book_id)
            binder = (spec or {}).get("binder")
            if not binder:
                raise ServiceError(400, "binder_required", "须给出装订师 binder")
            items = spec.get("placements") or []
            if not items:
                raise ServiceError(400, "placements_required", "须给出至少一个待锁定的叶")

            book = self._book_row(book_id)
            if book["status"] == "pending":
                raise ServiceError(422, "book_pending", "证据矛盾，本书待查：不选任一解释，不能锁定")

            _, interps = self._load_interpretations(book_id)
            placements = solver.placements_by_object(interps)
            fasc_by_id = {f["id"]: f for f in self._fascicle_rows(book_id)}

            results = []
            for item in items:
                err = None
                lock_view = None
                try:
                    obj = self._object_by_barcode(book_id, item.get("object"))

                    active = self.conn.execute(
                        "SELECT * FROM locks WHERE object_id=? AND status='active'",
                        (obj["id"],)).fetchone()
                    if active is not None:
                        if active["binder"] == binder:
                            lock_view = self._lock_view(active)
                            lock_view["idempotent_replay"] = True
                        else:
                            raise ServiceError(
                                409, "return_position_busy",
                                f"实物 {obj['barcode']} 的归还位置已被装订师 {active['binder']} 占用",
                                {"holder": active["binder"]})

                    if lock_view is None and obj["state"] == "installed":
                        raise ServiceError(409, "already_installed", f"实物 {obj['barcode']} 已实装")
                    if lock_view is None and obj["state"] != "repaired":
                        raise ServiceError(422, "not_repaired",
                                           f"实物 {obj['barcode']} 尚未修裱完成（状态 {obj['state']}）")

                    if lock_view is None:
                        cur_set = placements.get(obj["id"], set())
                        if len(cur_set) != 1:
                            cands = [self._placement_view(fasc_by_id[f], ly, ori)
                                     for (f, ly, ori) in sorted(cur_set)]
                            raise ServiceError(
                                422, "not_determined",
                                f"实物 {obj['barcode']} 在当前合规解释中位置/朝向不唯一，不能锁定",
                                {"candidates": cands})
                        fid, layer, ori = next(iter(cur_set))

                        # 显式指定的归还位置必须与确定位置一致
                        want = (item.get("fascicle_seq"), item.get("layer"), item.get("orientation"))
                        if any(w is not None for w in want):
                            got = (fasc_by_id[fid]["seq"], layer, ori)
                            if want != got:
                                raise ServiceError(
                                    422, "placement_mismatch",
                                    f"指定位置 {want} 与确定位置 {got} 不一致",
                                    {"determined": self._placement_view(fasc_by_id[fid], layer, ori)})

                        # 同一归还位置不得被两位装订师占用
                        slot_lock = self.conn.execute(
                            "SELECT * FROM locks WHERE book_id=? AND fascicle_id=? AND layer=?"
                            " AND status='active' AND binder<>?",
                            (book_id, fid, layer, binder)).fetchone()
                        if slot_lock is not None:
                            raise ServiceError(
                                409, "return_position_busy",
                                f"归还位置（帖 {fasc_by_id[fid]['seq']} 第 {layer} 层）"
                                f"已被装订师 {slot_lock['binder']} 占用",
                                {"holder": slot_lock["binder"]})
                        slot_inst = self.conn.execute(
                            "SELECT * FROM installations WHERE book_id=? AND fascicle_id=? AND layer=?",
                            (book_id, fid, layer)).fetchone()
                        if slot_inst is not None:
                            raise ServiceError(409, "slot_occupied",
                                               "该归还位置已有实装叶，需人工核对")

                        cur = self.conn.execute(
                            "INSERT INTO locks(book_id, object_id, fascicle_id, layer, orientation,"
                            " binder, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                            (book_id, obj["id"], fid, layer, ori, binder, "active", _now(), _now()))
                        lock_view = self._lock_view(self.conn.execute(
                            "SELECT * FROM locks WHERE id=?", (cur.lastrowid,)).fetchone())

                    results.append({"object": obj["barcode"], "ok": True, "lock": lock_view})
                except ServiceError as e:
                    err = {"code": e.code, "message": e.message, "details": e.details}
                    results.append({"object": item.get("object"), "ok": False, "error": err})

            self.conn.commit()
            if len(results) == 1 and not results[0]["ok"]:
                e = results[0]["error"]
                status = 409 if e["code"] in ("return_position_busy", "slot_occupied",
                                              "already_installed") else 422
                raise ServiceError(status, e["code"], e["message"], e["details"])
            return {"results": results}

    def create_installations(self, book_id, spec):
        with self.mu:
            self._book_row(book_id)
            binder = (spec or {}).get("binder")
            if not binder:
                raise ServiceError(400, "binder_required", "须给出装订师 binder")
            barcodes = spec.get("objects") or []
            if not barcodes:
                raise ServiceError(400, "objects_required", "须给出至少一个待实装的叶")

            results = []
            for bc in barcodes:
                try:
                    obj = self._object_by_barcode(book_id, bc)
                    lk = self.conn.execute(
                        "SELECT * FROM locks WHERE object_id=? AND status='active'",
                        (obj["id"],)).fetchone()
                    if lk is None:
                        raise ServiceError(422, "no_active_lock", f"实物 {bc} 没有生效中的锁定")
                    if lk["binder"] != binder:
                        raise ServiceError(409, "lock_held_by_other",
                                           f"实物 {bc} 的锁由装订师 {lk['binder']} 持有")
                    cur = self.conn.execute(
                        "INSERT INTO installations(book_id, object_id, fascicle_id, layer,"
                        " orientation, installed_by, created_at) VALUES (?,?,?,?,?,?,?)",
                        (book_id, obj["id"], lk["fascicle_id"], lk["layer"], lk["orientation"],
                         binder, _now()))
                    self.conn.execute(
                        "UPDATE locks SET status='installed', updated_at=? WHERE id=?",
                        (_now(), lk["id"]))
                    self.conn.execute("UPDATE objects SET state='installed' WHERE id=?", (obj["id"],))
                    inst_view = {"installation_id": cur.lastrowid, "installed_by": binder}
                    inst_view.update(self._placement_view_by_fid(
                        book_id, lk["fascicle_id"], lk["layer"], lk["orientation"]))
                    results.append({"object": bc, "ok": True, "installation": inst_view})
                except ServiceError as e:
                    results.append({"object": bc, "ok": False,
                                    "error": {"code": e.code, "message": e.message,
                                              "details": e.details}})
            self.conn.commit()
            if len(results) == 1 and not results[0]["ok"]:
                e = results[0]["error"]
                raise ServiceError(409 if e["code"] == "lock_held_by_other" else 422,
                                   e["code"], e["message"], e["details"])
            return {"results": results}

    # ---------------- 回执 / 可归还安排 / 人核 ----------------
    def list_receipts(self, book_id):
        with self.mu:
            self._book_row(book_id)
            rows = self.conn.execute(
                "SELECT * FROM removals WHERE book_id=? ORDER BY id", (book_id,)).fetchall()
            return {"receipts": [self._receipt_view(r, replayed=False) for r in rows]}

    def returnable(self, book_id):
        """当前剩余可归还安排：未装回的实物、其允许位置、槽位占用情况。"""
        with self.mu:
            book = self._book_row(book_id)
            _, interps = self._load_interpretations(book_id)
            placements = solver.placements_by_object(interps)
            fasc_by_id = {f["id"]: f for f in self._fascicle_rows(book_id)}
            pending = book["status"] == "pending"

            items = []
            for obj in self._object_rows(book_id):
                if obj["state"] not in ("out_for_repair", "repaired"):
                    continue
                cur_set = placements.get(obj["id"], set())
                cands = [self._placement_view(fasc_by_id[f], ly, ori)
                         for (f, ly, ori) in sorted(cur_set)]
                active = self.conn.execute(
                    "SELECT * FROM locks WHERE object_id=? AND status='active'",
                    (obj["id"],)).fetchone()
                items.append({
                    "object": obj["barcode"],
                    "state": obj["state"],
                    "determined": (not pending) and len(cur_set) == 1,
                    "candidates": cands,
                    "active_lock": self._lock_view(active) if active else None,
                })

            slots = []
            for f in self._fascicle_rows(book_id):
                for layer in range(1, f["layers"] + 1):
                    lk = self.conn.execute(
                        "SELECT * FROM locks WHERE book_id=? AND fascicle_id=? AND layer=?"
                        " AND status='active'", (book_id, f["id"], layer)).fetchone()
                    inst = self.conn.execute(
                        "SELECT i.*, o.barcode b FROM installations i"
                        " JOIN objects o ON o.id=i.object_id"
                        " WHERE i.book_id=? AND i.fascicle_id=? AND i.layer=?",
                        (book_id, f["id"], layer)).fetchone()
                    if inst is not None:
                        state = {"slot": "installed", "object": inst["b"]}
                    elif lk is not None:
                        state = {"slot": "locked", "binder": lk["binder"]}
                    else:
                        state = {"slot": "free"}
                    slots.append({"fascicle_seq": f["seq"], "layer": layer, **state})

            out = {"status": book["status"], "status_label": STATUS_LABEL[book["status"]],
                   "items": items, "slots": slots}
            if pending:
                out["note"] = "证据矛盾，待查：不选任一解释，暂无可归还安排"
            return out

    def review(self, book_id):
        """需人核对的实装位置：实装位置已不在当前允许候选之中（实装叶不自动拆掉）。"""
        with self.mu:
            book = self._book_row(book_id)
            _, interps = self._load_interpretations(book_id)
            placements = solver.placements_by_object(interps)
            fasc_by_id = {f["id"]: f for f in self._fascicle_rows(book_id)}
            pending = book["status"] == "pending"

            items = []
            for inst in self.conn.execute(
                "SELECT * FROM installations WHERE book_id=? ORDER BY id", (book_id,)
            ).fetchall():
                cur_set = placements.get(inst["object_id"], set())
                current = (inst["fascicle_id"], inst["layer"], inst["orientation"])
                needs = pending or current not in cur_set
                if not needs:
                    continue
                obj = self.conn.execute(
                    "SELECT * FROM objects WHERE id=?", (inst["object_id"],)).fetchone()
                cands = [self._placement_view(fasc_by_id[f], ly, ori)
                         for (f, ly, ori) in sorted(cur_set)]
                view = {
                    "installation_id": inst["id"],
                    "object": obj["barcode"] if obj else inst["object_id"],
                    "installed_by": inst["installed_by"],
                    "installed_at": inst["created_at"],
                    "reason": "book_pending" if pending else "placement_no_longer_allowed",
                    "current_allowed_candidates": cands,
                }
                view["installed_position"] = self._placement_view_by_fid(
                    book_id, inst["fascicle_id"], inst["layer"], inst["orientation"])
                items.append(view)
            return {"needs_human_review": items}
