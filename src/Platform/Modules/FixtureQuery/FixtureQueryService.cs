using System.Diagnostics;
using System.Text;
using System.Text.Json;
using Platform.Core;
using Platform.Infrastructure;

namespace Platform.Modules.FixtureQuery;

/// <summary>
/// 夹具查询业务层：查询/编辑走独立 Store；导出与二维码走 fq_export.py / fq_qr.py。
/// 所有一次性 Office/PNG 产物只落 %TEMP%\scg_fixturequery\，读入内存后 finally 删除。
/// _writeLock 串行化所有写类动作（DB 写 + Python 产物生成），避免并发空位分配与进程竞争。
/// </summary>
public sealed class FixtureQueryService
{
    private const string XlsxContentType = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
    private const string FixedQrPath = @"E:\workaaa\shengchanguanli\outputs\夹具查询_二维码.png";
    private static readonly byte[] EncryptedMagic = { 0x00, 0x00, 0x5B, 0x00, 0xE5, 0x8B, 0x87, 0x65 };

    private readonly IConfiguration _config;
    private readonly IPythonProcessFactory _python;
    private readonly FixtureQueryStore _store;
    private readonly NetworkResolver _network;
    private readonly string _tempDir;
    private readonly SemaphoreSlim _writeLock = new(1, 1);

    public FixtureQueryService(IConfiguration config, IPythonProcessFactory python,
        FixtureQueryStore store, NetworkResolver network)
    {
        _config = config;
        _python = python;
        _store = store;
        _network = network;
        _tempDir = Path.Combine(Path.GetTempPath(), "scg_fixturequery");
        try { Directory.CreateDirectory(_tempDir); } catch { }
        SweepTempDir();
    }

    /// <summary>触发 Store 幂等建表（Module.MapEndpoints 调用）。</summary>
    public void Initialize() => _store.Initialize();

    // ---------- 临时目录 / 一次性产物 ----------

    /// <summary>清 2 小时前的残留；只删本模块目录内、且路径前缀校验通过的文件。</summary>
    private void SweepTempDir()
    {
        try
        {
            string prefix = Path.GetFullPath(_tempDir) + Path.DirectorySeparatorChar;
            foreach (var f in Directory.GetFiles(_tempDir))
            {
                try
                {
                    var full = Path.GetFullPath(f);
                    if (!full.StartsWith(prefix, StringComparison.OrdinalIgnoreCase)) continue;
                    if (DateTime.UtcNow - File.GetLastWriteTimeUtc(f) > TimeSpan.FromHours(2))
                        File.Delete(f);
                }
                catch { }
            }
        }
        catch { }
    }

    /// <summary>一次性产物下发：读入内存 → finally 删盘 → byte[] 返回。downloadName 为空则内联显示。</summary>
    private static IResult FileOnce(string path, string contentType, string? downloadName)
    {
        try
        {
            if (!File.Exists(path))
                throw new FixtureQueryException("生成产物失败，请重试", "business", Path.GetFileName(path));
            var bytes = File.ReadAllBytes(path);
            return string.IsNullOrEmpty(downloadName)
                ? Results.File(bytes, contentType)
                : Results.File(bytes, contentType, downloadName);
        }
        finally
        {
            try { if (File.Exists(path)) File.Delete(path); } catch { }
        }
    }

    // ---------- Python ----------

    /// <summary>定位脚本：优先 bin/Modules/FixtureQuery，否则从 cwd/BaseDirectory 向上搜 6 层。</summary>
    private string FindScript(string script)
    {
        var baseDir = AppContext.BaseDirectory;
        var direct = Path.Combine(baseDir, "Modules", "FixtureQuery", script);
        if (File.Exists(direct)) return direct;

        var cwdDirect = Path.Combine(Directory.GetCurrentDirectory(), "Modules", "FixtureQuery", script);
        if (File.Exists(cwdDirect)) return cwdDirect;

        var current = baseDir;
        for (int i = 0; i < 6; i++)
        {
            var parent = Path.GetDirectoryName(current);
            if (string.IsNullOrEmpty(parent) || parent == current) break;
            var p1 = Path.Combine(parent, "Modules", "FixtureQuery", script);
            if (File.Exists(p1)) return p1;
            var p2 = Path.Combine(parent, script);
            if (File.Exists(p2)) return p2;
            current = parent;
        }
        throw new FixtureQueryException($"后台脚本 {script} 未找到，请联系管理员", "script_missing");
    }

    /// <summary>统一 Python 调用：写锁串行、超时 Kill、stdout 截 JSON、success 校验、仅超时/进程异常重试。</summary>
    private string RunPython(string script, string[] args, int timeoutMs = 180_000)
    {
        _writeLock.Wait();
        try
        {
            string scriptPath = FindScript(script);
            string jsonText = "", stderr = "";
            int exitCode = -1;
            bool timedOut = false;

            for (int attempt = 1; attempt <= 3; attempt++)
            {
                bool retry = false;
                jsonText = ""; stderr = ""; timedOut = false;
                try
                {
                    var psi = _python.Create(scriptPath, args);
                    using var p = Process.Start(psi)!;
                    var outTask = p.StandardOutput.ReadToEndAsync();
                    var errTask = p.StandardError.ReadToEndAsync();
                    bool exited = p.WaitForExit(timeoutMs);
                    timedOut = !exited;
                    if (!exited) { try { p.Kill(); } catch { } }
                    Task.WaitAll(outTask, errTask);
                    jsonText = outTask.Result ?? "";
                    stderr = errTask.Result ?? "";
                    try { exitCode = p.HasExited ? p.ExitCode : -1; } catch { exitCode = -1; }
                    retry = timedOut;                 // 仅超时重试
                }
                catch (Exception ex)
                {
                    stderr = ex.Message;
                    retry = true;                     // 进程异常重试
                }
                if (!retry) break;
                if (attempt < 3) Thread.Sleep(800 * attempt);
            }

            if (string.IsNullOrWhiteSpace(jsonText))
                throw new FixtureQueryException(
                    timedOut ? "后台处理超时，请稍后重试。" : "后台处理没有返回结果，请稍后重试。",
                    "python", $"exit={exitCode}; stderr={Trunc(stderr, 400)}");

            int start = jsonText.IndexOf('{');
            int end = jsonText.LastIndexOf('}');
            if (start < 0 || end <= start)
                throw new FixtureQueryException("后台处理返回的数据无法识别，请重试。", "python",
                    $"stdout={Trunc(jsonText, 400)}");

            string segment = jsonText.Substring(start, end - start + 1);
            using var doc = JsonDocument.Parse(segment);
            var root = doc.RootElement;
            bool ok = root.TryGetProperty("success", out var sEl) && sEl.ValueKind == JsonValueKind.True;
            if (!ok)
            {
                string? err = root.TryGetProperty("error", out var eEl) ? eEl.GetString() : null;
                string? det = root.TryGetProperty("detail", out var dEl) ? dEl.GetString() : null;
                throw new FixtureQueryException(
                    string.IsNullOrWhiteSpace(err) ? "后台处理失败，请重试。" : err!,
                    "business", det ?? "");
            }
            return segment;
        }
        finally
        {
            _writeLock.Release();
        }
    }

    private static string Trunc(string s, int n) =>
        string.IsNullOrEmpty(s) ? "(empty)" : (s.Length <= n ? s : s[..n]);

    // ---------- URL ----------

    /// <summary>固定二维码地址（QrBaseUrl + 深链接）；配置缺省回退实时 LAN 基址。</summary>
    internal string FixedUrl
    {
        get
        {
            var b = (_config["FixtureQuery:QrBaseUrl"] ?? "").TrimEnd('/');
            if (string.IsNullOrWhiteSpace(b)) b = $"http://{_network.GetLanIp()}:5000";
            return b + "/?mod=fixturequery&page=list";
        }
    }

    /// <summary>实时 LAN 地址（与 /api/network/info.internalBaseUrl 同算法，一律 http 5000）。</summary>
    internal string LiveUrl => $"http://{_network.GetLanIp()}:5000/?mod=fixturequery&page=list";

    public object QrInfo() => new { fixedUrl = FixedUrl, liveUrl = LiveUrl };

    // ---------- 概览 / 查询 ----------

    public object Meta()
    {
        var m = (FixtureQueryMeta)_store.Meta();
        return new
        {
            ok = true,
            db = Path.GetFileName(_store.DbPath),
            schemaVersion = m.SchemaVersion,
            total = m.Total,
            sheets = m.Sheets,
            sections = m.Sections,
            typeDist = new { @int = m.IntCount, str = m.StrCount, zeroLeading = m.ZeroLeading },
            importedAt = m.ImportedAt,
            qr = new { fixedUrl = FixedUrl, liveUrl = LiveUrl }
        };
    }

    public object Query(string? kw, string? seq, string? model, string match, string? sheet, int? section,
                        int? group, string sort, string order, int page, int size)
    {
        page = page < 1 ? 1 : page;
        size = Math.Clamp(size, 1, 500);
        var (total, items) = _store.Query(kw, seq, model, match, sheet, section, group, sort, order, page, size);
        return new { ok = true, total, page, size, items };
    }

    // ---------- 写（无密码门禁：按用户要求取消编辑密码管理） ----------

    /// <summary>写操作审计用的来源标记（原为密码令牌 ID，现固定为 h5）。</summary>
    private const string Via = "h5";

    public object Add(AddRequest body)
    {
        _writeLock.Wait();
        try
        {
            // ---- 新增录入的重复序号判断（本轮唯一新增的业务判断）----
            // 以序号为唯一依据；原有新增流程（找空槽位 INSERT）在无重复时保持原样。
            string seq = body.Seq ?? "";
            var dup = _store.FindBySeq(seq);
            if (dup != null)
            {
                if (string.IsNullOrWhiteSpace(dup.Model))
                {
                    // 同序号记录内容为空：直接把本次录入写进「这条」记录，不新建、不提示
                    var filled = _store.Update(dup.Uid, dup.Rev, seq, body.Model ?? "", Via);
                    return new { ok = true, record = filled, filled = true };
                }
                // 同序号记录已有内容：绝不写库，只回传原记录快照，等用户明确确认替换
                return new { ok = true, needConfirm = true, existing = dup };
            }
            var rec = _store.Add(body.Sheet ?? "", body.Section ?? 0, seq,
                                 body.Model ?? "", Via);   // 序号类型由服务端按序号文本自动推导
            return new { ok = true, record = rec };
        }
        finally { _writeLock.Release(); }
    }

    public object Update(UpdateRequest body)
    {
        _writeLock.Wait();
        try
        {
            var rec = _store.Update(body.Uid ?? "", body.Rev ?? 0, body.Seq ?? "",
                                    body.Model ?? "", Via);   // 序号类型由服务端按序号文本自动推导
            return new { ok = true, record = rec };
        }
        finally { _writeLock.Release(); }
    }

    public object Delete(DeleteRequest body)
    {
        _writeLock.Wait();
        try
        {
            _store.Delete(body.Uid ?? "", body.Rev ?? 0, Via);
            return new { ok = true, deleted = true, uid = body.Uid };
        }
        finally { _writeLock.Release(); }
    }

    // ---------- 导出 / 二维码 ----------

    /// <summary>
    /// 全量导出：库内模板（BLOB）→ %TEMP% 一次性副本 → fq_export.py 版式回填 → 内存下发 → 立即删档。
    /// 完全不读取源台账文件：源表常被办公软件独占或被系统强制加密，库内模板才是稳定来源。
    /// </summary>
    public IResult Export()
    {
        var template = _store.ExportTemplate();
        if (template == null)
            throw new FixtureQueryException(
                "导出模板尚未初始化，请先执行一次数据导入或版式清单补录", "template_missing");
        if (template.Length >= EncryptedMagic.Length &&
            template.AsSpan(0, EncryptedMagic.Length).SequenceEqual(EncryptedMagic))
            throw new FixtureQueryException(
                "库内导出模板已损坏或被加密，请重新执行一次版式清单补录", "template_encrypted");

        string tplPath = Path.Combine(_tempDir, $"tpl_{Guid.NewGuid():N}.xlsx");
        string jsonPath = Path.Combine(_tempDir, $"data_{Guid.NewGuid():N}.json");
        string outPath = Path.Combine(_tempDir, $"fq_export_{Guid.NewGuid():N}.xlsx");
        try
        {
            File.WriteAllBytes(tplPath, template);
            var payload = new { records = _store.ExportAll() };
            File.WriteAllText(jsonPath, JsonSerializer.Serialize(payload), new UTF8Encoding(false));
            RunPython("fq_export.py", new[]
            {
                "--source", tplPath, "--data", jsonPath, "--out", outPath, "--verify", "1"
            });
            return FileOnce(outPath, XlsxContentType, $"夹具台账_{DateTime.Now:yyyyMMdd_HHmmss}.xlsx");
        }
        finally
        {
            foreach (var p in new[] { tplPath, jsonPath, outPath })
            {
                try { if (File.Exists(p)) File.Delete(p); } catch { }
            }
        }
    }

    /// <summary>二维码：mode=fixed|live；download=true 带下载名，否则内联显示。临时 PNG 下发即删。</summary>
    public IResult Qr(string mode, bool download)
    {
        string url = string.Equals(mode, "live", StringComparison.OrdinalIgnoreCase) ? LiveUrl : FixedUrl;
        string png = Path.Combine(_tempDir, $"qr_{Guid.NewGuid():N}.png");
        try
        {
            RunPython("fq_qr.py", new[]
            {
                "--text", url, "--out", png, "--box", "14", "--border", "4"
            });
            return FileOnce(png, "image/png", download ? "夹具查询_二维码.png" : null);
        }
        finally
        {
            try { if (File.Exists(png)) File.Delete(png); } catch { }
        }
    }

    /// <summary>固定交付物（长期保存，绝不用 FileOnce 删除）。</summary>
    public IResult QrPrint()
    {
        if (!File.Exists(FixedQrPath))
            throw new FixtureQueryException("二维码图片尚未生成，请先生成二维码", "qr_missing");
        var bytes = File.ReadAllBytes(FixedQrPath);
        return Results.File(bytes, "image/png", "夹具查询_二维码.png");
    }
}
