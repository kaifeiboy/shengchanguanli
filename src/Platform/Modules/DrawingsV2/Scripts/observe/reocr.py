# -*- coding: utf-8 -*-
"""reocr —— 缺标红二次局部重 OCR。

【为什么需要（m2.7-reocr-miss）】
整图盲 OCR 对低对比激光丝印会偶发漏检 → 已映射落点的「缺标红」其实是误红
（实证：记录 1721「模式」整图未检到，但局部放大 + 降噪后清晰可见）。
本模块在「块匹配良好」的前提下，对缺标红元素**已映射的照片落点**做二次
高倍放大 + 降噪重 OCR；若检出与声明文本一致的内容 → 由 C# 把该红元素翻绿，
直接纠正 1721 类误红。

【契约】schema = "observe-reocr/1"
输入 regions：norm_bbox 列表 [[x,y,w,h], ...]（相对矫正后照片，∈ [0,1]）。
输出：每个 region 的 OCR 文本列表（text/conf/norm_bbox 全局照片坐标）。

【约束】复用 observe/text.T.detect 单例引擎（与整图盲 OCR 同一识别器、同一
合并逻辑），不新建 RapidOCR；det_limit_side_len 保持 RapidOCR 默认（736），
四周补白边 ≥64px（DB 检测需要上下文，见 verify.py 注释）。
"""
from __future__ import annotations

import time

import cv2
import numpy as np

from . import VERSION, geometry as G
from . import text as T

SCHEMA = "observe-reocr/1"

# 落点四周外扩：给 OCR 留上下文（落点来自仿射映射，可能比真实字略偏）
MARGIN_RATIO = 0.5
MARGIN_MIN_PX = 16.0
# 小裁剪白边 padding（与 verify.py 同源约束：极端长宽比条带 DB 检测失灵）
TEXT_PAD_MIN = 64
TEXT_PAD_RATIO = 0.25
# 强放大：最短边放大到该值再 OCR（比整图盲 OCR 更激进，召回小字）
REOCR_MIN_SIDE = 240.0
# 【m3.2 2026-11-25】放大上限 6 → 3：实测 0.30/0.60 两轮下 6 与 3 的命中结果**完全相同**
#   （12 照片 26 红区域 + 50 条历史救回案例全量复核，0 例损失），但 canvas 像素随 s² 增长，
#   6 倍放大是「小区域被放大到 1440px」的主要成本来源。
REOCR_UPSCALE_MAX = 3.0
# 【m3.2 2026-11-25】canvas 长边上限：OCR 耗时 ∝ canvas 像素，而落点框可能被仿射放大成
#   病态尺寸（实测 rec1922 出现 4608×3097，单区域 31.9s，最坏 97.6s，是「单张 72s」的真凶）。
#   封顶 2400 实测：该区域 31.9→20.1s 且仍命中；封顶 1600 会丢（rec1793 的 AC-N 救不回），
#   故取 2400。只对超出者降采样（未超出的区域完全不受影响，故小字召回能力不变）。
CANVAS_MAX_SIDE = 2400
# 降噪参数：7,21 → 5,15（templateWindowSize, searchWindowSize）。
#   实测 26 区域 + 50 救回案例：命中结果 0 差异，降噪耗时省约 40%（占重 OCR 总耗时 58%）。
DENOISE_H = 5
DENOISE_SEARCH = 15
# OCR 置信下限：低于此的结果不采信（与 observe/text.MIN_CONF=0.50 一致）
MIN_CONF = 0.50


def _reocr_region(bgr: np.ndarray, nb: list) -> list:
    """对单个归一化区域做放大 + 降噪 + OCR，返回全局照片坐标的文本列表。"""
    H, W = bgr.shape[:2]
    nx, ny, nw, nh = (float(v) for v in nb)
    x0 = nx * W
    y0 = ny * H
    w = nw * W
    h = nh * H
    mx = max(w * MARGIN_RATIO, MARGIN_MIN_PX)
    my = max(h * MARGIN_RATIO, MARGIN_MIN_PX)
    cx0 = int(max(0, x0 - mx))
    cy0 = int(max(0, y0 - my))
    cx1 = int(min(W, x0 + w + mx))
    cy1 = int(min(H, y0 + h + my))
    crop = bgr[cy0:cy1, cx0:cx1].copy()
    if crop.size == 0:
        return []

    # 降噪：激光标记低对比 + 外壳纹理噪声（fastNlMeansDenoisingColored 对彩色小丝印稳）
    try:
        den = cv2.fastNlMeansDenoisingColored(crop, None, 10, 10, DENOISE_H, DENOISE_SEARCH)
    except Exception:
        den = crop

    # 白边：DB 检测需要上下文，纯条带会直接失灵（verify.py 实测）
    pad = max(TEXT_PAD_MIN, int(max(den.shape[0], den.shape[1]) * TEXT_PAD_RATIO))
    canvas = cv2.copyMakeBorder(den, pad, pad, pad, pad,
                                cv2.BORDER_CONSTANT, None, (255, 255, 255))

    # 强放大：让最短边 >= REOCR_MIN_SIDE，更易召回小字
    min_side = float(min(canvas.shape[:2]))
    s = 1.0
    if min_side < REOCR_MIN_SIDE:
        s = min(REOCR_UPSCALE_MAX, REOCR_MIN_SIDE / min_side)
        canvas = cv2.resize(canvas, None, fx=s, fy=s, interpolation=cv2.INTER_CUBIC)

    # 病态大画布封顶（见 CANVAS_MAX_SIDE 注释）。k 必须并入下面的坐标反算，
    # 否则命中框会整体缩小 k 倍、落点错位（与 2026-10-13 的 cx1/cy1 BUGFIX 同类风险）。
    k = 1.0
    if max(canvas.shape[:2]) > CANVAS_MAX_SIDE:
        k = CANVAS_MAX_SIDE / float(max(canvas.shape[:2]))
        canvas = cv2.resize(canvas, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
    scale = s * k

    regions = T.detect(canvas)
    out = []
    for r in regions:
        if r.conf < MIN_CONF:
            continue
        rx0, ry0, rx1, ry1 = r.bbox
        # 坐标映射回全局照片：canvas --/scale(去放大与封顶)--> 去白边(-pad) --> + 裁剪原点(cx0,cy0)
        # ⚠ 必须 v/scale - pad（不能 (v-pad)/s：会把 pad 也除了 scale，放大时整体偏移）
        gx0 = (rx0 / scale) - pad + cx0
        gy0 = (ry0 / scale) - pad + cy0
        # ⚠ 2026-10-13 BUGFIX：右端原为 + cx1/+ cy1，等于把「裁剪区原点」当成了
        #   「裁剪区终点」——因为 rx1/ry1 是画布(canvas)坐标系的右下角，它对应的
        #   裁剪区坐标也应当以裁剪区原点 cx0/cy0 为基准平移。原写法使回吐框宽
        #   =(rx1/s-pad)+cx1，比真实值恰好多出裁剪区宽度(实测 AC-L 多 766px、
        #   AC-N 多 796px，两者恰好等于各自裁剪宽)。gx0/gy0 原本就是 +cx0，
        #   说明原意就是「统一 + 裁剪原点」，是右两行写错。
        gx1 = (rx1 / scale) - pad + cx0
        gy1 = (ry1 / scale) - pad + cy0
        out.append({
            "text": r.text,
                "conf": round(r.conf, 4),
                "norm_bbox": G.norm_bbox(gx0, gy0, gx1, gy1, W, H),
                # 【P2c 2026-10-13】方向角（度，与 observe/text.TextRegion.angle 同约定）：
                #   从 OCR 四点框上边缘向量算出。仿射映射输出的是轴对齐矩形、对旋转 90°
                #   的竖排文字会失真（实测 AC-N 真值竖长 170x290 而落点框横长 241x100），
                #   下游据本字段判断「此处是竖排」→ 用本框替换失真的轴对齐框。
                "angle": round(getattr(r, "angle", 0.0) or 0.0, 2),
            })
    return out


def reocr_image(bgr: np.ndarray, regions: list) -> dict:
    t0 = time.perf_counter()
    out = []
    for i, nb in enumerate(regions):
        if not nb or len(nb) != 4:
            out.append({"index": i, "texts": [], "error": "invalid norm_bbox"})
            continue
        try:
            texts = _reocr_region(bgr, nb)
        except Exception as e:  # 单区域失败不影响其它区域
            texts = []
            out.append({"index": i, "texts": [], "error": str(e)[:200]})
            continue
        out.append({"index": i, "texts": texts})
    return {
        "schema": SCHEMA,
        "generator": {"name": "observe-reocr", "version": VERSION, "cv2": cv2.__version__},
        "regions": out,
        "diagnostics": {"ms": round((time.perf_counter() - t0) * 1000, 1),
                        "region_count": len(regions)},
    }


def reocr_file(path: str, regions: list) -> dict:
    data = np.fromfile(path, dtype=np.uint8)
    bgr = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if bgr is None:
        raise RuntimeError(f"cannot read image: {path}")
    return reocr_image(bgr, regions)
