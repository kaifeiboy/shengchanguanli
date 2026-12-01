# -*- coding: utf-8 -*-
"""独立校验：SQLite 库 vs 源 xlsx（第二角度，刻意不复用 defect_history / 迁移器代码）。

目的：若迁移器自身读表逻辑有 bug，自校验会「自说自话」通过；本脚本用另一条
独立实现（openpyxl 逐格读 + zipfile 直读 media + sqlite3 直连）交叉验证。

检查项：
  1. 记录条数与 ord 对齐
  2. A-F / H 逐条逐格比对（G 列图片占位不入库，明确排除）
  3. 图片多重集合 sha256 全等 + 文件落盘字节可复核
  4. 行-图归属一致（独立解析图片锚点）
  5. 月份分布一致

用法：python verify_db_vs_xlsx.py --root "E:/生产不良履历"
退出码 0=一致
"""

import os
import sys
import json
import sys as _s
import sqlite3
import zipfile
import hashlib
import datetime
import collections

import openpyxl

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

BOOK_NAME = "不良履历汇总.xlsx"
SHEET_NAME = "不良履历"


def norm(v):
    if v is None:
        return ""
    if isinstance(v, datetime.datetime):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, datetime.date):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, float) and v == int(v):
        return str(int(v))
    return str(v)


def read_source_independent(book):
    """独立实现：逐格读、自行判定空行/合计行/表头行。"""
    wb = openpyxl.load_workbook(book, data_only=True)
    try:
        ws = wb[SHEET_NAME]
        rows = []
        idx = -1
        for r in range(2, ws.max_row + 1):
            vals = [ws.cell(r, c).value for c in range(1, 9)]
            if all(v is None or str(v).strip() == "" for v in vals):
                continue
            if any(isinstance(v, str) and v.strip().startswith("合计") for v in vals):
                continue
            idx += 1
            if str(vals[0] or "").strip() == "日期" and str(vals[2] or "").strip() == "型号":
                continue                      # 表头行占位不入库
            rows.append((idx, [norm(v) for v in vals]))
        # 图片锚点（独立解析，不调用模块函数）
        anchors = collections.defaultdict(list)
        for im in ws._images:
            try:
                anchors[im.anchor._from.row - 1].append(im._data())
            except Exception:
                anchors[im.anchor._from.row - 1].append(None)
        return rows, anchors
    finally:
        wb.close()


def media_shas(book):
    z = zipfile.ZipFile(book)
    out = []
    for n in z.namelist():
        if n.startswith("xl/media/") and not n.endswith("/"):
            out.append((n, hashlib.sha256(z.read(n)).hexdigest()))
    return out


def main(argv):
    root = None
    for i, a in enumerate(argv):
        if a == "--root" and i + 1 < len(argv):
            root = argv[i + 1]
    root = root or "E:/生产不良履历"
    book = os.path.join(root, BOOK_NAME)
    db = os.path.join(root, "_db", "defecthistory.db")

    if not os.path.exists(book):
        print("源文件不存在: " + book); return 2
    if not os.path.exists(db):
        print("数据库不存在: " + db); return 2

    src_rows, src_anchors = read_source_independent(book)
    mshas = media_shas(book)

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    recs = conn.execute("SELECT * FROM defect_record WHERE deleted_at IS NULL ORDER BY ord").fetchall()
    db_imgs = conn.execute(
        "SELECT r.ord AS ord, i.sha256 AS sha, i.ext AS ext, i.bytes AS bytes "
        "FROM defect_image i JOIN defect_record r ON r.id=i.record_id "
        "WHERE r.deleted_at IS NULL ORDER BY r.ord, i.seq").fetchall()

    checks = []
    ok = True

    # 1 条数
    checks.append(("记录条数", len(src_rows), len(recs)))
    ok = ok and len(src_rows) == len(recs)

    # 2 逐条字段（A-F,H）
    by_ord = {r["ord"]: r for r in recs}
    bad = []
    for idx, vals in src_rows:
        r = by_ord.get(idx)
        if r is None:
            bad.append((idx, "记录缺失", ""))
            continue
        a = vals[0:6] + [vals[7]]
        b = [r["defect_date"], r["line"], r["model"], r["reason"],
             r["qty"], r["stage"], r["handle"]]
        if a != b:
            bad.append((idx, a, b))
    checks.append(("字段差异行数(A-F,H)", 0, len(bad)))
    ok = ok and not bad

    # 3 图片多重集合
    src_flat = sorted(x[1] for x in mshas)          # media_shas 已返回 sha 十六进制串
    db_flat = sorted(x["sha"] for x in db_imgs)
    checks.append(("图片数", len(src_flat), len(db_flat)))
    checks.append(("图片 sha 多重集全等", True, src_flat == db_flat))
    ok = ok and src_flat == db_flat

    # 3b 文件字节复核
    miss = []
    for x in db_imgs:
        p = os.path.join(root, "_db", "images", x["sha"][:2], "%s.%s" % (x["sha"], x["ext"]))
        if not os.path.exists(p):
            miss.append(x["sha"][:10] + "(缺失)")
            continue
        with open(p, "rb") as f:
            if hashlib.sha256(f.read()).hexdigest() != x["sha"]:
                miss.append(x["sha"][:10] + "(字节不符)")
    checks.append(("图片文件字节复核失败数", 0, len(miss)))
    ok = ok and not miss

    # 4 行-图归属
    src_map = {d: sorted(hashlib.sha256(b).hexdigest() for b in bs) for d, bs in src_anchors.items()}
    got_map = collections.defaultdict(list)
    for x in db_imgs:
        got_map[x["ord"]].append(x["sha"])
    got_map = {k: sorted(v) for k, v in got_map.items()}
    diff = [d for d in set(list(src_map) + list(got_map))
            if src_map.get(d, []) != got_map.get(d, [])]
    checks.append(("行-图归属不一致行数", 0, len(diff)))
    ok = ok and not diff

    # 5 月份分布
    sm = collections.Counter(v[0][:7] for _, v in src_rows)
    dm = collections.Counter(r["defect_date"][:7] for r in recs)
    checks.append(("月份分布一致", True, dict(sm) == dict(dm)))
    ok = ok and dict(sm) == dict(dm)

    print("==== 独立校验（第二角度）====")
    for name, exp, got in checks:
        flag = "OK  " if (exp == got or got is True) else "FAIL"
        print("  [%s] %-24s 源/期望=%s  库/实际=%s" % (flag, name, exp, got))
    if bad:
        print("\n  字段差异样例(最多3条):")
        for b in bad[:3]:
            print("   ord=%s\n     源=%s\n     库=%s" % b)
    print("\n结论: %s" % ("PASS 两角度一致" if ok else "FAIL 存在差异"))
    conn.close()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
