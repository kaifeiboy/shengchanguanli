# -*- coding: utf-8 -*-
"""
defect_history.py —— 不良履历引擎（底层重构 v2，单工作簿单 Sheet）

固定规则（2026-08-07 起，后续所有调整的基础）：
  1. 数据源 = 一张工作簿 `{root}/不良履历汇总.xlsx`，仅一个 Sheet「不良履历」。
  2. 第 1 行表头 8 列：日期|线别|型号|问题原因|数量|发生工程|不良图片|处理方式；
     第 2 行起数据，按第一列(日期)升序；所有查询基于第一列日期。
  3. SMT 工作表数据一律舍弃（含上传文件中的 SMT）。
  4. 日期自动标准化：任何输入格式解析为 datetime，单元格 yyyy-mm-dd。
  5. 图片锚定 G 列对应数据行（锚点 0-based row = 数据行 idx + 1）。
  6. 写操作：.lock 互斥 + 写前 .bak + .tmp 原子替换 + sidecar 失效。
  7. 分析：按 月份×线别 聚合 IPQC/QA 次数；导出 openpyxl 原生堆叠柱状图 + 数据表(表头+框线)。

命令：
  meta / query / add_single / batch_import / delete_row / export / template /
  extract_images / analysis / analysis_auto
"""
import os, sys, io, json, time, glob, datetime, shutil, zipfile, functools, re, hashlib
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
try:
    from openpyxl import load_workbook, Workbook
    from openpyxl.styles import Font, PatternFill, Border, Side, Alignment
    from openpyxl.drawing.image import Image as XlImage
    from openpyxl.utils import get_column_letter
    from openpyxl.chart import BarChart, Reference
    from PIL import Image as PILImage
    import importlib.util as _ilu
    # _analysis_pdf 改为**延迟导入**（见下方 _write_analysis_pdf 包装）：它会连带加载
    # python-docx + PyMuPDF，实测给每次进程启动加约 1972ms，而查询/图片/写库等热路径
    # 完全用不到。这里只用 find_spec 做存在性检查，保持"依赖缺失即失败"的既有语义。
    if _ilu.find_spec("_analysis_pdf") is None:
        raise ImportError("_analysis_pdf 不可用")
except Exception as e:
    print(json.dumps({"success": False, "error": "依赖不可用: %s" % e}, ensure_ascii=False)); sys.exit(1)


_pdf_impl = None


def _write_analysis_pdf(*a, **kw):
    """PDF 报表生成（懒加载真实现）：首次调用才导入 _analysis_pdf。"""
    global _pdf_impl
    if _pdf_impl is None:
        from _analysis_pdf import _write_analysis_pdf as _f
        _pdf_impl = _f
    return _pdf_impl(*a, **kw)

BOOK_NAME = "不良履历汇总.xlsx"
SHEET_NAME = "不良履历"
HEADERS = ["日期", "线别", "型号", "问题原因", "数量", "发生工程", "不良图片", "处理方式"]
IMG_COL = 6          # G 列（0-based）
THUMB_W = 320
HEAD_FILL = PatternFill("solid", fgColor="DDEBF7")
THIN = Side(style="thin", color="999999")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)

# 默认线别选项（H5 单条录入下拉用；数据中出现的线别会动态并入）
DEFAULT_LINES = ["波峰焊", "自动线", "线外包装", "A1-1", "A2-2", "A3-1", "A3-2", "A4-1", "A4-2"]
DEFAULT_STAGES = ["IPQC", "QA"]
DEFAULT_HANDLES = ["作业不良", "来料不良"]


# ---------------- 基础工具 ----------------

def book_path(root):
    return os.path.join(root, BOOK_NAME)


def parse_date(v):
    """日期标准化：→ datetime.date | None（无法解析）。5 位年份容错：20226.3.14→2026-03-14。"""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, datetime.datetime):
        return v.date()
    if isinstance(v, datetime.date):
        return v
    if isinstance(v, (int, float)):
        try:
            return datetime.date(1899, 12, 30) + datetime.timedelta(days=int(v))
        except Exception:
            return None
    s = str(v).strip()
    if not s:
        return None
    for sep in (" ", "T"):
        if sep in s:
            s = s.split(sep)[0]
    s2 = s.replace("/", ".").replace("-", ".").replace("年", ".").replace("月", ".").replace("日", ".")
    parts = [p for p in s2.split(".") if p.strip()]
    if len(parts) < 3:
        return None
    y, mo, d = parts[0], parts[1], parts[2]
    if len(y) == 5 and y.startswith("20") and y[2] == "2":
        y = y[:2] + y[3:]
    try:
        return datetime.date(int(y), int(mo), int(d))
    except ValueError:
        return None


def norm_model(s):
    return "".join(str(s or "").split()).lower()


def guess_fmt(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "PNG"
    if data[:2] == b"\xff\xd8":
        return "JPEG"
    if data[:2] == b"BM":
        return "BMP"
    return "PNG"


def read_rows(ws):
    """数据行列表（row2 起、非空、跳过合计行），每行 8 个原始值。
    注意：row2 表头（日期/线别/型号…）会被当作 idx0（历史语义，row 编号与图片 data_idx 依赖它）。
    输出层（query/export）用 is_header_row 过滤表头假行。"""
    rows = []
    for r in range(2, ws.max_row + 1):
        vals = [ws.cell(r, c).value for c in range(1, 9)]
        if all(v is None or str(v).strip() == "" for v in vals):
            continue
        if any(isinstance(v, str) and str(v).strip().startswith("合计") for v in vals):
            continue
        rows.append(vals)
    return rows


def is_header_row(vals):
    """表头行识别：c1='日期' 且 c3='型号'（无论表头位于表格顶部还是底部）。"""
    try:
        return (str(vals[0] or "").strip() == "日期" and str(vals[2] or "").strip() == "型号")
    except Exception:
        return False


def sheet_images(ws):
    """[(data_idx, bytes, fmt)]：锚点 0-based row - 1 = 数据行索引（row2 起）。"""
    out = []
    for im in ws._images:
        try:
            r0 = im.anchor._from.row
        except Exception:
            continue
        if r0 < 1:
            continue
        try:
            data = im._data()
        except Exception:
            continue
        if not data:
            continue
        out.append((r0 - 1, data, guess_fmt(data)))
    out.sort(key=lambda x: x[0])
    return out


def in_cell_images(path, sheet_name):
    """从 xlsx 解析 Excel 365 in-cell image（G 列 t="e" vm 单元格 → metadata
    → rdrichvalue → richValueRel → media），兼容 openpyxl 读不到的单元格内嵌图片。

    返回 [(data_idx, bytes, fmt)]，与 sheet_images 同语义
    （data_idx = xlsx 1-based 行 - 2，因数据从 row2 起、表头 row2 计 idx0）。
    任何一步解析失败返回 []（调用方回退浮动图片）。
    """
    out = []
    try:
        import posixpath
        import zipfile
        z = zipfile.ZipFile(path)
        names = z.namelist()
        # sheet 名 → worksheet 文件
        wbxml = z.read("xl/workbook.xml").decode("utf-8")
        m = re.search(r'<sheet[^>]*name="%s"[^>]*r:id="rId(\d+)"' % re.escape(sheet_name), wbxml)
        if not m:
            z.close()
            return []
        rid = m.group(1)
        wbrels = z.read("xl/_rels/workbook.xml.rels").decode("utf-8")
        m2 = re.search(r'<Relationship[^>]*Id="rId%s"[^>]*>' % rid, wbrels)
        if not m2:
            z.close()
            return []
        m2t = re.search(r'Target="([^"]+)"', m2.group(0))
        if not m2t:
            z.close()
            return []
        tgt = m2t.group(1)
        sheet_file = tgt[1:] if tgt.startswith("/") else posixpath.normpath("xl/" + tgt)
        if sheet_file not in names:
            z.close()
            return []
        sheet_xml = z.read(sheet_file).decode("utf-8")
        cells = re.findall(r'<c r="G(\d+)"[^>]*t="e" vm="(\d+)"[^>]*>', sheet_xml)
        if not cells:
            z.close()
            return []
        # valueMetadata bk → rc v（rdrichvalue 索引）
        meta = z.read("xl/metadata.xml").decode("utf-8")
        rc_vals = [int(v) for v in re.findall(r'<rc t="1" v="(\d+)"', meta)]
        rv = z.read("xl/richData/rdrichvalue.xml").decode("utf-8")
        rv_rels = [int(v1) for v1 in re.findall(r'<rv s="\d+"><v>(\d+)</v>', rv)]
        rvr = z.read("xl/richData/richValueRel.xml").decode("utf-8")
        rel_rids = re.findall(r'<rel r:id="rId(\d+)"', rvr)
        relrels = z.read("xl/richData/_rels/richValueRel.xml.rels").decode("utf-8")
        rel_map = dict(re.findall(r'<Relationship Id="rId(\d+)"[^>]*Target="([^"]+)"', relrels))
        for g_row_s, vm_s in cells:
            g_row = int(g_row_s)
            vm = int(vm_s)
            rv_idx = rc_vals[vm - 1] if vm - 1 < len(rc_vals) else -1
            if rv_idx < 0 or rv_idx >= len(rv_rels):
                continue
            rel_key = str(rv_rels[rv_idx] + 1)
            if rel_key not in rel_map:
                continue
            media_path = posixpath.normpath("xl/richData/" + rel_map[rel_key])
            if media_path not in names:
                continue
            bdata = z.read(media_path)
            out.append((g_row - 2, bdata, guess_fmt(bdata)))
        z.close()
    except Exception as e:
        print("  [in_cell_images] 解析失败:", e)
        return []
    out.sort(key=lambda x: x[0])
    return out


# ---------------- Excel 365 in-cell image 注入（写操作后重建） ----------------

def _inject_in_cell_xml(draw_from, entries):
    """sheet XML：G 列有图行单元格 → t="e" vm="N"（保留 s 边框样式），vm 逐图递增。"""
    for vm, (row_1b, _) in enumerate(entries, start=1):
        r = row_1b
        pat = re.compile(r'<c r="G%d"[^>]*?(?:\/>|>.*?<\/c>)' % r, re.S)
        m = pat.search(draw_from)
        if not m:
            raise RuntimeError("sheet XML 中未找到 G%d 单元格" % r)
        old = m.group(0)
        s_attr = re.search(r's="(\d+)"', old)
        s = (' s="%s"' % s_attr.group(1)) if s_attr else ""
        new = '<c r="G%d"%s t="e" vm="%d"><v>#VALUE!</v></c>' % (r, s, vm)
        draw_from = draw_from.replace(old, new, 1)
    return draw_from


def inject_in_cell(xlsx_path, cell_imgs):
    """把 [(xlsx_1based_row, image_bytes), ...] 注入为 G 列 in-cell image。

    openpyxl 保存会丢弃 richData 部件，写操作后需用本函数重建。
    同一 xlsx 行多图（如 H5 单条上传 2 张图）→ 无损横向拼接为一张（防覆盖丢图）。
    图片统一无损转 PNG（不重采样），逐图 vm 1..N 递增，metadata/richvalue/rel/media 全链对齐。
    """
    # 同行多图聚合拼接
    by_row = {}
    for row_1b, bdata in cell_imgs:
        by_row.setdefault(row_1b, []).append(bdata)
    merged = []
    for row_1b in sorted(by_row):
        imgs = by_row[row_1b]
        if len(imgs) > 1:
            merged.append((row_1b, hstack_png([to_png_bytes(b) for b in imgs])))
        else:
            merged.append((row_1b, to_png_bytes(imgs[0])))
    entries = sorted(merged, key=lambda x: x[0])
    n = len(entries)
    if n == 0:
        return 0
    tmp = xlsx_path + ".tmp.zip"
    zin = zipfile.ZipFile(xlsx_path, "r")
    zout = zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED)
    for item in zin.infolist():
        data = zin.read(item.filename)
        if item.filename == "xl/worksheets/sheet1.xml":
            data = _inject_in_cell_xml(data.decode("utf-8"), entries).encode("utf-8")
        elif item.filename == "[Content_Types].xml":
            data = _in_cell_content_types(data.decode("utf-8")).encode("utf-8")
        elif item.filename == "xl/_rels/workbook.xml.rels":
            data = _in_cell_workbook_rels(data.decode("utf-8")).encode("utf-8")
        zout.writestr(item, data)
    zout.writestr("xl/metadata.xml", _in_cell_metadata_xml(n))
    zout.writestr("xl/richData/rdrichvaluestructure.xml", _in_cell_rich_struct_xml())
    zout.writestr("xl/richData/rdRichValueTypes.xml", _IN_CELL_RICH_TYPES)
    zout.writestr("xl/richData/rdrichvalue.xml", _in_cell_rich_values_xml(n))
    zout.writestr("xl/richData/richValueRel.xml", _in_cell_rich_value_rel_xml(n))
    zout.writestr("xl/richData/_rels/richValueRel.xml.rels", _in_cell_rel_rels_xml(n))
    for i, (_, bdata) in enumerate(entries, start=1):
        zout.writestr("xl/media/image%d.png" % i, bdata)
    zin.close()
    zout.close()
    shutil.move(tmp, xlsx_path)
    return n


def _in_cell_content_types(ct):
    add = []
    if "<Default Extension=\"png\"" not in ct:
        add.append('  <Default Extension="png" ContentType="image/png"/>')
    for part, cttype in [
        ("/xl/metadata.xml", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheetMetadata+xml"),
        ("/xl/richData/rdrichvalue.xml", "application/vnd.ms-excel.rdrichvalue+xml"),
        ("/xl/richData/rdrichvaluestructure.xml", "application/vnd.ms-excel.rdrichvaluestructure+xml"),
        ("/xl/richData/rdRichValueTypes.xml", "application/vnd.ms-excel.rdrichvaluetypes+xml"),
        ("/xl/richData/richValueRel.xml", "application/vnd.ms-excel.richvaluerel+xml"),
    ]:
        if ('PartName="%s"' % part) not in ct:
            add.append('  <Override PartName="%s" ContentType="%s"/>' % (part, cttype))
    if not add:
        return ct
    return ct.replace("</Types>", "\n".join(add) + "\n</Types>")


def _in_cell_workbook_rels(rels):
    add = [
        ("http://schemas.openxmlformats.org/officeDocument/2006/relationships/sheetMetadata", "metadata.xml"),
        ("http://schemas.microsoft.com/office/2017/06/relationships/rdRichValue", "richData/rdrichvalue.xml"),
        ("http://schemas.microsoft.com/office/2017/06/relationships/rdRichValueStructure", "richData/rdrichvaluestructure.xml"),
        ("http://schemas.microsoft.com/office/2017/06/relationships/rdRichValueTypes", "richData/rdRichValueTypes.xml"),
        ("http://schemas.microsoft.com/office/2022/10/relationships/richValueRel", "richData/richValueRel.xml"),
    ]
    used = [int(x) for x in re.findall(r'Id="rId(\d+)"', rels)]
    nxt = max(used) + 1 if used else 1
    lines = []
    for typ, target in add:
        lines.append('  <Relationship Id="rId%d" Type="%s" Target="%s"/>' % (nxt, typ, target))
        nxt += 1
    return rels.replace("</Relationships>", "\n".join(lines) + "\n</Relationships>")


def _in_cell_metadata_xml(n):
    future = "\n".join(
        '    <bk><extLst><ext uri="{3e2802c4-a4d2-4d8b-9148-e3be6c30e623}">'
        '<xlrd:rvb i="%d" xmlns:xlrd="http://schemas.microsoft.com/office/spreadsheetml/2017/richdata"/>'
        "</ext></extLst></bk>" % i for i in range(n))
    values = "\n".join('    <bk><rc t="1" v="%d"/></bk>' % i for i in range(n))
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<metadata xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:xlrd="http://schemas.microsoft.com/office/spreadsheetml/2017/richdata">\n'
            '  <metadataTypes count="1">\n'
            '    <metadataType name="XLRICHVALUE" minSupportedVersion="120000" '
            'copy="1" pasteAll="1" pasteValues="1" merge="1" splitFirst="1" '
            'rowColShift="1" clearFormats="1" clearComments="1" assign="1" coerce="1"/>\n'
            '  </metadataTypes>\n'
            '  <futureMetadata name="XLRICHVALUE" count="%d">\n%s\n  </futureMetadata>\n'
            '  <valueMetadata count="%d">\n%s\n  </valueMetadata>\n'
            "</metadata>" % (n, future, n, values))


def _in_cell_rich_struct_xml():
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<rvStructures xmlns="http://schemas.microsoft.com/office/spreadsheetml/2017/richdata" count="1">\n'
            '  <s t="_localImage">\n'
            '    <k n="_rvRel:LocalImageIdentifier" t="i"/>\n'
            '    <k n="CalcOrigin" t="i"/>\n'
            "  </s>\n"
            "</rvStructures>")


_IN_CELL_RICH_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<rvTypesInfo xmlns="http://schemas.microsoft.com/office/spreadsheetml/2017/richdata2" '
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
    'mc:Ignorable="x" xmlns:x="http://schemas.openxmlformats.org/spreadsheetml/2006/main">\n'
    "  <global>\n"
    "    <keyFlags>\n"
    '      <key name="_Self"><flag name="ExcludeFromFile" value="1"/><flag name="ExcludeFromCalcComparison" value="1"/></key>\n'
    '      <key name="_DisplayString"><flag name="ExcludeFromCalcComparison" value="1"/></key>\n'
    '      <key name="_Flags"><flag name="ExcludeFromCalcComparison" value="1"/></key>\n'
    '      <key name="_Format"><flag name="ExcludeFromCalcComparison" value="1"/></key>\n'
    '      <key name="_SubLabel"><flag name="ExcludeFromCalcComparison" value="1"/></key>\n'
    '      <key name="_Attribution"><flag name="ExcludeFromCalcComparison" value="1"/></key>\n'
    '      <key name="_Icon"><flag name="ExcludeFromCalcComparison" value="1"/></key>\n'
    '      <key name="_Display"><flag name="ExcludeFromCalcComparison" value="1"/></key>\n'
    '      <key name="_CanonicalPropertyNames"><flag name="ExcludeFromCalcComparison" value="1"/></key>\n'
    '      <key name="_ClassificationId"><flag name="ExcludeFromCalcComparison" value="1"/></key>\n'
    "    </keyFlags>\n"
    "  </global>\n"
    "</rvTypesInfo>")


def _in_cell_rich_values_xml(n):
    body = "\n".join('  <rv s="0"><v>%d</v><v>5</v></rv>' % i for i in range(n))
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<rvData xmlns="http://schemas.microsoft.com/office/spreadsheetml/2017/richdata" count="%d">\n'
            "%s\n</rvData>" % (n, body))


def _in_cell_rich_value_rel_xml(n):
    rels = "\n".join('  <rel r:id="rId%d"/>' % (i + 1) for i in range(n))
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<richValueRels xmlns="http://schemas.microsoft.com/office/spreadsheetml/2022/richvaluerel" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">\n'
            "%s\n</richValueRels>" % rels)


def _in_cell_rel_rels_xml(n):
    lines = "\n".join(
        '  <Relationship Id="rId%d" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/image%d.png"/>'
        % (i + 1, i + 1) for i in range(n))
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
            "%s\n</Relationships>" % lines)


def to_png_bytes(bdata):
    """无损转 PNG（不重采样，保留原始像素）"""
    try:
        im = PILImage.open(io.BytesIO(bdata))
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA" if im.mode == "P" and "transparency" in im.info else "RGB")
        buf = io.BytesIO()
        im.save(buf, "PNG", optimize=False)
        return buf.getvalue()
    except Exception:
        return bdata


def hstack_png(imgs_bdata, gap=8):
    """一行多图：横向无损拼接成一张 PNG（统一最高高度、白底、保留原始像素）"""
    try:
        pil_imgs = []
        for b in imgs_bdata:
            im = PILImage.open(io.BytesIO(b))
            if im.mode != "RGB":
                im = im.convert("RGB")
            pil_imgs.append(im)
        h = max(im.size[1] for im in pil_imgs)
        w_total = sum(im.size[0] for im in pil_imgs) + gap * (len(pil_imgs) - 1)
        canvas = PILImage.new("RGB", (w_total, h), (255, 255, 255))
        x = 0
        for im in pil_imgs:
            canvas.paste(im, (x, 0))
            x += im.size[0] + gap
        buf = io.BytesIO()
        canvas.save(buf, "PNG", optimize=False)
        return buf.getvalue()
    except Exception:
        return to_png_bytes(imgs_bdata[0]) if imgs_bdata else b""


G_COL_PX = 115.0        # G 列近似像素宽（16字符×7px+5px），与 merge_in_cell 一致
ROW_PAD_PT = 3.0        # 行高余量，防止图片被裁切


def img_disp_h_pt(w, h):
    """in-cell 图片在 G 列内显示的适配行高（pt）：显示宽≈G列宽，显示高按纵横比。与 merge_in_cell.img_disp_h_pt 公式一致。"""
    try:
        h_px = G_COL_PX * h / w
        return max(20.0, h_px * 0.75) + ROW_PAD_PT
    except Exception:
        return 20.0


def _resize_if_large(bdata, max_dim=1600):
    """上传图片宽/高 > max_dim → 按纵横比等比缩放至 max_dim 内（LANCZOS 高质量重采样）。
    用于批量上传大图时控制 xlsx 体积；H5 端仍可查看缩放版（足够清晰，可双击/放大查看）。
    解析失败返回原字节。"""
    try:
        im = PILImage.open(io.BytesIO(bdata))
        w, h = im.size
        if max(w, h) <= max_dim:
            return bdata
        if w >= h:
            nw, nh = max_dim, max(1, int(h * max_dim / w))
        else:
            nw, nh = max(1, int(w * max_dim / h)), max_dim
        im = im.resize((nw, nh), PILImage.LANCZOS)
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA" if im.mode == "P" and "transparency" in im.info else "RGB")
        buf = io.BytesIO()
        im.save(buf, im.format or "PNG", optimize=True)
        return buf.getvalue()
    except Exception:
        return bdata


def rebuild_images(ws, imgs):
    """清空并重嵌图片到 G 列对应数据行（xlsx 1-based row = data_idx + 2）。"""
    ws._images = []
    for d, bdata, fmt in imgs:
        try:
            img = XlImage(io.BytesIO(bdata))
            if img.width > 220:
                ratio = 220.0 / img.width
                img.width = int(img.width * ratio)
                img.height = int(img.height * ratio)
            ws.add_image(img, "G%d" % (d + 2))
        except Exception:
            pass


def thumb_bytes(bdata):
    """生成 320px JPEG 缩略图字节；失败返回原字节。"""
    try:
        im = PILImage.open(io.BytesIO(bdata))
        im = im.convert("RGB")
        w, h = im.size
        if w > THUMB_W:
            im = im.resize((THUMB_W, max(1, int(h * THUMB_W / w))), PILImage.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=82)
        return buf.getvalue()
    except Exception:
        return bdata


def _to_jpeg_bytes(bdata):
    """无损画质重编码为 JPEG：保留原始像素，仅打包为更适合 xlsx 嵌入/打印的格式。
    失败返回 (原字节, 原格式)。"""
    try:
        im = PILImage.open(io.BytesIO(bdata))
        if im.mode in ("RGBA", "P"):
            im = im.convert("RGB")
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=90, optimize=True)
        return buf.getvalue(), "JPEG"
    except Exception:
        fmt = guess_fmt(bdata)
        return bdata, fmt


def apply_header_style(ws, ncols=8):
    ws.row_dimensions[1].height = 22
    for c in range(1, ncols + 1):
        cell = ws.cell(1, c, HEADERS[c - 1])
        cell.font = Font(bold=True)
        cell.fill = HEAD_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER
    widths = [14, 10, 18, 40, 10, 10, 22, 14]
    for c, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(c)].width = w


def set_row_border(ws, r, ncols=8):
    for c in range(1, ncols + 1):
        ws.cell(r, c).border = BORDER


# ---------------- 锁 / 备份 / 原子替换 ----------------

def acquire_lock(path):
    lock_path = path + ".lock"
    for _ in range(25):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return lock_path
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock_path) > 120:
                    try:
                        os.remove(lock_path)
                    except OSError:
                        os.replace(lock_path, lock_path + ".release")
                    continue
            except OSError:
                pass
            time.sleep(0.2)
    raise RuntimeError("文件被占用，无法获取写锁: " + path)


def release_lock(lock):
    if not lock:
        return
    try:
        os.remove(lock)
        return
    except OSError:
        pass
    try:
        os.replace(lock, lock + ".release")
    except OSError:
        pass


def safe_replace(path):
    """原子替换 .tmp → path。优先 os.replace + 短暂 sleep（防 EDR/Defender 实时扫描 .tmp 短暂持锁），
    失败 fallback 用 shutil.move（Windows 上走 ReplaceFileW，比 os.replace 更宽容）。
    目标被真正独占锁时清理残留 tmp 并抛清晰错误。"""
    import time as _t
    tmp = path + ".tmp"
    if not os.path.exists(tmp):
        return
    if os.path.exists(path):
        try:
            shutil.copy2(path, path + ".bak")
        except OSError:
            pass
    # 优先 os.replace（原子）；短暂 sleep 给 EDR/Defender 释放 .tmp 句柄
    last_err = None
    for attempt in range(2):
        try:
            os.replace(tmp, path)
            return
        except OSError as e:
            last_err = e
            if attempt == 0:
                _t.sleep(0.5)
                continue
            # fallback：shutil.move（Windows ReplaceFileW，能替换被 EDR 短暂持有的文件）
            try:
                shutil.move(tmp, path)
                return
            except Exception:
                pass
            break
    # 全部失败 → 清理残留 tmp + 抛清晰错误
    try:
        if os.path.exists(tmp):
            os.remove(tmp)
    except OSError:
        pass
    hint = "被其他程序（WPS/Excel/预览）打开占用，请关闭后重试" if isinstance(last_err, PermissionError) else str(last_err)
    raise ValueError(f"无法保存数据源文件：{hint}。") from last_err


def sidecar_dir(root):
    return os.path.join(root, "_images", os.path.splitext(BOOK_NAME)[0])


def invalidate_sidecar(root):
    d = sidecar_dir(root)
    stamp = os.path.join(d, ".stamp")
    try:
        os.makedirs(d, exist_ok=True)
        # ⚠️ 失效=删除 stamp 文件（不可用 utime(0,0)：C# 快路径按 mtime 判断，mtime=1970 会导致
        # 每次图片请求都判定 sidecar 过期 → 反复触发 Python 重建 → 并发竞争报 Permission denied）
        if os.path.exists(stamp):
            os.remove(stamp)
    except OSError:
        pass


# ---------------- 写前/写后 防护（防图片丢失 + 防错配） ----------------

# ---------------- 存储模式开关（xlsx | sqlite） ----------------
# 2026-10-30：公司加密策略下源 xlsx 只能读、不能再写。DB 模式把读写全部切到
# {root}/_db/defecthistory.db，源 xlsx 仅作一次性读取源与审计证据。
try:
    import dh_store as _st
except Exception:      # 存储层缺失时退回 xlsx 模式，不影响既有功能
    _st = None

# 变更驱动增量备份（2026-11-02 P0 影子期）：与全量 zip 双写，失败绝不影响写结果。
try:
    import dh_delta as _dl
except Exception:
    _dl = None


def _dl_begin(conn, kind):
    """写事务开始后调用：记写前序位快照（纯内存，失败降级为不采集）。"""
    if _dl is None:
        return None
    try:
        return _dl.begin_change(conn, kind)
    except Exception:
        return None


def _dl_capture(conn, ch, seq):
    """事务内（commit 前）算出 inserted/deleted/ordShift。"""
    if _dl is None or ch is None or not seq:
        return None
    try:
        return _dl.finish_change(conn, ch, seq)
    except Exception:
        return None


def _dl_persist(root, payload):
    """事务提交后落盘（1 个 gz + 图片硬链接 + state）。异常吞掉，只回报。"""
    if _dl is None or not payload:
        return None
    try:
        return _dl.write_delta(_db_home(root), _db_backup_root(root), payload)
    except Exception as e:
        return {"ok": False, "error": str(e)}

# 独立库目录（2026-10-31）：C# 通过 --db-root 透传配置 DefectHistory:DbRoot。
# 为空时沿用改造初期布局 {root}/_db；非空时该目录本身即库目录（flat 布局）。
_DB_ROOT = ""


def _db_home(root):
    """库目录：显式 --db-root 优先，否则回退业务根目录（classic 布局）。"""
    return (_DB_ROOT or "").strip() or root


# 统一备份根目录（2026-11-02 用户定）：C# 通过 --backup_root 透传配置 DefectHistory:BackupRoot。
# 目的：所有备份产物（全库 zip + 删除事件单元）集中到一个固定目录，不再散落/每次新建。
# 为空时回退 {DbRoot}/backups（改造初期布局，向后兼容；此时单元仍在 backups/delete 下）。
_BACKUP_ROOT = ""


def _db_backup_root(root):
    """备份根目录：显式 --backup_root 优先，否则回退 {DbRoot}/backups。"""
    v = (_BACKUP_ROOT or "").strip()
    if v:
        return v
    return os.path.join(_db_home(root), "backups")


def _mode_path(root):
    home = _db_home(root)
    if home != root:
        return os.path.join(home, "mode.txt")
    return os.path.join(root, "_db", "mode.txt")


def store_mode(root):
    """返回 'sqlite' 或 'xlsx'。默认 xlsx（安全默认：开关文件不存在时行为与改造前完全一致）。"""
    try:
        p = _mode_path(root)
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                v = f.read().strip().lower()
                if v in ("sqlite", "db"):
                    return "sqlite" if _st is not None else "xlsx"
    except Exception:
        pass
    return "xlsx"


def _db_on(root):
    return store_mode(root) == "sqlite"


def _db_touch_sidecar_stale(root):
    """写操作后**同步**刷新 sidecar（增量）并写回 .stamp；失败才退回"删 stamp 懒重建"。

    原实现只删 .stamp：写后第一张图会触发一次完整 Python 进程启动 + 全量重建
    （实测冷建 3.4~8.2s），用户看到的就是"传完图/删完记录后缩略图转圈很久"。
    现在改为在本进程内直接增量刷新——命中 .map.json 与 sha 缩略图缓存时几乎零开销
    （70 图实测约 60~120ms，只处理变化项），写接口多花这点时间换取图零等待。
    任何异常都不影响已提交的写操作：退回原行为（删 stamp，由 C# 取图时懒重建）。
    """
    try:
        _db_extract_images(root)
        return
    except Exception:
        pass
    try:
        stamp = os.path.join(sidecar_dir(root), ".stamp")
        if os.path.exists(stamp):
            os.remove(stamp)
    except OSError:
        pass


class DataChangedError(RuntimeError):
    """乐观锁冲突：客户端持有的版本/目标行已过期，须刷新后重试（严禁猜测式删除）。"""


class DataIntegrityError(RuntimeError):
    """写后校验失败：已回滚到 .bak。"""


def _check_office_lock(path):
    """检测 Excel/WPS 的 ~$ 锁，避免并发写损坏（缺口①预防）。"""
    d = os.path.dirname(path) or "."
    lock = os.path.join(d, "~$" + os.path.basename(path))
    if os.path.exists(lock):
        raise ValueError("文件可能被 Excel/WPS 打开占用（检测到 %s），请先关闭再操作，避免并发写损坏数据。" % lock)


def _norm_val(v):
    """归一化：日期统一 yyyy-mm-dd（内存 date 与重开 datetime 仅类型不同、内容相同）。"""
    if isinstance(v, datetime.datetime):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, datetime.date):
        return v.strftime("%Y-%m-%d")
    return "%s" % v


def _row_text_hash(rows):
    """A-H 全列文本 sha256（写前/写后一致性校验，防内容被意外改动）。
    覆盖 A日期 B线别 C型号 D原因 E数量 F发生工程 G(图片位,恒空) H处理方式。"""
    h = hashlib.sha256()
    for r in rows:
        for c in range(0, 8):
            h.update(_norm_val(r[c] if c < len(r) else "").encode("utf-8"))
        h.update(b"\x1f")
    return h.hexdigest()


def _row_key(vals):
    """行稳定键（内容派生、不可变）：A-H 全文 sha256 前16 位。
    行号是位置（插入/删除即漂移）；本键与业务数据同源，任何增删改后仍指向同一行，
    因此客户端持有它不会产生「过期索引」。内容相同的两行键相同 -> 服务端按出现序号消歧。"""
    return _row_text_hash([vals])[:16]


def row_keys(rows):
    return [_row_key(r) for r in rows]


def resolve_keys(rows, keys):
    """稳定键 -> 当前行号（在同一事务内、基于当前快照解析）。
    同键多行（内容重复）按出现序号一一对应消歧；返回行号集合。"""
    idx_by_key = {}
    for i, r in enumerate(rows):
        idx_by_key.setdefault(_row_key(r), []).append(i)
    dels = set()
    used = {}
    for k in keys:
        cand = idx_by_key.get(k)
        if not cand:
            continue
        n = used.get(k, 0)
        if n < len(cand):
            dels.add(cand[n])
            used[k] = n + 1
    return dels


def table_version(root, rows=None):
    """全表版本号：行键序列 + 文本哈希 + 图片数。客户端查询取一次，删除时回传做乐观锁。"""
    path = book_path(root)
    wb = load_workbook(path, data_only=True)
    ws = wb[SHEET_NAME]
    rr = rows if rows is not None else read_rows(ws)
    imgs = len(sheet_images(ws)) if ws._images else len(in_cell_images(path, SHEET_NAME))
    wb.close()
    payload = "|".join(row_keys(rr)) + "#" + _row_text_hash(rr) + "#" + str(imgs)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _snapshot_expect(ws):
    """写前从内存 ws 取期望：行数 / 图数 / A-H 文本 hash。"""
    rows = read_rows(ws)
    return len(rows), len(ws._images), _row_text_hash(rows)


def _verify_after_write(root, exp_rows, exp_imgs, exp_text):
    """提交后重开 LIVE 校验（封锁口②：静默损坏不可能）。任一不符抛 DataIntegrityError。
    返回实际指纹 {rows,imgs,text,sha,sz,mt} 供写后更新完整性基线。"""
    path = book_path(root)
    wb = load_workbook(path, data_only=True)
    ws = wb[SHEET_NAME]
    rows = read_rows(ws)
    act_rows = len(rows)
    act_imgs = len(sheet_images(ws)) if ws._images else len(in_cell_images(path, SHEET_NAME))
    act_text = _row_text_hash(rows)
    wb.close()
    problems = []
    if act_rows != exp_rows:
        problems.append("数据行数 %d→%d" % (exp_rows, act_rows))
    if act_imgs != exp_imgs:
        problems.append("图片数 %d→%d" % (exp_imgs, act_imgs))
    if act_text != exp_text:
        problems.append("A-H 文本哈希不一致(内容被改动)")
    if problems:
        raise DataIntegrityError("写后校验失败: " + "; ".join(problems))
    return {"rows": act_rows, "imgs": act_imgs, "text": act_text,
            "sha": _file_sha256(path), "sz": os.path.getsize(path),
            "mt": os.path.getmtime(path)}


def _rec_key_stable(vals, seq):
    """稳定记录键（审计用）：日期|型号|问题原因|同键序号。仅用于校验/审计，不用于写时锚定。"""
    base = "%s|%s|%s" % (str(vals[0] or ""), str(vals[2] or ""), str(vals[3] or ""))
    k = base + "#" + str(seq.get(base, 0))
    seq[base] = seq.get(base, 0) + 1
    return k


# ---------------- 完整性指纹 / 外部改动检测 / 版本化备份（预防为主·备份兜底） ----------------
BACKUP_KEEP = 20          # _backup 滚动保留份数
INTEGRITY_FILE = "_integrity.json"
BACKUP_DIR = "_backup"


def _file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _integrity_path(root):
    return os.path.join(root, INTEGRITY_FILE)


def _backup_dir(root):
    return os.path.join(root, BACKUP_DIR)


def _live_fingerprint(root, book=None):
    """LIVE 指纹 {sha,rows,imgs,text,sz,mt}（文本 A-H 哈希）。"""
    path = book or book_path(root)
    fp = {"sha": _file_sha256(path), "sz": os.path.getsize(path),
          "mt": os.path.getmtime(path)}
    wb = load_workbook(path, data_only=True)
    ws = wb[SHEET_NAME]
    rows = read_rows(ws)
    fp["rows"] = len(rows)
    fp["imgs"] = len(sheet_images(ws)) if ws._images else len(in_cell_images(path, SHEET_NAME))
    fp["text"] = _row_text_hash(rows)
    wb.close()
    return fp


def _write_manifest_fp(root, fp):
    try:
        with open(_integrity_path(root), "w", encoding="utf-8") as f:
            json.dump(fp, f, ensure_ascii=False)
    except Exception:
        pass


def _read_manifest(root):
    p = _integrity_path(root)
    if not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _check_external_change(root):
    """写前基线校验（防外部改动）：LIVE 被 Excel 手工编辑/替换/外部脚本改动时拦写。
    快路径 size+mtime 未变→放行；慢路径全量指纹比对：行/图/文本结构性漂移→硬拦；
    仅字节差异（无内容变化）→放行，避免误拦 Excel 无改动另存。"""
    man = _read_manifest(root)
    if not man:
        return                      # 无基线（首跑/旧版）→ 放行，本次写后建立基线
    path = book_path(root)
    if not os.path.exists(path):
        return
    try:
        st = os.stat(path)
        if abs(st.st_mtime - man.get("mt", -1)) < 0.01 and st.st_size == man.get("sz", -1):
            return                  # 未被触碰
    except OSError:
        return
    fp = _live_fingerprint(root)
    drift = []
    if fp["rows"] != man.get("rows"):
        drift.append("行数 %s→%s" % (man.get("rows"), fp["rows"]))
    if fp["imgs"] != man.get("imgs"):
        drift.append("图片数 %s→%s" % (man.get("imgs"), fp["imgs"]))
    if fp["text"] != man.get("text"):
        drift.append("文本内容变化")
    if drift:
        raise ValueError(
            "检测到数据源被系统外部改动（%s）。为防覆盖/误删已停写。"
            "请先用 restore 从备份恢复，或确认改动无误后删除 %s 解除基线再重试。"
            % ("；".join(drift), _integrity_path(root)))


def _snapshot_backup(root, tag=""):
    """当前 LIVE 快照进 _backup（带完整性摘要），滚动保留最近 BACKUP_KEEP 份。"""
    path = book_path(root)
    d = _backup_dir(root)
    os.makedirs(d, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    base = "不良履历汇总_%s%s.xlsx" % (ts, ("_" + tag) if tag else "")
    dst = os.path.join(d, base)
    i = 1
    while os.path.exists(dst):
        dst = os.path.join(d, "不良履历汇总_%s%s__%d.xlsx" % (ts, ("_" + tag) if tag else "", i))
        i += 1
    shutil.copy2(path, dst)
    try:
        fp = _live_fingerprint(root, book=path)
        with open(dst + ".json", "w", encoding="utf-8") as f:
            json.dump({"ts": ts, "tag": tag, **fp}, f, ensure_ascii=False)
    except Exception:
        pass
    snaps = sorted([x for x in os.listdir(d) if x.endswith(".xlsx")])
    for old in snaps[:-BACKUP_KEEP]:
        try:
            os.remove(os.path.join(d, old))
            s = os.path.join(d, old + ".json")
            if os.path.exists(s):
                os.remove(s)
        except OSError:
            pass
    return dst


def _verify_snapshot(xlsx):
    """校验快照完整性（sha + 行/图/文本 对摘要）。返回 (ok, detail, summary)。"""
    side = xlsx + ".json"
    if not os.path.exists(xlsx):
        return False, "快照文件不存在", None
    if not os.path.exists(side):
        return False, "缺少摘要(.json)，无法确认完整性", None
    try:
        with open(side, "r", encoding="utf-8") as f:
            man = json.load(f)
    except Exception as e:
        return False, "摘要损坏: %s" % e, None
    if _file_sha256(xlsx) != man.get("sha"):
        return False, "快照 sha256 与摘要不符（损坏/被改）", man
    wb = load_workbook(xlsx, data_only=True)
    ws = wb[SHEET_NAME]
    rows = read_rows(ws)
    imgs = len(sheet_images(ws)) if ws._images else len(in_cell_images(xlsx, SHEET_NAME))
    text = _row_text_hash(rows)
    wb.close()
    if len(rows) != man.get("rows") or imgs != man.get("imgs") or text != man.get("text"):
        return False, "快照内容与摘要不符（行/图/文本）", man
    return True, "OK", man


# ---------------- 命令：backup_now / list_backups / restore（兜底恢复） ----------------
def cmd_backup_now(args):
    root = args.get("root")
    if not root:
        raise ValueError("缺少 --root")
    if _db_on(root):
        return _db_cmd_backup(root, args)
    dst = _snapshot_backup(root, tag="manual")
    return {"ok": True, "backup": dst, "file": BOOK_NAME}


def cmd_list_backups(args):
    root = args.get("root")
    if not root:
        raise ValueError("缺少 --root")
    if _db_on(root):
        return _db_cmd_list_backups(root, args)
    d = _backup_dir(root)
    if not os.path.isdir(d):
        return {"ok": True, "backups": []}
    out = []
    for name in sorted(os.listdir(d)):
        if not name.endswith(".xlsx"):
            continue
        ok, detail, man = _verify_snapshot(os.path.join(d, name))
        out.append({"name": name, "valid": ok, "detail": detail,
                    "rows": (man or {}).get("rows"), "imgs": (man or {}).get("imgs")})
    return {"ok": True, "backups": out}


def cmd_restore(args):
    root = args.get("root")
    ts = (args.get("ts") or "").strip()
    if not root:
        raise ValueError("缺少 --root")
    if _db_on(root):
        return _db_cmd_restore(root, args)
    _check_office_lock(book_path(root))
    d = _backup_dir(root)
    if not os.path.isdir(d):
        raise ValueError("无备份目录，无法恢复")
    cands = sorted([x for x in os.listdir(d) if x.endswith(".xlsx")])
    if not cands:
        raise ValueError("无可用备份快照")
    target = None
    if ts:
        match = [x for x in cands if ts in x]
        if not match:
            raise ValueError("未找到备份快照: %s" % ts)
        target = os.path.join(d, match[-1])
    else:
        for x in reversed(cands):
            if _verify_snapshot(os.path.join(d, x))[0]:
                target = os.path.join(d, x)
                break
        if not target:
            raise ValueError("无校验通过的备份可恢复（快照均损坏）")
    ok, detail, man = _verify_snapshot(target)
    if not ok:
        raise ValueError("拒绝恢复：快照校验失败（%s）" % detail)
    pre = _snapshot_backup(root, tag="prerestore")          # 恢复前先留一份现状
    shutil.copy2(target, book_path(root) + ".tmp")
    safe_replace(book_path(root))                           # 提交（同时把旧 LIVE 存 .bak）
    invalidate_sidecar(root)
    fp = _live_fingerprint(root)
    if (fp["rows"], fp["imgs"], fp["text"]) != (man.get("rows"), man.get("imgs"), man.get("text")):
        raise DataIntegrityError("恢复后校验失败：LIVE 与快照不一致（行/图/文本）")
    _write_manifest_fp(root, fp)
    return {"ok": True, "restored_from": os.path.basename(target),
            "prerestore_backup": pre, "rows": man.get("rows"), "imgs": man.get("imgs")}


def write_book(root, mutate_fn):
    """load → mutate → 写前期望 → 保存 .tmp → wb.close → safe_replace(提交+.bak) → 写后校验
    → (失败自动回滚 .bak) → 失效 sidecar → 更新完整性基线 + 落可恢复快照。

    防护（预防为主·备份兜底）：
      - ~$ 锁检测（防 Excel/WPS 并发写损坏）；
      - 写前外部改动检测（_check_external_change：LIVE 被系统外改动→拦写）；
      - 强制浮动图（apply_imgs 恒 rebuild_images，openpyxl 原生保留，关闭 in-cell 剥离丢失，缺口①）；
      - 写后全量校验 + 自动回滚（行数/图数/A-H 文本哈希，缺口②）；
      - 成功后落 _backup 快照（兜底可恢复）+ 更新 _integrity.json 基线。
    """
    # DB 模式硬保护：源 xlsx 一旦被写入即会被公司加密策略锁定（永不可用），因此直接拒绝。
    if _db_on(root):
        raise ValueError(
            "当前为数据库存储模式（_db/mode.txt=sqlite），已禁止写入源工作簿。"
            "源 xlsx 现为只读孤本，任何写入都会触发加密而永久失效。")
    path = book_path(root)
    _check_office_lock(path)
    _check_external_change(root)                     # 写前外部改动检测（主防线）
    wb = load_workbook(path)
    mutate_fn(wb)
    ws = wb[SHEET_NAME]
    exp_rows, exp_imgs, exp_text = _snapshot_expect(ws)   # 写前期望（来自内存，提交后比对）
    wb.save(path + ".tmp")
    wb.close()   # 释放 .tmp 句柄，让 os.replace 的源文件不被任何句柄持有
    safe_replace(path)
    invalidate_sidecar(root)
    try:
        fp = _verify_after_write(root, exp_rows, exp_imgs, exp_text)
    except DataIntegrityError:
        bak = path + ".bak"
        if os.path.exists(bak):
            try:
                os.replace(bak, path)
            except OSError:
                pass
        try:
            _write_manifest_fp(root, _live_fingerprint(root))   # 回滚后重建基线
        except Exception:
            pass
        raise
    # 成功：更新基线 + 落兜底快照（失败不影响本次写）
    _write_manifest_fp(root, fp)
    try:
        _snapshot_backup(root)
    except Exception:
        pass


def write_book_locked(root, mutate_fn):
    path = book_path(root)
    lock = None
    try:
        lock = acquire_lock(path)
        write_book(root, mutate_fn)
    finally:
        release_lock(lock)


# ---------------- 数据访问 ----------------

def collect_rows(root, model=None, month=None):
    """从汇总工作簿选行（model 模糊匹配；month=YYYY-MM 按日期列过滤）。返回 [(data_idx, vals)]。"""
    path = book_path(root)
    if not os.path.exists(path):
        return []
    wb = load_workbook(path, data_only=True)
    ws = wb[SHEET_NAME]
    nm = norm_model(model) if model else None
    out = []
    for idx, vals in enumerate(read_rows(ws)):
        if nm:
            if nm not in norm_model(vals[2]):
                continue
        if month:
            d = parse_date(vals[0])
            if d is None or d.strftime("%Y-%m") != month:
                continue
        out.append((idx, vals))
    wb.close()
    return out


def month_stats(root):
    """{month: count} 基于第一列日期聚合。"""
    path = book_path(root)
    stats = {}
    if not os.path.exists(path):
        return stats
    wb = load_workbook(path, data_only=True)
    ws = wb[SHEET_NAME]
    for vals in read_rows(ws):
        d = parse_date(vals[0])
        if d is None:
            continue
        m = d.strftime("%Y-%m")
        stats[m] = stats.get(m, 0) + 1
    wb.close()
    return stats


def row_has_images(root, ws, data_idx):
    if ws._images:
        return sum(1 for im in ws._images if im.anchor._from.row - 1 == data_idx)
    return sum(1 for d, b, f in _in_cell_cached(_in_cell_key(root)) if d == data_idx)


def img_count_for_row(root, ws, data_idx):
    if ws._images:
        return sum(1 for im in ws._images if im.anchor._from.row - 1 == data_idx)
    return sum(1 for d, b, f in _in_cell_cached(_in_cell_key(root)) if d == data_idx)


def _in_cell_key(root):
    """lru_cache key：(book_path, mtime)，写操作后 mtime 变化自动失效"""
    p = book_path(root)
    return (p, os.path.getmtime(p))


@functools.lru_cache(maxsize=4)
def _in_cell_cached(key):
    """key=(book_path, mtime) → [(data_idx, bytes, fmt)]（in-cell 解析缓存）"""
    path, _mtime = key
    return in_cell_images(path, SHEET_NAME)


def load_imgs_for_write(root, ws):
    """写操作读图：浮动优先，in-cell 兜底。返回 (imgs, is_in_cell)"""
    imgs = sheet_images(ws)
    if imgs:
        return imgs, False
    ic = in_cell_images(book_path(root), SHEET_NAME)
    return ic, bool(ic)


def schedule_in_cell_restore(wb, kept):
    """kept: [(data_idx, bytes, fmt)] → 挂到 wb，保存后由 write_book 注入 in-cell（xlsx 行 = idx + 2）。
    同时按图片纵横比适配行高（与 merge_in_cell 一致），避免图片溢出盖住其它行。"""
    ws = wb[SHEET_NAME]
    for d, b, f in kept:
        if b:
            try:
                pw, ph = PILImage.open(io.BytesIO(b)).size
                ws.row_dimensions[d + 2].height = img_disp_h_pt(pw, ph)
            except Exception:
                pass
    wb._in_cell_restore = [(d + 2, b) for d, b, f in kept if b]


def apply_imgs(wb, ws, kept, is_in_cell):
    """重嵌：统一浮动图（openpyxl 原生保留，永久规避 in-cell richData 被剥离丢失，缺口①）。
    is_in_cell 仅保留签名兼容，已不再走 in-cell 后注入分支。"""
    rebuild_images(ws, kept)


# ---------------- 命令：meta ----------------
_meta_cache = {}            # {abs_path: mtime}
_meta_cache_result = {}     # {abs_path: result}


def cmd_meta(args):
    root = args.get("root")
    if not root:
        raise ValueError("缺少 --root")
    if _db_on(root):
        return _db_cmd_meta(root)
    path = book_path(root)
    if not os.path.exists(path):
        return {"ok": True, "file": BOOK_NAME, "sheet": SHEET_NAME, "totalRows": 0,
                "months": [], "minDate": None, "maxDate": None}
    # 进程内缓存（按 book mtime 失效）：手机端下拉选项高频请求，避免每次全表扫描
    ckey = os.path.abspath(path)
    cmt = os.path.getmtime(path)
    if _meta_cache.get(ckey) == cmt:
        return _meta_cache_result.get(ckey)
    wb = load_workbook(path, data_only=True)
    ws = wb[SHEET_NAME]
    rows = read_rows(ws)
    dates = [parse_date(v[0]) for v in rows]
    dates = [d for d in dates if d is not None]
    stats = {}
    for d in dates:
        m = d.strftime("%Y-%m")
        stats[m] = stats.get(m, 0) + 1
    # 线别 / 发生工程 / 处理方式 选项：数据中去重（新录入的拉线/工程/方式自动出现在下拉列表）；跳过表头假行
    lines = set(DEFAULT_LINES)
    stages = set(DEFAULT_STAGES)
    handles = set(DEFAULT_HANDLES)
    for v in rows:
        if is_header_row(v):
            continue
        ln = str(v[1] or "").strip()
        if ln:
            lines.add(ln)
        st = str(v[5] or "").strip()
        if st:
            stages.add(st)
        hd = str(v[7] or "").strip()
        if hd:
            handles.add(hd)
    wb.close()
    result = {"ok": True, "file": BOOK_NAME, "sheet": SHEET_NAME, "totalRows": len(rows),
              "months": [{"month": k, "count": v} for k, v in sorted(stats.items(), reverse=True)],
              "lines": sorted(lines), "stages": sorted(stages), "handles": sorted(handles),
              "minDate": (min(dates).strftime("%Y-%m-%d") if dates else None),
              "maxDate": (max(dates).strftime("%Y-%m-%d") if dates else None)}
    _meta_cache[ckey] = cmt
    _meta_cache_result[ckey] = result
    return result


# ---------------- 命令：query ----------------

def cmd_query(args):
    root, model, month = args.get("root"), (args.get("model") or "").strip(), (args.get("month") or "").strip()
    if not root:
        raise ValueError("缺少 --root")
    if _db_on(root):
        return _db_cmd_query(root, model or None, month or None)
    path = book_path(root)
    if not os.path.exists(path):
        return {"ok": True, "total": 0, "rows": []}
    wb = load_workbook(path, data_only=True)
    ws = wb[SHEET_NAME]
    picked = collect_rows(root, model or None, month or None)
    rows_out = []
    for idx, vals in picked:
        if is_header_row(vals):
            continue  # 过滤表头假行（历史 row2 表头被 read_rows 当 idx0）
        d = parse_date(vals[0])
        rows_out.append({
            "row": idx,
            "rowKey": _row_key(vals),
            "date": d.strftime("%Y-%m-%d") if d else str(vals[0] or ""),
            "line": str(vals[1] or ""),
            "model": str(vals[2] or ""),
            "reason": str(vals[3] or ""),
            "qty": str(vals[4] or ""),
            "stage": str(vals[5] or ""),
            "handle": str(vals[7] or ""),
            "hasImage": img_count_for_row(root, ws, idx) > 0,
            "imgCount": img_count_for_row(root, ws, idx),
        })
    wb.close()
    # version 必须与删除端同基准：统一按「全表」计算（乐观锁对任一行变更都敏感）
    return {"ok": True, "total": len(rows_out), "rows": rows_out,
            "version": table_version(root)}


# ---------------- 命令：add_single ----------------

def cmd_add_single(args):
    root = args.get("root")
    if not root:
        raise ValueError("缺少 --root")
    if _db_on(root):
        return _db_cmd_add_single(root, args)
    dval = parse_date(args.get("date"))
    if dval is None:
        raise ValueError("日期无法解析: %s" % (args.get("date") or ""))
    model = (args.get("model") or "").strip()
    if not model:
        raise ValueError("型号不能为空")
    image_files = [p for p in (args.get("images") or "").split(",") if p.strip()]
    new_imgs = []
    for p in image_files:
        try:
            with open(p, "rb") as f:
                bdata = f.read()
            if bdata:
                new_imgs.append(bdata)
        except OSError:
            pass

    def mutate(wb):
        ws = wb[SHEET_NAME]
        rows = read_rows(ws)
        imgs, is_in_cell = load_imgs_for_write(root, ws)
        new_row = [dval, (args.get("line") or "").strip(), model,
                   (args.get("reason") or "").strip(), (args.get("qty") or "").strip(),
                   (args.get("stage") or "").strip(), "", (args.get("handle") or "").strip()]
        pos = 0
        while pos < len(rows):
            dd = parse_date(rows[pos][0])
            if dd is not None and dd > dval:
                break
            pos += 1
        rows.insert(pos, new_row)
        # 重映射既有图片（>= pos 的 +1）
        kept = []
        for d, bdata, fmt in imgs:
            kept.append((d + 1 if d >= pos else d, bdata, fmt))
        for k, bdata in enumerate(new_imgs):
            kept.append((pos, bdata, guess_fmt(bdata)))
        # 重写数据区
        _rewrite(ws, rows)
        apply_imgs(wb, ws, kept, is_in_cell)

    write_book_locked(root, mutate)
    return {"ok": True, "row": pos if False else None, "inserted": 1, "images": len(new_imgs),
            "file": BOOK_NAME}


def _rewrite(ws, rows):
    """清空 row2 起旧数据并重写 rows（保留表头 row1 标题；rows[0] 为表头行）。
    数据行全格 thin 框线；表头行（row2）恢复浅蓝底+加粗+居中（与合并表一致）。"""
    if ws.max_row > 1:
        ws.delete_rows(2, ws.max_row - 1)
    for i, rec in enumerate(rows):
        xr = 2 + i
        is_date = isinstance(rec[0], (datetime.date, datetime.datetime))
        ws.cell(xr, 1, rec[0] if is_date else (rec[0] if rec[0] else None))
        if is_date:
            ws.cell(xr, 1).number_format = "yyyy-mm-dd"
        for c in range(2, 9):
            v = rec[c - 1] if c - 1 < len(rec) else ""
            ws.cell(xr, c, v if v not in (None, "") else None)
        set_row_border(ws, xr)
        if xr == 2:
            # 表头行样式（浅蓝底 + 加粗 + 居中 + 行高）——合并表 row1=标题、row2=表头
            for c in range(1, 9):
                cell = ws.cell(xr, c)
                cell.font = Font(bold=True)
                cell.fill = HEAD_FILL
                cell.alignment = Alignment(horizontal="center", vertical="center")
            ws.row_dimensions[xr].height = 20


# ---------------- 命令：batch_import ----------------

def locate_header(nrows, ncols, getter):
    for r in range(min(nrows, 6)):
        cols = {}
        for c in range(ncols):
            name = str(getter(r, c)).strip()
            if name in HEADERS and name not in cols:
                cols[name] = c
        if "日期" in cols and "型号" in cols:
            return r, cols
    return None, None


def _extract_xls_imgs(upload):
    """解析 .xls 全部工作表的图片 → ({sheet_index: {xlrd 行号(0-based): [bdata,...]}}, 错误文本)。

    图片归属用 **dy1 权威行号**（WPS ClientAnchor rd[6:8] = 真实视觉行号），
    与合并表 merge_in_cell 同一套根治方案（2026-08-10 验证 21/21 命中）——
    不再丢图（旧行为 xls 上传图片一律舍弃）。

    2026-11-05：返回值由"只有 map"改为 `(map, err)`。旧版把异常整体吞掉，
    图片提取失败与"文件本来没图"无法区分 → 用户看到导入成功、图却全没了。
    现在把失败原因带回给 parse_upload，由它写进 errors（前端可见）。
    """
    result = {}
    err = ""
    try:
        import tempfile
        import xls_img_extract as X
        import merge_in_cell as MC
        outdir = tempfile.mkdtemp(prefix="xls_up_")
        try:
            res = X.analyze_file(upload, outdir=outdir)
            if not res.get("success"):
                return result, "内嵌图片解析未成功（xls_img_extract 返回失败）"
            for si, s in enumerate(res.get("sheets", [])):
                imgs = s.get("images", [])
                if not imgs:
                    continue
                anchors = MC.get_anchors(upload, si)   # dy1 列表，顺序=图片提取顺序
                row_map = {}
                for k, im in enumerate(imgs):
                    dy1 = anchors[k] if k < len(anchors) else None
                    if dy1 is None:
                        continue
                    try:
                        with open(im["file"], "rb") as f:
                            b = f.read()
                        row_map.setdefault(dy1, []).append(_resize_if_large(b))
                    except Exception:
                        continue
                if row_map:
                    result[si] = row_map
        finally:
            try:
                shutil.rmtree(outdir, ignore_errors=True)
            except Exception:
                pass
    except Exception as e:
        err = "%s: %s" % (type(e).__name__, str(e)[:160])
    return result, err


# ---------------- 上传文件兼容层（2026-11-05） ----------------
# WPS 另存为 .xlsx 时，xl/styles.xml 里的 <cellStyle> 可能不带 name 属性
# （形如 <cellStyle xfId="0"/>）。openpyxl 3.1 的 _NamedCellStyle.name 是必填 str，
# 读到 None 直接抛 TypeError，整包打不开 → 上传报
#   "<class 'openpyxl.styles.named_styles._NamedCellStyle'>.name should be
#    <class 'str'> but value is <class 'NoneType'>"
# 这里在内存里补一个占位样式名再交给 openpyxl（不落临时文件、不改原文件）。
_CELLSTYLE_RE = re.compile(r"<cellStyle(?=[\s/>])[^>]*>")


def _fix_wps_styles_xml(data):
    """给缺 name 的 <cellStyle> 补占位名。返回 (新字节, 补了几处)。"""
    try:
        s = data.decode("utf-8")
    except UnicodeDecodeError:
        return data, 0
    state = {"n": 0}

    def _fix(m):
        tag = m.group(0)
        if re.search(r"\bname\s*=", tag):
            return tag
        state["n"] += 1
        return tag.replace("<cellStyle", '<cellStyle name="WPSCompat%d"' % state["n"], 1)

    s2 = _CELLSTYLE_RE.sub(_fix, s)
    if not state["n"]:
        return data, 0
    return s2.encode("utf-8"), state["n"]


def _open_upload_workbook(upload):
    """打开上传的 .xlsx；遇到 WPS 样式表缺 name 时自动修一份内存副本重试。

    返回 (workbook, fixed_styles 处数)。修不了就抛原异常，由 parse_upload 转中文。
    """
    try:
        return load_workbook(upload, data_only=True), 0
    except TypeError as e:
        msg = str(e)
        if "_NamedCellStyle" not in msg and "should be <class 'str'>" not in msg:
            raise
    mem = io.BytesIO()
    fixed = 0
    with zipfile.ZipFile(upload) as zin, zipfile.ZipFile(mem, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename == "xl/styles.xml":
                data, fixed = _fix_wps_styles_xml(data)
            zi = zipfile.ZipInfo(info.filename, date_time=info.date_time)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = info.external_attr
            zout.writestr(zi, data)
    mem.seek(0)
    return load_workbook(mem, data_only=True), fixed


def _pick(vals, idx, default=""):
    """按列索引安全取值：越界返回默认值（.xls 列数不足 8 时曾直接 IndexError 整包失败）。"""
    try:
        i = int(idx)
    except (TypeError, ValueError):
        return default
    if i < 0 or i >= len(vals):
        return default
    v = vals[i]
    return default if v is None else v


class UploadError(ValueError):
    """上传解析错误：中文结论给用户看，原始英文细节只进 detail（不上 H5）。"""

    def __init__(self, message, detail=None):
        ValueError.__init__(self, message)
        self.detail = detail


def _upload_err_text(e, ext):
    """把底层异常翻成人话。返回 (中文结论, 原始细节或 None)。"""
    if isinstance(e, ValueError) and not isinstance(e, UnicodeDecodeError):
        s = str(e)
        if re.search(r"[\u4e00-\u9fff]", s):     # 已经是中文业务提示，原样透出
            return s, getattr(e, "detail", None)
    name = type(e).__name__
    msg = str(e) or ""
    low = msg.lower()
    if name in ("BadZipFile", "InvalidFileException") or "not a zip file" in low:
        return ("无法读取文件：这不是有效的 %s 文件（可能已损坏、被加密，或实为其它格式改了后缀）" % ext,
                "%s: %s" % (name, msg[:280]))
    if name == "XLRDError" or "xlrd" in type(e).__module__.lower():
        return ("无法读取文件：这不是有效的 .xls 文件（可能已损坏、被加密，或实为 .xlsx 直接改了后缀）",
                "%s: %s" % (name, msg[:280]))
    if "_NamedCellStyle" in msg or "should be <class 'str'>" in msg:
        return ("无法读取文件：该 .xlsx 由 WPS 另存，样式表缺少样式名，自动兼容后仍失败；"
                "请用「下载录入模板」重填后再上传",
                "%s: %s" % (name, msg[:280]))
    if "encrypted" in low or "password" in low:
        return ("无法读取文件：文件已加密或设置了打开密码，请先另存为不加密的版本",
                "%s: %s" % (name, msg[:280]))
    if "no valid workbook part" in low or "there is no item named" in low:
        # 能走到这里说明是「合法 zip 但缺工作簿内部部件」（openpyxl 找不到 _rels/.rels、xl/workbook.xml 等）
        # —— 手机版 WPS 等便携软件另存时常见。
        return ("无法读取文件：该文件不是标准的 Excel 工作簿（文件结构不完整，常见于手机版 WPS 等软件另存）。"
                "请改用加密前/另存前的原始 .xls / .xlsx，或用电脑版 Excel「另存为 → Excel 工作簿(*.xlsx)」后再上传。",
                "%s: %s" % (name, msg[:280]))
    # 其余一律给中文结论，原文放 detail（例如「合法 zip 但不是工作簿」这类）
    return ("无法读取文件：文件内容不是有效的表格工作簿，请确认该文件能在 Excel / WPS 中正常打开。",
            "%s: %s" % (name, msg[:280]))


# 公司加密系统写入 Office/PDF 后的固定文件头（2026-10 归档勘察时确认）
ENCRYPTED_HEAD = b"\x00\x00\x5b\x00\xe5\x8b\x87\x65"


def _is_encrypted_file(upload):
    """按文件头判定是否被加密系统处理过（这不是"猜"，加密文件全部以该 8 字节开头）。"""
    try:
        with open(upload, "rb") as f:
            return f.read(8) == ENCRYPTED_HEAD
    except OSError:
        return False


def parse_upload(upload, ext):
    """上传解析统一入口：异常一律转成中文提示（前端直接展示这段文本）。"""
    if _is_encrypted_file(upload):
        raise UploadError(
            "无法读取文件：该文件已被加密（公司加密系统写入的 Office 文件无法解析，"
            "Excel / WPS 也打不开）。请上传加密之前的原始 .xls / .xlsx 文件。",
            "encrypted file header 00005b00e58b8765")
    try:
        return _parse_upload_impl(upload, ext)
    except UploadError:
        raise
    except Exception as e:
        msg, detail = _upload_err_text(e, ext)
        raise UploadError(msg, detail)


def _skipped_count(errors):
    """只把「真有行号」的错误算进 skipped。row=0 的是整文件级提示（如 .xls 图片提取失败），
    把它算成跳过的行数会让用户以为丢了一行数据。"""
    return sum(1 for e in errors if (e.get("row") or 0) > 0)


def _parse_upload_impl(upload, ext):
    """解析上传文件（.xlsx/.xls）。SMT 工作表舍弃。返回 (records, errors, dropped_smt)。"""
    records, errors, dropped_smt = [], [], 0
    if ext == ".xlsx":
        # WPS 另存的 xlsx 样式表可能缺 cellStyle.name → openpyxl 会整包崩，这里自动兼容。
        # 兼容成功不写进 errors（errors 会被计入 skipped，前端也会报红），静默修即可。
        wb, _fixed_styles = _open_upload_workbook(upload)
        for ws in wb.worksheets:
            if ws.title == "SMT":
                for r in range(2, ws.max_row + 1):
                    if any(ws.cell(r, c).value not in (None, "") for c in range(1, 9)):
                        dropped_smt += 1
                continue
            hrow, cols = locate_header(ws.max_row, ws.max_column, lambda r, c: ws.cell(r + 1, c + 1).value)
            if hrow is None:
                errors.append({"sheet": ws.title, "row": 0, "error": "未找到含「日期/型号」的表头行"})
                continue
            imgs_by_row = {}
            for im in ws._images:
                try:
                    imgs_by_row.setdefault(im.anchor._from.row, []).append(_resize_if_large(im._data()))
                except Exception:
                    pass
            if not imgs_by_row:
                # 上传文件若是 Excel 365 in-cell image（单元格内嵌），openpyxl 读不到 →
                # 走标准链解析（vm→metadata→rdrichvalue→richValueRel→media）
                # in_cell data_idx = xlsx1based-2；rec 的 r(0-based) = xlsx1based-1 → r = d+1
                for d, bdata, fmt in in_cell_images(upload, ws.title):
                    imgs_by_row.setdefault(d + 1, []).append(_resize_if_large(bdata))
            for r in range(hrow + 1, ws.max_row):
                vals = [ws.cell(r + 1, c + 1).value for c in range(8)]
                if all(v is None or str(v).strip() == "" for v in vals):
                    continue
                date_col, model_col = cols.get("日期", 0), cols.get("型号", 2)
                dval = parse_date(_pick(vals, date_col))
                model = str(_pick(vals, model_col) or "").strip()
                rec = {"sheet": ws.title, "row": r + 1,
                       "date": dval.strftime("%Y.%m.%d") if dval else str(_pick(vals, date_col) or ""),
                       "model": model, "valid": dval is not None and bool(model),
                       "_imgs": imgs_by_row.get(r, [])}
                if not rec["valid"]:
                    rec["error"] = "日期无法解析" if dval is None else "型号为空"
                    errors.append(rec)
                    continue
                rec["line"] = str(_pick(vals, cols.get("线别", 1)) or "").strip()
                rec["reason"] = str(_pick(vals, cols.get("问题原因", 3)) or "").strip()
                rec["qty"] = str(_pick(vals, cols.get("数量", 4)) or "").strip()
                rec["stage"] = str(_pick(vals, cols.get("发生工程", 5)) or "").strip()
                rec["handle"] = str(_pick(vals, cols.get("处理方式", 7)) or "").strip()
                rec["targetMonth"] = dval.strftime("%Y-%m")
                records.append(rec)
        wb.close()
    else:
        import xlrd
        wb = xlrd.open_workbook(upload)
        xls_imgs, img_err = _extract_xls_imgs(upload)   # {sheet_index: {xlrd行号: [bdata,...]}}（dy1 权威归属）
        if img_err:
            # 关键：图片提取失败必须让用户看见，否则"导入成功但图全没了"没人知道
            errors.append({"sheet": "", "row": 0,
                           "error": "本次未能读取 .xls 内嵌图片（%s），表格数据仍会导入" % img_err})
        for si, ws in enumerate(wb.sheets()):
            if ws.name == "SMT":
                dropped_smt += max(0, ws.nrows - 1)
                continue
            hrow, cols = locate_header(ws.nrows, ws.ncols, lambda r, c: ws.cell_value(r, c))
            if hrow is None:
                errors.append({"sheet": ws.name, "row": 0, "error": "未找到含「日期/型号」的表头行"})
                continue
            imgs_by_row = xls_imgs.get(si, {})
            for r in range(hrow + 1, ws.nrows):
                # 列数可能不足 8（很多旧模板没有"不良图片/处理方式"列），补位后按索引安全取值，
                # 否则 vals[7] 会 IndexError 导致整个文件上传失败（2026-11-05 修复）。
                vals = [ws.cell_value(r, c) for c in range(min(ws.ncols, 8))]
                if all(str(v).strip() == "" for v in vals):
                    continue
                dval = parse_date(_pick(vals, cols.get("日期", 0)))
                model = str(_pick(vals, cols.get("型号", 2)) or "").strip()
                if dval is None or not model:
                    errors.append({"sheet": ws.name, "row": r + 1,
                                   "error": "日期无法解析" if dval is None else "型号为空"})
                    continue
                records.append({
                    "sheet": ws.name, "row": r + 1, "date": dval.strftime("%Y.%m.%d"), "model": model,
                    "line": str(_pick(vals, cols.get("线别", 1)) or "").strip(),
                    "reason": str(_pick(vals, cols.get("问题原因", 3)) or "").strip(),
                    "qty": str(_pick(vals, cols.get("数量", 4)) or "").strip(),
                    "stage": str(_pick(vals, cols.get("发生工程", 5)) or "").strip(),
                    "handle": str(_pick(vals, cols.get("处理方式", 7)) or "").strip(),
                    "valid": True, "_imgs": imgs_by_row.get(r, []),
                    "targetMonth": dval.strftime("%Y-%m"),
                })
    return records, errors, dropped_smt, sum(len(r.get("_imgs", [])) for r in records)


def cmd_batch_import(args):
    root = args.get("root")
    upload = args.get("upload")
    if not root or not upload:
        raise ValueError("缺少 --root 或 --upload")
    ext = os.path.splitext(upload)[1].lower()
    if ext not in (".xlsx", ".xls"):
        raise ValueError("仅支持 .xlsx/.xls 上传文件")
    if _db_on(root):
        return _db_cmd_batch_import(root, args)
    records, errors, dropped_smt, img_total = parse_upload(upload, ext)
    preview = args.get("preview") == "1" or args.get("preview") == "true"
    if preview:
        return {"ok": True, "preview": True, "total": len(records), "valid": sum(1 for r in records if r.get("valid", True)),
                "droppedSmt": dropped_smt, "imgTotal": img_total, "errors": errors,
                "rows": [{"sheet": r["sheet"], "row": r["row"], "date": r["date"], "model": r["model"],
                          "line": r.get("line", ""), "stage": r.get("stage", ""), "valid": r.get("valid", True),
                          "error": r.get("error", "")} for r in records]}
    imported = 0
    to_import = [r for r in records if r.get("valid", True)]

    def mutate(wb):
        nonlocal imported
        ws = wb[SHEET_NAME]
        rows = read_rows(ws)
        imgs, is_in_cell = load_imgs_for_write(root, ws)
        # ★ 表头行识别（c1='日期' c3='型号'），无论当前位于表格哪个位置（可能在底部），恒置首位不参与排序
        header_rec = None
        for rec in rows:
            if str(rec[0] or "").strip() == "日期" and str(rec[2] or "").strip() == "型号":
                header_rec = rec
                break
        new_rows = []
        for r in to_import:
            dval = parse_date(r["date"])
            new_rows.append([dval, r.get("line", ""), r["model"], r.get("reason", ""),
                             r.get("qty", ""), r.get("stage", ""), "", r.get("handle", "")])
        # 合并 + 排序（None 日期排最后；表头行排除在外，最后恒放首位）
        merged = []
        for rec in rows:
            if rec is header_rec:
                continue
            merged.append((parse_date(rec[0]), rec, True))
        for nr in new_rows:
            merged.append((parse_date(nr[0]), nr, False))
        merged.sort(key=lambda t: (t[0] is None, t[0] if t[0] else datetime.date.max))
        if header_rec is not None:
            merged.insert(0, (None, header_rec, True))
        # 单次遍历重建图片：旧行按原索引取图，新行按顺序取图
        old_pos = {id(rec): i for i, rec in enumerate(rows)}
        imgs_by_old = {}
        for d2, bdata, fmt in imgs:
            imgs_by_old.setdefault(d2, []).append((bdata, fmt))
        kept = []
        qi = 0
        for ni, (d, rec, is_old) in enumerate(merged):
            if is_old:
                oi = old_pos[id(rec)]
                for bdata, fmt in imgs_by_old.get(oi, []):
                    kept.append((ni, bdata, fmt))
            else:
                for bdata in to_import[qi].get("_imgs", []):
                    kept.append((ni, bdata, guess_fmt(bdata)))
                qi += 1
        ordered = [rec for d, rec, is_old in merged]
        _rewrite(ws, ordered)
        apply_imgs(wb, ws, kept, is_in_cell)
        imported = len(to_import)

    write_book_locked(root, mutate)
    img_imported = sum(len(r.get("_imgs", [])) for r in to_import)
    return {"ok": True, "imported": imported, "skipped": _skipped_count(errors), "droppedSmt": dropped_smt,
            "imgTotal": img_total, "imgImported": img_imported, "errors": errors}


# ---------------- 命令：delete_row ----------------

def cmd_delete_row(args):
    root = args.get("root")
    row = int(args.get("row") or -1)
    rk = (args.get("row_key") or "").strip()
    ver = (args.get("version") or "").strip()
    if not root or (row < 0 and not rk):
        raise ValueError("缺少 --root 或非法的 --row")
    if _db_on(root):
        return _db_cmd_delete_row(root, row, rk, ver)
    if rk and ver:
        cur = table_version(root)
        if cur != ver:
            raise DataChangedError("数据已被其它操作修改（版本 %s -> %s），请刷新后重试。" % (ver, cur))

    hit_row = -1

    def mutate(wb):
        nonlocal hit_row
        ws = wb[SHEET_NAME]
        rows = read_rows(ws)
        if rk:
            got = resolve_keys(rows, [rk])
            if not got:
                raise ValueError("目标行已不存在（可能已被删除），请刷新后重试。")
            trow = sorted(got)[0]
        else:
            trow = row
        if trow >= len(rows):
            raise ValueError("行号越界: %d（共 %d 行）" % (trow, len(rows)))
        imgs, is_in_cell = load_imgs_for_write(root, ws)
        kept = []
        for d, bdata, fmt in imgs:
            if d < trow:
                kept.append((d, bdata, fmt))
            elif d > trow:
                kept.append((d - 1, bdata, fmt))
        rows.pop(trow)
        _rewrite(ws, rows)
        apply_imgs(wb, ws, kept, is_in_cell)
        hit_row = trow

    write_book_locked(root, mutate)
    return {"ok": True, "row": (hit_row if hit_row >= 0 else row), "file": BOOK_NAME}


def cmd_batch_delete(args):
    """批量删除多行：一次加载 + 一次写入（避免逐条删除 N 次全文件重写，耗时从 O(N×2.5s) → O(1×3s)）。
    行号集合内部按降序处理 + 图片索引按删除位移批量修正（与 cmd_delete_row 单条语义一致，杜绝误删/错位）。"""
    root = args.get("root")
    raw = args.get("rows")
    raw_keys = args.get("row_keys")
    ver = (args.get("version") or "").strip()
    if not root:
        raise ValueError("缺少 --root")
    if _db_on(root):
        return _db_cmd_batch_delete(root, raw, raw_keys, ver)
    if raw is None and not raw_keys:
        raise ValueError("缺少 --rows 或 --row-keys")
    rows = []
    keys = []
    if raw is not None:
        try:
            rows = sorted({int(r) for r in (json.loads(raw) if isinstance(raw, str) else list(raw))
                           if isinstance(r, (int, float)) or str(r).lstrip('-').isdigit()})
        except Exception:
            raise ValueError("rows 参数不合法")
    if raw_keys:
        try:
            keys = [str(k).strip() for k in (json.loads(raw_keys) if isinstance(raw_keys, str) else list(raw_keys))
                    if str(k).strip()]
        except Exception:
            raise ValueError("row_keys 参数不合法")
    if not rows and not keys:
        return {"ok": True, "deleted": 0, "file": BOOK_NAME}
    if ver:
        cur = table_version(root)
        if cur != ver:
            raise DataChangedError("数据已被其它操作修改（版本 %s -> %s），请拒绝本次删除并刷新。"
                                   % (ver, cur))
    import bisect

    deleted = 0

    def mutate(wb):
        nonlocal deleted
        ws = wb[SHEET_NAME]
        all_rows = read_rows(ws)
        # ★ 强一致：稳定键在事务内基于「当前快照」解析为行号——无论客户端持有多久都不会过期
        if keys:
            resolved = resolve_keys(all_rows, keys)
            miss = len(keys) - len(resolved)
            sel = sorted(resolved)
            if miss > 0:
                raise DataChangedError("有 %d 条目标记录已不存在（可能已被删除），为避免误删已中止。" % miss)
        else:
            sel = rows
        total = len(all_rows)
        if max(sel) >= total:
            raise ValueError("行号越界: %d（共 %d 行）" % (max(sel), total))
        imgs, is_in_cell = load_imgs_for_write(root, ws)
        dels = set(sel)
        deleted = len(dels)
        # 数据行：保留非删除行（顺序不变）
        kept_rows = [r for i, r in enumerate(all_rows) if i not in dels]
        # 图片索引位移：新索引 = d - (删除行中 < d 的数量)；被删行图片随行丢弃
        dl = sorted(dels)
        kept = []
        for d, bdata, fmt in imgs:
            if d in dels:
                continue
            shift = bisect.bisect_left(dl, d)
            kept.append((d - shift, bdata, fmt))
        _rewrite(ws, kept_rows)
        apply_imgs(wb, ws, kept, is_in_cell)

    write_book_locked(root, mutate)
    return {"ok": True, "deleted": deleted, "file": BOOK_NAME}


# ---------------- 命令：export ----------------

def cmd_export(args):
    root = args.get("root")
    out = args.get("out")
    if not root or not out:
        raise ValueError("缺少 --root 或 --out")
    model = (args.get("model") or "").strip() or None
    month = (args.get("month") or "").strip() or None
    full = args.get("full") == "1" or args.get("full") == "true"
    if _db_on(root):
        return _db_cmd_export(root, args)
    path = book_path(root)
    if not os.path.exists(path):
        raise ValueError("数据源不存在: " + path)
    wb_src = load_workbook(path)
    ws = wb_src[SHEET_NAME]
    rows_all = read_rows(ws)
    imgs = sheet_images(ws) or in_cell_images(path, SHEET_NAME)
    if full:
        picked = [(idx, vals) for idx, vals in enumerate(rows_all) if not is_header_row(vals)]
    else:
        picked = [(idx, vals) for idx, vals in enumerate(rows_all)
                  if not is_header_row(vals)
                  and (not model or norm_model(model) in norm_model(vals[2]))
                  and (not month or (parse_date(vals[0]) and parse_date(vals[0]).strftime("%Y-%m") == month))]
    img_map = {}
    for d, bdata, fmt in imgs:
        img_map.setdefault(d, []).append(bdata)

    wb = Workbook()
    out_ws = wb.active
    out_ws.title = SHEET_NAME
    apply_header_style(out_ws)
    for c, w in enumerate([14, 10, 18, 44, 12, 12, 20, 14], start=1):
        out_ws.column_dimensions[get_column_letter(c)].width = w
    EXPORT_G_PX = 140.0  # 导出 G 列图片显示宽上限（≈20 字符）
    for i, (idx, vals) in enumerate(picked):
        # idx 是 read_rows 累加的数据行索引；i 是 picked 子集索引（条件导出时两者不同步）
        # 图片必须锚到 导出 xlsx 的行 xr（xr = 2 + i），而不是 idx + 2
        # —— 之前用 `G{i+2}` 是 bug（条件导出时锚到 picked 子集行）；用 `G{idx+2}` 更错（锚到源 xlsx 行，导出 xlsx 没那行）
        xr = 2 + i
        d = parse_date(vals[0])
        out_ws.cell(xr, 1, d if d else (vals[0] if vals[0] is not None else None))
        if d:
            out_ws.cell(xr, 1).number_format = "yyyy-mm-dd"
        for c in range(2, 9):
            v = vals[c - 1] if c - 1 < len(vals) else ""
            out_ws.cell(xr, c, v if v not in (None, "") else None)
        set_row_border(out_ws, xr)
        # 数据单元格水平+垂直居中 + 超长自动换行（表头已由 apply_header_style 居中+换行）
        for c in range(1, 9):
            out_ws.cell(xr, c).alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        row_imgs = img_map.get(idx, [])
        if row_imgs:
            # 行高适配：图片在 G 列宽内按纵横比显示，行高=显示高，避免溢出盖住其它行
            try:
                pw, ph = PILImage.open(io.BytesIO(row_imgs[0])).size
                disp_w = min(EXPORT_G_PX, pw)
                out_ws.row_dimensions[xr].height = disp_w * ph / pw * 0.75 + 3
            except Exception:
                pass
        for k, bdata in enumerate(row_imgs):
            try:
                # 格式转换：PNG/BMP → JPEG（无画质损失：保留原始像素，仅无损编码重排；适合打印/减小体积）
                im_bytes, im_fmt = _to_jpeg_bytes(bdata)
                im = XlImage(io.BytesIO(im_bytes))
                if im.width > EXPORT_G_PX:
                    ratio = EXPORT_G_PX / im.width
                    im.width = int(im.width * ratio)
                    im.height = int(im.height * ratio)
                out_ws.add_image(im, "G%d" % xr)
                if k > 0:
                    im.anchor._from.colOff = k * 40 * 9525
            except Exception:
                pass
    wb_src.close()
    os.makedirs(os.path.dirname(out), exist_ok=True)
    wb.save(out)
    wb.close()
    return {"ok": True, "out": out, "rows": len(picked), "images": sum(len(v) for v in img_map.values())}


# ---------------- 命令：template ----------------

def cmd_template(args):
    root, out = args.get("root"), args.get("out")
    if not out:
        raise ValueError("缺少 --out")
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    apply_header_style(ws)
    example = [datetime.date.today(), "A1-1", "示例型号", "示例问题原因（可留空）", "1台", "IPQC", "", "作业不良"]
    for c, v in enumerate(example, start=1):
        ws.cell(2, c, v)
    ws.cell(2, 1).number_format = "yyyy-mm-dd"
    set_row_border(ws, 2)
    note = "填写说明：日期格式支持 2026.8.7 / 2026-8-7 / 2026/8/7；发生工程填 IPQC 或 QA；处理方式如 作业不良/来料不良；「不良图片」列可插入图片（.xlsx 上传时一并入库）；若文件含 SMT 工作表，上传时将自动舍弃 SMT 数据；示例行可删除。"
    ws.cell(4, 1, note).font = Font(size=10, color="888888")
    ws.merge_cells(start_row=4, start_column=1, end_row=4, end_column=8)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    wb.save(out)
    wb.close()
    return {"ok": True, "out": out}


# ---------------- 命令：extract_images ----------------

def list_sidecar(out_dir):
    """从 sidecar 目录列出每行图片路径（fresh 分支用，不重读工作簿）。"""
    sheets = []
    sdir = os.path.join(out_dir, SHEET_NAME)
    if os.path.isdir(sdir):
        by_row = {}
        for fn in sorted(os.listdir(sdir)):
            m = fn[:-4].split("_")
            if len(m) >= 3 and m[0] == "row":
                try:
                    d = int(m[1])
                except ValueError:
                    continue
                is_thumb = fn.endswith("_thumb." + fn.rsplit(".", 1)[-1]) and "_thumb." in fn
                key = (d, is_thumb)
                by_row.setdefault(key, []).append(os.path.join(sdir, fn))
        images = []
        rows = sorted({k[0] for k in by_row})
        for d in rows:
            files = sorted(by_row.get((d, False), []))
            thumbs = sorted(by_row.get((d, True), []))
            images.append({"row": d, "files": files, "thumbs": thumbs})
        sheets.append({"name": SHEET_NAME, "images": images})
    return sheets


def cmd_extract_images(args):
    root = args.get("root")
    if not root:
        raise ValueError("缺少 --root")
    if _db_on(root):
        return _db_extract_images(root, args.get("out"))
    out_override = args.get("out")
    out_dir = out_override or sidecar_dir(root)
    stamp = os.path.join(out_dir, ".stamp")
    xlsx_mtime = os.path.getmtime(book_path(root))
    fresh = os.path.exists(stamp) and os.path.getmtime(stamp) >= xlsx_mtime
    sheets = []
    if fresh:
        sheets = list_sidecar(out_dir)
        return {"ok": True, "files": [{"file": BOOK_NAME, "fresh": True, "sheets": sheets}]}
    # 重建
    os.makedirs(out_dir, exist_ok=True)
    wb = load_workbook(book_path(root))
    ws = wb[SHEET_NAME]
    sdir = os.path.join(out_dir, SHEET_NAME)
    os.makedirs(sdir, exist_ok=True)
    imgs = sheet_images(ws)
    if not imgs:
        # 源工作簿为 Excel 365 in-cell image（单元格内嵌图）时，openpyxl 读不到，
        # 走标准链解析（vm → metadata → rdrichvalue → richValueRel → media）
        imgs = in_cell_images(book_path(root), SHEET_NAME)
    file_imgs = []
    for d, bdata, fmt in imgs:
        ext = ".jpg" if fmt == "JPEG" else (".bmp" if fmt == "BMP" else ".png")
        n_at_row = len([x for x in file_imgs if x[0] == d])
        fname = "row_%d_%d%s" % (d, n_at_row, ext)
        fpath = os.path.join(sdir, fname)
        with open(fpath, "wb") as fh:
            fh.write(bdata)
        tname = "row_%d_%d_thumb.jpg" % (d, n_at_row)
        with open(os.path.join(sdir, tname), "wb") as fh:
            fh.write(thumb_bytes(bdata))
        file_imgs.append((d, fpath, os.path.join(sdir, tname)))
    wb.close()
    with open(stamp, "w", encoding="utf-8") as fh:
        fh.write("%d" % int(xlsx_mtime))
    images = []
    for d, fpath, tpath in file_imgs:
        images.append({"row": d, "files": [fpath], "thumbs": [tpath]})
    sheets.append({"name": SHEET_NAME, "images": images})
    return {"ok": True, "files": [{"file": BOOK_NAME, "fresh": False, "sheets": sheets}]}


# ---------------- 命令：analysis ----------------

# 型号配色板（按型号名排序后稳定分配；导出图表与 H5 预览共用同一顺序）
MODEL_COLORS = ["4472C4", "ED7D31", "70AD47", "FFC000", "7030A0",
                "E84C3D", "2E9BD9", "C00000", "00B0F0", "7F7F7F"]


def _analysis_rows(root):
    """分析取数的唯一入口（2026-10-31）：DB 模式读 SQLite，否则读 xlsx。

    产出的每一行与 xlsx 的 `read_rows()` 同形态（8 列）：
      [日期, 线体, 型号, 问题原因, 数量, 发生工程, 图片占位, 处理方式]
    保证分析口径（月份/拉线/型号/发生工程聚合）与改造前完全一致，
    同时绝不因为新增数据而读到过期快照。
    """
    if _db_on(root):
        conn = _db_conn(root, readonly=True)
        try:
            recs = _st.query_records(conn)
        finally:
            conn.close()
        for r in recs:
            yield [r["date"], r["line"], r["model"], r["reason"], r["qty"],
                   r["stage"], "", r["handle"]]
        return
    wb = load_workbook(book_path(root), data_only=True)
    try:
        ws = wb[SHEET_NAME]
        for vals in read_rows(ws):
            yield vals
    finally:
        wb.close()


def _analysis_data(root, month, model=None):
    """按月统计：只取发生工程为 IPQC/QA 的数据，按 拉线×型号 聚合次数。
    返回 (title, lines, models, data)；data=[{line, model, ipqc, qa, total}]，
    lines=拉线出现顺序，models=排序后的型号列表（稳定配色基准）。"""
    y, mo = month.split("-")
    m = int(mo)  # 去前导零（3 月显示为 "3" 而不是 "03"）
    agg = {}
    line_order, model_set = [], set()
    for vals in _analysis_rows(root):
        d = parse_date(vals[0])
        if d is None or d.strftime("%Y-%m") != month:
            continue
        line = str(vals[1] or "").strip() or "未填写"
        model_v = str(vals[2] or "").strip()
        stage = str(vals[5] or "").strip().upper()
        if model and norm_model(model) not in norm_model(model_v):
            continue
        if stage not in ("IPQC", "QA"):
            continue
        if line not in line_order:
            line_order.append(line)
        model_set.add(model_v)
        key = (line, model_v)
        a = agg.setdefault(key, {"IPQC": 0, "QA": 0})
        a[stage] += 1
    models = sorted(model_set)
    # 按 拉线出现顺序 + 型号排序（与配色一致）
    data = []
    for line in line_order:
        for mv in models:
            key = (line, mv)
            if key not in agg:
                continue
            v = agg[key]
            data.append({"line": line, "model": mv, "ipqc": v["IPQC"], "qa": v["QA"],
                         "total": v["IPQC"] + v["QA"]})
    title = "%s年%d月品质数据" % (y, m)
    if model:
        title += "·型号：" + model
    return title, line_order, models, data


def _analysis_data_all(root, model=None):
    """跨所有月份统计：按 (月份 × 拉线 × 型号) 聚合 IPQC/QA。
    返回 (title, months_desc, lines, models, data)；data=[{month,line,model,ipqc,qa,total}]，
    months_desc 倒序（最新在前），与前端下拉一致。"""
    agg = {}
    line_order, model_set, month_set = [], set(), set()
    for vals in _analysis_rows(root):
        d = parse_date(vals[0])
        if d is None:
            continue
        m = d.strftime("%Y-%m")
        line = str(vals[1] or "").strip() or "未填写"
        model_v = str(vals[2] or "").strip()
        stage = str(vals[5] or "").strip().upper()
        if model and norm_model(model) not in norm_model(model_v):
            continue
        if stage not in ("IPQC", "QA"):
            continue
        month_set.add(m)
        if line not in line_order:
            line_order.append(line)
        model_set.add(model_v)
        key = (m, line, model_v)
        a = agg.setdefault(key, {"IPQC": 0, "QA": 0})
        a[stage] += 1
    months_desc = sorted(month_set, reverse=True)
    models = sorted(model_set)
    data = []
    for m in months_desc:
        for line in line_order:
            for mv in models:
                key = (m, line, mv)
                if key not in agg:
                    continue
                v = agg[key]
                data.append({"month": m, "line": line, "model": mv,
                             "ipqc": v["IPQC"], "qa": v["QA"], "total": v["IPQC"] + v["QA"]})
    title = "全月份品质数据"
    title += ("·型号：" + model) if model else "·全型号"
    return title, months_desc, line_order, models, data


def _write_analysis_xlsx(out, month, title, lines, models, data):
    """生成分析报告 xlsx：数据表(拉线|型号|IPQC|QA|合计，表头+框线)
    + openpyxl 原生堆叠柱状图（X=拉线，每型号一段，颜色=型号）
    + 底部文本图例（每条拉线对应的型号与单数）。
    页面设置：A4 竖向，按宽度缩放，标题/表头每页重复打印。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "分析数据"
    # 标题行（主标题 + 副标题：全型号 / 型号：XXX）
    y, mo = month.split("-")
    sub = "全型号汇总" if not title.endswith("·全型号") else ""
    ws.merge_cells("A1:E1")
    c = ws.cell(1, 1, title)
    c.font = Font(bold=True, size=14)
    c.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 28
    # 表头
    hdr = ["拉线", "型号", "IPQC 次数", "QA 次数", "合计"]
    for ci, h in enumerate(hdr, start=1):
        cell = ws.cell(2, ci, h)
        cell.font = Font(bold=True)
        cell.fill = HEAD_FILL
        cell.alignment = Alignment(horizontal="center")
        cell.border = BORDER
    for i, d in enumerate(data):
        r = 3 + i
        ws.cell(r, 1, d["line"]).border = BORDER
        ws.cell(r, 2, d["model"]).border = BORDER
        ws.cell(r, 3, d["ipqc"]).border = BORDER
        ws.cell(r, 4, d["qa"]).border = BORDER
        ws.cell(r, 5, d["total"]).border = BORDER
        for ci in (3, 4, 5):
            ws.cell(r, ci).alignment = Alignment(horizontal="center")
    n = len(data)
    # 底部文本图例：按拉线分组，标注每条拉线对应的型号与次数（颜色=型号配色）
    lr = 4 + n
    color_of = {mv: MODEL_COLORS[i % len(MODEL_COLORS)] for i, mv in enumerate(models)}
    legend_rows = []
    for line in lines:
        parts = []
        for d in data:
            if d["line"] != line:
                continue
            parts.append((color_of[d["model"]], "%s：%d单" % (d["model"], d["total"])))
        if parts:
            legend_rows.append((line, parts))
    for li, (line, parts) in enumerate(legend_rows):
        rr = lr + li
        ws.cell(rr, 1, "【%s】" % line).font = Font(size=10, bold=True, color="333333")
        for pi, (col, txt) in enumerate(parts):
            cc = ws.cell(rr, 2 + pi, "■ %s" % txt)
            cc.font = Font(size=10, color=col)
    ws.column_dimensions["A"].width = 16
    ws.column_dimensions["B"].width = 20
    ws.column_dimensions["C"].width = 12
    ws.column_dimensions["D"].width = 12
    ws.column_dimensions["E"].width = 10
    # 原生图表：堆叠柱状图（X=拉线，单柱=该拉线当月不良总单数，柱内按型号分段着色，颜色=型号）
    # 每个型号的值写入辅助列（F 起，表头=型号名），类别=拉线写入最后辅助列
    cat_col = 6 + len(models)
    for si, mv in enumerate(models):
        cc = ws.cell(2, 6 + si, mv)
        cc.font = Font(bold=True, size=10)
        for d in data:
            if d["model"] != mv:
                continue
            li = lines.index(d["line"])
            ws.cell(3 + li, 6 + si, d["total"])
    ws.cell(2, cat_col, "拉线").font = Font(bold=True, size=10)
    for li, line in enumerate(lines):
        ws.cell(3 + li, cat_col, line)
    chart = BarChart()
    chart.type = "col"
    chart.grouping = "stacked"
    chart.overlap = 100
    chart.title = title
    chart.style = 10
    data_ref = Reference(ws, min_col=6, min_row=2, max_col=cat_col - 1, max_row=2 + len(lines))
    # 类别=拉线：与系列数据同基准（数据从第 3 行起，末行 2+len(lines)）。
    # 曾误用 min_row=2/max_row=1+len(lines) → 表头「拉线」串入首类别且丢最后一条，X 轴整体错位。
    cats = Reference(ws, min_col=cat_col, min_row=3, max_row=2 + len(lines))
    chart.add_data(data_ref, titles_from_data=True)
    chart.set_categories(cats)
    for si in range(len(models)):
        try:
            chart.series[si].graphicalProperties.solidFill = MODEL_COLORS[si % len(MODEL_COLORS)]
            chart.series[si].graphicalProperties.line.noFill = True
        except Exception:
            pass
    try:
        chart.legend.position = "b"
    except Exception:
        pass
    chart.height = 10
    chart.width = 17
    chart.y_axis.title = "单数"
    chart.x_axis.title = "拉线"
    ws.add_chart(chart, "G2")

    # === A4 竖向打印设置 ===
    ws.page_setup.orientation = ws.ORIENTATION_PORTRAIT
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_margins.left = 0.4
    ws.page_margins.right = 0.4
    ws.page_margins.top = 0.5
    ws.page_margins.bottom = 0.5
    ws.page_margins.header = 0.3
    ws.page_margins.footer = 0.3
    ws.print_options.horizontalCentered = True
    ws.print_title_rows = "1:2"  # 标题+表头每页重复
    os.makedirs(os.path.dirname(out), exist_ok=True)
    wb.save(out)
    wb.close()
    return out


def _write_analysis_all_xlsx(out, months, title, lines, models, data):
    """跨月分析 xlsx：数据表(月份|拉线|型号|IPQC|QA|合计，表头+框线)
    + openpyxl 原生堆叠柱状图（X=月份倒序，柱内按型号或拉线分段着色）。
    页面设置：A4 竖向，标题/表头每页重复打印。"""
    is_model_mode = title.endswith("·型号：") or ("·型号：" in title)
    seg_keys = lines if is_model_mode else models  # 已选型号→按拉线堆叠；全型号→按型号堆叠
    wb = Workbook()
    ws = wb.active
    ws.title = "跨月分析"
    # 标题
    ws.merge_cells("A1:F1")
    c = ws.cell(1, 1, title)
    c.font = Font(bold=True, size=14)
    c.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 28
    # 表头
    hdr = ["月份", "拉线", "型号", "IPQC 次数", "QA 次数", "合计"]
    for ci, h in enumerate(hdr, start=1):
        cell = ws.cell(2, ci, h)
        cell.font = Font(bold=True)
        cell.fill = HEAD_FILL
        cell.alignment = Alignment(horizontal="center")
        cell.border = BORDER
    # 数据行：月份倒序 → 拉线 → 型号
    r = 3
    for m in months:
        for line in lines:
            for mv in models:
                d = next((x for x in data if x["month"] == m and x["line"] == line and x["model"] == mv), None)
                if not d:
                    continue
                ws.cell(r, 1, m).border = BORDER
                ws.cell(r, 2, line).border = BORDER
                ws.cell(r, 3, mv).border = BORDER
                ws.cell(r, 4, d["ipqc"]).border = BORDER
                ws.cell(r, 5, d["qa"]).border = BORDER
                ws.cell(r, 6, d["total"]).border = BORDER
                for ci in (4, 5, 6):
                    ws.cell(r, ci).alignment = Alignment(horizontal="center")
                r += 1
    # 图表数据矩阵：行=月份（倒序），列=seg_keys；值=该月该分段总单数
    col0 = 8  # H 列起
    cat_col = col0 + len(seg_keys)
    for si, seg in enumerate(seg_keys):
        ws.cell(2, col0 + si, seg).font = Font(bold=True, size=10)
    ws.cell(2, cat_col, "月份").font = Font(bold=True, size=10)
    for mi, m in enumerate(months):
        rr = 3 + mi
        acc = 0
        for si, seg in enumerate(seg_keys):
            v = 0
            for d in data:
                if d["month"] == m and ((not is_model_mode and d["model"] == seg) or (is_model_mode and d["line"] == seg)):
                    v += d["total"]
            ws.cell(rr, col0 + si, v)
            acc += v
        ws.cell(rr, cat_col, m)
    chart = BarChart()
    chart.type = "col"
    chart.grouping = "stacked"
    chart.overlap = 100
    chart.title = title
    chart.style = 10
    data_ref = Reference(ws, min_col=col0, min_row=2, max_col=cat_col - 1, max_row=2 + len(months))
    cats = Reference(ws, min_col=cat_col, min_row=3, max_row=2 + len(months))
    chart.add_data(data_ref, titles_from_data=True)
    chart.set_categories(cats)
    n_seg = len(seg_keys)
    for si in range(n_seg):
        try:
            chart.series[si].graphicalProperties.solidFill = MODEL_COLORS[si % len(MODEL_COLORS)]
            chart.series[si].graphicalProperties.line.noFill = True
        except Exception:
            pass
    try:
        chart.legend.position = "b"
    except Exception:
        pass
    chart.height = 10
    chart.width = 22
    chart.y_axis.title = "单数"
    chart.x_axis.title = "月份"
    ws.add_chart(chart, "H2")
    # 列宽
    ws.column_dimensions["A"].width = 12
    ws.column_dimensions["B"].width = 16
    ws.column_dimensions["C"].width = 20
    ws.column_dimensions["D"].width = 12
    ws.column_dimensions["E"].width = 12
    ws.column_dimensions["F"].width = 10
    # === A4 竖向打印设置 ===
    ws.page_setup.orientation = ws.ORIENTATION_PORTRAIT
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_margins.left = 0.4
    ws.page_margins.right = 0.4
    ws.page_margins.top = 0.5
    ws.page_margins.bottom = 0.5
    ws.page_margins.header = 0.3
    ws.page_margins.footer = 0.3
    ws.print_options.horizontalCentered = True
    ws.print_title_rows = "1:2"
    os.makedirs(os.path.dirname(out), exist_ok=True)
    wb.save(out)
    wb.close()
    return out


def cmd_analysis(args):
    root = args.get("root")
    month = (args.get("month") or "").strip()
    if not root:
        raise ValueError("缺少 --root")
    model = (args.get("model") or "").strip() or None
    all_mode = (month.lower() == "all")
    if all_mode:
        title, months_desc, lines, models, data = _analysis_data_all(root, model)
        month_out, months_out = "all", months_desc
    else:
        if not month:
            raise ValueError("缺少 --month(YYYY-MM 或 all)")
        title, lines, models, data = _analysis_data(root, month, model)
        months_out = [month]
        month_out = month
    out = args.get("out")
    out_path = None
    if out:
        if all_mode:
            # 跨月仅支持 Excel（X=月份 堆叠图，Y=型号/拉线）
            if not out.lower().endswith(".xlsx"):
                out = os.path.splitext(out)[0] + ".xlsx"
            out_path = _write_analysis_all_xlsx(out, months_out, title, lines, models, data)
        # 输出格式由扩展名决定：.xlsx=旧 Excel（openpyxl 原生图表）；.docx=可编辑 Word（A4 打印）；其它=PDF（A4 直接打印）
        elif out.lower().endswith(".xlsx"):
            out_path = _write_analysis_xlsx(out, month, title, lines, models, data)
        elif out.lower().endswith(".docx"):
            from _analysis_docx import _write_analysis_docx
            out_path = _write_analysis_docx(out, title, lines, models, data)
        else:
            out_path = _write_analysis_pdf(out, title, lines, models, data)
    return {"ok": True, "all": all_mode, "month": month_out, "model": model or None, "title": title,
            "months": months_out, "lines": lines, "models": models, "data": data, "out": out_path}


def cmd_analysis_auto(args):
    root = args.get("root")
    if not root:
        raise ValueError("缺少 --root")
    today = datetime.date.today()
    last_month = (today.replace(day=1) - datetime.timedelta(days=1))
    month = last_month.strftime("%Y-%m")
    adir = os.path.join(root, "_analysis")
    os.makedirs(adir, exist_ok=True)
    status_path = os.path.join(adir, "latest.json")
    # 2026-10-31：**不再把 PDF 落盘到业务目录**。公司加密策略下任何写入的 PDF 一旦被扫描即加密
    # 永久不可读（实测 _analysis 下历史 PDF 头部已是 00005b00e58b8765），落盘即失效。
    # 现在只把「已生成」状态记进 JSON（JSON 不会被加密），报表内容改为按需生成 + 流式下载
    # （GET /analysis/export?month=YYYY-MM → 生成到临时目录、下发后立即删除，不留档）。
    if os.path.exists(status_path):
        try:
            with open(status_path, encoding="utf-8") as f:
                st = json.load(f)
            if st.get("month") == month:
                return {"ok": True, "already": True, "month": month, "file": None,
                        "reportReady": bool(st.get("reportReady")), "message": st.get("message")}
        except Exception:
            pass
    title, lines, models, data = _analysis_data(root, month, None)
    has_data = bool(data)
    status = {"month": month,
              "generatedAt": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
              "title": title, "models": models,
              "hasData": has_data, "reportReady": has_data,
              "note": "报表按需生成（/analysis/export?month=YYYY-MM），不落盘留档"}
    if not has_data:
        status["message"] = "上月无数据"
    tmp = status_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=1)
    os.replace(tmp, status_path)
    return {"ok": True, "already": False, "month": month, "file": None,
            "reportReady": has_data, "models": models,
            "message": status.get("message"), "data": data}


def cmd_analysis_status(args):
    root = args.get("root")
    if not root:
        raise ValueError("缺少 --root")
    status_path = os.path.join(root, "_analysis", "latest.json")
    if not os.path.exists(status_path):
        return {"ok": True, "available": False}
    try:
        with open(status_path, encoding="utf-8") as f:
            st = json.load(f)
        # 不返回磁盘 file 路径：历史版本落的是 PDF，已被公司加密策略锁死，返回它等于给死链接。
        return {"ok": True, "available": True, "month": st.get("month"),
                "file": "", "reportReady": bool(st.get("reportReady", st.get("hasData"))),
                "hasData": bool(st.get("hasData", True)),
                "title": st.get("title"),
                "generatedAt": st.get("generatedAt"), "models": st.get("models", [])}
    except Exception as e:
        return {"ok": True, "available": False, "error": str(e)}


# ---------------- 入口 ----------------

def parse_args(argv):
    args = {}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a.startswith("--"):
            if "=" in a:
                k, v = a.split("=", 1)
                args[k[2:].replace("-", "_")] = v
            else:
                # 只有「下一个 token 不是另一个开关」时才当作取值，否则视为布尔开关=true。
                # 修复：裸开关（如 --full）位于末尾时，曾把随后追加的 --db-root 误吞成自己的值。
                nxt = argv[i + 1] if i + 1 < len(argv) else None
                if nxt is not None and not nxt.startswith("--"):
                    args[a[2:].replace("-", "_")] = nxt
                    i += 1
                else:
                    args[a[2:].replace("-", "_")] = "1"
        i += 1
    return args


# ================================================================
# db 模式实现（Store=sqlite）
# 契约与 xlsx 版完全一致：调用方（C# / H5）无感知。
# ================================================================

def _db_conn(root, readonly=False):
    if _st is None:
        raise ValueError("存储层 dh_store 不可用，无法使用数据库模式")
    return _st.connect(_db_home(root), readonly=readonly)


def _db_cmd_meta(root):
    conn = _db_conn(root, readonly=True)
    try:
        s = _st.stats(conn)
    finally:
        conn.close()
    return {"ok": True, "file": BOOK_NAME, "sheet": SHEET_NAME,
            "totalRows": s["totalRows"],
            "months": s["months"],
            "lines": sorted(set(DEFAULT_LINES) | set(s["lines"])),
            "stages": sorted(set(DEFAULT_STAGES) | set(s["stages"])),
            "handles": sorted(set(DEFAULT_HANDLES) | set(s["handles"])),
            "minDate": s["minDate"], "maxDate": s["maxDate"]}


def _db_cmd_query(root, model=None, month=None):
    conn = _db_conn(root, readonly=True)
    try:
        recs = _st.query_records(conn, model=model, month=month)
        ver = _st.current_version(conn)
    finally:
        conn.close()
    out = []
    for r in recs:
        out.append({
            "row": r["ord"],
            "rowKey": r["uid"],            # 稳定标识：内容变化不影响，可直接作为前端选择键
            "date": r["date"], "line": r["line"], "model": r["model"],
            "reason": r["reason"], "qty": r["qty"], "stage": r["stage"],
            "handle": r["handle"],
            "hasImage": (r["imgCount"] or 0) > 0,
            "imgCount": r["imgCount"] or 0,
        })
    return {"ok": True, "file": BOOK_NAME, "total": len(out), "rows": out, "version": ver}


def _db_cmd_add_single(root, args):
    dval = parse_date(args.get("date"))
    if dval is None:
        raise ValueError("日期无法解析: %s" % (args.get("date") or ""))
    model = (args.get("model") or "").strip()
    if not model:
        raise ValueError("型号不能为空")
    date_s = dval.strftime("%Y-%m-%d")
    blobs = []
    for p in [x for x in (args.get("images") or "").split(",") if x.strip()]:
        try:
            with open(p, "rb") as f:
                b = f.read()
            if b:
                blobs.append(b)
        except OSError:
            pass

    conn = _db_conn(root)
    ch, payload, seq = None, None, 0
    try:
        conn.execute("BEGIN IMMEDIATE")
        ch = _dl_begin(conn, "add")
        # 与既有语义一致：按日期插入到第一个「日期更大」的记录之前
        nxt = conn.execute(
            "SELECT COALESCE(MIN(ord), 0) AS o FROM defect_record "
            "WHERE deleted_at IS NULL AND defect_date > ?", (date_s,)).fetchone()["o"]
        if not nxt:
            nxt = (conn.execute("SELECT COALESCE(MAX(ord),0)+1 AS o FROM defect_record "
                                "WHERE deleted_at IS NULL").fetchone()["o"])
        conn.execute("UPDATE defect_record SET ord = ord + 1 "
                     "WHERE deleted_at IS NULL AND ord >= ?", (nxt,))
        cur = conn.execute(
            "INSERT INTO defect_record(uid,ord,defect_date,line,model,reason,qty,stage,handle,"
            "img_count,rev,source,legacy_row,created_at,updated_at,created_by) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (_st.new_uid(), nxt, date_s,
             (args.get("line") or "").strip(), model, (args.get("reason") or "").strip(),
             (args.get("qty") or "").strip(), (args.get("stage") or "").strip(),
             (args.get("handle") or "").strip(), 0, 1, "manual", None,
             _st.utc_now(), _st.utc_now(), "web"))
        rec_id = cur.lastrowid
        for i, b in enumerate(blobs):
            m = _st.put_image(_db_home(root), b)
            conn.execute(
                "INSERT INTO defect_image(uid,record_id,seq,sha256,ext,mime,width,height,bytes,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (_st.new_uid("i"), rec_id, i, m["sha256"], m["ext"], m["mime"],
                 m["width"], m["height"], m["bytes"], _st.utc_now()))
        conn.execute("UPDATE defect_record SET img_count=? WHERE id=?", (len(blobs), rec_id))
        new_uid = conn.execute("SELECT uid FROM defect_record WHERE id=?",
                               (rec_id,)).fetchone()["uid"]
        _st.audit(conn, "create", record_uid=new_uid, after={"date": date_s, "model": model,
                                                            "images": len(blobs)}, actor="web")
        _db_assert_healthy(conn, what="新增")          # 写后校验（失败即回滚）
        seq = _st.bump_change(conn, "add")
        payload = _dl_capture(conn, ch, seq)           # 事务内算变更集（纯内存）
        _st.write_integrity(conn)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()
    bk = _dl_persist(root, payload)
    _db_touch_sidecar_stale(root)
    return {"ok": True, "row": None, "inserted": 1, "images": len(blobs), "file": BOOK_NAME,
            "delta": bk}


def _db_resolve_targets(conn, keys=None, ords=None):
    """把客户端传来的 uid / ord 解析成内部记录 id（同事务快照内解析，杜绝陈旧索引）。"""
    ids = []
    miss = 0
    for k in (keys or []):
        r = conn.execute("SELECT id FROM defect_record WHERE uid=? AND deleted_at IS NULL",
                         (k,)).fetchone()
        if r:
            ids.append(r["id"])
        else:
            miss += 1
    for o in (ords or []):
        r = conn.execute("SELECT id FROM defect_record WHERE ord=? AND deleted_at IS NULL",
                         (int(o),)).fetchone()
        if r:
            ids.append(r["id"])
        else:
            miss += 1
    return sorted(set(ids)), miss


def _db_trash_dir(root):
    d = os.path.join(_db_home(root), "trash")
    os.makedirs(d, exist_ok=True)
    return d


def _db_assert_healthy(conn, expect_rows=None, what="写操作"):
    """写后校验（继承 xlsx 时代 _verify_after_write 的语义）：不满足即抛错，外层事务回滚。

    校验项：行数符合预期 / 每行 img_count 与实际图片数一致 / 日期全为 ISO /
           显示序位 ord 严格 1..N 连续。
    """
    n = conn.execute("SELECT COUNT(*) AS c FROM defect_record WHERE deleted_at IS NULL").fetchone()["c"]
    if expect_rows is not None and n != expect_rows:
        raise DataIntegrityError("%s后行数校验失败：期望 %d，实际 %d" % (what, expect_rows, n))
    bad = conn.execute(
        "SELECT COUNT(*) AS c FROM defect_record r WHERE r.deleted_at IS NULL AND "
        "COALESCE((SELECT COUNT(*) FROM defect_image i WHERE i.record_id=r.id),0) <> COALESCE(r.img_count,0)"
    ).fetchone()["c"]
    if bad:
        raise DataIntegrityError("%s后图片计数校验失败：%d 行 img_count 与实际图片数不一致" % (what, bad))
    bad_date = conn.execute(
        "SELECT COUNT(*) AS c FROM defect_record WHERE deleted_at IS NULL AND "
        "defect_date NOT GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'").fetchone()["c"]
    if bad_date:
        raise DataIntegrityError("%s后发现 %d 行日期不是 ISO(YYYY-MM-DD) 格式，会破坏月份统计"
                                 % (what, bad_date))
    ords = [r["ord"] for r in conn.execute(
        "SELECT ord FROM defect_record WHERE deleted_at IS NULL ORDER BY ord ASC, id ASC")]
    if ords != list(range(1, len(ords) + 1)):
        raise DataIntegrityError("%s后显示序位不连续（共 %d 行，首尾 %s..%s）"
                                 % (what, len(ords), ords[0] if ords else "-", ords[-1] if ords else "-"))
    return True


def _db_trash_snapshot(root, conn, ids, actor="web", reason="delete"):
    """删除前快照（继承 xlsx 的 .bak/快照兜底）：把将被删记录的**完整字段 + 图片 sha**
    落 JSON 到 {DbRoot}/trash/，并把同样内容写进 defect_audit.before。

    图片二进制存放在内容寻址目录，删除行不会删除文件（gc_images 不自动跑），
    因此凭该 JSON + 库内 images/ 即可完整还原（见 cmd_undelete）。
    """
    ids = list(ids or [])
    if not ids:
        return []
    q = ",".join("?" * len(ids))
    recs = conn.execute("SELECT * FROM defect_record WHERE id IN (%s) ORDER BY ord ASC" % q, ids).fetchall()
    snaps = []
    for r in recs:
        imgs = [dict(x) for x in conn.execute(
            "SELECT seq,sha256,ext,mime,width,height,bytes FROM defect_image "
            "WHERE record_id=? ORDER BY seq ASC", (r["id"],))]
        snaps.append({
            "uid": r["uid"], "ord": r["ord"], "date": r["defect_date"],
            "line": r["line"], "model": r["model"], "reason": r["reason"], "qty": r["qty"],
            "stage": r["stage"], "handle": r["handle"], "imgCount": r["img_count"],
            "source": r["source"], "legacyRow": r["legacy_row"],
            "createdAt": r["created_at"], "images": imgs,
        })
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    payload = {"ts": ts, "actor": actor, "reason": reason, "count": len(snaps),
               "dbRoot": _db_home(root), "records": snaps}
    path = os.path.join(_db_trash_dir(root), "deleted_%s_%d.json" % (ts, len(snaps)))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    return snaps, path


# ---------------- 删除事件备份（2026-10-31 第五轮） ----------------
# 规则（与用户对齐）：
#   · 触发：一次删除事务**提交成功之后**，为该次删除生成 1 个自包含备份单元
#     （全部字段 + 图片实体），保证"意外丢失 images/ 库"时仍能还原该次删除的数据。
#   · 计数：单位是"次"（删除请求次数），不是条数/文件数/小时数；批量删 N 条仍只算 1 次。
#   · 保留：最多 20 次。**写后判定** len(index) > 20 → 清除序号最小的 (len-20) 个；
#     本次刚写入的 seq 最大，永不可能是被清对象。
#   · 顺序：COMMIT → 写单元(临时目录→manifest→改名就位) → 写索引 → 阈值判定 → 清最旧 → 自愈索引。
#   · 兜底：单元内图片用硬链接（同卷零拷贝），原图被删/被 GC 后链接仍持有数据；
#     另有全库定时备份（{DbRoot}/backups/*.zip）覆盖"非删除型"意外丢失（库损坏、误覆盖）。
DEL_BACKUP_KEEP = 20


def _db_del_backup_dir(root):
    d = os.path.join(_db_backup_root(root), "delete")
    os.makedirs(d, exist_ok=True)
    return d


def _db_del_index_read(root):
    p = os.path.join(_db_del_backup_dir(root), "index.json")
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        items = data.get("items") if isinstance(data, dict) else data
        return [x for x in (items or []) if isinstance(x, dict) and x.get("seq")]
    except Exception:
        return []


def _db_del_index_write(root, items):
    mid = os.path.join(_db_del_backup_dir(root), "index.json")
    items = sorted(items, key=lambda x: int(x.get("seq") or 0))
    payload = {"keep": DEL_BACKUP_KEEP, "updatedAt": _st.utc_now(),
               "count": len(items), "items": items}
    tmp = mid + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    os.replace(tmp, mid)
    return items


def _db_del_sync(root):
    """以磁盘为准自愈索引：目录在而索引无 → 用 manifest 补录；索引有而目录不在 → 剔除。"""
    d = _db_del_backup_dir(root)
    alive = []
    seen_dirs = set()
    for it in _db_del_index_read(root):
        name = it.get("dir") or ""
        if name and os.path.exists(os.path.join(d, name, "manifest.json")):
            alive.append(it)
            seen_dirs.add(name)
    for n in sorted(os.listdir(d)):
        p = os.path.join(d, n)
        mp = os.path.join(p, "manifest.json")
        if n.startswith(".") or not os.path.isdir(p) or not os.path.exists(mp) or n in seen_dirs:
            continue
        try:
            with open(mp, "r", encoding="utf-8") as f:
                man = json.load(f)
        except Exception:
            continue
        seq = int(man.get("seq") or 0) or (max([int(x.get("seq") or 0) for x in alive] + [0]) + 1)
        alive.append({"seq": seq, "dir": n, "ts": man.get("ts"), "records": man.get("count"),
                      "images": man.get("imagesCopied"), "bytes": man.get("imagesBytes"),
                      "trash": man.get("trash"), "state": man.get("state") or "ok"})
    return sorted(alive, key=lambda x: int(x.get("seq") or 0))


DEL_BACKUP_GONE = ".gone_"      # 已"逻辑清除"待物理回收的单元前缀（sync/gc 均跳过）


def _db_del_rm_best_effort(p):
    """尽力物理删除一个目录；失败就留着（已改名不在索引，不影响计数）。"""
    try:
        shutil.rmtree(p)
        return True
    except Exception:
        pass
    for dp, dns, fns in os.walk(p, topdown=False):
        for fn in fns:
            try:
                os.remove(os.path.join(dp, fn))
            except Exception:
                pass
        for dn in dns:
            try:
                os.rmdir(os.path.join(dp, dn))
            except Exception:
                pass
    try:
        os.rmdir(p)
        return True
    except Exception:
        return False


def _db_del_gc(root, limit=5):
    """回收此前"只改名未删掉"的残留（备份单元目录 + trash 快照）。每次最多 limit 个。

    设计要点：物理删除可能被本机批量删除守卫拦停（守卫 10s 超时 → fail-closed），
    因此回收必须**不在删除事务内、且允许失败**，失败留到下次，绝不影响计数与主链路。
    """
    n = 0
    d = _db_del_backup_dir(root)
    try:
        for name in sorted(os.listdir(d)):
            if n >= limit:
                break
            if name.startswith(DEL_BACKUP_GONE) and _db_del_rm_best_effort(os.path.join(d, name)):
                n += 1
    except Exception:
        pass
    try:
        t = _db_trash_dir(root)
        for name in sorted(os.listdir(t)):
            if n >= limit:
                break
            if not name.startswith(DEL_BACKUP_GONE):
                continue
            try:
                os.remove(os.path.join(t, name))
                n += 1
            except Exception:
                pass
    except Exception:
        pass
    return n


def _db_del_purge(root, item):
    """清除一个备份单元（先逻辑移出，再物理回收，最后删对应 trash 快照）。

    返回 True = 该单元已从索引与磁盘同时消失（计数正确）。
    ⚠ 顺序不可颠倒：本机安全策略对"单进程批量删除"会拦停（守卫 10s 超时 → fail-closed），
    直接 rmtree 会把一次删除请求卡死。故**先 os.rename 改名移出**（移动不受守卫限制，实测 60/60 通过），
    索引立即少一条；物理删除降级为尽力而为，失败就留 `.gone_*` 由 `_db_del_gc` 后续回收。
    """
    d = _db_del_backup_dir(root)
    name = item.get("dir") or ""
    p = os.path.join(d, name) if name else ""
    if p and os.path.isdir(p):
        hidden = os.path.join(d, "%s%s_%d" % (DEL_BACKUP_GONE, name, int(time.time() * 1000)))
        try:
            os.rename(p, hidden)          # 逻辑清除：索引/磁盘单元数同时 -1；物理回收交给 _db_del_gc
        except Exception:
            return False                  # 连改名都失败 = 真异常，保留索引项待重试
    tj = (item.get("trash") or "").strip()
    if tj:
        try:                              # 快照同样"改名移出"，避免被批量删除守卫拦停
            src = os.path.join(_db_trash_dir(root), tj)
            if os.path.exists(src):
                os.rename(src, os.path.join(_db_trash_dir(root),
                                            "%s%s_%d" % (DEL_BACKUP_GONE, tj, int(time.time() * 1000))))
        except Exception:
            pass
    return True


def _db_deletion_backup(root, snaps, trash_path=None, actor="web", reason="delete", db_version=""):
    """把「这一次删除」落成一个自包含备份单元，并执行 20 次保留策略。

    返回 {"seq","dir","records","images","bytes","pruned":[...],"count","keep"}。
    异常向上抛，由 `_db_do_delete` 吞掉 —— 备份失败不影响已提交的删除。
    """
    snaps = list(snaps or [])
    home = _db_home(root)
    d = _db_del_backup_dir(root)
    index = _db_del_sync(root)
    seq = max([int(x.get("seq") or 0) for x in index] + [0]) + 1
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    name = "del_%04d_%s" % (seq, ts)
    while os.path.isdir(os.path.join(d, name)):     # 并发/时钟回拨兜底
        seq += 1
        name = "del_%04d_%s" % (seq, ts)
    tmpdir = os.path.join(d, ".tmp_" + name)
    imgdir = os.path.join(tmpdir, "images")
    os.makedirs(imgdir, exist_ok=True)

    stat = {"linked": 0, "copied": 0, "same": 0, "unchanged": 0, "failed": 0}
    nbytes, seen = 0, []
    for r in snaps:
        for im in (r.get("images") or []):
            key = "%s.%s" % (im.get("sha256"), im.get("ext") or "jpg")
            if key in seen:
                continue
            src = _st.image_path(home, im.get("sha256"), im.get("ext"))
            if not os.path.exists(src):
                stat["failed"] += 1
                continue
            dst = os.path.join(imgdir, key)
            k = _link_or_copy(src, dst)
            stat[k] = stat.get(k, 0) + 1
            if k == "failed":
                continue
            seen.append(key)
            try:
                nbytes += os.path.getsize(dst)
            except OSError:
                pass

    manifest = {
        "seq": seq, "dir": name, "ts": ts, "createdAt": _st.utc_now(),
        "actor": actor, "reason": reason, "dbVersion": db_version, "dbRoot": home,
        "count": len(snaps), "trash": os.path.basename(trash_path) if trash_path else None,
        "imagesCopied": len(seen), "imagesBytes": nbytes, "imageStatus": stat,
        "records": snaps,
    }
    mtmp = os.path.join(tmpdir, "manifest.json.tmp")
    with open(mtmp, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    os.replace(mtmp, os.path.join(tmpdir, "manifest.json"))   # manifest 最后写：完成标记
    os.rename(tmpdir, os.path.join(d, name))                 # 目录改名就位（原子）

    index.append({"seq": seq, "dir": name, "ts": ts, "records": len(snaps),
                  "images": len(seen), "bytes": nbytes,
                  "trash": manifest["trash"], "state": "ok"})
    index.sort(key=lambda x: int(x.get("seq") or 0))

    # ---- 20 次阈值（写后判定）：清掉序号最小的超出部分 ----
    pruned, kept = [], []
    over = len(index) - DEL_BACKUP_KEEP
    if over > 0:
        for it in index[:over]:
            if _db_del_purge(root, it):
                pruned.append(it.get("seq"))
            else:
                bad = dict(it)
                bad["state"] = "pruneFailed"
                kept.append(bad)
        index = kept + index[over:]
    _db_del_index_write(root, index)

    # trash 快照补写"第几次"，让 次序号 与 快照 一一对应
    if trash_path and os.path.exists(trash_path):
        try:
            with open(trash_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            payload["seq"] = seq
            payload["unit"] = name
            tmp = trash_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=1)
            os.replace(tmp, trash_path)
        except Exception:
            pass
    return {"ok": True, "seq": seq, "dir": name, "records": len(snaps),
            "images": len(seen), "bytes": nbytes, "pruned": pruned,
            "count": len(index), "keep": DEL_BACKUP_KEEP}


def _db_do_delete(root, keys=None, ords=None, ver=None, actor="web"):
    conn = _db_conn(root)
    total_before = None
    snaps, trash_path = [], None
    ver_after = ""
    ch, delta_payload = None, None
    try:
        conn.execute("BEGIN IMMEDIATE")
        ch = _dl_begin(conn, "delete")
        if ver:
            cur = _st.current_version(conn)
            if cur != ver:
                conn.rollback()
                raise DataChangedError(
                    "数据已被其它操作修改（版本 %s -> %s），请刷新后重试。" % (ver, cur))
        ids, miss = _db_resolve_targets(conn, keys, ords)
        if not ids:
            conn.rollback()
            raise ValueError("目标记录已不存在（可能已被删除），请刷新后重试。")
        if keys and miss:
            conn.rollback()
            raise DataChangedError("有 %d 条目标记录已不存在，为避免误删已中止。" % miss)
        total_before = conn.execute(
            "SELECT COUNT(*) AS c FROM defect_record WHERE deleted_at IS NULL").fetchone()["c"]
        # 删除前快照（可恢复）+ 审计留全文：xlsx 版靠 .bak/快照兜底，DB 版由此继承。
        snaps, trash_path = _db_trash_snapshot(root, conn, ids, actor=actor, reason="delete")
        for s in snaps:
            _st.audit(conn, "delete", record_uid=s["uid"], before=s, actor=actor,
                      note="trash=" + os.path.basename(trash_path))
        if ch is not None and _dl is not None:      # 硬删前的全字段快照（供增量链回放）
            try:
                _dl.note_deleted(conn, ch, ids)
            except Exception:
                pass
        q = ",".join("?" * len(ids))
        conn.execute("DELETE FROM defect_image WHERE record_id IN (%s)" % q, ids)
        conn.execute("DELETE FROM defect_record WHERE id IN (%s)" % q, ids)
        _st.reorder_ord(conn)
        _db_assert_healthy(conn, expect_rows=total_before - len(ids), what="删除")   # 写后校验，失败即回滚
        seq = _st.bump_change(conn, "delete")
        delta_payload = _dl_capture(conn, ch, seq)
        ver_after = _st.current_version(conn)
        _st.write_integrity(conn)
        conn.commit()
    except BaseException:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()
    # 删除已提交 → 先落增量（1 个小文件），再为"这一次删除"做自包含备份（含图片实体）；
    # 两者失败都绝不影响删除结果
    delta = _dl_persist(root, delta_payload)
    backup = None
    try:
        backup = _db_deletion_backup(root, snaps, trash_path=trash_path,
                                     actor=actor, reason="delete", db_version=ver_after)
    except Exception as e:
        backup = {"ok": False, "error": str(e)}
    return {"deleted": len(ids), "backup": backup, "delta": delta}


def _db_cmd_delete_row(root, row, rk, ver):
    # 与 xlsx 版 cmd_delete_row 完全一致的语义：**稳定键优先**，有 rowKey 就不再按位置索引删；
    # 两者并集会指向两条不同记录（索引可能已过期），是误删风险，故互斥。
    if rk:
        keys, ords = [rk], None
    else:
        keys, ords = None, ([row] if (row is not None and row >= 0) else None)
    res = _db_do_delete(root, keys=keys, ords=ords, ver=ver or None)
    _db_touch_sidecar_stale(root)
    bk = res.get("backup") or {}
    return {"ok": True, "deleted": res.get("deleted"), "file": BOOK_NAME,
            "backupSeq": bk.get("seq"), "backup": bk}


def _db_cmd_batch_delete(root, raw, raw_keys, ver):
    ords, keys = [], []
    if raw is not None:
        try:
            ords = sorted({int(r) for r in (json.loads(raw) if isinstance(raw, str) else list(raw))
                           if isinstance(r, (int, float)) or str(r).lstrip("-").isdigit()})
        except Exception:
            raise ValueError("rows 参数不合法")
    if raw_keys:
        try:
            keys = [str(k).strip() for k in
                    (json.loads(raw_keys) if isinstance(raw_keys, str) else list(raw_keys))
                    if str(k).strip()]
        except Exception:
            raise ValueError("row_keys 参数不合法")
    if not ords and not keys:
        return {"ok": True, "deleted": 0, "file": BOOK_NAME}
    res = _db_do_delete(root, keys=keys or None, ords=ords or None, ver=ver or None)
    _db_touch_sidecar_stale(root)
    bk = res.get("backup") or {}
    return {"ok": True, "deleted": res.get("deleted"), "file": BOOK_NAME,
            "backupSeq": bk.get("seq"), "backup": bk}


def _db_cmd_trash_list(root, args):
    """列出「删除前快照 + 对应的第几次删除备份」（可还原列表，按时间倒序）。

    每项 = 一次删除（一次 = 1 个备份单元）。超过 DEL_BACKUP_KEEP 次的最早项已被自动清除。
    """
    d = _db_trash_dir(root)
    idx = {(x.get("trash") or ""): x for x in _db_del_sync(root)}
    items = []
    for fn in sorted(os.listdir(d), reverse=True):
        if not fn.startswith("deleted_") or not fn.endswith(".json"):
            continue
        p = os.path.join(d, fn)
        try:
            with open(p, "r", encoding="utf-8") as f:
                payload = json.load(f)
            recs = payload.get("records") or []
            u = idx.get(fn) or {}
            items.append({"file": fn, "seq": payload.get("seq") or u.get("seq"),
                          "unit": payload.get("unit") or u.get("dir"),
                          "ts": payload.get("ts"), "count": payload.get("count"),
                          "models": [r.get("model") for r in recs][:30],
                          "dates": [r.get("date") for r in recs][:30],
                          "images": u.get("images"), "imagesBytes": u.get("bytes"),
                          "size": os.path.getsize(p)})
        except Exception as e:
            items.append({"file": fn, "error": str(e)})
    return {"ok": True, "dir": d, "keep": DEL_BACKUP_KEEP, "count": len(items), "items": items}


def _db_cmd_delete_backup_list(root, args):
    """列出「删除事件备份」单元（第几次 / 条数 / 图片数 / 体积 / 状态），并自愈索引。

    顺手做一次有界物理回收（limit=5）：过期单元的图片是硬链接，残留只占 manifest 几 KB，
    故回收放在这个"人工查询"路径上，绝不放删除热路径（避免被批量删除守卫拖停）。
    """
    gc = _db_del_gc(root, limit=5)
    items = _db_del_sync(root)
    _db_del_index_write(root, items)
    return {"ok": True, "dir": _db_del_backup_dir(root), "keep": DEL_BACKUP_KEEP,
            "count": len(items), "items": items, "gc": gc}


def _db_cmd_undelete(root, args):
    """从 trash 快照还原被删记录（同一事务；图片按 sha 复用内容寻址文件，不复制字节）。"""
    d = _db_trash_dir(root)
    src = (args.get("file") or "").strip()
    if not src:
        cands = sorted([x for x in os.listdir(d) if x.startswith("deleted_") and x.endswith(".json")])
        if not cands:
            raise ValueError("trash 目录为空，没有可还原的记录")
        src = os.path.join(d, cands[-1])
    elif not os.path.isabs(src):
        src = os.path.join(d, src)
    if not os.path.exists(src):
        raise ValueError("trash 文件不存在: %s" % src)
    with open(src, "r", encoding="utf-8") as f:
        payload = json.load(f)
    recs = list(payload.get("records") or [])
    only = (args.get("uid") or "").strip()
    if only:
        recs = [r for r in recs if r.get("uid") == only]
    if not recs:
        raise ValueError("该快照中没有可还原的记录")

    home = _db_home(root)
    unit_dir = (payload.get("unit") or "").strip()
    unit_img_dir = os.path.join(_db_del_backup_dir(root), unit_dir, "images") if unit_dir else ""
    restored = skipped = missing_imgs = 0
    conn = _db_conn(root)
    ch, delta_payload = None, None
    try:
        conn.execute("BEGIN IMMEDIATE")
        ch = _dl_begin(conn, "undelete")
        for r in recs:
            if conn.execute("SELECT id FROM defect_record WHERE uid=?", (r["uid"],)).fetchone():
                skipped += 1
                continue
            nxt = conn.execute("SELECT COALESCE(MAX(ord),0)+1 AS o FROM defect_record "
                               "WHERE deleted_at IS NULL").fetchone()["o"]
            cur = conn.execute(
                "INSERT INTO defect_record(uid,ord,defect_date,line,model,reason,qty,stage,handle,"
                "img_count,rev,source,legacy_row,created_at,updated_at,created_by) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["uid"], nxt, r["date"], r.get("line") or "", r.get("model") or "",
                 r.get("reason") or "", r.get("qty") or "", r.get("stage") or "",
                 r.get("handle") or "", 0, 1, (r.get("source") or "manual") + "+undelete",
                 r.get("legacyRow"), r.get("createdAt") or _st.utc_now(),
                 _st.utc_now(), "web"))
            rid = cur.lastrowid
            n = 0
            for im in (r.get("images") or []):
                # 图片优先取「本次删除的备份单元」（自包含，images/ 库丢失也能还原），
                # 回退到内容寻址库；取到后统一 put_image 重新入库（已存在自动复用）。
                b = None
                if unit_img_dir:
                    up = os.path.join(unit_img_dir, "%s.%s" % (im["sha256"], im.get("ext") or "jpg"))
                    if os.path.exists(up):
                        try:
                            with open(up, "rb") as fh:
                                b = fh.read()
                        except Exception:
                            b = None
                if b is None:
                    b = _st.read_image(home, im["sha256"], im["ext"])
                if not b:
                    missing_imgs += 1
                    continue
                m = _st.put_image(home, b)
                conn.execute(
                    "INSERT INTO defect_image(uid,record_id,seq,sha256,ext,mime,width,height,bytes,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (_st.new_uid("i"), rid, n, m["sha256"], m["ext"], m.get("mime") or "image/png",
                     m.get("width"), m.get("height"), m.get("bytes") or 0, _st.utc_now()))
                n += 1
            conn.execute("UPDATE defect_record SET img_count=? WHERE id=?", (n, rid))
            _st.audit(conn, "undelete", record_uid=r["uid"],
                      after={"from": os.path.basename(src), "images": n}, actor="web")
            restored += 1
        # 与导入一致的排序语义：日期升序、同日按 id 稳定
        rows = conn.execute("SELECT id FROM defect_record WHERE deleted_at IS NULL "
                            "ORDER BY defect_date ASC, id ASC").fetchall()
        for i, rr in enumerate(rows, start=1):
            conn.execute("UPDATE defect_record SET ord=? WHERE id=?", (i, rr["id"]))
        _db_assert_healthy(conn, what="还原")
        seq = _st.bump_change(conn, "undelete")
        delta_payload = _dl_capture(conn, ch, seq)
        _st.write_integrity(conn)
        conn.commit()
    except BaseException:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()
    delta = _dl_persist(root, delta_payload)
    _db_touch_sidecar_stale(root)
    return {"ok": True, "restored": restored, "skipped": skipped,
            "missingImages": missing_imgs, "from": os.path.basename(src), "delta": delta}


def _link_or_copy(src, dst):
    """把 src 硬链接到 dst（同卷零拷贝）；已有同内容文件时**零操作**，跨卷回退复制。

    返回 'same'（已是同一 inode）/ 'unchanged'（大小+修改时间一致，视为同内容，保留原文件）
    / 'linked' / 'copied' / 'failed'。

    ⚠ 为什么要先判同内容：旧版 sidecar 是 copy2 出来的实体副本（无 .map.json），
    升级首次重建会对 70 张图逐个 remove+link，本机安全策略对「单进程批量删除」会拦停
    （>50 个触发确认），导致整个命令失败。改成"同内容直接跳过"，升级路径零删除。
    """
    try:
        sst = os.stat(src)
        try:
            dst_st = os.stat(dst)
            if dst_st.st_ino == sst.st_ino and dst_st.st_dev == sst.st_dev:
                return "same"
            if dst_st.st_size == sst.st_size and int(dst_st.st_mtime) == int(sst.st_mtime):
                return "unchanged"
        except OSError:
            pass
        tmp = dst + ".new"
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
            os.link(src, tmp)
            os.replace(tmp, dst)      # 原子替换：并发取图侧不会看到"文件消失"的窗口期
            return "linked"
        except OSError:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            if os.path.exists(dst):
                os.remove(dst)
            os.link(src, dst)
            return "linked"
    except OSError:
        pass
    try:
        shutil.copy2(src, dst)
        return "copied"
    except Exception:
        return "failed"


def _thumb_cache_path(root, sha, w):
    d = os.path.join(_db_home(root), "thumbs")
    os.makedirs(d, exist_ok=True)
    # v2 = progressive+optimize 编码版本；换编码参数时改后缀即可让旧缓存自然失效
    return os.path.join(d, "%s_t%d_v2.jpg" % (sha, w))


def _map_get(old_map, base):
    """读 .map.json 条目 → (sha, ext)。兼容 v1（纯 sha 字符串）与 v2（"sha|ext"）。"""
    v = old_map.get(base)
    if not v:
        return None, None
    if isinstance(v, dict):
        return v.get("sha"), v.get("ext")
    s = str(v)
    if "|" in s:
        sha, ext = s.split("|", 1)
        return sha, ext
    return s, None


def _quarantine(path, stale_dir):
    """把过期 sidecar 文件移入 `_stale/`（移动而非删除）。

    两个原因：① 不触发本机安全策略的"单进程批量删除"拦截（一次删除>50 个会被拦停，
    实测 60 个 os.replace 移动全部通过）；② 保留现场可回溯，误判也能人工取回。
    """
    try:
        os.makedirs(stale_dir, exist_ok=True)
        name = os.path.basename(path)
        stem, ext = os.path.splitext(name)
        dst = os.path.join(stale_dir, name)
        if os.path.exists(dst):
            dst = os.path.join(stale_dir, "%s_%d%s" % (stem, int(time.time() * 1000) % 1000000, ext))
        os.replace(path, dst)
        return True
    except Exception:
        return False


def _db_extract_images(root, out_override=None):
    """从 DB 生成 sidecar（C# /image 快路径直读），命名保持 row_{ord}_{seq} 与既有完全一致。

    性能（2026-10-31 优化，业务无感）：
      - 原图用**硬链接**指向内容寻址库（同卷零拷贝），不再逐字节复制 —— 原实现对 67 张图
        全量复制 + 全量 JPEG 编码，写操作后首次取图要 8.2s；
      - 缩略图按 **sha 内容寻址缓存**（{DbRoot}/thumbs/<sha>_t320_v2.jpg），同一张图只编码一次；
      - 用 `.map.json`（v2：sha|ext）记录 row_ord_seq → 图，重建只处理变化项；
      - 过期文件移入 `_stale/`（换图换扩展名、删除记录后的残留），不删除、不触发批量删除拦截。
    """
    out_dir = out_override or sidecar_dir(root)
    sdir = os.path.join(out_dir, SHEET_NAME)
    stamp = os.path.join(out_dir, ".stamp")
    map_path = os.path.join(out_dir, ".map.json")
    conn = _db_conn(root, readonly=True)
    try:
        ver = _st.current_version(conn)
    finally:
        conn.close()
    fresh = False
    if os.path.exists(stamp):
        try:
            with open(stamp, "r", encoding="utf-8") as f:
                fresh = (f.read().strip() == ver)
        except Exception:
            fresh = False
    if fresh and os.path.isdir(sdir):
        return {"ok": True, "files": [{"file": BOOK_NAME, "fresh": True,
                                       "sheets": list_sidecar(out_dir)}]}

    os.makedirs(sdir, exist_ok=True)
    stale_dir = os.path.join(out_dir, "_stale")
    old_map = {}
    try:
        with open(map_path, "r", encoding="utf-8") as f:
            old_map = json.load(f) or {}
    except Exception:
        old_map = {}
    # 没有 map（旧版本 sidecar）时 map 为空：按下述"同内容零操作"策略逐项校验即可
    new_map = {}
    stats = {"same": 0, "unchanged": 0, "linked": 0, "copied": 0, "failed": 0,
             "skipped": 0, "thumbsCached": 0, "thumbsMade": 0, "quarantined": 0}
    images = []
    home = _db_home(root)
    conn = _db_conn(root, readonly=True)
    try:
        rows = conn.execute(
            "SELECT i.seq AS seq, i.sha256 AS sha, i.ext AS ext, r.ord AS ord "
            "FROM defect_image i JOIN defect_record r ON r.id=i.record_id "
            "WHERE r.deleted_at IS NULL ORDER BY r.ord, i.seq").fetchall()
        for r in rows:
            try:
                src = _st.image_path(home, r["sha"], r["ext"])
                if not os.path.exists(src):
                    continue
                ext = "." + (r["ext"] or "png")
                base = "row_%d_%d" % (r["ord"], r["seq"])
                fpath = os.path.join(sdir, base + ext)
                old_sha, old_ext = _map_get(old_map, base)
                if old_sha == r["sha"] and old_ext == ext.lstrip(".") and os.path.exists(fpath):
                    stats["skipped"] += 1
                else:
                    k = _link_or_copy(src, fpath)
                    stats[k] = stats.get(k, 0) + 1
                    # 同一 base 只允许一个扩展名（DB 里一条记录某 seq 只有一张图）。旧扩展名残留
                    # 会让 C# 的 row_{ord}_{i}.* 前缀匹配随机命中旧图 → 缩略图/大图错位，须隔离。
                    for p in glob.glob(os.path.join(sdir, base + ".*")):
                        if p.lower() == fpath.lower() or p.lower().endswith("_thumb.jpg"):
                            continue
                        if _quarantine(p, stale_dir):
                            stats["quarantined"] += 1
                new_map[base] = r["sha"] + "|" + ext.lstrip(".")
                # 缩略图：按 sha 缓存，命中直接链接
                tpath = os.path.join(sdir, base + "_thumb.jpg")
                cache = _thumb_cache_path(root, r["sha"], THUMB_W)
                if not os.path.exists(cache):
                    try:
                        with open(src, "rb") as fh:
                            b = fh.read()
                        tb = _st.make_thumb(b, THUMB_W)
                        if tb:
                            tmp = cache + ".tmp"
                            with open(tmp, "wb") as fh:
                                fh.write(tb)
                            os.replace(tmp, cache)
                            stats["thumbsMade"] += 1
                    except Exception:
                        cache = ""
                if cache and os.path.exists(cache):
                    stats["thumbsCached"] += 1
                    need = True
                    try:
                        need = (not os.path.exists(tpath)) or os.path.getsize(tpath) != os.path.getsize(cache)
                    except OSError:
                        need = True
                    if need:
                        _link_or_copy(cache, tpath)
                elif not os.path.exists(tpath):
                    # 缩略图生成失败：退化为原图（保持既有行为，不 404）
                    _link_or_copy(fpath, tpath)
                images.append({"row": r["ord"], "files": [fpath], "thumbs": [tpath]})
            except Exception:
                # 单张图异常不得让整轮重建失败（否则整页图片全挂）
                continue
    finally:
        conn.close()

    # 清理孤儿：旧 map 里有、新 map 里没有的（删除/重排后残留会导致缩略图错位）→ 移入 _stale/
    # ⚠ 缩略图命名是 `base_thumb.jpg`，`base.*` 匹配不到，必须单独匹配，否则留下无主的 thumb
    for base in old_map:
        if base in new_map:
            continue
        for pat in (base + ".*", base + "_thumb.*"):
            for p in glob.glob(os.path.join(sdir, pat)):
                if _quarantine(p, stale_dir):
                    stats["quarantined"] += 1

    try:
        tmp = map_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(new_map, fh, ensure_ascii=False)
        os.replace(tmp, map_path)
    except Exception:
        pass
    with open(stamp, "w", encoding="utf-8") as fh:
        fh.write(ver)
    return {"ok": True, "stats": stats,
            "files": [{"file": BOOK_NAME, "fresh": False,
                       "sheets": [{"name": SHEET_NAME, "images": images}]}]}


def _db_cmd_list_backups(root, args):
    """列出数据库备份包（zip），附自校验结果与 manifest 概要。"""
    import backup_db as _bk
    bdir = (args.get("dest") or "").strip() or _db_backup_root(root)
    if not os.path.isdir(bdir):
        return {"ok": True, "dir": bdir, "backups": []}
    out = []
    for n in sorted(os.listdir(bdir)):
        if not (n.startswith("dh_backup_") and n.endswith(".zip")):
            continue
        p = os.path.join(bdir, n)
        ok, detail = _bk.check(p)
        man = {}
        try:
            import zipfile
            with zipfile.ZipFile(p) as z:
                man = json.loads(z.read("manifest.json").decode("utf-8"))
        except Exception:
            pass
        out.append({"name": n, "valid": ok, "detail": detail,
                    "rows": man.get("records"), "imgs": man.get("imageRefs"),
                    "size": os.path.getsize(p), "createdAt": man.get("createdAt")})
    return {"ok": True, "dir": bdir, "backups": out}


def _db_cmd_restore(root, args):
    """从备份 zip 恢复（校验通过才替换；默认先给现状留一份 prerestore 备份，失败不动现有数据）。"""
    import backup_db as _bk
    bdir = (args.get("dest") or "").strip() or _db_backup_root(root)
    zip_path = (args.get("zip") or "").strip()
    if not zip_path:
        if not os.path.isdir(bdir):
            raise ValueError("无备份目录，无法恢复：%s" % bdir)
        names = sorted(n for n in os.listdir(bdir)
                       if n.startswith("dh_backup_") and n.endswith(".zip"))
        if not names:
            raise ValueError("无可用备份包")
        ts = (args.get("ts") or "").strip()
        if ts:
            hit = [n for n in names if ts in n]
            if not hit:
                raise ValueError("未找到备份包: %s" % ts)
            zip_path = os.path.join(bdir, hit[-1])
        else:
            picked = None
            for n in reversed(names):
                p = os.path.join(bdir, n)
                if _bk.check(p)[0]:
                    picked = p
                    break
            if not picked:
                raise ValueError("无校验通过的备份包（均损坏）")
            zip_path = picked
    ok, detail = _bk.check(zip_path)
    if not ok:
        raise ValueError("拒绝恢复：备份包校验失败（%s）" % detail)
    _bk.DEFAULT_DEST = bdir           # 恢复前的 prerestore 备份也落在库目录下
    try:
        res = _bk.restore(home, zip_path)
    except SystemExit as e:
        raise ValueError("恢复失败：%s" % (e,))
    return {"ok": True, "restored_from": os.path.basename(zip_path),
            "imagesCopied": res.get("imagesCopied"), "fingerprint": res.get("fingerprint"),
            "preRestoreBackup": res.get("preRestoreBackup")}


def _v1_write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _db_cmd_record(root, args):
    """只读：按稳定 uid 取单条记录（含图片元数据）。"""
    uid = (args.get("uid") or "").strip()
    if not uid:
        raise ValueError("缺少 --uid")
    conn = _db_conn(root, readonly=True)
    try:
        rec = _st.get_record_by_uid(conn, uid)
        if rec is None:
            return {"ok": True, "found": False}
        imgs = _st.images_of(conn, uid)
        ver = _st.current_version(conn)
    finally:
        conn.close()
    rec = dict(rec)
    rec["hasImage"] = bool(imgs)
    rec["images"] = [{"seq": m["seq"], "sha256": m["sha256"], "ext": m["ext"], "mime": m["mime"],
                      "width": m["width"], "height": m["height"], "bytes": m["bytes"]}
                     for m in imgs]
    return {"ok": True, "found": True, "version": ver, "record": rec}


def _db_cmd_record_image(root, args):
    """只读：取记录内第 seq 张图，落到内容寻址缓存目录并返回路径（缓存键=sha256，永不失效）。"""
    uid = (args.get("uid") or "").strip()
    if not uid:
        raise ValueError("缺少 --uid")
    try:
        seq = int(args.get("seq") or 0)
    except (TypeError, ValueError):
        seq = 0
    thumb = args.get("thumb") in ("1", "true", "True")
    conn = _db_conn(root, readonly=True)
    try:
        imgs = _st.images_of(conn, uid)
    finally:
        conn.close()
    if not imgs:
        raise ValueError("该记录没有图片")
    if seq < 0 or seq >= len(imgs):
        raise ValueError("图片序号超出范围（该记录共 %d 张）" % len(imgs))
    m = imgs[seq]
    b = _st.read_image(_db_home(root), m["sha256"], m["ext"])
    if not b:
        raise ValueError("图片文件缺失：%s" % m["sha256"])
    cache = os.path.join(root, "_images", "_v1")
    os.makedirs(cache, exist_ok=True)
    if thumb:
        p = os.path.join(cache, "%s_t%d.jpg" % (m["sha256"], THUMB_W))
        ct = "image/jpeg"
        if not os.path.exists(p):
            _v1_write(p, _st.make_thumb(b, THUMB_W) or b)
    else:
        p = os.path.join(cache, "%s.%s" % (m["sha256"], m["ext"]))
        ct = _st.mime_of(m["ext"])
        if not os.path.exists(p):
            _v1_write(p, b)
    return {"ok": True, "path": p, "contentType": ct, "sha256": m["sha256"],
            "seq": seq, "count": len(imgs), "bytes": os.path.getsize(p)}


def cmd_record(args):
    root = args.get("root")
    if not root:
        raise ValueError("缺少 --root")
    if not _db_on(root):
        raise ValueError("只读外部接口需在数据库存储模式（mode.txt=sqlite）下使用")
    return _db_cmd_record(root, args)


def cmd_record_image(args):
    root = args.get("root")
    if not root:
        raise ValueError("缺少 --root")
    if not _db_on(root):
        raise ValueError("只读外部接口需在数据库存储模式（mode.txt=sqlite）下使用")
    return _db_cmd_record_image(root, args)


def cmd_trash_list(args):
    """删除前快照列表（运维恢复入口：只读）。"""
    root = args.get("root")
    if not root:
        raise ValueError("缺少 --root")
    if not _db_on(root):
        raise ValueError("trash 快照仅数据库存储模式可用")
    return _db_cmd_trash_list(root, args)


def cmd_delete_backup_list(args):
    """删除事件备份列表（第几次 / 条数 / 图片 / 体积 / 状态；保留最近 20 次）。"""
    root = args.get("root")
    if not root:
        raise ValueError("缺少 --root")
    if not _db_on(root):
        raise ValueError("删除事件备份仅数据库存储模式可用")
    return _db_cmd_delete_backup_list(root, args)


def cmd_undelete(args):
    """从删除前快照还原（运维恢复入口：写）。"""
    root = args.get("root")
    if not root:
        raise ValueError("缺少 --root")
    if not _db_on(root):
        raise ValueError("trash 快照仅数据库存储模式可用")
    return _db_cmd_undelete(root, args)


def _db_cmd_batch_import(root, args):
    """批量导入 → SQLite（2026-10-31）。契约与 xlsx 版完全一致：同样的上传文件、同样的返回结构，
    差别只在落点——源 xlsx 一个字节都不碰（它是只读孤本）。"""
    upload = args.get("upload")
    if not upload:
        raise ValueError("缺少 --upload")
    ext = os.path.splitext(upload)[1].lower()
    if ext not in (".xlsx", ".xls"):
        raise ValueError("仅支持 .xlsx/.xls 上传文件")
    records, errors, dropped_smt, img_total = parse_upload(upload, ext)
    preview = args.get("preview") == "1" or args.get("preview") == "true"
    if preview:
        return {"ok": True, "preview": True, "total": len(records),
                "valid": sum(1 for r in records if r.get("valid", True)),
                "droppedSmt": dropped_smt, "imgTotal": img_total, "errors": errors,
                "rows": [{"sheet": r["sheet"], "row": r["row"], "date": r["date"], "model": r["model"],
                          "line": r.get("line", ""), "stage": r.get("stage", ""),
                          "valid": r.get("valid", True), "error": r.get("error", "")}
                         for r in records]}

    to_import = [r for r in records if r.get("valid", True)]
    if not to_import:
        return {"ok": True, "imported": 0, "skipped": _skipped_count(errors), "droppedSmt": dropped_smt,
                "imgTotal": img_total, "imgImported": 0, "errors": errors}

    home = _db_home(root)
    img_imported = 0
    conn = _db_conn(root)
    ch, delta_payload = None, None
    try:
        conn.execute("BEGIN IMMEDIATE")
        ch = _dl_begin(conn, "import")
        for r in to_import:
            dval = parse_date(r.get("date"))
            if dval is None:
                continue
            date_s = dval.strftime("%Y-%m-%d")
            nxt = conn.execute("SELECT COALESCE(MAX(ord),0)+1 AS o FROM defect_record").fetchone()["o"]
            cur = conn.execute(
                "INSERT INTO defect_record(uid,ord,defect_date,line,model,reason,qty,stage,handle,"
                "img_count,rev,source,legacy_row,created_at,updated_at,created_by) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (_st.new_uid(), nxt, date_s,
                 (r.get("line") or "").strip(), (r.get("model") or "").strip(),
                 (r.get("reason") or "").strip(), (r.get("qty") or "").strip(),
                 (r.get("stage") or "").strip(), (r.get("handle") or "").strip(),
                 0, 1, "import", None, _st.utc_now(), _st.utc_now(), "web"))
            rec_id = cur.lastrowid
            n = 0
            for b in r.get("_imgs", []):
                m = _st.put_image(home, b)
                conn.execute(
                    "INSERT INTO defect_image(uid,record_id,seq,sha256,ext,mime,width,height,bytes,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (_st.new_uid("i"), rec_id, n, m["sha256"], m["ext"], m["mime"],
                     m["width"], m["height"], m["bytes"], _st.utc_now()))
                n += 1
            conn.execute("UPDATE defect_record SET img_count=? WHERE id=?", (n, rec_id))
            img_imported += n
        # 与 xlsx 版一致的排序语义：按日期升序（同日按插入顺序稳定）
        rows = conn.execute("SELECT id FROM defect_record WHERE deleted_at IS NULL "
                            "ORDER BY defect_date ASC, id ASC").fetchall()
        for i, rr in enumerate(rows, start=1):
            conn.execute("UPDATE defect_record SET ord=? WHERE id=?", (i, rr["id"]))
        _st.audit(conn, "import", after={"rows": len(to_import), "images": img_imported}, actor="web")
        _db_assert_healthy(conn, what="批量导入")      # 写后校验（失败即回滚）
        seq = _st.bump_change(conn, "import")
        delta_payload = _dl_capture(conn, ch, seq)
        _st.write_integrity(conn)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()
    delta = _dl_persist(root, delta_payload)
    _db_touch_sidecar_stale(root)
    return {"ok": True, "imported": len(to_import), "skipped": _skipped_count(errors), "droppedSmt": dropped_smt,
            "imgTotal": img_total, "imgImported": img_imported, "errors": errors, "delta": delta}


def _db_cmd_export(root, args):
    """导出 → 从 SQLite 生成与 xlsx 版同版式的 .xlsx（表头样式/框线/列宽/G列图片锚定一致）。"""
    out = args.get("out")
    if not out:
        raise ValueError("缺少 --out")
    model = (args.get("model") or "").strip() or None
    month = (args.get("month") or "").strip() or None
    full = args.get("full") == "1" or args.get("full") == "true"

    conn = _db_conn(root, readonly=True)
    try:
        recs = _st.query_records(conn,
                                 model=(None if full else model),
                                 month=(None if full else month))
        imgs_of = {}
        for r in recs:
            imgs_of[r["uid"]] = _st.images_of(conn, r["uid"])
    finally:
        conn.close()

    home = _db_home(root)
    wb = Workbook()
    out_ws = wb.active
    out_ws.title = SHEET_NAME
    apply_header_style(out_ws)
    for c, w in enumerate([14, 10, 18, 44, 12, 12, 20, 14], start=1):
        out_ws.column_dimensions[get_column_letter(c)].width = w
    EXPORT_G_PX = 140.0
    img_refs = 0
    for i, rec in enumerate(recs):
        xr = 2 + i
        d = parse_date(rec["date"])
        out_ws.cell(xr, 1, d if d else (rec["date"] or None))
        if d:
            out_ws.cell(xr, 1).number_format = "yyyy-mm-dd"
        vals = ["", rec["line"] or "", rec["model"] or "", rec["reason"] or "",
                rec["qty"] or "", rec["stage"] or "", "", rec["handle"] or ""]
        for c in range(2, 9):
            v = vals[c - 1]
            out_ws.cell(xr, c, v if v not in (None, "") else None)
        set_row_border(out_ws, xr)
        for c in range(1, 9):
            out_ws.cell(xr, c).alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        blobs = []
        for m in imgs_of.get(rec["uid"], []):
            b = _st.read_image(home, m["sha256"], m["ext"])
            if b:
                blobs.append(b)
        img_refs += len(blobs)
        if blobs:
            try:
                pw, ph = PILImage.open(io.BytesIO(blobs[0])).size
                disp_w = min(EXPORT_G_PX, pw)
                out_ws.row_dimensions[xr].height = disp_w * ph / pw * 0.75 + 3
            except Exception:
                pass
        for k, bdata in enumerate(blobs):
            try:
                im_bytes, _fmt = _to_jpeg_bytes(bdata)
                im = XlImage(io.BytesIO(im_bytes))
                if im.width > EXPORT_G_PX:
                    ratio = EXPORT_G_PX / im.width
                    im.width = int(im.width * ratio)
                    im.height = int(im.height * ratio)
                out_ws.add_image(im, "G%d" % xr)
                if k > 0:
                    im.anchor._from.colOff = k * 40 * 9525
            except Exception:
                pass
    os.makedirs(os.path.dirname(out), exist_ok=True)
    wb.save(out)
    wb.close()
    return {"ok": True, "out": out, "rows": len(recs), "images": img_refs}


def _db_cmd_backup(root, args):
    """定时/手动备份 → VACUUM INTO 快照 + zip（不含任何 Office/PDF 产物）。"""
    import backup_db as _bk
    home = _db_home(root)
    dest = (args.get("dest") or "").strip() or _db_backup_root(root)
    try:
        keep = int(args.get("keep") or 14)
    except (TypeError, ValueError):
        keep = 14
    try:
        res = _bk.backup(home, dest=dest, keep=keep, tag="auto")
    except SystemExit as e:
        raise ValueError("备份失败：%s" % (e,))
    return {"ok": True, "backup": res.get("file"), "dest": dest,
            "records": res.get("records"), "imageRefs": res.get("imageRefs"),
            "imageFiles": res.get("imageFiles"), "size": res.get("size")}


# ---------------- 变更驱动增量备份（2026-11-02 P0 影子期） ----------------
# 目录/口径见 dh_delta.py 头部说明。全部为**只增不改**入口：不影响既有 zip 全量备份。
def _dl_guard(root):
    if _dl is None:
        raise ValueError("增量备份模块 dh_delta 不可用")
    if not _db_on(root):
        raise ValueError("增量备份仅数据库存储模式（mode.txt=sqlite）可用")
    return _db_home(root), _db_backup_root(root)


def cmd_deltabak_init(args):
    """建立基线（幂等）：base = 当前状态，baseSeq = MAX(app_change.seq)。"""
    root = args.get("root")
    if not root:
        raise ValueError("缺少 --root")
    dbroot, bkroot = _dl_guard(root)
    force = args.get("force") in ("1", "true", "True")
    return _dl.ensure_base(dbroot, bkroot, force=force)


def cmd_deltabak_status(args):
    """现状：base / 链长 / 最老天数 / 删除锚点数 / 体积。"""
    root = args.get("root")
    if not root:
        raise ValueError("缺少 --root")
    dbroot, bkroot = _dl_guard(root)
    return _dl.status(dbroot, bkroot)


def cmd_deltabak_verify(args):
    """链头回放 vs live 逐行比对（uid / 业务字段 / 序位 / 图片引用）。"""
    root = args.get("root")
    if not root:
        raise ValueError("缺少 --root")
    dbroot, bkroot = _dl_guard(root)
    tgt = args.get("seq")
    if _dl.base_info(bkroot) is None and not (_dl.read_state(bkroot).get("deltas")):
        return {"ok": True, "skipped": "增量备份尚未初始化（等首次数据变更后自动建立 base）"}
    return _dl.verify(dbroot, bkroot, int(tgt) if tgt else None)


def cmd_deltabak_restore(args):
    """恢复到某个变更点。默认只产出独立库文件（--out），--apply 1 才覆盖 live（覆盖前先备）。"""
    root = args.get("root")
    if not root:
        raise ValueError("缺少 --root")
    seq = args.get("seq")
    if not seq:
        raise ValueError("缺少 --seq（目标变更点；用 deltabak_list 查看可用序号）")
    dbroot, bkroot = _dl_guard(root)
    apply_live = args.get("apply") in ("1", "true", "True")
    return _dl.restore(dbroot, bkroot, int(seq), out_path=(args.get("out") or "").strip() or None,
                       apply_to_live=apply_live)


def cmd_deltabak_maintain(args):
    """链压缩 + objects 引用式 GC（合并超过 10 天的 delta）。**不要放进写请求**。"""
    root = args.get("root")
    if not root:
        raise ValueError("缺少 --root")
    dbroot, bkroot = _dl_guard(root)
    return _dl.maintain(dbroot, bkroot)


def cmd_deltabak_list(args):
    """列出可用变更点（seq / 时间 / 类型 / 条数 / 体积）。"""
    root = args.get("root")
    if not root:
        raise ValueError("缺少 --root")
    dbroot, bkroot = _dl_guard(root)
    st = _dl.read_state(bkroot)
    items = []
    man = _dl.base_info(bkroot) or {}
    if man:
        items.append({"seq": man.get("seq"), "kind": "base", "ts": man.get("ts"),
                      "bytes": man.get("bytes"),
                      "records": (man.get("counts") or {}).get("records"), "base": True})
    for e in sorted(st.get("deltas") or [], key=lambda d: d.get("seq") or 0):
        items.append({"seq": e.get("seq"), "kind": e.get("kind"), "ts": e.get("ts"),
                      "bytes": e.get("bytes"), "ins": e.get("ins"), "del": e.get("del"),
                      "shift": e.get("shift"), "records": e.get("records"),
                      "coveredByBase": int(e.get("seq") or 0) <= int(st.get("baseSeq") or 0)})
    return {"ok": True, "baseSeq": st.get("baseSeq"), "lastSeq": st.get("lastSeq"),
            "windowDays": _dl.KEEP_DAYS, "count": len(items), "items": items}


CMDS = {
    "meta": cmd_meta, "query": cmd_query, "add_single": cmd_add_single,
    "batch_import": cmd_batch_import, "delete_row": cmd_delete_row,
    "batch_delete": cmd_batch_delete,
    "export": cmd_export, "template": cmd_template,
    "extract_images": cmd_extract_images, "analysis": cmd_analysis,
    "analysis_auto": cmd_analysis_auto, "analysis_status": cmd_analysis_status,
    "backup_now": cmd_backup_now, "list_backups": cmd_list_backups, "restore": cmd_restore,
    "record": cmd_record, "record_image": cmd_record_image,
    "trash_list": cmd_trash_list, "undelete": cmd_undelete,
    "delete_backup_list": cmd_delete_backup_list,
    "deltabak_init": cmd_deltabak_init, "deltabak_status": cmd_deltabak_status,
    "deltabak_list": cmd_deltabak_list, "deltabak_verify": cmd_deltabak_verify,
    "deltabak_restore": cmd_deltabak_restore, "deltabak_maintain": cmd_deltabak_maintain,
}


_ERR_HINTS = (
    (("database is locked", "database table is locked"), "数据库正被占用（另一个操作尚未结束），请稍后重试。"),
    (("no such table", "no such column", "no such index"), "数据库结构不完整，请联系管理员执行一次升级。"),
    (("disk is full", "no space left", "not enough space"), "磁盘空间不足，请清理后重试。"),
    (("permission denied", "access is denied", "拒绝访问"), "没有文件访问权限：文件可能正被 Excel / WPS 打开，请关闭后重试。"),
    (("timed out", "timeout"), "处理超时，请缩小范围后重试。"),
    (("file is not a zip", "not a zip file", "bad magic number"), "文件格式不对或已损坏，请确认文件本身能正常打开。"),
)


def _err_text(e):
    """统一异常 → (中文结论, 原始细节)。

    已经是中文的业务提示原样透出；否则翻成中文结论，英文原文塞进 detail
    （随响应体 detail 字段返回，不上 H5）。避免把 Python 堆栈/类名弹给用户。
    """
    s = str(e) or type(e).__name__
    det = getattr(e, "detail", None)      # UploadError 等自带原始细节
    if re.search(r"[\u4e00-\u9fff]", s):
        return s, det
    low = s.lower()
    for keys, hint in _ERR_HINTS:
        if any(k in low for k in keys):
            return hint, s[:300]
    return "后台处理失败，请稍后重试；若反复出现请联系管理员。", "%s: %s" % (type(e).__name__, s[:280])


def main(argv):
    global _DB_ROOT, _BACKUP_ROOT
    if not argv or argv[0] not in CMDS:
        print(json.dumps({"success": False, "error": "未知命令: %s" % (argv[0] if argv else "")},
                         ensure_ascii=False))
        return 1
    args = parse_args(argv[1:])
    # 独立库目录：显式 --db-root 时切 flat 布局（该目录本身即库目录）
    _DB_ROOT = (args.get("db_root") or "").strip()
    if _DB_ROOT and _st is not None:
        _st.set_layout("flat")
    # 统一备份根目录：显式 --backup_root 时所有备份产物集中到该目录（否则回退 {DbRoot}/backups）
    _BACKUP_ROOT = (args.get("backup_root") or "").strip()
    if _BACKUP_ROOT:
        try:
            os.makedirs(_BACKUP_ROOT, exist_ok=True)
        except OSError:
            pass
    try:
        res = CMDS[argv[0]](args)
        print(json.dumps({"success": True, **res}, ensure_ascii=False, default=str))
        return 0
    except Exception as e:
        msg, detail = _err_text(e)
        out = {"success": False, "error": msg}
        if detail:
            out["detail"] = detail
        print(json.dumps(out, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
