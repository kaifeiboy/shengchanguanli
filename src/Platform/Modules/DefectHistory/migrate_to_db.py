# -*- coding: utf-8 -*-
"""不良履历：xlsx -> SQLite 一次性只读迁移器。

安全约束（务必遵守）：
  * 对源工作簿**只读**：openpyxl 仅 load，绝不 save / 不修改单元格 / 不重排 / 不复制成新 xlsx；
  * 不删除、不移动、不改名源文件；
  * 输出只落到 {root}/_db/（SQLite + 图片文件），不产生任何 Office/PDF 文件；
  * 单事务写入，任一条异常整体回滚，不留半成品。

用法：
  python migrate_to_db.py --root "E:/生产不良履历"
  python migrate_to_db.py --root "E:/生产不良履历" --rebuild    # 已有库时强制重建（旧库改名为 .db.old_*）
  python migrate_to_db.py --root "E:/生产不良履历" --verify-only # 只校验现有库与源是否一致

退出码：0 成功 / 非 0 失败（不切换）。
"""

import os
import sys
import json
import hashlib
import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import defect_history as dh
import dh_store as st


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _norm_text(v):
    """与 xlsx 单元格等价的规范文本（日期统一 yyyy-mm-dd）。"""
    if v is None:
        return ""
    if isinstance(v, datetime.datetime):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, datetime.date):
        return v.strftime("%Y-%m-%d")
    return str(v)


def read_source(root):
    """只读解析源工作簿。返回 (rows, imgs, info)。

    rows: [(idx, [8 个规范文本])]，idx 与既有 row 语义一致（read_rows 下标，表头行保留占位）
    imgs: [(data_idx, bytes, ext)]
    """
    path = dh.book_path(root)
    if not os.path.exists(path):
        raise SystemExit("源工作簿不存在: %s" % path)

    info = {
        "file": path,
        "size": os.path.getsize(path),
        "mtime": datetime.datetime.fromtimestamp(os.path.getmtime(path)).strftime("%Y-%m-%d %H:%M:%S"),
        "sha256": _sha256_file(path),
    }

    wb = dh.load_workbook(path, data_only=True)   # 只读，不 save
    try:
        ws = wb[dh.SHEET_NAME]
        raw = dh.read_rows(ws)
        rows = []
        for idx, vals in enumerate(raw):
            if dh.is_header_row(vals):
                continue                      # 表头假行不入库，但保留其下标占位（与 row 语义一致）
            rows.append((idx, [_norm_text(v) for v in (list(vals) + [""] * 8)[:8]]))

        imgs = []
        for im in ws._images:
            try:
                d = im.anchor._from.row - 1      # 与 img_count_for_row / sheet_images 完全一致
            except Exception:
                raise SystemExit("图片锚点解析失败，中止迁移（不猜测）")
            data = None
            try:
                data = im._data()
            except Exception as e:
                raise SystemExit("第 %d 行图片字节读取失败: %s，中止迁移" % (d, e))
            if not data:
                raise SystemExit("第 %d 行存在空图片字节，中止迁移" % d)
            imgs.append((d, data, st.guess_ext(data)))
    finally:
        wb.close()

    return rows, imgs, info


def build_db(root, rows, imgs, rebuild=False):
    p = st.db_path(root)
    if os.path.exists(p):
        if not rebuild:
            # 已有库：检查是否为空
            c = st.connect(root, readonly=True)
            try:
                n = c.execute("SELECT COUNT(*) AS c FROM defect_record").fetchone()["c"]
            except Exception:
                n = 0
            finally:
                c.close()
            if n > 0:
                raise SystemExit("数据库已存在且含 %d 条记录；如需重建请加 --rebuild" % n)
        else:
            bak = p + ".old_" + datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            os.replace(p, bak)
            for suffix in ("-wal", "-shm"):
                if os.path.exists(p + suffix):
                    try:
                        os.remove(p + suffix)
                    except OSError:
                        pass
            print("旧库已改名: %s" % os.path.basename(bak))

    conn = st.connect(root)
    try:
        st.init_schema(conn)
        conn.execute("BEGIN IMMEDIATE")

        # ord 以「连续 1..N」写入，与既有 row 语义（1 起）一致
        idx_to_recid = {}
        for seq, (idx, vals) in enumerate(rows, start=1):
            # ord = 源 read_rows 下标（表头行占 0），与既有 row 语义完全一致
            ordv = idx if idx >= 1 else seq
            cur = conn.execute(
                "INSERT INTO defect_record(uid,ord,defect_date,line,model,reason,qty,stage,handle,"
                "img_count,rev,source,legacy_row,created_at,updated_at,created_by) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (st.new_uid(), ordv, vals[0], vals[1], vals[2], vals[3], vals[4], vals[5], vals[7],
                 0, 1, "migrate", idx, st.utc_now(), st.utc_now(), "migration"))
            idx_to_recid[idx] = cur.lastrowid

        # 图片
        seq_by_rec = {}
        n_img = 0
        for d, data, ext in imgs:
            rec = idx_to_recid.get(d)
            if rec is None:
                conn.rollback()
                raise SystemExit("第 %d 行图片找不到对应记录（锚点错位），已回滚，中止迁移" % d)
            meta = st.put_image(root, data)
            s = seq_by_rec.get(rec, 0)
            seq_by_rec[rec] = s + 1
            conn.execute(
                "INSERT INTO defect_image(uid,record_id,seq,sha256,ext,mime,width,height,bytes,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (st.new_uid("i"), rec, s, meta["sha256"], meta["ext"], meta["mime"],
                 meta["width"], meta["height"], meta["bytes"], st.utc_now()))
            n_img += 1

        for rec, n in seq_by_rec.items():
            conn.execute("UPDATE defect_record SET img_count=? WHERE id=?", (n, rec))

        st.set_meta(conn, "schema_version", st.SCHEMA_VERSION)
        st.set_meta(conn, "source_file", os.path.basename(dh.book_path(root)))
        st.set_meta(conn, "source_sha256", _sha256_file(dh.book_path(root)))
        st.set_meta(conn, "migrated_at", st.utc_now())
        st.bump_change(conn, "migrate")
        fp = st.write_integrity(conn)
        conn.commit()
        return fp
    except BaseException:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def verify(root, rows, imgs):
    """双角度校验：① 字段逐条比对 ② 图片 sha 集合比对。返回 (ok, details)"""
    conn = st.connect(root, readonly=True)
    det = []
    ok = True
    try:
        recs = conn.execute(
            "SELECT * FROM defect_record WHERE deleted_at IS NULL ORDER BY ord ASC, id ASC").fetchall()
        det.append(("记录数", len(rows), len(recs)))
        if len(rows) != len(recs):
            ok = False

        # ① 逐条字段比对（按 ord 对齐，ord 即源 idx）
        #    注：G 列（不良图片占位）不入库 —— 它是图片锚点占位列，既有 _rewrite 每次写回都会置空；
        #    源文件里残留的 '#VALUE!' / 空格属历史公式脏数据，无业务含义，故比对时跳过。
        by_ord = {r["ord"]: r for r in recs}
        bad = 0
        g_dirty = 0
        for idx, vals in rows:
            if str(vals[6] or "").strip() not in ("",):
                g_dirty += 1
            r = by_ord.get(idx)
            if r is None:
                det.append(("缺失行 ord=%d" % idx, "存在", "缺失"))
                bad += 1
                continue
            src_cmp = vals[0:6] + [vals[7]]          # A-F + H（跳过 G）
            got_cmp = [r["defect_date"], r["line"], r["model"], r["reason"],
                       r["qty"], r["stage"], r["handle"]]
            if src_cmp != got_cmp:
                bad += 1
                if bad <= 3:
                    det.append(("字段不一致 ord=%d" % idx, src_cmp, got_cmp))
        det.append(("字段不一致行数(A-F,H)", 0, bad))
        det.append(("G 列历史脏值行数(不入库)", "%d（已按既有写回语义排除）" % g_dirty,
                    "%d（已按既有写回语义排除）" % g_dirty))
        if bad:
            ok = False

        # ② 图片：源 sha 集合 vs 库 sha 集合（含行归属）
        src = {}
        for d, data, ext in imgs:
            src.setdefault(d, []).append(hashlib.sha256(data).hexdigest())
        got = {}
        for r in recs:
            got[r["ord"]] = [x["sha256"] for x in conn.execute(
                "SELECT sha256 FROM defect_image WHERE record_id=? ORDER BY seq", (r["id"],))]
        src_flat = sorted(sum(src.values(), []))
        got_flat = sorted(sum(got.values(), []))
        det.append(("图片总数", len(src_flat), len(got_flat)))
        det.append(("图片 sha 集合一致", True, src_flat == got_flat))
        if src_flat != got_flat:
            ok = False
        diff_rows = [d for d in set(list(src) + list(got)) if sorted(src.get(d, [])) != sorted(got.get(d, []))]
        det.append(("行-图归属不一致行数", 0, len(diff_rows)))
        if diff_rows:
            ok = False

        # ③ 图片文件落盘完整性
        missing = []
        for r in conn.execute("SELECT sha256, ext FROM defect_image"):
            if not os.path.exists(st.image_path(root, r["sha256"], r["ext"])):
                missing.append(r["sha256"][:12])
        det.append(("图片文件缺失数", 0, len(missing)))
        if missing:
            ok = False
            det.append(("缺失示例", "-", missing[:5]))

        # ④ 统计一致性
        s = st.stats(conn)
        src_months = {}
        for idx, vals in rows:
            m = vals[0][:7]
            src_months[m] = src_months.get(m, 0) + 1
        got_months = {x["month"]: x["count"] for x in s["months"]}
        det.append(("月份分布一致", True, src_months == got_months))
        if src_months != got_months:
            ok = False
            det.append(("月份差异", src_months, got_months))
    finally:
        conn.close()
    return ok, det


def main(argv):
    args = dh.parse_args(argv)
    root = args.get("root")
    if not root:
        print(json.dumps({"ok": False, "error": "缺少 --root"}, ensure_ascii=False))
        return 2
    rebuild = "--rebuild" in argv
    verify_only = "--verify-only" in argv

    rows, imgs, info = read_source(root)
    print("源文件: %s  %.1fMB  mtime=%s" % (os.path.basename(info["file"]), info["size"] / 1e6, info["mtime"]))
    print("解析结果: 数据行=%d  图片=%d" % (len(rows), len(imgs)))

    if not verify_only:
        fp = build_db(root, rows, imgs, rebuild=rebuild)
        print("写入完成: rows=%d images=%d" % (fp["rows"], fp["images"]))

    ok, det = verify(root, rows, imgs)
    print("\n==== 校验 ====")
    for name, exp, got in det:
        flag = "OK  " if (exp == got or got is True) else "FAIL"
        print("  [%s] %-24s 期望=%s 实际=%s" % (flag, name, exp, got))

    report = {
        "ok": ok,
        "at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": info,
        "parsed": {"rows": len(rows), "images": len(imgs)},
        "checks": [{"name": n, "expected": str(e), "actual": str(g)} for n, e, g in det],
        "db": st.db_path(root),
        "images_dir": st.images_dir(root),
    }
    out = os.path.join(st.db_dir(root), "migration_report_%s.json"
                       % datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print("\n报告: %s" % out)
    print("结论: %s" % ("PASS 数据一致" if ok else "FAIL 存在差异，禁止切换"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
