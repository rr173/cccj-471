# 线装手稿拆帖修裱与装回核对后端

图书馆把线装手稿拆帖修裱，再按**可核对的原始阅读顺序**装回。本系统用 Python（仅标准库）+ SQLite 实现 HTTP 后端：以建档时允许的装配顺序与各方证据为约束，枚举全部**合规解释**，并驱动拆出、修裱、锁定、实装的工作流。

## 实物模型

- 一本书由若干**帖**（fascicle）按固定次序组成；
- 每帖有 K **层**（layer，1 为最外层），每层放一张**折叶**（实物，即"双叶"）；
- 每张折叶含两张**叶**（`leaf1` / `leaf2`），每张叶有**正面** `recto` / **反面** `verso`，正反面同属一张实物；
- 每帖共 4K 个**读位**，按阅读顺序编号 1..4K：第 d 层外叶占读位 `2d-1`（正）、`2d`（反），内叶占读位 `4K+1-2d`（正）、`4K+2-2d`（反）；
- **书脊翻折**（`orientation = flipped`）会把同一双叶的内外读位对调（leaf1 ↔ leaf2）。

**合规解释** = 为每帖每层指定（实物, 朝向），使得：每个实物恰好出现一次；折叶配对（模型自动保证）；全帖顺序成立（取自建档时允许的装配顺序）；每条证据至少有一个候选（叶、面、读位）成立。证据矛盾（零个合规解释）时全书**待查**，不选任一解释。

## 运行

```bash
# 启动服务（工作人员接口默认令牌 dev-staff-token，可用 --staff-token 或环境变量 REBIND_STAFF_TOKEN 覆盖）
python3 -m rebind.server --db /tmp/rebind.db --host 127.0.0.1 --port 8080 --staff-token secret

# 运行三个本地例子（多帖 / 双叶转向 / 实装后订正）
python3 examples/run_examples.py

# 运行数字阅览例子（撤回 / 重新开放 / 旧版号 / 新版号的实际像素差异）
python3 examples/run_viewer_example.py
```

## API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/books` | 建档：帖结构、实物条码、允许的装配顺序、初始证据 |
| GET | `/books/{id}` | 状态（正常/待查）、解释数、各实物状态 |
| GET | `/books/{id}/interpretations` | 当前合规解释（每层实物、朝向、读位） |
| POST | `/books/{id}/merges` | **同一物更正**：`{"duplicate","canonical"}`，改写全部引用 |
| POST | `/books/{id}/evidence` | **补证**（排除候选，缩小解释集） |
| GET | `/books/{id}/evidence` | 证据及其候选列表 |
| POST | `/books/{id}/evidence/{eid}/corrections` | **证据订正**：`{"add":[...],"remove":[候选id]}` |
| POST | `/books/{id}/removals` | 拆出修裱：记录实体与拆出位置，返回**回执**；带 `idempotency_key`，重复请求取回原回执 |
| POST | `/books/{id}/repairs` | 修裱站完成记录（幂等） |
| POST | `/books/{id}/locks` | 锁定归还位置：仅当该叶在**所有当前合规解释**中位置及朝向相同；同一归还位置不得被两位装订师占用（409）；已确定的位置可分开处理 |
| GET | `/books/{id}/locks` | 锁列表（含被解除的锁及原因） |
| POST | `/books/{id}/installations` | 实装（须持本人锁） |
| GET | `/books/{id}/receipts` | 旧回执查询 |
| GET | `/books/{id}/returnable` | 当前剩余可归还安排（候选位置、槽位占用） |
| GET | `/books/{id}/review` | 需人核对的实装位置与当前允许候选 |

## 关键规则

- **原装检查、拆帖记录、修裱站完成记录各自可信**：证据（`source`）与修裱完成记录如实入库，不做真伪裁决。
- **锁定/实装**：仅当某叶在全部当前合规解释中（帖、层、朝向）完全一致才可锁定并实装；未确定时返回 422 及当前候选。
- **订正影响**：每次补证/订正/合并后重算合规解释——影响已锁未实装的叶则解除该部分锁（`released_locks`）；已实装叶**不自动拆掉**，在 `/review` 中标出需人核对的实装位置与当前允许候选。
- **矛盾待查**：零个合规解释时 `status=pending`，锁定禁用、可归还安排为空，不选任一解释；订正后自动恢复。
- **幂等**：拆出/修裱请求按 `idempotency_key` 去重，重复请求取回原回执/原记录。

## 数字阅览（图版）

馆员把手稿不同叶面的扫描细节拼成**可引用的线上图版**：先为已建档的书、折叶和叶面登记母图，再制作图版、按矩形开放阅览、发布版号供读者取图。

### 模型与坐标约定

- **母图（master）**：为已建档的（书, 折叶实物, 叶 `leaf1/leaf2`, 面 `recto/verso`）登记的**不可替换** RGB PNG；同一叶面只能登记一次（重复登记 409），非 RGB（透明通道/灰度/调色板）拒绝（400）。
- **图版（plate）**：画幅 + 摆放列表（**从下往上**叠放）。每个摆放的素材是母图或**已保存的图版**，依次：裁取矩形 `crop:[x,y,w,h]` → 顺时针旋转 `rotate`（0..3 个四分之一圈）→ 把旋转后矩形的左上角放到 `at:[x,y]`。素材可重复使用；超出画幅的部分裁掉；未覆盖处透明；**只有实际覆盖的素材能挡住底层**。
- **坐标**：图像左上角为原点，整数像素，矩形一律左闭右开 `[x,x+w)×[y,y+h)`。

### 授权与版本语义

- 权利管理员按**母图 + 矩形**开放（`open`）或撤回（`revoke`），**初始没有开放区域**；开放增加覆盖，撤回从当前开放范围减去指定区域。每次变更推进全局授权纪元并落库。
- **发布**图版得到独立、可长期引用的**版号**；画幅尺寸与每个位置原本可见的素材随发布固定。
- 某像素只有在**该版发布时开放且此后一直开放**才继续显示，否则以**不透明黑色**遮盖；**遮住的顶层像素也不露出底下的内容**。撤回**跟随原始像素**影响所有引用：多层图版嵌套、裁取、转向、同一细节反复出现的位置同时生效。
- 撤回成功后，用**旧版号**取图也得到遮盖后的图；**重新开放不回溯旧版号**；后来开放的区域可用于**新发布**的版本。
- 所有授权变更与发布/取图在同一把锁下序列化：与授权变化并发的一次发布或取图总是对应一个**完整的授权状态**；全部状态存于 SQLite，**重启后旧版号与遮盖仍有效**。

### 权限

- 登记母图、制作图版、授权、发布仅供**工作人员**：需请求头 `X-Staff-Token`（`--staff-token` 或环境变量 `REBIND_STAFF_TOKEN`，默认 `dev-staff-token`）。
- **公开接口只有** `GET /versions/{id}/image.png`（发布后的阅览图，`Cache-Control: no-store`）；不提供母图或制作中的图版。

### API（数字阅览；除最后一行外均需工作人员令牌）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/books/{id}/masters` | 登记母图：`image/png` 原始请求体（元数据走查询串 `?object=&leaf=&side=`）或 JSON `{"object","leaf","side","png_base64"}` |
| GET | `/books/{id}/masters` | 母图列表（尺寸、SHA-256） |
| GET | `/books/{id}/masters/{mid}/rights` | 该母图当前开放矩形与授权纪元 |
| POST | `/books/{id}/rights/open` | 开放：`{"master": id, "rect": [x,y,w,h]}` |
| POST | `/books/{id}/rights/revoke` | 撤回：同上，从当前开放范围减去 |
| POST | `/books/{id}/plates` | 制作图版：`{"width","height","placements":[{"master"|"plate","crop","rotate","at"}]}` |
| GET | `/books/{id}/plates`、`/books/{id}/plates/{pid}` | 图版列表 / 详情（含规范化摆放） |
| POST | `/books/{id}/plates/{pid}/publish` | 发布，返回 `version_id`、授权纪元与取图 URL |
| GET | `/books/{id}/versions` | 已发布版号列表 |
| GET | `/versions/{vid}/image.png` | **公开**：该版号当前应有的阅览 PNG |

### 本地运行与 HTTP 复现

```bash
# 1) 启动（在仓库根目录）
python3 -m rebind.server --db /tmp/viewer.db --port 8080 --staff-token secret

# 2) 造两张 4x4 小图（A：16 色；B：左绿右蓝）
python3 - <<'PY'
from rebind.pngcodec import encode
raw = bytearray()
for i in range(16):
    raw += bytes((30 + i*14, 255 - i*10, (60 + i*37) % 256))
open('/tmp/a.png', 'wb').write(encode(4, 4, 3, bytes(raw)))
raw = bytearray()
for y in range(4):
    for x in range(4):
        raw += bytes((46, 204, 64) if x < 2 else (41, 98, 255))
open('/tmp/b.png', 'wb').write(encode(4, 4, 3, bytes(raw)))
PY

# 3) 建档 + 登记母图（工作人员令牌）
curl -s -X POST localhost:8080/books -d '{"title":"t","fascicles":[{"seq":1,"layers":2}],
  "objects":["LEAF-A","LEAF-B"],"allowed_orders":[{"fascicle_seq":1,"layers":["LEAF-A","LEAF-B"]}]}'
curl -s -X POST 'localhost:8080/books/1/masters?object=LEAF-A&leaf=leaf1&side=recto' \
  -H 'X-Staff-Token: secret' -H 'Content-Type: image/png' --data-binary @/tmp/a.png
curl -s -X POST localhost:8080/books/1/masters -H 'X-Staff-Token: secret' \
  -d "{\"object\":\"LEAF-B\",\"leaf\":\"leaf1\",\"side\":\"recto\",\"png_base64\":\"$(base64 -w0 /tmp/b.png)\"}"

# 4) 开放 A 全图、B 左半；制作图版并发布
curl -s -X POST localhost:8080/books/1/rights/open   -H 'X-Staff-Token: secret' -d '{"master":1,"rect":[0,0,4,4]}'
curl -s -X POST localhost:8080/books/1/rights/open   -H 'X-Staff-Token: secret' -d '{"master":2,"rect":[0,0,2,4]}'
curl -s -X POST localhost:8080/books/1/plates -H 'X-Staff-Token: secret' -d '{
  "width":8,"height":8,"placements":[
    {"master":1,"crop":[0,0,4,4],"rotate":0,"at":[0,0]},
    {"master":1,"crop":[0,0,2,2],"rotate":1,"at":[4,0]},
    {"master":2,"crop":[0,0,4,4],"rotate":0,"at":[2,2]},
    {"master":1,"crop":[0,0,4,4],"rotate":0,"at":[6,4]},
    {"master":1,"crop":[1,1,2,2],"rotate":2,"at":[6,6]}]}'
curl -s -X POST localhost:8080/books/1/plates/1/publish -H 'X-Staff-Token: secret'
#   → {"version_id": 1, "url": "/versions/1/image.png", ...}

# 5) 公开取图（无需令牌）；撤回后同一版号再取 → 三处像素变为不透明黑
curl -s localhost:8080/versions/1/image.png -o v1_before.png
curl -s -X POST localhost:8080/books/1/rights/revoke -H 'X-Staff-Token: secret' -d '{"master":1,"rect":[0,0,1,1]}'
curl -s localhost:8080/versions/1/image.png -o v1_after.png
python3 - <<'PY'
from rebind.pngcodec import decode
w, h, c, raw = decode(open('v1_after.png', 'rb').read())
px = lambda x, y: tuple(raw[4*(y*w+x):4*(y*w+x)+4])
print(px(0,0), px(5,0), px(6,4))   # (0,0,0,255) (0,0,0,255) (0,0,0,255)：撤回跟随旋转/重复出现
PY
```

完整的自动化演示（含重新开放、新版号、多层嵌套、重启、并发原子性，全部逐像素断言）见：

```bash
python3 examples/run_viewer_example.py
```

## 借展交接对账

手稿原件外借巡展时，几本书可能整批交给押运方，中途又分别交给不同场馆。双方在现场各留一份
交接记录、回网后补传。本模块让**出借馆查到每册最后可确认的保管方**，并在整单实物回馆、
交接账对清后结案。

### 角色与单据

- **保管方（custodian）**：出借馆、押运方、各场馆，先建档拿到数字 id；每个借展接口都要带
  `X-Party-Id: <保管方id>` 头表明是谁在操作。
- **借展单（loan order）**：出借馆用**已建档且所有折叶都还在书内（`in_place`）**的书开立，
  登记本次参与的全部保管方（出借馆本人必须在内），出借馆是单内每册书的**起始保管方**。
  开单即**占用**这些书：借展期间不能再开借展单，也不能走馆内拆出接口开始新拆修；
  占用直到结案才**一次性释放**。
- **交接号（handover no）**：一个业务交接号由**交出方、接收方各上传一份**记录。每份记录写明
  双方、整批书清单、每册的**直接前序交接号**（该册在本单的起点用字符串 `START`）。
  书单顺序不影响对账（服务端按书号规范化）。

### 对账规则（每次补传/作废后全量重算，与到达顺序无关）

1. **双边一致**：同一号下恰好两份记录，上传方恰为登记的交出/接收双方，且规范化内容
   （双方 + 每册前序）完全相同。单方记录、内容不符的记录只留痕，**不移交任何书**。
2. **参与对账的前提**：一条双边一致且未作废的记录，清单中每册都要能找到——同单、未作废、
   含该册、且其**接收方等于本次交出方**的双边一致前序；引用 `START` 时该册交出方必须是
   出借馆。前序缺失、作废、不含该册、接收方对不上都判为结构不合格（`broken_predecessor`）。
3. **冲突**：两条满足条件的记录若为**任意一册**引用了同一个前序，**两个整批都记为 conflict**，
   即使其中一批其他书还没走到该前序；冲突批不移交。
4. **整批采信**：无冲突的交接，只有其每册指定前序都是该册**当前最后已采信**的交接、或尚未
   使用的起点时，才整批 accepted。引用缺失、环、作废或冲突导致接不上的记录**不得跳过前序**，
   保持 pending（环里的记录永远等不到前序，自然悬空）。
5. **作废**：出借馆可作废整个误报交接号，**原记录与作废原因保留**；作废号不能再补传，
   补报使用新号。一次作废可能解除冲突、改变已采信结果（全量重算自动处理）。
6. **结案**：只有每册都实际交出后**回到出借馆**，且全单没有 pending/conflict 记录，出借馆
   才能结案。结案保存最终对账快照并一次释放全单占用；结案后仍可查询和**原样重送**原记录，
   但新记录、改写、作废都被拒绝。

查询里每个交接号给出四态：`accepted`（已采信）/ `conflict`（冲突）/ `voided`（作废）/
`pending`（尚未对清，附 `single_party`、`content_mismatch`、`broken_predecessor`、
`awaiting_predecessor` 原因），并返回每册的**最后可确认保管方与对应交接号**
（`reconciliation.custody`，起点为 `START`/出借馆）。

### API（借展；除保管方建档外均需 `X-Party-Id`）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/custodians` | 保管方建档 `{"name"}`（同名重送取回原 id） |
| GET | `/custodians` | 保管方列表 |
| POST | `/loan-orders` | 出借馆开单 `{"books":[书id], "custodians":[保管方id], "note"?}` |
| GET | `/loan-orders` | 借展单列表 |
| GET | `/loan-orders/{id}` | 单详情 + 完整对账结果（四态计数、各号记录/冲突/断链、各册保管方、能否结案及 blockers） |
| POST | `/loan-orders/{id}/handovers/{交接号}` | 上传/重送一份交接记录（见下） |
| POST | `/loan-orders/{id}/handovers/{交接号}/void` | 出借馆作废 `{"reason"}` |
| POST | `/loan-orders/{id}/close` | 出借馆结案（前提不满足返回 422 + blockers） |

上传请求体：

```json
{"from_id": 交出方id, "to_id": 接收方id,
 "items": [{"book_id": 1, "prev_handover_no": "START"},
           {"book_id": 2, "prev_handover_no": "H7"}]}
```

原样重送（同一 uploader、同内容）返回 `200` 且 `replayed=true`；同方改写内容返回 409。
所有写操作在同一把进程锁 + SQLite 事务下串行化，并发补传/作废/结案/开单/馆内拆出结果一致，
重启后可继续办理。

### 本地运行与 HTTP 复现

```bash
# 1) 启动（在仓库根目录）
python3 -m rebind.server --db /tmp/loan.db --port 8080 --staff-token secret

# 2) 保管方建档：1 出借馆 L、2 押运 C、3 甲馆 A、4 乙馆 B
for n in 出借馆 押运方 甲馆 乙馆; do
  curl -s -X POST localhost:8080/custodians -d "{\"name\":\"$n\"}"
done

# 3) 建两册书（沿用建档接口），再由出借馆开借展单
curl -s -X POST localhost:8080/books -d '{"title":"书一","fascicles":[{"seq":1,"layers":1}],
  "objects":["O1"],"allowed_orders":[{"fascicle_seq":1,"layers":["O1"]}]}'
curl -s -X POST localhost:8080/books -d '{"title":"书二","fascicles":[{"seq":1,"layers":1}],
  "objects":["O2"],"allowed_orders":[{"fascicle_seq":1,"layers":["O2"]}]}'
curl -s -X POST localhost:8080/loan-orders -H 'X-Party-Id: 1' \
  -d '{"books":[1,2],"custodians":[1,2,3,4]}'

# 4) H1：出借馆 -> 押运，两册起点；双方各传一份（第二份清单顺序打乱也一致）
curl -s -X POST localhost:8080/loan-orders/1/handovers/H1 -H 'X-Party-Id: 1' \
  -d '{"from_id":1,"to_id":2,"items":[{"book_id":1,"prev_handover_no":"START"},
                                      {"book_id":2,"prev_handover_no":"START"}]}'
curl -s -X POST localhost:8080/loan-orders/1/handovers/H1 -H 'X-Party-Id: 2' \
  -d '{"from_id":1,"to_id":2,"items":[{"book_id":2,"prev_handover_no":"START"},
                                      {"book_id":1,"prev_handover_no":"START"}]}'
#   -> status=accepted；GET 中 custody 两册保管方变为押运方(2)，handover_no=H1

# 5) 只来一份的 H2 不移交；同前序双报的 H5/H6 两整批冲突；出借馆作废 H6 留痕、新号补报
curl -s localhost:8080/loan-orders/1 -H 'X-Party-Id: 1'        # 看四态计数与 custody
curl -s -X POST localhost:8080/loan-orders/1/handovers/H6/void \
  -H 'X-Party-Id: 1' -d '{"reason":"现场重复登记"}'

# 6) 全部回出借馆且无 pending/conflict 后结案，占用一次释放
curl -s -X POST localhost:8080/loan-orders/1/close -H 'X-Party-Id: 1'
```

完整的自动化演示（乱序补传、单方/内容不符、幂等重送、同前序冲突、作废新号、环/断链悬空、
结案释放、结案后重送、并发一致性、重启续办，全部带断言）见：

```bash
python3 examples/run_loan_checks.py    # 服务层自检
python3 examples/run_loan_example.py   # 真实 HTTP 服务复现
```

## 目录

```
rebind/
  solver.py    # 合规解释求解器（装配顺序 × 朝向 × 证据过滤）
  db.py        # SQLite 模式（装回核对 + 数字阅览 + 借展对账）
  service.py   # 业务层（工作流 + 重算 + 解锁/人核规则；借展占用拦截拆出）
  viewer.py    # 数字阅览（母图/图版/授权/发布/遮盖渲染）
  loans.py     # 借展交接对账（开单占用、双方记录、全量重算对账、作废、结案）
  pngcodec.py  # 极简 PNG 编解码（仅标准库，8 位 RGB/RGBA）
  server.py    # HTTP 后端（标准库 http.server）
examples/
  run_examples.py        # 三个可运行本地例子（装回核对）
  run_viewer_example.py  # 数字阅览例子（撤回/重开/旧新版号像素差异）
  run_loan_checks.py     # 借展对账服务层自检
  run_loan_example.py    # 借展对账 HTTP 复现例子
```
