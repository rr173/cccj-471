"""数字阅览：母图登记、图版制作、按矩形授权、版本发布与遮盖渲染。

模型
----
- 母图（master）：为已建档的（书, 折叶实物, 叶, 面）登记的不可替换 RGB PNG；
- 图版（plate）：画幅 + 若干摆放。每个摆放的素材是母图或已保存图版，依次：
  裁取矩形 → 顺时针转四分之一圈的整数倍 → 把旋转后矩形的左上角放到指定坐标。
  摆放从下往上叠放，可重复使用；超出画幅的部分裁掉；未覆盖处透明，
  只有实际覆盖（alpha>0）的素材能挡住底层；
- 授权（rights）：按母图 + 矩形开放 / 撤回，初始没有开放区域。开放增加覆盖，
  撤回从当前开放范围减去指定区域。每次变更写入一条事件，事件 id 即全局授权纪元；
- 版本（version）：发布图版得到独立、可长期引用的版号；尺寸与每个位置原本
  可见的素材随发布固定。某像素只有在该版发布时开放且此后一直开放才继续显示，
  否则以不透明黑色遮盖（遮住的顶层像素也不露出底下的内容）。

坐标约定：原点在图像左上角，整数像素，矩形为左闭右开 [x, x+w) × [y, y+h)。

一致性：所有读写在调用方传入的同一把锁（与业务服务共用）下完成，
一次发布或取图总是对应一个完整的授权状态；全部状态落 SQLite，重启后有效。
"""
from __future__ import annotations

import array
import base64
import binascii
import hashlib
import json
import zlib
from datetime import datetime, timezone

from .pngcodec import PNGError
from .pngcodec import decode as png_decode
from .pngcodec import encode as png_encode
from .service import ServiceError

MAX_DIM = 2048                 # 母图 / 画幅单边最大像素
MAX_PIXELS = 1024 * 1024       # 画幅最大总像素

_PROV_CODE = next(c for c in ("i", "l") if array.array(c).itemsize == 4)

LEAVES = ("leaf1", "leaf2")
SIDES = ("recto", "verso")

_BLACK_PIXEL = b"\x00\x00\x00\xff"   # 遮盖：不透明黑色


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


# ---------------- 矩形代数（左闭右开、整数像素、原点左上） ----------------
def _clip_rect(x, y, w, h, bound_w, bound_h):
    """把矩形裁到 [0,bound_w)x[0,bound_h)；完全在外返回 None。"""
    x2, y2 = min(x + w, bound_w), min(y + h, bound_h)
    x, y = max(x, 0), max(y, 0)
    if x2 <= x or y2 <= y:
        return None
    return x, y, x2 - x, y2 - y


def _rect_subtract(rect, cut):
    """rect 减去 cut，返回 0..4 个剩余矩形。"""
    x, y, w, h = rect
    cx, cy, cw, ch = cut
    ix, iy = max(x, cx), max(y, cy)
    ix2, iy2 = min(x + w, cx + cw), min(y + h, cy + ch)
    if ix2 <= ix or iy2 <= iy:
        return [rect]                      # 不相交
    out = []
    if iy > y:                             # 上
        out.append((x, y, w, iy - y))
    if iy2 < y + h:                        # 下
        out.append((x, iy2, w, y + h - iy2))
    if ix > x:                             # 左（中间条带）
        out.append((x, iy, ix - x, iy2 - iy))
    if ix2 < x + w:                        # 右
        out.append((ix2, iy, x + w - ix2, iy2 - iy))
    return out


def _rects_subtract(rects, cut):
    out = []
    for r in rects:
        out.extend(_rect_subtract(r, cut))
    return out


def _parse_rect(value, what="rect"):
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise ServiceError(400, "bad_rect", f"{what} 须为 [x, y, w, h] 四元组")
    if not all(_is_int(v) for v in value):
        raise ServiceError(400, "bad_rect", f"{what} 的坐标与尺寸须为整数")
    x, y, w, h = value
    if w < 1 or h < 1:
        raise ServiceError(400, "bad_rect", f"{what} 的 w、h 须为正整数")
    return x, y, w, h


def _fill_bitmap(bmp, width, rect, value):
    x, y, w, h = rect
    row = bytes([value]) * w
    for yy in range(y, y + h):
        start = yy * width + x
        bmp[start:start + w] = row


class _Material:
    """渲染用素材：RGBA 字节 + 每像素来源（母图 id 与母图内偏移，-1 表示透明）。"""
    __slots__ = ("width", "height", "rgba", "prov")

    def __init__(self, width, height, rgba, prov):
        self.width = width
        self.height = height
        self.rgba = rgba      # bytes，长 4*w*h
        self.prov = prov      # array('i')，前 w*h 个为 master_id，后 w*h 个为源偏移


class ViewerService:
    def __init__(self, conn, mu):
        self.conn = conn
        self.mu = mu          # 与 RebindService 共用的 threading.RLock

    # ---------------- 基础 ----------------
    def _book_row(self, book_id):
        row = self.conn.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "book_not_found", f"书 {book_id} 不存在")
        return row

    def _master_row(self, master_id):
        row = self.conn.execute("SELECT * FROM masters WHERE id=?", (master_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "master_not_found", f"母图 {master_id} 不存在")
        return row

    def _plate_row(self, plate_id):
        row = self.conn.execute("SELECT * FROM plates WHERE id=?", (plate_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "plate_not_found", f"图版 {plate_id} 不存在")
        return row

    def _epoch(self):
        """当前全局授权纪元（最近一次开放/撤回事件的 id，初始为 0）。"""
        return self.conn.execute(
            "SELECT COALESCE(MAX(id),0) e FROM rights_events").fetchone()["e"]

    # ---------------- 母图登记（不可替换） ----------------
    def register_master(self, book_id, spec, raw_png=None, query=None):
        with self.mu:
            self._book_row(book_id)
            spec = spec or {}
            query = query or {}

            def field(name):
                v = spec.get(name)
                return v if v is not None else query.get(name)

            barcode, leaf, side = field("object"), field("leaf"), field("side")
            obj = self.conn.execute(
                "SELECT * FROM objects WHERE book_id=? AND barcode=?",
                (book_id, barcode)).fetchone()
            if obj is None:
                raise ServiceError(404, "object_not_found",
                                   f"折叶实物 {barcode!r} 在书 {book_id} 中未登记")
            if leaf not in LEAVES:
                raise ServiceError(400, "bad_leaf", f"leaf 须为 {LEAVES} 之一")
            if side not in SIDES:
                raise ServiceError(400, "bad_side", f"side 须为 {SIDES} 之一")

            png_bytes = raw_png
            if png_bytes is None:
                b64 = spec.get("png_base64")
                if not b64:
                    raise ServiceError(400, "png_required",
                                       "须提供 PNG：image/png 原始请求体或 png_base64 字段")
                try:
                    png_bytes = base64.b64decode(b64, validate=True)
                except (binascii.Error, ValueError):
                    raise ServiceError(400, "bad_base64", "png_base64 不是合法 base64")
            try:
                w, h, channels, _raw = png_decode(png_bytes)
            except PNGError as e:
                raise ServiceError(400, "bad_png", f"PNG 解码失败：{e}")
            if channels != 3:
                raise ServiceError(400, "not_rgb",
                                   "母图须为 RGB PNG（不接受透明通道 / 灰度 / 调色板）")
            if w > MAX_DIM or h > MAX_DIM:
                raise ServiceError(400, "too_large", f"母图单边不能超过 {MAX_DIM} 像素")

            dup = self.conn.execute(
                "SELECT id FROM masters WHERE object_id=? AND leaf=? AND side=?",
                (obj["id"], leaf, side)).fetchone()
            if dup is not None:
                raise ServiceError(409, "master_exists",
                                   f"该叶面已登记母图 {dup['id']}，母图不可替换")

            digest = hashlib.sha256(png_bytes).hexdigest()
            cur = self.conn.execute(
                "INSERT INTO masters(book_id, object_id, leaf, side, width, height, png, sha256, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (book_id, obj["id"], leaf, side, w, h, png_bytes, digest, _now()))
            self.conn.commit()
            return self._master_view(self._master_row(cur.lastrowid))

    def _master_view(self, row):
        obj = self.conn.execute("SELECT barcode FROM objects WHERE id=?",
                                (row["object_id"],)).fetchone()
        return {
            "master_id": row["id"],
            "book_id": row["book_id"],
            "object": obj["barcode"] if obj else row["object_id"],
            "leaf": row["leaf"],
            "side": row["side"],
            "width": row["width"],
            "height": row["height"],
            "sha256": row["sha256"],
            "created_at": row["created_at"],
        }

    def list_masters(self, book_id):
        with self.mu:
            self._book_row(book_id)
            rows = self.conn.execute(
                "SELECT * FROM masters WHERE book_id=? ORDER BY id", (book_id,)).fetchall()
            return {"masters": [self._master_view(r) for r in rows]}

    # ---------------- 素材装载与图版渲染 ----------------
    def _load_master_material(self, master_id, cache):
        key = ("m", master_id)
        if key in cache:
            return cache[key]
        row = self._master_row(master_id)
        w, h, channels, raw = png_decode(row["png"])
        n = w * h
        rgba = bytearray(4 * n)
        rgba[0::4] = raw[0::3]
        rgba[1::4] = raw[1::3]
        rgba[2::4] = raw[2::3]
        rgba[3::4] = b"\xff" * n
        prov = array.array(_PROV_CODE, [master_id]) * n
        prov.extend(range(n))
        mat = _Material(w, h, bytes(rgba), prov)
        cache[key] = mat
        return mat

    def _load_plate_material(self, plate_id, cache):
        key = ("p", plate_id)
        if key in cache:
            return cache[key]
        row = self._plate_row(plate_id)
        w, h = row["width"], row["height"]
        rgba = zlib.decompress(row["rgba"])
        prov = array.array(_PROV_CODE)
        prov.frombytes(zlib.decompress(row["prov"]))
        mat = _Material(w, h, rgba, prov)
        cache[key] = mat
        return mat

    def _render(self, width, height, placements):
        """按摆放顺序（从下往上）渲染画幅，返回 (rgba bytes, prov array)。"""
        n = width * height
        rgba = bytearray(4 * n)
        prov = array.array(_PROV_CODE, [-1]) * (2 * n)
        cache = {}
        for pl in placements:
            if "master" in pl:
                mat = self._load_master_material(pl["master"], cache)
            else:
                mat = self._load_plate_material(pl["plate"], cache)
            cx, cy, cw, ch = pl["crop"]
            k = pl["rotate"]
            px, py = pl["at"]
            sw, sn = mat.width, mat.width * mat.height
            mrgba, mprov = mat.rgba, mat.prov
            for j in range(ch):
                sy = cy + j
                for i in range(cw):
                    sx = cx + i
                    if k == 0:
                        rx, ry = i, j
                    elif k == 1:                 # 顺时针 90°
                        rx, ry = ch - 1 - j, i
                    elif k == 2:                 # 180°
                        rx, ry = cw - 1 - i, ch - 1 - j
                    else:                        # 顺时针 270°
                        rx, ry = j, cw - 1 - i
                    dx, dy = px + rx, py + ry
                    if dx < 0 or dy < 0 or dx >= width or dy >= height:
                        continue                 # 超出画幅裁掉
                    sidx = sy * sw + sx
                    if mrgba[4 * sidx + 3] == 0:
                        continue                 # 透明处不覆盖底层
                    didx = dy * width + dx
                    rgba[4 * didx:4 * didx + 4] = mrgba[4 * sidx:4 * sidx + 4]
                    prov[didx] = mprov[sidx]
                    prov[n + didx] = mprov[sn + sidx]
        return bytes(rgba), prov

    def _normalize_placement(self, book_id, idx, p):
        if not isinstance(p, dict):
            raise ServiceError(400, "bad_placement", f"第 {idx} 个摆放须为对象")
        has_master, has_plate = "master" in p, "plate" in p
        if has_master == has_plate:
            raise ServiceError(400, "bad_placement",
                               f"第 {idx} 个摆放须且只须给出 master 或 plate 之一")
        if has_master:
            if not _is_int(p["master"]):
                raise ServiceError(400, "bad_placement", "master 须为母图 id")
            row = self._master_row(p["master"])
            if row["book_id"] != book_id:
                raise ServiceError(400, "bad_placement", f"母图 {p['master']} 不属于书 {book_id}")
            ref = {"master": p["master"]}
        else:
            if not _is_int(p["plate"]):
                raise ServiceError(400, "bad_placement", "plate 须为图版 id")
            row = self._plate_row(p["plate"])
            if row["book_id"] != book_id:
                raise ServiceError(400, "bad_placement", f"图版 {p['plate']} 不属于书 {book_id}")
            ref = {"plate": p["plate"]}
        src_w, src_h = row["width"], row["height"]

        if p.get("crop") is None:
            crop = (0, 0, src_w, src_h)
        else:
            crop = _parse_rect(p["crop"], "crop")
        cx, cy, cw, ch = crop
        if cx < 0 or cy < 0 or cx + cw > src_w or cy + ch > src_h:
            raise ServiceError(400, "bad_crop",
                               f"第 {idx} 个摆放的裁取矩形 [{cx},{cy},{cw},{ch}] "
                               f"超出素材范围 {src_w}x{src_h}")
        rotate = p.get("rotate", 0)
        if not _is_int(rotate) or not 0 <= rotate <= 3:
            raise ServiceError(400, "bad_rotate", "rotate 须为 0..3（顺时针四分之一圈数）")
        at = p.get("at")
        if not isinstance(at, (list, tuple)) or len(at) != 2 or not all(_is_int(v) for v in at):
            raise ServiceError(400, "bad_at", "at 须为 [x, y] 整数坐标（旋转后矩形左上角）")
        return {**ref, "crop": [cx, cy, cw, ch], "rotate": rotate, "at": [at[0], at[1]]}

    # ---------------- 图版制作 ----------------
    def create_plate(self, book_id, spec):
        with self.mu:
            self._book_row(book_id)
            spec = spec or {}
            width, height = spec.get("width"), spec.get("height")
            if (not _is_int(width) or not _is_int(height)
                    or not 1 <= width <= MAX_DIM or not 1 <= height <= MAX_DIM):
                raise ServiceError(400, "bad_canvas", f"画幅宽高须为 1..{MAX_DIM} 的整数")
            if width * height > MAX_PIXELS:
                raise ServiceError(400, "bad_canvas", f"画幅总像素不能超过 {MAX_PIXELS}")
            pl_specs = spec.get("placements") or []
            if not isinstance(pl_specs, list):
                raise ServiceError(400, "bad_placements", "placements 须为列表（从下往上）")
            name = spec.get("name") or ""
            if not isinstance(name, str):
                raise ServiceError(400, "bad_name", "name 须为字符串")

            normalized = [self._normalize_placement(book_id, i, p)
                          for i, p in enumerate(pl_specs)]
            rgba, prov = self._render(width, height, normalized)
            prov_bytes = prov.tobytes()
            cur = self.conn.execute(
                "INSERT INTO plates(book_id, name, width, height, placements_json, rgba, prov, created_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (book_id, name, width, height,
                 json.dumps(normalized, ensure_ascii=False),
                 zlib.compress(rgba), zlib.compress(prov_bytes), _now()))
            self.conn.commit()
            return self._plate_view(self._plate_row(cur.lastrowid))

    def _plate_view(self, row):
        return {
            "plate_id": row["id"],
            "book_id": row["book_id"],
            "name": row["name"],
            "width": row["width"],
            "height": row["height"],
            "placements": json.loads(row["placements_json"]),
            "created_at": row["created_at"],
        }

    def list_plates(self, book_id):
        with self.mu:
            self._book_row(book_id)
            rows = self.conn.execute(
                "SELECT * FROM plates WHERE book_id=? ORDER BY id", (book_id,)).fetchall()
            return {"plates": [self._plate_view(r) for r in rows]}

    def get_plate(self, book_id, plate_id):
        with self.mu:
            self._book_row(book_id)
            row = self._plate_row(plate_id)
            if row["book_id"] != book_id:
                raise ServiceError(404, "plate_not_found", f"图版 {plate_id} 不属于书 {book_id}")
            return self._plate_view(row)

    # ---------------- 授权（开放 / 撤回） ----------------
    def change_rights(self, book_id, kind, spec):
        """kind: 'open' 增加覆盖；'revoke' 从当前开放范围减去指定区域。"""
        with self.mu:
            self._book_row(book_id)
            spec = spec or {}
            mid = spec.get("master")
            if not _is_int(mid):
                raise ServiceError(400, "bad_master", "须给出 master（母图 id）")
            m = self._master_row(mid)
            if m["book_id"] != book_id:
                raise ServiceError(404, "master_not_found", f"母图 {mid} 不属于书 {book_id}")
            rect = _parse_rect(spec.get("rect"))
            clipped = _clip_rect(*rect, m["width"], m["height"])
            if clipped is None:
                raise ServiceError(400, "bad_rect",
                                   f"矩形 {list(rect)} 与母图范围 {m['width']}x{m['height']} 无交集")

            rows = self.conn.execute(
                "SELECT x, y, w, h FROM rights_open WHERE master_id=?", (mid,)).fetchall()
            rects = [(r["x"], r["y"], r["w"], r["h"]) for r in rows]
            if kind == "open":
                rects = _rects_subtract(rects, clipped) + [clipped]
            else:
                rects = _rects_subtract(rects, clipped)
            self.conn.execute("DELETE FROM rights_open WHERE master_id=?", (mid,))
            self.conn.executemany(
                "INSERT INTO rights_open(master_id, x, y, w, h) VALUES (?,?,?,?,?)",
                [(mid, x, y, w, h) for (x, y, w, h) in rects])
            cur = self.conn.execute(
                "INSERT INTO rights_events(master_id, kind, x, y, w, h, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (mid, kind, *clipped, _now()))
            self.conn.commit()
            return {
                "master": mid,
                "kind": kind,
                "rect": list(clipped),
                "epoch": cur.lastrowid,
                "open_rects": [list(r) for r in sorted(rects)],
            }

    def rights_status(self, book_id, master_id):
        with self.mu:
            self._book_row(book_id)
            m = self._master_row(master_id)
            if m["book_id"] != book_id:
                raise ServiceError(404, "master_not_found", f"母图 {master_id} 不属于书 {book_id}")
            rows = self.conn.execute(
                "SELECT x, y, w, h FROM rights_open WHERE master_id=? ORDER BY y, x",
                (master_id,)).fetchall()
            return {
                "master": master_id,
                "epoch": self._epoch(),
                "open_rects": [[r["x"], r["y"], r["w"], r["h"]] for r in rows],
            }

    # ---------------- 发布与阅览 ----------------
    def publish(self, book_id, plate_id):
        """发布图版：固定尺寸与发布时授权纪元，快照涉及母图的当前开放区域。"""
        with self.mu:
            self._book_row(book_id)
            plate = self._plate_row(plate_id)
            if plate["book_id"] != book_id:
                raise ServiceError(404, "plate_not_found", f"图版 {plate_id} 不属于书 {book_id}")
            epoch = self._epoch()
            prov = array.array(_PROV_CODE)
            prov.frombytes(zlib.decompress(plate["prov"]))
            n = plate["width"] * plate["height"]
            involved = sorted({prov[i] for i in range(n) if prov[i] >= 0})
            cur = self.conn.execute(
                "INSERT INTO versions(plate_id, book_id, epoch, width, height, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (plate_id, book_id, epoch, plate["width"], plate["height"], _now()))
            vid = cur.lastrowid
            for mid in involved:
                rows = self.conn.execute(
                    "SELECT x, y, w, h FROM rights_open WHERE master_id=?", (mid,)).fetchall()
                self.conn.executemany(
                    "INSERT INTO version_open(version_id, master_id, x, y, w, h) VALUES (?,?,?,?,?,?)",
                    [(vid, mid, r["x"], r["y"], r["w"], r["h"]) for r in rows])
            self.conn.commit()
            return {
                "version_id": vid,
                "plate_id": plate_id,
                "book_id": book_id,
                "epoch": epoch,
                "width": plate["width"],
                "height": plate["height"],
                "masters": involved,
                "url": f"/versions/{vid}/image.png",
            }

    def list_versions(self, book_id):
        with self.mu:
            self._book_row(book_id)
            rows = self.conn.execute(
                "SELECT * FROM versions WHERE book_id=? ORDER BY id", (book_id,)).fetchall()
            return {"versions": [{
                "version_id": r["id"],
                "plate_id": r["plate_id"],
                "epoch": r["epoch"],
                "width": r["width"],
                "height": r["height"],
                "created_at": r["created_at"],
                "url": f"/versions/{r['id']}/image.png",
            } for r in rows]}

    def render_version_image(self, version_id):
        """渲染某版号当前应有的 PNG：发布时开放且此后一直开放的像素才显示。

        显示集 = 发布时开放区域快照 − 发布后的全部撤回区域；
        被遮盖处一律不透明黑色（不露出底层），未覆盖处保持透明。
        """
        with self.mu:
            v = self.conn.execute("SELECT * FROM versions WHERE id=?", (version_id,)).fetchone()
            if v is None:
                raise ServiceError(404, "version_not_found", f"版号 {version_id} 不存在")
            plate = self._plate_row(v["plate_id"])
            w, h = v["width"], v["height"]
            n = w * h
            rgba = zlib.decompress(plate["rgba"])
            prov = array.array(_PROV_CODE)
            prov.frombytes(zlib.decompress(plate["prov"]))

            allowed = {}
            for mid in {prov[i] for i in range(n) if prov[i] >= 0}:
                m = self._master_row(mid)
                bmp = bytearray(m["width"] * m["height"])
                for r in self.conn.execute(
                        "SELECT x, y, w, h FROM version_open WHERE version_id=? AND master_id=?",
                        (version_id, mid)).fetchall():
                    _fill_bitmap(bmp, m["width"], (r["x"], r["y"], r["w"], r["h"]), 1)
                for r in self.conn.execute(
                        "SELECT x, y, w, h FROM rights_events"
                        " WHERE master_id=? AND kind='revoke' AND id>?",
                        (mid, v["epoch"])).fetchall():
                    _fill_bitmap(bmp, m["width"], (r["x"], r["y"], r["w"], r["h"]), 0)
                allowed[mid] = bmp

            out = bytearray(4 * n)
            for i in range(n):
                mid = prov[i]
                if mid < 0:
                    continue                       # 未覆盖：透明
                if allowed[mid][prov[n + i]]:
                    out[4 * i:4 * i + 4] = rgba[4 * i:4 * i + 4]
                else:
                    out[4 * i:4 * i + 4] = _BLACK_PIXEL
            meta = {
                "version_id": version_id,
                "plate_id": v["plate_id"],
                "epoch": v["epoch"],
                "width": w,
                "height": h,
            }
            return png_encode(w, h, 4, bytes(out)), meta
