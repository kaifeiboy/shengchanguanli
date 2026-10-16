using System.Diagnostics;
using System.Text;
using System.Text.Json;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.Logging;
using Platform.Infrastructure;
using Platform.Modules.DrawingsV2.Decision;

namespace Platform.Modules.DrawingsV2.Runtime;

/// <summary>
/// v2 的 Python 桥接层：C# 只负责「起进程、拿 JSON、排空噪声」，不做任何图像/语义处理。
///
/// <para>【复用的平台设施】<see cref="IPythonProcessFactory"/>（P8 已下沉到平台层）。
/// 合规说明：该设施不含任何 OCR/图纸业务语义，只提供「构造与宿主环境隔离的干净 Python 进程」，
/// 是真正的平台能力；v2 依赖它即「模块依赖平台」，不构成模块间横向耦合。</para>
///
/// <para>【★★ 噪声防御：不能假设噪声走哪个流】
/// M1 曾记录「Ink 批注噪声走 fd 2（stderr）」，并据此要求 C# 排空 stderr。
/// M3 真实端点验证时**推翻了这条记录**：实测 `02-PC-P1HJQ` 在 `--json-only` 下
///   stdout 开头 = `cannot set rect: code=4: Ink annotations have no Rect property`（108256 B）
///   stderr      = 0 字节
/// 也就是说 MuPDF 的 C 层输出在本环境落在 **fd 1**，且排在 JSON **之前**，
/// 直接 `json.loads(stdout)` 会报 `'c' is an invalid start of a value`。
///
/// 结论：**stdout 与 stderr 都要异步排空**（哪个流被写、写多少都不确定，
/// 不排空就会在管道缓冲区写满时死锁）；并且**不能假定 stdout 是纯 JSON**，
/// 必须从 stdout 中切出 JSON 片段（首个 `{` 到最后一个 `}`）。
/// 这两条一起做，才对「噪声走哪个流」这一不确定事实具备免疫力。</para>
/// </summary>
public sealed class V2Python
{
    private readonly IPythonProcessFactory _factory;
    private readonly int _timeoutMs;
    private readonly int _photoTimeoutMs;
    private readonly int _fallbackTimeoutMs;
    // 逻辑图块提取（P2）：含「每块局部 OCR + 判空块 2x2 象限补扫」，远慢于纯矢量解析。
    // 实测八图单张约 20~60s（取决于块数与是否触发补扫），上限取 600s 留足余量。
    private readonly int _blocksTimeoutMs;
    private readonly ILogger<V2Python> _logger;

    public string ScriptPath { get; }
    public string ObserveScriptPath { get; }
    /// <summary>逻辑图块提取脚本（Scripts/vpdf/logical_blocks.py，产出 logical-blocks/1）。</summary>
    public string LogicalBlocksScriptPath { get; }
    public string PythonExe => _factory.PythonExe;

    public V2Python(IPythonProcessFactory factory, IConfiguration config, ILogger<V2Python> logger)
    {
        _factory = factory;
        _logger = logger;

        _timeoutMs = int.TryParse(config["DrawingsV2:ParseTimeoutMs"], out var t) && t > 0 ? t : 30_000;
        // 感知（OCR+码检测）远慢于矢量解析：M4 实测单张 2~25s，取 120s 上限
        _photoTimeoutMs = int.TryParse(config["DrawingsV2:PhotoTimeoutMs"], out var p) && p > 0 ? p : 120_000;
        // 视觉兜底（局部渲染 + OCR）远慢于矢量解析：2026-09-22 实测单页 33~36s
        // （其中 OCR 24 次调用占 28.3s，渲染仅 1.1s），故上限取 180s 而非 30s。
        _fallbackTimeoutMs = int.TryParse(config["DrawingsV2:FallbackTimeoutMs"], out var f) && f > 0 ? f : 180_000;

        _blocksTimeoutMs = int.TryParse(config["DrawingsV2:BlocksTimeoutMs"], out var b) && b > 0 ? b : 600_000;

        ScriptPath = _factory.LocateScript(
            "vpdf_run.py",
            Path.Combine("Modules", "DrawingsV2", "Scripts"),
            Path.Combine("Modules", "DrawingsV2", "Scripts", "vpdf"));

        ObserveScriptPath = _factory.LocateScript(
            "observe_run.py",
            Path.Combine("Modules", "DrawingsV2", "Scripts"),
            Path.Combine("Modules", "DrawingsV2", "Scripts", "observe"));

        LogicalBlocksScriptPath = _factory.LocateScript(
            "logical_blocks.py",
            Path.Combine("Modules", "DrawingsV2", "Scripts"),
            Path.Combine("Modules", "DrawingsV2", "Scripts", "vpdf"));

        MarkedScriptPath = _factory.LocateScript(
            "render_marked.py",
            Path.Combine("Modules", "DrawingsV2", "Scripts"),
            Path.Combine("Modules", "DrawingsV2", "Scripts"));
    }

    /// <summary>已标示照片渲染脚本（V2 匹配记录缩略图/原图）。</summary>
    public string MarkedScriptPath { get; }

    /// <summary>
    /// 解析一份 PDF，返回 vpdf/1 文档对象。
    /// </summary>
    /// <param name="rawJsonOutPath">
    /// 非空时把感知层原始 JSON 落盘到此路径，供后续视觉兜底复用。
    /// 实测重复 parse 一份 17208 条路径的图纸要 3.0s，复用可省掉这笔纯浪费。
    /// </param>
    public async Task<VpdfDocument> ParseAsync(string pdfPath, CancellationToken ct = default,
        string? rawJsonOutPath = null)
    {
        if (string.IsNullOrWhiteSpace(pdfPath)) throw new V2Exception("pdfPath 为空");
        if (!File.Exists(pdfPath)) throw new V2Exception($"PDF 不存在：{pdfPath}");

        // 保留图形对象供诊断、人工复核和后续结构分割使用；当前不会把未经验证的
        // CAD 路径直接当作产品外轮廓，避免二维码说明框被误当成视图范围。
        var json = await RunAsync(new[] { "parse", pdfPath, "--with-graphics", "--json-only" }, ct);

        // 落盘失败只告警不阻断 —— 兜底拿不到复用文件时会自动重新解析，功能不受影响
        if (!string.IsNullOrWhiteSpace(rawJsonOutPath))
        {
            try { File.WriteAllText(rawJsonOutPath, json); }
            catch (Exception e)
            {
                _logger.LogWarning(e, "vpdf 原始 JSON 落盘失败（视觉兜底将自行重解析）：{Path}", rawJsonOutPath);
            }
        }

        try
        {
            return VectorPdfParser.Parse(json);
        }
        catch (V2Exception)
        {
            throw;
        }
        catch (Exception e)
        {
            throw new V2Exception($"vpdf 输出不是合法契约 JSON：{e.Message}");
        }
    }

    /// <summary>感知层自检（归一化数学断言），用于健康检查端点。</summary>
    public async Task<string> SelfCheckAsync(CancellationToken ct = default)
        => await RunAsync(new[] { "selfcheck" }, ct);

    /// <summary>
    /// 区域触发式局部视觉兜底（方案 §1.8 / §1.9），返回 vpdf-fallback/1 JSON 文本。
    ///
    /// <para>只 OCR「疑似转曲」的小区域：与文字层 span 有交叠的候选簇在感知层就已丢弃，
    /// 因此结构上不可能把文字层已有的内容识别两遍（2026-09-22 实测同位重复 0 条）。
    /// 本层只产出感知结果，「哪些算打标对象」由 <see cref="MarkBuilder"/> 判定。</para>
    /// </summary>
    /// <param name="vpdfJsonPath">已解析的 vpdf/1 JSON 路径（复用解析结果省一次 parse）；可为空。</param>
    public async Task<string> FallbackAsync(string pdfPath, string? vpdfJsonPath,
        int pageIndex = 0, CancellationToken ct = default)
    {
        if (string.IsNullOrWhiteSpace(pdfPath)) throw new V2Exception("pdfPath 为空");
        if (!File.Exists(pdfPath)) throw new V2Exception($"PDF 不存在：{pdfPath}");

        var args = new List<string> { "fallback", pdfPath, "--page", pageIndex.ToString(), "--json-only" };
        if (!string.IsNullOrWhiteSpace(vpdfJsonPath) && File.Exists(vpdfJsonPath))
        {
            args.Add("--vpdf-json");
            args.Add(vpdfJsonPath);
        }
        return await RunAsync(args.ToArray(), ct, null, _fallbackTimeoutMs, "vpdf 视觉兜底");
    }

    /// <summary>照片全图盲感知，返回 observe/1 JSON 文本。</summary>
    public async Task<string> ObserveAsync(string photoPath, CancellationToken ct = default)
    {
        if (string.IsNullOrWhiteSpace(photoPath)) throw new V2Exception("photoPath 为空");
        if (!File.Exists(photoPath)) throw new V2Exception($"照片不存在：{photoPath}");
        return await RunAsync(new[] { "observe", photoPath, "--json-only" }, ct,
            ObserveScriptPath, _photoTimeoutMs, "observe 感知");
    }

    /// <summary>按预期位置定点感知，返回 observe-verify/1 JSON 文本。</summary>
    public async Task<string> VerifyAsync(string photoPath, string regionsJsonPath, CancellationToken ct = default)
    {
        if (string.IsNullOrWhiteSpace(photoPath)) throw new V2Exception("photoPath 为空");
        if (!File.Exists(photoPath)) throw new V2Exception($"照片不存在：{photoPath}");
        if (string.IsNullOrWhiteSpace(regionsJsonPath) || !File.Exists(regionsJsonPath))
            throw new V2Exception($"区域清单不存在：{regionsJsonPath}");
        return await RunAsync(new[] { "verify", photoPath, "--regions", regionsJsonPath, "--json-only" }, ct,
            ObserveScriptPath, _photoTimeoutMs, "observe 定点验证");
    }

    /// <summary>
    /// 缺标红二次局部重 OCR（m2.7-reocr-miss）：对若干已映射落点的照片区域做高倍放大 + 降噪重 OCR，
    /// 返回每个区域的 OCR 文本列表（text/conf）。区域以 norm_bbox 列表（[x,y,w,h] ∈ [0,1]）传入。
    ///
    /// <para>调用方（V2Service）据此判断落点区域是否真的存在声明文本，
    /// 命中则把「缺标红」翻绿，纠正整图盲 OCR 漏检导致的 1721 类误红。</para>
    /// </summary>
    public async Task<IReadOnlyList<IReadOnlyList<ReOcrText>>> ReOcrAsync(
        string photoPath, IReadOnlyList<double[]> regions, CancellationToken ct = default)
    {
        if (string.IsNullOrWhiteSpace(photoPath)) throw new V2Exception("photoPath 为空");
        if (!File.Exists(photoPath)) throw new V2Exception($"照片不存在：{photoPath}");
        if (regions is null || regions.Count == 0) return Array.Empty<IReadOnlyList<ReOcrText>>();

        // 区域清单落临时文件（避免命令行长度/转义问题），复用 RunAsync 噪声防御。
        var regPath = Path.Combine(Path.GetTempPath(), $"v2_reocr_{Guid.NewGuid():N}.json");
        var payload = regions.Select(r => new[] { r[0], r[1], r[2], r[3] }).ToArray();
        File.WriteAllText(regPath, JsonSerializer.Serialize(payload));
        try
        {
            var json = await RunAsync(new[] { "reocr", photoPath, "--regions", regPath, "--json-only" }, ct,
                ObserveScriptPath, _photoTimeoutMs, "observe 二次重OCR");
            using var doc = JsonDocument.Parse(json);
            var result = new List<IReadOnlyList<ReOcrText>>();
            if (doc.RootElement.TryGetProperty("regions", out var arr) && arr.ValueKind == JsonValueKind.Array)
            {
                foreach (var item in arr.EnumerateArray())
                {
                    var texts = new List<ReOcrText>();
                    if (item.TryGetProperty("texts", out var ts) && ts.ValueKind == JsonValueKind.Array)
                    {
                        foreach (var t in ts.EnumerateArray())
                        {
                            var text = t.TryGetProperty("text", out var te) && te.ValueKind == JsonValueKind.String
                                ? te.GetString()! : "";
                            var conf = t.TryGetProperty("conf", out var cf) && cf.ValueKind == JsonValueKind.Number
                                ? cf.GetDouble() : 0.0;
                            // 【P2a 2026-10-13】带回检出框与方向角（原实现丢弃 norm_bbox）：
                            //   仿射映射输出轴对齐矩形，对旋转 90° 的竖排文字会失真
                            //   （实测 AC-N 照片真值竖长 170x290 而落点框横长 241x100），
                            //   命中时用本框替换 → 位置精确 ~2px 且形状正确。
                            double[]? nb = null;
                            if (t.TryGetProperty("norm_bbox", out var nbe) && nbe.ValueKind == JsonValueKind.Array
                                && nbe.GetArrayLength() >= 4)
                            {
                                nb = new double[4];
                                for (int i = 0; i < 4; i++)
                                    nb[i] = nbe[i].ValueKind == JsonValueKind.Number ? nbe[i].GetDouble() : 0.0;
                            }
                            var angle = t.TryGetProperty("angle", out var an) && an.ValueKind == JsonValueKind.Number
                                ? an.GetDouble() : 0.0;
                            texts.Add(new ReOcrText { Text = text, Conf = conf, Norm = nb, Angle = angle });
                        }
                    }
                    result.Add(texts);
                }
            }
            return result;
        }
        finally
        {
            try { File.Delete(regPath); } catch { }
        }
    }

    /// <summary>
    /// 逻辑图块提取（P2 · 方案 §4），返回 <c>logical-blocks/1</c> JSON 文本。
    ///
    /// <para>几何层复用 v8.4 部位分离（轮廓骨架 8-连通 + 空白走廊切分），语义层做
    /// 元素 5 分类 + 块级局部 OCR + 判空（§2.2）。PDF 只读，不产生任何物理切图。</para>
    ///
    /// <paramref name="ocrOn"/> 关闭时只走文本层（<c>--no-ocr</c>）：判空会退化为
    /// 「仅文本层判空」，可能误杀转曲部位，仅供调试/快速预览使用。
    ///
    /// <paramref name="overridePath"/> 非空且文件存在时传 <c>--override</c>：
    /// 人工块框标定（66/72 密排图纸），Python 侧跳过 v8.4 部位分离直接用人工 bbox。
    /// 文件缺失时静默忽略（回退自动分块），不阻断提取。
    /// </summary>
    public async Task<string> LogicalBlocksAsync(string pdfPath, bool ocrOn = true,
        CancellationToken ct = default, string? overridePath = null)
    {
        if (string.IsNullOrWhiteSpace(pdfPath)) throw new V2Exception("pdfPath 为空");
        if (!File.Exists(pdfPath)) throw new V2Exception($"PDF 不存在：{pdfPath}");

        // --json-only 必须传：否则脚本会把人类可读摘要一并打到 stdout，
        // 而 ExtractJson 取「首个 { 到最后 }」会把摘要包进 JSON 区间导致解析失败。
        var args = new List<string> { "--pdf", pdfPath, "--json-only" };
        if (!ocrOn) args.Add("--no-ocr");
        if (!string.IsNullOrWhiteSpace(overridePath) && File.Exists(overridePath))
        {
            args.Add("--override");
            args.Add(overridePath);
        }
        return await RunAsync(args.ToArray(), ct, LogicalBlocksScriptPath,
            _blocksTimeoutMs, "逻辑图块提取");
    }

    /// <summary>
    /// 渲染 PDF 指定页为 PNG 字节（供 H5 可视化图纸回显）。
    /// 调 vpdf_run.py render 子命令，stdout 输出二进制 PNG。
    /// </summary>
    public async Task<byte[]> RenderDrawingPageAsync(string pdfPath, int pageIndex = 0, CancellationToken ct = default)
    {
        if (string.IsNullOrWhiteSpace(pdfPath)) throw new V2Exception("pdfPath 为空");
        if (!File.Exists(pdfPath)) throw new V2Exception($"PDF 不存在：{pdfPath}");

        // 二进制 stdout 不能用 OutputDataReceived（按行读会破坏 PNG），
        // 必须**先**异步读 stdout 再 WaitForExit，否则管道写满死锁
        var psi = _factory.Create(ScriptPath, new[] { "render", pdfPath, "--page", pageIndex.ToString() });
        psi.RedirectStandardOutput = true;
        psi.RedirectStandardError = true;

        using var proc = new Process { StartInfo = psi, EnableRaisingEvents = true };
        if (!proc.Start())
            throw new V2Exception("Python 进程启动失败");

        using var timeoutCts = CancellationTokenSource.CreateLinkedTokenSource(ct);
        timeoutCts.CancelAfter(_timeoutMs);

        // 异步并发读 stdout（PNG 二进制）和 stderr（噪声），避免管道死锁
        var stdoutTask = ReadStreamToEndAsync(proc.StandardOutput.BaseStream, timeoutCts.Token);
        var stderrTask = proc.StandardError.ReadToEndAsync(timeoutCts.Token);

        try
        {
#if NET8_0_OR_GREATER
            await proc.WaitForExitAsync(timeoutCts.Token);
#else
            await Task.Run(() => proc.WaitForExit(), timeoutCts.Token);
#endif
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        {
            TryKill(proc);
            throw new V2Exception($"render 超时（>{_timeoutMs}ms）：{pdfPath}");
        }

        proc.WaitForExit();
        var png = await stdoutTask;
        var stderr = await stderrTask;
        if (proc.ExitCode != 0)
        {
            var msg = stderr.Trim();
            if (msg.Length == 0) msg = $"Python 退出码 {proc.ExitCode}";
            throw new V2Exception("render 失败：" + Trunc(msg, 400));
        }

        return png;
    }

    /// <summary>
    /// 渲染「已标示照片」：把一次比对的四色结论画到原始照片上，输出到 <paramref name="outPath"/>。
    /// 调 render_marked.py，脚本自行写文件（不参与 stdout JSON 解析）。
    /// 规则与 H5 drawPhotoAnnotations 新引擎一致（单一事实源见该脚本头部）。
    /// </summary>
    public async Task RenderMarkedAsync(string photoPath, string responseJsonPath, string outPath,
        int maxSide, CancellationToken ct = default)
    {
        if (string.IsNullOrWhiteSpace(photoPath)) throw new V2Exception("photoPath 为空");
        if (!File.Exists(photoPath)) throw new V2Exception($"照片不存在：{photoPath}");
        if (string.IsNullOrWhiteSpace(responseJsonPath) || !File.Exists(responseJsonPath))
            throw new V2Exception($"响应 JSON 不存在：{responseJsonPath}");

        var outDir = Path.GetDirectoryName(outPath);
        if (!string.IsNullOrWhiteSpace(outDir)) Directory.CreateDirectory(outDir);

        var psi = _factory.Create(MarkedScriptPath,
            new[] { "--photo", photoPath, "--response", responseJsonPath, "--out", outPath,
                    "--max-side", maxSide.ToString() });
        psi.RedirectStandardOutput = true;
        psi.RedirectStandardError = true;

        using var proc = new Process { StartInfo = psi, EnableRaisingEvents = true };
        if (!proc.Start())
            throw new V2Exception("Python 进程启动失败");

        var stdout = new StringBuilder();
        var stderr = new StringBuilder();
        proc.OutputDataReceived += (_, e) => { if (e.Data is not null) lock (stdout) stdout.AppendLine(e.Data); };
        proc.ErrorDataReceived += (_, e) => { if (e.Data is not null) lock (stderr) stderr.AppendLine(e.Data); };
        proc.BeginOutputReadLine();
        proc.BeginErrorReadLine();

        using var timeoutCts = CancellationTokenSource.CreateLinkedTokenSource(ct);
        timeoutCts.CancelAfter(_photoTimeoutMs);

        try
        {
#if NET8_0_OR_GREATER
            await proc.WaitForExitAsync(timeoutCts.Token);
#else
            await Task.Run(() => proc.WaitForExit(), timeoutCts.Token);
#endif
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        {
            TryKill(proc);
            throw new V2Exception($"render_marked 超时（>{_photoTimeoutMs}ms）：{photoPath}");
        }

        proc.WaitForExit();
        var err = stderr.ToString().Trim();
        if (proc.ExitCode != 0)
        {
            var msg = err.Length == 0 ? $"Python 退出码 {proc.ExitCode}" : err;
            throw new V2Exception("render_marked 失败：" + Trunc(msg, 400));
        }
        if (!File.Exists(outPath))
            throw new V2Exception("render_marked 未生成输出文件：" + outPath);
    }

    /// <summary>异步读取流到末尾，返回二进制字节数组（用于 PNG stdout）。</summary>
    private static async Task<byte[]> ReadStreamToEndAsync(System.IO.Stream stream, CancellationToken ct)
    {
        using var ms = new System.IO.MemoryStream();
        var buf = new byte[64 * 1024];
        int read;
        while ((read = await stream.ReadAsync(buf, 0, buf.Length, ct)) > 0)
            ms.Write(buf, 0, read);
        return ms.ToArray();
    }

    /// <summary>
    /// 起 Python 进程并取回 stdout。
    /// stdout / stderr 均异步排空 —— 见类注释中的「Ink 批注噪声」实测依据。
    /// </summary>
    private async Task<string> RunAsync(string[] args, CancellationToken ct,
        string? script = null, int? timeoutMs = null, string op = "vpdf 解析")
    {
        var psi = _factory.Create(script ?? ScriptPath, args);
        var effectiveTimeout = timeoutMs ?? _timeoutMs;

        using var proc = new Process { StartInfo = psi, EnableRaisingEvents = true };
        var stdout = new StringBuilder();
        var stderr = new StringBuilder();

        // 必须**先**挂上异步读取再 Start，否则可能丢失开头输出
        proc.OutputDataReceived += (_, e) => { if (e.Data is not null) lock (stdout) stdout.AppendLine(e.Data); };
        proc.ErrorDataReceived += (_, e) => { if (e.Data is not null) lock (stderr) stderr.AppendLine(e.Data); };

        if (!proc.Start())
            throw new V2Exception("Python 进程启动失败");

        proc.BeginOutputReadLine();
        proc.BeginErrorReadLine();

        using var timeoutCts = CancellationTokenSource.CreateLinkedTokenSource(ct);
        timeoutCts.CancelAfter(effectiveTimeout);

        try
        {
#if NET8_0_OR_GREATER
            await proc.WaitForExitAsync(timeoutCts.Token);
#else
            await Task.Run(() => proc.WaitForExit(), timeoutCts.Token);
#endif
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        {
            TryKill(proc);
            throw new V2Exception($"{op}超时（>{effectiveTimeout}ms）：{string.Join(' ', args)}");
        }

        // WaitForExitAsync 返回后，异步读取可能尚未排空，补一次同步等待
        proc.WaitForExit();

        string err;
        lock (stderr) err = stderr.ToString();

        if (proc.ExitCode != 0)
        {
            var msg = err.Trim();
            if (msg.Length == 0) msg = $"Python 退出码 {proc.ExitCode}";
            throw new V2Exception(op + "失败：" + Trunc(msg, 400));
        }

        // stderr 非空不一定是错误（MuPDF 的 C 层噪声可能落在任一流），只记日志不影响结果
        var noise = err.Trim();
        if (noise.Length > 0)
            _logger.LogDebug("vpdf stderr（已知噪声，不影响结果）：{Noise}", Trunc(noise, 300));

        string raw;
        lock (stdout) raw = stdout.ToString();
        return ExtractJson(raw);
    }

    /// <summary>
    /// 从 stdout 中切出 JSON 片段。
    /// MuPDF 的 C 层噪声可能出现在 JSON **之前**（M3 实测落在 stdout，见类注释），
    /// 因此不能假定 stdout 以 '{' 开头；取首个 '{' 到最后一个 '}' 之间的内容。
    /// </summary>
    private static string ExtractJson(string raw)
    {
        var i = raw.IndexOf('{');
        var j = raw.LastIndexOf('}');
        if (i < 0 || j < i)
            throw new V2Exception("Python 未输出 JSON（stdout 前 200 字：" + Trunc(raw.Trim(), 200) + "）");
        return raw.Substring(i, j - i + 1);
    }

    private static void TryKill(Process p)
    {
        try { if (!p.HasExited) p.Kill(entireProcessTree: true); } catch { }
    }

    private static string Trunc(string s, int n) => s.Length <= n ? s : s[..n] + "…";
}

/// <summary>二次重 OCR 的单条结果（m2.7-reocr-miss）。</summary>
public sealed record ReOcrText
{
    public string Text { get; init; } = "";
    public double Conf { get; init; }

    /// <summary>【P2a】检出框（归一化 [x,y,w,h]，全局照片坐标）。null = Python 未回传。</summary>
    public double[]? Norm { get; init; }

    /// <summary>【P2c】OCR 报告的方向角（度）。⚠ 实测**不可靠**：RapidOCR 四点框点序不保证
    /// 「上边缘」在前，`_angle_of` 读 pts[0]→pts[1] 对竖排文字会返回 ~0（实测 AC-N 真值
    /// 152x273 明显竖长，angle 却是 0.00）→ 保留字段仅作诊断，**不参与竖排判定**。</summary>
    public double Angle { get; init; }

    /// <summary>检出框宽（归一化）；无框时 0。</summary>
    public double W => Norm is { Length: 4 } ? Norm[2] : 0.0;

    /// <summary>检出框高（归一化）；无框时 0。</summary>
    public double H => Norm is { Length: 4 } ? Norm[3] : 0.0;

    /// <summary>【P2c】是否竖排 —— **唯一可用信号：检出框自身的宽高比**（w/h）。
    ///
    /// <para><b>为什么不能用别的（用户纠错，已实测逐条证伪）</b>：
    ///  · OCR <see cref="Angle"/>：RapidOCR 四点框点序不保证「上边缘」在前，
    ///    <c>_angle_of</c> 读 pts[0]→pts[1] 对竖排文字返回 ~0（实测 AC-N 真值
    ///    152x273 明显竖长，angle 却是 0.00）。
    ///  · 图纸侧元素 bbox：记录的是「旋转校正后回算到页面坐标的形状」，
    ///    实测 AC-N 图纸 w/h=1.82（横长）而照片真值 0.59（竖长），完全相反。
    ///  · 图纸侧 <c>source=outline_ocr</c>：是原向横排与旋转转曲**合并后统一打的标签**
    ///    （logical_blocks.py:1080 <c>_ocr_hits=_orig_hits+_rot_hits</c>、L1107 打标），
    ///    落库后无法区分是横排还是旋转。
    ///  · 「文字所在块/轮廓是否竖向」：与「文字本身是否竖排」**并无必然关系**——
    ///    转曲轮廓簇是字形几何（一字一簇时簇近似方形），不含排版方向信息。</para>
    ///
    /// <para><b>实测标定（生产 reocr 链路，30 条真实检出）</b>：
    /// 竖排 AC 标记（AC-L/AC-N）w/h ∈ [0.722, 0.923]；
    /// 横排文本（85 / S485 / 485 / 合并框 "AC-N AC-L"）w/h ∈ [1.679, 2.828]。
    /// 两簇完全分离，取阈值 1.20（远离 1.0，两侧余量分别 0.28 / 0.48）。
    /// 下方 MIN_SIDE 为面积门槛，避免几个像素的噪声框宽高比乱跳。</para></summary>
    public bool IsVertical
    {
        get
        {
            var w = W;
            var h = H;
            if (h <= 1e-9) return false;
            // 面积门槛：归一化框宽高各需 >0.008（约 25px@3072 / 33px@4096），太小不判方向
            if (w < 0.008 && h < 0.008) return false;
            return (w / h) < VERTICAL_ASPECT_MAX;
        }
    }

    /// <summary>竖排判据阈值：检出框 w/h &lt; 此值判为竖排（实测两簇分界在 0.92~1.68 之间，取 1.20）。</summary>
    public const double VERTICAL_ASPECT_MAX = 1.20;
}
