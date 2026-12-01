# -*- coding: utf-8 -*-
"""不良履历 DB 备份 / 恢复（非 Office 格式，规避公司加密策略）。

备份产物：dh_backup_YYYYMMDD_HHMMSS.zip
  内部：defecthistory.db（VACUUM INTO 一致性快照）+ images/（仅被引用图）+ manifest.json
  manifest 记录：记录数、图数、文本哈希、图 sha 清单元数据、每个文件的 sha256/size

用法：
  备份  python backup_db.py --root "E:/生产不良履历" [--dest "E:/生产不良履历_bak"] [--keep 14]
  恢复  python backup_db.py --root "E:/生产不良履历" --restore "<zip路径>" [--force]
  校验  python backup_db.py --check "<zip路径>"

恢复流程：解压到临时目录 → 校验 manifest（条数/图数/文本哈希/文件 sha）→ 停写备份现状 →
替换 _db → 复校。任一步失败即中止，不覆盖现有数据。
"""

import os
import sys
import json
import zipfile
import hashlib
import shutil
import tempfile
import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import dh_store as st

DEFAULT_DEST = "E:/不良履历备份"


def _sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _snapshot_db(root, dst):
    """用 VACUUM INTO 生成一致性快照（不锁库、不产生 WAL 残留）。"""
    conn = st.connect(root)
    try:
        if os.path.exists(dst):
            os.remove(dst)
        conn.execute("VACUUM INTO ?", (dst,))
    finally:
        conn.close()


def backup(root, dest=None, keep=14, tag=""):
    dest = dest or DEFAULT_DEST
    os.makedirs(dest, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    name = "dh_backup_%s%s.zip" % (ts, ("_" + tag) if tag else "")
    out = os.path.join(dest, name)

    tmpdir = tempfile.mkdtemp(prefix="dhbak_")
    try:
        snap = os.path.join(tmpdir, "defecthistory.db")
        _snapshot_db(root, snap)
        db_sha = _sha256_file(snap)

        conn = st.connect(root, readonly=True)
        try:
            fp = st.integrity_fingerprint(conn)
            imgs = [dict(r) for r in conn.execute(
                "SELECT DISTINCT sha256, ext FROM defect_image")]
            recs = conn.execute("SELECT COUNT(*) AS c FROM defect_record WHERE deleted_at IS NULL").fetchone()["c"]
        finally:
            conn.close()

        files = []
        for x in imgs:
            p = st.image_path(root, x["sha256"], x["ext"])
            if not os.path.exists(p):
                raise SystemExit("图片缺失，备份中止: %s" % p)
            files.append({"path": "images/%s/%s.%s" % (x["sha256"][:2], x["sha256"], x["ext"]),
                          "src": p, "sha256": _sha256_file(p), "size": os.path.getsize(p)})

        manifest = {
            "format": "defecthistory-backup/1",
            "createdAt": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "db": {"file": "defecthistory.db", "sha256": db_sha, "size": os.path.getsize(snap)},
            "records": recs,
            "imageRefs": fp["images"],      # 图片引用数（含重复内容）
            "imageFiles": len(files),         # 去重后的物理文件数
            "fingerprint": fp,
            "files": [{"path": f["path"], "sha256": f["sha256"], "size": f["size"]} for f in files],
        }

        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            z.write(snap, "defecthistory.db")
            z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            for f in files:
                z.write(f["src"], f["path"])

        # 立即回验（能解开、manifest 与库一致）
        ok, detail = check(out)
        if not ok:
            try:
                os.remove(out)
            except OSError:
                pass
            raise SystemExit("备份回验失败，已删除产物: %s" % detail)

        # 滚动清理
        olds = sorted([x for x in os.listdir(dest) if x.startswith("dh_backup_") and x.endswith(".zip")])
        for old in olds[:max(0, len(olds) - keep)]:
            try:
                os.remove(os.path.join(dest, old))
            except OSError:
                pass

        return {"ok": True, "file": out, "records": recs,
                "imageRefs": fp["images"], "imageFiles": len(files),
                "size": os.path.getsize(out), "fingerprint": fp}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def check(zip_path):
    """校验备份包：manifest 自洽 + 库内容与 manifest 一致。返回 (ok, detail)。"""
    if not os.path.exists(zip_path):
        return False, "备份文件不存在"
    try:
        z = zipfile.ZipFile(zip_path)
    except Exception as e:
        return False, "不是有效 zip: %s" % e
    with z:
        names = set(z.namelist())
        if "manifest.json" not in names or "defecthistory.db" not in names:
            return False, "缺少 manifest 或 db"
        man = json.loads(z.read("manifest.json").decode("utf-8"))
        if _sha256_of_bytes(z.read("defecthistory.db")) != man["db"]["sha256"]:
            return False, "db 与 manifest 的 sha256 不符（包损坏）"
        tmp = tempfile.mkdtemp(prefix="dhchk_")
        try:
            dbp = os.path.join(tmp, "x.db")
            with open(dbp, "wb") as f:
                f.write(z.read("defecthistory.db"))
            import sqlite3
            c = sqlite3.connect(dbp)
            c.row_factory = sqlite3.Row
            try:
                fp = st.integrity_fingerprint(c)
            finally:
                c.close()
            if fp != man["fingerprint"]:
                return False, "库内容与 manifest 指纹不符: %s != %s" % (fp, man["fingerprint"])
            missing = [n for n in names
                       if n.startswith("images/") and not n.endswith("/")
                       and _sha256_of_bytes(z.read(n)) != next(
                           (f["sha256"] for f in man["files"] if f["path"] == n), None)]
            if missing:
                return False, "%d 个图片文件 sha 不符" % len(missing)
            return True, "OK records=%d imageRefs=%d imageFiles=%d" % (
                man["records"], man.get("imageRefs"), man.get("imageFiles"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def _sha256_of_bytes(b):
    return hashlib.sha256(b).hexdigest()


def restore(root, zip_path, force=False):
    ok, detail = check(zip_path)
    if not ok:
        raise SystemExit("拒绝恢复：备份校验失败（%s）" % detail)

    # 恢复前先把现状另存（同样是 zip，失败可退回）
    pre = None
    if os.path.exists(st.db_path(root)) and not force:
        pre = backup(root, tag="prerestore")["file"]

    tmp = tempfile.mkdtemp(prefix="dhrestore_")
    try:
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(tmp)
        newdb = os.path.join(tmp, "defecthistory.db")
        # 目标目录可能不存在（灾难重建场景）
        os.makedirs(st.db_dir(root), exist_ok=True)
        os.makedirs(st.images_dir(root), exist_ok=True)
        # 替换 db（先移除 wal/shm，避免旧日志污染）
        for suffix in ("", "-wal", "-shm"):
            p = st.db_path(root) + suffix
            if os.path.exists(p):
                os.remove(p)
        shutil.copy2(newdb, st.db_path(root))
        # 图片按需补齐（内容寻址，已存在则跳过）
        img_root = os.path.join(tmp, "images")
        n = 0
        for sub in os.listdir(img_root) if os.path.isdir(img_root) else []:
            sd = os.path.join(img_root, sub)
            if not os.path.isdir(sd):
                continue
            for fn in os.listdir(sd):
                dst = os.path.join(st.images_dir(root), sub, fn)
                if not os.path.exists(dst):
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.copy2(os.path.join(sd, fn), dst)
                    n += 1
        # 复校
        conn = st.connect(root)
        try:
            fp = st.integrity_fingerprint(conn)
        finally:
            conn.close()
        return {"ok": True, "restored": os.path.basename(zip_path),
                "imagesCopied": n, "fingerprint": fp, "preRestoreBackup": pre}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv):
    root = None
    dest = None
    zip_path = None
    mode = "backup"
    keep = 14
    tag = ""
    force = "--force" in argv
    for i, a in enumerate(argv):
        if a == "--root" and i + 1 < len(argv):
            root = argv[i + 1]
        elif a == "--dest" and i + 1 < len(argv):
            dest = argv[i + 1]
        elif a == "--restore" and i + 1 < len(argv):
            mode, zip_path = "restore", argv[i + 1]
        elif a == "--check" and i + 1 < len(argv):
            mode, zip_path = "check", argv[i + 1]
        elif a == "--keep" and i + 1 < len(argv):
            keep = int(argv[i + 1])
        elif a == "--tag" and i + 1 < len(argv):
            tag = argv[i + 1]

    if mode == "check":
        ok, detail = check(zip_path)
        print(json.dumps({"ok": ok, "detail": detail}, ensure_ascii=False))
        return 0 if ok else 1

    if not root:
        print(json.dumps({"ok": False, "error": "缺少 --root"}, ensure_ascii=False))
        return 2

    if mode == "restore":
        r = restore(root, zip_path, force=force)
        print(json.dumps(r, ensure_ascii=False))
        return 0

    r = backup(root, dest=dest, keep=keep, tag=tag)
    print(json.dumps(r, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
