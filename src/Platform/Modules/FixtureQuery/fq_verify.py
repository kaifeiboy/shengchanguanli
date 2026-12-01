#!/usr/bin/env python3
# fq_verify.py：独立四角度验证（A DB 只读底层 / B 源表重解析 vs 库 / C 导出版式 / D 二维码解码）。全程只读，不写任何文件。

import argparse
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import sys
import traceback

import openpyxl
from openpyxl.utils import get_column_letter
from PIL import Image

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

# ---- 源表结构常量（与 fq_import.py 保持一致）----
SECTIONS = {1: (7, 19, 4), 2: (24, 36, 21), 3: (41, 53, 38)}
SEQ_COLS = (1, 4, 7, 10)
HEADER_ROWS = (23, 40)
REPEAT_HEADER_TEXT = '序号'
SHEET_COUNT = 10
NON_DATA_ROWS = (1, 4, 5, 6, 20, 21, 22, 23, 37, 38, 39, 40)
EXPECTED_TOTAL = 788
EXPECTED_INT = 694
EXPECTED_STR = 94
EXPECTED_ZERO = 94

DB_COLS = ('uid', 'seq_text', 'seq_kind', 'seq_sort', 'model', 'sheet',
           'sheet_idx', 'section', 'section_title', 'grp', 'src_row',
           'seq_col', 'model_col', 'slot', 'source')
CMP_FIELDS = ('seq_text', 'seq_kind', 'seq_sort', 'model', 'sheet', 'sheet_idx',
              'section', 'section_title', 'grp', 'src_row', 'seq_col', 'model_col', 'slot')


class VerifyError(Exception):
    def __init__(self, cn, en='', mismatch=0):
        super().__init__(cn)
        self.cn = cn
        self.en = en
        self.mismatch = mismatch


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def slot_of(si, sec, grp, row):
    return f"s{si:02d}_c{sec}_g{grp}_r{row:02d}"


def iter_slots():
    for si in range(SHEET_COUNT):
        for sec, (r0, r1, _) in SECTIONS.items():
            for row in range(r0, r1 + 1):
                if row in HEADER_ROWS:
                    continue
                for grp in range(1, 5):
                    sc = SEQ_COLS[grp - 1]
                    yield (si, sec, grp, row, sc, sc + 1, slot_of(si, sec, grp, row))


def norm(v):
    return None if v is None or v == '' else v


def numeq(a, b):
    if a is None or b is None:
        return a is None and b is None
    try:
        return abs(float(a) - float(b)) <= 1e-6
    except (TypeError, ValueError):
        return a == b


def parse_source(wb):
    """重新只读解析源 xlsx（同 fq_import 规则，跳过 R23/R40）。"""
    sheets = list(wb.worksheets)
    records = []
    for si, ws in enumerate(sheets):
        sheet = ws.title
        for sec, (r0, r1, title_row) in SECTIONS.items():
            tv = ws.cell(row=title_row, column=1).value
            section_title = tv if isinstance(tv, str) else ('' if tv is None else str(tv))
            for row in range(r0, r1 + 1):
                if row in HEADER_ROWS:
                    continue
                for grp in range(1, 5):
                    sc = SEQ_COLS[grp - 1]
                    mc = sc + 1
                    sv = ws.cell(row=row, column=sc).value
                    if isinstance(sv, str) and sv.strip() == REPEAT_HEADER_TEXT:
                        continue
                    if sv is None or sv == '':
                        continue
                    mv = ws.cell(row=row, column=mc).value
                    model = '' if mv is None else (mv if isinstance(mv, str) else str(mv))
                    seq_kind = 'int' if (isinstance(sv, int) and not isinstance(sv, bool)) else 'str'
                    seq_text = str(sv)
                    seq_sort = int(sv) if seq_kind == 'int' else (int(seq_text) if seq_text.isdigit() else 0)
                    records.append({
                        'seq_text': seq_text, 'seq_kind': seq_kind, 'seq_sort': seq_sort,
                        'model': model, 'sheet': sheet, 'sheet_idx': si,
                        'section': sec, 'section_title': section_title, 'grp': grp,
                        'src_row': row, 'seq_col': sc, 'model_col': mc,
                        'slot': slot_of(si, sec, grp, row),
                    })
    return records, [ws.title for ws in sheets]


def expected_from_db(db_rows):
    """数据区期望值取自库当前值（可能已被 C# 更新过）。"""
    exp = {}
    for r in db_rows:
        seq_val = int(r['seq_text']) if r['seq_kind'] == 'int' else r['seq_text']
        exp[(r['sheet_idx'], r['section'], r['grp'], r['src_row'])] = (seq_val, r['model'])
    return exp


def import_baseline(db_rows, change_rows):
    """B 段的比较基准 = 「导入后、任何编辑前」的库状态。

    模块本身支持记录级新增/修改/删除，导入后 DB 允许与源表产生合法差异；
    因此不能用当前值去和源表逐格比。对每个被 update 过的 slot，取 change_log
    中最早一条 update 的 before_json 还原导入时的原始值；其余 slot 用当前值。
    返回 (baseline_by_slot, divergence)，divergence 会在结果里如实上报，不隐藏。
    """
    earliest = {}
    for r in change_rows:  # 调用方按 id 升序传入
        if r['action'] != 'update' or not r['before_json']:
            continue
        slot = r['slot']
        if slot not in earliest:
            earliest[slot] = json.loads(r['before_json'])
    baseline, divergence = {}, []
    for r in db_rows:
        slot = r['slot']
        b = earliest.get(slot)
        # 同一槽位若曾被删后重建（uid 变了），旧记录的变更日志不能当作新记录的基线
        if b is None or b.get('uid') != r.get('uid'):
            baseline[slot] = r
            continue
        seq_text = str(b['seq_text'])
        seq_kind = b['seq_kind']
        grp = int(b['grp'])
        sc = SEQ_COLS[grp - 1]
        restored = dict(r)
        restored.update({
            'seq_text': seq_text,
            'seq_kind': seq_kind,
            'seq_sort': int(seq_text) if seq_kind == 'int' else (int(seq_text) if seq_text.isdigit() else 0),
            'model': b.get('model', ''),
            'sheet': b['sheet'],
            'sheet_idx': int(b['sheet_idx']),
            'section': int(b['section']),
            'section_title': b['section_title'],
            'grp': grp,
            'src_row': int(b['src_row']),
            'seq_col': sc,
            'model_col': sc + 1,
            'slot': b['slot'],
        })
        baseline[slot] = restored
        if restored['model'] != r['model'] or restored['seq_text'] != r['seq_text']:
            divergence.append({
                'slot': slot, 'uid': r.get('uid'), 'sheet': r['sheet'], 'seq': r['seq_text'],
                'model_at_import': restored['model'], 'model_now': r['model'],
            })
    return baseline, divergence


def infer_kind(seq_text):
    """与 C# FixtureQueryStore.InferSeqKind / fq_import 完全同规则：纯 ASCII 数字且无前导零 → int。"""
    if not seq_text:
        return 'int'
    digits = all('0' <= c <= '9' for c in seq_text)
    leading_zero = len(seq_text) > 1 and seq_text[0] == '0' and digits
    return 'int' if (digits and not leading_zero) else 'str'


def expected_sections(wb):
    """版式清单应有 30 条：10 表 × 3 段，标题取该段标题行 A 列（与 fq_import.build_sections 同规则）。"""
    out = {}
    for si, ws in enumerate(wb.worksheets):
        for sec, (_, _, title_row) in SECTIONS.items():
            tv = ws.cell(row=title_row, column=1).value
            out[(si, sec)] = tv if isinstance(tv, str) else ('' if tv is None else str(tv))
    return out


def compare_layout(s_wb, o_wb, expected, chk):
    """版式比对（合并区/列宽/行高/General/非数据区文字/空对象/数据区逐格），检查结果经 chk 上报。"""
    s_sheets, o_sheets = list(s_wb.worksheets), list(o_wb.worksheets)
    chk(len(s_sheets) == len(o_sheets) == SHEET_COUNT, 'layout:sheets')
    merged_n = width_n = height_n = cell_n = text_n = data_n = 0
    for si in range(SHEET_COUNT):
        s, o = s_sheets[si], o_sheets[si]
        name = s.title
        chk(sorted(str(r) for r in s.merged_cells.ranges) == sorted(str(r) for r in o.merged_cells.ranges),
            f'{name}:merged')
        merged_n += 1
        chk(s.max_row == o.max_row, f'{name}:max_row')
        chk(s.max_column == o.max_column, f'{name}:max_column')
        maxc = max(s.max_column, o.max_column)
        maxr = max(s.max_row, o.max_row)
        for c in range(1, maxc + 1):
            L = get_column_letter(c)
            scd, ocd = s.column_dimensions.get(L), o.column_dimensions.get(L)
            chk(numeq(scd.width if scd else None, ocd.width if ocd else None), f'{name}!{L}:width')
            width_n += 1
        for r in range(1, 54):
            srd, ord_ = s.row_dimensions.get(r), o.row_dimensions.get(r)
            chk(numeq(srd.height if srd else None, ord_.height if ord_ else None), f'{name}!{r}:height')
            height_n += 1
        for r in range(1, maxr + 1):
            for c in range(1, maxc + 1):
                chk(s.cell(r, c).number_format == o.cell(r, c).number_format,
                    f'{name}!{get_column_letter(c)}{r}:number_format')
                cell_n += 1
        for r in NON_DATA_ROWS:
            for c in range(1, maxc + 1):
                chk(s.cell(r, c).value == o.cell(r, c).value,
                    f'{name}!{get_column_letter(c)}{r}:text')
                text_n += 1
        chk(s.freeze_panes == o.freeze_panes, f'{name}:freeze_panes')
        chk(s.auto_filter.ref == o.auto_filter.ref, f'{name}:auto_filter')
        chk(len(s._images) == len(o._images) == 0, f'{name}:images')
        chk(len(s._charts) == len(o._charts) == 0, f'{name}:charts')
        chk(len(s.data_validations.dataValidation) == len(o.data_validations.dataValidation) == 0,
            f'{name}:data_validations')
        chk(len(list(s.conditional_formatting)) == len(list(o.conditional_formatting)) == 0,
            f'{name}:conditional_formatting')
    for si, sec, grp, row, sc, mc, slot in iter_slots():
        o = o_sheets[si]
        seq_exp, model_exp = expected.get((si, sec, grp, row), (None, None))
        chk(norm(o.cell(row=row, column=sc).value) == norm(seq_exp),
            f'{o.title}!{get_column_letter(sc)}{row}:seq')
        chk(norm(o.cell(row=row, column=mc).value) == norm(model_exp),
            f'{o.title}!{get_column_letter(mc)}{row}:model')
        data_n += 2
    return merged_n, width_n, height_n, cell_n, text_n, data_n


def run(args):
    if not os.path.isfile(args.source):
        raise VerifyError('源文件不存在', f'source not found: {args.source}')
    if not os.path.isfile(args.db):
        raise VerifyError('数据库文件不存在', f'db not found: {args.db}')
    src_sha = sha256_file(args.source)
    checks = 0
    mismatch = 0
    first = [None]

    def chk(ok, coord):
        nonlocal checks, mismatch
        checks += 1
        if not ok:
            mismatch += 1
            if first[0] is None:
                first[0] = coord

    # ---- A) DB 只读底层 ----
    conn = sqlite3.connect(args.db)  # 仅执行 SELECT，不修改库
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        total = cur.execute('SELECT COUNT(*) FROM fixture_record').fetchone()[0]
        n_import = cur.execute("SELECT COUNT(*) FROM fixture_record WHERE source='import'").fetchone()[0]
        manual_rows = [dict(r) for r in cur.execute(
            "SELECT uid, seq_text, model, sheet, section, grp, slot, created_at "
            "FROM fixture_record WHERE source<>'import' ORDER BY created_at").fetchall()]
        dist = {r[0]: r[1] for r in
                cur.execute('SELECT seq_kind, COUNT(*) FROM fixture_record GROUP BY seq_kind').fetchall()}
        zero = 0
        kind_bad = []
        for r in cur.execute('SELECT seq_text, seq_kind FROM fixture_record'):
            st, k = r[0], r[1]
            if infer_kind(st) != k:
                kind_bad.append(f'{st}/{k}')
            if k == 'str' and len(st) > 1 and st[0] == '0' and st.isdigit():
                zero += 1
        d_slot = cur.execute('SELECT COUNT(DISTINCT slot) FROM fixture_record').fetchone()[0]
        d_uid = cur.execute('SELECT COUNT(DISTINCT uid) FROM fixture_record').fetchone()[0]
        m = cur.execute("SELECT v FROM schema_meta WHERE k='import_source_sha256'").fetchone()
        meta_sha = m[0] if m else None
        log_n = cur.execute('SELECT COUNT(*) FROM change_log').fetchone()[0]
        n_add = cur.execute("SELECT COUNT(*) FROM change_log WHERE action='add'").fetchone()[0]
        n_del = cur.execute("SELECT COUNT(*) FROM change_log WHERE action='delete'").fetchone()[0]
        change_rows = [dict(r) for r in cur.execute(
            'SELECT id, uid, slot, action, before_json, after_json, at FROM change_log ORDER BY id ASC'
        ).fetchall()]
        db_rows = [dict(r) for r in cur.execute(
            f"SELECT {','.join(DB_COLS)} FROM fixture_record").fetchall()]
        sect_rows = [dict(r) for r in cur.execute(
            'SELECT sheet_idx, section, sheet, title, row_start, row_end, slot_total '
            'FROM fixture_section ORDER BY sheet_idx, section').fetchall()]
    finally:
        conn.close()
    baseline, divergence = import_baseline(db_rows, change_rows)
    db_info = {
        'total': total, 'import_records': n_import, 'manual_added': len(manual_rows),
        'manual': manual_rows[:10],
        'dist': dist, 'zero': zero, 'distinct_slot': d_slot, 'distinct_uid': d_uid,
        'sha256_ok': meta_sha == src_sha, 'change_log': log_n, 'log_add': n_add, 'log_delete': n_del,
        'sections': len(sect_rows),
        # 导入后被合法编辑、与源表存在预期差异的 slot（如实上报，不隐藏）
        'diverged_slots': len(divergence), 'divergence': divergence[:10],
    }
    # 总数 = 导入基线 + 日志里 add 与 delete 的净增（新增/删除记录都会留痕）
    chk(total == EXPECTED_TOTAL + (n_add - n_del), 'db:total')
    chk(n_import + len(manual_rows) == total, 'db:source_split')
    chk(dist.get('int', 0) + dist.get('str', 0) == total, 'db:dist_sum')
    chk(len(kind_bad) == 0, f'db:kind_rule:{kind_bad[:3]}')
    chk(zero >= EXPECTED_ZERO, 'db:zero_floor')
    chk(d_slot == total == d_uid, 'db:unique')
    chk(meta_sha == src_sha, 'db:sha256')

    # ---- B) 重新只读解析源 xlsx 与「导入时基线」逐格比对 ----
    # 注意：库中允许存在导入后的合法编辑，故此处比较基准是 import_baseline()
    # 还原的原始状态；导出版式（C 段）仍以 DB 当前值为准。
    wb = openpyxl.load_workbook(args.source, data_only=True)
    src_records, sheets = parse_source(wb)
    chk(len(sheets) == SHEET_COUNT, 'src:sheets')
    chk(len(src_records) == EXPECTED_TOTAL, 'src:count')
    n_int = sum(1 for s in src_records if s['seq_kind'] == 'int')
    n_str = sum(1 for s in src_records if s['seq_kind'] == 'str')
    chk((n_int, n_str) == (EXPECTED_INT, EXPECTED_STR), 'src:dist')
    # 只与「导入来源」的记录比对：用户手工新增的记录不来自源表，既不算缺失也不算多余
    db_import = {slot: r for slot, r in baseline.items() if r.get('source', 'import') == 'import'}
    missing = []
    for s in src_records:
        d = db_import.get(s['slot'])
        if d is None:
            missing.append(f"{s['sheet']}!{s['slot']}")   # 用户主动删除过该导入记录，如实上报，不算失败
            continue
        chk(all(d[k] == s[k] for k in CMP_FIELDS), f'{s["sheet"]}!{s["slot"]}:compare')
    src_slots = {s['slot'] for s in src_records}
    extra = [slot for slot in db_import if slot not in src_slots]
    chk(len(extra) == 0, f'db:extra:{extra[:3]}')
    chk(len(db_import) + len(missing) == len(src_records), 'db:import_cover')
    db_info['deleted_after_import'] = missing[:10]
    db_info['deleted_after_import_n'] = len(missing)

    # ---- B2) 版式清单：30 条且标题与源表标题行一致（空架分节也必须存在）----
    exp_sec = expected_sections(wb)
    got_sec = {(r['sheet_idx'], r['section']): r for r in sect_rows}
    chk(len(sect_rows) == len(exp_sec), f'db:sections:{len(sect_rows)}/{len(exp_sec)}')
    for key, title in exp_sec.items():
        row = got_sec.get(key)
        chk(row is not None, f'db:section_missing:{key}')
        if row is not None:
            chk(row['title'] == title, f'db:section_title:{key}')
            chk(row['sheet'] == wb.worksheets[key[0]].title, f'db:section_sheet:{key}')

    # ---- C) 导出版式比对（数据区取库当前值）----
    layout = {'skipped': True}
    if args.export and not args.skip_export:
        if not os.path.isfile(args.export):
            chk(False, 'layout:export_missing')
            layout = {'skipped': False, 'error': '导出文件不存在'}
        else:
            exp = expected_from_db(db_rows)
            s_wb = openpyxl.load_workbook(args.source, data_only=False)
            o_wb = openpyxl.load_workbook(args.export, data_only=False)
            merged_n, width_n, height_n, cell_n, text_n, data_n = compare_layout(s_wb, o_wb, exp, chk)
            layout = {'skipped': False, 'merged': merged_n, 'colwidth': width_n,
                      'rowheight': height_n, 'cells': cell_n, 'text': text_n, 'data': data_n}

    # ---- D) 二维码解码 ----
    qr = {'skipped': True}
    if args.qr and not args.skip_qr:
        if not args.expect:
            chk(False, 'qr:missing_expect')
            qr = {'skipped': False, 'error': '缺少 --expect'}
        elif not os.path.isfile(args.qr):
            chk(False, 'qr:missing_file')
            qr = {'skipped': False, 'error': '二维码文件不存在'}
        else:
            try:
                import zxingcpp
                im = Image.open(args.qr).convert('RGB')
                res = zxingcpp.read_barcode(im)
                decoded = res.text if res is not None else None
                ok = decoded == args.expect
                chk(ok, f'qr:decode:got={decoded!r}')
                qr = {'skipped': False, 'decoded': decoded, 'match': ok, 'expect': args.expect}
            except Exception as e:
                chk(False, f'qr:exception:{e}')
                qr = {'skipped': False, 'error': str(e)}

    if mismatch:
        raise VerifyError('验证未通过', f'first mismatch: {first[0]}', mismatch)
    return {'success': True, 'checks': checks, 'mismatch': 0,
            'db': db_info, 'layout': layout, 'qr': qr}


def build_parser():
    p = argparse.ArgumentParser(description='夹具查询独立四角度验证')
    p.add_argument('--source', required=True, help='源 xlsx（只读）')
    p.add_argument('--db', required=True, help='fixture.db（只读）')
    p.add_argument('--export', default='', help='待比对导出 xlsx（可选）')
    p.add_argument('--qr', default='', help='待解码二维码 png（可选）')
    p.add_argument('--expect', default='', help='二维码期望文本（可选）')
    p.add_argument('--skip-export', action='store_true', help='跳过 C')
    p.add_argument('--skip-qr', action='store_true', help='跳过 D')
    return p


def main():
    args = build_parser().parse_args()
    sink = io.StringIO()
    try:
        with contextlib.redirect_stdout(sink):
            result = run(args)
    except VerifyError as e:
        result = {'success': False, 'error': e.cn,
                  'detail': e.en or traceback.format_exc(), 'mismatch': e.mismatch}
    except Exception:
        result = {'success': False, 'error': '验证失败，请稍后重试。',
                  'detail': traceback.format_exc(), 'mismatch': 0}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
