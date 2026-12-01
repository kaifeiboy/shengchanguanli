# -*- coding: utf-8 -*-
"""不良履历模块 —— SQLite 存储层（db 模式）。

设计前提（2026-10-30 公司加密策略）：
  1. 源 xlsx 只读一次抽取，运行期**绝不读写**它（一旦写入即被加密，数据永久不可用）；
  2. 图片以「内容寻址文件」存放（PNG/JPG 不受该策略影响），DB 只存元数据；
  3. 所有写入走单事务 + 行级乐观锁；
  4. 不产生任何 Office/PDF 格式的备份产物。

目录布局（root = DefectHistory:Root，默认 E:/生产不良履历）：
  {root}/_db/defecthistory.db
  {root}/_db/images/<sha256前2位>/<sha256>.<ext>

本文件为纯新增模块，不修改任何既有行为；由 defect_history.py 通过
`DefectHistory:Store=sqlite` 开关启用。
"""

import os
import sqlite3
import hashlib
import datetime
import io

SCHEMA_VERSION = 1

DB_DIRNAME = "_db"
DB_FILENAME = "defecthistory.db"
IMAGES_DIRNAME = "images"

# 目录布局（2026-10-31 起支持独立库目录）：
#   "classic" —— 传入的 root 是业务根目录，库在 {root}/_db（改造初期布局，保留兼容）
#   "flat"    —— 传入的 root 本身就是库目录（独立部署，如 E:\不良履历数据），库文件直接落在 root 下
# 由调用方在进程启动时一次性 set_layout()，进程内所有路径函数自动跟随，无需改动调用点。
LAYOUT = "classic"


def set_layout(mode):
    global LAYOUT
    LAYOUT = "flat" if str(mode).lower() in ("flat", "standalone", "independent") else "classic"
    return LAYOUT

# 缩略图规格（与既有 sidecar 一致：THUMB_W=320）
THUMB_MAX_W = 320


# ---------------------------------------------------------------- 路径
def db_dir(root):
    """库目录：flat 布局下 root 本身即库目录；classic 布局下为 {root}/_db。"""
    return root if LAYOUT == "flat" else os.path.join(root, DB_DIRNAME)


def db_path(root):
    return os.path.join(db_dir(root), DB_FILENAME)


def images_dir(root):
    return os.path.join(db_dir(root), IMAGES_DIRNAME)


def image_path(root, sha, ext):
    """内容寻址路径：images/ab/abcdef....jpg"""
    ext = (ext or "jpg").lower().lstrip(".")
    if ext == "jpeg":
        ext = "jpg"
    return os.path.join(images_dir(root), sha[:2], "%s.%s" % (sha, ext))


# ---------------------------------------------------------------- 连接
def connect(root, readonly=False):
    """打开连接。readonly=True 时以 URI 只读模式打开（不存在则报错，绝不建库）。"""
    p = db_path(root)
    if readonly:
        if not os.path.exists(p):
            raise FileNotFoundError("数据库不存在: %s" % p)
        uri = "file:%s?mode=ro" % p.replace("\\", "/").replace("?", "%3f").replace("#", "%23")
        conn = sqlite3.connect(uri, uri=True, timeout=15)
    else:
        os.makedirs(db_dir(root), exist_ok=True)
        conn = sqlite3.connect(p, timeout=15)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
        except sqlite3.DatabaseError:
            conn.close()
            raise
    conn.row_factory = sqlite3.Row
    return conn


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
  k TEXT PRIMARY KEY,
  v TEXT NOT NULL
);

-- 不良履历主表
CREATE TABLE IF NOT EXISTS defect_record (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  uid         TEXT    NOT NULL UNIQUE,          -- 对外稳定标识（ULID 风格），前端 rowKey 直接用它
  ord         INTEGER NOT NULL,                 -- 显示序位（1 起，与既有 xlsx row 语义一致）
  defect_date TEXT    NOT NULL,                 -- 'YYYY-MM-DD'
  line        TEXT    NOT NULL DEFAULT '',
  model       TEXT    NOT NULL DEFAULT '',
  reason      TEXT    NOT NULL DEFAULT '',      -- 保留原文（含 CRLF 换行），不做清洗
  qty         TEXT    NOT NULL DEFAULT '',      -- 现状为文本（如 '1pcs'），保持 TEXT 不转数值
  stage       TEXT    NOT NULL DEFAULT '',      -- 发生工程
  handle      TEXT    NOT NULL DEFAULT '',      -- 处理方式（允许自由文本）
  img_count   INTEGER NOT NULL DEFAULT 0,
  rev         INTEGER NOT NULL DEFAULT 1,       -- 行级乐观锁
  source      TEXT    NOT NULL DEFAULT 'manual',-- manual|import|migrate
  legacy_row  INTEGER,                          -- 迁移时的原 data_idx，仅追溯
  created_at  TEXT    NOT NULL,
  updated_at  TEXT    NOT NULL,
  created_by  TEXT    NOT NULL DEFAULT 'web',
  deleted_at  TEXT
);
CREATE INDEX IF NOT EXISTS ix_dr_ord   ON defect_record(deleted_at, ord);
CREATE INDEX IF NOT EXISTS ix_dr_date  ON defect_record(defect_date, id);
CREATE INDEX IF NOT EXISTS ix_dr_model ON defect_record(model);
CREATE INDEX IF NOT EXISTS ix_dr_line  ON defect_record(line);

-- 图片（元数据；二进制在文件系统）
CREATE TABLE IF NOT EXISTS defect_image (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  uid        TEXT    NOT NULL UNIQUE,
  record_id  INTEGER NOT NULL REFERENCES defect_record(id) ON DELETE CASCADE,
  seq        INTEGER NOT NULL DEFAULT 0,
  sha256     TEXT    NOT NULL,
  ext        TEXT    NOT NULL,
  mime       TEXT    NOT NULL,
  width      INTEGER,
  height     INTEGER,
  bytes      INTEGER NOT NULL,
  created_at TEXT    NOT NULL,
  UNIQUE(record_id, seq)
);
CREATE INDEX IF NOT EXISTS ix_di_rec ON defect_image(record_id, seq);
CREATE INDEX IF NOT EXISTS ix_di_sha ON defect_image(sha256);

-- 审计（谁在何时改了什么）
CREATE TABLE IF NOT EXISTS defect_audit (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  ts         TEXT NOT NULL,
  actor      TEXT NOT NULL DEFAULT 'web',
  action     TEXT NOT NULL,
  record_uid TEXT,
  before     TEXT,
  after      TEXT,
  note       TEXT
);
CREATE INDEX IF NOT EXISTS ix_da_ts ON defect_audit(ts);

-- 全局变更序号（O(1) 乐观锁版本源）
CREATE TABLE IF NOT EXISTS app_change (
  seq  INTEGER PRIMARY KEY AUTOINCREMENT,
  ts   TEXT NOT NULL,
  kind TEXT NOT NULL
);

-- 完整性基线（迁移/每次写后更新）
CREATE TABLE IF NOT EXISTS integrity_state (
  k TEXT PRIMARY KEY,
  v TEXT NOT NULL
);
"""


def init_schema(conn):
    conn.executescript(SCHEMA_SQL)
    cur = conn.execute("SELECT v FROM schema_meta WHERE k='schema_version'")
    row = cur.fetchone()
    if row is None:
        conn.execute("INSERT INTO schema_meta(k,v) VALUES('schema_version',?)", (str(SCHEMA_VERSION),))
    conn.commit()


def get_meta(conn, key, default=None):
    r = conn.execute("SELECT v FROM schema_meta WHERE k=?", (key,)).fetchone()
    return r["v"] if r else default


def set_meta(conn, key, value):
    conn.execute(
        "INSERT INTO schema_meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (key, str(value)),
    )


# ---------------------------------------------------------------- 时间/ID
def utc_now():
    return datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")


_ULID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def new_uid(prefix="d"):
    """26 位 ULID 风格 ID（时间有序，可排序、可读）。"""
    import time as _t
    ms = int(_t.time() * 1000)
    ts = ""
    v = ms
    for _ in range(10):
        ts = _ULID_ALPHABET[v % 32] + ts
        v //= 32
    rnd = hashlib.sha256(os.urandom(16)).hexdigest()
    body = "".join(_ULID_ALPHABET[int(rnd[i * 2:i * 2 + 2], 16) % 32] for i in range(8))
    return "%s%s%s" % (prefix, ts, body)


# ---------------------------------------------------------------- 图片
def guess_ext(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:2] == b"\xff\xd8":
        return "jpg"
    if data[:2] == b"BM":
        return "bmp"
    return "png"


def mime_of(ext):
    return {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
            "bmp": "image/bmp"}.get((ext or "").lower(), "application/octet-stream")


def put_image(root, data):
    """写入内容寻址图片（已存在则复用）。返回元数据 dict。"""
    sha = hashlib.sha256(data).hexdigest()
    ext = guess_ext(data)
    path = image_path(root, sha, ext)
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    w = h = None
    try:
        from PIL import Image as _Img
        with _Img.open(io.BytesIO(data)) as im:
            w, h = im.size
    except Exception:
        pass
    return {"sha256": sha, "ext": ext, "mime": mime_of(ext),
            "width": w, "height": h, "bytes": len(data), "path": path}


def read_image(root, sha, ext):
    p = image_path(root, sha, ext)
    if not os.path.exists(p):
        return None
    with open(p, "rb") as f:
        return f.read()


def make_thumb(data, max_w=THUMB_MAX_W):
    """生成缩略图 bytes；失败返回 None。
    2026-10-31：改 progressive + optimize（同画质下体积更小、渐进渲染首屏更快）。"""
    try:
        from PIL import Image as _Img
        with _Img.open(io.BytesIO(data)) as im:
            im = im.convert("RGB")
            if im.width > max_w:
                nh = max(1, int(im.height * max_w / float(im.width)))
                im = im.resize((max_w, nh), _Img.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=80, optimize=True, progressive=True)
            return buf.getvalue()
    except Exception:
        return None


def gc_images(root, conn, dry_run=False):
    """清理无引用的图片文件（内容寻址去重后的安全回收）。返回删除数量。"""
    used = set(r["sha256"] for r in conn.execute("SELECT DISTINCT sha256 FROM defect_image"))
    removed = 0
    base = images_dir(root)
    if not os.path.isdir(base):
        return 0
    for sub in os.listdir(base):
        d = os.path.join(base, sub)
        if not os.path.isdir(d):
            continue
        for fn in os.listdir(d):
            sha = os.path.splitext(fn)[0]
            if sha not in used:
                if not dry_run:
                    try:
                        os.remove(os.path.join(d, fn))
                    except OSError:
                        continue
                removed += 1
    return removed


# ---------------------------------------------------------------- 版本 / 变更
def bump_change(conn, kind):
    conn.execute("INSERT INTO app_change(ts,kind) VALUES(?,?)", (utc_now(), kind))
    return conn.execute("SELECT MAX(seq) AS s FROM app_change").fetchone()["s"]


def current_version(conn):
    """全表版本号（O(1)）：app_change 最大序号 + 记录数，16 进制短串。"""
    seq = conn.execute("SELECT COALESCE(MAX(seq),0) AS s FROM app_change").fetchone()["s"]
    n = conn.execute("SELECT COUNT(*) AS c FROM defect_record WHERE deleted_at IS NULL").fetchone()["c"]
    return hashlib.sha256(("%d|%d" % (seq, n)).encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- 记录查询
def _row_to_dict(r):
    return {
        "uid": r["uid"], "ord": r["ord"],
        "date": r["defect_date"], "line": r["line"], "model": r["model"],
        "reason": r["reason"], "qty": r["qty"], "stage": r["stage"],
        "handle": r["handle"], "imgCount": r["img_count"],
        "rev": r["rev"], "source": r["source"],
        "createdAt": r["created_at"], "updatedAt": r["updated_at"],
    }


def norm_text(s):
    """与 defect_history.norm_model 等价的规范化：去掉**全部**空白字符 + 小写。

    xlsx 时代型号匹配用的就是 norm_model（去内部空白），若这里只做 lower()，
    库里含空格/换行的型号（实测 'PC-P1HEQ#01\\n(...)'）在搜索时会漏掉——
    这是迁移到 DB 后必须继承的读语义，勿改成单纯 lower。
    """
    return "".join(str(s or "").split()).lower()


def query_records(conn, model=None, month=None):
    """按 ord 升序取有效记录；model 模糊包含匹配（去空白后比较）；month='YYYY-MM'。"""
    sql = ("SELECT * FROM defect_record WHERE deleted_at IS NULL")
    args = []
    if month:
        sql += " AND substr(defect_date,1,7)=?"
        args.append(month)
    sql += " ORDER BY ord ASC, id ASC"
    rows = conn.execute(sql, args).fetchall()
    out = []
    nm = norm_text(model)
    for r in rows:
        if nm and nm not in norm_text(r["model"]):
            continue
        out.append(_row_to_dict(r))
    return out


def count_records(conn):
    return conn.execute("SELECT COUNT(*) AS c FROM defect_record WHERE deleted_at IS NULL").fetchone()["c"]


def get_record_by_uid(conn, uid):
    r = conn.execute("SELECT * FROM defect_record WHERE uid=? AND deleted_at IS NULL", (uid,)).fetchone()
    return _row_to_dict(r) if r else None


def images_of(conn, record_uid):
    r = conn.execute("SELECT id FROM defect_record WHERE uid=?", (record_uid,)).fetchone()
    if not r:
        return []
    return [dict(x) for x in conn.execute(
        "SELECT * FROM defect_image WHERE record_id=? ORDER BY seq ASC", (r["id"],)).fetchall()]


def reorder_ord(conn):
    """重排显示序位（1 起），与既有 xlsx row 语义保持一致。须在事务内调用。"""
    rows = conn.execute(
        "SELECT id FROM defect_record WHERE deleted_at IS NULL ORDER BY ord ASC, id ASC").fetchall()
    for i, r in enumerate(rows, start=1):
        conn.execute("UPDATE defect_record SET ord=? WHERE id=?", (i, r["id"]))


def audit(conn, action, record_uid=None, before=None, after=None, actor="web", note=None):
    import json as _json
    conn.execute(
        "INSERT INTO defect_audit(ts,actor,action,record_uid,before,after,note) VALUES(?,?,?,?,?,?,?)",
        (utc_now(), actor, action, record_uid,
         _json.dumps(before, ensure_ascii=False) if before is not None else None,
         _json.dumps(after, ensure_ascii=False) if after is not None else None, note))


# ---------------------------------------------------------------- 统计
def stats(conn):
    rows = conn.execute("SELECT defect_date, line, stage, handle, model, img_count "
                        "FROM defect_record WHERE deleted_at IS NULL").fetchall()
    months, lines, stages, handles, models = {}, set(), set(), set(), set()
    total = 0
    total_imgs = 0
    dmin = dmax = None
    for r in rows:
        total += 1
        total_imgs += r["img_count"] or 0
        d = r["defect_date"] or ""
        if len(d) >= 7:
            months[d[:7]] = months.get(d[:7], 0) + 1
            dmin = d if dmin is None or d < dmin else dmin
            dmax = d if dmax is None or d > dmax else dmax
        if r["line"]:
            lines.add(r["line"])
        if r["stage"]:
            stages.add(r["stage"])
        if r["handle"]:
            handles.add(r["handle"])
        if r["model"]:
            models.add(r["model"])
    return {
        "totalRows": total, "totalImages": total_imgs,
        "months": [{"month": k, "count": v} for k, v in sorted(months.items(), reverse=True)],
        "lines": sorted(lines), "stages": sorted(stages), "handles": sorted(handles),
        "models": sorted(models), "minDate": dmin, "maxDate": dmax,
    }


# ---------------------------------------------------------------- 完整性
def integrity_fingerprint(conn):
    """内容指纹：记录数 + 图数 + 文本哈希 + 图 sha 集合哈希。"""
    recs = conn.execute(
        "SELECT uid,ord,defect_date,line,model,reason,qty,stage,handle,img_count "
        "FROM defect_record WHERE deleted_at IS NULL ORDER BY ord ASC, id ASC").fetchall()
    h = hashlib.sha256()
    for r in recs:
        for k in ("uid", "defect_date", "line", "model", "reason", "qty", "stage", "handle"):
            h.update((str(r[k] or "")).encode("utf-8"))
            h.update(b"\x1f")
        h.update(b"\x1e")
    text = h.hexdigest()
    shas = [r["sha256"] for r in conn.execute(
        "SELECT sha256 FROM defect_image ORDER BY record_id, seq")]
    hs = hashlib.sha256("|".join(shas).encode("utf-8")).hexdigest()
    return {"rows": len(recs), "images": len(shas), "text": text, "imagesSha": hs}


def write_integrity(conn):
    fp = integrity_fingerprint(conn)
    for k, v in fp.items():
        conn.execute("INSERT INTO integrity_state(k,v) VALUES(?,?) "
                     "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))
    return fp
