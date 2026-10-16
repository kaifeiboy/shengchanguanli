using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;

namespace Platform.Modules.DrawingsV2.Decision;

/// <summary>
/// P3 · 文本命中选块 + 四色判定（docs/逻辑图块方案_2026-09-26.md §0.5.1 / §0.5.3 / §0.5.3.1）。
///
/// <para>【范式】判定 = 照片 OCR 文本去「图块内的打标内容」里查是否存在：
/// 命中 → 🟢绿；文本差异（块有照片无 / 照片多出 / 相似或包含但非全等）→ 🔴红；图标·QR 任一方缺 → 🟡黄；d 类不参与 → ⚪灰。
/// **★ 2026-09-27 用户最终口径：黄色只给图标/QR，文本差异一律红（不再有"文本黄"）。**
/// **判定不依赖坐标**（坐标只服务 P4 的红框落点，见 §0.5.5）。</para>
///
/// <para>【输入隔离（防干扰的两道闸门，方案 §2.1 / §2.3）】
/// ① 只检索 <c>has_marking=1</c> 的块 —— 空块不进候选，天然不可能产生假绿/假红；
/// ② 只比对 <c>participate=1</c> 的元素 —— d 类（尺寸/标注/说明）与 c 类（图标/QR）不参与文本命中。</para>
///
/// <para>【零回归】本类结果通过 compare 响应的 <c>blockMatch</c> 附加字段下传（P3-b 已并入），
/// 既有 <c>verdicts</c> 口径一字不改；两套判定并列共存、互不影响。</para>
///
/// <para>【文本不黄·只绿或红】命中（全等 / 照片整行包含 / 低置信命中）一律 🟢绿；
/// 文本差异（相似编辑距离 1、包含但非全等、块有照片无、照片多出）一律 🔴红。
/// 黄色仅保留给图标/QR 的"任一方缺"（见 <see cref="JudgeCodeExistence"/>）。</para>
///
/// <para>★ 2026-09-27 实证修正一（照片整行粘连）：照片 OCR 常把整条铭牌读成一行
/// 「PC-P1HVQ服务热线400-860-1111 NNFC」，而图纸块内是逐条元素「服务热线400-860-1111」。
/// 二者既不全等、长度比也 &lt;0.6 → 按原 §0.5.3.1 判据会全部漏命（假红）。
/// 故新增判据 2：**照片串包含块内元素（needle ≥4）即命中**，与既有
/// <see cref="TextNormalizer.Contains"/>「打标项在实例文本中定位」的语义一致。</para>
///
/// <para>★ 2026-09-27 实证修正二（召回不足仍判红）：照片只 OCR 到 1~2 条文本时，
/// 块内未命中的元素按用户最终口径仍判 🔴红（文本差异一律红），但记 <c>degraded</c> 供诊断；
/// 不再降黄（黄色仅图标/QR）。</para>
/// </summary>
public static class BlockTextMatcher
{
    // —— 阈值（方案 §0.5.3.1 用户拍板 + 2026-09-27 实证修正）——
    private const int FuzzyMinLen = 6;        // 长度 ≥6 才允许 ≤1 处差异
    private const int FuzzyMaxDist = 1;       // 允许的编辑距离
    private const double ContainRatio = 0.6;  // 包含关系：短/长 ≥0.6 才算相似命中
    private const int MinTextLen = 2;         // 过短噪声串不参与检索（与 Python _is_valid_marking 同口径）
    private const int MinContainLen = 4;      // 实证修正一：包含判据的最短 needle（低于此必须全等，防短串假命中）
    /// <summary>【2026-10-09 型号多字母修正】照片 token 边界外「多出段」判红的最大长度。
    /// ≤该长度且不属于块内其它内容 → 视为「本元素多打了字」→ 红；否则视为整行粘连/邻项粘连 → 绿。
    /// <para><b>阈值 1（实测标定，勿轻易放宽）</b>：用户诉求是「型号多了一个字母」这类**单字符**溢出。
    /// 实测比对：取 1 时4 个关键用例全对；放宽到 2 或 3 会把 pid66「YCWA15NC」误判红——
    /// 照片 OCR 读成 "YCWA15NCBQ…"（BQ 是邻项噪声粘连），属粘连而非本元素多字。
    /// 另：「服务热线」「400-860-1111」触行尾时溢出段是整行（≥7 字符），任何阈值下都判绿。</para></summary>
    private const int OverflowMaxLen = 1;
    private const double LowConfOcr = 0.60;   // 元素 OCR 置信低于此 → 命中仍判绿（仅标注低置信，文本命中不降黄；黄仅图标/QR）
    private const int MinPhotoTextsForRed = 3;// 召回不足诊断阈值：照片有效文本少于此记 degraded（文本差异仍判红）

    // —— 四色（与既有 MarkState 语义对齐的展示口径）——
    public const string Green = "green";     // 一致
    public const string Red = "red";         // 缺标
    public const string Yellow = "yellow";   // 仅图标/QR：任一方缺（文本永不黄）
    public const string Gray = "gray";       // 跳过（图标/QR/d 类/空文本）

    // ================= 照片侧输入 =================

    public sealed class PhotoText
    {
        public string Text { get; set; } = "";
        public string Key { get; set; } = "";
        public double? Conf { get; set; }
        public double[]? Norm { get; set; }
        /// <summary>【2026-10-09 字符级定位】该行墨色段的像素 x 区间（列投影），null 表示未提供。</summary>
        public List<double[]>? InkRuns { get; set; }
    }

    /// <summary>照片侧检出的码/图标（observe/1 的 codes[]：type / data / bbox / conf）。
    /// 用于 §0.5.3.2 规则 3 的**存在性核对**：只比「有没有」，绝不读 content。</summary>
    public sealed class PhotoCode
    {
        public string Type { get; set; } = "";
        public string? Data { get; set; }
        public double[]? Norm { get; set; }
    }

    /// <summary>取照片侧 codes[]（zxingcpp → cv2-QR → 分块扫描 三级召回的结果）。</summary>
    public static List<PhotoCode> ExtractPhotoCodes(JsonElement? observeRoot)
    {
        var list = new List<PhotoCode>();
        if (observeRoot is not { ValueKind: JsonValueKind.Object } obs) return list;
        if (!obs.TryGetProperty("codes", out var arr) || arr.ValueKind != JsonValueKind.Array) return list;

        foreach (var c in arr.EnumerateArray())
        {
            if (c.ValueKind != JsonValueKind.Object) continue;
            string type = "";
            if (c.TryGetProperty("type", out var tp) && tp.ValueKind == JsonValueKind.String)
                type = tp.GetString() ?? "";
            string? data = null;
            if (c.TryGetProperty("data", out var dd) && dd.ValueKind == JsonValueKind.String)
                data = dd.GetString();
            double[]? norm = null;
            if (c.TryGetProperty("norm_bbox", out var nb) && nb.ValueKind == JsonValueKind.Array
                && nb.GetArrayLength() >= 4)
            {
                norm = new double[4];
                for (int i = 0; i < 4; i++)
                    norm[i] = nb[i].ValueKind == JsonValueKind.Number ? nb[i].GetDouble() : 0.0;
            }
            list.Add(new PhotoCode { Type = type, Data = data, Norm = norm });
        }
        return list;
    }

    public sealed class PhotoQuality
    {
        public bool Usable { get; set; } = true;
        public List<string> Reasons { get; set; } = new();
        public int OcrTexts { get; set; }
        public double Sharpness { get; set; }
    }

    /// <summary>从 observe/1 文档取照片 OCR 文本（texts[]：text / conf / norm_bbox）。</summary>
    public static List<PhotoText> ExtractPhotoTexts(JsonElement? observeRoot)
    {
        var list = new List<PhotoText>();
        if (observeRoot is not { ValueKind: JsonValueKind.Object } obs) return list;
        if (!obs.TryGetProperty("texts", out var arr) || arr.ValueKind != JsonValueKind.Array) return list;

        foreach (var t in arr.EnumerateArray())
        {
            if (t.ValueKind != JsonValueKind.Object) continue;
            if (!t.TryGetProperty("text", out var tx) || tx.ValueKind != JsonValueKind.String) continue;
            var text = tx.GetString() ?? "";
            if (text.Trim().Length == 0) continue;

            double? conf = null;
            if (t.TryGetProperty("conf", out var cf) && cf.ValueKind == JsonValueKind.Number)
                conf = cf.GetDouble();

            double[]? norm = null;
            if (t.TryGetProperty("norm_bbox", out var nb) && nb.ValueKind == JsonValueKind.Array
                && nb.GetArrayLength() >= 4)
            {
                norm = new double[4];
                for (int i = 0; i < 4; i++)
                    norm[i] = nb[i].ValueKind == JsonValueKind.Number ? nb[i].GetDouble() : 0.0;
            }

            list.Add(new PhotoText { Text = text, Key = TextNormalizer.LooseKey(text), Conf = conf, Norm = norm,
                                    InkRuns = ReadInkRuns(t) });
        }
        return list;
    }

    /// <summary>从 observe/1 文本项读 ink_runs（列投影墨色段，**归一化** x 区间，与 norm_bbox 同基准）。
    /// 【2026-10-09 字符级定位】用于把文本差异精确框到字符级；缺失时下游回退宽度加权估算。</summary>
    private static List<double[]>? ReadInkRuns(JsonElement t)
    {
        if (!t.TryGetProperty("ink_runs", out var ir) || ir.ValueKind != JsonValueKind.Array) return null;
        var list = new List<double[]>();
        foreach (var r in ir.EnumerateArray())
        {
            if (r.ValueKind != JsonValueKind.Array || r.GetArrayLength() < 2) continue;
            double a = r[0].ValueKind == JsonValueKind.Number ? r[0].GetDouble() : 0;
            double b = r[1].ValueKind == JsonValueKind.Number ? r[1].GetDouble() : 0;
            if (b > a) list.Add(new[] { a, b });
        }
        return list.Count >= 2 ? list : null;
    }

    /// <summary>从 observe/1 文档取照片质量（quality：usable / reasons / ocr_texts / sharpness）。</summary>
    public static PhotoQuality ExtractQuality(JsonElement? observeRoot)
    {
        var q = new PhotoQuality();
        if (observeRoot is not { ValueKind: JsonValueKind.Object } obs) return q;
        if (!obs.TryGetProperty("quality", out var qj) || qj.ValueKind != JsonValueKind.Object) return q;

        if (qj.TryGetProperty("usable", out var u))
            q.Usable = u.ValueKind != JsonValueKind.False;
        if (qj.TryGetProperty("ocr_texts", out var ot) && ot.ValueKind == JsonValueKind.Number)
            q.OcrTexts = ot.GetInt32();
        if (qj.TryGetProperty("sharpness", out var sh) && sh.ValueKind == JsonValueKind.Number)
            q.Sharpness = sh.GetDouble();
        if (qj.TryGetProperty("reasons", out var rs) && rs.ValueKind == JsonValueKind.Array)
            foreach (var r in rs.EnumerateArray())
                if (r.ValueKind == JsonValueKind.String) q.Reasons.Add(r.GetString() ?? "");
        return q;
    }

    // ================= 输出 =================

    public sealed class ElementVerdict
    {
        public string Kind { get; set; } = "";
        public string? Text { get; set; }
        public string Color { get; set; } = Gray;
        public string Reason { get; set; } = "";
        public string? PhotoText { get; set; }     // 命中的照片文本（红/灰/未检出为 null）
        /// <summary>true = 照片侧确实找到了对应文本（命中即绿）；false = 未检出 / 红 / 灰。
        /// ★ 仅用于区分「真正命中(绿)」与「未命中」——绿才计入块得分(Score=NGreen)，
        ///   否则零命中块会靠其它颜色数当选 Top1（文本差异一律红、黄仅图标/QR，故不存在"命中类黄"）。</summary>
        public bool Hit { get; set; }
        public double[]? Norm { get; set; }        // 块内元素归一化框（图纸侧，P4 映射输入）
        public double? OcrConf { get; set; }
        // —— P4 照片侧落点 ——
        public double[]? PhotoNorm { get; set; }   // 照片侧归一化框（[x,y,w,h]）；null = 无照片坐标（L3 不画框）
        public string MappingLevel { get; set; } = "";  // L2=照片侧直接检出框；L3=无照片坐标（块有照片无/码缺失）
        /// <summary>【2026-10-09 A方案·图标相邻文本】本文本元素命中绿来自「剥离相邻图标 OCR 并入的首/尾字符」，
        /// 前缀归因图标已存在。调用方（Match）据此把相邻 c 类图标翻绿。仅当块内声明相邻 icon 时可能置位。</summary>
        public bool IconPrefixConsumed { get; set; }
        /// <summary>【P2c 2026-10-13】true = 该元素所在文本为**竖排**（旋转 90°）。
        /// <para>背景：仿射映射只对框中心做变换、输出轴对齐矩形，**旋转信息被丢弃** →
        /// 竖排文字被画成横框（实测 AC-N 照片真值竖长 170x290 / w-h=0.59，而落点框是
        /// 横长 241x100 / w-h=2.42，形状完全失真）。</para>
        /// <para>⚠ 两侧契约里方向信息本来就缺（DB <c>v2_block_elements</c> 无 angle 字段），
        /// 本字段是首个把方向带进判定的通道：仅在「二次重 OCR 命中」时按检出框的 angle 置位，
        /// 供 H5 画旋转框/竖排标签。未命中时保持 false（不猜）。</para></summary>
        public bool Vertical { get; set; }
    }

    public sealed class BlockVerdict
    {
        public long Id { get; set; }
        public int BlockIndex { get; set; }
        public string BlockKey { get; set; } = "";
        public string Name { get; set; } = "";
        public string ViewHint { get; set; } = "Unspecified";
        /// <summary>命中块的图纸页级归一化框 [x,y,w,h]（型号驱动：H5 图纸画布高亮命中块整体区域；逐元素四色明细在结论卡片）。取自 <c>LogicalBlockView.Norm</c>。</summary>
        public double[]? BlockNorm { get; set; }
        /// <summary>命中块所在图纸页（供图纸预览定位）。</summary>
        public int PageIndex { get; set; }
        public double Score { get; set; }
        public int NGreen { get; set; }
        public int NRed { get; set; }
        public int NYellow { get; set; }
        public int NGray { get; set; }
        public int NHit { get; set; }              // 真正命中数（绿），块排序与 Top 选择的唯一依据
        public int NCodeOk { get; set; }           // c 类：图纸与照片双方都具备 → 绿
        public int NCodeMissing { get; set; }      // c 类：任一方不具备 → 黄
        public List<ElementVerdict> Elements { get; set; } = new();
    }

    public sealed class MatchResult
    {
        public bool Enabled { get; set; }         // false = 未产出结论（无块 / 照片不可用 / 零命中），调用方走原有兜底
        public string Reason { get; set; } = "";
        public bool Degraded { get; set; }        // true = 照片侧召回不足（仅诊断用；文本差异仍判红）
        public string? DegradeReason { get; set; }
        public int NBlocks { get; set; }          // 该图纸块总数（含空块）
        public int NCandidates { get; set; }      // 参与检索的块数（has_marking=1）
        public BlockVerdict? Top { get; set; }    // 命中条目最多的块
        public List<BlockVerdict> Candidates { get; set; } = new();  // Top-3（H5 可切换）
        public List<ElementVerdict> Extra { get; set; } = new();     // 照片有、Top 块内没有 → 红（多标，文本差异）
        public List<string> PhotoTexts { get; set; } = new();        // 照片侧文本快照（审计用，截断 40 条）
        public int NPhotoCodes { get; set; }                         // 照片侧检出的码/图标条数（审计）
    }

    // ================= 主入口 =================

    /// <summary>
    /// 文本命中：照片 OCR 文本 ↔ 块内打标内容。
    /// </summary>
    /// <param name="blocks">该档案全部逻辑块（含空块，由本方法自行隔离）。</param>
    /// <param name="photo">照片 OCR 文本（<see cref="ExtractPhotoTexts"/>）。</param>
    /// <param name="quality">照片质量（<see cref="ExtractQuality"/>）；usable=false → 直接不产出结论。</param>
    public static MatchResult Match(IReadOnlyList<V2Store.LogicalBlockView> blocks,
                                    IReadOnlyList<PhotoText> photo, PhotoQuality? quality = null,
                                    IReadOnlyList<PhotoCode>? codes = null)
    {
        var codesList = codes ?? Array.Empty<PhotoCode>();
        var res = new MatchResult { NBlocks = blocks.Count, NPhotoCodes = codesList.Count };
        var photoUsable = photo.Where(p => p.Key.Length >= MinTextLen).ToList();
        res.PhotoTexts = photoUsable.Take(40).Select(p => p.Text).ToList();

        var cands = blocks.Where(b => b.HasMarking).ToList();
        res.NCandidates = cands.Count;
        if (cands.Count == 0)
        {
            res.Reason = "该图纸没有参与匹配的图块（需先跑 blocks 提取，或全部块均无打标内容）";
            return res;
        }

        // 质量闸门：照片不可用 → 不谎报缺标（与既有 NotComparable 口径一致）
        if (quality is { Usable: false })
        {
            res.Reason = "照片质量不可用：" + string.Join("; ", quality.Reasons) + " → 不作缺标判定，请重拍";
            return res;
        }

        // 召回闸门：照片侧证据不足 → 仅记 degraded 供诊断；文本差异仍判红（黄色仅图标/QR）
        // 【2026-09-30 准确度修复】OCR 对模糊字形常输出「口」占位（实例：记录 1000「昆日」→「口口」），
        //   条数够但内容残缺，缺标红可信度低 → 同样记 degraded，结论卡片提示重拍/人工复核。
        bool degraded = photoUsable.Count < MinPhotoTextsForRed;
        int placeholderCnt = photoUsable.Count(p => !string.IsNullOrEmpty(p.Text)
                                && p.Text.Length - p.Text.Replace("口", "").Length >= 2);
        if (!degraded && placeholderCnt > 0) degraded = true;
        res.Degraded = degraded;
        if (degraded)
            res.DegradeReason = placeholderCnt > 0
                ? $"照片 OCR 含 {placeholderCnt} 条「口」占位（模糊字形识别失败），内容可能残缺；文本差异仍判红，建议重拍或人工复核"
                : $"照片侧仅 OCR 到 {photoUsable.Count} 条有效文本（<{MinPhotoTextsForRed}）；文本差异仍判红（用户口径：文本一律绿或红）";

        if (photoUsable.Count == 0)
        {
            res.Reason = "照片侧未 OCR 到有效文本，无法做文本命中";
            return res;
        }

        foreach (var b in cands)
        {
            var bv = new BlockVerdict
            {
                Id = b.Id,
                BlockIndex = b.BlockIndex,
                BlockKey = b.BlockKey,
                Name = b.Name,
                ViewHint = b.ViewHint,
                PageIndex = b.PageIndex,
                BlockNorm = ToDouble(b.Norm)   // 命中块图纸页级框：H5 图纸画布高亮整体区域
            };

            // 图标相邻文本识别（照片侧图标常被 OCR 并入相邻文本首/尾字符，如 N 图标 + "NFC" → "NNFC"）。
            // 仅当块内声明相邻 icon 元素时启用后续前缀剥离（精度护栏：无相邻 icon 的文本一律不触发）。
            var iconAdj = ComputeIconAdjacency(b);          // 文本元素下标 → 相邻 icon 元素下标
            var iconsToFlip = new HashSet<int>();
            var iconPhotoNorm = new Dictionary<int, double[]?>();
            // 【2026-10-09 型号多字母修正】块内其它参与文本元素的 key 集合：用于判定「照片边界溢出段
            //   是否其实是块内另一条内容垫在行尾/行首」（那是粘连，不是本元素多字）→ 避免误伤判红。
            var blockKeysAny = new Dictionary<string, bool>(StringComparer.Ordinal);
            foreach (var e0 in b.Elements)
            {
                if (e0.Kind is "qr" or "icon" || !e0.Participate) continue;
                var k0 = TextNormalizer.LooseKey(e0.Text);
                if (k0.Length > 0) blockKeysAny[k0] = true;
            }

            for (int ei = 0; ei < b.Elements.Count; ei++)
            {
                var el = b.Elements[ei];
                bool hasAdj = iconAdj.ContainsKey(ei);
                var ev = JudgeElement(el, photoUsable, degraded, b.LowConf, codesList, hasAdj, blockKeysAny);
                bv.Elements.Add(ev);
                if (hasAdj && ev.IconPrefixConsumed)
                {
                    iconsToFlip.Add(iconAdj[ei]);
                    iconPhotoNorm[iconAdj[ei]] = ev.PhotoNorm;
                }
                bool isCode = ev.Kind is "qr" or "icon";
                if (isCode)
                {
                    // c 类单独统计，且**不进 NHit / Score**：
                    // 粗判下只要照片有任意码就算「具备」，若计分会让含 QR 的块莫名胜过真正命中文本的块。
                    if (ev.Color == Green) bv.NCodeOk++; else bv.NCodeMissing++;
                }
                else
                {
                    switch (ev.Color)
                    {
                        case Green: bv.NGreen++; break;
                        case Red: bv.NRed++; break;
                        case Yellow: bv.NYellow++; break;
                        default: bv.NGray++; break;
                    }
                    if (ev.Color == Green) bv.NHit++;   // 命中=绿才计入块得分（文本差异红、icon/QR黄均不计）
                }
            }

            // 翻绿被「相邻图标 OCR 前缀」命中归因的 icon 元素：剥离前缀后文本命中 → 图标已在照片中
            //（OCR 并入相邻文本），存在性成立 → 由黄翻绿。仅作用于 ComputeIconAdjacency 认定的相邻 icon。
            foreach (var iconIdx in iconsToFlip)
            {
                var iev = bv.Elements[iconIdx];
                if (iev.Color != Green)
                {
                    iev.Color = Green;
                    iev.Hit = true;
                    iev.PhotoText = "图标";
                    iev.PhotoNorm = iconPhotoNorm.TryGetValue(iconIdx, out var pn) ? pn : iev.PhotoNorm;
                    iev.MappingLevel = "L2";
                    iev.Reason = "图标：照片 OCR 将图标并入相邻文本（如 NNFC），剥离前缀后相邻文本命中 → 图标已存在（粗判，仅验存在性，不比图案）";
                    bv.NCodeMissing--;
                    bv.NCodeOk++;
                }
            }

            // ★ 块内 OCR 重复变体中和（2026-09-29 真实照片复验驱动）：同一物理条码被 OCR 双检出为
            //   不同读法（如 YCWA15NCWQ ↔ YCWA15NCWO，单字符误读），使「同一处文本」既绿又红、
            //   虚增「缺标」红。凡红元素 LooseKey 与块内某绿元素 LooseKey 编辑距离≤1，判定为同一处
            //   文本的 OCR 变体 → 该红降级为灰、不计入 NRed。仅作用于单字符差异，避免误杀真实数字
            //   差异（如两段不同电话号码）。提取期无照片上下文，故放到选块阶段用命中信息中和。
            var greenKeys = bv.Elements
                .Where(e => e.Color == Green && !string.IsNullOrEmpty(e.Text))
                .Select(e => TextNormalizer.LooseKey(e.Text))
                .ToHashSet();
            foreach (var ev in bv.Elements)
            {
                if (ev.Color != Red || string.IsNullOrEmpty(ev.Text)) continue;
                var rk = TextNormalizer.LooseKey(ev.Text);
                if (greenKeys.Any(gk => Levenshtein(rk, gk) <= 1))
                {
                    ev.Color = Gray;
                    ev.Reason = "同块内与命中文本为 OCR 单字符变体（如 Q↔O），判为同一处文本，不计缺标";
                    bv.NRed--;
                    bv.NGray++;
                }
            }

            // ★ 得分只认「真正命中」：绿 1.0（文本差异已归红，不再有"命中类黄"计入得分）。
            // 图标/QR 的绿/黄不计入 Score（见上方 isCode 分支）。
            bv.Score = bv.NGreen;
            res.Candidates.Add(bv);
        }

        // ★ 选块改「命中率优先」（2026-09-30 用户拍板，修复 66 YCWA15NCBQ 铭牌照片选中
        //   25 元素整机块而非干净铭牌条的问题）：主排序仍看命中数（保召回，端子区照片
        //   命中整机块的正确场景不受影响），同命中数时以绿命中率（绿/参与文本数）排序——
        //   大块靠"未命中元素多"不再占优；再按红少、最后黄少。Score 字段保留 =NGreen 供对外展示。
        res.Candidates = res.Candidates
            .OrderByDescending(c => c.NGreen)
            .ThenByDescending(c => c.NGreen / (double)Math.Max(1, c.NGreen + c.NRed + c.NYellow))
            .ThenBy(c => c.NRed)          // 命中率同档时，缺标条数更少者优先
            .ThenBy(c => c.NYellow)
            .ToList();

        var top = res.Candidates.FirstOrDefault();
        if (top is null || top.Score <= 0)
        {
            res.Reason = "照片文本未命中任何图块（保持既有整图兜底，不引入新失败模式）";
            return res;
        }

        res.Top = top;
        res.Candidates = res.Candidates.Take(3).ToList();
        res.Enabled = true;

        // 【P4+ 坐标映射加强（2026-09-30）】未命中元素（缺标红）此前 PhotoNorm=null → L3 不画框，
        //   现场看不出「缺在照片哪个位置」。用已命中元素的「块内相对位置 ↔ 照片框」锚点对拟合
        //   仿射（≥3 对）或并集粗配（2 对），把缺标元素映射到照片坐标 → 可画框落点。
        MapMissingElements(top);

        // 【2026-09-30 修复·照片多出不再一律判红】
        //   现场反馈「开/关」「AB」等真实存在的打标被标红：根因是图纸侧提取漏了这些内容，
        //   照片 OCR 读到后落进 extra，被旧规则一律判红，与「缺标/文本差异」混淆不清。
        //   现按三类处理：
        //   ① 与块内某参与元素互为 OCR 变体（编辑距离≤1 / 包含关系）→ 同一处文本，不再重复标；
        //   ② 疑似变量数据（机身编号/序列号：无汉字、长度≥5、数字占比≥50%）→ 灰、不画框；
        //   ③ 其余真实文本（图纸块内未列出）→ 黄「多标」；红只保留给「块内有而照片缺失/不一致」。
        var consumed = new HashSet<string>(StringComparer.Ordinal);
        foreach (var ev in top.Elements)
            if (ev.PhotoText is { Length: > 0 } pt) consumed.Add(TextNormalizer.LooseKey(pt));

        // 【2026-09-30 准确度修复·单字母豁免】端子/按键的单字母标识（A、B…）因 MinTextLen=2
        //   在元素侧被判灰跳过；照片 OCR 常把它们读成连串（如 AB）。若变体比对只看非灰元素，
        //   连串会漏配而误标「照片多出」（实例：记录 1004，块内 A|B vs 照片 AB）。
        //   故灰元素中的**单字母**仍参与 extra 变体比对（仅用于消重，不改变元素判定）。
        var blockKeys = top.Elements
            .Where(e => !string.IsNullOrEmpty(e.Text) && (e.Color != Gray || IsSingleLetter(e.Text)))
            .Select(e => TextNormalizer.LooseKey(e.Text!))
            .Where(k => k.Length > 0)
            .ToList();

        foreach (var p in photoUsable)
        {
            if (consumed.Contains(p.Key)) continue;
            // ① OCR 变体：与块内元素编辑距离≤1 或互相包含 → 已是同一处文本
            bool variant = blockKeys.Any(bk =>
                Levenshtein(p.Key, bk) <= 1
                || (p.Key.Length >= MinContainLen && (bk.Contains(p.Key, StringComparison.Ordinal)
                                                      || p.Key.Contains(bk, StringComparison.Ordinal))));
            if (variant) continue;
            // ② 变量数据：机身编号/序列号 → 灰，不画框（每台机器不同，不参与打标比对）
            if (IsSerialLike(p.Text))
            {
                res.Extra.Add(new ElementVerdict
                {
                    Kind = "photo_extra",
                    Text = p.Text,
                    Color = Gray,
                    Reason = "疑似变量数据/机身编号（每台不同），不参与打标比对",
                    PhotoText = p.Text,
                    PhotoNorm = null,
                    MappingLevel = "L3",
                    OcrConf = p.Conf
                });
                continue;
            }
            // ③ 其余 → 黄（多标：照片上有、图纸块内未列出）
            res.Extra.Add(new ElementVerdict
            {
                Kind = "photo_extra",
                Text = p.Text,
                Color = Yellow,
                Reason = "照片多出：Top 块内没有此内容（多标→黄；红仅表示块内有而照片缺失/不一致）",
                PhotoText = p.Text,
                PhotoNorm = p.Norm,
                MappingLevel = "L2",
                OcrConf = p.Conf
            });
        }

        // 照片侧有码/图标，而 Top 块内没有任何 c 类元素 → 任一方不具备 → 黄（多标）
        if (codesList.Count > 0 && !top.Elements.Any(e => e.Kind is "qr" or "icon"))
        {
            foreach (var c in codesList.Take(3))
                res.Extra.Add(new ElementVerdict
                {
                    Kind = "photo_extra_code",
                    Text = null,
                    Color = Yellow,
                    Reason = "照片检出码/图标，但 Top 块内没有对应 c 类元素（任一方不具备）→ 黄",
                    Norm = null,
                    PhotoNorm = c.Norm,
                    MappingLevel = "L2"
                });
        }
        return res;
    }

    // ================= 单元素判定 =================

    /// <summary>
    /// §0.5.3.2 规则 3：QR / 图标**只核「双方是否都具备」**，不读内容、不比图案。
    /// 都具备 → 🟢 绿；任一方不具备 → 🟡 黄。
    /// <para>当前为**粗判**（P3-b）：仅看照片侧 codes 是否非空。P4 接入 L1 映射后升级为
    /// 「c 类元素 bbox 投影到照片后，照片码的 bbox 中心是否落在投影区内」。</para>
    /// </summary>
    private static ElementVerdict JudgeCodeExistence(ElementVerdict ev, V2Store.LogicalElementView el,
                                                     IReadOnlyList<PhotoCode> codes)
    {
        bool bothSides = codes.Count > 0;          // 图纸侧有（元素本身即在），照片侧看 codes
        if (bothSides)
        {
            ev.Color = Green;
            ev.Hit = true;
            ev.PhotoText = el.Kind == "qr" ? "二维码" : "图标";
            var codeNorm = codes.FirstOrDefault(c => c.Norm is { Length: 4 })?.Norm;
            ev.PhotoNorm = codeNorm;               // 照片检出码框（L2）
            ev.MappingLevel = codeNorm is null ? "L3" : "L2";
            ev.Reason = el.Kind == "qr"
                ? "二维码：图纸与照片两侧均具备（粗判，仅验存在性，不读内容）"
                : "图标：图纸与照片两侧均具备（粗判，仅验存在性，不比图案）";
        }
        else
        {
            ev.Color = Yellow;
            ev.Hit = false;
            ev.PhotoNorm = null;
            ev.MappingLevel = "L3";
            ev.Reason = el.Kind == "qr"
                ? "二维码：照片侧未检出任何码 → 任一方不具备 → 黄"
                : "图标：照片侧未检出对应图标 → 任一方不具备 → 黄";
        }
        return ev;
    }

    private static ElementVerdict JudgeElement(V2Store.LogicalElementView el,
                                               List<PhotoText> photo, bool degraded, bool blockLowConf,
                                               IReadOnlyList<PhotoCode> codes, bool hasAdjacentIcon,
                                               Dictionary<string, bool> blockKeysAny)
    {
        var ev = new ElementVerdict
        {
            Kind = el.Kind,
            Text = el.Text,
            Norm = ToDouble(el.Norm),
            OcrConf = el.OcrConf
        };

        // 闸门：不参与匹配的元素 → 灰，永不产生红/绿
        //   d 类 = dim(线性尺寸) / meta(图纸元信息：日期·版本·序号) / note(说明文字)  ← 2026-09-27 L1 拆分
        //   ⚠ c 类（图标/QR）按用户在 2026-09-27 重申的口径【不再走灰】，
        //     改判「双方是否都具备」→ 都具备绿 / 任一方缺黄（§0.5.3.2 规则 3）。
        //     本闸门仅拦截 d 类；c 类的存在性核对在 JudgeCodeExistence 中处理。
        bool isCode = el.Kind is "qr" or "icon";
        if (!el.Participate && !isCode)
        {
            ev.Color = Gray;
            ev.Reason = el.Kind switch
            {
                "qr" => "二维码：只验存在性与位置，不参与文本命中",
                "icon" => "图标：只验存在性与位置，不参与文本命中",
                "dim" => "线性尺寸标注：d 类不参与匹配（有量纲证据）",
                "meta" => "图纸元信息（日期/版本/标注序号）：d 类不参与匹配（2026-09-27 L1 新增）",
                "note" => "说明文字：d 类不参与匹配",
                _ => "不参与匹配"
            };
            return ev;
        }

        if (isCode) return JudgeCodeExistence(ev, el, codes);

        var key = TextNormalizer.LooseKey(el.Text);
        if (key.Length < MinTextLen)
        {
            ev.Color = Gray;
            ev.Reason = "内容过短/噪声串，不参与命中";
            return ev;
        }

        bool lowConf = blockLowConf || (el.OcrConf is { } c && c < LowConfOcr);

        // 1) 全等 → 绿（低置信仍判绿，仅标注低置信）
        var exact = photo.FirstOrDefault(p => string.Equals(p.Key, key, StringComparison.Ordinal));
        if (exact is not null) return Hit(ev, exact, lowConf, blockLowConf, el.OcrConf, "命中：文本一致", codes);

        // 2) 【2026-10-09 A方案·图标相邻文本】照片侧相邻图标常被 OCR 并入相邻文本的首/尾字符
        //   （如 N 图标 + "NFC" → "NNFC"，或整行粘连 "...NNFC"）。剥离首/尾单字符后，若剩余核心以本内容
        //   起止（图标在边界）→ 命中绿，前缀归因图标存在性（相邻 c 类图标翻绿见 Match 循环后处理）。
        //   ⚠ 精度护栏：仅当块内声明相邻 icon 元素（ComputeIconAdjacency）时启用；无相邻 icon 的文本
        //      一律不触发，对其它图纸/正常文本零泛化风险。专治短内容（key < MinContainLen=4）被图标
        //      前缀顶掉、落入规则 4「包含关系但不一致→红」的误标（实例：NFC）。
        //   ★【2026-10-09 排序修正】本规则必须**前置于规则 2'**（下方"包含内含"判据）：
        //      NNFC 中 NFC 顶在 token 尾部，若先走 2'会被判「触边界 → 多字 → 红」而假红；
        //      本规则带图标邻接护栏、更精确，故优先命中→ 绿，图标同时翻绿。
        if (hasAdjacentIcon && key.Length >= MinTextLen)
        {
            foreach (var p in photo)
            {
                if (p.Text.Length < key.Length + 1) continue;            // 必须比块内容多至少 1 字符（图标被并入）
                string fcKey = TextNormalizer.LooseKey(p.Text.Substring(1));     // 去首字符
                if (fcKey.Length >= key.Length
                    && (fcKey.StartsWith(key, StringComparison.Ordinal) || fcKey.EndsWith(key, StringComparison.Ordinal)))
                    return HitIconPrefixed(ev, p, lowConf, blockLowConf, el.OcrConf, codes,
                        "命中：照片 OCR 将相邻图标（单字符）并入本文本边界，剥离该字符后内容一致 → 前缀归因图标已存在（粗判，仅验存在性）");
                string bcKey = TextNormalizer.LooseKey(p.Text.Substring(0, p.Text.Length - 1));  // 去尾字符
                if (bcKey.Length >= key.Length
                    && (bcKey.StartsWith(key, StringComparison.Ordinal) || bcKey.EndsWith(key, StringComparison.Ordinal)))
                    return HitIconPrefixed(ev, p, lowConf, blockLowConf, el.OcrConf, codes,
                        "命中：照片 OCR 将相邻图标（单字符）并入本文本边界，剥离该字符后内容一致 → 后缀归因图标已存在（粗判，仅验存在性）");
            }
        }

        // 2')【实证修正一】照片整行串包含块内内容（needle ≥4）→ 命中
        //    场景：照片 OCR 把整条铭牌读成一行，图纸块内是逐条元素。
        //    ⚠【2026-10-09 修正·型号多字母假绿】用户明确：「打标内多了一个字母不符合预期，
        //      应在不同位置做出红色标示」。此前「包含」不分形态，PC-P1HVQ ⊂ PCP1HVQA（型号多A）
        //      也被判绿。修正为**分级**判定，避免误伤正常的整行粘连：
        //      · key 触到 token 首/尾，**且溢出很短（≤OverflowMaxLen 字符）且不是块内其它元素**
        //        → 判红（照片该内容多打了字 = 真实文本差异，如型号多一字母）。
        //      · 其余情形（溢出很长 / 溢出本身是块内另一条内容，如「服务热线」垫在行尾、
        //        OCR 把 BQ 粘进 YCWA15NC→YCWA15NCBQ）→ 维持判绿（属粘连/误读，不是本元素多字）。
        if (key.Length >= MinContainLen)
        {
            var host = photo.FirstOrDefault(p => p.Key.Length > key.Length
                                                  && p.Key.Contains(key, StringComparison.Ordinal));
            if (host is not null)
            {
                int at = host.Key.IndexOf(key, StringComparison.Ordinal);
                bool startsAtBoundary = at == 0;                           // key 顶到 token 开头 → 外侧多出字符
                bool endsAtBoundary = at + key.Length >= host.Key.Length; // key 顶到 token 结尾 → 外侧多出字符
                if (!startsAtBoundary && !endsAtBoundary)
                    return Hit(ev, host, lowConf, blockLowConf, el.OcrConf, "命中：照片文本包含该内容（整行粘连场景）", codes);

                // 触到边界 → 计算「紧邻 key 的连续溢出段」，判是否为「本元素多打了字」
                //   ⚠ 溢出段必须**截到块内其它元素的起点为止**，不能直接取整行剩余：
                //   否则 PC-P1HVQ ⊂ "PCP1HVQA服务热线…" 的溢出会算成整行（长度 >OverflowMaxLen）
                //   而被误放行。截断后PC-P1HVQ 的溢出= "A"（真差异→红），
                //   而「服务热线」触尾时的溢出 = "PCP1HVQA"（整段都是块内另一元素内容 → 不判红）。
                string overflow = AdjacentOverflow(host.Key, key, at, startsAtBoundary, blockKeysAny, el.Text);
                bool shortOverflow = overflow.Length > 0 && overflow.Length <= OverflowMaxLen;
                // 溢出段若本身就是块内另一条内容（如「服务热线」「NFC便捷控制」垫在行尾），
                // 说明是粘连顺序问题，不是本元素多字 → 仍判绿。
                bool overflowIsOtherMarking = overflow.Length >= MinContainLen
                    && blockKeysAny.ContainsKey(overflow);
                if (!shortOverflow || overflowIsOtherMarking)
                    return Hit(ev, host, lowConf, blockLowConf, el.OcrConf, "命中：照片文本包含该内容（整行粘连场景）", codes);

                // 短溢出且非块内其它内容 → 照片侧多打了字→ 文本差异 → 红
                ev.Color = Red;
                ev.PhotoText = host.Text;
                ev.PhotoNorm = TrimCodeOverlap(host.Norm, codes);
                ev.MappingLevel = "L2";
                ev.Reason = $"包含但非完整内含（照片该内容多出「{overflow}」→ 文本差异→红）";
                // ★ 字符级定位（2026-10-09 用户要求「把差异定位到字符」+「只框不一样的字符」）：
                //   整行粘连场景下 host.Norm 覆盖整行（如"PC-P1HVQA 服务热线400-860-1111 NNFC"
                //   一个 OCR 框），直接拿来当红框会把整行标红。收窄到**差异字符本身**（如那个 A）。
                //   两 级：L2 优先用 observe 侧列投影出的真实墨色段边界（host.InkRuns）夹取；
                //      缺失时才回退 L1 字符宽度加权估算（CJK=2/ASCII=1）。
                //   ⚠ L1 估算误差实测可达 ±1 字符（汉字真实宽≈1.5 个 ASCII 单位，按 CJK=2 累计偏 80px，
                //      恰把红框从真正不同的 A 上挪开 → 框住了吻合部分）。故有 InkRuns 时必须走 L2。
                var narrow = NarrowToCharDiff(host, key, at, startsAtBoundary, blockKeysAny, el.Text);
                if (narrow is { Length: 4 }) ev.PhotoNorm = narrow;
                ev.MappingLevel = "L2";
                return ev;
            }
        }

        // 3) 相似：长度 ≥6 且编辑距离 ≤1 → 文本差异（部分不同）→ 红（记最近照片文本供 P4 字符级对齐）
        if (key.Length >= FuzzyMinLen)
        {
            PhotoText? best = null;
            int bestDist = int.MaxValue;
            foreach (var p in photo)
            {
                if (Math.Abs(p.Key.Length - key.Length) > FuzzyMaxDist) continue;
                var d = Levenshtein(key, p.Key);
                if (d <= FuzzyMaxDist && d < bestDist) { bestDist = d; best = p; }
            }
            if (best is not null)
            {
                ev.Color = Red;
                ev.PhotoText = best.Text;
                ev.PhotoNorm = TrimCodeOverlap(best.Norm, codes);   // 最近照片文本框（P4 在差异附近画红）；2026-10-01 压码裁剪
                ev.MappingLevel = "L2";
                ev.Reason = $"相似但不一致：编辑距离 {bestDist}（部分不同→红）";
                return ev;
            }
        }

        // 4) 包含关系且短/长 ≥0.6 但非全等 → 文本差异（部分不同）→ 红
        //    （"块文本被照片整行包含"已在规则 2 判绿；此处是照片⊂块等反向部分包含）
        foreach (var p in photo)
        {
            var (s, l) = p.Key.Length <= key.Length ? (p.Key.Length, key.Length) : (key.Length, p.Key.Length);
            if (l == 0 || (double)s / l < ContainRatio) continue;
            if (key.Contains(p.Key, StringComparison.Ordinal) || p.Key.Contains(key, StringComparison.Ordinal))
            {
                ev.Color = Red;
                ev.PhotoText = p.Text;
                ev.PhotoNorm = TrimCodeOverlap(p.Norm, codes);     // 最近照片文本框（P4 落点）；2026-10-01 压码裁剪
                ev.MappingLevel = "L2";
                ev.Reason = "包含关系但不一致（部分不同→红）";
                return ev;
            }
        }

        // 5) 块内有、照片侧一条都没命中 → 文本差异一律红（黄仅图标/QR）
        ev.Color = Red;
        ev.PhotoNorm = null;          // 照片侧无对应坐标 → L3（P4 不画框，仅列表标注）
        ev.MappingLevel = "L3";
        ev.Reason = degraded
            ? "未检出但判红：照片侧 OCR 证据不足，按文本差异口径仍标红（degraded）"
            : "缺标：块内有此打标内容，照片侧未 OCR 到";
        return ev;
    }

    /// <summary>【2026-10-01 绿框压码修正】照片 OCR 检测框与照片侧码框（QR）重叠时，
    /// 裁掉重叠侧、保留较大剩余部分。场景：OCR 把 QR 图案误读为「口」并与相邻文本
    /// 合并成一行检测框（如「口QHRLA」），框左端落在 QR 上 → 文本绿框盖住码区。
    /// 仅影响画框坐标与映射锚点质量，不改任何四色结论。
    /// 裁后过小（宽&lt;0.02 或高&lt;0.005）则放弃裁剪维持原框（宁缺勿错）。</summary>
    private static double[]? TrimCodeOverlap(double[]? norm, IReadOnlyList<PhotoCode> codes)
    {
        if (norm is not { Length: 4 } || codes.Count == 0) return norm;
        double x0 = norm[0], y0 = norm[1], x1 = norm[0] + norm[2], y1 = norm[1] + norm[3];
        foreach (var c in codes)
        {
            if (c.Norm is not { Length: 4 } cn) continue;
            double cx1 = cn[0] + cn[2], cy1 = cn[1] + cn[3];
            double ix0 = Math.Max(x0, cn[0]), ix1 = Math.Min(x1, cx1);
            double iy0 = Math.Max(y0, cn[1]), iy1 = Math.Min(y1, cy1);
            if (ix1 <= ix0 || iy1 <= iy0) continue;
            // 明显重叠才裁：横向 ≥15% 文本宽 且 纵向 ≥50% 较矮者（码与文本同行场景）
            if (ix1 - ix0 < 0.15 * norm[2]) continue;
            if (iy1 - iy0 < 0.5 * Math.Min(norm[3], cn[3])) continue;
            double leftW = ix0 - x0, rightW = x1 - ix1;
            if (rightW >= leftW) x0 = ix1; else x1 = ix0;
        }
        double w = x1 - x0, h = y1 - y0;
        if (w < 0.02 || h < 0.005) return norm;
        return new[] { x0, y0, w, h };
    }

    private static ElementVerdict Hit(ElementVerdict ev, PhotoText p, bool lowConf, bool blockLowConf,
                                      double? ocrConf, string reason, IReadOnlyList<PhotoCode> codes)
    {
        ev.PhotoText = p.Text;
        ev.PhotoNorm = TrimCodeOverlap(p.Norm, codes);   // 照片侧直接检出框（L2）；2026-10-01 裁掉与照片码框重叠
                                                         //（OCR 把 QR 图案误读为「口」并入文本行 → 框起点压码）
        ev.MappingLevel = "L2";
        // 文本命中即绿（含低置信命中）：黄色仅图标/QR，文本差异才红、匹配即绿。
        ev.Color = Green;
        ev.Hit = true;
        ev.Reason = lowConf
            ? (blockLowConf
                ? $"块级低置信命中（仍判绿）：{reason}"
                : $"元素 OCR 低置信命中（conf={ocrConf:0.00}，仍判绿）：{reason}")
            : reason;
        return ev;
    }

    /// <summary>字符视觉宽度权重：CJK 记 2、ASCII 记 1（用于把整行框按字符数比例切分）。
    /// 实测 1491：等权（不区分 CJK）会让红框明显偏右——"PC-P1HVQA服务热线…"里4 个汉字
    /// 占了实际宽度的一半以上，等权估算累积偏差盖过Q/A 交界。加权后基本对准。</summary>
    private static double CharWidthUnits(char ch)
    {
        int cp = ch;
        bool cjk = (cp >= 0x4E00 && cp <= 0x9FFF) || (cp >= 0x3400 && cp <= 0x4DBF)
                || (cp >= 0x3000 && cp <= 0x303F) || (cp >= 0xFF00 && cp <= 0xFF60);
        return cjk ? 2.0 : 1.0;
    }

    /// <summary>【2026-10-09 字符级差异定位】把整行 OCR 框收窄到**差异字符本身**（仅多出/缺失的那几个字）。
    /// <para>仅在规则②「短溢出判红」路径调用（照片该内容多打了字）。两级实现：</para>
    /// <list type="number">
    /// <item><b>L2（优先，真实像素）</b>：host.InkRuns 非空时按墨色段夹取，双路径（2026-10-10 重修）：
    ///   ① 段数==非空格字符数（1:1 分段）→ 直接按字符下标取段，零估算（实测 1564 精确命中 A）；
    ///   ② 其余 → key 末端锚定：按字符宽度单位比例估算 key 末端在墨色跨度内的位置，取覆盖
    ///   该位置的段、差异段取其后段（实测 1522：30 段≠26 字符，锚定后一段正是 A）。
    ///   原单一公式「宽度比例×段数」把宽度分数当段数分数，段宽不均时系统性偏移一段
    ///   （记录 1564 实证：红框偏到 Q 上、漏掉 A）。
    /// <item><b>L1（回退，估算）</b>：无 InkRuns 时按字符宽度加权比例映射回 host.Norm。
    ///   <b>精度声明</b>：CJK 记 2 单位、ASCII 记 1 单位是**近似**——实测汉字真实宽 ≈1.5 个 ASCII 单位，
    ///   累计误差可达 ±1 字符。仅在无像素依据时使用。</item>
    /// </list>
    /// <para>两级都不可用（非正宽/退化整行/超半屏）时返回 null → 调用方保留整行框（宁宽勿缺，不丢标示）。</para>
    /// </summary>
    private static double[]? NarrowToCharDiff(PhotoText host, string key, int at,
                                             bool startsAtBoundary, Dictionary<string, bool> blockKeysAny,
                                             string? selfText)
    {
        if (host.Norm is not { Length: 4 } n) return null;
        string hostKey = host.Key;
        if (hostKey.Length == 0 || at < 0) return null;

        // 定位差异字符区间：溢出的那一段（key 之后或之前）
        // 用 el.Text 的 LooseKey 排除自身作为截断点（避免把本元素后续字符误当截断点）
        var overflow = AdjacentOverflow(hostKey, key, at, startsAtBoundary, blockKeysAny, selfText);
        if (overflow.Length == 0) return null;

        int diffStart, diffEnd;   // 差异字符在 hostKey 中的下标区间 [diffStart, diffEnd)
        if (startsAtBoundary)
        {
            diffStart = key.Length;                       // key 之后紧邻
            diffEnd = diffStart + overflow.Length;
        }
        else
        {
            diffEnd = at;                                  // key 之前紧邻
            diffStart = Math.Max(0, diffEnd - overflow.Length);
        }
        if (diffStart < 0 || diffEnd > hostKey.Length || diffEnd <= diffStart) return null;

        // 目标红框区间 = **仅差异字符本身**。
        // 【2026-10-09 用户明确】「只框不一样的那个字符」——框住整段 PC-P1HVQA 会把吻合部分一起标红。
        //   绿框是整行框（可整行保留），红框只标差异字符，两者叠加即可清晰表达。
        // ⚠ diffStart/diffEnd 是 **LooseKey 下标**（已去标点/空格），而 L2 需要 **原文字符下标**，
        //   两者需换算（如 "PC-P1HVQA 服务热线…" 里 LooseKey 会去掉 '-' 与空格，索引会前移）。
        if (!LooseRangeToTextRange(host.Text, hostKey, diffStart, diffEnd, out int tStart, out int tEnd))
            return null;
        int segStart = tStart;
        int segEnd = tEnd;

        // L2（优先，真实像素）：用 observe 侧列投影出的墨色段边界夹取。
        //   【2026-10-10 记录 1564 重修】原单一公式「宽度比例 × 段数」把宽度分数当段数分数，
        //   段宽不均（CJK=2 高估分母）时系统性偏移一段：1564 实证 25 段=25 字符严格 1:1，
        //   红框偏到 Q（run[7]）上、漏掉真正的 A（run[8]）。现改双路径：
        //   ① 段数==非空格字符数（1:1 分段）→ 直接按字符下标取段（零估算）；
        //   ② 其余 → key 末端锚定（估算 key 末端位置落于哪段，差异段取其后段）。
        var runs = host.InkRuns;
        if (runs is { Count: >= 2 } && NarrowByInkRuns(runs, host.Text, segStart, segEnd, n, startsAtBoundary) is { } byRuns)
        {
            if (IsSaneNarrow(byRuns, n)) return byRuns;
        }

        // L1 回退：按字符宽度加权比例映射回 OCR 行框（仅在无墨色段时使用）
        double total = 0;
        var units = new double[hostKey.Length];
        for (int i = 0; i < hostKey.Length; i++) { units[i] = CharWidthUnits(hostKey[i]); total += units[i]; }
        if (total <= 0) return null;

        double acc = 0, f0 = 0, f1 = 0;
        bool got0 = false, got1 = false;
        for (int i = 0; i < hostKey.Length; i++)
        {
            // L1 走LooseKey 下标（此处 segStart/segEnd 已是原文字符下标，故换回diff区间）
            if (i == diffStart) { f0 = acc / total; got0 = true; }
            acc += units[i];
            if (i + 1 == diffEnd) { f1 = acc / total; got1 = true; break; }
        }
        if (!got0 || !got1) return null;

        double x = n[0] + f0 * n[2];
        double w = (f1 - f0) * n[2];
        if (!IsSaneNarrow(new[] { x, n[1], w, n[3] }, n)) return null;
        return new[] { x, n[1], w, n[3] };
    }

    /// <summary>【2026-10-10 双路径重写】按墨色段夹取差异字符的真实像素区间。
    /// <para>路径①（1:1 分段直取）：段数 == 非空格字符数时，墨色段与字符一一对应
    /// （空格不占墨无段；'-' 等可打印字符均有段），差异段下标 = 其前非空格字符数，零估算。
    /// 实测 1564：25 段=25 字符，A=run[8] 精确命中（原公式偏到 run[7]=Q）。</para>
    /// <para>路径②（key 末端锚定）：非 1:1 分段时，差异字符紧跟 key 墨色之后/之前。
    /// 用宽度单位比例（CJK=2、ASCII=1、空格=0，仅作估算）把 key 末端（差异在 key 后）
    /// 或 key 起点（差异在 key 前）的位置落在**墨色跨度**（首段起~末段止，勿用含边距的
    /// 行框）上，取覆盖该位置的段 k：差异在 key 后 → 差异段 = k+1 .. k+溢出字符数；
    /// 差异在 key 前 → 对称取前段。实测 1522（30 段≠26 字符）：key 末端估算 933px 落于
    /// Q 段 [900,975)，其后一段正是 A [978,1048)。</para>
    /// <para>已知边界：① 差异字符与 key 末字符粘成同一段时无法拆分（框偏宽，宁宽勿缺）；
    /// ② 「一粘一裂」巧合使段数碰巧等于字符数时路径①可能偏 ±1 段（概率低，回归覆盖）。
    /// 失败返回 null → 调用方回退 L1 宽度加权估算。</para>
    /// </summary>
    private static double[]? NarrowByInkRuns(List<double[]> runs, string hostText,
                                            int charStart, int charEnd, double[] hostNorm,
                                            bool diffAfterKey)
    {
        int nSeg = runs.Count;
        if (nSeg < 2) return null;
        int diffLen = charEnd - charStart;
        if (diffLen <= 0) return null;

        // ── 路径①：1:1 分段直取（2026-10-10 记录 1564 根因修复）──
        // 原单一公式「preA/total × nSeg + SegBias」把宽度分数当段数分数：本行「服务热线」
        // 按 CJK=2 计 8/29=27.6% 单位，实际墨宽占比仅约 20%，分母被高估 → 位置系统性左移
        // 一段，红框框在 Q（run[7]=[725,809)）上、漏掉真正的 A（run[8]=[813,892)）。
        int nonSpaceTotal = 0;
        foreach (var ch in hostText) if (!char.IsWhiteSpace(ch)) nonSpaceTotal++;
        if (nSeg == nonSpaceTotal)
        {
            int lo = -1, hi = -1, seen = 0;
            for (int i = 0; i < hostText.Length; i++)
            {
                if (char.IsWhiteSpace(hostText[i])) continue;
                if (i >= charStart && lo < 0) lo = seen;
                if (i < charEnd) hi = seen;
                if (i >= charEnd && lo >= 0) break;
                seen++;
            }
            if (lo >= 0 && hi >= lo)
            {
                lo = System.Math.Max(0, lo);
                hi = System.Math.Min(nSeg - 1, hi);
                double x0 = runs[lo][0], x1 = runs[hi][1];
                if (x1 > x0) return new[] { x0, hostNorm[1], x1 - x0, hostNorm[3] };
            }
            return null;   // 1:1 下标异常（本不应发生）→ 不走估算，交调用方回退 L1
        }

        // ── 路径②：key 末端锚定（非 1:1 分段）──
        double total = 0;
        for (int i = 0; i < hostText.Length; i++)
            if (!char.IsWhiteSpace(hostText[i])) total += CharWidthUnits(hostText[i]);
        if (total <= 0) return null;

        double preA = 0, preB = 0;
        for (int i = 0; i < charStart && i < hostText.Length; i++)
            if (!char.IsWhiteSpace(hostText[i])) preA += CharWidthUnits(hostText[i]);
        for (int i = 0; i < charEnd && i < hostText.Length; i++)
            if (!char.IsWhiteSpace(hostText[i])) preB += CharWidthUnits(hostText[i]);

        double inkStart = runs[0][0], inkEnd = runs[nSeg - 1][1];
        double span = inkEnd - inkStart;
        if (span <= 0) return null;

        // key 末端（差异在 key 后）/ key 起点（差异在 key 前）的估算位置 → 覆盖它的段 k
        double frac = diffAfterKey ? preA / total : preB / total;
        double targetX = inkStart + frac * span;
        int k = -1;
        for (int i = 0; i < nSeg; i++)
        {
            if (targetX < runs[i][1]) { k = i; break; }
        }
        if (k < 0) return null;          // 估算超出墨色跨度

        // 差异段数 = 差异区间内的**非空格**字符数（空格不占墨无段）。⚠ LooseRangeToTextRange
        // 的右端取「下一个保留字符下标」，会跨过被丢弃的空格/标点 → charEnd-charStart 虚增
        // （1522 实证：区间 [A,␣] 长 2，按 2 取段多包一段 → 框到「服」的首笔）。
        int diffInk = 0;
        for (int i = charStart; i < charEnd && i < hostText.Length; i++)
            if (!char.IsWhiteSpace(hostText[i])) diffInk++;
        if (diffInk <= 0) return null;

        int lo2, hi2;
        if (diffAfterKey) { lo2 = k + 1; hi2 = k + diffInk; }
        else              { lo2 = k - diffInk; hi2 = k - 1; }
        lo2 = System.Math.Max(0, lo2);
        hi2 = System.Math.Min(nSeg - 1, hi2);
        if (hi2 < lo2) return null;

        double a0 = runs[lo2][0], a1 = runs[hi2][1];
        if (a1 <= a0) return null;
        return new[] { a0, hostNorm[1], a1 - a0, hostNorm[3] };
    }

    /// <summary>【2026-10-09】把 <see cref="TextNormalizer.LooseKey"/> 归一化后的字符下标区间
    /// [looseStart, looseEnd) 换算回**原文字符**下标区间 [textStart, textEnd)。
    /// <para>因LooseKey 会丢弃标点与空格，两套下标不一致（如 "PC-P1HVQA 服务热线…"：
    /// LooseKey="PCP1HVQA服务热线…" 索引整体前移）。换算按「保留字符的累计个数」对齐，
    /// 末尾夹到最后一个保留字符之后，保证覆盖差异字符本身。</para></summary>
    private static bool LooseRangeToTextRange(string text, string looseKey, int looseStart, int looseEnd,
                                              out int textStart, out int textEnd)
    {
        textStart = textEnd = -1;
        if (looseStart < 0 || looseEnd > looseKey.Length || looseEnd <= looseStart) return false;

        // 1) 逐字符建立 LooseKey 保留字符 → 原文字符下标的映射
        var map = new List<int>(looseKey.Length);
        for (int i = 0; i < text.Length && map.Count < looseKey.Length; i++)
        {
            if (IsLooseKept(text[i])) map.Add(i);
        }
        if (map.Count < looseKey.Length) return false;      // 与 looseKey 不一致（异常），放弃

        textStart = map[looseStart];
        // 右端：取区间末字符的下一个保留字符下标（没有则取原文字符末）
        int lastKept = map[looseEnd - 1];
        int nextKept = (looseEnd < map.Count) ? map[looseEnd] : text.Length;
        // 跨过中间被丢弃的标点/空格
        textEnd = nextKept > lastKept ? nextKept : lastKept + 1;
        if (textEnd > text.Length) textEnd = text.Length;
        return textEnd > textStart;
    }

    /// <summary>与 <see cref="TextNormalizer.LooseKey"/> 的保留规则保持一致：ASCII 字母数字 + CJK。</summary>
    private static bool IsLooseKept(char ch)
    {
        if (char.IsAsciiLetterOrDigit(ch)) return true;
        int cp = ch;
        return (cp >= 0x4E00 && cp <= 0x9FFF) || (cp >= 0x3400 && cp <= 0x4DBF);
    }

    /// <summary>窄框合理性守护：非正宽 / 退化到整行 / 超半屏 → 判不可用（宁宽勿缺，保留整行框）。</summary>
    private static bool IsSaneNarrow(double[]? box, double[] hostNorm)
    {
        if (box is not { Length: 4 } b) return false;
        double w = b[2], h = b[3];
        if (w <= 0.0005 || h <= 0 || h > 0.5) return false;
        if (w > 0.5) return false;                       // 超半屏
        if (w >= hostNorm[2] - 1e-9) return false;       // 退化为整行
        if (b[0] < -1e-9 || b[0] + w > 1 + 1e-9) return false;   // 越界
        return true;
    }

    /// <summary>【2026-10-09 型号多字母修正】取「紧邻 key 外侧的连续溢出段」，**遇到块内其它元素起点即停**。
    /// <para>用于区分「本元素多打了字」（真差异→红）与「邻项粘连/整行粘连」（→绿）：
    /// 例 host="PCP1HVQA服务热线4008601111NNFC"、key="PCP1HVQ" →溢出="A"（1 字符 → 判红）；
    /// 而 key="服务热线"（触尾）时溢出="PCP1HVQA"——整段都是块内另一元素内容 → 不判红。</para>
    /// </summary>
    private static string AdjacentOverflow(string hostKey, string key, int at, bool startsAtBoundary,
                                           Dictionary<string, bool> blockKeysAny, string? selfText)
    {
        var selfKey = TextNormalizer.LooseKey(selfText);
        // 块内其它元素（排除本元素自身）作为「截断点」
        var stops = blockKeysAny.Keys
            .Where(k => k.Length > 0 && !string.Equals(k, selfKey, StringComparison.Ordinal))
            .ToList();

        if (startsAtBoundary)
        {
            // key 顶到 token 开头 → 溢出在右侧：向右扫描，遇到任一其它元素起点即停
            int i = key.Length;
            int end = i;
            while (end < hostKey.Length)
            {
                if (stops.Any(s => end + s.Length <= hostKey.Length
                                   && string.CompareOrdinal(hostKey, end, s, 0, s.Length) == 0))
                    break;
                end++;
            }
            return hostKey.Substring(i, end - i);
        }
        else
        {
            // key 顶到 token 结尾 → 溢出在左侧：向左扫描，遇到任一其它元素**终点**即停
            int end = at;                 // 溢出的左边界
            int i = at - 1;
            while (i >= 0)
            {
                bool isStop = stops.Any(s => i - s.Length + 1 >= 0
                                   && string.CompareOrdinal(hostKey, i - s.Length + 1, s, 0, s.Length) == 0);
                if (isStop) { end = i + 1; break; }
                i--;
            }
            return hostKey.Substring(end, at - end);
        }
    }

    /// <summary>【2026-10-09 A方案·图标相邻文本】与 <see cref="Hit"/> 同口径判绿，但置位
    /// <see cref="ElementVerdict.IconPrefixConsumed"/>，供 Match 把相邻 c 类图标翻绿（图标 OCR 并入相邻文本→已存在）。</summary>
    private static ElementVerdict HitIconPrefixed(ElementVerdict ev, PhotoText p, bool lowConf, bool blockLowConf,
                                                  double? ocrConf, IReadOnlyList<PhotoCode> codes, string reason)
    {
        ev.PhotoText = p.Text;
        ev.PhotoNorm = TrimCodeOverlap(p.Norm, codes);   // 照片侧直接检出框（L2，含图标并入区域）
        ev.MappingLevel = "L2";
        ev.Color = Green;
        ev.Hit = true;
        ev.IconPrefixConsumed = true;
        ev.Reason = lowConf
            ? (blockLowConf
                ? $"块级低置信命中（仍判绿）：{reason}"
                : $"元素 OCR 低置信命中（conf={ocrConf:0.00}，仍判绿）：{reason}")
            : reason;
        return ev;
    }

    private static double[]? ToDouble(double?[]? a)
    {
        if (a is null || a.Length < 4) return null;
        return new[] { a[0] ?? 0, a[1] ?? 0, a[2] ?? 0, a[3] ?? 0 };
    }

    private static int Levenshtein(string a, string b)
    {
        if (a.Length == 0) return b.Length;
        if (b.Length == 0) return a.Length;
        var prev = new int[b.Length + 1];
        var cur = new int[b.Length + 1];
        for (int j = 0; j <= b.Length; j++) prev[j] = j;
        for (int i = 1; i <= a.Length; i++)
        {
            cur[0] = i;
            for (int j = 1; j <= b.Length; j++)
            {
                int cost = a[i - 1] == b[j - 1] ? 0 : 1;
                cur[j] = Math.Min(Math.Min(cur[j - 1] + 1, prev[j] + 1), prev[j - 1] + cost);
            }
            (prev, cur) = (cur, prev);
        }
        return prev[b.Length];
    }

    /// <summary>【2026-10-09 A方案·图标相邻文本】计算块内「文本元素 ↔ 相邻 icon 元素」映射（文本元素下标 → icon 元素下标）。
    /// 仅当文本与 icon 在图纸侧竖直重叠且水平相邻（图标在左/右边界、间距小、框不重合）时认定相邻。
    /// 此判定是规则 2.5「照片 OCR 将图标并入相邻文本」的精度护栏——无相邻 icon 的文本一律不触发前缀剥离，对其它图纸零泛化风险。</summary>
    private static Dictionary<int, int> ComputeIconAdjacency(V2Store.LogicalBlockView b)
    {
        var map = new Dictionary<int, int>();
        var icons = new List<(int idx, double[] n)>();
        for (int i = 0; i < b.Elements.Count; i++)
        {
            var e = b.Elements[i];
            if (e.Kind == "icon" && ToDouble(e.Norm) is { Length: 4 } n) icons.Add((i, n));
        }
        if (icons.Count == 0) return map;
        for (int i = 0; i < b.Elements.Count; i++)
        {
            var e = b.Elements[i];
            if (e.Kind == "icon") continue;
            if (!e.Participate) continue;                     // 仅参与文本（a/b/e）与 icon 相邻才有意义
            if (ToDouble(e.Norm) is not { Length: 4 } tn) continue;
            foreach (var (iidx, inn) in icons)
            {
                if (BoxesHorizontallyAdjacent(inn, tn))
                {
                    map[i] = iidx;
                    break;
                }
            }
        }
        return map;
    }

    /// <summary>两框是否「竖直重叠 + 水平相邻（左/右边界、间距小、非重合）」——图标相邻文本的几何护栏。</summary>
    private static bool BoxesHorizontallyAdjacent(double[] a, double[] b)
    {
        double ay0 = a[1], ay1 = a[1] + a[3], by0 = b[1], by1 = b[1] + b[3];
        double oy = Math.Max(0, Math.Min(ay1, by1) - Math.Max(ay0, by0));
        double oh = oy / Math.Max(1e-9, Math.Min(ay1 - ay0, by1 - by0));
        if (oh < 0.4) return false;                          // 竖直不重叠 → 非相邻
        double ax0 = a[0], ax1 = a[0] + a[2], bx0 = b[0], bx1 = b[0] + b[2];
        double gap = bx0 >= ax1 ? bx0 - ax1 : (ax0 >= bx1 ? ax0 - bx1 : 0);
        if (gap > 0.05) return false;                       // 水平间距过大 → 非相邻
        double ox = Math.Max(0, Math.Min(ax1, bx1) - Math.Max(ax0, bx0));
        if (ox > Math.Min(a[2], b[2]) * 0.8) return false;  // 框几乎重合 → 非相邻（应是同一元素）
        return true;
    }

    // ================= 坐标映射加强 + 多出降噪（2026-09-30） =================

    /// <summary>单字母标识（A/B 等端子、按键丝印）。元素侧因 MinTextLen=2 判灰跳过，
    /// 但照片 OCR 常把它们读成连串（如 AB），extra 变体比对需要它们兜底（2026-09-30 记录 1004）。</summary>
    private static bool IsSingleLetter(string? text)
    {
        if (string.IsNullOrWhiteSpace(text)) return false;
        var t = text.Trim();
        return t.Length == 1 && char.IsLetter(t[0]);
    }
    /// <summary>疑似变量数据（机身编号/序列号/条码数字串）：每台机器不同，不参与打标比对。
    /// 判据：无汉字 + 长度 ≥5 + 数字字符占比 ≥50%。
    /// 反例不判灰：字母主导的型号串（QHSGK / QHR45）→ 仍走「多标黄」，型号不符不会被掩盖。</summary>
    private static bool IsSerialLike(string? text)
    {
        if (string.IsNullOrWhiteSpace(text)) return false;
        var s = text.Trim();
        if (s.Length < 5) return false;
        foreach (var ch in s)
            if (ch >= '\u4e00' && ch <= '\u9fff') return false;   // 含汉字 → 真实文本
        int digits = 0;
        foreach (var ch in s)
            if (char.IsDigit(ch)) digits++;
        return (double)digits / s.Length >= 0.5;
    }

    /// <summary>二维仿射（块内相对坐标 → 照片归一化坐标）。</summary>
    private sealed class Affine2
    {
        public double A0, A1, A2, B0, B1, B2;   // x=A0+A1*u+A2*v ; y=B0+B1*u+B2*v
        public double[] Apply(double[] p) => new[] { A0 + A1 * p[0] + A2 * p[1], B0 + B1 * p[0] + B2 * p[1] };
        public double ScaleX => Math.Sqrt(A1 * A1 + B1 * B1);
        public double ScaleY => Math.Sqrt(A2 * A2 + B2 * B2);
    }

    /// <summary>中位数（不修改入参；偶数个取中间两数均值）。空集返回 0。</summary>
    private static double Median(double[] xs)
    {
        if (xs.Length == 0) return 0.0;
        var a = (double[])xs.Clone();
        Array.Sort(a);
        int n = a.Length;
        return n % 2 == 1 ? a[n / 2] : (a[n / 2 - 1] + a[n / 2]) / 2.0;
    }

    /// <summary>最小二乘拟合仿射（基 [1,u,v]；≥3 点）。奇异/点数不足返回 null。</summary>
    private static Affine2? FitAffine(List<(double[] src, double[] dst)> pts)
    {
        if (pts.Count < 3) return null;
        // 正规方程：M^T M c = M^T y（3×3）
        var ata = new double[3, 3];
        var atx = new double[3];
        var aty = new double[3];
        foreach (var (s, d) in pts)
        {
            var b = new[] { 1.0, s[0], s[1] };
            for (int r = 0; r < 3; r++)
            {
                for (int c = 0; c < 3; c++) ata[r, c] += b[r] * b[c];
                atx[r] += b[r] * d[0];
                aty[r] += b[r] * d[1];
            }
        }
        var cx = Solve3(ata, atx);
        var cy = Solve3(ata, aty);
        if (cx is null || cy is null) return null;
        return new Affine2 { A0 = cx[0], A1 = cx[1], A2 = cx[2], B0 = cy[0], B1 = cy[1], B2 = cy[2] };
    }

    /// <summary>3×3 线性方程组求解（高斯消元，带主元）。奇异返回 null。</summary>
    private static double[]? Solve3(double[,] a, double[] b)
    {
        var m = new double[3, 4];
        for (int r = 0; r < 3; r++)
        {
            for (int c = 0; c < 3; c++) m[r, c] = a[r, c];
            m[r, 3] = b[r];
        }
        for (int k = 0; k < 3; k++)
        {
            int piv = k;
            for (int r = k + 1; r < 3; r++)
                if (Math.Abs(m[r, k]) > Math.Abs(m[piv, k])) piv = r;
            if (Math.Abs(m[piv, k]) < 1e-12) return null;
            if (piv != k)
                for (int c = 0; c < 4; c++) (m[k, c], m[piv, c]) = (m[piv, c], m[k, c]);
            for (int r = 0; r < 3; r++)
            {
                if (r == k) continue;
                double f = m[r, k] / m[k, k];
                for (int c = k; c < 4; c++) m[r, c] -= f * m[k, c];
            }
        }
        return new[] { m[0, 3] / m[0, 0], m[1, 3] / m[1, 1], m[2, 3] / m[2, 2] };
    }

    /// <summary>【P4+ 坐标映射加强】为缺标（红且无照片坐标）元素计算照片侧落点。
    /// 锚点 = 已命中元素的「块内相对位置 → 照片框中心」；≥3 对拟合仿射（L2），
    /// 2 对走并集粗配（L1），&lt;2 或无残差可信度则维持 L3 不画框（宁缺勿错）。
    /// <para>不改变任何四色结论，只补 PhotoNorm 落点。</para></summary>
    private static void MapMissingElements(BlockVerdict bv)
    {
        if (bv.BlockNorm is not { Length: 4 } bn || bn[2] <= 0 || bn[3] <= 0) return;

        // 收集锚点：块内相对中心 ↔ 照片归一化中心
        var pts = new List<(double[] src, double[] dst)>();
        foreach (var ev in bv.Elements)
        {
            if (ev.Norm is not { Length: 4 } n) continue;
            if (ev.PhotoNorm is not { Length: 4 } pn) continue;
            pts.Add((new[] { (n[0] + n[2] / 2.0 - bn[0]) / bn[2], (n[1] + n[3] / 2.0 - bn[1]) / bn[3] },
                     new[] { pn[0] + pn[2] / 2.0, pn[1] + pn[3] / 2.0 }));
        }
        if (pts.Count < 2) return;

        // 【2026-10-05 锚点退化守护】整行粘连场景多个元素命中同一 host 框 →
        // 全部锚点照片侧中心几乎重合（跨度 <2%）→ 无缩放/平移信息，映射不可信
        //（1076 实证：APP下载 红框被映射到照片中部无关位置）→ 放弃落点维持 L3。
        double dxSpan = pts.Max(p => p.dst[0]) - pts.Min(p => p.dst[0]);
        double dySpan = pts.Max(p => p.dst[1]) - pts.Min(p => p.dst[1]);
        if (dxSpan < 0.02 && dySpan < 0.02) return;

        Affine2? aff = FitAffine(pts);
        string level = "L2";
        if (aff is null)
        {
            // L1：并集粗配（平移 + 各向缩放，无旋转）
            double su0 = pts.Min(p => p.src[0]), su1 = pts.Max(p => p.src[0]);
            double sv0 = pts.Min(p => p.src[1]), sv1 = pts.Max(p => p.src[1]);
            double du0 = pts.Min(p => p.dst[0]), du1 = pts.Max(p => p.dst[0]);
            double dv0 = pts.Min(p => p.dst[1]), dv1 = pts.Max(p => p.dst[1]);
            double sw = su1 - su0, sh = sv1 - sv0, dw = du1 - du0, dh = dv1 - dv0;
            if (sw <= 1e-6 || sh <= 1e-6) return;
            double sx = dw / sw, sy = dh / sh;
            aff = new Affine2 { A1 = sx, A0 = du0 - su0 * sx, B2 = sy, B0 = dv0 - sv0 * sy };
            level = "L1";
        }
        else
        {
            // 残差校验：锚点自身映射误差过大 → 稳健剔残差后重拟合（≥4 对时），
            // 仍超阈值才放弃落点（宁缺勿错）。2026-10-01：单个坏锚点（如照片 OCR 把 QR
            // 图案并入文本行的偏移框）会带偏仿射 → 红框偏移/只盖一半的根因之一。
            //
            // 【2026-10-13 升级为 RANSAC 稳健拟合】原实现只做「剔一个最差锚点」的单次
            //   非稳健尝试，实测对记录 1758 只把落点误差改善 16~20px；而同一批锚点用
            //   「中位数 + 2×MAD 迭代剔残差」可把误差从 91/111px 降到 52/64px（降 43%）。
            //   根因是坏锚点往往不止一个（照片 OCR 整行粘连会把多个元素中心一起带偏），
            //   单次只剔一个、且「剔后残差仍 >10% 就整体放弃」，反而多数情况直接放弃落点。
            //   单应矩阵（DLT）方向已实测否决：9 锚点同平面块内投影退化，误差发散到
            //   2000+px（比现状差 20 倍），详见 .workbuddy/memory/2026-10-13.md。
            //   RANSAC 参数（按锚点坐标已归一化到 [0,1]，故残差同样是归一化欧氏距离）：
            //     - MAD 倍数 2.0：正态下 ±2σ 覆盖 ~95%，既能剔掉离群锚点又不误伤正常锚点；
            //     - 最多迭代 8 轮 / 至少保留 MinRobustPts=3 个锚点（仿射 6 参数，
            //       少于 3 点无法求解，继续剔只会让模型更不可信 → 此时停止并接受当前拟合）；
            //     - 仅当「剔后残差严格变小」才接受本次剔除，避免越剔越差。
            const double MadK = 2.0;
            const int MaxRounds = 8;
            const int MinRobustPts = 3;

            double MeanErr(Affine2 f, List<(double[] src, double[] dst)> ps)
            {
                double e = 0;
                foreach (var (s, d) in ps)
                {
                    var q = f.Apply(s);
                    e += Math.Sqrt((q[0] - d[0]) * (q[0] - d[0]) + (q[1] - d[1]) * (q[1] - d[1]));
                }
                return e / Math.Max(ps.Count, 1);
            }

            var work = new List<(double[] src, double[] dst)>(pts);
            for (int round = 0; round < MaxRounds && work.Count >= MinRobustPts + 1; round++)
            {
                // 每个锚点在当前模型下的残差
                var errs = new double[work.Count];
                for (int i = 0; i < work.Count; i++)
                {
                    var q = aff.Apply(work[i].src);
                    errs[i] = Math.Sqrt((q[0] - work[i].dst[0]) * (q[0] - work[i].dst[0])
                                       + (q[1] - work[i].dst[1]) * (q[1] - work[i].dst[1]));
                }
                var med = Median(errs);
                var mad = Median(errs.Select(e => Math.Abs(e - med)).ToArray());
                // MAD=0 表示残差高度集中（如全部完美重合），此时没有离群点可剔
                if (mad <= 1e-9) break;
                double cut = med + MadK * mad;

                var inliers = new List<(double[] src, double[] dst)>();
                var outliers = new List<(double[] src, double[] dst)>();
                for (int i = 0; i < work.Count; i++)
                    (errs[i] <= cut ? inliers : outliers).Add(work[i]);
                if (outliers.Count == 0) break;                       // 无离群点 → 收敛
                if (inliers.Count < MinRobustPts) break;              // 剔完不足 3 点 → 停

                var affIn = FitAffine(inliers);
                if (affIn is null) break;
                double eIn = MeanErr(affIn, inliers);
                double eOld = MeanErr(aff, work);
                // 只接受让整体拟合变好的剔除（inliers 均值误差必须低于原模型误差）
                if (eIn >= eOld) break;

                aff = affIn;
                work = inliers;
            }

            double err = MeanErr(aff, work);
            if (err > 0.10) return;   // 归一化残差 >10% → 放弃落点（宁缺勿错）
        }

        foreach (var ev in bv.Elements)
        {
            if (ev.PhotoNorm is { Length: 4 }) continue;   // 已有落点（直接检出）
            if (ev.Color != Red) continue;                  // 只给缺标红元素补落点
            if (ev.Norm is not { Length: 4 } n) continue;
            var rel = new[] { (n[0] + n[2] / 2.0 - bn[0]) / bn[2], (n[1] + n[3] / 2.0 - bn[1]) / bn[3] };
            var c = aff.Apply(rel);
            double w = aff.ScaleX * (n[2] / bn[2]);
            double h = aff.ScaleY * (n[3] / bn[3]);
            // 【2026-10-05 退化守护】锚点近乎共线时最小二乘/并集粗配缩放爆炸
            //（实测 1073：w≈23.16 → Math.Clamp(min=0, max=1-w=-22.16) 抛
            //  "'0' cannot be greater than '-22.16'" → blockMatch 整体失败）。
            //  映射框明显不合理（非正数/超半屏）→ 放弃落点维持 L3（宁缺勿错）。
            if (double.IsNaN(w) || double.IsNaN(h) || w <= 0 || h <= 0 || w > 0.5 || h > 0.5) return;
            // 最小可视尺寸：太小的框看不清，给一个下限
            w = Math.Max(w, 0.02); h = Math.Max(h, 0.015);
            double x = Math.Clamp(c[0] - w / 2.0, 0.0, Math.Max(0.0, 1.0 - w));
            double y = Math.Clamp(c[1] - h / 2.0, 0.0, Math.Max(0.0, 1.0 - h));
            ev.PhotoNorm = new[] { x, y, w, h };
            ev.MappingLevel = level == "L2" ? "L2" : "L1";
            ev.Reason += level == "L2" ? "（落点：块内命中锚点仿射映射）" : "（落点：命中框并集粗配 L1）";
        }
    }
}
