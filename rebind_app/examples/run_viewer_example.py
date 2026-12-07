#!/usr/bin/env python3
"""数字阅览例子：母图登记 → 图版制作 → 授权 → 发布 → 撤回/重新开放 → 旧版号与新版号。

用小图展示实际像素差异：
- 母图 A：4x4，16 个像素颜色各异，打印时用 0-9a-f 表示（索引 = y*4+x）；
- 母图 B：4x4，左半绿色 'L'，右半蓝色 'R'；
- '#' 表示被遮盖的不透明黑色，'·' 表示未覆盖的透明。

在本仓库根目录运行：
    python3 examples/run_viewer_example.py
"""
import base64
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
from rebind.pngcodec import decode as png_decode, encode as png_encode  # noqa: E402
from rebind.server import make_handler     # noqa: E402
from rebind.service import RebindService   # noqa: E402
from rebind.viewer import ViewerService    # noqa: E402

TOKEN = "demo-staff-token"

# ---------------- 小图素材 ----------------
A_COLOR = [(30 + i * 14, 255 - i * 10, (60 + i * 37) % 256) for i in range(16)]
B_LEFT = (46, 204, 64)     # 'L'
B_RIGHT = (41, 98, 255)    # 'R'
COLOR_CHAR = {c: "0123456789abcdef"[i] for i, c in enumerate(A_COLOR)}
COLOR_CHAR[B_LEFT] = "L"
COLOR_CHAR[B_RIGHT] = "R"


def make_master_a_png():
    raw = bytearray()
    for y in range(4):
        for x in range(4):
            raw += bytes(A_COLOR[y * 4 + x])
    return png_encode(4, 4, 3, bytes(raw))


def make_master_b_png():
    raw = bytearray()
    for _y in range(4):
        for x in range(4):
            raw += bytes(B_LEFT if x < 2 else B_RIGHT)
    return png_encode(4, 4, 3, bytes(raw))


def to_grid(png_bytes):
    """把阅览 PNG 解码为字符网格：0-9a-f/L/R 素材像素，# 遮盖，· 透明。"""
    w, h, channels, raw = png_decode(png_bytes)
    assert channels == 4, "阅览图应为 RGBA"
    rows = []
    for y in range(h):
        line = []
        for x in range(w):
            i = 4 * (y * w + x)
            r, g, b, a = raw[i], raw[i + 1], raw[i + 2], raw[i + 3]
            if a == 0:
                line.append("·")
            elif (r, g, b) == (0, 0, 0):
                line.append("#")
            else:
                line.append(COLOR_CHAR.get((r, g, b), "?"))
        rows.append("".join(line))
    return rows


# ---------------- 最小 HTTP 客户端 ----------------
class Client:
    def __init__(self, base, token=None):
        self.base = base
        self.token = token

    def call(self, method, path, body=None, raw=None, ctype="application/json"):
        headers = {}
        data = None
        if raw is not None:
            data, headers["Content-Type"] = raw, ctype
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["X-Staff-Token"] = self.token
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req) as resp:
                payload = resp.read()
                if resp.headers.get("Content-Type", "").startswith("image/png"):
                    return resp.status, payload
                return resp.status, json.loads(payload.decode("utf-8"))
        except urllib.error.HTTPError as e:
            payload = e.read()
            try:
                return e.code, json.loads(payload.decode("utf-8"))
            except json.JSONDecodeError:
                return e.code, payload

    def get(self, path):
        return self.call("GET", path)

    def post(self, path, body=None):
        return self.call("POST", path, body=body)


def banner(text):
    print("\n" + "=" * 72)
    print(text)
    print("=" * 72)


def show(title, status, payload, keys=None):
    print(f"\n--- {title}  [HTTP {status}]")
    if keys:
        payload = {k: payload.get(k) for k in keys}
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def expect_grid(title, png_bytes, expected_rows):
    rows = to_grid(png_bytes)
    print(f"\n--- {title}")
    print("\n".join(rows))
    assert rows == list(expected_rows), (
        f"{title} 与预期不符\n实际:\n" + "\n".join(rows)
        + "\n预期:\n" + "\n".join(expected_rows))
    return rows


def start_server(db_path):
    service = RebindService(connect(db_path))
    viewer = ViewerService(service.conn, service.mu)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0),
                                make_handler(service, viewer, staff_token=TOKEN))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, httpd.server_address[1]


# ---------------- 场景 ----------------
def main():
    db_path = os.path.join(tempfile.mkdtemp(prefix="rebind-viewer-"), "viewer.db")
    httpd, port = start_server(db_path)
    print(f"本地服务已启动: http://127.0.0.1:{port}  (db={db_path})")
    print("图例：0-9a-f=母图A各像素  L/R=母图B左/右半  #=不透明黑遮盖  ·=透明")

    staff = Client(f"http://127.0.0.1:{port}", token=TOKEN)
    reader = Client(f"http://127.0.0.1:{port}")          # 公开读者（无令牌）

    # ---- 建档（沿用原有业务接口） ----
    st, book = staff.post("/books", {
        "title": "数字阅览演示手稿",
        "fascicles": [{"seq": 1, "layers": 2}],
        "objects": ["LEAF-A", "LEAF-B"],
        "allowed_orders": [{"fascicle_seq": 1, "layers": ["LEAF-A", "LEAF-B"]}],
    })
    assert st == 201, book
    bid = book["id"]
    print(f"\n--- 建档完成：书 {bid}（折叶 LEAF-A、LEAF-B）  [HTTP {st}]")

    # ---- 权限：工作人员接口不对公众开放 ----
    banner("权限：登记母图 / 制作 / 授权 / 发布仅供工作人员；公开接口只有阅览图")
    st, r = reader.post(f"/books/{bid}/masters", {"object": "LEAF-A", "leaf": "leaf1",
                                                  "side": "recto", "png_base64": "AAAA"})
    show("读者（无令牌）尝试登记母图 → 403", st, r)
    assert st == 403
    st, r = reader.get(f"/books/{bid}/plates")
    show("读者尝试查看制作中的图版 → 403", st, r)
    assert st == 403
    st, r = reader.get("/versions/999/image.png")
    show("读者访问不存在的版号 → 404（公开接口不需要令牌）", st, r)
    assert st == 404

    # ---- 登记母图（不可替换的 RGB PNG） ----
    banner("登记母图：为已建档的书/折叶/叶面登记 RGB PNG（不可替换）")
    st, ma = staff.call("POST",
                        f"/books/{bid}/masters?object=LEAF-A&leaf=leaf1&side=recto",
                        raw=make_master_a_png(), ctype="image/png")
    show("母图 A（LEAF-A / leaf1 / recto，4x4，image/png 原始上传）", st, ma,
         keys=["master_id", "object", "leaf", "side", "width", "height"])
    assert st == 201
    master_a = ma["master_id"]

    st, mb = staff.post(f"/books/{bid}/masters", {
        "object": "LEAF-B", "leaf": "leaf1", "side": "recto",
        "png_base64": base64.b64encode(make_master_b_png()).decode("ascii")})
    show("母图 B（LEAF-B / leaf1 / recto，4x4，JSON base64）", st, mb,
         keys=["master_id", "object", "width", "height"])
    assert st == 201
    master_b = mb["master_id"]

    rgba_png = png_encode(2, 2, 4, bytes([255, 0, 0, 255] * 4))
    st, r = staff.post(f"/books/{bid}/masters", {
        "object": "LEAF-A", "leaf": "leaf2", "side": "recto",
        "png_base64": base64.b64encode(rgba_png).decode("ascii")})
    show("RGBA PNG 不是 RGB → 400", st, r)
    assert st == 400 and r["error"]["code"] == "not_rgb"

    st, r = staff.post(f"/books/{bid}/masters", {
        "object": "LEAF-A", "leaf": "leaf2", "side": "recto", "png_base64": "aGVsbG8="})
    show("非 PNG 字节 → 400", st, r)
    assert st == 400

    st, r = staff.post(f"/books/{bid}/masters", {
        "object": "LEAF-A", "leaf": "leaf1", "side": "recto",
        "png_base64": base64.b64encode(make_master_a_png()).decode("ascii")})
    show("同一叶面重复登记 → 409（母图不可替换）", st, r)
    assert st == 409

    st, r = staff.get(f"/books/{bid}/masters/{master_a}/rights")
    show("初始授权：没有任何开放区域", st, r)
    assert r["open_rects"] == []

    # ---- 制作图版 P1 ----
    banner("制作图版 P1（8x8）：裁取 → 顺时针旋转 → 定位；从下到上叠放，超出画幅裁掉")
    p1_spec = {
        "name": "P1：A 全图 + 旋转细节 + B 叠压 + 边缘裁切",
        "width": 8, "height": 8,
        "placements": [
            {"master": master_a, "crop": [0, 0, 4, 4], "rotate": 0, "at": [0, 0]},
            {"master": master_a, "crop": [0, 0, 2, 2], "rotate": 1, "at": [4, 0]},
            {"master": master_b, "crop": [0, 0, 4, 4], "rotate": 0, "at": [2, 2]},
            {"master": master_a, "crop": [0, 0, 4, 4], "rotate": 0, "at": [6, 4]},
            {"master": master_a, "crop": [1, 1, 2, 2], "rotate": 2, "at": [6, 6]},
        ],
    }
    st, p1 = staff.post(f"/books/{bid}/plates", p1_spec)
    show("P1 已保存（摆放 1-5 自下而上）", st, p1, keys=["plate_id", "width", "height"])
    assert st == 201
    p1_id = p1["plate_id"]

    st, r = staff.post(f"/books/{bid}/plates", {
        "width": 4, "height": 4,
        "placements": [{"master": master_a, "crop": [2, 2, 3, 3], "at": [0, 0]}]})
    show("裁取矩形超出素材范围 → 400", st, r)
    assert st == 400
    st, r = staff.post(f"/books/{bid}/plates", {
        "width": 4, "height": 4,
        "placements": [{"master": master_a, "rotate": 5, "at": [0, 0]}]})
    show("rotate 不是 0..3 → 400", st, r)
    assert st == 400

    # ---- 初始没有开放区域：V0 全部遮盖 ----
    banner("发布 V0：初始没有开放区域 → 覆盖处一律不透明黑，未覆盖处透明")
    st, v0 = staff.post(f"/books/{bid}/plates/{p1_id}/publish")
    show("发布 V0", st, v0, keys=["version_id", "epoch", "url"])
    assert st == 201
    st, png = reader.get(v0["url"])
    assert st == 200
    expect_grid("V0 阅览图（公开接口，无需令牌）", png, [
        "######··",
        "######··",
        "######··",
        "######··",
        "··######",
        "··######",
        "······##",
        "······##",
    ])

    # ---- 开放授权后发布 V1 ----
    banner("授权：开放 A 全图、B 左半 → 发布 V1（后来开放的区域只出现在新版本）")
    st, r = staff.post(f"/books/{bid}/rights/open", {"master": master_a, "rect": [0, 0, 4, 4]})
    show("开放 A [0,0,4,4]", st, r, keys=["epoch", "open_rects"])
    st, r = staff.post(f"/books/{bid}/rights/open", {"master": master_b, "rect": [0, 0, 2, 4]})
    show("开放 B 左半 [0,0,2,4]", st, r, keys=["epoch", "open_rects"])

    st, v1 = staff.post(f"/books/{bid}/plates/{p1_id}/publish")
    show("发布 V1", st, v1, keys=["version_id", "epoch", "url"])
    v1_id = v1["version_id"]
    st, png = reader.get(v1["url"])
    expect_grid("V1：A 全图可见；B 右半未开放被遮盖；边缘裁切与透明可见", png, [
        "012340··",
        "456751··",
        "89LL##··",
        "cdLL##··",
        "··LL##01",
        "··LL##45",
        "······a9",
        "······65",
    ])

    # ---- 撤回：跟随原始像素影响所有引用 ----
    banner("撤回 A 的 [0,0,1,1]（像素 0）→ 旧版号 V1 立即遮盖，含旋转/重复出现的位置")
    st, r = staff.post(f"/books/{bid}/rights/revoke", {"master": master_a, "rect": [0, 0, 1, 1]})
    show("撤回 A [0,0,1,1]", st, r, keys=["epoch", "open_rects"])
    st, png = reader.get(v1["url"])
    expect_grid("V1（撤回后）：像素 0 的三处出现（0,0)、(5,0)、(6,4) 同时变黑", png, [
        "#1234#··",
        "456751··",
        "89LL##··",
        "cdLL##··",
        "··LL###1",
        "··LL##45",
        "······a9",
        "······65",
    ])

    # ---- 重新开放不影响旧版号；新版号才包含 ----
    banner("重新开放 A[0,0,1,1]、开放 B 右半 → V1 不变；发布 V2 才包含新开放区域")
    st, r = staff.post(f"/books/{bid}/rights/open", {"master": master_a, "rect": [0, 0, 1, 1]})
    show("重新开放 A [0,0,1,1]", st, r, keys=["epoch", "open_rects"])
    st, r = staff.post(f"/books/{bid}/rights/open", {"master": master_b, "rect": [2, 0, 2, 4]})
    show("开放 B 右半 [2,0,2,4]", st, r, keys=["epoch", "open_rects"])

    st, png = reader.get(v1["url"])
    expect_grid("V1 仍为撤回后的样子（重新开放不回溯旧版号）", png, [
        "#1234#··",
        "456751··",
        "89LL##··",
        "cdLL##··",
        "··LL###1",
        "··LL##45",
        "······a9",
        "······65",
    ])

    st, v2 = staff.post(f"/books/{bid}/plates/{p1_id}/publish")
    show("发布 V2", st, v2, keys=["version_id", "epoch", "url"])
    v2_id = v2["version_id"]
    st, png = reader.get(v2["url"])
    expect_grid("V2：像素 0 恢复可见；B 右半 'R' 首次出现", png, [
        "012340··",
        "456751··",
        "89LLRR··",
        "cdLLRR··",
        "··LLRR01",
        "··LLRR45",
        "······a9",
        "······65",
    ])

    # ---- 图版作为素材（多层引用） ----
    banner("图版 P2 引用 P1：多层裁取 + 转向 + 同一细节反复出现；透明处露出底层")
    p2_spec = {
        "name": "P2：A 垫底 + P1 右半旋转 90° + A 细节重复",
        "width": 6, "height": 6,
        "placements": [
            {"master": master_a, "crop": [0, 0, 4, 4], "rotate": 0, "at": [0, 0]},
            {"plate": p1_id, "crop": [4, 0, 4, 4], "rotate": 1, "at": [0, 0]},
            {"master": master_a, "crop": [0, 0, 1, 1], "rotate": 0, "at": [5, 5]},
        ],
    }
    st, p2 = staff.post(f"/books/{bid}/plates", p2_spec)
    assert st == 201, p2
    p2_id = p2["plate_id"]
    st, v3 = staff.post(f"/books/{bid}/plates/{p2_id}/publish")
    show("发布 V3（P2）", st, v3, keys=["version_id", "epoch", "url"])
    v3_id = v3["version_id"]
    st, png = reader.get(v3["url"])
    expect_grid("V3：P1 的透明处露出底层 A（8-f）；像素 0 经旋转落在 (3,1)，另在 (5,5) 重复", png, [
        "RR54··",
        "RR10··",
        "89ab··",
        "cdef··",
        "······",
        "·····0",
    ])

    banner("再次撤回 A[0,0,1,1] → 跟随原始像素穿过多层/旋转/重复，V1、V2、V3 同时遮盖")
    st, r = staff.post(f"/books/{bid}/rights/revoke", {"master": master_a, "rect": [0, 0, 1, 1]})
    show("撤回 A [0,0,1,1]", st, r, keys=["epoch"])
    st, png = reader.get(v3["url"])
    expect_grid("V3：(3,1) 与 (5,5) 的像素 0 同时变黑", png, [
        "RR54··",
        "RR1#··",
        "89ab··",
        "cdef··",
        "······",
        "·····#",
    ])
    st, png = reader.get(v2["url"])
    expect_grid("V2：像素 0 的三处出现同样变黑", png, [
        "#1234#··",
        "456751··",
        "89LLRR··",
        "cdLLRR··",
        "··LLRR#1",
        "··LLRR45",
        "······a9",
        "······65",
    ])

    # ---- 遮盖的顶层不露出底层 ----
    banner("撤回 B[0,0,1,1]（'L' 左上角）→ 被遮的顶层像素不露出底下的 A")
    st, r = staff.post(f"/books/{bid}/rights/revoke", {"master": master_b, "rect": [0, 0, 1, 1]})
    show("撤回 B [0,0,1,1]", st, r, keys=["epoch"])
    st, png = reader.get(v2["url"])
    rows = expect_grid("V2：(2,2) 处 B 被遮 → 不透明黑，而不是底下已开放的 A 像素 a", png, [
        "#1234#··",
        "456751··",
        "89#LRR··",
        "cdLLRR··",
        "··LLRR#1",
        "··LLRR45",
        "······a9",
        "······65",
    ])
    assert rows[2][2] == "#"

    # ---- 重启后旧版号与遮盖仍有效 ----
    banner("重启服务（同一数据库）→ 旧版号与遮盖仍然有效")
    saved = {}
    for vid in (v1_id, v2_id, v3_id):
        st, png = reader.get(f"/versions/{vid}/image.png")
        assert st == 200
        saved[vid] = png
    httpd.shutdown()
    httpd.server_close()
    httpd, port = start_server(db_path)
    staff = Client(f"http://127.0.0.1:{port}", token=TOKEN)
    reader = Client(f"http://127.0.0.1:{port}")
    print(f"\n--- 服务已重启: http://127.0.0.1:{port}  (db={db_path})")
    for vid in (v1_id, v2_id, v3_id):
        st, png = reader.get(f"/versions/{vid}/image.png")
        assert st == 200 and png == saved[vid], f"版号 {vid} 重启后内容发生变化"
    print("--- V1、V2、V3 重启后逐字节一致（含全部遮盖）")

    # ---- 并发：取图总是对应一个完整的授权状态 ----
    banner("并发：授权变更与取图交错 —— 每次取图都对应一个完整的授权状态")
    watched = [(1, 1), (2, 1), (1, 2), (7, 5), (6, 6), (7, 6), (6, 7), (7, 7)]
    stop = threading.Event()

    def worker():
        for _ in range(30):
            staff.post(f"/books/{bid}/rights/revoke", {"master": master_a, "rect": [1, 1, 2, 2]})
            staff.post(f"/books/{bid}/rights/open", {"master": master_a, "rect": [1, 1, 2, 2]})
        staff.post(f"/books/{bid}/rights/revoke", {"master": master_a, "rect": [1, 1, 2, 2]})
        stop.set()

    t = threading.Thread(target=worker)
    t.start()
    fetches, seen = 0, set()
    while not stop.is_set():
        st, png = reader.get(f"/versions/{v2_id}/image.png")
        assert st == 200
        rows = to_grid(png)
        blacks = sum(1 for (x, y) in watched if rows[y][x] == "#")
        assert blacks in (0, 8), f"取到残缺的授权状态：8 个观测像素中 {blacks} 个被遮盖"
        seen.add(blacks)
        fetches += 1
    t.join()
    print(f"\n--- 并发期间取图 {fetches} 次：观测的 8 个像素（A 的 [1,1,2,2] 经旋转/重复落在各处）")
    print(f"--- 每次要么全部显示、要么全部遮盖（实际出现的形态: {sorted(seen)}），从不出现部分遮盖")
    st, png = reader.get(f"/versions/{v2_id}/image.png")
    rows = to_grid(png)
    assert all(rows[y][x] == "#" for (x, y) in watched)
    print("--- 最终撤回生效：V2 的 8 个观测像素全部遮盖")

    httpd.shutdown()
    httpd.server_close()
    print("\n数字阅览示例运行完毕，全部断言通过。")


if __name__ == "__main__":
    main()
