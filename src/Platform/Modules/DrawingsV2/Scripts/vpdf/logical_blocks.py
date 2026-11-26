# -*- coding: utf-8 -*-
"""
逻辑图块提取器 —— 产出 `logical-blocks/1` 契约（方案 §0.5 / §2 / §4）。

设计要点（对应 docs/逻辑图块方案_2026-09-26.md）：
- 图块 = 元素逻辑集合 + 包围盒（**非物理切块**）：PDF 只读，元素保留**全局归一化坐标**。
- 几何层复用 v8.4 部位分离（tools/_extract_separate.py，八图基线已固化）。
- 本模块新增：元素 5 分类（a/b/c/d/e）、块以打标内容命名（name/name_fp）、
  空块判定 has_marking（文本层 + 图形 + 局部高分辨率 OCR 三路证据，§2.2）、view_hint。

用法（CLI）：
    python logical_blocks.py --pdf=<pdf> [--json-out=<path>] [--no-ocr]
    python logical_blocks.py --pid=67
    python logical_blocks.py --pid=66 --override=data/drawingsv2_blocks_override/66.json

人工块框 override（2026-09-30，66/72 密排图纸专用）：
    --override 指向 JSON：{"blocks": [{"bbox_pt": [x0,y0,x1,y1], "name"?: str, "view_hint"?: str}, ...]}
    存在 override 时跳过 v8.4 部位分离（_extract_separate 聚集），直接以人工 bbox 走
    既有 _elements_in_block 元素提取/5 分类/判空/命名链路 —— 分块由人工标定，语义层零改动。
    algo_version 记为 v8.4+override（block_key 随之变化，不与自动提取的历史结论混键）。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

try:
    import fitz  # PyMuPDF
except Exception:  # pragma: no cover
    fitz = None

HERE = os.path.dirname(os.path.abspath(__file__))     # .../Scripts/vpdf
SCRIPTS = os.path.dirname(HERE)                       # .../DrawingsV2/Scripts
# vpdf → Scripts → DrawingsV2 → Modules → Platform → src → 项目根（6 级）
PROJECT = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", "..", ".."))
SEPARATE = os.path.join(PROJECT, "tools", "_extract_separate.py")
PY = sys.executable

# 元素唯一性判别的底层层（2026-11-25）：四个文本来源共用同一道门槛，
# 判据与阈值推导见 element_unify.py 模块头。V2_UNIFY=off 可整体回滚。
try:
    from .element_unify import unify_elements
except Exception:  # 直接以脚本方式运行（无包上下文）
    try:
        from element_unify import unify_elements
    except Exception:  # pragma: no cover
        unify_elements = None

SCHEMA = "logical-blocks/1"
ALGO = "v8.4"
SEPARATOR = "｜"          # §0.5.3.1 命名分隔符
NAME_MAX = 120            # 块名总长上限
ITEM_MAX = 40             # 单条文本上限
LOW_CONF = 0.60           # OCR 低置信阈值（低于此记 low_conf，命中走黄）


# ---------------- 归一化 / 命名（§0.5.3.1） ----------------

def _halfwidth(s: str) -> str:
    out = []
    for ch in s:
        code = ord(ch)
        if code == 0x3000:
            out.append(" ")
        elif 0xFF01 <= code <= 0xFF5E:
            out.append(chr(code - 0xFEE0))
        else:
            out.append(ch)
    return "".join(out)


def normalize(s: str) -> str:
    """命中检索用的归一化：全角转半角 + 小写 + 仅保留字母数字。"""
    return re.sub(r"[^0-9a-z]", "", _halfwidth(s or "").lower())


def _clip(s: str, n: int = ITEM_MAX) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[:n - 1] + "…"


def build_name(texts: List[str], view_hint: str = "", dup_seq: int = 0) -> str:
    """按阅读序拼接块名（§0.5.3.1 A）。"""
    parts, total = [], 0
    for t in texts:
        t = _clip(t)
        if not t:
            continue
        add = len(t) + (1 if parts else 0)
        if total + add > NAME_MAX - 8:          # 预留 "…(+k 条)" 与消歧后缀
            break
        parts.append(t)
        total += add
    name = SEPARATOR.join(parts)
    if not name:
        return ""
    if dup_seq > 0:
        name = "%s #%d" % (name, dup_seq + 1)
    return name


# ---------------- 元素分类（§2，5 类） ----------------

def _is_dim_text(t: str) -> bool:
    """d 类：CAD 尺寸/标注（旧的一维字符判据）。

    ⚠ **已不再作为主判据**（2026-09-27 L0+L1 改造），保留仅为兼容与对照。
    新链路一律走 :func:`classify_text` —— 实证表明纯字符维度不可判定：
    p50 的 `200512` 与 `1250001` 同字体同字号同行，字符形态完全同分布。
    """
    s = (t or "").strip()
    if not s:
        return False
    if re.fullmatch(r"[\d\.\+\-±×xX/°′″,\s]*\d[\d\.\+\-±×xX/°′″,\s]*", s):
        return True
    if re.match(r"^[RrCc]?\d+(\.\d+)?$", s):
        return True
    if s in {"Ø", "φ", "R", "C"} or re.match(r"^[ØφRCSr]\s?\d", s):
        return True
    return False


# ==============================================================================
# L0 + L1 分类改造（2026-09-27 用户授权实施）
#
# 【为什么要改】实证：p50 的 `200512` 与 `1250001` 同字体(CenturyGothic)·同字号(10.97)·同行，
#   字符形态完全同分布 —— **只看字符串这个维度不可判定**。旧规则不仅误杀真内容，它自认为
#   "对"的样本也是错的：`200512` 的同行伙伴是 `B280001`/`QHRW5`，本就是打标内容。
#
# 【L1 分类体系】d 类拆三类，把"为什么排除"写准确：
#   dim  = 线性尺寸（有量纲证据：Ø/R/C/±/°/mm/带小数）
#   meta = 图纸元信息（日期·版本·修订记录·标注序号）——不该参与匹配，但**它并不是尺寸**
#   note = 说明性文字（工艺说明词，用户拍板：即使分进图块也须舍弃）
#
# 【L0 三路上下文证据】全部取自 PDF 自带信息，每张图纸内部自举，不需要跨图纸先验：
#   ① 簇传播  ：同 (font, size) 印刷样式簇内存在「明确内容成员」→ 形态模糊成员整簇拉回 text
#   ② 标签伴随：邻近 ≤ max(45pt, 8×字号) 存在以「：」结尾或含标签词的中文串 → 该串是标签的值
#   ③ 量纲边界：≥7 位纯整数不可能是 mm 线性尺寸（那已是百公里级）→ 不许判 dim，改判 meta
#      （这条是物理先验，不是「≥7 位就豁免」的凑数名单）
# ==============================================================================

_NOTE_HINTS = ("说明", "注：", "备注", "技术要求", "注意", "此处", "放大", "详见", "见图", "比例",
               # ↓ 工艺说明词（2026-09-27 用户实证补充：「丝印」这类工艺词是说明，非打标内容）
               "丝印", "丝网", "移印", "烫金", "镭雕", "激光打标", "打标内容", "喷码", "刻字",
               "印刷", "LOGO位置", "logo位置", "图案位置",
               # ↓ 2026-09-29 真实照片复验补：A/B 作业面视图标签 + 刻印工艺说明 + 以实际生产为准类
               #   （这些被分进图块后属说明性/视图标识，非打标内容，须舍弃，否则虚增高「缺标」红）
               "刻印", "居中", "作业", "视图", "剖面", "以实际", "位置居中", "说明文字",
               "铭牌贴", "贴纸", "贴于", "粘贴")


def _is_note_text(t: str) -> bool:
    """d 类：说明性文字（用户拍板：即使分进图块也须舍弃）。"""
    s = (t or "").strip()
    if not s:
        return False
    if any(h in s for h in _NOTE_HINTS) and len(s) < 40:
        return True
    return False


# ① 日期/版本号形态（图纸元信息，不是尺寸）
_META_DATE_RE = re.compile(r"^\d{2,4}[./\-]\d{1,2}[./\-]\d{1,2}$")

# ② 强 dim 形态：必须带「量纲」证据，而不是「看着像数字」
_DIM_STRONG_RES = (
    re.compile(r"^[ØΦφ⌀]\s?\d"),                                  # 直径符号
    re.compile(r"^[RrSsCcMm][Rr]?\s?\d+(\.\d+)?$"),                # 半径/球径/倒角/螺纹 R5 C2 M8
    re.compile(r"^\d+(\.\d+)?\s?(mm|cm|m|°|′|″|%)$"),              # 显式单位
    re.compile(r"±"),                                              # 公差
    re.compile(r"^\d{1,5}\.\d{1,4}$"),                             # 线性尺寸多为小数值
    re.compile(r"^\d{1,5}\s?[xX×]\s?\d{1,5}(\s?[xX×]\s?\d{1,5})?$"),  # 乘法式尺寸 12x45
    re.compile(r"^\d{1,4}°$"),                                     # 角度
)

# ③ 「标签」判据：以「：」结尾，或含标签词 —— 用于②号上下文证据
_LABEL_WORDS = ("热线", "电话", "TEL", "FAX", "编号", "料号", "图号", "型号", "序列号",
                "二维码", "条码", "版本", "日期", "地址", "网址", "邮箱", "EMAIL", "SN")


def _is_label_text(t: str) -> bool:
    """是否为「标签」串（`服务热线：`、`下盖二维码格式：`、`内容以实际生产为准` → False）。"""
    s = (t or "").strip()
    if not s:
        return False
    if re.search(r"[：:]\s*$", s):
        return True
    u = s.upper()
    return any(w in u for w in _LABEL_WORDS)


def _is_content_shape(s: str) -> bool:
    """字符形态上**明确是打标内容**（确定性形态，不需要上下文）。"""
    if re.search(r"[\u4e00-\u9fff]{2,}", s):
        return True                                     # ≥2 连续中文
    if re.search(r"[A-Za-z]", s) and re.search(r"\d", s) and len(s) >= 4:
        return True                                     # 字母+数字混合 ≥4（型号码 B280001、QHRW5）
    if re.search(r"[-_/.]", s) and len(s) >= 5:
        # ⚠ 排除「纯数字 + 单一小数点 + 空白」的残损尺寸（OCR 噪声，实证：p67 `83. 2`）。
        #   它满足「含分隔符且 ≥5」的字面条件，但没有任何结构化编码特征。
        if re.fullmatch(r"[\d\s.]+", s):
            return False
        return True                                     # 结构化编码（400-860-1111、02-HYXC-VH01GZ）
    if re.fullmatch(r"[A-Za-z]{4,}", s):
        return True                                     # 英文词 ≥4（YORK、VRF）
    return False


class PageTextCtx:
    """整页文本层上下文 —— L0 ①②号证据的数据源。

    只在「文本层（a 类）」span 上有意义；OCR 来源（b/e 类）没有 font/精确坐标，
    因此走不到①②，只会用到③（量纲边界）与字符形态，属可接受降级（宁黄勿漏）。
    """

    def __init__(self, spans: List[Tuple[str, Any, str, float]]):
        self._spans = spans                      # [(text, fitz.Rect, font, size)]
        clusters: Dict[Tuple[str, float], List[str]] = {}
        for t, r, f, sz in spans:
            clusters.setdefault((f, sz), []).append(t)
        # 簇内只要有任一「确定性内容」成员 → 该印刷样式整体视为内容簇
        self._content_clusters = {k for k, v in clusters.items()
                                  if any(_is_content_shape(x) for x in v)}
        self._labels = [(t, r) for t, r, f, sz in spans if _is_label_text(t)]

    def in_content_cluster(self, font: Optional[str], size: Optional[float]) -> bool:
        if not font or not size:
            return False
        return (font, round(float(size), 2)) in self._content_clusters

    def near_label(self, rect: Any, size: Optional[float]) -> bool:
        """矩形窗口内是否存在标签串（用矩形窗而非圆距离，兼容「同行但较远」排版）。"""
        if rect is None:
            return False
        rad = max(45.0, 8.0 * float(size or 0))
        cx = (rect.x0 + rect.x1) / 2
        cy = (rect.y0 + rect.y1) / 2
        for t, r in self._labels:
            ox = (r.x0 + r.x1) / 2
            oy = (r.y0 + r.y1) / 2
            if abs(ox - cx) <= rad and abs(oy - cy) <= rad:
                return True
        return False


def classify_text(t: str, ctx: Optional["PageTextCtx"] = None,
                  font: Optional[str] = None, size: Optional[float] = None,
                  rect: Any = None) -> str:
    """元素分类（L0+L1）。返回 text / dim / meta / note。

    :param ctx:  整页文本层上下文；None 时退化为纯字符规则（OCR 来源走这条路）
    :param font: span 字体名（a 类才有）
    :param size: span 字号（a 类才有）
    :param rect: span 包围盒（a 类才有）
    """
    s = (t or "").strip()
    if not s:
        return "text"

    # --- 0) 说明性文字优先（用户拍板：即使分进图块也须舍弃） ---
    if _is_note_text(s):
        return "note"

    # --- 0.5) 括号/方括号包裹的尺寸（如 `(2.6)`）：剥离外壳后走【强 dim】判据 ---
    #   【2026-09-29 真实照片复验】A/B 作业面块内 `(2.6)` 这类公差标注被括号破坏纯数字形态，
    #   旧链路误判 text → 参与匹配虚增红。剥离括号后 `2.6` 命中强 dim（带小数线性尺寸）判 non-participate。
    #   ⚠ 只用 _DIM_STRONG_RES（带量纲/小数形态），**不用**宽松的 _is_dim_text 兜底——
    #     否则会把带括号的电话号码 `(400-620-6607)` 这类纯数字/短横串也误判为 dim 而误删真实内容。
    s2 = s.strip("()[]（）【】")
    if s2 and s2 != s:
        for r in _DIM_STRONG_RES:
            if r.search(s2) or r.match(s2):
                return "dim"

    # --- 1) meta：日期 / 版本号形态（它可能只是碰巧像数字，但绝不是线性尺寸） ---
    if _META_DATE_RE.match(s):
        return "meta"

    # --- 2) 强 dim：必须带量纲证据 ---
    if any(r.search(s) or r.match(s) for r in _DIM_STRONG_RES):
        return "dim"

    # --- 2.5) 标注序号：孤立的 1~2 位纯数字（装配气泡序号 / 页码 / 修订行号）。
    #           实测风险：它们与内容同簇会被①号证据误拉回 text，但照片侧永远找不到 → 白送一个红。
    #           打标内容不会是单个 1~2 位数字，故先于上下文裁决拦截。
    if re.fullmatch(r"\d{1,2}", s):
        return "meta"

    # --- 3) 形态明确是内容 → text（无需上下文） ---
    if _is_content_shape(s):
        return "text"

    # --- 4) 形态模糊（多为纯数字）→ 交给上下文裁决 ---
    if ctx is not None:
        if ctx.in_content_cluster(font, size):
            return "text"                       # ① 簇传播
        if ctx.near_label(rect, size):
            return "text"                       # ② 标签伴随

    # --- 5) 量纲边界：≥7 位纯整数不可能是 mm 线性尺寸 → 不许判 dim，落 meta（不确定） ---
    if re.fullmatch(r"\d{7,}", s):
        return "meta"

    # --- 6) 其余（≤6 位纯数字 / 极短串）维持旧行为 ---
    return "dim" if _is_dim_text(s) else "text"


# ---- OCR 噪声判据（2026-09-27 用户实证驱动）----
# 背景：块级局部 OCR 会把图纸上的装饰纹、结构线误识别成短串（实证：p67 `RK+n 2`、
# p52 `GD`/`GYD`）。这些串被当成打标内容 → 假「有内容」→ 比对时产生**假黄**，
# 属于用户明确要求杜绝的「无内容块造成的干扰」。
# ⚠ 本判据**只作用于 OCR 来源（b/e 类）**；文本层（a 类）提取可靠，不受约束，
#    以免误杀真实打标内容（宁黄勿漏）。
_ILLEGAL_CHARS = set("+'`~*&%$#@!?<>{}[]|\\^")

# 【2026-11-26 窄口径放行】纯英文多词打标（如 `LOW VOLTAGE`）：
#   旧规则只接受 `[A-Za-z]{4,}` 整串，带空格的英文词组一律判噪声 → 图纸侧漏提、
#   照片侧读成无空格的 `LOWVOLTAGE` 后变假黄（#1952 实证）。
#   放行条件刻意收窄：每个单词均 ≥3 个字母、仅字母与空格、至少两个词。
#   不放行 `A B`（单字母位号）、`13.5 Z`（尺寸/序号）、`AC-L`（由下方端子分支处理）。
_MULTI_WORD_EN_RE = re.compile(r"^[A-Za-z]{3,}(?: +[A-Za-z]{3,})+$")


def _is_valid_marking(t: str) -> bool:
    """OCR 来源文本是否算【有效打标内容】。"""
    s = (t or "").strip()
    if len(s) < 2:
        return False
    if any(c in _ILLEGAL_CHARS for c in s):
        return False                                   # 乱码特征（RK+n 2 / 2'0+88）
    if re.search(r"[\u4e00-\u9fff]{2,}", s):
        return True                                    # ≥2 连续中文
    if re.search(r"[\u4e00-\u9fff]", s) and \
            len(re.sub(r"[-_./:\s]", "", s)) >= 2:
        return True                                    # 分隔符隔开的中文词组 ≥2 字（开/关；2026-10-01 实证：
                                                       # 「开/关」被斜杠隔开不满足连续双汉字、长度 3 不满足
                                                       # 结构化编码 ≥5，被误杀 → JQ 面板开/关假黄根因）
    if re.fullmatch(r"[A-Za-z]{1,3}", s):
        return False                                   # 纯字母 ≤3 位 → 噪声（GD / GYD）
    if re.search(r"[A-Za-z]", s) and re.search(r"\d", s) and len(s) >= 4:
        return True                                    # 字母+数字混合 ≥4（型号码）
    if re.fullmatch(r"\d{3,}", s):
        return True                                    # 纯数字 ≥3 位
    if re.search(r"[-_./:]", s) and len(s) >= 5:
        return True                                    # 结构化编码（02-HYXC-VH01GZ）
    if re.fullmatch(r"[A-Za-z]{4,}", s):
        return True                                    # 英文词 ≥4 位：保守保留（宁黄勿漏）
    if _MULTI_WORD_EN_RE.fullmatch(s):
        return True                                    # 纯英文多词：每词≥3字母（LOW VOLTAGE）
    # 端子/位号标识：字母+分隔符+字母（或字母数字），如 AC-L / AC-N / L-N / S1-N。
    # 【2026-10-12 用户指正实证】此前这类真实打标内容被「结构化编码需 len≥5」与
    # 「纯字母≤3位判噪声」两条夹击中判 False → 图上有字却永不参与对比。
    # 用户明确指出真实文本就是 AC-L / AC-N（p49新块5 / p67blk#2 各 2 处，转曲轮廓、
    # 90° 旋转）。全库 274 个 distinct 元素回归：新增本分支 False→True 翻转 = **0 个**，
    # 即纯增量、不改任何既有结论。
    if re.fullmatch(r"[A-Za-z]{1,3}[-_./:][A-Za-z0-9]{1,3}", s):
        return True
    return False


def _norm_text(s: str) -> str:
    """文本提取「采信规则」用的归一化：小写 + 去空白与常见标点（保留汉字）。
    用于把文本层原文与 OCR 结果放在同一可比集合里判定「是否同一处文本」。"""
    s = (s or "").lower()
    return re.sub(r"[\s\-.,:;()/\\|]", "", s)


def _ocr_conflicts_text_layer(tn: str, a_norm: set) -> bool:
    """采信规则核心判定：OCR 候选 tn 是否与文本层原文重叠。
    """
    if not tn:
        return True                                    # 空串视为噪声，不计入
    if tn in a_norm:
        return True
    for a in a_norm:
        if not a:
            continue
        if a in tn and len(a) >= max(3, 0.6 * len(tn)):
            return True
    return False


def _core_norm(s: str) -> str:
    """OCR 重复变体去重用的强归一化：小写 + 仅保留字母/数字/汉字（去尽所有标点、括号、空白）。
    例：`()NFC便捷控制` 与 `(NFC便捷控制` 均归为 `nfc便捷控制` → 判定为同一处文本的双检出。"""
    s = (s or "").lower()
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", s)


# ---------------- 块级局部 OCR（b/e 类，§2.2 铁律参数） ----------------

_OCR = None
_OCR_FAILED = False


def _get_ocr():
    """复用 vpdf/fallback.py 里已调优的 RapidOCR 单例。
    ⚠ 不要自己 new RapidOCR：Det 组 kwargs 必须同时带 det_model_path，
    否则 UpdateParameters 访问 det_dict['model_path'] 直接 KeyError（既有坑）。
    且 det_limit_side_len 必须保持 736（降档会用召回换时延，已实证否决）。"""
    global _OCR, _OCR_FAILED
    if _OCR is not None or _OCR_FAILED:
        return _OCR
    try:
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        from fallback import _get_ocr as _fallback_get_ocr
        _OCR = _fallback_get_ocr()
    except Exception as e:
        print("  [warn] RapidOCR 不可用，b/e 类识别降级为空: %s" % e)
        _OCR_FAILED = True
    return _OCR


def _ov_ratio(a, b):
    """两矩形交叠比例（交集 / 较小者面积）。用于旋转补检与原向结果的空间去重。"""
    try:
        it = a & b
        if it.is_empty:
            return 0.0
        return it.get_area() / max(1e-9, min(a.get_area(), b.get_area()))
    except Exception:
        return 0.0


def _unrotate_box(r0, r1, c0, c1, base_h, base_w, mode):
    """把旋转图上的框（未补白坐标，行[r0,r1]列[c0,c1]）反算回原图 base 的框。
    mode: 'cw'（ROTATE_90_CLOCKWISE）或 'ccw'。返回 base 的 (y0,y1,x0,x1)。
    依据 cv2：cw: dst[r,c]=src[base_h-1-c, r]；ccw: dst[r,c]=src[c, base_w-1-r]。"""
    if mode == 'cw':
        return (base_h - 1 - c1, base_h - 1 - c0, r0, r1)
    return (c0, c1, base_w - 1 - r1, base_w - 1 - r0)


def ocr_block(page, rect, dpi_list=(300, 400), pad_px=64, mask_rects=None, rotations=False):
    """块包围盒局部高分辨率 OCR（双分辨率投票）。返回 [(text, conf, page_rect)]。

    page_rect: 检出文字在【页面坐标系】（remove_rotation 之后，与块 bbox/元素
        bbox_norm 同系）的外接矩形；由 RapidOCR 检测框反算（dpi 比例）。

    mask_rects: 文本层 span 包围盒（page 坐标系）列表，OCR 前涂白，避免 a 类重复。

    rotations=True 时【额外】做 90°/270° 方向重试，只保留【映射回页面后是竖长框】
        的检出（与原向结果按 _ov_ratio≥0.3 空间去重、保留高置信读法）。

        ⚠⚠ 默认 rotations=False —— 2026-10-12 端到端实测判定为【净回归】，已关闭：
        ① 目标零收益：p49 新块5「地暖阀/禁止强电」conf 前后不变(0.689/0.712)，
           它们本就是横排字（原向 300dpi 已读出 0.710/0.734），并非旋转字；
        ② 引入误报：p67 blk#5 空块多出 curve_text '(9 D'(0.576)，empty_reason
           从 ocr_noise_only 变 override_forced_empty；
        ③ 噪声泛滥：全图 3x3 分块扫描(p49/p67)旋转检出绝大多数是尺寸标注
           ('88±0.2'/'26.1±2'/'10.4 12.4±(')与标题栏竖排残字('标设校审'/'角料例')，
           classify_text=='text' + _is_valid_marking 只能挡掉一部分。
        真正需要它的是「AC」插座标记内的 90° 旋转字（p49 新块5 / p67 blk#2 各两处，
        渲染 outputs/_vf01_actual_zoom.png、_p67_actual_zoom.png 确认），但定点强放大
        +300/400/600dpi+形态学 dilate/close 实测【读不出完整 ACTUAL】，最优仅
        'AC-N'(0.79)——残缺读法入参与对比会产生新的错误标示，故暂不启用。
        待有可靠读法（矢量轮廓重建 / 更高 dpi）后再开。调用点见 _elements_in_block。
    """
    ocr = _get_ocr()
    if ocr is None:
        return []
    import numpy as np
    import cv2
    orig: List[tuple] = []      # (txt, conf, page_rect) 原向（横排为主）
    rot_hits: List[tuple] = []  # (txt, conf, page_rect) 旋转补检且映射后为竖长框
    for dpi in dpi_list:
        try:
            pix = page.get_pixmap(dpi=dpi, clip=rect)
        except Exception:
            continue
        arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
        if pix.n >= 3:
            base = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY if pix.n == 3 else cv2.COLOR_RGBA2GRAY)
        else:
            base = arr[:, :, 0] if arr.ndim == 3 else arr
        if base is None or base.size == 0:
            continue
        if mask_rects:
            scale = float(dpi) / 72.0
            for mr in mask_rects:
                m = mr & rect
                if not m or m.is_empty:
                    continue
                ix0 = max(0, int(round((m.x0 - rect.x0) * scale)))
                iy0 = max(0, int(round((m.y0 - rect.y0) * scale)))
                ix1 = min(base.shape[1], int(round((m.x1 - rect.x0) * scale)))
                iy1 = min(base.shape[0], int(round((m.y1 - rect.y0) * scale)))
                if ix1 > ix0 and iy1 > iy0:
                    base[iy0:iy1, ix0:ix1] = 255
        base_h, base_w = base.shape[:2]
        scale = float(dpi) / 72.0

        def _ocr_boxes(img, map_fn):
            img = cv2.copyMakeBorder(img, pad_px, pad_px, pad_px, pad_px,
                                     cv2.BORDER_CONSTANT, value=255)
            try:
                res, _ = ocr(img)
            except Exception:
                return
            for item in (res or []):
                txt = (item[1] or "").strip()
                if not txt:
                    continue
                conf = float(item[2]) if len(item) > 2 else 0.0
                try:
                    pts = item[0] if item and len(item) > 0 else None
                    if pts and len(pts) >= 4:
                        xs = [float(p[0]) for p in pts]
                        ys = [float(p[1]) for p in pts]
                        by0, by1, bx0, bx1 = map_fn(min(ys) - pad_px, max(ys) - pad_px,
                                                     min(xs) - pad_px, max(xs) - pad_px)
                        pr = fitz.Rect(rect.x0 + bx0 / scale, rect.y0 + by0 / scale,
                                       rect.x0 + bx1 / scale, rect.y0 + by1 / scale)
                        yield txt, conf, pr
                except Exception:
                    continue

        def _identity(y0, y1, x0, x1):
            return y0, y1, x0, x1

        # 原向（保持原行为逐字等价）
        for txt, conf, pr in _ocr_boxes(base, _identity):
            orig.append((txt, conf, pr))

        # 旋转补检（仅首个 dpi，控制开销）：只收映射后为竖长框的
        if rotations and dpi == dpi_list[0]:
            for mode, code in (('cw', cv2.ROTATE_90_CLOCKWISE),
                               ('ccw', cv2.ROTATE_90_COUNTERCLOCKWISE)):
                rot = cv2.rotate(base, code)

                def _map(y0, y1, x0, x1, mode=mode):
                    return _unrotate_box(y0, y1, x0, x1, base_h, base_w, mode)

                for txt, conf, pr in _ocr_boxes(rot, _map):
                    if pr.height > pr.width * 1.25:
                        rot_hits.append((txt, conf, pr))

    # 旋转补检与原向结果按空间去重：同一处文字保留高置信读法；
    # 原向未覆盖(无重叠)的竖排文字作为新增补入。
    for rtxt, rconf, rrect in rot_hits:
        bi, bov = -1, 0.0
        for i, (otxt, oconf, orect) in enumerate(orig):
            if orect is None or rrect is None:
                continue
            ov = _ov_ratio(rrect, orect)
            if ov > bov:
                bov, bi = ov, i
        if bi >= 0 and bov >= 0.3:
            if rconf > orig[bi][1]:
                orig[bi] = (rtxt, rconf, rrect)   # 竖排正确读法替换原向乱识
        else:
            orig.append((rtxt, rconf, rrect))     # 原向没检出的竖排文字 → 新增

    # 按文本去重保留高置信（保持原返回语义）
    best: Dict[str, tuple] = {}
    for txt, conf, pr in orig:
        if txt not in best or conf > best[txt][0]:
            best[txt] = (conf, pr)
    return [(k, v[0], v[1]) for k, v in best.items()]


# ---------------- view_hint 推断（§3.1，10 值） ----------------

def _quadrant_rescan(page, bb, W, H, mask_rects=None):
    """2x2 象限高分辨率补扫（象限间重叠 20%）。
    【2026-09-27 实证驱动】p67-P2 的 YORK logo（4 位字母）在整块 300/400dpi 下
    漏检（只出 VRF 0.57），但右下角小区域 300dpi 即可检出（0.72）。
    触发条件：整块 OCR 无有效内容（将判空）→ 补扫保召回，避免误杀小 logo 部位。
    ⚠ 这是在【保召回】而非降参数换时延，不违反既有铁律；只对将判空的块触发，
      每块仅 4 次小区域 600dpi OCR，开销可控（离线建库阶段）。
    mask_rects: 同 ocr_block，补扫前同样涂白文本层 span，避免重复检出 a 类。"""
    x0, y0, x1, y1 = bb
    w, h = x1 - x0, y1 - y0
    ow, oh = w * 0.6, h * 0.6
    quads = [
        fitz.Rect(x0, y0, x0 + ow, y0 + oh),                       # 左上
        fitz.Rect(x1 - ow, y0, x1, y0 + oh),                       # 右上
        fitz.Rect(x0, y1 - oh, x0 + ow, y1),                       # 左下
        fitz.Rect(x1 - ow, y1 - oh, x1, y1),                       # 右下
    ]
    seen: set = set()
    out = []
    for q in quads:
        q = fitz.Rect(max(0, q.x0), max(0, q.y0), min(W, q.x1), min(H, q.y1))
        if q.is_empty or q.get_area() < 50:
            continue
        for txt, conf, prect in ocr_block(page, q, dpi_list=(600,), mask_rects=mask_rects):
            if txt not in seen:
                seen.add(txt)
                out.append((txt, conf, prect))
    return out


def infer_view_hint(texts: List[str], w: float, h: float, area_pct: float,
                    n_img: int, n_draw: int) -> str:
    blob = " ".join(texts)
    ratio = (w / h) if h else 1.0
    if re.search(r"\b[RrCcUu]\s?\d{1,4}\b", blob) and re.search(r"\d{3,}", blob) and n_draw > 200:
        return "PcbBoard"
    if n_img > 0 and not texts:
        return "QrFace"
    if re.search(r"二维码|QR", blob):
        return "QrFace"
    if re.search(r"服务热线|热线|400-|400\d", blob) and area_pct < 6.0:
        return "Nameplate"
    if re.search(r"顶视|上盖|顶面", blob):
        return "TopView"
    if re.search(r"底视|底座|下盖|底面", blob):
        return "Bottom"
    if re.search(r"背视|接线|端子|DC\s?\d|LOW VOLTAGE|禁止强电", blob, re.I):
        return "Back"
    if re.search(r"侧视|侧面", blob):
        return "Side"
    if ratio < 0.35 or ratio > 2.8:
        return "Side"
    if area_pct >= 7.0:
        return "Front"
    return "Unspecified"


# ---------------- 元素提取（PDF 只读，全局归一化坐标） ----------------

# ---------------- 矢量 c 类启用范围（drawing_key 白名单） ----------------
# 【2026-10-08 A/B 回归实证】（outputs/_ab_regression_vec.py + _sheet_p*.png 抽样渲染）：
#   ▶ 白名单内（VQ/VQA）检出全部正确、零误检：p61 铭牌 +2（矢量 N 图标 + 矢量 QR）、
#     p65 铭牌 +1（矢量 N 图标；xref54 实为栅格 QR，N 图标两图均曾漏提）。
#   ▶ 几何阈值（n≥8 且密度≥0.3）在其它图纸大量误检（约 69 误检 vs 3 正确）：
#     圆角弧（p50×11/p62×13/p52×3/p67×3，不同图纸圆角用更多路径段绘制，恰落入
#     阈值区间）、LOW VOLTAGE 转曲标签框（p50/p52，文字转曲无文本层，文本中心
#     过滤失效）、AC 插座符号、品牌 logo（p56/p57）、LCD 屏显 UI 图形（p64×16，
#     按四色范式属 LCD 内容，作图标会在照片无码时批量假黄）。
#   ▶ 全局启用会破坏「八图基线零回归」硬规则 → 收敛为白名单，逐图人工核验后扩。
#   ⚠ 已知交互：块内仅有矢量图标时 has_marking 0→1，会跳过空块象限补扫
#     （p67 P2 实证丢 1 条 outline_ocr_quad 曲线文本）；白名单图无此情形。
VECTOR_C_DRAWING_KEYS = frozenset({
    "02-PC-P1HVQ效果图25.6.20-Model",       # pid61：矢量 N 图标 + 矢量 QR（铭牌）
    "02-PC-P1HVQA效果图25.6.20-Model",      # pid65：矢量 N 图标（铭牌）
})


def _cluster_rects(items, gap=2.0):
    """小路径矩形按「间隙 ≤ gap 连通」聚类（扫描线 + 活跃簇剪枝）。
    items: [(fitz.Rect, has_fill, max_dim), ...]；
    返回 [(Rect 合并bbox, 路径数, 含填充路径, 最大单路径维度), ...]。
    矢量图标/QR 由大量细碎路径构成，须先聚成簇才有意义（2026-10-08 矢量 c 类检测）。"""
    order = sorted(range(len(items)), key=lambda i: (items[i][0].x0, items[i][0].y0))
    active: List[List[float]] = []   # [x0,y0,x1,y1,count,has_fill,max_dim]
    done = []
    for i in order:
        r, hf, md = items[i]
        x0, y0, x1, y1 = r.x0, r.y0, r.x1, r.y1
        hits = [c for c in active
                if x0 <= c[2] + gap and x1 >= c[0] - gap
                and y0 <= c[3] + gap and y1 >= c[1] - gap]
        keep, prune = [], []
        for c in active:
            if c in hits:
                continue                     # 命中簇被并入合并簇，原簇移除（防重复扩簇）
            if c[2] + gap >= x0:
                keep.append(c)
            else:
                prune.append(c)
        done.extend(prune)
        if hits:
            keep.append([min([x0] + [c[0] for c in hits]),
                         min([y0] + [c[1] for c in hits]),
                         max([x1] + [c[2] for c in hits]),
                         max([y1] + [c[3] for c in hits]),
                         sum(c[4] for c in hits) + 1,
                         any([hf] + [bool(c[5]) for c in hits]),
                         max([md] + [c[6] for c in hits])])
        else:
            keep.append([x0, y0, x1, y1, 1, bool(hf), float(md)])
        active = keep
    done.extend(active)
    return [(fitz.Rect(c[0], c[1], c[2], c[3]), c[4], c[5], c[6]) for c in done]


# ---------------- 旋转（90°）转曲打标文字：精准定位 + 定向校正 + 同参识别 ----------------
# 【2026-10-12 用户指正实证】这类文字是「AC 插座标记」内的 90° 旋转转曲标签，
#   真实文本 AC-L / AC-N（用户明确指出；p49新块5 / p67blk#2 各 2 处）。
#   文本层 span=0、get_drawings 命中数十条轮廓路径 → 转曲轮廓字（与 a 类文本层对立）。
#
# ⚠⚠ 为何【不】整块旋转重试（2026-10-12 已实测否决，见 version 记录）：
#   整块转 90/270 再 OCR 会把块内【横排】的尺寸标注（'88±0.2'/'26.1±2'）与
#   标题栏竖排残字（'标设校审'/'角料例'）一并旋转后误识，噪声远多于收益；
#   p67 blk#5 曾因此多出噪声 curve_text '(9 D'。→ 必须【先精准定位子区域】再定向校正。
#
# 判据（逐条实测标定）：
#   ▶ gap=0.5 聚簇（p49/p67 实测唯一能同时定位两图全部 4 处；gap=2.0 会把字拆散，
#     p67 只剩 1 个簇且另两处因 n<5 被丢）;
#   ▶ 剔除文本层 span 覆盖 ≥50%（尺寸标注/说明文字有文本层，天然排除）；
#   ▶ 剔除既有元素框覆盖 ≥50%（原向已读出的横排字不重复提）;
#   ▶ 只留竖长簇 h > w*1.25（旋转字形状特征；横排字簇 h/w≈0.3~0.5 被自然排除）；
#   ▶ 簇尺寸 3~60pt、n_paths ≥5（单条长路径是尺寸线/边框，不是字）。
ROT_CLUSTER_GAP = 0.5
ROT_ASPECT = 1.25
# ▶ h/w 上限（实测标定，勿放宽）：真旋转字「AC-L/AC-N」h/w=1.39~1.44（w≈4.4 h≈6.1）；
#   66blk#1 LCD 屏显网格的竖长框线 h/w=1.96~2.05（w≈7.8 h≈16.0），旋转校正后 OCR 读出为空。
#   即「h/w 接近 2 的网格框线」是真噪声，1.25~1.8 才是单行旋转文字。
#   ⚠ 不设此上限时 66blk#1 会新增 7 条碎片噪声（'系统'/'地址'/'力菌'/'无自'…），
#     连带改变 _gray_out_lcd_menu_clusters 的 med_h 中位数 → 真打标
#     「预热中防零/设定」被误转灰（2026-10-12 回归实证）。
ROT_ASPECT_MAX = 1.8
ROT_MIN_PATHS = 5
ROT_MIN_SHORT = 3.0
ROT_MAX_LONG = 60.0
# ▶ 短边（=旋转字的字高方向）区间上限，实测标定：真旋转字 AC-L/AC-N 三处
#   恒为 w=4.3~4.4 / h=6.1（同一套模具标注，尺寸一致）；
#   66blk#1 LCD 屏显网格的同形簇为 w=3.0/6.1/7.8/7.9、h=4.0~16.5。
#   单靠 h/w 无法区分（n=35 簇 h/w=1.28 与真字 1.42 接近）→ 需绝对尺寸约束。
ROT_MAX_SHORT_SIDE = 5.0
# ⚠ 外扩量是实测标定值，勿随意放宽：
#   pad ≤4 → 只读出 'AC'/'AC-['（后续字母笔画被裁掉）；
#   pad 5~7 → 稳定读出完整 'AC-L'(0.74~0.77) / 'AC-N'(0.755~0.779)；
#   pad ≥8 → 吸入邻近笔画，读法回落为 'AC-' + 杂字。
ROT_PAD = 6.0
# ▶ 容器型大路径剔除阈值（短边 > 此值即不参与聚簇）。用于解决「端子排面板/外壳/
#   表格线等容器矩形把内部旋转字吸进同一簇、导致该簇超限被整体排除 → 内部真字漏检」。
#   通用几何判据，与具体图纸无关：真旋转字短边恒 4.2~4.4pt（9 处实测：49/52/59/60/
#   65/67），而容器型矩形短边 >= 18.1pt（65blk#1 实测最小者）。
#   K=3 → 15.0pt，落在两者之间且两侧各留 3.7 倍以上余量。
# ⚠ 勿放宽到 18pt 以下（会重新吞掉容器）；也不必收紧到 5pt 以下（真字短边 4.2~4.4
#   会被误当容器剔掉）。
ROT_CONTAINER_MIN_SIDE = ROT_MAX_SHORT_SIDE * 3.0


def ocr_rotated_curve_texts(page, bb, W, H, mask_rects=None, covered_rects=None):
    """块内【旋转转曲打标文字】提取：精准定位子区域 → 方向校正 → 与 ocr_block
    完全相同的流程与参数识别（dpi_list=(300,400) + pad_px=64 + 同一 RapidOCR 单例），
    返回 [(text, conf, page_rect)]，page_rect 与元素 bbox_norm 同系（remove_rotation 后）。

    与 ocr_block 的关系：ocr_block 负责【原向横排】转曲文字，本函数负责
    【90°/270° 旋转】的那部分，两者互补且参数一致 → 结果可直接合并输出。

    covered_rects: 块内已有元素框（页面坐标），用于剔除原向已覆盖的区域。
    """
    ocr = _get_ocr()
    if ocr is None:
        return []
    import numpy as np
    import cv2

    # ---- 1) 块内矢量路径聚簇（转曲轮廓字的载体）----
    cand = []
    try:
        for d in page.get_drawings():
            dr = d.get("rect")
            if dr is None or dr.is_empty:
                continue
            it = dr & bb
            if it.is_empty or it.get_area() < 0.5 * dr.get_area():
                continue
            # 【2026-10-12 通用修复 · 容器型大路径吸簇】端子排面板/外壳/表格线这类
            # 「容器矩形」单条路径就远大于旋转字（实测真旋转字短边恒 4.2~4.4pt，
            # 容器短边 18~60pt+）。它与块内其它笔画间隙 <= ROT_CLUSTER_GAP 时会被
            # _cluster_rects 吸进同一簇 -> 该簇 min_side 远超 ROT_MAX_SHORT_SIDE 而
            # 整体被排除，**其内部的真实旋转字随之漏检**。
            # 实测：pid49/pid52 图上 AC-L 与 AC-N 各一处（渲染确认与 67 同构），
            # 但只提到 AC-L —— AC-N 被容器簇[471,190,531,232]（59.8x42.2pt / 80 条
            # 路径）吞掉。判据用**纯几何比例**（与具体图纸无关）：短边 >
            # ROT_MAX_SHORT_SIDE * K 即认定容器，不参与聚簇 -> 内部笔画可独立成簇。
            # K=3 实测标定：真旋转字短边 4.2~4.4，最小容器短边 18.1（65blk#1），
            # 15.0pt 阈值落在二者之间，两侧均有 3.7 倍以上余量。
            if min(dr.width, dr.height) > ROT_CONTAINER_MIN_SIDE:
                continue
            cand.append((dr, False, max(dr.width, dr.height)))
    except Exception:
        return []
    if not cand:
        return []

    # ---- 2) 逐簇筛选出「旋转字候选」----
    spans = list(mask_rects or [])
    covered = [r for r in (covered_rects or []) if r is not None and not r.is_empty]
    regions = []
    for cr, n_paths, _hf, _md in _cluster_rects(cand, gap=ROT_CLUSTER_GAP):
        w, h = cr.width, cr.height
        if n_paths < ROT_MIN_PATHS or min(w, h) < ROT_MIN_SHORT or max(w, h) > ROT_MAX_LONG:
            continue
        if min(w, h) > ROT_MAX_SHORT_SIDE:  # 过大 = UI 网格框/图形，非单行旋转文字
            continue
        if not (h > w * ROT_ASPECT):          # 只取竖长（旋转字）
            continue
        if h > w * ROT_ASPECT_MAX:            # h/w 过大 = 网格框线等噪声（见常量注释）
            continue
        area = max(cr.get_area(), 1e-9)
        if max([(cr & s).get_area() / area for s in spans] + [0.0]) >= 0.5:
            continue                        # 文本层覆盖 → 尺寸/说明文字，非本类
        # 已有元素覆盖：阈值取 0.9（近乎完全重合）而非 0.5。
        #   ⚠ 勿下调：covered 含 ocr_block 原向读出的邻近转曲文字，其外接框常与
        #     旋转子区域部分交叠（67blk#2 实测 RS485/禁止强电 的框压住 AC-L 位置），
        #     0.5 会把真旋转字误排除（AC-L/AC-N 消失，已回归实测）。
        if max([(cr & e).get_area() / area for e in covered] + [0.0]) >= 0.9:
            continue                        # 已被原向元素完整覆盖 → 不重复提
        regions.append(cr)
    if not regions:
        return []

    # ---- 3) 逐子区域：外扩 → 定向校正 → 同参识别 → 框映射回页面 ----
    dpi_list = (300, 400)                   # 与 ocr_block 默认一致
    pad_px = 64# 与 ocr_block 默认一致
    out: List[tuple] = []
    for cr in regions:
        sub = fitz.Rect(max(bb.x0, cr.x0 - ROT_PAD), max(bb.y0, cr.y0 - ROT_PAD),
                        min(bb.x1, cr.x1 + ROT_PAD), min(bb.y1, cr.y1 + ROT_PAD))
        if sub.is_empty:
            continue
        best: Dict[str, tuple] = {}
        for dpi in dpi_list:
            try:
                pix = page.get_pixmap(dpi=dpi, clip=sub)
            except Exception:
                continue
            arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
            if pix.n >= 3:
                g = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY if pix.n == 3 else cv2.COLOR_RGBA2GRAY)
            else:
                g = arr[:, :, 0] if arr.ndim == 3 else arr
            if g is None or g.size == 0:
                continue
            scale = float(dpi) / 72.0
            # 同 ocr_block：涂白块内文本层 span，避免 a 类重复
            for sr in spans:
                m = sr & sub
                if m.is_empty:
                    continue
                ix0 = max(0, int(round((m.x0 - sub.x0) * scale)))
                iy0 = max(0, int(round((m.y0 - sub.y0) * scale)))
                ix1 = min(g.shape[1], int(round((m.x1 - sub.x0) * scale)))
                iy1 = min(g.shape[0], int(round((m.y1 - sub.y0) * scale)))
                if ix1 > ix0 and iy1 > iy0:
                    g[iy0:iy1, ix0:ix1] = 255

            bh, bw = g.shape[:2]
            # ★ 方向校正：90° 旋转子区域转正（两种方向都试，取校正后为横长者）
            for code in (cv2.ROTATE_90_CLOCKWISE, cv2.ROTATE_90_COUNTERCLOCKWISE):
                rg = cv2.rotate(g, code)
                rg = cv2.copyMakeBorder(rg, pad_px, pad_px, pad_px, pad_px,
                                        cv2.BORDER_CONSTANT, value=255)
                try:
                    res, _ = ocr(rg)
                except Exception:
                    continue
                for item in (res or []):
                    txt = (item[1] or "").strip()
                    if not txt:
                        continue
                    conf = float(item[2]) if len(item) > 2 else 0.0
                    try:
                        pts = item[0]
                        xs = [float(p[0]) for p in pts]
                        ys = [float(p[1]) for p in pts]
                    except Exception:
                        continue
                    by0, by1 = min(ys) - pad_px, max(ys) - pad_px
                    bx0, bx1 = min(xs) - pad_px, max(xs) - pad_px
                    # 反算回【原图(未旋转)】子图坐标 → 页面坐标。
                    # ⚠ 2026-10-13 修复：此前此处**内联重写**反算公式且写错（把 CW/CCW
                    #   两分支的公式互换、CW 分支还漏了 base_h-1- 变换），导致
                    #   pr 落到页面上是「旋转过的框」——2026-10-13 实测铁证：
                    #     pid67「AC-N」落库 pt=(522.5,230.3,535.5,235.3) w/h=1.817 横长，
                    #     而渲染实证该字是**竖排**（局部放大图 _a1zoom_p67_AC_N.png：
                    #     正确公式的框紧贴竖排字形，DB 框既横长又偏移）。
                    #     pid56「RS485-T」/Rotate=0 竖长 w/h=0.561 判对，纯属巧合
                    #     （CW 分支公式在 base 近方形时不产生互换）。
                    #   现统一复用已验证正确的 _unrotate_box（ocr_block 也在用，
                    #   两处此前行为不一致本身就是 bug 的温床）。
                    #   推导：cv2 cw: dst[r,c]=src[base_h-1-c, r] → src行=base_h-1-c(dst列)、
                    #   src列=r(dst行)；ccw: dst[r,c]=src[c, base_w-1-r] → src行=c(dst列)、
                    #   src列=base_w-1-r(dst行)。
                    _y0, _y1, _x0, _x1 = _unrotate_box(
                        by0, by1, bx0, bx1, bh, bw,
                        'cw' if code == cv2.ROTATE_90_CLOCKWISE else 'ccw')
                    pr = fitz.Rect(sub.x0 + _x0 / scale, sub.y0 + _y0 / scale,
                                   sub.x0 + _x1 / scale, sub.y0 + _y1 / scale)
                    if pr.is_empty:
                        continue
                    # 只保留「反算回页面后为竖长」的检出 —— 那才是原图上竖排的文字。
                    # ⚠ 此前写的是 `if pr.height > pr.width: continue`（保留横长），
                    #   与紧邻注释「即原本竖排的字」完全相反：它恰好把竖排字的正确框
                    #   丢掉、把错误映射出的横长框留下。改正后本条件才是同向的。
                    if pr.height <= pr.width:
                        continue
                    if txt not in best or conf > best[txt][0]:
                        best[txt] = (conf, pr)
        # ---- 簇内唯一化：同一轮廓簇只产出一个元素（读法取「最完整」而非「最高 conf」）----
        # ⚠ 2026-10-13 修复反算后新增的必需步骤。
        # 背景：修复前公式错误时 CCW 产出错框被 L862 丢弃，每簇只剩一条 → 无此问题；
        #   修复后 CW/CCW 两个方向都产出**正确框**（实测簇内两两 IoU ∈[0.722,0.935]，
        #   簇跨度仅 ~4.3x6.1pt → 同一簇内不可能有两处不同的字），但**读法可能不同**：
        #   pid51 同簇读出 'AC-L'0.734 与 'AG-L'0.610；pid59/60 读出 'AC-L' 与 'AC-1'。
        #   `best` 按文本聚合 → 两条都留下 → **同一位置两条 participate=1 元素**
        #   → 比对时一红一绿、同色计数虚增。
        #
        # ⚠⚠ 选「最高 conf」是错的（2026-10-13 实测回归已证）：
        #   pid59/60 同簇有 'AC-'0.739 与 'AC-N'0.733 —— 残缺读法 conf 反而**高 0.006**，
        #   取最高会把真打标 AC-N 顶掉（元素丢失、比对漏检）。
        #   pid48 12 条 participate=0（'HITACHI'/'合格品'/'CMIIT ID'…）也被一并误升为 1。
        # 正确判据：**优先取读法更完整者**（'AC-' 残缺 < 'AC-L' 完整），
        #   完整度相同时才比 conf。判据用既有语义，不引新阈值：
        #   长度优先 → 再比 conf。
        if best:
            _top = max(best.items(),
                       key=lambda kv: (len(_norm_text(kv[0])), kv[1][0]))
            out.append((_top[0], _top[1][0], _top[1][1]))
    return out


def _elements_in_block(page, bb, W, H, img_rects, ocr_on=True, meta: Optional[Dict] = None,
                        ctx: Optional["PageTextCtx"] = None, vec_rects=None):
    """返回块内元素列表（kind / text / conf / bbox_norm / participate / source）。
    meta（可选）回填审计信息：ocr_raw = 局部 OCR 原始检出条数（含被判为 d 类的）。"""
    els: List[Dict[str, Any]] = []
    meta = meta if meta is not None else {}
    meta.setdefault("ocr_raw", 0)
    rect = fitz.Rect(*bb)
    # ⚠ 2026-09-29：块级 OCR 区域（含 6pt 内边距）；同时收集文本层 span 包围盒，
    #    供 OCR 前涂白（mask_rects），避免把 a 类文本重复识别为 b 类曲线文字
    #    （修复 has_a 门禁致转曲打标条整条漏提）。
    pad = 6.0
    orect = fitz.Rect(max(0, bb[0] - pad), max(0, bb[1] - pad),
                      min(W, bb[2] + pad), min(H, bb[3] + pad))
    mask_rects: List[Any] = []

    # a/d 类：文本层
    try:
        d = page.get_text("dict")
    except Exception:
        d = {"blocks": []}
    for b in d.get("blocks", []):
        for ln in b.get("lines", []) or []:
            for sp in ln.get("spans", []) or []:
                txt = (sp.get("text") or "").strip()
                if not txt:
                    continue
                r = fitz.Rect(*sp["bbox"])
                if not (r & orect).is_empty:
                    mask_rects.append(r)        # 文本层 span：供 OCR 前涂白
                if not (r & rect).is_empty and (r & rect).get_area() >= 0.5 * r.get_area():
                    # L0+L1：a 类有 font/size/rect，走「形态 + 上下文三证据」完整判据
                    kind = classify_text(txt, ctx,
                                         font=sp.get("font"), size=sp.get("size"), rect=r)
                    els.append({
                        "kind": kind, "text": txt, "ocr_conf": 1.0,
                        "bbox_norm": [round(sp["bbox"][0] / W, 6), round(sp["bbox"][1] / H, 6),
                                      round((sp["bbox"][2] - sp["bbox"][0]) / W, 6),
                                      round((sp["bbox"][3] - sp["bbox"][1]) / H, 6)],
                        "participate": 1 if kind == "text" else 0,
                        "source": "text_layer",
                    })

    # c 类：图标 / QR（只记位置，不提取内容）
    for ir in img_rects:
        if (ir & rect).is_empty:
            continue
        inter = ir & rect
        if inter.get_area() < 0.5 * ir.get_area():
            continue
        w, h = ir.width, ir.height
        square = 0.75 <= (w / h if h else 1) <= 1.33
        els.append({
            "kind": "qr" if square else "icon", "text": "", "ocr_conf": None,
            "bbox_norm": [round(ir.x0 / W, 6), round(ir.y0 / H, 6),
                          round(w / W, 6), round(h / H, 6)],
            "participate": 0,            # c 类：标示走灰，但**计入 has_marking**
            "source": "image",
        })

    # c 类（矢量）：图形转曲的图标 / QR（get_drawings 小路径聚类，2026-10-08 用户拍板补上）
    # 【背景】VQA/VQ「NFC 标红」复盘实证（docs/VQA_VQ_图标识别差异复盘_2026-10-08.md）：
    #   同一 N 标，VQA 是栅格图（xref54，上「栅格 c 类」已捕获），VQ 是矢量路径
    #   （约 20 条纯描边 s 路径，联合 bbox [289.8,88.7,294.0,95.3]）——矢量图形此前从不被
    #   ingest 成元素（既非文本 a/b/e，也非栅格 c）→ 完全漏提；VQ 铭牌矢量 QR 同理。
    #   检出的矢量元素与栅格 c 类遵循完全相同的匹配标示规则（participate=0 只记位、
    #   计入 has_marking；匹配/标示按 kind=qr/icon 走，source 仅审计，C# 零改动）。
    # 判据（保守，宁漏勿误）：
    #   ▶ 页级预筛（extract_logical_blocks）：单条路径 max(w,h) ≤ 16pt——结构线/尺寸线/
    #     边框是长路径，天然排除；
    #   ▶ 块内相交 ≥ 50% 路径面积（与栅格 c 类同口径）；
    #   ▶ 被文本层 span 覆盖 ≥50% 的路径剔除——效果图常把同一文字「文本层+矢量字形」
    #     双份绘制（VQ 铭牌数字实证），转曲文字行不能被当图标；
    #   ▶ 聚类（间隙 ≤2pt 连通合并）后按簇过滤：簇内路径 ≥8 且密度 ≥0.3 路径/pt²
    #     （VQ 实测：N 图标 14/0.51、矢量 QR 1865/10.8 ↔ 螺丝刀 24/0.17、示意
    #     线稿 5~7/≤0.19，与门缺一不可）、短边 ≥3pt（碎屑）、长边 ≤40pt（大条带）、
    #     0.5 ≤ w/h ≤ 2.0（HITACHI 等转曲文字行是宽长条，天然排除）；
    #   ▶ 与同块栅格 img_rect 重叠 ≥50% 的簇剔除（栅格+矢量描边双绘制不重复计）。
    #   ▶ 簇内含文本层 span 中心 → 标签框/说明框（VQ「LOW VOLTAGE 禁止强电 A B」
    #     边框实证：框住的是打标文字本身，属标注装饰而非图标）。
    #   ⚠ 2026-10-08 实测修正：N 图标与矢量 QR 均【纯描边】（渲染证实 N 为空心轮廓），
    #     has_fill 不可作过滤条件；转曲品牌大字母（无文本层、几何相似）为主要残余
    #     误检源，靠「落入逻辑块」这一前置条件 + 保守几何阈值压缩。
    #   分类沿用 c 类几何规则：方形(0.75≤w/h≤1.33)→qr，否则 icon；source="vector"。
    if vec_rects:
        cand = []
        for vr, hf in vec_rects:
            inter = vr & rect
            if inter.is_empty or inter.get_area() < 0.5 * vr.get_area():
                continue
            covered = False
            for sr in mask_rects:
                sri = vr & sr
                if not sri.is_empty and sri.get_area() >= 0.5 * vr.get_area():
                    covered = True
                    break
            if not covered:
                cand.append((vr, hf, max(vr.width, vr.height)))
        if cand:
            txt_spans = list(mask_rects)
            for cr, n_paths, _hf, _md in _cluster_rects(cand, gap=2.0):
                w, h = cr.width, cr.height
                area = max(w * h, 1e-6)
                density = n_paths / area          # 路径/pt²：图标字形=密集紧凑墨迹
                # VQ 实测（2026-10-08）：N 图标 n=14/dens 0.51、矢量 QR n=1865/dens 10.8
                #   ↔ 垃圾簇 螺丝刀 n=24/dens 0.17、圆角弧·箭头·螺丝符号 n=5~7/dens≤0.19。
                #   单 n 不行（螺丝刀 24>N 图标 14）、单 density 不行（螺丝符号 dens 0.62
                #   但 n=6）→ 两者与门：多路径 + 紧凑高密度才认图标/QR。
                if n_paths < 8 or density < 0.3:
                    continue
                if min(w, h) < 3.0 or max(w, h) > 40.0:
                    continue
                if not (0.5 <= w / (h if h else 1.0) <= 2.0):
                    continue
                has_txt = False
                for sr in txt_spans:
                    scx, scy = (sr.x0 + sr.x1) / 2.0, (sr.y0 + sr.y1) / 2.0
                    if cr.x0 <= scx <= cr.x1 and cr.y0 <= scy <= cr.y1:
                        has_txt = True
                        break
                if has_txt:
                    continue
                dup = False
                for ir in img_rects:
                    iri = cr & ir
                    if not iri.is_empty and iri.get_area() >= 0.5 * cr.get_area():
                        dup = True
                        break
                if dup:
                    continue
                square = 0.75 <= (w / h if h else 1) <= 1.33
                els.append({
                    "kind": "qr" if square else "icon", "text": "", "ocr_conf": None,
                    "bbox_norm": [round(cr.x0 / W, 6), round(cr.y0 / H, 6),
                                  round(w / W, 6), round(h / H, 6)],
                    "participate": 0,        # c 类同规则：标示走灰，**计入 has_marking**
                    "source": "vector",
                })
                meta["vec_c"] = meta.get("vec_c", 0) + 1

    # b/e 类：块级局部高分辨率 OCR（§2.2 铁律：文本层空 ≠ 无打标）
    # ⚠ 2026-09-29 修复：取消 `has_a` 门禁（原「块内有参与文本即跳过整块 OCR」
    #    导致转曲打标条整条漏提：63 B1/B3、66 B0/B4、67 B2 实证）。
    #    现改为 ocr_on 时一律尝试 OCR，但【屏蔽文本层 span（mask_rects）】+
    #    【文本层原文去重（_ocr_conflicts_text_layer）】双保险，确保：
    #      ▶ 文本层(a 类，含被判 d 类的尺寸/说明)为【权威基准】，一律保留、永不被改写；
    #      ▶ OCR 仅作补充——凡与文本层原文重叠的 OCR 结果一律丢弃，绝不覆盖/替换文本层；
    #      ▶ 仅文本层确实无此内容的部位，OCR 结果才作为 curve_text 入块。
    #    噪声仍由 _is_valid_marking 拦截（§2.2）。整块无有效内容时仍走两级象限补扫（§2.2-⑦）。
    # —— 采信规则：收集文本层原文归一化集合，作为 OCR 去重的权威基准 ——
    a_norm: set = set()
    for e in els:
        if e.get("source") == "text_layer" and e.get("text"):
            a_norm.add(_norm_text(e["text"]))
    if ocr_on:
        # ⚠ ocr_block 的 rotations 参数【保持 False】：整块旋转会把横排尺寸标注
        #   （'88±0.2'/'26.1±2'）与标题栏竖排残字（'标设校审'）一并误识，
        #   2026-10-12 实测为净回归（p67blk#5 多出噪声 '(9 D'）→ 已关闭。
        #   旋转文字改由下方【精准定位子区域】的 ocr_rotated_curve_texts 承担。
        # 【2026-10-12】该函数对每个旋转子区域做方向校正后，用与 ocr_block
        #   【完全相同】的 dpi_list=(300,400) + pad_px=64 + 同一 RapidOCR 单例识别，
        #   结果并入下面同一条处理链路 → classify_text / _is_valid_marking /
        #   _ocr_conflicts_text_layer / bbox_norm 反算 / kind=curve_text /
        #   participate=1 全部复用，输出口径与其它转曲文字一致、可合并输出。
        #   covered_rects 传已入块的文本层/原向元素框，避免与既有元素重复。
        _orig_hits = list(ocr_block(page, orect, mask_rects=mask_rects))
        _covered = [fitz.Rect(e["bbox_norm"][0] * W, e["bbox_norm"][1] * H,
                              (e["bbox_norm"][0] + e["bbox_norm"][2]) * W,
                              (e["bbox_norm"][1] + e["bbox_norm"][3]) * H)
                    for e in els if e.get("bbox_norm")]
        # 旋转读法护栏（两条，均实测驱动）：
        #   ① 不得是块内已有文本的【子串碎片】——同一处转曲字被原向/旋转两次读出
        #      整词与残片时只保留整词（66blk#1：'系统地址' 已入块时旋转补出
        #      '系统'/'地址' 会虚增同色计数）。
        #      ⚠ 长度比约束是必需的（67blk#2 实测踩坑）：_norm_text 会剥掉分隔符，
        #        'AC-L'→'acl'，而块内存在单字母打标 'a'/'b' → 'a' in 'acl' 成立
        #        → 真旋转字被误杀。子串双方都需 ≥3 字符（即排除单/双字母标记）。
        _existing_norms = {_norm_text(e["text"]) for e in els if e.get("text")}
        _covered_areas = [(_norm_text(e.get("text") or ""),
                           fitz.Rect(e["bbox_norm"][0] * W, e["bbox_norm"][1] * H,
                                     (e["bbox_norm"][0] + e["bbox_norm"][2]) * W,
                                     (e["bbox_norm"][1] + e["bbox_norm"][3]) * H))
                          for e in els if e.get("bbox_norm")]
        _rot_hits = []
        for t, c, r in ocr_rotated_curve_texts(page, rect, W, H, mask_rects=mask_rects,
                                                covered_rects=_covered):
            tn = _norm_text(t)
            if any(len(tn) >= 3 and len(ex) >= 3 and tn != ex and (tn in ex or ex in tn)
                   for ex in _existing_norms):
                meta["ocr_dup_text"] = meta.get("ocr_dup_text", 0) + 1
                continue
            # ② 不得【几乎完全落在】已有元素内——旋转子区域紧邻原向文字时会补出
            #    部分覆盖的碎片（66blk#1：'无自'⊂'自清洁' 65%、'力菌'⊂'无风感'）。
            #    判据刻意保守（覆盖率 ≥0.8 且面积比 ≥0.6）只挡"确为同一处墨迹"，
            #    ⚠ 勿放宽：曾试 0.6 通用阈值，误伤 61blk#0 真实打标 'HTACH' 与
            #      66blk#0 'NFC便捷控制' 的读法，2026-10-12 回归实测后撤回。
            if r is not None and not r.is_empty:
                ra = r.get_area()
                _drop = False
                for _ex, er in _covered_areas:
                    ov = (r & er).get_area()
                    if ov >= 0.8 * ra and ra >= 0.6 * max(er.get_area(), 1e-9):
                        _drop = True
                        break
                if _drop:
                    meta["ocr_dup_text"] = meta.get("ocr_dup_text", 0) + 1
                    continue
            _rot_hits.append((t, c, r))
        _ocr_hits = _orig_hits + _rot_hits
        seen_txt = set()
        for txt, conf, prect in _ocr_hits:
            meta["ocr_raw"] += 1          # 审计：OCR 有检出（即便随后被判为 d 类）
            if txt in seen_txt:
                continue                  # 同文本已入块（原向优先，旋转不重复）
            # OCR 源无 font/坐标 → ctx=None，只用字符形态 + ③量纲边界（宁黄勿漏）
            kind = classify_text(txt)
            if kind != "text":
                continue                  # OCR 出的尺寸/说明同样归 d 类
            if not _is_valid_marking(txt):
                # OCR 噪声串（§2.2）：不计入打标内容，避免后期比对产生假黄
                meta["ocr_noise"] = meta.get("ocr_noise", 0) + 1
                continue
            if _ocr_conflicts_text_layer(_norm_text(txt), a_norm):
                # 采信规则：与文本层原文重叠 → 丢弃 OCR 副本，文本提取严格优先
                meta["ocr_dup_text"] = meta.get("ocr_dup_text", 0) + 1
                continue
            seen_txt.add(txt)
            els.append({
                "kind": "curve_text", "text": txt, "ocr_conf": round(float(conf), 3),
                # 2026-09-30 坐标补全：RapidOCR 检测框反算页面坐标（供屏显判据/H5 画框）
                "bbox_norm": ([
                    round(prect.x0 / W, 6), round(prect.y0 / H, 6),
                    round(prect.width / W, 6), round(prect.height / H, 6),
                ] if prect is not None and not prect.is_empty else None),
                "participate": 1,
                "source": "outline_ocr",
            })
        # 两级 OCR（§2.2-⑦）：整块无有效内容 → 2x2 象限 600dpi 补扫，防小 logo 漏检误杀
        if not any(e["kind"] == "curve_text" for e in els) and \
                not any(e["kind"] in ("qr", "icon") for e in els):
            for txt, conf, prect in _quadrant_rescan(page, bb, W, H, mask_rects=mask_rects):
                meta["ocr_raw"] += 1
                meta["quad_rescan"] = 1
                kind = classify_text(txt)
                if kind != "text":
                    continue
                if not _is_valid_marking(txt):
                    meta["ocr_noise"] = meta.get("ocr_noise", 0) + 1
                    continue
                if _ocr_conflicts_text_layer(_norm_text(txt), a_norm):
                    meta["ocr_dup_text"] = meta.get("ocr_dup_text", 0) + 1
                    continue
                els.append({
                    "kind": "curve_text", "text": txt, "ocr_conf": round(float(conf), 3),
                    "bbox_norm": ([
                        round(prect.x0 / W, 6), round(prect.y0 / H, 6),
                        round(prect.width / W, 6), round(prect.height / H, 6),
                    ] if prect is not None and not prect.is_empty else None),
                    "participate": 1,
                    "source": "outline_ocr_quad",   # 补扫来源（审计用）
                })

    # 【2026-11-25 统一唯一性判别（底层层，取代原「同区 OCR 变体去重」补丁）】
    #   旧实现（2026-09-29）只在「kind==curve_text 且 _core_norm 全等」时合并，等于只堵住了
    #   四类冗余里的一类、且只对 OCR 一个来源生效：文本层 span、象限补扫、override 补录
    #   三类来源天然绕过；包含/截断、相邻拼接残片更是完全不处理（72 的 `LOW VOLTAGE` 文本
    #   层框实测只有 9.97pt 宽，右半被块级 OCR 读成 `LTAGE` 残片，两条并存导致同物理文字
    #   一绿一红多计）。
    #   现改为管线必经环节：文本元素集合定型后统一过 element_unify 的唯一性判定（R1 完全重复
    #   / R2 包含截断 / R3 相邻残片），判据只用「规范化文本 + 页面几何 + 来源优先级」，
    #   不含图纸白名单；R4 单字符变体仍交 BlockTextMatcher 匹配期中和（提取期无照片上下文，
    #   删错会把真绿变假红）。阈值与推导见 element_unify.py 模块头。
    #   ⚠ 位置必须在「屏显菜单簇转灰」之后：转灰判据依赖簇内条数 ≥8，若先去重会把簇削到
    #     阈值以下 → 整块屏显 UI 文字转为参与元素 → 照片上永远没有 → 批量误红。
    #     唯一性判别不改任何「聚集类」判据的输入，这是本层的一条硬约束。

    # 【2026-09-30 屏显菜单簇转灰】（用户拍板：66 YCWA15NCBQ 屏显 UI 标签不参与匹配）
    # 整机正视图块的 OCR 结果常混入「屏幕示意区」的 UI 菜单文字（设定/室内/节能…），
    # 它们是图纸示意内容、非激光打标，照片上永远没有 → 匹配虚增红计数。
    # 通用判据（纯几何，无词汇表）：对块内【有坐标】的 curve_text 按行聚类连簇，
    # 满足以下全部条件的簇判为屏显菜单、整体转灰（participate=0）：
    #   ① 簇内条数 ≥ LCD_MENU_MIN_N（8）——铭牌条通常 3~5 条，不会触发；
    #   ② 簇合并 bbox 面积 ≤ 块面积 × 0.25（紧凑）——端子丝印等分散标注不触发；
    #   ③ 簇内行数 ≥ 3（多行菜单网格）——单行/竖排铭牌文字不触发。
    # 66 实测：UI 15 条、合并 bbox 占块 11.9%、5 行 → 触发；铭牌 3 条单行 → 不触发。
    # 72 实测：端子丝印走文本层（a 类），本判据只作用 OCR 元素，天然不误伤（用户拍板算打标）。
    # ⚠ 2026-09-30 续（指令C·JQ 面板图块）：效果图中屏显文字极小（med_h≈1.7pt）导致
    #   gap_thr 失真放大、屏显(上)+按键丝印(下)被误并为一整簇 → 整簇面积占比仅 2.6% ≤ 0.25
    #   触发转灰 → 块内 curve_text 全灰 → 块被误判空、整块舍弃（与用户「面板含真实打标不可舍弃」冲突）。
    #   兜底（见函数末尾 _lcd_rescue_kept）：若转灰后块内 curve_text 全灭，按最大纵向间隙切分，
    #   仅保留「非屏显网格」一侧（稀疏 <LCD_MENU_MIN_N 条）作为真实按键丝印参与匹配，屏显侧仍转灰。
    #   该兜底仅在「整块变灰」时触发，64（合并簇面积>0.25 本来就不灰）、66（无 curve_text）等不受影响。
    els = _gray_out_lcd_menu_clusters(els, rect, meta)

    # 统一唯一性判别：在「屏显转灰」之后、命名之前收敛（见上方硬约束说明）
    if unify_elements is not None:
        els = unify_elements(els, meta, stage="block")

    return els


def _gray_out_lcd_menu_clusters(els, block_rect, meta):
    """屏显菜单簇判据（判据与阈值推导见上方注释）。返回新 els。"""
    LCD_MENU_MIN_N = 8
    LCD_MENU_MAX_AREA = 0.25
    idx = [i for i, e in enumerate(els)
           if e.get("kind") == "curve_text" and e.get("participate") == 1
           and e.get("bbox_norm")]
    if len(idx) < LCD_MENU_MIN_N:
        return els
    x0, y0, x1, y1 = block_rect.x0, block_rect.y0, block_rect.x1, block_rect.y1
    # 中心点与字高（页面 pt）
    items = []
    for i in idx:
        bn = els[i]["bbox_norm"]
        cx = x0 + (bn[0] + bn[2] / 2) * (x1 - x0)
        cy = y0 + (bn[1] + bn[3] / 2) * (y1 - y0)
        hpt = bn[3] * (y1 - y0)
        items.append((i, cx, cy, max(hpt, 1.0)))
    med_h = sorted(it[3] for it in items)[len(items) // 2]
    row_thr = med_h * 1.5        # 行聚类阈值（同一条菜单行内的字间基线抖动）
    gap_thr = med_h * 10.0       # 相邻行连簇阈值（66 实证：设定行→节能行间距 41pt ≈ 8×字高，
                                 # 铭牌→屏幕区间距 83pt ≈ 16×字高，10× 恰在两者之间）
    # 按 y 中心聚行
    rows = []
    for it in sorted(items, key=lambda t: t[2]):
        if rows and abs(it[2] - rows[-1][-1][2]) <= row_thr:
            rows[-1].append(it)
        else:
            rows.append([it])
    # 相邻行连簇（行距 ≤ gap_thr 视为同一菜单网格）
    clusters = []
    for r in rows:
        if clusters and (r[0][2] - clusters[-1][-1][2]) <= gap_thr:
            clusters[-1].extend(r)
        else:
            clusters.append(list(r))
    gray = set()
    for c in clusters:
        if len(c) < LCD_MENU_MIN_N:
            continue
        xs0 = min(x0 + els[it[0]]["bbox_norm"][0] * (x1 - x0) for it in c)
        ys0 = min(y0 + els[it[0]]["bbox_norm"][1] * (y1 - y0) for it in c)
        xs1 = max(x0 + (els[it[0]]["bbox_norm"][0] + els[it[0]]["bbox_norm"][2]) * (x1 - x0) for it in c)
        ys1 = max(y0 + (els[it[0]]["bbox_norm"][1] + els[it[0]]["bbox_norm"][3]) * (y1 - y0) for it in c)
        blk_area = max(block_rect.get_area(), 1.0)
        if (xs1 - xs0) * (ys1 - ys0) > LCD_MENU_MAX_AREA * blk_area:
            continue
        # 行数（按簇内再聚一次，阈值同 row_thr）
        n_rows = 1
        yy = sorted(it[2] for it in c)
        for a, b in zip(yy, yy[1:]):
            if b - a > row_thr:
                n_rows += 1
        if n_rows < 3:
            continue
        for it in c:
            gray.add(it[0])
    if gray:
        for i in gray:
            els[i]["participate"] = 0
            els[i]["lcd_menu"] = 1       # 审计标记
        meta["lcd_menu_cluster"] = len(gray)

    # --- 兜底（指令C·JQ 面板图块不可整块舍弃）---
    # 上述判据把块内【全部】curve_text 转灰 → 块将被判空、整块舍弃；但块实为
    # 「屏显(网格)+按键丝印(稀疏)」混合面板时，按键丝印是真实激光打标，不可舍弃。
    # 处置：按 y 中心最大纵向间隙把候选一分为二，仅保留【非屏显网格】一侧
    #       （条数 < LCD_MENU_MIN_N，即稀疏、不成像菜单网格）→ 恢复原参与；屏显侧维持转灰。
    # 对称性：屏显在上/在下均成立（split 后两侧各自独立判定）。
    # 触发条件严格：仅当「块内 curve_text 全灭」才介入；否则原逻辑不变（64/66 等不受影响）。
    cand = [i for i, e in enumerate(els)
            if e.get("kind") == "curve_text" and e.get("bbox_norm")]
    if any(els[i].get("participate") == 1 for i in cand):
        return els                                   # 未整块变灰，维持原判据
    if len(cand) < 2:
        return els                                   # 单条以下无切分意义
    x0, y0, x1, y1 = block_rect.x0, block_rect.y0, block_rect.x1, block_rect.y1
    cen = []
    for i in cand:
        bn = els[i]["bbox_norm"]
        cy = y0 + (bn[1] + bn[3] / 2.0) * (y1 - y0)
        cen.append((cy, i))
    cen.sort(key=lambda t: t[0])
    # 找最大纵向间隙
    gap_max, split_at = -1.0, -1
    for k in range(1, len(cen)):
        g = cen[k][0] - cen[k - 1][0]
        if g > gap_max:
            gap_max, split_at = g, k
    if split_at <= 0:
        return els
    top = [i for _, i in cen[:split_at]]
    bot = [i for _, i in cen[split_at:]]
    rescued = 0
    for grp in (top, bot):
        if len(grp) >= LCD_MENU_MIN_N:
            continue                                # 该侧仍是屏显网格 → 维持转灰
        for i in grp:
            els[i]["participate"] = 1               # 稀疏侧 = 按键丝印 → 恢复参与
            els[i].pop("lcd_menu", None)            # 撤销屏显标记
            rescued += 1
    if rescued:
        meta["lcd_menu_rescue"] = rescued
    return els


# ---------------- 主入口 ----------------

def run_separation(pdf_path: str) -> Dict[str, Any]:
    """调用 v8.4 部位分离（只读），返回其 report.json。"""
    if not os.path.exists(SEPARATE):
        raise FileNotFoundError("部位分离脚本缺失: %s" % SEPARATE)
    proc = subprocess.run([PY, SEPARATE, "--pdf=%s" % pdf_path],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    m = re.search(r"REPORT=(\S+)", proc.stdout or "")
    if not m:
        raise RuntimeError("部位分离未产出 REPORT:\n%s\n%s" % (proc.stdout[-2000:], proc.stderr[-2000:]))
    with open(m.group(1), encoding="utf-8") as f:
        return json.load(f)


def _load_override(path: str) -> Tuple[List[Dict[str, Any]], List[str], List[Tuple[str, str]], List[Dict[str, Any]]]:
    """读取人工块框 override JSON → (归一化块条目, drop_elements 文本列表, replace_elements 对, add_elements 补录条目)。

    坐标两可（H5 逻辑图块复核界面 2026-09-30 起 norm 由前端直出）：
      - bbox_pt: [x0,y0,x1,y1]（pt，显示系）—— 既有 66/72/63 手标文件用此口径，优先；
      - norm:    [x,y,w,h]（0~1 页面归一化）—— 在 extract_logical_blocks 内按 page.rect 转换。
    drop_elements（2026-10-01 元素级人工剔除）：OCR 对纯图形（如散热槽纹）的幻觉读法
      （63 实证：「昆日图公司」「昆日公公司」conf≈0.5~0.59，图纸中并无此文字），
      按 _core_norm 匹配后剔除；可独立于 blocks 使用（不写 blocks 即沿用自动分块）。
    replace_elements（2026-10-05 元素级人工改写）：outline_ocr 对转曲小字的形近误读
      （63 实证：「APP下载」竖排小字被读成「APP下戴」，conf 0.702；900dpi 目视核实图纸为「下载」），
      按 _core_norm 全等匹配后改写 text；不改变坐标与 kind。
    add_elements（2026-10-14 元素级人工补录）：块级 OCR 对细线空心小字/单字符的漏检
      （48 实证：RS485/A/B/1/2 紧裁剪直测与矢量路径法均确认在图、块级检出为 0），
      人工给定框补录为参与元素（participate=1, source=override_add, kind=curve_text）。
      条目：{"text": str, "bbox_pt":[x0,y0,x1,y1] | "norm":[x,y,w,h], "conf"?: float}。
    """
    with io.open(path, encoding="utf-8") as f:
        data = json.load(f)
    drops: List[str] = []
    if isinstance(data, dict) and isinstance(data.get("drop_elements"), list):
        drops = [str(t).strip() for t in data["drop_elements"] if str(t).strip()]
    replaces: List[Tuple[str, str]] = []
    if isinstance(data, dict) and isinstance(data.get("replace_elements"), list):
        for it in data["replace_elements"]:
            if not isinstance(it, dict):
                continue
            fnd = str(it.get("find") or "").strip()
            rep = str(it.get("text") or "").strip()
            if fnd and rep and _core_norm(fnd) != _core_norm(rep):
                replaces.append((_core_norm(fnd), rep))
    adds: List[Dict[str, Any]] = []
    if isinstance(data, dict) and isinstance(data.get("add_elements"), list):
        for it in data["add_elements"]:
            if not isinstance(it, dict):
                continue
            txt = str(it.get("text") or "").strip()
            if not txt:
                continue
            bb = it.get("bbox_pt")
            nm = it.get("norm")
            if isinstance(bb, list) and len(bb) == 4:
                x0, y0, x1, y1 = (float(v) for v in bb)
                if not (x1 > x0 and y1 > y0):
                    raise ValueError("override add_elements[%r] bbox 非法：%s" % (txt, bb))
                adds.append({"text": txt, "bbox_pt": [x0, y0, x1, y1],
                             "conf": float(it.get("conf", 1.0))})
            elif isinstance(nm, list) and len(nm) == 4:
                adds.append({"text": txt, "_norm": [float(v) for v in nm],
                             "conf": float(it.get("conf", 1.0))})
            else:
                raise ValueError("override add_elements[%r] 缺 bbox_pt[x0,y0,x1,y1] 或 norm[x,y,w,h]" % txt)
    items = data.get("blocks") if isinstance(data, dict) else data
    if not isinstance(items, list) or not items:
        if drops or replaces or adds:
            return [], drops, replaces, adds   # 仅元素级剔除/改写/补录、块沿用自动分块
        raise ValueError("override 文件缺少非空 blocks 数组：%s" % path)
    out: List[Dict[str, Any]] = []
    for i, it in enumerate(items):
        bb = it.get("bbox_pt") or it.get("bbox")
        nm = it.get("norm")
        entry: Dict[str, Any]
        if isinstance(bb, list) and len(bb) == 4:
            x0, y0, x1, y1 = (float(v) for v in bb)
            if not (x1 > x0 and y1 > y0):
                raise ValueError("override blocks[%d] bbox 非法：%s" % (i, bb))
            entry = {"idx": i, "bbox_pt": [x0, y0, x1, y1]}
        elif isinstance(nm, list) and len(nm) == 4:
            entry = {"idx": i, "_norm": [float(v) for v in nm]}
        else:
            raise ValueError("override blocks[%d] 缺 bbox_pt[x0,y0,x1,y1] 或 norm[x,y,w,h]" % i)
        entry.update({
            "name": it.get("name"),
            "view_hint": it.get("view_hint"),
            "has_marking": it.get("has_marking"),
            "_origin": "override",
        })
        out.append(entry)
    return out, drops, replaces, adds


def extract_logical_blocks(pdf_path: str, page_index: int = 0,
                           ocr_on: bool = True,
                           override_blocks: Optional[List[Dict[str, Any]]] = None,
                           drop_elements: Optional[List[str]] = None,
                           replace_elements: Optional[List[Tuple[str, str]]] = None,
                           add_elements: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """产出 `logical-blocks/1` 契约。

    override_blocks 非空时跳过 v8.4 部位分离，直接用人工块框
    drop_elements 非空时按 _core_norm 剔除对应 OCR 元素（元素级人工剔除，2026-10-01）
    replace_elements 非空时按 _core_norm 全等改写元素文本（元素级人工改写，2026-10-05）
    add_elements 非空时按人工给定框补录漏检元素（元素级人工补录，2026-10-14）
    （元素提取/5 分类/判空/命名链路与自动分块完全一致）。"""
    if fitz is None:
        raise RuntimeError("PyMuPDF(fitz) 不可用")
    if override_blocks:
        pg = {"width": 0.0, "height": 0.0, "source": "override", "blocks": override_blocks}
        blocks_source = "override"
    else:
        rep = run_separation(pdf_path)
        pg = rep["pages"][page_index]
        blocks_source = "separation-v8.4"

    doc = fitz.open(pdf_path)
    try:
        page = doc[page_index]
        page.remove_rotation()
        W, H = page.rect.width, page.rect.height
        if override_blocks:
            pg["width"], pg["height"] = W, H
            # norm 口径的人工块框 → 按 remove_rotation 后页面尺寸转 bbox_pt（夹取到页内）
            for _ob in override_blocks:
                _nm = _ob.get("_norm")
                if not _nm:
                    continue
                _nx, _ny, _nw, _nh = (min(max(float(v), 0.0), 1.0) for v in _nm)
                _nw = min(max(_nw, 0.005), 1.0 - _nx)
                _nh = min(max(_nh, 0.005), 1.0 - _ny)
                _ob["bbox_pt"] = [_nx * W, _ny * H, (_nx + _nw) * W, (_ny + _nh) * H]
                _ob.pop("_norm", None)
        img_rects = []
        try:
            for info in page.get_image_info():
                bb = info.get("bbox")
                if bb and len(bb) == 4:
                    img_rects.append(fitz.Rect(*[float(v) for v in bb[:4]]))
        except Exception:
            pass
        drawings = page.get_drawings()
        n_draw = len(drawings)
        # 【2026-10-08 矢量 c 类】页级预筛小路径（图标/QR 的构成路径候选；
        #   结构线/尺寸线/边框是长路径，max(w,h)≤16pt 天然排除）。
        #   携带 (rect, has_fill)：VQA/VQ 实测 N 图标与矢量 QR 均为纯描边（fill 判据
        #   不可作过滤条件），has_fill 仅随簇审计留存。
        #   ⚠ 仅对白名单 drawing_key 启用（VECTOR_C_DRAWING_KEYS 注释载明实证依据），
        #   其余图纸矢量路径不进候选——零回归。
        vec_rects = []
        if os.path.splitext(os.path.basename(pdf_path))[0] in VECTOR_C_DRAWING_KEYS:
            for _d in drawings:
                _r = _d.get("rect")
                if _r is not None and not _r.is_empty and max(_r.width, _r.height) <= 16.0:
                    _hf = bool(getattr(_d, "fill", None)) or \
                        (getattr(_d, "type", "") in ("f", "fs"))
                    vec_rects.append((_r, _hf))
        # L0 数据源：整页文本层 span（与 _elements_in_block 同一坐标系，均在 remove_rotation 之后）
        ctx_spans: List[Tuple[str, Any, str, float]] = []
        try:
            _pd = page.get_text("dict")
        except Exception:
            _pd = {"blocks": []}
        for _b in _pd.get("blocks", []) or []:
            for _ln in (_b.get("lines") or []):
                for _sp in (_ln.get("spans") or []):
                    _t = (_sp.get("text") or "").strip()
                    if _t:
                        ctx_spans.append((_t, fitz.Rect(*_sp["bbox"]),
                                          _sp.get("font") or "", round(float(_sp.get("size") or 0), 2)))
        ctx = PageTextCtx(ctx_spans)


        blocks_out = []
        name_seen: Dict[str, int] = {}
        drop_norms = {_core_norm(t) for t in (drop_elements or []) if _core_norm(t)}
        replace_pairs = [(_core_norm(f), rep) for f, rep in (replace_elements or []) if _core_norm(f)]
        for b in pg["blocks"]:
            bb = b["bbox_pt"]
            if b.get("_origin") == "override":
                # 人工块框：派生量就地计算（与 _extract_separate L1303 同口径）
                x0, y0, x1, y1 = bb
                b["bbox_norm"] = [x0 / W, y0 / H, (x1 - x0) / W, (y1 - y0) / H]
                b["area_pct"] = (x1 - x0) * (y1 - y0) / (W * H) if (W and H) else 0.0
            meta: Dict[str, Any] = {}
            els = _elements_in_block(page, bb, W, H, img_rects, ocr_on=ocr_on, meta=meta, ctx=ctx,
                                     vec_rects=vec_rects)
            # 【2026-10-05 元素级人工改写】override replace_elements：outline_ocr 对转曲
            #   小字的形近误读（63「APP下载」→「APP下戴」）按 _core_norm 全等改写；
            #   在 parts/name 计算前生效，块名随元素自然更新。
            if replace_pairs:
                for e in els:
                    t = _core_norm(e.get("text", ""))
                    if not t:
                        continue
                    for f, _rep in replace_pairs:
                        if t == f:
                            e["text"] = _rep
                            meta["override_replaced"] = meta.get("override_replaced", 0) + 1
            # 【2026-10-01 元素级人工剔除】override drop_elements：
            #   OCR 对纯图形（散热槽纹等）的幻觉读法（63「昆日图公司/昆日公公司」）按
            #   _core_norm 匹配剔除；在 parts/has_marking 计算前生效，块名随元素自然更新。
            if drop_norms:
                _before = len(els)
                els = [e for e in els if _core_norm(e.get("text", "")) not in drop_norms]
                if len(els) != _before:
                    meta["override_dropped"] = _before - len(els)
            # 【2026-10-14 元素级人工补录】override add_elements：块级 OCR 对细线空心
            #   小字/单字符的漏检（48 实证：RS485/A/B/1/2 块级检出 0，紧裁剪直测与
            #   矢量路径法确认在图）按人工给定框补录为参与元素；bbox 中心落入块内才
            #   并入；在 parts/name 计算前生效，块名随元素自然更新。
            if add_elements:
                for _ae in add_elements:
                    _ab = _ae.get("bbox_pt")
                    if _ab is None and _ae.get("_norm"):
                        _nx, _ny, _nw, _nh = (min(max(float(v), 0.0), 1.0) for v in _ae["_norm"])
                        _ab = [_nx * W, _ny * H, (_nx + _nw) * W, (_ny + _nh) * H]
                    if not _ab or len(_ab) != 4:
                        continue
                    _cx, _cy = (_ab[0] + _ab[2]) / 2.0, (_ab[1] + _ab[3]) / 2.0
                    if not (bb[0] <= _cx <= bb[2] and bb[1] <= _cy <= bb[3]):
                        continue
                    els.append({
                        "kind": "curve_text", "text": _ae["text"],
                        "ocr_conf": float(_ae.get("conf", 1.0)),
                        "bbox_norm": [round(_ab[0] / W, 6), round(_ab[1] / H, 6),
                                      round((_ab[2] - _ab[0]) / W, 6),
                                      round((_ab[3] - _ab[1]) / H, 6)],
                        "participate": 1, "source": "override_add",
                    })
                    meta["override_added"] = meta.get("override_added", 0) + 1
            # 【2026-11-25 统一唯一性判别 · override 后二次收敛】
            #   override_add 是第五个文本来源（人工/矢量精测补录），注入后必须再过一次同一道门，
            #   否则「补录项与原 OCR 读法重复」会成为绕过判别的缺口。本层幂等，重复调用无副作用。
            if unify_elements is not None and (add_elements or drop_norms or replace_pairs):
                els = unify_elements(els, meta, stage="override")
            # 阅读序：从上到下、从左到右
            parts = [e for e in els if e["participate"] == 1 and e["text"]]
            parts.sort(key=lambda e: (e["bbox_norm"][1] if e["bbox_norm"] else 9,
                                      e["bbox_norm"][0] if e["bbox_norm"] else 9))
            texts = [e["text"] for e in parts]

            n_img = sum(1 for e in els if e["kind"] in ("qr", "icon"))
            area_pct = b.get("area_pct", 0.0)
            vh = infer_view_hint(texts, bb[2] - bb[0], bb[3] - bb[1], area_pct, n_img, n_draw)
            if b.get("view_hint"):
                vh = str(b["view_hint"])

            # has_marking（§2.2）：a/b/e 参与 + c 类（QR/图标算打标内容）
            has_c = n_img > 0
            has_marking = 1 if (parts or has_c) else 0
            # override 强制位：用户真值标注的「无打标内容图块」（如 72 Hisense正视/侧视/底座
            # 含品牌 logo / 矢量 QR 图案，自动判据会误判 mark=1）→ 人工强制判空。
            forced_empty = False
            if b.get("_origin") == "override" and b.get("has_marking") is not None:
                if int(b["has_marking"]) == 0 and has_marking == 1:
                    has_marking = 0
                    forced_empty = True
            empty_reason = None
            if not has_marking:
                if forced_empty:
                    empty_reason = "override_forced_empty"   # 人工标定为非打标部位
                # 审计口径：OCR 有检出但全是尺寸/说明 → all_dim_note；
                # OCR 检出全为噪声串 → ocr_noise_only；
                # 文本层与 OCR 皆空 → ocr_empty；未开 OCR → no_text_layer
                _NON_MARKING = ("dim", "note", "meta")   # L1：meta 与 dim/note 同样不算打标内容
                if not forced_empty and meta.get("ocr_noise", 0) > 0 and not any(
                        e["kind"] in _NON_MARKING for e in els):
                    empty_reason = "ocr_noise_only"
                elif not forced_empty and (any(e["kind"] in _NON_MARKING for e in els) or meta.get("ocr_raw", 0) > 0):
                    empty_reason = "all_dim_note"
                elif not forced_empty:
                    empty_reason = "ocr_empty" if ocr_on else "no_text_layer"

            low_conf = 0
            if parts and any((e.get("ocr_conf") or 1.0) < LOW_CONF for e in parts):
                low_conf = 1

            if b.get("name"):
                name = str(b["name"])          # 人工显式命名优先
            elif has_marking:
                name = build_name(texts, vh)
            else:
                name = ""
            if name:
                seq = name_seen.get(name, 0)
                if seq:
                    if b.get("name"):
                        name = "%s#%d" % (name, seq + 1)   # 人工显式命名的去重后缀
                    else:
                        name = build_name(texts, vh, dup_seq=seq)
                name_seen[name] = name_seen.get(name, 0) + 1

            blocks_out.append({
                "block_index": b["idx"],
                "bbox_pt": [round(float(v), 2) for v in bb],
                "bbox_norm": [round(float(v), 6) for v in b["bbox_norm"]],
                "area_pct": round(float(area_pct), 3),
                "view_hint": vh,
                "name": name,
                "name_fp": normalize(name),
                "has_marking": has_marking,
                "empty_reason": empty_reason,
                "low_conf": low_conf,
                "n_elements": len(els),
                "n_participate": len(parts),
                "n_image": n_img,
                "elements": els,
            })
    finally:
        doc.close()

    # override 路径没有分离报告的 sha，就地计算（同 sha256 口径：文件字节）
    src_sha = None
    if override_blocks:
        try:
            with open(pdf_path, "rb") as _f:
                src_sha = hashlib.sha256(_f.read()).hexdigest()
        except Exception:
            src_sha = None
        rep_sha: Optional[str] = src_sha
        rep_intact: Optional[bool] = None
    else:
        rep_sha = rep.get("source_sha256_before")
        rep_intact = rep.get("source_intact")

    return {
        "schema": SCHEMA,
        "algo_version": (ALGO + "+override") if override_blocks else ALGO,
        "blocks_source": blocks_source,
        "source_pdf": pdf_path,
        "source_sha256": rep_sha,
        "source_intact": rep_intact,
        "page_index": page_index,
        "page": {"width": pg["width"], "height": pg["height"], "source": pg.get("source")},
        "n_blocks": len(blocks_out),
        "n_has_marking": sum(1 for b in blocks_out if b["has_marking"]),
        "blocks": blocks_out,
    }


def main(argv: List[str]) -> int:
    pid = None
    pdf = None
    out = None
    no_ocr = False
    json_only = False
    override = None
    # 同时支持【等号形式 --pdf=】与【分离形式 --pdf <path>】：
    # C# 侧 V2Python 用 ProcessStartInfo.ArgumentList 传参（自动处理空格/引号），
    # 传的是分离形式，若只认等号形式会静默走到 usage 分支并退出码 2。
    i = 0
    while i < len(argv):
        a = argv[i]
        nxt = argv[i + 1] if i + 1 < len(argv) else None
        if a == "--pid" and nxt is not None:
            pid = int(nxt); i += 2; continue
        if a == "--pdf" and nxt is not None:
            pdf = nxt; i += 2; continue
        if a == "--json-out" and nxt is not None:
            out = nxt; i += 2; continue
        if a == "--override" and nxt is not None:
            override = nxt; i += 2; continue
        if a.startswith("--pid="):
            pid = int(a.split("=")[1])
        elif a.startswith("--pdf="):
            pdf = a.split("=", 1)[1]
        elif a.startswith("--json-out="):
            out = a.split("=", 1)[1]
        elif a.startswith("--override="):
            override = a.split("=", 1)[1]
        elif a == "--no-ocr":
            no_ocr = True
        elif a == "--json-only":
            json_only = True
        i += 1

    if not pdf and pid:
        import sqlite3
        con = sqlite3.connect(os.path.join(PROJECT, "data", "drawingsv2.db"))
        row = con.execute("select pdf_path from v2_drawing_profiles where id=?", (pid,)).fetchone()
        con.close()
        if not row:
            print("profile %d 不存在" % pid)
            return 2
        pdf = row[0]

    if not pdf:
        print("用法: python logical_blocks.py --pdf=<pdf> | --pid=<id>  [--json-out=<path>] [--no-ocr] [--override=<blocks.json>]")
        return 2

    ovr = None
    drops = None
    replaces = None
    adds = None
    if override:
        if not os.path.exists(override):
            print("override 文件不存在：%s" % override)
            return 2
        ovr, drops, replaces, adds = _load_override(override)

    res = extract_logical_blocks(pdf, ocr_on=not no_ocr, override_blocks=ovr,
                                 drop_elements=drops, replace_elements=replaces,
                                 add_elements=adds)
    if json_only:
        # C# 侧 V2Python.RunAsync 用 ExtractJson 切「首个 { 到最后 }」，
        # 若再打印摘要行会被包进 JSON 区间 → 必须独占 stdout。
        print(json.dumps(res, ensure_ascii=False))
        return 0
    if out:
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with io.open(out, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=2)
        print("WROTE=%s" % out)
    print("块数=%d  有打标=%d  空块=%d" % (res["n_blocks"], res["n_has_marking"],
                                          res["n_blocks"] - res["n_has_marking"]))
    for b in res["blocks"]:
        print("  P%-2d %-11s has_marking=%d low_conf=%d 元素=%d(参与%d) %s%s"
              % (b["block_index"] + 1, b["view_hint"], b["has_marking"], b["low_conf"],
                 b["n_elements"], b["n_participate"],
                 (b["name"][:60] if b["name"] else "(空块)"),
                 ("  ← " + b["empty_reason"]) if b["empty_reason"] else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
