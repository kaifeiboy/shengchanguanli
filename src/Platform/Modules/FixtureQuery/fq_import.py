#!/usr/bin/env python3
# fq_import.py：一次性初始化导入器。只读解析源 xlsx，校验通过后写入 <db>.tmp 并原子就位 fixture.db；支持幂等跳过与 --force 重灌。

import argparse
import contextlib
import datetime
import hashlib
import io
import json
import os
import shutil
import sqlite3
import sys
import traceback

import openpyxl
from openpyxl.utils import get_column_letter

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

# ---- 源表结构常量（只读事实；所有文本一律不 trim）----
SECTIONS = {1: (7, 19, 4), 2: (24, 36, 21), 3: (41, 53, 38)}  # sec: (起始行, 结束行, 分节标题行)
SEQ_COLS = (1, 4, 7, 10)          # grp 1..4 -> 序号列；型号列 = 序号列 + 1
HEADER_ROWS = (23, 40)            # 重复表头行，硬跳过
REPEAT_HEADER_TEXT = '序号'
SHEET_COUNT = 10
EXPECTED_TOTAL = 788
EXPECTED_INT = 694
EXPECTED_STR = 94
EXPECTED_ZERO = 94

SCHEMA_STATEMENTS = [
    "CREATE TABLE IF NOT EXISTS schema_meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS fixture_record (
      uid TEXT PRIMARY KEY,
      seq_text TEXT NOT NULL,
      seq_kind TEXT NOT NULL,
      seq_sort INTEGER NOT NULL,
      model TEXT NOT NULL DEFAULT '',
      sheet TEXT NOT NULL,
      sheet_idx INTEGER NOT NULL,
      section INTEGER NOT NULL,
      section_title TEXT NOT NULL DEFAULT '',
      grp INTEGER NOT NULL,
      src_row INTEGER NOT NULL,
      seq_col INTEGER NOT NULL,
      model_col INTEGER NOT NULL,
      slot TEXT NOT NULL UNIQUE,
      rev INTEGER NOT NULL DEFAULT 1,
      source TEXT NOT NULL DEFAULT 'import',
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_fq_slot ON fixture_record(slot)",
    "CREATE INDEX IF NOT EXISTS ix_fq_order ON fixture_record(sheet_idx, section, grp, src_row)",
    "CREATE INDEX IF NOT EXISTS ix_fq_seq_text ON fixture_record(seq_text)",
    "CREATE INDEX IF NOT EXISTS ix_fq_seq_sort ON fixture_record(seq_sort)",
    "CREATE INDEX IF NOT EXISTS ix_fq_model ON fixture_record(model)",
    "CREATE INDEX IF NOT EXISTS ix_fq_section ON fixture_record(sheet_idx, section)",
    # 版式清单：每个工作表 × 每个架子分节一条，与「该段是否有记录」无关。
    # 有了它，源表里「有架子标题但整段没数据」的分节（如打标夹具 2 号架）才能在新增时被选取。
    """CREATE TABLE IF NOT EXISTS fixture_section (
      sheet_idx INTEGER NOT NULL, section INTEGER NOT NULL,
      sheet TEXT NOT NULL, title TEXT NOT NULL DEFAULT '',
      row_start INTEGER NOT NULL, row_end INTEGER NOT NULL, slot_total INTEGER NOT NULL,
      PRIMARY KEY (sheet_idx, section)
    )""",
    # 导出模板：把源表版式做成库内 BLOB（不是磁盘上的 .xlsx），导出时只读库、不再碰源文件。
    # 源表常被系统强制加密或被办公软件独占，落盘读源不可靠；本表让导出完全自给自足。
    """CREATE TABLE IF NOT EXISTS fixture_layout (
      k TEXT PRIMARY KEY, v BLOB NOT NULL, updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS change_log (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      uid TEXT NOT NULL, slot TEXT NOT NULL, action TEXT NOT NULL,
      before_json TEXT NOT NULL DEFAULT '', after_json TEXT NOT NULL DEFAULT '',
      at TEXT NOT NULL, via TEXT NOT NULL DEFAULT ''
    )""",
    "CREATE INDEX IF NOT EXISTS ix_fq_log_time ON change_log(at DESC)",
]

INSERT_COLS = (
    'uid', 'seq_text', 'seq_kind', 'seq_sort', 'model', 'sheet', 'sheet_idx',
    'section', 'section_title', 'grp', 'src_row', 'seq_col', 'model_col',
    'slot', 'rev', 'source', 'created_at', 'updated_at',
)

SECTION_COLS = ('sheet_idx', 'section', 'sheet', 'title', 'row_start', 'row_end', 'slot_total')
EXPECTED_SECTIONS = SHEET_COUNT * len(SECTIONS)   # 10 表 × 3 段 = 30
TEMPLATE_KEY = 'xlsx_template'                    # fixture_layout 里的导出模板主键


class ValidationError(Exception):
    def __init__(self, cn, en=''):
        super().__init__(cn)
        self.cn = cn
        self.en = en


def read_template_blob(path):
    """把源表整文件读成字节，作为库内导出模板（只在导入/补录时读一次，导出不再读源表）。"""
    with open(path, 'rb') as f:
        blob = f.read()
    if not blob:
        raise ValidationError('源文件为空，无法生成导出模板', 'empty source')
    if blob[:8] == bytes([0x00, 0x00, 0x5B, 0x00, 0xE5, 0x8B, 0x87, 0x65]):
        raise ValidationError('源台账文件已被加密，无法生成导出模板，请联系管理员处理', 'encrypted source header')
    # 用 openpyxl 再校验一次：能打开且工作表数正确，才算可用模板
    try:
        wb = openpyxl.load_workbook(io.BytesIO(blob), data_only=False)
    except Exception as e:
        raise ValidationError('源台账文件无法作为导出模板使用', str(e))
    try:
        if len(wb.worksheets) != SHEET_COUNT:
            raise ValidationError('导出模板工作表数量校验失败',
                                  f'expected {SHEET_COUNT}, got {len(wb.worksheets)}')
    finally:
        wb.close()
    return blob


def build_sections(wb):
    """按版式抽取全部分节清单（与是否有数据无关）：每 sheet × 每段一条，标题取该段标题行 A 列。"""
    sections = []
    for si, ws in enumerate(wb.worksheets):
        for sec, (r0, r1, title_row) in SECTIONS.items():
            tv = ws.cell(row=title_row, column=1).value
            title = tv if isinstance(tv, str) else ('' if tv is None else str(tv))
            rows = [r for r in range(r0, r1 + 1) if r not in HEADER_ROWS]
            sections.append({
                'sheet_idx': si, 'section': sec, 'sheet': ws.title, 'title': title,
                'row_start': r0, 'row_end': r1, 'slot_total': len(rows) * len(SEQ_COLS),
            })
    return sections


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def slot_of(si, sec, grp, row):
    return f"s{si:02d}_c{sec}_g{grp}_r{row:02d}"


def uid_of(si, sec, grp, row, slot, seq_text, model):
    digest = hashlib.sha1((slot + seq_text + model).encode('utf-8')).hexdigest()[:8]
    return f"fq-{si:02d}-{sec}-{grp}-{row:02d}-{digest}"


def iter_slots():
    """产出全部 1560 个数据槽位 (si, sec, grp, row, seq_col, model_col, slot)。"""
    for si in range(SHEET_COUNT):
        for sec, (r0, r1, _) in SECTIONS.items():
            for row in range(r0, r1 + 1):
                if row in HEADER_ROWS:
                    continue
                for grp in range(1, 5):
                    sc = SEQ_COLS[grp - 1]
                    yield (si, sec, grp, row, sc, sc + 1, slot_of(si, sec, grp, row))


def is_zero_leading(rec):
    st = rec['seq_text']
    return rec['seq_kind'] == 'str' and len(st) > 1 and st[0] == '0' and st.isdigit()


def parse_source(wb):
    """按 workbook 顺序逐段/逐组/逐行抽取；跳过重复表头行与空位；型号/标题一律不 trim。"""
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
                    slot = slot_of(si, sec, grp, row)
                    records.append({
                        'uid': uid_of(si, sec, grp, row, slot, seq_text, model),
                        'seq_text': seq_text, 'seq_kind': seq_kind, 'seq_sort': seq_sort,
                        'model': model, 'sheet': sheet, 'sheet_idx': si,
                        'section': sec, 'section_title': section_title, 'grp': grp,
                        'src_row': row, 'seq_col': sc, 'model_col': mc,
                        'slot': slot, 'rev': 1, 'source': 'import',
                    })
    return records, [ws.title for ws in sheets]


def verify_against_source(records, wb):
    """逐格回读源表，确认类型/前导零/型号空格/空型号以及空位，返回首个差异坐标或 None。"""
    rec_by_slot = {r['slot']: r for r in records}
    sheets = list(wb.worksheets)
    for si, sec, grp, row, sc, mc, slot in iter_slots():
        ws = sheets[si]
        sv = ws.cell(row=row, column=sc).value
        mv = ws.cell(row=row, column=mc).value
        coord = f'{ws.title}!{get_column_letter(sc)}{row}'
        header = isinstance(sv, str) and sv.strip() == REPEAT_HEADER_TEXT
        empty = sv is None or sv == ''
        rec = rec_by_slot.get(slot)
        if header or empty:
            if rec is not None:
                return f'{coord}: 源为表头/空位，却存在记录'
            continue
        if rec is None:
            return f'{coord}: 源有值，却缺少记录'
        exp_kind = 'int' if (isinstance(sv, int) and not isinstance(sv, bool)) else 'str'
        exp_model = '' if mv is None else (mv if isinstance(mv, str) else str(mv))
        if rec['seq_kind'] != exp_kind or rec['seq_text'] != str(sv) or rec['model'] != exp_model:
            return f'{coord}: 类型/前导零/型号空格/空型号回读不一致'
    return None


def validate(records, sheets, wb, sections):
    if len(sheets) != SHEET_COUNT:
        raise ValidationError('工作表数量校验失败', f'expected {SHEET_COUNT} sheets, got {len(sheets)}')
    if len(sections) != EXPECTED_SECTIONS:
        raise ValidationError('版式清单分节数量校验失败',
                              f'expected {EXPECTED_SECTIONS}, got {len(sections)}')
    if len({(s['sheet_idx'], s['section']) for s in sections}) != len(sections):
        raise ValidationError('版式清单存在重复分节', 'duplicate (sheet_idx, section)')
    if len(records) != EXPECTED_TOTAL:
        raise ValidationError('记录数量校验失败', f'expected {EXPECTED_TOTAL}, got {len(records)}')
    n_int = sum(1 for r in records if r['seq_kind'] == 'int')
    n_str = sum(1 for r in records if r['seq_kind'] == 'str')
    n_zero = sum(1 for r in records if is_zero_leading(r))
    if (n_int, n_str, n_zero) != (EXPECTED_INT, EXPECTED_STR, EXPECTED_ZERO):
        raise ValidationError('序号类型分布校验失败', f'int={n_int} str={n_str} zero={n_zero}')
    if len({r['slot'] for r in records}) != len(records):
        raise ValidationError('槽位或唯一标识重复', 'duplicate slot')
    if len({r['uid'] for r in records}) != len(records):
        raise ValidationError('槽位或唯一标识重复', 'duplicate uid')
    diff = verify_against_source(records, wb)
    if diff:
        raise ValidationError('与源表逐格回读比对失败', diff)


def idempotent_skip(db, src_sha, force):
    if force or not os.path.isfile(db):
        return False
    try:
        conn = sqlite3.connect(db)
        try:
            cur = conn.cursor()
            cur.execute("SELECT v FROM schema_meta WHERE k='import_source_sha256'")
            a = cur.fetchone()
            cur.execute("SELECT v FROM schema_meta WHERE k='import_total'")
            b = cur.fetchone()
        finally:
            conn.close()
        sha = a[0] if a else None
        tot = int(b[0]) if b and str(b[0]).isdigit() else 0
        return sha == src_sha and tot > 0
    except Exception:
        return False


def write_db(tmp_db, records, sections, template_blob, meta, now):
    conn = sqlite3.connect(tmp_db)
    try:
        cur = conn.cursor()
        cur.execute('PRAGMA journal_mode=WAL')
        cur.execute('PRAGMA synchronous=NORMAL')
        cur.execute('PRAGMA busy_timeout=5000')
        cur.execute('PRAGMA foreign_keys=ON')
        for stmt in SCHEMA_STATEMENTS:
            cur.execute(stmt)
        placeholders = ','.join('?' for _ in INSERT_COLS)
        sql = f"INSERT INTO fixture_record ({','.join(INSERT_COLS)}) VALUES ({placeholders})"
        rows = []
        for r in records:
            vals = dict(r)
            vals['created_at'] = now
            vals['updated_at'] = now
            rows.append(tuple(vals[c] for c in INSERT_COLS))
        cur.executemany(sql, rows)
        sec_ph = ','.join('?' for _ in SECTION_COLS)
        cur.executemany(
            f"INSERT INTO fixture_section ({','.join(SECTION_COLS)}) VALUES ({sec_ph})",
            [tuple(s[c] for c in SECTION_COLS) for s in sections])
        cur.execute('INSERT INTO fixture_layout(k, v, updated_at) VALUES(?, ?, ?)',
                    (TEMPLATE_KEY, sqlite3.Binary(template_blob), now))
        cur.executemany('INSERT INTO schema_meta(k, v) VALUES(?, ?)', list(meta.items()))
        conn.commit()
        cur.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    finally:
        conn.close()


def write_layout_only(db, sections, template_blob):
    """只补/刷新版式清单与库内导出模板，绝不触碰 fixture_record 与既有记录。"""
    conn = sqlite3.connect(db)
    try:
        cur = conn.cursor()
        cur.execute('PRAGMA busy_timeout=5000')
        for stmt in SCHEMA_STATEMENTS:
            cur.execute(stmt)
        before = cur.execute('SELECT COUNT(*) FROM fixture_record').fetchone()[0]
        cur.execute('DELETE FROM fixture_section')
        sec_ph = ','.join('?' for _ in SECTION_COLS)
        cur.executemany(
            f"INSERT INTO fixture_section ({','.join(SECTION_COLS)}) VALUES ({sec_ph})",
            [tuple(s[c] for c in SECTION_COLS) for s in sections])
        cur.execute('DELETE FROM fixture_layout WHERE k=?', (TEMPLATE_KEY,))
        cur.execute('INSERT INTO fixture_layout(k, v, updated_at) VALUES(?, ?, ?)',
                    (TEMPLATE_KEY, sqlite3.Binary(template_blob),
                     datetime.datetime.now().isoformat(timespec='seconds')))
        conn.commit()
        after = cur.execute('SELECT COUNT(*) FROM fixture_record').fetchone()[0]
        tmpl = cur.execute('SELECT LENGTH(v) FROM fixture_layout WHERE k=?', (TEMPLATE_KEY,)).fetchone()
        empty = [f"{s['sheet']}/{s['section']}" for s in sections
                 if cur.execute('SELECT COUNT(*) FROM fixture_record WHERE sheet_idx=? AND section=?',
                                (s['sheet_idx'], s['section'])).fetchone()[0] == 0]
    finally:
        conn.close()
    if before != after:
        raise ValidationError('补录版式清单时记录数发生变化，已中止', f'before={before} after={after}')
    return {'sections': len(sections), 'records': after, 'emptySections': empty,
            'templateBytes': (tmpl[0] if tmpl else 0)}


def ensure_layout(db, sections, template_blob):
    """已导入的库若缺版式清单或库内模板，就地补上（只补这两样，绝不动记录）。返回是否补过。"""
    conn = sqlite3.connect(db)
    try:
        cur = conn.cursor()
        cur.execute('PRAGMA busy_timeout=5000')
        for stmt in SCHEMA_STATEMENTS:
            cur.execute(stmt)
        n_tmpl = cur.execute('SELECT COUNT(*) FROM fixture_layout WHERE k=?', (TEMPLATE_KEY,)).fetchone()[0]
        n_sec = cur.execute('SELECT COUNT(*) FROM fixture_section').fetchone()[0]
    finally:
        conn.close()
    if n_tmpl and n_sec == len(sections):
        return False
    write_layout_only(db, sections, template_blob)
    return True


def run(args):
    source, db = args.source, args.db
    if not os.path.isfile(source):
        raise ValidationError('源文件不存在', f'source not found: {source}')
    # 源表永远只读打开，绝不 save 回源路径
    wb = openpyxl.load_workbook(source, data_only=True)
    if args.layout_only:
        if not os.path.isfile(db):
            raise ValidationError('数据库文件不存在，无法只补录版式清单', f'db not found: {db}')
        sections = build_sections(wb)
        if len(sections) != EXPECTED_SECTIONS:
            raise ValidationError('版式清单分节数量校验失败',
                                  f'expected {EXPECTED_SECTIONS}, got {len(sections)}')
        wb.close()
        return {'success': True, 'layoutOnly': True, 'db': db,
                **write_layout_only(db, sections, read_template_blob(source))}
    src_sha = sha256_file(source)
    if idempotent_skip(db, src_sha, args.force):
        sections = build_sections(wb)
        wb.close()
        patched = ensure_layout(db, sections, read_template_blob(source))
        return {'success': True, 'total': EXPECTED_TOTAL,
                'dist': {'int': EXPECTED_INT, 'str': EXPECTED_STR, 'zero': EXPECTED_ZERO},
                'sheets': [], 'db': db, 'skipped': True, 'layoutPatched': patched}
    records, sheets = parse_source(wb)
    sections = build_sections(wb)
    validate(records, sheets, wb, sections)
    template_blob = read_template_blob(source)
    wb.close()
    if args.force and os.path.isfile(db):
        shutil.copyfile(db, db + '.bak')
    now = datetime.datetime.now().isoformat(timespec='seconds')
    tmp_db = db + '.tmp'
    for p in (tmp_db, tmp_db + '-wal', tmp_db + '-shm'):
        try:
            os.remove(p)
        except FileNotFoundError:
            pass
    meta = {
        'schema_version': '1',
        'import_source_sha256': src_sha,
        'import_source_path': str(source),
        'imported_at': now,
        'import_total': str(EXPECTED_TOTAL),
        'import_int': str(EXPECTED_INT),
        'import_str_zl': str(EXPECTED_ZERO),
    }
    write_db(tmp_db, records, sections, template_blob, meta, now)
    # 清理目标库可能残留的 WAL 边车文件，避免旧 WAL 污染新就位的库
    for p in (db + '-wal', db + '-shm'):
        try:
            os.remove(p)
        except FileNotFoundError:
            pass
    os.replace(tmp_db, db)
    return {'success': True, 'total': len(records),
            'dist': {'int': EXPECTED_INT, 'str': EXPECTED_STR, 'zero': EXPECTED_ZERO},
            'sections': len(sections), 'sheets': sheets, 'db': db, 'skipped': False}


def build_parser():
    p = argparse.ArgumentParser(description='夹具查询一次性初始化导入器')
    p.add_argument('--source', required=True, help='源 xlsx（只读）')
    p.add_argument('--db', required=True, help='目标 fixture.db')
    p.add_argument('--force', action='store_true', help='强制重灌（先备份为 <db>.bak）')
    p.add_argument('--layout-only', dest='layout_only', action='store_true',
                   help='只补/刷新版式清单（fixture_section），绝不动 fixture_record')
    return p


def main():
    args = build_parser().parse_args()
    sink = io.StringIO()
    try:
        with contextlib.redirect_stdout(sink):
            result = run(args)
    except ValidationError as e:
        result = {'success': False, 'error': e.cn, 'detail': e.en or traceback.format_exc()}
    except Exception:
        result = {'success': False, 'error': '导入失败，请稍后重试。', 'detail': traceback.format_exc()}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
