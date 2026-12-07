"""展陈许可与光照滚动窗口核算业务层。

业务规则（对应任务说明）：

- 每册书启用本功能时登记一个**固定正整数光照上限** ``lux_minutes``（勒克斯分钟），
  对任意连续 30 个 24 小时（``WINDOW_MINUTES = 43200`` 个 UTC 整分钟）的半开滚动窗口生效。
- 展期与实测都用 UTC 整分钟的半开区间 ``[start_min, end_min)``（内部以 epoch 分钟表示）。
- 馆员按 ``record_id`` 登记/更正当册实测：区间 + 非负整数勒克斯（0 = 确认无光）。
  同册有效实测区间不得重叠；更正若造成重叠则失败，原记录原样保留。
  实测是全局事实：即使没有任何展陈许可覆盖、甚至没有为该书登记上限，也照样计入窗口。
- 已签发许可的展期内：未被实测覆盖的分钟按该单每册**预计照度**计；
  被实测覆盖的分钟只按实测值计。更正改变覆盖范围后全量重算。
  即使实测已确认超限，也如实保留事实与原许可（不撤回、不改签）。
- 展陈申请给出：尚未开始的共同展期、互不重复且均已登记限额的书号、每册正整数预计照度。
- 排队评估：所有「尚未开始 + 未取消 + 未签发」的申请按首次登记顺序（id 升序）逐单评估；
  逐单加入预计耗光，只有整单每册都通过才保留额度（reserved）。待候（未保留）申请不占额度。
- 每册的两个硬条件：
  1. 展期不得与**已签发许可**或**本轮已获保留**的展期重叠（半开区间，相邻不冲突）；
  2. 计入「全部实测 + 已签发但未被实测覆盖的预计量 + 此前获保留的预计量」后，
     本单新增耗光所触及的每个 43200 分钟滚动窗口，累计耗光都不得超过该册上限。
- 补录/更正/取消后全量重评：已保留申请可能失去资格，较晚申请可能递补。
- 馆员只能在展期开始前取消未签发申请；只能为当前仍有保留资格的整单签发一次许可；
  重复签发取回同一许可。到开展时刻仍未签发的申请惰性失效（expired）。
- 所有读写在与 RebindService/LoanService/ViewerService 共享的同一把锁 + SQLite 事务下
  串行化：并发的实测入账与签发必定对应某个完整状态（实测先提交则签发用新耗光量）；
  全部状态落 SQLite，重启后许可与实测可查。
"""
from __future__ import annotations

import json
import threading
import time
from bisect import bisect_right
from datetime import datetime, timezone

from .service import ServiceError

WINDOW_MINUTES = 30 * 24 * 60  # 43200 个整分钟


# ---------------- 时间与区间工具 ----------------

def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def now_minute():
    """当前 UTC 整分钟（向下取整到分钟）的 epoch 分钟。"""
    return int(time.time() // 60)


def minute_iso(m):
    """epoch 分钟 -> ``YYYY-MM-DDTHH:MMZ``（UTC 整分钟）。"""
    return datetime.fromtimestamp(m * 60, tz=timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def parse_minute(value, field):
    """把入参解析为 UTC 整分钟 epoch 分钟。

    接受：
    - ISO-8601 字符串（``2026-12-10T08:00:00Z`` / ``2026-12-10T08:00+00:00``，
       naive 字符串按 UTC 处理；必须落在整分钟）；
    - 整数：按 epoch **分钟**解释（领域内部坐标，便于机器调用）。
    """
    if isinstance(value, bool):
        raise ServiceError(400, "bad_time", f"{field} 须为 UTC 整分钟时间")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            if text.endswith(("Z", "z")):
                dt = datetime.fromisoformat(text[:-1] + "+00:00")
            else:
                dt = datetime.fromisoformat(text)
        except ValueError:
            raise ServiceError(400, "bad_time",
                               f"{field} 不是合法的 ISO-8601 UTC 整分钟时间: {value!r}")
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        if dt.second != 0 or dt.microsecond != 0:
            raise ServiceError(400, "minute_precision",
                               f"{field} 必须是 UTC 整分钟（秒与微秒为 0）: {value!r}")
        return int(dt.timestamp() // 60)
    raise ServiceError(400, "bad_time", f"{field} 须为 ISO-8601 整分钟字符串或 epoch 分钟整数")


def positive_int(value, field, *, allow_zero=False):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ServiceError(400, "bad_integer", f"{field} 须为整数")
    if value < 0 or (value == 0 and not allow_zero):
        raise ServiceError(400, "bad_integer",
                           f"{field} 须为{'非负' if allow_zero else '正'}整数")
    return value


def intervals_overlap(a_start, a_end, b_start, b_end):
    """半开区间是否有正长度交集（相邻端点不算重叠）。"""
    return a_start < b_end and b_start < a_end


def subtract_intervals(outer, cuts):
    """从半开区间 ``outer=(a,b)`` 中减去一组互不重叠的 ``cuts`` 区间，返回剩余片段列表。"""
    pieces = [(outer[0], outer[1])]
    for cs, ce in sorted(cuts):
        nxt = []
        for a, b in pieces:
            if ce <= a or cs >= b:
                nxt.append((a, b))  # 不相交
            else:
                if cs > a:
                    nxt.append((a, min(cs, b)))
                if ce < b:
                    nxt.append((max(ce, a), b))
        pieces = [(a, b) for a, b in nxt if b > a]
    return pieces


def interval_view(a, b):
    return {"start": minute_iso(a), "end": minute_iso(b),
            "start_minute": a, "end_minute": b, "duration_minutes": b - a}


# ---------------- 分钟耗光台账与滚动窗口扫描 ----------------

class WeightedLedger:
    """按整分钟记录的分段恒定耗光台账。

    先以原始加权段 ``[a,b) -> w`` 累积（允许段间重叠，重叠分钟权重相加），
    ``finalize`` 后合并为互不相交的分段；随后用滑动窗口扫描候选新增段。
    """

    def __init__(self):
        self.raw_segments = []
        self.segments = []  # [(a, b, w), ...] 已合并、按 a 排序
        self._starts = []

    def add(self, a, b, weight):
        if b > a:
            self.raw_segments.append((a, b, weight))

    def finalize(self):
        if not self.raw_segments:
            self.segments = []
            self._starts = []
            return self
        # 事件扫描：在 a 处 +w，在 b 处 -w，得到每段恒定合计权重
        events = {}
        for a, b, w in self.raw_segments:
            events[a] = events.get(a, 0) + w
            events[b] = events.get(b, 0) - w
        points = sorted(events)
        merged = []
        active = 0
        prev = points[0]
        for p in points:
            if p > prev and active:
                merged.append((prev, p, active))
            active += events[p]
            prev = p
        self.segments = merged
        self._starts = [a for a, _b, _w in merged]
        return self

    def weight_at(self, minute):
        """某一分钟 ``[m,m+1)`` 的合计耗光（O(log K)）。"""
        idx = bisect_right(self._starts, minute) - 1
        if idx < 0:
            return 0
        a, b, w = self.segments[idx]
        return w if a <= minute < b else 0

    def window_load(self, t):
        """窗口 ``[t, t+WINDOW_MINUTES)`` 的累计耗光。"""
        end = t + WINDOW_MINUTES
        total = 0
        for a, b, w in self.segments:
            lo = max(a, t)
            hi = min(b, end)
            if hi > lo:
                total += w * (hi - lo)
        return total

    def check_add(self, start, end, rate, cap):
        """检查新增恒定段 ``[start,end)`` （每分钟 rate）后，其触及的所有滚动窗口。

        只扫描与新增段有正交集的窗口起点 t（整数分钟）：
            ``t ∈ [start-W+1, end-1]``。
        返回窗口判定报告：最大累计、违规窗口计数、最早/最晚违规起点、最重的若干窗口。
        """
        lo_t = start - WINDOW_MINUTES + 1
        hi_t = end - 1
        base = self.window_load(lo_t)  # t=lo_t 窗口内的既有耗光
        worst = None
        violating = []          # (total, t, base_load, added)
        first_bad = last_bad = None
        checked = 0
        for t in range(lo_t, hi_t + 1):
            checked += 1
            win_end = t + WINDOW_MINUTES
            ov_lo = max(start, t)
            ov_hi = min(end, win_end)
            added = rate * (ov_hi - ov_lo) if ov_hi > ov_lo else 0
            total = base + added
            if worst is None or total > worst["total_load"]:
                worst = {"window_start_minute": t,
                         "window_end_minute": win_end,
                         "window": interval_view(t, win_end),
                         "cap": cap, "base_load": base, "added_load": added,
                         "total_load": total, "excess": total - cap}
            if total > cap:
                violating.append((total, t, base, added))
                if first_bad is None:
                    first_bad = t
                last_bad = t
            # 滑动到下一个窗口起点 t+1：离开分钟 t，进入分钟 t+W
            base -= self.weight_at(t)
            base += self.weight_at(t + WINDOW_MINUTES)

        violating.sort(key=lambda x: (-x[0], x[1]))
        top = [{
            "window_start_minute": t, "window_end_minute": t + WINDOW_MINUTES,
            "window": interval_view(t, t + WINDOW_MINUTES),
            "cap": cap, "base_load": bl, "added_load": al,
            "total_load": tot, "excess": tot - cap,
        } for tot, t, bl, al in violating[:5]]
        return {
            "cap": cap,
            "window_minutes": WINDOW_MINUTES,
            "checked_windows": checked,
            "violating_count": len(violating),
            "violation_range": (None if first_bad is None else {
                "first_start_minute": first_bad,
                "last_start_minute": last_bad,
                "first_window": interval_view(first_bad, first_bad + WINDOW_MINUTES),
                "last_window": interval_view(last_bad, last_bad + WINDOW_MINUTES),
            }),
            "worst_window": worst,
            "top_violating_windows": top,
            "passed": not violating,
        }


# ---------------- 业务服务 ----------------

class ExhibitService:
    def __init__(self, conn, mu, now_fn=None):
        self.conn = conn
        self.mu = mu  # 与 RebindService/ViewerService/LoanService 共享同一把锁
        self._now_fn = now_fn or now_minute

    # ---------- 基础读取 ----------
    def _now_min(self):
        return int(self._now_fn())

    def _book_row(self, book_id):
        row = self.conn.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "book_not_found", f"书 {book_id} 未建档")
        return row

    def _limit_row(self, book_id):
        return self.conn.execute(
            "SELECT * FROM exhibit_limits WHERE book_id=?", (book_id,)).fetchone()

    def _require_limit(self, book_id):
        row = self._limit_row(book_id)
        if row is None:
            raise ServiceError(422, "limit_not_registered",
                                f"书 {book_id} 尚未启用展陈光照上限登记，不能列入展期申请",
                                {"book_id": book_id})
        return row

    def _measurement_row(self, book_id, record_id):
        row = self.conn.execute(
            "SELECT * FROM light_measurements WHERE book_id=? AND record_id=?",
            (book_id, record_id)).fetchone()
        if row is None:
            raise ServiceError(404, "measurement_not_found",
                                f"书 {book_id} 没有实测记录 {record_id!r}")
        return row

    def _measurements(self, book_id):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM light_measurements WHERE book_id=? ORDER BY id", (book_id,))]

    def _app_row(self, app_id):
        row = self.conn.execute(
            "SELECT * FROM exhibit_applications WHERE id=?", (app_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "exhibit_application_not_found",
                               f"展陈申请 {app_id} 不存在")
        return row

    def _app_books(self, app_id):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM exhibit_application_books WHERE application_id=? ORDER BY id",
            (app_id,))]

    def _permit_row(self, permit_id):
        row = self.conn.execute(
            "SELECT * FROM exhibit_permits WHERE id=?", (permit_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "permit_not_found", f"展陈许可 {permit_id} 不存在")
        return row

    # ---------- 上限登记 ----------
    def register_limit(self, book_id, spec):
        with self.mu:
            self._book_row(book_id)
            cap = positive_int((spec or {}).get("lux_minutes"), "lux_minutes")
            existing = self._limit_row(book_id)
            ts = _now_iso()
            if existing is not None:
                if existing["lux_minutes"] == cap:
                    return {"book_id": book_id, "lux_minutes": cap,
                            "created_at": existing["created_at"],
                            "updated_at": existing["updated_at"], "replayed": True}
                raise ServiceError(409, "limit_already_registered",
                                   f"书 {book_id} 的光照上限已固定登记为 "
                                   f"{existing['lux_minutes']} 勒克斯分钟，不可更改",
                                   {"book_id": book_id,
                                    "lux_minutes": existing["lux_minutes"]})
            self.conn.execute(
                "INSERT INTO exhibit_limits(book_id, lux_minutes, created_at, updated_at)"
                " VALUES (?,?,?,?)", (book_id, cap, ts, ts))
            self.conn.commit()
            return {"book_id": book_id, "lux_minutes": cap,
                    "created_at": ts, "updated_at": ts, "replayed": False}

    def get_limit(self, book_id):
        with self.mu:
            self._book_row(book_id)
            row = self._limit_row(book_id)
            if row is None:
                raise ServiceError(404, "limit_not_registered",
                                   f"书 {book_id} 尚未登记光照上限")
            return {"book_id": book_id, "lux_minutes": row["lux_minutes"],
                    "window_minutes": WINDOW_MINUTES,
                    "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def list_limits(self):
        with self.mu:
            rows = self.conn.execute(
                "SELECT l.*, b.title FROM exhibit_limits l"
                " JOIN books b ON b.id=l.book_id ORDER BY l.book_id").fetchall()
            return {"window_minutes": WINDOW_MINUTES,
                    "limits": [{"book_id": r["book_id"], "title": r["title"],
                                "lux_minutes": r["lux_minutes"],
                                "created_at": r["created_at"],
                                "updated_at": r["updated_at"]} for r in rows]}

    # ---------- 实测登记 / 更正 ----------
    def _parse_measurement_spec(self, spec):
        record_id = (spec or {}).get("record_id")
        if not isinstance(record_id, str) or not record_id.strip():
            raise ServiceError(400, "record_id_required", "须给出实测记录标识 record_id")
        record_id = record_id.strip()
        start = parse_minute(spec.get("start"), "start")
        end = parse_minute(spec.get("end"), "end")
        if end <= start:
            raise ServiceError(400, "bad_interval", "实测区间须满足 end > start（整分钟半开区间）")
        lux = positive_int(spec.get("lux"), "lux", allow_zero=True)
        return record_id, start, end, lux

    def _find_overlap(self, book_id, start, end, exclude_record_id=None):
        """返回与新区间重叠的同册其他实测记录（半开判定）。"""
        out = []
        for m in self._measurements(book_id):
            if exclude_record_id is not None and m["record_id"] == exclude_record_id:
                continue
            if intervals_overlap(start, end, m["start_min"], m["end_min"]):
                out.append(m)
        return out

    def register_measurement(self, book_id, spec):
        with self.mu:
            self._book_row(book_id)  # 任何已建档书都可登记实测（不要求已启用上限）
            record_id, start, end, lux = self._parse_measurement_spec(spec)
            existing = self.conn.execute(
                "SELECT * FROM light_measurements WHERE book_id=? AND record_id=?",
                (book_id, record_id)).fetchone()
            if existing is not None:
                same = (existing["start_min"] == start
                        and existing["end_min"] == end and existing["lux"] == lux)
                if same:  # 原样重送取回原记录
                    view = self._measurement_view(existing, replayed=True)
                    view["queue"] = self._queue_summary()
                    return view
                raise ServiceError(409, "measurement_record_exists",
                                   f"实测记录标识 {record_id!r} 已存在；更正请调用更正接口",
                                   {"book_id": book_id, "record_id": record_id,
                                    "existing": self._measurement_view(existing)})
            conflicts = self._find_overlap(book_id, start, end)
            if conflicts:
                raise ServiceError(409, "measurement_overlap",
                                   "同册有效实测区间不得重叠",
                                   {"book_id": book_id,
                                    "conflicting_records": [self._measurement_view(m)
                                                            for m in conflicts]})
            ts = _now_iso()
            cur = self.conn.execute(
                "INSERT INTO light_measurements(book_id, record_id, start_min, end_min,"
                " lux, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (book_id, record_id, start, end, lux, ts, ts))
            self.conn.commit()
            row = self.conn.execute(
                "SELECT * FROM light_measurements WHERE id=?", (cur.lastrowid,)).fetchone()
            view = self._measurement_view(row)
            view["replayed"] = False
            view["queue"] = self._queue_summary()
            return view

    def correct_measurement(self, book_id, record_id, spec):
        with self.mu:
            self._book_row(book_id)
            record_id = str(record_id)  # 路由可能把纯数字标识转成 int
            row = self._measurement_row(book_id, record_id)
            # 更正体可只给要改的字段；未给则沿用原值
            body = spec or {}
            start = parse_minute(body["start"], "start") if "start" in body \
                else row["start_min"]
            end = parse_minute(body["end"], "end") if "end" in body else row["end_min"]
            lux = positive_int(body["lux"], "lux", allow_zero=True) if "lux" in body \
                else row["lux"]
            if end <= start:
                raise ServiceError(400, "bad_interval", "更正后的区间须满足 end > start")
            # 关键：先做全部校验，失败直接抛错——UPDATE 尚未发生，原记录原样保留
            conflicts = self._find_overlap(book_id, start, end,
                                           exclude_record_id=record_id)
            if conflicts:
                raise ServiceError(409, "measurement_overlap",
                                   "更正后的实测区间与同册其他有效实测重叠，更正失败，原记录保留",
                                   {"book_id": book_id, "record_id": record_id,
                                    "original": self._measurement_view(row),
                                    "attempted": {"start": minute_iso(start),
                                                  "end": minute_iso(end), "lux": lux},
                                    "conflicting_records": [self._measurement_view(m)
                                                            for m in conflicts]})
            old = {"start": minute_iso(row["start_min"]), "end": minute_iso(row["end_min"]),
                   "start_minute": row["start_min"], "end_minute": row["end_min"],
                   "lux": row["lux"]}
            ts = _now_iso()
            self.conn.execute(
                "UPDATE light_measurements SET start_min=?, end_min=?, lux=?,"
                " updated_at=? WHERE id=?",
                (start, end, lux, ts, row["id"]))
            self.conn.execute(
                "INSERT INTO light_measurement_corrections(book_id, record_id,"
                " old_json, new_json, reason, created_at) VALUES (?,?,?,?,?,?)",
                (book_id, record_id, json.dumps(old, ensure_ascii=False),
                 json.dumps({"start": minute_iso(start), "end": minute_iso(end),
                             "start_minute": start, "end_minute": end, "lux": lux},
                            ensure_ascii=False),
                 (body.get("reason") or ""), ts))
            self.conn.commit()  # 覆盖范围变化后，所有申请的保留资格在下次评估时全量重算
            new_row = self._measurement_row(book_id, record_id)
            view = self._measurement_view(new_row)
            view["correction"] = {"old": old,
                                  "new": {"start": minute_iso(start),
                                          "end": minute_iso(end), "lux": lux},
                                  "reason": body.get("reason") or "", "corrected_at": ts}
            view["queue"] = self._queue_summary()
            return view

    def list_measurements(self, book_id):
        with self.mu:
            self._book_row(book_id)
            rows = self._measurements(book_id)
            history = {}
            for h in self.conn.execute(
                    "SELECT * FROM light_measurement_corrections WHERE book_id=?"
                    " ORDER BY id", (book_id,)).fetchall():
                history.setdefault(h["record_id"], []).append({
                    "old": json.loads(h["old_json"]),
                    "new": json.loads(h["new_json"]),
                    "reason": h["reason"], "corrected_at": h["created_at"]})
            out = []
            for r in rows:
                v = self._measurement_view(r)
                v["corrections"] = history.get(r["record_id"], [])
                out.append(v)
            return {"book_id": book_id, "measurements": out}

    def _measurement_view(self, m, replayed=None):
        v = {
            "id": m["id"], "book_id": m["book_id"], "record_id": m["record_id"],
            "interval": interval_view(m["start_min"], m["end_min"]),
            "start": minute_iso(m["start_min"]), "end": minute_iso(m["end_min"]),
            "start_minute": m["start_min"], "end_minute": m["end_min"],
            "duration_minutes": m["end_min"] - m["start_min"],
            "lux": m["lux"], "created_at": m["created_at"], "updated_at": m["updated_at"],
        }
        if replayed is not None:
            v["replayed"] = replayed
        return v

    # ---------- 申请创建 ----------
    def create_application(self, spec):
        with self.mu:
            body = spec or {}
            period = body.get("period") if isinstance(body.get("period"), dict) else body
            start = parse_minute(period.get("start"), "period.start")
            end = parse_minute(period.get("end"), "period.end")
            if end <= start:
                raise ServiceError(400, "bad_period", "共同展期须满足 end > start（整分钟半开区间）")
            now_min = self._now_min()
            if start <= now_min:
                raise ServiceError(422, "period_not_future",
                                   "展陈申请的共同展期必须尚未开始（start 晚于当前 UTC 整分钟）",
                                   {"period": interval_view(start, end),
                                    "now_minute": now_min, "now": minute_iso(now_min)})
            items = body.get("books")
            if not isinstance(items, list) or not items:
                raise ServiceError(400, "books_required", "申请须含至少一册书 books")
            norm = []
            seen = set()
            for it in items:
                if not isinstance(it, dict):
                    raise ServiceError(400, "bad_book_item", "books 每一项须为对象")
                bid = it.get("book_id", it.get("id"))
                if not isinstance(bid, int) or isinstance(bid, bool):
                    raise ServiceError(400, "bad_book_id", "book_id 须为整数")
                if bid in seen:
                    raise ServiceError(400, "duplicate_book", f"书 {bid} 在申请书单中重复")
                seen.add(bid)
                est = it.get("estimated_lux", it.get("lux"))
                est = positive_int(est, f"books[{bid}].estimated_lux")
                self._book_row(bid)               # 所列书册须已建档
                self._require_limit(bid)          # 且须已登记固定光照上限
                norm.append((bid, est))
            ts = _now_iso()
            cur = self.conn.execute(
                "INSERT INTO exhibit_applications(period_start, period_end, status, note,"
                " created_at) VALUES (?,?, 'pending', ?, ?)",
                (start, end, (body.get("note") or ""), ts))
            app_id = cur.lastrowid
            for bid, est in norm:
                self.conn.execute(
                    "INSERT INTO exhibit_application_books(application_id, book_id,"
                    " estimated_lux) VALUES (?,?,?)", (app_id, bid, est))
            self.conn.commit()
            return self.get_application(app_id, created=True)

    # ---------- 全量排队评估引擎 ----------
    def _expire_due(self, now_min):
        """到开展时刻仍未签发的 pending 申请惰性失效（返回本次失效的 id 列表）。"""
        rows = self.conn.execute(
            "SELECT id FROM exhibit_applications WHERE status='pending'"
            " AND period_start <= ?", (now_min,)).fetchall()
        ids = [r["id"] for r in rows]
        for aid in ids:
            self.conn.execute(
                "UPDATE exhibit_applications SET status='expired' WHERE id=?", (aid,))
        if ids:
            self.conn.commit()
        return ids

    def _book_title(self, bid):
        r = self.conn.execute("SELECT title FROM books WHERE id=?", (bid,)).fetchone()
        return r["title"] if r else None

    def _build_book_inputs(self):
        """汇总评估所需的全部事实（调用方持锁）。

        返回 per-book：measurements 段、已签发许可的「未被实测覆盖预计段」、限额。
        """
        measurements = {}
        limits = {r["book_id"]: r["lux_minutes"]
                  for r in self.conn.execute("SELECT book_id, lux_minutes FROM exhibit_limits")}
        for m in self.conn.execute("SELECT * FROM light_measurements ORDER BY id").fetchall():
            measurements.setdefault(m["book_id"], []).append(dict(m))

        # 已签发许可：每册展期内、未被任何实测覆盖的分钟才按预计照度计入
        issued_segments = {}  # bid -> [(a,b,w,source)]
        issued_intervals = {}  # bid -> [(a,b,kind,ref)]
        permits = self.conn.execute("SELECT * FROM exhibit_permits ORDER BY id").fetchall()
        for p in permits:
            app = self.conn.execute(
                "SELECT id FROM exhibit_applications WHERE id=?",
                (p["application_id"],)).fetchone()
            for it in self.conn.execute(
                    "SELECT * FROM exhibit_application_books WHERE application_id=?",
                    (p["application_id"],)).fetchall():
                bid, q = it["book_id"], it["estimated_lux"]
                cuts = [(m["start_min"], m["end_min"])
                        for m in measurements.get(bid, [])]
                pieces = subtract_intervals((p["period_start"], p["period_end"]), cuts)
                for a, b in pieces:
                    issued_segments.setdefault(bid, []).append(
                        (a, b, q, {"kind": "issued_permit", "permit_id": p["id"],
                                   "application_id": p["application_id"],
                                   "start": minute_iso(a), "end": minute_iso(b)}))
                issued_intervals.setdefault(bid, []).append(
                    (p["period_start"], p["period_end"], "issued_permit", p["id"],
                     p["application_id"]))
        return measurements, limits, issued_segments, issued_intervals

    def _evaluate(self):
        """按首次登记顺序评估全部有效排队申请，返回 (plans, apps, as_of)。

        纯派生计算（不写申请状态，除惰性失效外）；每次请求都以当前完整状态重算，
        因此补录/更正/取消/签发后无需维护冗余保留标记。
        """
        now_min = self._now_min()
        self._expire_due(now_min)
        measurements, limits, issued_segments, issued_intervals = self._build_book_inputs()

        # 每册一个台账：先放全部实测 + 已签发未覆盖预计段
        ledgers = {}
        occupied = {}  # bid -> [(a,b,kind,ref_id,app_id)] 已占展期
        for bid in set(list(measurements.keys()) + list(issued_segments.keys())
                       + list(limits.keys())):
            led = WeightedLedger()
            for m in measurements.get(bid, []):
                led.add(m["start_min"], m["end_min"], m["lux"])
            for a, b, w, _src in issued_segments.get(bid, []):
                led.add(a, b, w)
            led.finalize()
            ledgers[bid] = led
            occupied[bid] = [(a, b, kind, ref, app_id)
                             for (a, b, kind, ref, app_id)
                             in issued_intervals.get(bid, [])]

        apps = self.conn.execute(
            "SELECT * FROM exhibit_applications WHERE status='pending' ORDER BY id"
        ).fetchall()
        plans = {}
        queue_order = [a["id"] for a in apps]
        for app in apps:
            aid = app["id"]
            S, E = app["period_start"], app["period_end"]
            book_items = self._app_books(aid)
            book_checks = []
            blockers = []
            all_pass = True
            for it in book_items:
                bid = it["book_id"]
                q = it["estimated_lux"]
                cap = limits.get(bid)
                if cap is None:  # 创建时已校验，防御性处理
                    raise ServiceError(422, "limit_not_registered",
                                       f"书 {bid} 尚未登记光照上限", {"book_id": bid})
                led = ledgers.setdefault(bid, WeightedLedger().finalize())
                occ = occupied.setdefault(bid, [])

                # 条件 1：展期不得与已签发 / 本轮已保留展期重叠
                conflicts = []
                for a, b, kind, ref, ref_app in occ:
                    if intervals_overlap(S, E, a, b):
                        if kind == "issued_permit":
                            who = f"已签发许可 #{ref}"
                        else:
                            who = f"本轮已保留申请 #{ref_app}"
                        conflicts.append({
                            "type": "period_overlap",
                            "book_id": bid, "book_title": self._book_title(bid),
                            "conflict_kind": kind,
                            "conflict_ref_id": ref,
                            "conflict_application_id": ref_app,
                            "period": interval_view(a, b),
                            "message": (f"书 {bid} 的展期与{who}"
                                        f"（{minute_iso(a)} ~ {minute_iso(b)}）重叠"),
                        })

                # 条件 2：滚动窗口耗光（台账已含实测 + 已签发未覆盖预计 + 此前保留预计）
                win = led.check_add(S, E, q, cap)
                book_ok = not conflicts and win["passed"]
                check = {
                    "book_id": bid, "book_title": self._book_title(bid),
                    "limit_lux_minutes": cap, "estimated_lux": q,
                    "period": interval_view(S, E),
                    "overlap_conflicts": conflicts,
                    "window_check": win,
                    "passed": book_ok,
                }
                book_checks.append(check)
                if not book_ok:
                    all_pass = False
                    blockers.extend(conflicts)
                    if not win["passed"]:
                        w = win["worst_window"]
                        blockers.append({
                            "type": "light_cap_exceeded",
                            "book_id": bid, "book_title": check["book_title"],
                            "limit_lux_minutes": cap,
                            "window_minutes": WINDOW_MINUTES,
                            "violating_window_count": win["violating_count"],
                            "violation_range": win["violation_range"],
                            "worst_window": w,
                            "top_violating_windows": win["top_violating_windows"],
                            "message": (f"书 {bid} 在窗口 {w['window']['start']} ~ "
                                        f"{w['window']['end']} 累计耗光 {w['total_load']} "
                                        f"勒克斯分钟，超过上限 {cap}"
                                        f"（既有 {w['base_load']} + 本单新增 "
                                        f"{w['added_load']}）"),
                        })

            plan = {"application_id": aid, "reserved": all_pass,
                    "book_checks": book_checks, "blockers": blockers}
            plans[aid] = plan
            if all_pass:
                # 逐单加入：整单通过才保留额度，并把预计段加入后续单的台账与占用表
                for it in book_items:
                    bid = it["book_id"]
                    led = ledgers.setdefault(bid, WeightedLedger())
                    if not led.segments and not led.raw_segments:
                        led.finalize()
                    led.add(S, E, it["estimated_lux"])
                    led.finalize()
                    occupied.setdefault(bid, []).append(
                        (S, E, "reserved_application", aid, aid))
        return plans, queue_order, now_min

    # ---------- 视图 ----------
    def _application_view(self, app, plan=None, queue_order=None):
        items = self._app_books(app["id"])
        books = []
        for it in items:
            lim = self._limit_row(it["book_id"])
            brow = self.conn.execute(
                "SELECT title FROM books WHERE id=?", (it["book_id"],)).fetchone()
            books.append({
                "book_id": it["book_id"],
                "title": brow["title"] if brow else None,
                "estimated_lux": it["estimated_lux"],
                "limit_lux_minutes": lim["lux_minutes"] if lim else None,
            })
        out = {
            "application_id": app["id"],
            "status": app["status"],
            "period": interval_view(app["period_start"], app["period_end"]),
            "note": app["note"],
            "created_at": app["created_at"],
            "created_order": app["id"],  # 首次登记顺序即 id 升序
            "books": books,
            "cancelled_at": app["cancelled_at"],
            "cancel_reason": app["cancel_reason"] or None,
            "issued_at": app["issued_at"],
            "permit_id": app["permit_id"],
            "window_minutes": WINDOW_MINUTES,
        }
        if plan is not None:
            out["evaluation"] = {
                "as_of": minute_iso(self._now_min()),
                "as_of_minute": self._now_min(),
                "queue_order": queue_order,
                "reserved": plan["reserved"],
                "issuable": app["status"] == "pending" and plan["reserved"],
                "blockers": plan["blockers"],
                "book_checks": plan["book_checks"],
            }
        return out

    def get_application(self, app_id, created=False):
        with self.mu:
            app = self._app_row(app_id)
            plans, order, now_min = self._evaluate()
            plan = plans.get(app_id)
            view = self._application_view(app, plan, order)
            if plan is not None:
                view["evaluation"]["as_of"] = minute_iso(now_min)
                view["evaluation"]["as_of_minute"] = now_min
            else:
                # 已签发/取消/失效的申请不再参与排队评估；许可的实时核算见 permit 视图
                view["evaluation"] = {
                    "as_of": minute_iso(now_min), "as_of_minute": now_min,
                    "queue_order": order, "current_status": app["status"],
                    "reserved": False,
                    "issuable": False,
                    "blockers": [], "book_checks": [],
                    "note": "该申请已不在排队队列；已签发许可的核算见 "
                            f"/exhibit-permits/{app['permit_id']}",
                }
            if created:
                view["created"] = True
            return view

    def list_applications(self):
        with self.mu:
            plans, order, now_min = self._evaluate()
            rows = self.conn.execute(
                "SELECT id FROM exhibit_applications ORDER BY id").fetchall()
            result = []
            for r in rows:
                app = self._app_row(r["id"])
                plan = plans.get(r["id"])
                v = self._application_view(app, plan, order)
                result.append({
                    "application_id": app["id"], "status": app["status"],
                    "period": v["period"], "books": [b["book_id"] for b in v["books"]],
                    "reserved": plan["reserved"] if plan else None,
                    "issuable": app["status"] == "pending"
                                and bool(plan and plan["reserved"]),
                    "blocker_count": len(plan["blockers"]) if plan else 0,
                    "permit_id": app["permit_id"], "created_at": app["created_at"],
                })
            return {"as_of": minute_iso(now_min), "window_minutes": WINDOW_MINUTES,
                    "queue_order": order, "applications": result}

    def _queue_summary(self):
        """写操作后返回当前排队保留概览，便于调用方立刻看到整批变化。"""
        plans, order, now_min = self._evaluate()
        return {"as_of": minute_iso(now_min), "queue_order": order,
                "applications": [{"application_id": aid,
                                  "reserved": plans[aid]["reserved"],
                                  "blocker_count": len(plans[aid]["blockers"])}
                                 for aid in order]}

    # ---------- 取消 ----------
    def cancel_application(self, app_id, spec):
        with self.mu:
            now_min = self._now_min()
            self._expire_due(now_min)
            app = self._app_row(app_id)
            reason = (spec or {}).get("reason") or ""
            if app["status"] == "cancelled":
                view = self.get_application(app_id)
                view["replayed"] = True
                return view
            if app["status"] == "issued":
                raise ServiceError(409, "application_issued",
                                   "申请已签发许可，不能取消（许可持续有效）",
                                   {"application_id": app_id,
                                    "permit_id": app["permit_id"]})
            if app["status"] == "expired" or app["period_start"] <= now_min:
                self.conn.execute(
                    "UPDATE exhibit_applications SET status='expired' WHERE id=?",
                    (app_id,))
                self.conn.commit()
                raise ServiceError(409, "application_expired",
                                   "展期开始时刻已到，申请未签发即失效，不能取消",
                                   {"application_id": app_id,
                                    "period": interval_view(app["period_start"],
                                                            app["period_end"])})
            ts = _now_iso()
            self.conn.execute(
                "UPDATE exhibit_applications SET status='cancelled', cancelled_at=?,"
                " cancel_reason=? WHERE id=?", (ts, reason, app_id))
            self.conn.commit()  # 释放该单保留；全量重评后较晚申请可能递补
            return self.get_application(app_id)

    # ---------- 签发 ----------
    def issue_application(self, app_id, spec=None):
        with self.mu:
            now_min = self._now_min()
            self._expire_due(now_min)
            app = self._app_row(app_id)

            # 重复签发：取回同一许可（即使后来实测显示超限，也保留原许可）
            if app["status"] == "issued":
                permit = self._permit_row(app["permit_id"])
                return {"replayed": True,
                        "permit": self._permit_view(permit),
                        "application": self.get_application(app_id)}
            if app["status"] == "cancelled":
                raise ServiceError(409, "application_cancelled",
                                   "申请已取消，不能签发")
            if app["status"] == "expired" or app["period_start"] <= now_min:
                self.conn.execute(
                    "UPDATE exhibit_applications SET status='expired' WHERE id=?",
                    (app_id,))
                self.conn.commit()
                raise ServiceError(409, "application_expired",
                                   "展期已开始且申请未签发，已失效")

            # 关键并发点：在同一把锁内以提交后的完整状态重算排队判定。
            # 若并发的实测入账先提交，这里的台账必然包含新耗光量。
            plans, order, _ = self._evaluate()
            plan = plans.get(app_id)
            if plan is None or not plan["reserved"]:
                raise ServiceError(422, "issue_preconditions_unmet",
                                   "该申请当前没有保留资格，整单不能签发",
                                   {"application_id": app_id,
                                    "queue_order": order,
                                    "blockers": plan["blockers"] if plan else []})

            ts = _now_iso()
            snapshot = {
                "issued_at": ts, "as_of_minute": now_min,
                "window_minutes": WINDOW_MINUTES,
                "period": interval_view(app["period_start"], app["period_end"]),
                "queue_order": order,
                "books": [{"book_id": c["book_id"],
                           "estimated_lux": c["estimated_lux"],
                           "limit_lux_minutes": c["limit_lux_minutes"],
                           "window_check": c["window_check"]}
                          for c in plan["book_checks"]],
            }
            cur = self.conn.execute(
                "INSERT INTO exhibit_permits(application_id, period_start, period_end,"
                " issued_at, snapshot_json) VALUES (?,?,?,?,?)",
                (app_id, app["period_start"], app["period_end"], ts,
                 json.dumps(snapshot, ensure_ascii=False)))
            permit_id = cur.lastrowid
            self.conn.execute(
                "UPDATE exhibit_applications SET status='issued', issued_at=?,"
                " permit_id=? WHERE id=?", (ts, permit_id, app_id))
            self.conn.commit()  # 签发后该单预计量继续按「已签发」规则入账
            permit = self._permit_row(permit_id)
            return {"replayed": False,
                    "permit": self._permit_view(permit),
                    "application": self.get_application(app_id)}

    # ---------- 许可查询 ----------
    def list_permits(self):
        with self.mu:
            rows = self.conn.execute(
                "SELECT * FROM exhibit_permits ORDER BY id").fetchall()
            out = []
            for p in rows:
                app = self._app_row(p["application_id"])
                books = [{"book_id": it["book_id"], "estimated_lux": it["estimated_lux"]}
                         for it in self._app_books(p["application_id"])]
                out.append({"permit_id": p["id"], "application_id": p["application_id"],
                             "status": "issued", "period": interval_view(
                                 p["period_start"], p["period_end"]),
                             "issued_at": p["issued_at"], "books": books,
                             "app_status": app["status"]})
            return {"permits": out}

    def _period_coverage(self, bid, a, b):
        """某展期区间被实测覆盖的分钟明细（同册实测互不重叠）。"""
        cov = []
        covered_minutes = 0
        for m in self._measurements(bid):
            lo = max(a, m["start_min"])
            hi = min(b, m["end_min"])
            if hi > lo:
                mins = hi - lo
                covered_minutes += mins
                cov.append({"record_id": m["record_id"], "lux": m["lux"],
                            "measurement_interval": interval_view(
                                m["start_min"], m["end_min"]),
                            "overlap": interval_view(lo, hi),
                            "covered_minutes": mins})
        return cov, covered_minutes, b - a - covered_minutes

    def _permit_view(self, permit):
        app_id = permit["application_id"]
        items = self._app_books(app_id)
        books = []
        for it in items:
            bid, q = it["book_id"], it["estimated_lux"]
            lim = self._limit_row(bid)
            cov, covered, uncovered = self._period_coverage(
                bid, permit["period_start"], permit["period_end"])
            # 当前完整台账下，扫描本许可展期触及的窗口，如实记录是否已被实测推超限
            led = WeightedLedger()
            for m in self._measurements(bid):
                led.add(m["start_min"], m["end_min"], m["lux"])
            for p2 in self.conn.execute(
                    "SELECT * FROM exhibit_permits ORDER BY id").fetchall():
                for it2 in self._app_books(p2["application_id"]):
                    if it2["book_id"] != bid:
                        continue
                    cuts = [(m["start_min"], m["end_min"])
                            for m in self._measurements(bid)]
                    for a, b2 in subtract_intervals(
                            (p2["period_start"], p2["period_end"]), cuts):
                        led.add(a, b2, it2["estimated_lux"])
            led.finalize()
            cap = lim["lux_minutes"] if lim else None
            # 本许可自身的预计段已在台账中（未覆盖部分）；用 check_add 的零新增扫描
            cur_check = led.check_add(permit["period_start"], permit["period_end"],
                                      0, cap if cap is not None else 1 << 60)
            books.append({
                "book_id": bid,
                "title": self._book_title(bid),
                "limit_lux_minutes": cap,
                "estimated_lux": q,
                "period_minutes": permit["period_end"] - permit["period_start"],
                "measurement_covered_minutes": covered,
                "estimated_minutes_uncovered": uncovered,
                "coverage": cov,
                "current_window_check": {
                    "cap": cap,
                    "violating_count": cur_check["violating_count"],
                    "worst_window": cur_check["worst_window"],
                    "violation_range": cur_check["violation_range"],
                    "passed": cur_check["passed"]},
                "note": ("实测已确认超限，事实与原许可均保留"
                         if cap is not None and not cur_check["passed"] else None),
            })
        return {
            "permit_id": permit["id"], "application_id": app_id,
            "period": interval_view(permit["period_start"], permit["period_end"]),
            "issued_at": permit["issued_at"],
            "window_minutes": WINDOW_MINUTES,
            "snapshot": json.loads(permit["snapshot_json"]),
            "books": books,
        }

    def get_permit(self, permit_id):
        with self.mu:
            return self._permit_view(self._permit_row(permit_id))
