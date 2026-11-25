# -*- coding: utf-8 -*-
"""图块内文本元素的唯一性判别（底层判别层，2026-11-25）

【为什么放在这里】
同一处打标文字在图纸侧有四个互相独立的来源：PDF 文本层 span、块级 600dpi OCR、
象限补扫 OCR、人工 override 补录。四个来源各自都合理，但彼此不知道对方存在，
因此同一处文字会被描述两次（甚至三种读法）。此前只在 OCR 收尾处做过一次
「curve_text 且 _core_norm 全等」的局部合并——那是**事后补丁**：新增来源（补扫、
override、旋转文字）天然绕过它，一旦出现「不是全等而是包含/截断/拼接」的重复就完全失守。

这里把它提升为**提取管线的必经环节**：任何文本元素进入块之前都必须经过
`ElementRegistry.add()` 的唯一性判定；四个来源走同一道门，判据只依赖
「规范化文本 + 页面几何 + 来源优先级」三样客观事实，不含任何图纸白名单。
新增第五个来源时只要走同一个入口，就自动受约束。

【四类冗余与判据】（2026-11-25 全库 21 图纸 / 288 参与元素标定）
  R1 完全重复：规范化文本相同 且 同处（IoU≥0.5 或 中心距<0.8×字高）
     → 保留一条（来源优先级 → 置信度 → 文本长度）。位置条件不可省：
       同一块内确有「同文本不同位置」的真实多实例（68 的三组 RS485 端子实证）。
  R2 包含/截断：短串 ⊂ 长串、且短框 ≥60% 落在长框内、len(短)≥3
     → 去短。来源护栏：短串来源优先级**高于**长串时不去（文本层 span 是权威原文，
       被 OCR 拼串包含时该删的是 OCR 那条，由 R3/匹配期包含判据处理，不在提取期误删真值）。
  R3 相邻残片：同行(|Δcy|<0.8×字高) + 水平相接(gap≤1.5×字高) + 严格前/后缀
        + len(短)≥4 + 短/长 ≤0.75 + 长度差≥3
     → 去短。这条专治「文本层框截断」：72 的 `LOW VOLTAGE` span 实测只有 9.97pt 宽
       （3.58pt×11字符应≈20pt，只覆盖左半），块级 OCR 在右半又读出 `LTAGE` 残片。
       len≥4 是硬护栏：48 的 `A` 与 `AC-L` 是真实并列的两个端子标注，长度 1 不触发。

【R4 单字符变体（Q↔O、HITACHI↔HTACH）为何不在这里删】
  谁对取决于照片，提取期没有照片上下文，删错就把真绿变假红。该类已由
  `BlockTextMatcher`「块内变体中和」（Decision/BlockTextMatcher.cs L383-399、L442-467）
  在匹配期消化——红元素若与块内命中文本互为单字符变体则降级为灰。
  这里只输出审计分组（`variant_group`），不改任何判定。

【回滚】
  环境变量 `V2_UNIFY=off` 可整体关闭本层，退回 2026-09-29 的旧行为，便于 A/B 复核。
"""
from __future__ import annotations

import os
import re
import unicodedata
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

# ---------------- 已标定阈值（改动须同步 bump DecisionVersion 并全库回归） ----------------
DUP_IOU = 0.5             # R1 同处判据：包围盒 IoU 下限
DUP_CDIST_H = 0.8         # R1 同处判据：中心距 < 0.8×字高（替代 IoU 用于小框）
CONTAIN_MIN = 0.6         # R2 短框落在长框内的面积占比下限
CONTAIN_MIN_LEN = 3       # R2 短串规范化长度下限（2 字以内多为符号/单位，不判）
ADJ_SAME_ROW = 0.8        # R3 同行：|Δcy| < 0.8×较大字高
ADJ_GAP = 1.5             # R3 相接：水平间隙 ≤ 1.5×较大字高
ADJ_MIN_LEN = 4           # R3 短串长度硬护栏（排除单个字母/数字标注）
ADJ_LEN_RATIO = 0.75      # R3 短/长长度比上限（残片只占一段，接 AC-L↔AC-L2 不触发）
ADJ_LEN_DIFF = 3          # R3 长度差下限
VARIANT_LEV = 2           # R4 审计分组：编辑距离上限
VARIANT_IOU = 0.5         # R4 审计分组：包围盒 IoU 下限

# 来源优先级（数值越大越可信）。文本层是 PDF 原文，高于任何 OCR 读数；
# override_add 是人工/矢量精测补录，低于文本层但高于 OCR（人可能手误，原文不会）。
SOURCE_PRIORITY = {
    "text_layer": 50,
    "override_add": 40,
    "outline_ocr": 20,
    "outline_ocr_rot": 18,
    "outline_ocr_quad": 10,
}
DEFAULT_PRIORITY = 5


def enabled() -> bool:
    """V2_UNIFY=off 时整层关闭（回滚开关，仅用于 A/B 复核）。"""
    return (os.environ.get("V2_UNIFY") or "").strip().lower() not in ("off", "0", "false")


@lru_cache(maxsize=8192)
def norm_key(s: str) -> str:
    """唯一性判据用的规范化：去空白/标点/全角差异，只留字母·数字·汉字，统一大写。

    加 lru_cache：同一块内文本会被 O(n²) 反复比对，规范化是纯函数、文本重复率高，
    缓存后单块判别从「每对都重算」降到「每条算一次」（密排块实测 9ms → 亚毫秒）。
    """
    if not s:
        return ""
    # 全角/半角与空白差异一律抹平（NFKC 会把全角字母转半角、圈码转成普通字符）
    s = unicodedata.normalize("NFKC", s).upper()
    return re.sub(r"[^0-9A-Z\u4e00-\u9fff]", "", s)


def _bbox(el: Dict[str, Any]) -> Optional[Tuple[float, float, float, float]]:
    b = el.get("bbox_norm")
    if not b or len(b) != 4:
        return None
    try:
        x, y, w, h = (float(v) for v in b)
    except Exception:
        return None
    if w <= 0 or h <= 0:
        return None
    return x, y, w, h


def _iou(a, b) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    ix, iy = max(ax, bx), max(ay, by)
    ix1, iy1 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    inter = max(0.0, ix1 - ix) * max(0.0, iy1 - iy)
    if inter <= 0:
        return 0.0
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


def _contain(inner, outer) -> float:
    ix, iy = max(inner[0], outer[0]), max(inner[1], outer[1])
    ix1 = min(inner[0] + inner[2], outer[0] + outer[2])
    iy1 = min(inner[1] + inner[3], outer[1] + outer[3])
    inter = max(0.0, ix1 - ix) * max(0.0, iy1 - iy)
    area = inner[2] * inner[3]
    return inter / area if area > 0 else 0.0


def _lev(a: str, b: str) -> int:
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (a[i - 1] != b[j - 1]))
        prev = cur
    return prev[len(b)]


def _prio(el: Dict[str, Any]) -> int:
    return SOURCE_PRIORITY.get(str(el.get("source") or ""), DEFAULT_PRIORITY)


def _rank(el: Dict[str, Any]) -> Tuple[int, float, int]:
    """同一处文字的多条读法里，谁留下：来源优先级 → 置信度 → 文本长度（长读法信息更全）。"""
    conf = el.get("ocr_conf")
    conf = float(conf) if isinstance(conf, (int, float)) else 0.0
    return (_prio(el), conf, len(norm_key(el.get("text", ""))))


def _decide_drop(a: Dict[str, Any], b: Dict[str, Any]) -> Optional[Tuple[str, int]]:
    """判定 a/b 是否描述同一处文字。返回 (规则, 该删的下标 0=a/1=b) 或 None。"""
    ka, kb = norm_key(a.get("text", "")), norm_key(b.get("text", ""))
    if not ka or not kb:
        return None
    ba, bb = _bbox(a), _bbox(b)
    if ba is None or bb is None:
        # 无坐标元素只能按文本全等归并（不同位置的同文本一律保留，宁可多留）
        return None

    # ---- R1 完全重复：同文本 + 同处 ----
    if ka == kb:
        acx, acy = ba[0] + ba[2] / 2.0, ba[1] + ba[3] / 2.0
        bcx, bcy = bb[0] + bb[2] / 2.0, bb[1] + bb[3] / 2.0
        cdist = ((acx - bcx) ** 2 + (acy - bcy) ** 2) ** 0.5
        hmed = max(min(ba[3], bb[3]), 1e-9)
        if _iou(ba, bb) >= DUP_IOU or cdist < DUP_CDIST_H * hmed:
            return ("R1", 0 if _rank(a) < _rank(b) else 1)

    # ---- R2 包含/截断 ----
    if ka in kb or kb in ka:
        short, long_, bs, bl = (a, b, ba, bb) if len(ka) <= len(kb) else (b, a, bb, ba)
        ks = ka if len(ka) <= len(kb) else kb
        if len(ks) >= CONTAIN_MIN_LEN and _contain(bs, bl) >= CONTAIN_MIN:
            # 来源护栏：短串更权威（文本层原文被 OCR 拼串包含）→ 不删，交匹配期包含判据
            if _prio(short) <= _prio(long_):
                return ("R2", 0 if short is a else 1)

        # ---- R3 相邻拼接残片 ----
        kl = kb if short is a else ka
        same_row = abs((ba[1] + ba[3] / 2.0) - (bb[1] + bb[3] / 2.0)) < ADJ_SAME_ROW * max(ba[3], bb[3])
        gap = max(ba[0], bb[0]) - min(ba[0] + ba[2], bb[0] + bb[2])
        adjacent = gap <= ADJ_GAP * max(ba[3], bb[3])
        tail = (kl.endswith(ks) or kl.startswith(ks)) and ks != kl
        if (same_row and adjacent and tail
                and len(ks) >= ADJ_MIN_LEN
                and len(ks) <= ADJ_LEN_RATIO * len(kl)
                and len(kl) - len(ks) >= ADJ_LEN_DIFF):
            return ("R3", 0 if short is a else 1)
    return None


class ElementRegistry:
    """块内文本元素的登记器：add() 逐条做唯一性判别，unify() 做一次全量收敛（幂等）。

    用法（提取管线）：
        reg = ElementRegistry(meta)
        reg.add({...})            # 每个来源、每条文本元素都必须走这里
        els = reg.elements        # 或 reg.unify() 后再取（override 注入后调用一次）
    """

    def __init__(self, meta: Optional[Dict[str, Any]] = None):
        self.elements: List[Dict[str, Any]] = []
        self.meta = meta if meta is not None else {}
        self._on = enabled()

    # -- 登记：先与已登记元素比对，被判为冗余则丢弃（或替换掉旧的那条）--
    def add(self, el: Dict[str, Any]) -> bool:
        if not self._on or not norm_key(el.get("text", "")):
            self.elements.append(el)
            return True
        for i, cur in enumerate(self.elements):
            d = _decide_drop(cur, el)
            if d is None:
                continue
            rule, idx = d
            if idx == 1:                      # 新来的冗余 → 不登记
                self._count(rule, "new")
                return False
            self.elements[i] = el             # 旧的那条冗余 → 新的替换
            self._count(rule, "replace")
            return True
        self.elements.append(el)
        return True

    # -- 全量收敛：所有来源登记完后（含 override 注入）统一再走一遍，幂等 --
    def unify(self) -> List[Dict[str, Any]]:
        if not self._on:
            return self.elements
        els = self.elements
        drop = set()
        for i in range(len(els)):
            if i in drop:
                continue
            for j in range(i + 1, len(els)):
                if j in drop:
                    continue
                d = _decide_drop(els[i], els[j])
                if d is None:
                    continue
                rule, idx = d
                victim = i if idx == 0 else j
                drop.add(victim)
                self._count(rule, "unify")
                if victim == i:
                    break
        if drop:
            self.elements = [e for i, e in enumerate(els) if i not in drop]
        self._mark_variants()
        return self.elements

    # -- R4 只审计分组，不改判定（匹配期「块内变体中和」负责只计一次）--
    def _mark_variants(self) -> None:
        els = self.elements
        n = 0
        for i in range(len(els)):
            ka = norm_key(els[i].get("text", ""))
            ba = _bbox(els[i])
            if not ka or ba is None:
                continue
            for j in range(i + 1, len(els)):
                kb = norm_key(els[j].get("text", ""))
                bb = _bbox(els[j])
                if not kb or bb is None or ka == kb:
                    continue
                if _iou(ba, bb) < VARIANT_IOU:
                    continue
                if _lev(ka, kb) > VARIANT_LEV:
                    continue
                gid = els[i].get("variant_group") or "vg%d" % (i + 1)
                els[i]["variant_group"] = gid
                els[j]["variant_group"] = gid
                n += 1
        if n:
            self.meta["element_variant_groups"] = self.meta.get("element_variant_groups", 0) + n

    def _count(self, rule: str, how: str) -> None:
        k = "element_dup_%s_%s" % (rule.lower(), how)
        self.meta[k] = self.meta.get(k, 0) + 1


def unify_elements(els: List[Dict[str, Any]], meta: Optional[Dict[str, Any]] = None,
                   stage: str = "") -> List[Dict[str, Any]]:
    """对已组装好的元素列表做一次收敛（就地净化）。

    与 ElementRegistry 的区别：此入口不改变「先到先得」，只做全量去冗余，
    用于 override 注入之后（那时元素已 append 完毕，不需要逐条登记）。

    `V2_UNIFY=off` 时**不是**「完全不去重」，而是退回 2026-09-29 的旧规则
    （仅 curve_text 且 `_core_norm` 全等才合并），以保证回滚语义为「回到改动前的行为」，
    而不是「关掉所有去重」——后者会让 A/B 基线失真。
    """
    if not enabled():
        return legacy_curve_text_merge(els, meta) if stage == "block" else els
    meta = meta if meta is not None else {}
    reg = ElementRegistry(meta)
    reg.elements = list(els)
    out = reg.unify()
    if stage:
        stages = meta.get("element_unify_stages")
        if not isinstance(stages, list):
            stages = meta["element_unify_stages"] = []
        stages.append(stage)
    return out


def _legacy_core_norm(s: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", (s or "").lower())


def legacy_curve_text_merge(els: List[Dict[str, Any]],
                            meta: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """2026-09-29 旧规则原样保留（回滚基线 / A-B 对照用）：
    仅 `kind=="curve_text"` 且 `_core_norm` 完全相同 → 合并，保留高置信一条。"""
    ct_idx = [i for i, e in enumerate(els) if e.get("kind") == "curve_text"]
    cores = [_legacy_core_norm(els[i].get("text", "")) for i in ct_idx]
    drop = set()
    for x in range(len(ct_idx)):
        if ct_idx[x] in drop:
            continue
        for y in range(x + 1, len(ct_idx)):
            if ct_idx[y] in drop:
                continue
            if cores[x] and cores[x] == cores[y]:
                xi, yi = ct_idx[x], ct_idx[y]
                if (els[xi].get("ocr_conf") or 0) >= (els[yi].get("ocr_conf") or 0):
                    drop.add(yi)
                else:
                    drop.add(xi)
    if drop and meta is not None:
        meta["ocr_dup_variant"] = len(drop)
    return [e for i, e in enumerate(els) if i not in drop]
