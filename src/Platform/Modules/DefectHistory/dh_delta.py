# -*- coding: utf-8 -*-
"""dh_delta.py —— 变更驱动增量备份（2026-11-02 方案 P0 影子期）

设计口径（用户 2026-11-02 已确认，勿擅自改）：
  1. 唯一触发条件 = 数据**实际发生变化**（`app_change.seq` 增加）。零变化零写盘。
  2. 单次产物只装**变更行**（inserted / deleted / ordShift + 图片引用），体积与全库规模无关。
  3. 全量（base）只留最新 1 代 + 上一代兜底，且只在「链压缩」时重建，不做周期全量。
  4. 可回到 **10 天**前任意变更点；`MAX_BATCHES=200` 仅作存储兜底（先到为准）。
  5. 删除锚点沿用既有 `delete/del_NNNN_*` 单元（下限 6 / 上限 20 / 硬链接），
     与 delta 链**完全解耦**，压缩不动它 → 「最近 6 次删除可完整恢复」是硬保证。
  6. 恢复入口只做 CLI（用户明确：暂不做 H5）。

目录（bkroot = DefectHistory:BackupRoot，默认 E:\\不良履历备份）：
  base/snapshot_<seq>.db        VACUUM INTO 单文件 = 逻辑全量
  base/snapshot_<seq>.db.prev   上一代兜底
  base/manifest.json            seq / 行数 / uid hash / 图片 hash / sha256
  delta/d_<seq>.json.gz         每次写命令 1 个（只含变更行）
  objects/<sha2>/<sha>.<ext>    图片硬链接池（被引用才建，同卷 0 额外）
  state.json                    baseSeq / lastSeq / 链索引 / 体积

本文件为纯新增模块，不修改任何既有行为；失败一律上抛由调用方吞掉，绝不影响写请求。
"""
import os
import gzip
import json
import time
import hashlib
import sqlite3
import datetime

try:
    import dh_store as _st
except Exception:            # 存储层缺失时本模块不可用（调用方需自行判空）
    _st = None


DELTA_VER = 1
KEEP_DAYS = 10                     # 可回到多少天前（用户拍板）
MAX_BATCHES = 200                  # 链长兜底（防一天内狂改把链拉长）
MAX_BACKUP_BYTES = 200 * 1024 * 1024
BASE_GENS = 2                      # 保留代数（最新 + 上一代）

# 参与"逐行一致"比对的业务字段（排除 id/rev/created_at 等实现细节）
CMP_FIELDS = ("ord", "defect_date", "line", "model", "reason", "qty",
              "stage", "handle", "img_count", "source", "legacy_row")


# ---------------------------------------------------------------- 基础设施
def _now():
    return _st.utc_now() if _st is not None else \
        datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def _sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _need_store():
    if _st is None:
        raise RuntimeError("存储层 dh_store 不可用")


def _p(bkroot, *parts):
    return os.path.join(bkroot, *parts)


def _dirs(bkroot):
    for d in ("base", "delta", "objects"):
        os.makedirs(_p(bkroot, d), exist_ok=True)


def deltas_dir(bkroot):
    return _p(bkroot, "delta")


def base_dir(bkroot):
    return _p(bkroot, "base")


def objects_dir(bkroot):
    return _p(bkroot, "objects")


def state_path(bkroot):
    return _p(bkroot, "state.json")


def _json_write(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _json_read(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


# ---------------------------------------------------------------- 状态
def _default_state():
    return {"v": DELTA_VER, "baseSeq": 0, "lastSeq": 0, "deltas": [],
            "createdAt": _now(), "updatedAt": _now(), "note": "变更驱动增量备份"}


def read_state(bkroot):
    st = _json_read(state_path(bkroot))
    if not isinstance(st, dict) or "baseSeq" not in st:
        return _default_state()
    st.setdefault("deltas", [])
    return st


def write_state(bkroot, st):
    st["updatedAt"] = _now()
    st["deltas"] = sorted(st.get("deltas") or [], key=lambda d: d.get("seq") or 0)
    _json_write(state_path(bkroot), st)
    return st


# ---------------------------------------------------------------- 采集（事务内，纯内存）
def _ord_map(conn):
    """{uid: ord} —— 一次小查询（82 行量级），只取序位，不做全表字段扫描。"""
    return {r["uid"]: r["ord"] for r in conn.execute(
        "SELECT uid, ord FROM defect_record WHERE deleted_at IS NULL ORDER BY uid ASC")}


def _row_full(r, imgs):
    """一行全字段 + 图片元数据（键名与 trash 快照保持一致，便于人工比对）。"""
    return {
        "uid": r["uid"], "ord": r["ord"], "date": r["defect_date"],
        "line": r["line"], "model": r["model"], "reason": r["reason"], "qty": r["qty"],
        "stage": r["stage"], "handle": r["handle"], "imgCount": r["img_count"],
        "rev": r["rev"], "source": r["source"], "legacyRow": r["legacy_row"],
        "createdAt": r["created_at"], "updatedAt": r["updated_at"],
        "createdBy": r["created_by"],
        "images": [{"seq": x["seq"], "sha256": x["sha256"], "ext": x["ext"],
                    "mime": x["mime"], "width": x["width"], "height": x["height"],
                    "bytes": x["bytes"]} for x in imgs],
    }


def _load_rows(conn, uids):
    if not uids:
        return []
    out = []
    uids = list(uids)
    for i in range(0, len(uids), 400):
        chunk = uids[i:i + 400]
        q = ",".join("?" * len(chunk))
        for r in conn.execute("SELECT * FROM defect_record WHERE uid IN (%s)" % q, chunk):
            imgs = conn.execute(
                "SELECT seq,sha256,ext,mime,width,height,bytes FROM defect_image "
                "WHERE record_id=? ORDER BY seq ASC", (r["id"],)).fetchall()
            out.append(_row_full(r, imgs))
    return out


def begin_change(conn, kind):
    """在写事务**开始后**调用：只记「写前序位快照」+ 变更类型。

    无全表字段扫描（只取 uid/ord），82 行约 0.2 ms；数据量涨到 1 万行也只取两列。
    """
    return {"kind": kind, "startedAt": _now(), "before": _ord_map(conn), "deleted": []}


def note_deleted(conn, ch, ids):
    """删除路径必须在 DELETE 之前调用：把将被硬删的行**全字段 + 图片**留在内存。

    与 trash 快照解耦（自己读一遍，不依赖快照格式），删除后可从 delta 完整还原。
    """
    ids = [int(x) for x in (ids or [])]
    if not ids or ch is None:
        return
    q = ",".join("?" * len(ids))
    for r in conn.execute("SELECT * FROM defect_record WHERE id IN (%s)" % q, ids):
        imgs = conn.execute(
            "SELECT seq,sha256,ext,mime,width,height,bytes FROM defect_image "
            "WHERE record_id=? ORDER BY seq ASC", (r["id"],)).fetchall()
        ch["deleted"].append(_row_full(r, imgs))


def finish_change(conn, ch, seq):
    """事务内收尾（commit 之前）：算出 inserted / deleted / ordShift。

    ordShift 是"最容易错"的部分（删除后的 reorder_ord、导入后的整表重排），
    这里用**写前/写后序位快照求差**统一覆盖，不依赖各写路径自己汇报，避免漏记。
    """
    after = _ord_map(conn)
    before = ch.get("before") or {}
    ins_uids = [u for u in after if u not in before]
    del_uids = [u for u in before if u not in after]
    shifted = [[u, after[u]] for u in after if u in before and before[u] != after[u]]
    shifted.sort(key=lambda x: x[1])
    ins_rows = _load_rows(conn, ins_uids)
    ins_rows.sort(key=lambda r: (r.get("ord") or 0, r["uid"]))
    noted = {r["uid"]: r for r in (ch.get("deleted") or [])}
    del_rows = [noted[u] for u in sorted(del_uids, key=lambda u: (before[u], u)) if u in noted]
    missing = [u for u in del_uids if u not in noted]
    counts = {
        "records": conn.execute("SELECT COUNT(*) AS c FROM defect_record "
                                "WHERE deleted_at IS NULL").fetchone()["c"],
        "images": conn.execute("SELECT COUNT(*) AS c FROM defect_image AS i "
                               "JOIN defect_record AS r ON r.id=i.record_id "
                               "WHERE r.deleted_at IS NULL").fetchone()["c"],
    }
    return {
        "v": DELTA_VER, "seq": int(seq), "ts": _now(), "kind": ch.get("kind") or "write",
        "inserted": ins_rows, "deleted": del_rows, "ordShift": shifted,
        "missingDeleted": missing, "counts": counts,
        "summary": {"ins": len(ins_rows), "del": len(del_rows), "shift": len(shifted)},
    }


# ---------------------------------------------------------------- 图片硬链接池
def link_object(dbroot, bkroot, sha, ext):
    """把图片 blob 硬链接进 objects/（同卷 0 额外占用；跨卷/失败静默跳过）。"""
    if not sha or not ext:
        return "skip"
    d = os.path.join(objects_dir(bkroot), sha[:2])
    dst = os.path.join(d, "%s.%s" % (sha, ext))
    if os.path.exists(dst):
        return "exists"
    src = _st.image_path(dbroot, sha, ext) if _st is not None else None
    if not src or not os.path.exists(src):
        return "missing"
    try:
        os.makedirs(d, exist_ok=True)
        os.link(src, dst)
        return "linked"
    except OSError:
        try:                              # 跨卷 → 退化为复制（会在 status 里显形）
            with open(src, "rb") as f, open(dst, "wb") as g:
                g.write(f.read())
            return "copied"
        except OSError:
            return "failed"


def _payload_shas(payload):
    out = []
    for r in (payload.get("inserted") or []) + (payload.get("deleted") or []):
        for im in (r.get("images") or []):
            out.append((im.get("sha256"), im.get("ext")))
    return out


# ---------------------------------------------------------------- 全量 base
def _live_seq(conn):
    return conn.execute("SELECT COALESCE(MAX(seq),0) AS s FROM app_change").fetchone()["s"]


def _sig_hashes(sig):
    """(uid 集合 hash, 图片引用集合 hash) —— 用于 base manifest 的自校验。"""
    uid_hash = _sha256_bytes("\n".join(sorted(sig)).encode("utf-8"))
    parts = []
    for u in sorted(sig):
        for s, e in [(x[1], x[2]) for x in sig[u][1]]:
            parts.append("%s|%s|%s" % (u, s, e))
    return uid_hash, _sha256_bytes("\n".join(parts).encode("utf-8"))


def ensure_base(dbroot, bkroot, force=False):
    """建立/重建 base（逻辑全量单文件）。已存在则不动。

    语义：baseSeq = 建立那一刻的 `MAX(app_change.seq)`，之后 seq > baseSeq 的 delta 才回放。
    """
    _need_store()
    _dirs(bkroot)
    man_p = _p(bkroot, "base", "manifest.json")
    if os.path.exists(man_p) and not force:
        return {"ok": True, "skipped": True, "manifest": _json_read(man_p, {})}

    src = _st.connect(dbroot)
    try:
        seq = _live_seq(src)
        counts = {
            "records": src.execute("SELECT COUNT(*) AS c FROM defect_record "
                                   "WHERE deleted_at IS NULL").fetchone()["c"],
            "images": src.execute("SELECT COUNT(*) AS c FROM defect_image AS i "
                                  "JOIN defect_record AS r ON r.id=i.record_id "
                                  "WHERE r.deleted_at IS NULL").fetchone()["c"],
        }
        uid_hash, img_hash = _sig_hashes(_signature(src))
        name = "snapshot_%06d.db" % seq
        dst = _p(bkroot, "base", name)
        tmp = dst + ".tmp"
        if os.path.exists(tmp):
            os.remove(tmp)
        src.execute("VACUUM INTO ?", (tmp.replace("\\", "/"),))
        # 代数轮换：旧 base → .prev，更旧的删掉
        for fn in sorted(os.listdir(_p(bkroot, "base"))):
            if not (fn.startswith("snapshot_") and fn.endswith(".db")):
                continue
            old = _p(bkroot, "base", fn)
            if old == dst:
                continue
            prev = _p(bkroot, "base", fn + ".prev")
            try:
                if os.path.exists(prev):
                    os.remove(prev)
                os.replace(old, prev)
            except OSError:
                pass
        os.replace(tmp, dst)
        man = {"seq": seq, "file": name, "ts": _now(), "bytes": os.path.getsize(dst),
               "sha256": _sha256_file(dst), "counts": counts,
               "uidHash": uid_hash, "imgHash": img_hash}
        _json_write(man_p, man)
        state = read_state(bkroot)
        state["baseSeq"] = seq
        state["lastSeq"] = max(state.get("lastSeq") or 0, seq)
        write_state(bkroot, state)
        return {"ok": True, "created": True, "manifest": man}
    finally:
        src.close()


def base_info(bkroot):
    return _json_read(_p(bkroot, "base", "manifest.json"), None)


# ---------------------------------------------------------------- delta 落盘
def write_delta(dbroot, bkroot, payload):
    """提交之后调用：写 1 个 gz + 图片硬链接 + 更新 state。

    只做「1 个小文件 + 若干 os.link + 1 个小 state」，约 2~3 ms；压缩/GC 一律不在这里做。
    """
    if not payload or not payload.get("seq"):
        return {"ok": False, "error": "empty payload"}
    _dirs(bkroot)
    # 自愈：首次写就落 base，避免"先写后 init"造成链无起点（该 delta 会被标 coveredByBase）
    if not base_info(bkroot):
        try:
            ensure_base(dbroot, bkroot)
        except Exception:
            pass
    st = read_state(bkroot)
    seq = int(payload["seq"])

    for sha, ext in _payload_shas(payload):
        link_object(dbroot, bkroot, sha, ext)

    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    gz = gzip.compress(body, 6)
    name = "d_%06d.json.gz" % seq
    dst = _p(bkroot, "delta", name)
    tmp = dst + ".tmp"
    with open(tmp, "wb") as f:
        f.write(gz)
    os.replace(tmp, dst)

    entry = {"seq": seq, "file": name, "ts": payload.get("ts") or _now(),
             "t": int(time.time()), "kind": payload.get("kind") or "write",
             "bytes": len(gz), "sha256": _sha256_bytes(gz),
             "ins": len(payload.get("inserted") or []),
             "del": len(payload.get("deleted") or []),
             "shift": len(payload.get("ordShift") or []),
             "records": (payload.get("counts") or {}).get("records"),
             "images": (payload.get("counts") or {}).get("images")}
    st["deltas"] = [d for d in (st.get("deltas") or []) if d.get("seq") != seq] + [entry]
    st["lastSeq"] = max(st.get("lastSeq") or 0, seq)
    write_state(bkroot, st)
    return {"ok": True, "file": name, "bytes": len(gz), "coveredByBase": seq <= (st.get("baseSeq") or 0)}


def load_delta(bkroot, entry_or_seq):
    e = entry_or_seq
    if not isinstance(e, dict):
        st = read_state(bkroot)
        e = next((d for d in st["deltas"] if d.get("seq") == int(entry_or_seq)), None)
    if not e:
        raise FileNotFoundError("delta 不存在: %s" % entry_or_seq)
    with gzip.open(_p(bkroot, "delta", e["file"]), "rb") as f:
        return json.loads(f.read().decode("utf-8"))


# ---------------------------------------------------------------- 回放
def _signature(conn):
    """{uid: (业务字段元组, ((seq,sha,ext),...))} —— verify/restore 的比对基准。"""
    out = {}
    rows = conn.execute(
        "SELECT id,uid,ord,defect_date,line,model,reason,qty,stage,handle,"
        "img_count,source,legacy_row FROM defect_record "
        "WHERE deleted_at IS NULL ORDER BY ord ASC, id ASC").fetchall()
    for r in rows:
        imgs = conn.execute("SELECT seq,sha256,ext FROM defect_image "
                            "WHERE record_id=? ORDER BY seq ASC", (r["id"],)).fetchall()
        out[r["uid"]] = (tuple(r[k] for k in CMP_FIELDS),
                         tuple((x["seq"], x["sha256"], x["ext"]) for x in imgs))
    return out


def _apply(conn, d):
    """把一份 delta 应用到目标库（幂等：先按 uid 清掉再插）。"""
    n = {"del": 0, "ins": 0, "shift": 0}
    for r in d.get("deleted") or []:
        row = conn.execute("SELECT id FROM defect_record WHERE uid=?", (r["uid"],)).fetchone()
        if row:
            conn.execute("DELETE FROM defect_image WHERE record_id=?", (row["id"],))
            conn.execute("DELETE FROM defect_record WHERE id=?", (row["id"],))
            n["del"] += 1
    for r in d.get("inserted") or []:
        row = conn.execute("SELECT id FROM defect_record WHERE uid=?", (r["uid"],)).fetchone()
        if row:
            conn.execute("DELETE FROM defect_image WHERE record_id=?", (row["id"],))
            conn.execute("DELETE FROM defect_record WHERE id=?", (row["id"],))
        cur = conn.execute(
            "INSERT INTO defect_record(uid,ord,defect_date,line,model,reason,qty,stage,handle,"
            "img_count,rev,source,legacy_row,created_at,updated_at,created_by) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (r["uid"], r.get("ord") or 0, r.get("date") or "", r.get("line") or "",
             r.get("model") or "", r.get("reason") or "", r.get("qty") or "",
             r.get("stage") or "", r.get("handle") or "", r.get("imgCount") or 0,
             r.get("rev") or 1, r.get("source") or "manual", r.get("legacyRow"),
             r.get("createdAt") or _now(), r.get("updatedAt") or _now(),
             r.get("createdBy") or "web"))
        rid = cur.lastrowid
        for im in (r.get("images") or []):
            conn.execute(
                "INSERT INTO defect_image(uid,record_id,seq,sha256,ext,mime,width,height,bytes,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (_st.new_uid("i"), rid, im.get("seq") or 0, im.get("sha256"), im.get("ext") or "jpg",
                 im.get("mime") or "image/png", im.get("width"), im.get("height"),
                 im.get("bytes") or 0, _now()))
        n["ins"] += 1
    for uid, ord_v in d.get("ordShift") or []:
        conn.execute("UPDATE defect_record SET ord=? WHERE uid=?", (ord_v, uid))
        n["shift"] += 1
    return n


def build_chain(dbroot, bkroot, target=None, out_path=None, quiet=False):
    """base + delta 链回放 → 生成一个独立库文件。返回 (path, info)。不改动 live。"""
    _need_store()
    st = read_state(bkroot)
    man = base_info(bkroot)
    if not man:
        raise RuntimeError("base 尚未建立（先跑 deltabak_init）")
    base_seq = int(st.get("baseSeq") or man.get("seq") or 0)
    tgt = int(target) if target else int(st.get("lastSeq") or base_seq)
    if tgt < base_seq:
        raise ValueError("目标 seq=%d 早于 base（%d），已随压缩不可回" % (tgt, base_seq))
    tmp = out_path or os.path.join(
        os.environ.get("TEMP") or "/tmp", "dh_chain_%d_%s.db" % (tgt, os.getpid()))
    for p in (tmp, tmp + "-wal", tmp + "-shm"):
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass
    import shutil as _sh
    _sh.copy2(_p(bkroot, "base", man["file"]), tmp)
    conn = sqlite3.connect(tmp)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        applied = []
        for e in sorted(st.get("deltas") or [], key=lambda d: d.get("seq") or 0):
            s = int(e.get("seq") or 0)
            if s <= base_seq or s > tgt:
                continue
            d = load_delta(bkroot, e)
            _apply(conn, d)
            applied.append(s)
        conn.commit()
        return tmp, {"target": tgt, "baseSeq": base_seq, "applied": applied}
    finally:
        conn.close()


def verify(dbroot, bkroot, target=None):
    """链头回放结果 vs live 逐行比对（uid / 业务字段 / 序位 / 图片引用）。"""
    _need_store()
    path, info = build_chain(dbroot, bkroot, target)
    a = sqlite3.connect(path)
    a.row_factory = sqlite3.Row
    b = _st.connect(dbroot, readonly=True)
    try:
        sig_a = _signature(a)
        sig_b = _signature(b)
        only_a = sorted(set(sig_a) - set(sig_b))
        only_b = sorted(set(sig_b) - set(sig_a))
        diff = []
        for u in sorted(set(sig_a) & set(sig_b)):
            if sig_a[u] != sig_b[u]:
                fa, ia = sig_a[u]
                fb, ib = sig_b[u]
                fields = [CMP_FIELDS[i] for i in range(len(CMP_FIELDS)) if fa[i] != fb[i]]
                diff.append({"uid": u, "fields": fields,
                             "ord": [fa[0], fb[0]],
                             "images": [list(ia), list(ib)] if ia != ib else None})
        ok = not (only_a or only_b or diff)
        return {"ok": ok, "target": info["target"], "baseSeq": info["baseSeq"],
                "applied": info["applied"], "records": len(sig_b),
                "images": sum(len(v[1]) for v in sig_b.values()),
                "onlyInChain": only_a[:20], "onlyInLive": only_b[:20],
                "mismatch": diff[:20], "mismatchCount": len(diff),
                # 回放库在 finally 里随校验结束删除，故不回传路径（restore 才会保留）
                "chainFile": None}
    finally:
        a.close()
        b.close()
        # 回放出来的链库只是临时校验产物，关掉就删（否则每小时自检都会在 %TEMP% 留一个库，日积月累）
        for _p in (path, path + "-wal", path + "-shm"):
            try:
                os.remove(_p)
            except OSError:
                pass


def restore(dbroot, bkroot, target, out_path=None, apply_to_live=False):
    """恢复到某个变更点：默认只产出独立库文件；apply_to_live 时先备当前 live。"""
    path, info = build_chain(dbroot, bkroot, target, out_path=out_path)
    res = {"ok": True, "chainFile": path, "target": info["target"],
           "baseSeq": info["baseSeq"], "applied": info["applied"], "appliedToLive": False}
    if not apply_to_live:
        return res
    _dirs(bkroot)
    live = _st.db_path(dbroot)
    safe = _p(bkroot, "base", "prerestore_%s.db" % datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
    import shutil as _sh
    _sh.copy2(live, safe)
    for suf in ("-wal", "-shm"):
        if os.path.exists(live + suf):
            os.remove(live + suf)
    _sh.copy2(path, live)
    res.update({"appliedToLive": True, "preRestore": safe})
    return res


# ---------------------------------------------------------------- 链压缩
def maintain(dbroot, bkroot, keep_days=KEEP_DAYS, max_batches=MAX_BATCHES,
             max_bytes=MAX_BACKUP_BYTES, do_gc=True):
    """链压缩 + objects 引用式 GC。**不要放在写请求里**（压缩要删文件，本机删除慢）。

    压缩口径：把"超过 10 天"的 delta 合并进新 base，从而**精确保住 10 天窗口**；
    另有 200 批次 / 体积上限两个兜底条件。
    """
    _need_store()
    st = read_state(bkroot)
    base_seq = int(st.get("baseSeq") or 0)
    pend = [e for e in sorted(st.get("deltas") or [], key=lambda d: d.get("seq") or 0)
            if int(e.get("seq") or 0) > base_seq]
    if not pend:
        return {"ok": True, "compacted": 0, "reason": "no delta"}
    cutoff = int(time.time()) - int(keep_days) * 86400
    old = [e for e in pend if int(e.get("t") or 0) < cutoff]
    rest = pend[len(old):]
    if len(rest) > max_batches:
        old += rest[:len(rest) - max_batches]
    total = sum(int(e.get("bytes") or 0) for e in pend)
    if total > max_bytes and len(pend) > 1:
        old += pend[:max(1, len(pend) // 2)]
        old = sorted({int(e["seq"]): e for e in old}.values(), key=lambda e: e["seq"])
    if not old:
        return {"ok": True, "compacted": 0, "reason": "within window",
                "pend": len(pend), "bytes": total}

    last_seq = int(old[-1]["seq"])
    tmp, info = build_chain(dbroot, bkroot, target=last_seq,
                            out_path=os.path.join(bkroot, "base", "compacting.db"))
    name = "snapshot_%06d.db" % last_seq
    dst = _p(bkroot, "base", name)
    for fn in sorted(os.listdir(base_dir(bkroot))):
        if fn.startswith("snapshot_") and fn.endswith(".db") and fn != name:
            prev = _p(bkroot, "base", fn + ".prev")
            try:
                if os.path.exists(prev):
                    os.remove(prev)
                os.replace(_p(bkroot, "base", fn), prev)
            except OSError:
                pass
    os.replace(tmp, dst)
    conn = sqlite3.connect(dst)
    conn.row_factory = sqlite3.Row
    try:
        sig = _signature(conn)
        counts = {"records": len(sig), "images": sum(len(v[1]) for v in sig.values())}
        uid_hash, img_hash = _sig_hashes(sig)
    finally:
        conn.close()
    man = {"seq": last_seq, "file": name, "ts": _now(), "bytes": os.path.getsize(dst),
           "sha256": _sha256_file(dst), "counts": counts,
           "uidHash": uid_hash, "imgHash": img_hash, "compacted": len(old)}
    _json_write(_p(bkroot, "base", "manifest.json"), man)

    merged = {int(e["seq"]) for e in old}
    st = read_state(bkroot)
    st["baseSeq"] = last_seq
    st["deltas"] = [e for e in st.get("deltas") or [] if int(e.get("seq") or 0) not in merged]
    write_state(bkroot, st)

    # 删除已被合并的 delta：本机工作区外删除会被守卫拦，先改名移出再尽力删
    gone, fail = 0, 0
    for e in old:
        p = _p(bkroot, "delta", e["file"])
        if not os.path.exists(p):
            continue
        hidden = p + ".gone_%d" % int(time.time() * 1000)
        try:
            os.rename(p, hidden)
            gone += 1
        except OSError:
            fail += 1
            continue
        try:
            os.remove(hidden)
        except OSError:
            pass
    gc = gc_objects(bkroot) if do_gc else None
    return {"ok": True, "compacted": len(old), "baseSeq": last_seq, "baseBytes": man["bytes"],
            "movedOut": gone, "moveFailed": fail, "chainSeq": info.get("applied"),
            "counts": counts, "gc": gc}


def _referenced_shas(bkroot):
    refs = set()
    man = base_info(bkroot)
    if man:
        conn = sqlite3.connect(_p(bkroot, "base", man["file"]))
        try:
            for r in conn.execute("SELECT sha256, ext FROM defect_image"):
                refs.add("%s.%s" % (r[0], r[1]))
        finally:
            conn.close()
    st = read_state(bkroot)
    for e in st.get("deltas") or []:
        try:
            d = load_delta(bkroot, e)
        except Exception:
            continue
        for sha, ext in _payload_shas(d):
            refs.add("%s.%s" % (sha, ext))
    # 删除锚点（现有 delete/ 单元）里的图片同样受保护
    idx = _json_read(_p(bkroot, "delete", "index.json"), {}) or {}
    for it in idx.get("items") or []:
        for fn in (it.get("images") or []):
            refs.add(fn)
    return refs


def gc_objects(bkroot):
    """只删「base ∪ delta ∪ 删除锚点」都不引用的 objects 链接。"""
    refs = _referenced_shas(bkroot)
    removed = kept = 0
    d = objects_dir(bkroot)
    if not os.path.isdir(d):
        return {"kept": 0, "removed": 0}
    for sub in os.listdir(d):
        sd = os.path.join(d, sub)
        if not os.path.isdir(sd):
            continue
        for fn in os.listdir(sd):
            if fn in refs:
                kept += 1
                continue
            p = os.path.join(sd, fn)
            try:
                os.rename(p, p + ".gone_%d" % int(time.time() * 1000))
                removed += 1
            except OSError:
                pass
    return {"kept": kept, "removed": removed}


# ---------------------------------------------------------------- 状态汇总
def status(dbroot, bkroot):
    st = read_state(bkroot)
    man = base_info(bkroot)
    ds = sorted(st.get("deltas") or [], key=lambda d: d.get("seq") or 0)
    pend = [e for e in ds if int(e.get("seq") or 0) > int(st.get("baseSeq") or 0)]
    idx = _json_read(_p(bkroot, "delete", "index.json"), {}) or {}
    ages = [int(time.time()) - int(e.get("t") or 0) for e in pend]
    obj_bytes = 0
    d = objects_dir(bkroot)
    if os.path.isdir(d):
        for sub in os.listdir(d):
            sd = os.path.join(d, sub)
            if os.path.isdir(sd):
                for fn in os.listdir(sd):
                    try:
                        obj_bytes += os.path.getsize(os.path.join(sd, fn))
                    except OSError:
                        pass
    return {
        "ok": True, "dir": bkroot,
        "baseSeq": st.get("baseSeq"), "lastSeq": st.get("lastSeq"),
        "base": ({"seq": man["seq"], "file": man["file"], "bytes": man["bytes"],
                  "records": (man.get("counts") or {}).get("records")} if man else None),
        "deltas": len(ds), "pending": len(pend),
        "deltaBytes": sum(int(e.get("bytes") or 0) for e in ds),
        "oldestDays": round(max(ages) / 86400.0, 2) if ages else 0,
        "windowDays": KEEP_DAYS, "maxBatches": MAX_BATCHES,
        "anchors": {"count": len(idx.get("items") or []), "keep": idx.get("keep"),
                    "floor": 6},
        "objectsBytes": obj_bytes,
        "totalBytes": (man or {}).get("bytes", 0) + sum(int(e.get("bytes") or 0) for e in ds),
    }
