#!/usr/bin/env python3
# fq_export.py：版式回填导出器。以源 xlsx 为只读模板，先清空全部数据位再按 payload 回填，仅写到调用方给定的 out 路径；可选 --verify 版式比对。

import argparse
import contextlib
import io
import json
import os
import re
import sys
import traceback

import openpyxl
from openpyxl.utils import get_column_letter

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

# ---- 源表结构常量（与 fq_import.py 保持一致）----
SECTIONS = {1: (7, 19), 2: (24, 36), 3: (41, 53)}  # sec: (起始行, 结束行)
SEQ_COLS = (1, 4, 7, 10)          # grp 1..4 -> 序号列；型号列 = 序号列 + 1
HEADER_ROWS = (23, 40)            # 重复表头行，绝不清空/回填
SHEET_COUNT = 10
NON_DATA_ROWS = (1, 4, 5, 6, 20, 21, 22, 23, 37, 38, 39, 40)
ENCRYPTED_MAGIC = bytes([0x00, 0x00, 0x5B, 0x00, 0xE5, 0x8B, 0x87, 0x65])


class ExportError(Exception):
    def __init__(self, cn, en=''):
        super().__init__(cn)
        self.cn = cn
        self.en = en


def slot_of(si, sec, grp, row):
    return f"s{si:02d}_c{sec}_g{grp}_r{row:02d}"


def numbered_title(i, title):
    """工作表标签加序号（1 起）：只作用于导出件，库内模板 BLOB 与真实源表均不改。
    已带序号则不重复加（同一模板多次导出幂等）。"""
    t = (title or '').strip()
    if not t:
        return f'{i + 1}'
    if re.match(r'^\d+\s+\S', t):
        return t
    return f'{i + 1} {t}'


def iter_slots():
    """产出全部 1560 个数据槽位 (si, sec, grp, row, seq_col, model_col, slot)。"""
    for si in range(SHEET_COUNT):
        for sec, (r0, r1) in SECTIONS.items():
            for row in range(r0, r1 + 1):
                if row in HEADER_ROWS:
                    continue
                for grp in range(1, 5):
                    sc = SEQ_COLS[grp - 1]
                    yield (si, sec, grp, row, sc, sc + 1, slot_of(si, sec, grp, row))


def norm(v):
    """空值归一化：None 与 '' 等价（openpyxl 保存空串后读回为 None）。"""
    return None if v is None or v == '' else v


def numeq(a, b):
    if a is None or b is None:
        return a is None and b is None
    try:
        return abs(float(a) - float(b)) <= 1e-6
    except (TypeError, ValueError):
        return a == b


def build_expected(records):
    """校验记录定位/槽位唯一性，返回 (key -> (seq_value, model_value))。"""
    expected = {}
    seen = set()
    for rec in records:
        for k in ('sheet_idx', 'section', 'grp', 'src_row', 'seq_text', 'seq_kind', 'model'):
            if k not in rec:
                raise ExportError('记录字段缺失', f'missing field: {k}')
        si, sec, grp, row = rec['sheet_idx'], rec['section'], rec['grp'], rec['src_row']
        if not isinstance(si, int) or not (0 <= si < SHEET_COUNT):
            raise ExportError('记录定位越界', f'sheet_idx={si}')
        if sec not in SECTIONS or grp not in (1, 2, 3, 4) or not isinstance(row, int):
            raise ExportError('记录定位越界', f'section={sec} grp={grp} row={row}')
        r0, r1 = SECTIONS[sec]
        if not (r0 <= row <= r1) or row in HEADER_ROWS:
            raise ExportError('记录定位越界', f'src_row={row} out of section {sec}')
        slot = slot_of(si, sec, grp, row)
        if slot in seen:
            raise ExportError('记录槽位重复', f'duplicate slot {slot}')
        seen.add(slot)
        kind, seq_text, model = rec['seq_kind'], rec['seq_text'], rec['model']
        if kind == 'int':
            seq_val = int(seq_text)
        elif kind == 'str':
            seq_val = seq_text            # 原字符串，保前导零（General 下显示 0001）
        else:
            raise ExportError('序号类型非法', f'seq_kind={kind}')
        expected[(si, sec, grp, row)] = (seq_val, model)  # model 原样，不 trim
    return expected


def verify_export(source, out, expected):
    """同进程只读比对 source 与 out 的版式，及数据区逐格是否符合 payload。返回 (checks, mismatch, first_coord)。"""
    src_wb = openpyxl.load_workbook(source, data_only=False)
    out_wb = openpyxl.load_workbook(out, data_only=False)
    s_sheets = list(src_wb.worksheets)
    o_sheets = list(out_wb.worksheets)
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

    for si in range(SHEET_COUNT):
        s, o = s_sheets[si], o_sheets[si]
        name = s.title
        # 合并区集合
        chk(sorted(str(r) for r in s.merged_cells.ranges) == sorted(str(r) for r in o.merged_cells.ranges),
            f'{name}:merged')
        chk(s.max_row == o.max_row, f'{name}:max_row')
        chk(s.max_column == o.max_column, f'{name}:max_column')
        maxc = max(s.max_column, o.max_column)
        maxr = max(s.max_row, o.max_row)
        # 列宽 A..K（遥控器含 L..R）
        for c in range(1, maxc + 1):
            L = get_column_letter(c)
            scd, ocd = s.column_dimensions.get(L), o.column_dimensions.get(L)
            chk(numeq(scd.width if scd else None, ocd.width if ocd else None), f'{name}!{L}:width')
        # 行高 1..53
        for r in range(1, 54):
            srd, ord_ = s.row_dimensions.get(r), o.row_dimensions.get(r)
            chk(numeq(srd.height if srd else None, ord_.height if ord_ else None), f'{name}!{r}:height')
        # 全格 number_format
        for r in range(1, maxr + 1):
            for c in range(1, maxc + 1):
                chk(s.cell(r, c).number_format == o.cell(r, c).number_format,
                    f'{name}!{get_column_letter(c)}{r}:number_format')
        # 非数据区文字
        for r in NON_DATA_ROWS:
            for c in range(1, maxc + 1):
                chk(s.cell(r, c).value == o.cell(r, c).value,
                    f'{name}!{get_column_letter(c)}{r}:text')
        # 版式对象须为空
        chk(s.freeze_panes == o.freeze_panes, f'{name}:freeze_panes')
        chk(s.auto_filter.ref == o.auto_filter.ref, f'{name}:auto_filter')
        chk(len(s._images) == len(o._images) == 0, f'{name}:images')
        chk(len(s._charts) == len(o._charts) == 0, f'{name}:charts')
        chk(len(s.data_validations.dataValidation) == len(o.data_validations.dataValidation) == 0,
            f'{name}:data_validations')
        chk(len(list(s.conditional_formatting)) == len(list(o.conditional_formatting)) == 0,
            f'{name}:conditional_formatting')
    # 数据区逐格：有记录 = payload 值，无记录 = None
    for si, sec, grp, row, sc, mc, slot in iter_slots():
        o = o_sheets[si]
        seq_exp, model_exp = expected.get((si, sec, grp, row), (None, None))
        chk(norm(o.cell(row=row, column=sc).value) == norm(seq_exp),
            f'{o.title}!{get_column_letter(sc)}{row}:seq')
        chk(norm(o.cell(row=row, column=mc).value) == norm(model_exp),
            f'{o.title}!{get_column_letter(mc)}{row}:model')
    return checks, mismatch, first[0]


def run(args):
    source, data_path, out = args.source, args.data, args.out
    if not os.path.isfile(source):
        raise ExportError('源文件不存在', f'source not found: {source}')
    with open(source, 'rb') as f:
        head = f.read(8)
    if head == ENCRYPTED_MAGIC:
        raise ExportError('该文件已被加密', 'encrypted source header detected')
    try:
        with open(data_path, 'r', encoding='utf-8-sig') as f:
            payload = json.load(f)
        records = payload['records']
    except Exception as e:
        raise ExportError('数据文件解析失败', str(e))
    expected = build_expected(records)
    # 源表仅作只读模板（data_only=False），绝不 save 回源路径
    wb = openpyxl.load_workbook(source, data_only=False)
    sheets = list(wb.worksheets)
    if len(sheets) != SHEET_COUNT:
        raise ExportError('工作表数量校验失败', f'expected {SHEET_COUNT}, got {len(sheets)}')

    # 先清空：10 表 × 3 段 × 4 组 × 13 行 = 1560 个位置的序号列与型号列写 None
    cleared = 0
    for si, sec, grp, row, sc, mc, slot in iter_slots():
        ws = sheets[si]
        ws.cell(row=row, column=sc).value = None
        ws.cell(row=row, column=mc).value = None
        cleared += 1

    # 再回填（禁止 insert/delete/merge、禁止改列宽行高冻结筛选等）
    written = 0
    for (si, sec, grp, row), (seq_val, model) in expected.items():
        sc = SEQ_COLS[grp - 1]
        ws = sheets[si]
        ws.cell(row=row, column=sc).value = seq_val
        ws.cell(row=row, column=sc + 1).value = model  # model 原样，不 trim
        written += 1

    parent = os.path.dirname(os.path.abspath(out))
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    # 工作表标签加序号（1 起，按源表原始次序）：只改导出件的标签文本，
    # 库内模板 BLOB、真实源表文件、DB 里的 sheet 字段都保持原样。
    for i, ws in enumerate(sheets):
        ws.title = numbered_title(i, ws.title)
    wb.save(out)  # 只写调用方给的 out（%TEMP%）路径

    checks, mismatch, first = 0, 0, None
    if args.verify:
        checks, mismatch, first = verify_export(source, out, expected)
        if mismatch:
            raise ExportError('导出版式校验失败', f'first mismatch: {first}; count={mismatch}')
    return {'success': True, 'out': out, 'written': written, 'cleared': cleared,
            'checks': checks, 'mismatch': 0}


def build_parser():
    p = argparse.ArgumentParser(description='夹具查询版式回填导出器')
    p.add_argument('--source', required=True, help='源 xlsx（只读模板）')
    p.add_argument('--data', required=True, help='payload.json（UTF8）')
    p.add_argument('--out', required=True, help='输出 xlsx（调用方给定路径）')
    p.add_argument('--verify', type=int, default=0, help='传 1 启用版式比对')
    return p


def main():
    args = build_parser().parse_args()
    sink = io.StringIO()
    try:
        with contextlib.redirect_stdout(sink):
            result = run(args)
    except ExportError as e:
        result = {'success': False, 'error': e.cn, 'detail': e.en or traceback.format_exc()}
    except Exception:
        result = {'success': False, 'error': '导出失败，请稍后重试。', 'detail': traceback.format_exc()}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
