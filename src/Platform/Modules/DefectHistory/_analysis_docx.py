# -*- coding: utf-8 -*-
"""生成 docx 分析报告：A4 竖向，标题 + 柱状图（图片）+ 数据明细（原生可编辑表格）。
数据表用 python-docx 原生表格 → 用户可直接编辑；A4 竖向可直接打印。

模板策略（2026-10-31 定为标准）：**模板一律代码内定义 / 内存组装**，磁盘上不存任何
.docx/.xlsx/.pdf 模板文件（公司加密策略会把写入过的 Office/PDF 变成 00005b00e58b8765 死档）。
详见下方「基础模板（标准实现）」小节。"""
import io, os
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager, rcParams
from docx import Document
from docx.shared import Pt, Cm, Inches, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml.ns import qn
from docx.oxml import OxmlElement

_FONT_REGISTERED = False

# ---------------------------------------------------------------- 基础模板（标准实现）
# 【2026-10-31 定稿：模板一律"代码内定义/内存组装"，不依赖任何 Office 格式的模板文件】
#
# 背景：公司加密策略会把**写入过的 Office/PDF 文件**加密成 00005b00e58b8765，永久不可读。
# python-docx 1.2.0 的 Document() 固定打开 site-packages\docx\templates\default.docx
# （该文件已被加密）→ 直接抛 PackageNotFoundError。
# 但同目录下的 default-docx-template\ **部件目录**（纯 XML/JPEG）仍完好，且它才是
# 官方构建 default.docx 的原料（含 theme/styles/numbering/settings/docProps 全套）。
#
# 因此标准做法分两层，且**永不读取 default.docx**：
#   ① 首选：把 default-docx-template\ 的部件在内存里 zip 成包 → 与官方 Document() 同源同样式；
#   ② 兜底：内置最小 OOXML 包（全部写在代码里，零外部文件依赖），保证任何环境都能出文档。
# 新增报告/模板一律照此办理：要么代码内定义，要么用非 Office 格式（JSON/Python 常量）承载。
import zipfile

_CT_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Default Extension="png" ContentType="image/png"/>'
    '<Default Extension="jpeg" ContentType="image/jpeg"/>'
    '<Default Extension="jpg" ContentType="image/jpeg"/>'
    '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
    '</Types>'
)

_RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
    '</Relationships>'
)

_DOC_RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
    '</Relationships>'
)

_DOC_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    '<w:body>'
    '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
    '<w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134" w:header="720" w:footer="720" w:gutter="0"/>'
    '</w:sectPr>'
    '</w:body></w:document>'
)

_STYLES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    '<w:docDefaults><w:rPrDefault><w:rPr>'
    '<w:rFonts w:ascii="Calibri" w:eastAsia="微软雅黑" w:hAnsi="Calibri" w:cs="Calibri"/>'
    '<w:sz w:val="21"/><w:szCs w:val="21"/>'
    '</w:rPr></w:rPrDefault>'
    '<w:pPrDefault><w:pPr><w:spacing w:after="0" w:line="240" w:lineRule="auto"/></w:pPr></w:pPrDefault>'
    '</w:docDefaults>'
    '<w:style w:type="paragraph" w:default="1" w:styleId="Normal">'
    '<w:name w:val="Normal"/><w:qFormat/></w:style>'
    '<w:style w:type="table" w:default="1" w:styleId="TableNormal">'
    '<w:name w:val="Normal Table"/><w:tblPr><w:tblCellMar>'
    '<w:top w:w="0" w:type="dxa"/><w:left w:w="108" w:type="dxa"/>'
    '<w:bottom w:w="0" w:type="dxa"/><w:right w:w="108" w:type="dxa"/>'
    '</w:tblCellMar></w:tblPr></w:style>'
    '<w:style w:type="table" w:styleId="TableGrid">'
    '<w:name w:val="Table Grid"/><w:tblPr><w:tblBorders>'
    '<w:top w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
    '<w:left w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
    '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
    '<w:right w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
    '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
    '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
    '</w:tblBorders></w:tblPr></w:style>'
    '</w:styles>'
)

# 已加密模板的文件头（公司加密策略）
_ENC_HEAD = b"\x00\x00[\x00\xe5\x8b\x87e"

_BUILTIN_PKG = None
_LIB_PKG = None
_OPEN_SOURCE = {"mode": ""}      # 便于测试/审计：记录本次用的是哪一层


def _builtin_package():
    """兜底层：内置最小 OOXML 包（零外部依赖）。"""
    global _BUILTIN_PKG
    if _BUILTIN_PKG is None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml", _CT_XML)
            z.writestr("_rels/.rels", _RELS_XML)
            z.writestr("word/document.xml", _DOC_XML)
            z.writestr("word/_rels/document.xml.rels", _DOC_RELS_XML)
            z.writestr("word/styles.xml", _STYLES_XML)
        _BUILTIN_PKG = buf.getvalue()
    return io.BytesIO(_BUILTIN_PKG)


def _template_parts_dir():
    """python-docx 发行包内 default-docx-template 部件目录（官方 default.docx 的原料）。"""
    import docx as _docx
    return os.path.join(os.path.dirname(_docx.__file__), "templates", "default-docx-template")


def _library_package():
    """首选层：把官方部件目录在内存里组装成 .docx 包（不读 default.docx）。
    任一必需部件缺失/不可读/已被加密 → 抛异常，由 _open_document 回落到内置包。"""
    global _LIB_PKG
    if _LIB_PKG is not None:
        return io.BytesIO(_LIB_PKG)
    d = _template_parts_dir()
    if not os.path.isdir(d):
        raise FileNotFoundError("模板部件目录不存在: %s" % d)
    required = ["[Content_Types].xml", "_rels/.rels", "word/document.xml", "word/styles.xml"]
    for rel in required:
        p = os.path.join(d, rel)
        if not os.path.isfile(p):
            raise FileNotFoundError("缺少必需部件: %s" % rel)
        with open(p, "rb") as f:
            if f.read(8) == _ENC_HEAD:
                raise ValueError("模板部件已被加密: %s" % rel)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for root, _dirs, files in os.walk(d):
            for fn in files:
                p = os.path.join(root, fn)
                arc = os.path.relpath(p, d).replace("\\", "/")
                with open(p, "rb") as f:
                    data = f.read()
                if data[:8] == _ENC_HEAD:      # 个别部件被加密 → 整包回落，避免半残文档
                    raise ValueError("模板部件已被加密: %s" % arc)
                z.writestr(arc, data)
    _LIB_PKG = buf.getvalue()
    return io.BytesIO(_LIB_PKG)


def _open_document():
    """标准入口：① 官方部件目录内存组装 → ② 内置最小包兜底。**永不打开 default.docx**。"""
    try:
        doc = Document(_library_package())
        _OPEN_SOURCE["mode"] = "library-parts"
        return doc
    except Exception:
        doc = Document(_builtin_package())
        _OPEN_SOURCE["mode"] = "builtin"
        return doc


def _register_zh_font():
    global _FONT_REGISTERED
    if _FONT_REGISTERED:
        return
    candidates = [r"C:\Windows\Fonts\simhei.ttf", r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simsun.ttc"]
    for f in candidates:
        if os.path.exists(f):
            try:
                font_manager.fontManager.addfont(f)
                _FONT_REGISTERED = True
                break
            except Exception:
                continue
    if _FONT_REGISTERED:
        try:
            prop = font_manager.FontProperties(fname=candidates[0])
            rcParams["font.sans-serif"] = [prop.get_name(), "DejaVu Sans"]
            rcParams["axes.unicode_minus"] = False
        except Exception:
            pass


_register_zh_font()

MODEL_COLORS_RGBA = ["#4472C4", "#ED7D31", "#70AD47", "#FFC000", "#7030A0",
                     "#E84C3D", "#2E9BD9", "#C00000", "#00B0F0", "#7F7F7F"]


def _wrap_label(name, max_units=8):
    """按估算宽度折行（中文≈2 单位、英文≈1 单位），返回多行文本（\n 分隔），保证完整显示不截断。"""
    def w(s):
        return sum(2 if ord(c) > 0x2E80 else 1 for c in s)
    parts = []
    cur = ""
    for ch in name:
        if cur and w(cur + ch) > max_units:
            parts.append(cur)
            cur = ch
        else:
            cur += ch
    if cur:
        parts.append(cur)
    return "\n".join(parts) if parts else ""


def _render_chart_png(title, lines, models, data):
    """只渲染柱状图（不含标题、不含数据表）→ PNG bytes。
    版式：堆叠柱（X=拉线，柱内按型号分段着色）；每个拉线的型号说明（色块+型号名，完整显示、
    超宽自动折行）放置在该拉线正下方（不再使用集中式图例，去除其它多余说明文本）。
    标题由 docx 段落承载（文档仅保留一个大标题），图表内不再重复。"""
    fig = plt.figure(figsize=(8.27, 6.6), dpi=150)
    fig.set_tight_layout(False)
    # 主 axes（柱状图）+ 下方透明 axes（柱下：拉线名 + 型号色块说明）
    ax = fig.add_axes((0.10, 0.38, 0.85, 0.56))
    n = len(lines)
    color_of = {m: MODEL_COLORS_RGBA[i % len(MODEL_COLORS_RGBA)] for i, m in enumerate(models)}
    group_data = {}
    for d in data:
        group_data.setdefault(d["line"], {})[d["model"]] = d["total"]
    max_total = max((sum(g.values()) for g in group_data.values()), default=1)
    y_max = max(5, ((max_total // 5) + 1) * 5)
    x = list(range(n))
    bottoms = [0] * n
    for m in models:
        vals = [group_data.get(line, {}).get(m, 0) for line in lines]
        ax.bar(x, vals, 0.55, bottom=bottoms, color=color_of[m], edgecolor="white", linewidth=0.5)
        bottoms = [b + v for b, v in zip(bottoms, vals)]
    ax.set_xticks([])
    ax.set_ylabel("单数", fontsize=10)
    ax.set_ylim(0, y_max)
    ax.set_yticks(range(0, y_max + 1, max(1, y_max // 5)))
    ax.grid(axis="y", linestyle="--", alpha=0.4)
    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)
    # 柱顶总单数标签
    for i, line in enumerate(lines):
        total = sum(group_data.get(line, {}).values())
        if total > 0:
            ax.text(i, total + y_max * 0.01, str(total), ha="center", va="bottom", fontsize=9, fontweight="bold")
    # 下方透明 axes：每个拉线正下方 = 拉线名 + 该拉线型号（色块+名称，完整显示可折行）
    # 先算每拉线标注总行数（拉线名折行 + 各型号折行），动态定 ylim
    per_line = []
    for line in lines:
        items = [m for m in models if group_data.get(line, {}).get(m, 0) > 0]
        rows = len(_wrap_label(line, 12).split("\n"))
        for m in items:
            rows += len(_wrap_label(m, 10).split("\n"))
        per_line.append(max(1, rows))
    # 该月无 IPQC/QA 记录时 lines 为空，max([]) 会抛 ValueError（2026-10-31 修）
    max_rows = max(per_line) if per_line else 1
    ax2 = fig.add_axes((0.10, 0.02, 0.85, 0.34))
    ax2.set_xlim(-0.5, n - 0.5)
    ax2.set_ylim(-0.3, max_rows + 0.6)
    ax2.axis("off")
    for i, line in enumerate(lines):
        items = [m for m in models if group_data.get(line, {}).get(m, 0) > 0]
        # 拉线名（顶部，可折行）
        lname = _wrap_label(line, 12)
        ax2.text(i, max_rows + 0.35, lname, ha="center", va="center", fontsize=9,
                 fontweight="bold", color="#334155", linespacing=1.2)
        # 型号 色块 + 名称（每行独立定位，超宽折行，缩小色块与文本间距）
        y = max_rows - 0.3
        for m in items:
            wrapped = _wrap_label(m, 10)
            subs = wrapped.split("\n")
            ax2.add_patch(plt.Rectangle((i - 0.30, y - 0.15), 0.20, 0.30,
                                        facecolor=color_of[m], edgecolor="none"))
            for li, ln in enumerate(subs):
                ax2.text(i - 0.04, y - li * 0.34, ln, ha="left", va="center",
                         fontsize=7.5, color="#475569")
            y -= len(subs) * 0.58
    buf = io.BytesIO()
    plt.savefig(buf, format="png", dpi=150, bbox_inches=None, facecolor="white")
    plt.close(fig)
    buf.seek(0)
    return buf.getvalue()


def _set_cell_bg(cell, hexcolor):
    """设置单元格底纹（浅蓝表头）"""
    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), hexcolor)
    tcPr.append(shd)


def _write_analysis_docx(out, title, lines, models, data):
    """生成 docx：A4 竖向，标题 + 柱状图 + 可编辑数据表。"""
    doc = _open_document()
    # 文档属性（Word「文件-信息」里的标题/作者，便于归档检索）
    try:
        cp = doc.core_properties
        cp.title = title
        cp.author = "不良履历质量分析"
        cp.comments = "自动生成：不良履历模块（数据源=最新数据库）"
    except Exception:
        pass
    # A4 竖向 + 页边距
    sec = doc.sections[0]
    sec.page_width = Cm(21.0)
    sec.page_height = Cm(29.7)
    sec.left_margin = sec.right_margin = Cm(2.0)
    sec.top_margin = sec.bottom_margin = Cm(2.0)
    # 默认字体（中文）
    style = doc.styles["Normal"]
    style.font.name = "微软雅黑"
    style.font.size = Pt(10.5)
    style.element.rPr.rFonts.set(qn("w:eastAsia"), "微软雅黑")

    # 标题（28 号加粗居中，文档唯一大标题）
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = p.add_run(title)
    run.font.size = Pt(28)
    run.font.bold = True

    # 柱状图
    png = _render_chart_png(title, lines, models, data)
    pic_p = doc.add_paragraph()
    pic_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = pic_p.add_run()
    run.add_picture(io.BytesIO(png), width=Cm(16.5))

    # 数据明细标题
    p = doc.add_paragraph()
    p.space_before = Pt(10)
    run = p.add_run("数据明细（按拉线 × 型号）")
    run.font.bold = True
    run.font.size = Pt(12)

    # 可编辑数据表
    table_lines = ["拉线", "型号", "IPQC", "QA", "合计"]
    cell_text = [[d["line"], d["model"], str(d["ipqc"]), str(d["qa"]), str(d["total"])] for d in data]
    if not cell_text:
        cell_text = [["(无数据)", "", "", "", ""]]
    tbl = doc.add_table(rows=1 + len(cell_text), cols=5)
    tbl.style = "Table Grid"
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    # 表头
    for c, h in enumerate(table_lines):
        cell = tbl.cell(0, c)
        cell.text = h
        cell.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER
        for run in cell.paragraphs[0].runs:
            run.font.bold = True
        _set_cell_bg(cell, "DDEBF7")
    # 数据
    for ri, row in enumerate(cell_text, start=1):
        for ci, v in enumerate(row):
            cell = tbl.cell(ri, ci)
            cell.text = str(v)
            cell.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER
            if ri % 2 == 0:
                _set_cell_bg(cell, "F2F7FC")
    # 列宽
    widths = [Cm(2.6), Cm(5.6), Cm(2.4), Cm(2.4), Cm(2.4)]
    for ri in range(len(tbl.rows)):
        for ci, w in enumerate(widths):
            tbl.cell(ri, ci).width = w

    os.makedirs(os.path.dirname(out), exist_ok=True) if os.path.dirname(out) else None
    doc.save(out)
    return out
