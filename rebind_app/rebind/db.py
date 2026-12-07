"""SQLite 持久层。"""
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS books (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    title       TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',   -- ok / pending(待查)
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fascicles (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id INTEGER NOT NULL REFERENCES books(id),
    seq     INTEGER NOT NULL,                      -- 帖的固定次序
    layers  INTEGER NOT NULL,                      -- 每帖层数 K（读位数 = 4K）
    UNIQUE (book_id, seq)
);

CREATE TABLE IF NOT EXISTS objects (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id    INTEGER NOT NULL REFERENCES books(id),
    barcode    TEXT NOT NULL,
    state      TEXT NOT NULL DEFAULT 'in_place',   -- in_place / out_for_repair / repaired / installed
    created_at TEXT NOT NULL,
    UNIQUE (book_id, barcode)
);

-- 建档时允许的装配顺序：每个 allowed_order 是某帖一种完整的层->实物排布
CREATE TABLE IF NOT EXISTS allowed_orders (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id     INTEGER NOT NULL REFERENCES books(id),
    fascicle_id INTEGER NOT NULL REFERENCES fascicles(id)
);

CREATE TABLE IF NOT EXISTS allowed_order_items (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id  INTEGER NOT NULL REFERENCES allowed_orders(id) ON DELETE CASCADE,
    layer     INTEGER NOT NULL,
    object_id INTEGER NOT NULL,
    UNIQUE (order_id, layer)
);

-- 证据（原装检查 / 拆帖记录 / 修裱站记录等，各自可信）
CREATE TABLE IF NOT EXISTS evidence (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id    INTEGER NOT NULL REFERENCES books(id),
    source     TEXT NOT NULL DEFAULT 'unknown',
    note       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evidence_candidates (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    evidence_id  INTEGER NOT NULL REFERENCES evidence(id) ON DELETE CASCADE,
    object_id    INTEGER NOT NULL,
    leaf         TEXT NOT NULL,                  -- leaf1 / leaf2
    side         TEXT NOT NULL,                  -- recto / verso
    fascicle_id  INTEGER NOT NULL,
    position     INTEGER NOT NULL                -- 读位
);

-- 拆出修裱记录（即回执）
CREATE TABLE IF NOT EXISTS removals (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id         INTEGER NOT NULL REFERENCES books(id),
    object_id       INTEGER NOT NULL,
    fascicle_id     INTEGER NOT NULL,
    layer           INTEGER NOT NULL,
    orientation     TEXT NOT NULL,
    positions_json  TEXT NOT NULL,               -- 拆出位置（读位列表）
    removed_by      TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    UNIQUE (book_id, idempotency_key)
);

-- 修裱站完成记录
CREATE TABLE IF NOT EXISTS repairs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id         INTEGER NOT NULL REFERENCES books(id),
    object_id       INTEGER NOT NULL,
    station         TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    UNIQUE (book_id, idempotency_key)
);

-- 归还位置锁定
CREATE TABLE IF NOT EXISTS locks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id         INTEGER NOT NULL REFERENCES books(id),
    object_id       INTEGER NOT NULL,
    fascicle_id     INTEGER NOT NULL,
    layer           INTEGER NOT NULL,
    orientation     TEXT NOT NULL,
    binder          TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'active',  -- active / installed / released
    released_reason TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

-- 实装记录（实装后不得自动拆掉）
CREATE TABLE IF NOT EXISTS installations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id      INTEGER NOT NULL REFERENCES books(id),
    object_id    INTEGER NOT NULL,
    fascicle_id  INTEGER NOT NULL,
    layer        INTEGER NOT NULL,
    orientation  TEXT NOT NULL,
    installed_by TEXT NOT NULL,
    created_at   TEXT NOT NULL
);

-- 订正/更正日志（同一物合并、补证、证据订正）
CREATE TABLE IF NOT EXISTS corrections (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id     INTEGER NOT NULL REFERENCES books(id),
    kind        TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

-- 数字阅览：母图（为已建档的书/折叶/叶面登记的不可替换 RGB PNG）
CREATE TABLE IF NOT EXISTS masters (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id    INTEGER NOT NULL REFERENCES books(id),
    object_id  INTEGER NOT NULL,               -- 折叶实物
    leaf       TEXT NOT NULL,                  -- leaf1 / leaf2
    side       TEXT NOT NULL,                  -- recto / verso
    width      INTEGER NOT NULL,
    height     INTEGER NOT NULL,
    png        BLOB NOT NULL,                  -- 原始 RGB PNG 字节（不可替换）
    sha256     TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (object_id, leaf, side)             -- 同一叶面只能登记一次
);

-- 图版（保存后不可变；rgba=制作时渲染结果，prov=每像素来源(母图id,源偏移)，均 zlib 压缩）
CREATE TABLE IF NOT EXISTS plates (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id         INTEGER NOT NULL REFERENCES books(id),
    name            TEXT NOT NULL DEFAULT '',
    width           INTEGER NOT NULL,
    height          INTEGER NOT NULL,
    placements_json TEXT NOT NULL,             -- 规范化后的摆放（裁取/旋转/定位）
    rgba            BLOB NOT NULL,
    prov            BLOB NOT NULL,
    created_at      TEXT NOT NULL
);

-- 授权事件：id 即全局授权纪元（每次开放/撤回递增，重启后延续）
CREATE TABLE IF NOT EXISTS rights_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    master_id  INTEGER NOT NULL REFERENCES masters(id),
    kind       TEXT NOT NULL,                  -- open / revoke
    x INTEGER NOT NULL, y INTEGER NOT NULL, w INTEGER NOT NULL, h INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

-- 当前开放区域（每母图一组互不相交的左闭右开矩形）
CREATE TABLE IF NOT EXISTS rights_open (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    master_id INTEGER NOT NULL REFERENCES masters(id),
    x INTEGER NOT NULL, y INTEGER NOT NULL, w INTEGER NOT NULL, h INTEGER NOT NULL
);

-- 发布版本（版号独立、长期可引用；尺寸与发布时授权纪元随发布固定）
CREATE TABLE IF NOT EXISTS versions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    plate_id   INTEGER NOT NULL REFERENCES plates(id),
    book_id    INTEGER NOT NULL REFERENCES books(id),
    epoch      INTEGER NOT NULL,               -- 发布时的授权纪元
    width      INTEGER NOT NULL,
    height     INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

-- 发布时各母图开放区域快照（此后只需减去 id>epoch 的撤回事件）
CREATE TABLE IF NOT EXISTS version_open (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id INTEGER NOT NULL REFERENCES versions(id),
    master_id  INTEGER NOT NULL,
    x INTEGER NOT NULL, y INTEGER NOT NULL, w INTEGER NOT NULL, h INTEGER NOT NULL
);

-- 借展：保管方（外馆/押运方/出借馆自身）
CREATE TABLE IF NOT EXISTS loan_custodians (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

-- 借展单：出借馆持有，open=占用中，closed=已结案并释放占用
CREATE TABLE IF NOT EXISTS loan_orders (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    lender_id    INTEGER NOT NULL REFERENCES loan_custodians(id),
    status       TEXT NOT NULL DEFAULT 'open',   -- open / closed
    note         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    closed_at    TEXT,
    close_result_json TEXT
);

CREATE TABLE IF NOT EXISTS loan_order_books (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id  INTEGER NOT NULL REFERENCES loan_orders(id),
    book_id   INTEGER NOT NULL REFERENCES books(id),
    UNIQUE (order_id, book_id)
);

CREATE TABLE IF NOT EXISTS loan_order_custodians (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id     INTEGER NOT NULL REFERENCES loan_orders(id),
    custodian_id INTEGER NOT NULL REFERENCES loan_custodians(id),
    is_lender    INTEGER NOT NULL DEFAULT 0,
    UNIQUE (order_id, custodian_id)
);

-- 交接号：同一号由交出方/接收方各上传一份；单方/内容不符仅留痕，不移交任何书
CREATE TABLE IF NOT EXISTS loan_handovers (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER NOT NULL REFERENCES loan_orders(id),
    handover_no TEXT NOT NULL,                     -- 业务交接号（单内唯一）
    voided      INTEGER NOT NULL DEFAULT 0,
    void_reason TEXT NOT NULL DEFAULT '',
    voided_at   TEXT,
    created_at  TEXT NOT NULL,
    UNIQUE (order_id, handover_no)
);

-- 交接号下的单方记录（原样保留，作废也不删除）
CREATE TABLE IF NOT EXISTS loan_handover_records (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    handover_id   INTEGER NOT NULL REFERENCES loan_handovers(id),
    uploader_id   INTEGER NOT NULL REFERENCES loan_custodians(id),
    from_id       INTEGER NOT NULL REFERENCES loan_custodians(id),
    to_id         INTEGER NOT NULL REFERENCES loan_custodians(id),
    payload_json  TEXT NOT NULL,                   -- 规范化后的记录内容（清单+前序）
    created_at    TEXT NOT NULL,
    UNIQUE (handover_id, uploader_id)              -- 同一方不能用重送改写内容
);

-- 交接清单明细（每册一行，含该册声明的直接前序：'START' 或另一交接号）
CREATE TABLE IF NOT EXISTS loan_handover_items (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    handover_id   INTEGER NOT NULL REFERENCES loan_handovers(id),
    book_id       INTEGER NOT NULL REFERENCES books(id),
    prev_handover_no TEXT NOT NULL,
    UNIQUE (handover_id, book_id)
);

-- 结案快照：保存最终对账结果
CREATE TABLE IF NOT EXISTS loan_order_closures (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id      INTEGER NOT NULL UNIQUE REFERENCES loan_orders(id),
    result_json   TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

-- 展陈许可：每册启用光照功能时登记一个固定正整数上限（单位：勒克斯分钟），
-- 对任意连续 30 个 24 小时（=43200 个整分钟）的半开滚动窗口生效。
CREATE TABLE IF NOT EXISTS exhibit_limits (
    book_id     INTEGER PRIMARY KEY REFERENCES books(id),
    lux_minutes INTEGER NOT NULL CHECK (lux_minutes > 0),
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- 单册实测光照记录：record_id 由馆员给出（同册唯一）；
-- 区间均为 UTC 整分钟半开区间 [start_min, end_min)，lux 为非负整数勒克斯。
-- 同册有效记录区间不得重叠（登记/更正时校验，更正失败不改原记录）。
CREATE TABLE IF NOT EXISTS light_measurements (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id    INTEGER NOT NULL REFERENCES books(id),
    record_id  TEXT NOT NULL,
    start_min  INTEGER NOT NULL,
    end_min    INTEGER NOT NULL,
    lux        INTEGER NOT NULL CHECK (lux >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (book_id, record_id)
);

-- 实测更正留痕（成功更正才写入；失败的更正不落任何改动）
CREATE TABLE IF NOT EXISTS light_measurement_corrections (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id        INTEGER NOT NULL REFERENCES books(id),
    record_id      TEXT NOT NULL,
    old_json       TEXT NOT NULL,
    new_json       TEXT NOT NULL,
    reason         TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL
);

-- 展陈申请：一次申请 = 一个尚未开始的共同展期 + 一组互不重复的已登记限额书册
-- + 每册一个正整数预计照度。status: pending(排队评估) / cancelled / issued / expired(到点未签发)
CREATE TABLE IF NOT EXISTS exhibit_applications (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    period_start  INTEGER NOT NULL,
    period_end    INTEGER NOT NULL,
    status        TEXT NOT NULL DEFAULT 'pending',
    note          TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    cancelled_at  TEXT,
    cancel_reason TEXT NOT NULL DEFAULT '',
    issued_at     TEXT,
    permit_id     INTEGER
);

CREATE TABLE IF NOT EXISTS exhibit_application_books (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER NOT NULL REFERENCES exhibit_applications(id) ON DELETE CASCADE,
    book_id        INTEGER NOT NULL REFERENCES books(id),
    estimated_lux  INTEGER NOT NULL CHECK (estimated_lux > 0),
    UNIQUE (application_id, book_id)
);

-- 已签发展陈许可：与申请一对一；重复签发取回同一许可。
-- snapshot_json 保存签发同一时点的核算依据（每册限额/预计量/窗口判定）。
CREATE TABLE IF NOT EXISTS exhibit_permits (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER NOT NULL UNIQUE REFERENCES exhibit_applications(id),
    period_start   INTEGER NOT NULL,
    period_end     INTEGER NOT NULL,
    issued_at      TEXT NOT NULL,
    snapshot_json   TEXT NOT NULL
);
"""


def connect(path):
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn
