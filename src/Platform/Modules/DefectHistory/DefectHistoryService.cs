using System.Diagnostics;
using System.Text.Json;
using Platform.Infrastructure;

namespace Platform.Modules.DefectHistory;

/// <summary>
/// 不良履历服务（v2 底层重构）：单工作簿单 Sheet 数据源 {root}/不良履历汇总.xlsx。
/// 通过 Python 子进程（defect_history.py）读写；使用平台级 IPythonProcessFactory
/// 构造干净最小环境（UTF-8）。不再借用 Drawings 的 OcrService —— 那会造成跨业务模块
/// 依赖，在 Drawings 模块被替换时导致本模块 DI 解析失败、平台启动崩溃。
/// 写操作（add/batch/delete/analysis_auto）经静态 _writeLock 串行化。
/// 数据源根目录可用配置 DefectHistory:Root 覆盖（默认 E:\生产不良履历）。
/// </summary>
public class DefectHistoryService : IDefectHistoryReader
{
    private static readonly SemaphoreSlim _writeLock = new(1, 1);
    private const string BOOK_FILE = "不良履历汇总.xlsx";
    private const string SHEET_NAME = "不良履历";
    private const string DB_FILE = "defecthistory.db";

    private readonly IPythonProcessFactory _python;
    private readonly string _script;
    private readonly string _root;
    private readonly string _dbRoot;      // 独立库目录（DefectHistory:DbRoot）；空 = 沿用 {root}/_db 旧布局
    private readonly string _backupRoot;  // 统一备份根目录（DefectHistory:BackupRoot）；空 = 沿用 {DbRoot}/backups
    private readonly string _backupMode;  // 备份策略（DefectHistory:BackupMode）：delta=变更驱动增量 | full=旧全量 zip
    private readonly string _uploadDir;
    private readonly string _exportDir;
    private readonly string _tempDir;     // 一次性产物的落点（系统临时目录，下发后立即删除）

    public DefectHistoryService(IPythonProcessFactory python, IConfiguration config)
    {
        _python = python;
        _script = FindScript("defect_history.py");
        _root = config["DefectHistory:Root"] ?? @"E:\生产不良履历";
        _dbRoot = (config["DefectHistory:DbRoot"] ?? "").Trim();
        if (_dbRoot.Length > 0)
        {
            try { Directory.CreateDirectory(_dbRoot); } catch { }
        }
        // 2026-11-02：所有备份产物集中到一个固定目录（全库 zip + 删除事件单元），
        // 不再散落在库目录下、也不每次新建目录。留空则回退 {DbRoot}/backups（向后兼容）。
        _backupRoot = (config["DefectHistory:BackupRoot"] ?? "").Trim();
        if (_backupRoot.Length > 0)
        {
            try { Directory.CreateDirectory(_backupRoot); } catch { }
        }
        // 2026-11-02：备份策略开关。delta = 变更驱动增量（base + delta + 删除锚点，可回到 10 天）；
        // full = 旧的全库 zip（14 份上限）。默认 delta；出问题改回 full 即回滚（旧代码路径原样保留）。
        var bm = (config["DefectHistory:BackupMode"] ?? "delta").Trim();
        _backupMode = (bm.Length > 0 ? bm : "delta").ToLowerInvariant();
        var dbPath = config["Database:Path"] ?? Path.Combine(AppContext.BaseDirectory, "app.db");
        var dataDir = Path.GetDirectoryName(dbPath) ?? AppContext.BaseDirectory;
        _uploadDir = Path.Combine(dataDir, "defecthistory");
        _exportDir = Path.Combine(_uploadDir, "export");
        // 2026-10-31：导出/模板/报告一律先落系统临时目录，读完立即删除（见 FileOnce）。
        // 不能落在业务目录或 data 目录：公司加密策略会把任何写盘的 Office/PDF 加密成
        // 00005b00e58b8765，留存即死档（实测 export 目录 157 个产物中 151 个已不可读）。
        _tempDir = Path.Combine(Path.GetTempPath(), "scg_defecthistory");
        try { Directory.CreateDirectory(_uploadDir); } catch { }
        try { Directory.CreateDirectory(_exportDir); } catch { }
        try { Directory.CreateDirectory(_tempDir); } catch { }
        SweepTempDir();
    }

    /// <summary>清理临时目录里的历史残留（进程异常退出时可能留下），只清本模块自己生成的目录。</summary>
    private void SweepTempDir()
    {
        try
        {
            foreach (var f in Directory.GetFiles(_tempDir))
            {
                try
                {
                    if (DateTime.UtcNow - File.GetLastWriteTimeUtc(f) > TimeSpan.FromHours(2))
                        File.Delete(f);
                }
                catch { }
            }
        }
        catch { }
    }

    /// <summary>一次性产物下发：读入内存 → 立即删除磁盘文件 → 以 byte[] 返回。
    /// 这样无论客户端是否下载完成、服务是否重启，都不在磁盘上留下任何 Office/PDF 档案。</summary>
    private IResult FileOnce(string path, string contentType, string downloadName)
    {
        try
        {
            if (!File.Exists(path))
                return Results.BadRequest(new { error = "生成失败：" + Path.GetFileName(path) });
            var bytes = File.ReadAllBytes(path);
            return Results.File(bytes, contentType, downloadName);
        }
        finally
        {
            try { if (File.Exists(path)) File.Delete(path); } catch { }
        }
    }

    /// <summary>数据库文件路径（独立库目录优先，回退旧布局 {root}/_db）。</summary>
    private string DbFilePath => _dbRoot.Length > 0
        ? Path.Combine(_dbRoot, DB_FILE)
        : Path.Combine(_root, "_db", DB_FILE);

    /// <summary>是否处于数据库存储模式（读 {DbRoot}/mode.txt；不存在=沿用 xlsx，行为与改造前一致）。</summary>
    private bool DbMode
    {
        get
        {
            try
            {
                var p = _dbRoot.Length > 0
                    ? Path.Combine(_dbRoot, "mode.txt")
                    : Path.Combine(_root, "_db", "mode.txt");
                if (!File.Exists(p)) return false;
                var v = File.ReadAllText(p).Trim().ToLowerInvariant();
                return v == "sqlite" || v == "db";
            }
            catch { return false; }
        }
    }

    private static string FindScript(string filename)
    {
        var baseDir = AppContext.BaseDirectory;
        var candidates = new[]
        {
            Path.Combine(Directory.GetCurrentDirectory(), "Modules", "DefectHistory"),
            Path.Combine(Directory.GetCurrentDirectory(), "Modules", "Drawings"),
            Directory.GetCurrentDirectory(),
            baseDir
        };
        foreach (var dir in candidates)
        {
            var p = Path.Combine(dir, filename);
            if (File.Exists(p)) return p;
        }
        var current = baseDir;
        for (int i = 0; i < 6; i++)
        {
            var parent = Path.GetDirectoryName(current);
            if (string.IsNullOrEmpty(parent) || parent == current) break;
            var p = Path.Combine(parent, filename);
            if (File.Exists(p)) return p;
            var p2 = Path.Combine(parent, "Modules", "DefectHistory", filename);
            if (File.Exists(p2)) return p2;
            current = parent;
        }
        throw new FileNotFoundException($"defect_history.py 未找到（从 {baseDir} 向上搜索 6 层）");
    }

    /// <summary>统一 Python 调用：写操作加锁；最多 3 次重试；返回 stdout 的 JSON 文本（成功）或抛 DefectHistoryException。</summary>
    private string RunPython(string[] args, bool isWrite)
    {
        // 独立库目录一次性透传：Python 侧据此切 flat 布局（库文件直接在 DbRoot 下）。
        // 插在命令名之后（而非末尾），避免裸开关（如 --full）把紧随其后的开关当成自己的取值。
        if (_dbRoot.Length > 0 || _backupRoot.Length > 0)
        {
            var merged = new List<string>(args.Length + 4);
            merged.Add(args[0]);
            if (_dbRoot.Length > 0)
            {
                merged.Add("--db-root");
                merged.Add(_dbRoot);
            }
            if (_backupRoot.Length > 0)
            {
                merged.Add("--backup_root");
                merged.Add(_backupRoot);
            }
            for (int i = 1; i < args.Length; i++) merged.Add(args[i]);
            args = merged.ToArray();
        }
        if (isWrite) _writeLock.Wait();
        try
        {
            string jsonText = "", stderr = "";
            int exitCode = -1;
            bool timedOut = false;
            for (int attempt = 1; attempt <= 3; attempt++)
            {
                var psi = _python.Create(_script, args);
                using (var p = Process.Start(psi)!)
                {
                    var outTask = p.StandardOutput.ReadToEndAsync();
                    var errTask = p.StandardError.ReadToEndAsync();
                    var exited = p.WaitForExit(180_000);
                    timedOut = !exited;
                    if (!exited) { try { p.Kill(); } catch { } }
                    Task.WaitAll(outTask, errTask);
                    jsonText = outTask.Result ?? "";
                    stderr = errTask.Result ?? "";
                    exitCode = p.ExitCode;
                }
                if (!string.IsNullOrWhiteSpace(jsonText) && exitCode == 0) break;
                if (attempt < 3) Thread.Sleep(800 * attempt);
            }

            // 用户看到的必须是中文结论；退出码/英文 stderr 只进 Detail（响应体 detail 字段），
            // 避免把 Python 堆栈原文弹到 H5 上（2026-11-05）。
            if (string.IsNullOrWhiteSpace(jsonText))
                throw new DefectHistoryException(
                    timedOut ? "后台处理超时（超过 3 分钟），已中止。请缩小范围后重试。"
                             : "后台处理没有返回结果，请稍后重试；若反复出现请联系管理员。",
                    $"exit={exitCode}; stderr={Trunc(stderr, 400)}");

            int startIdx = jsonText.IndexOf('{');
            int endIdx = jsonText.LastIndexOf('}');
            if (startIdx < 0 || endIdx < 0 || endIdx <= startIdx)
                throw new DefectHistoryException(
                    "后台处理返回的数据无法识别，请重试；若反复出现请联系管理员。",
                    $"stdout={Trunc(jsonText, 400)}");

            var segment = jsonText.Substring(startIdx, endIdx - startIdx + 1);
            using var doc = JsonDocument.Parse(segment);
            var root = doc.RootElement;
            if (!root.TryGetProperty("success", out var sEl) || !sEl.GetBoolean())
            {
                var err = root.TryGetProperty("error", out var eEl) ? eEl.GetString() : null;
                var det = root.TryGetProperty("detail", out var dEl) ? dEl.GetString() : null;
                if (string.IsNullOrWhiteSpace(err))
                    throw new DefectHistoryException("后台处理失败，但未返回具体原因，请重试。", det);
                throw new DefectHistoryException(err, det);
            }
            return segment;
        }
        finally
        {
            if (isWrite) _writeLock.Release();
        }
    }

    private static string Trunc(string s, int n) =>
        string.IsNullOrEmpty(s) ? "(empty)" : (s.Length <= n ? s : s[..n]);

    private static string GetStr(JsonElement el, string name)
    {
        if (!el.TryGetProperty(name, out var v)) return "";
        if (v.ValueKind == JsonValueKind.String) return v.GetString() ?? "";
        if (v.ValueKind == JsonValueKind.Number) return v.GetRawText();
        if (v.ValueKind == JsonValueKind.True) return "true";
        if (v.ValueKind == JsonValueKind.False) return "false";
        return "";
    }

    private static int GetInt(JsonElement el, string name)
    {
        if (el.TryGetProperty(name, out var v) && v.ValueKind == JsonValueKind.Number && v.TryGetInt32(out var i)) return i;
        return 0;
    }

    private static bool GetBool(JsonElement el, string name)
    {
        if (el.TryGetProperty(name, out var v) && v.ValueKind == JsonValueKind.True) return true;
        return false;
    }

    private static JsonElement? Prop(JsonElement root, string name) =>
        root.TryGetProperty(name, out var v) ? v : (JsonElement?)null;

    private static void AddOpt(List<string> args, string name, string? value)
    {
        if (!string.IsNullOrWhiteSpace(value)) args.AddRange(new[] { "--" + name, value.Trim() });
    }

    private static void ValidateRequired(string? value, string label)
    {
        if (string.IsNullOrWhiteSpace(value)) throw new DefectHistoryException($"缺少{label}");
    }

    // ---------- 业务方法 ----------

    /// <summary>GET /meta：数据源概览 + 月份清单（基于第一列日期统计）。进程内缓存（按 book mtime），手机端下拉高频请求秒回。</summary>
    private static readonly object MetaLock = new();
    private static long _metaBookMtime = 0;
    private static string _metaJson = "";

    public object Meta()
    {
        var book = Path.Combine(_root, BOOK_FILE);
        long mt = 0;
        try { if (File.Exists(book)) mt = File.GetLastWriteTimeUtc(book).Ticks; } catch { }
        // DB 存储模式下源 xlsx 只读不再变化，必须把数据库（含 WAL）的变更一并纳入缓存键，
        // 否则 meta（月份/下拉选项/总条数）会永久停留在切换前那一刻。
        try
        {
            var dbFile = DbFilePath;
            if (File.Exists(dbFile)) mt = Math.Max(mt, File.GetLastWriteTimeUtc(dbFile).Ticks);
            var walFile = dbFile + "-wal";
            if (File.Exists(walFile)) mt = Math.Max(mt, File.GetLastWriteTimeUtc(walFile).Ticks);
        }
        catch { }
        if (mt != _metaBookMtime || string.IsNullOrEmpty(_metaJson))
        {
            var json = RunPython(new[] { "meta", "--root", _root }, isWrite: false);
            lock (MetaLock)
            {
                if (mt != _metaBookMtime || string.IsNullOrEmpty(_metaJson))
                {
                    _metaBookMtime = mt;
                    _metaJson = json;
                }
            }
        }
        using var doc = JsonDocument.Parse(_metaJson);
        var root = doc.RootElement;
        var months = new List<object>();
        if (Prop(root, "months") is { } arr && arr.ValueKind == JsonValueKind.Array)
        {
            foreach (var m in arr.EnumerateArray())
                months.Add(new { month = GetStr(m, "month"), count = GetInt(m, "count") });
        }
        var lines = new List<string>();
        if (Prop(root, "lines") is { } larr && larr.ValueKind == JsonValueKind.Array)
        {
            foreach (var x in larr.EnumerateArray()) lines.Add(x.GetString() ?? "");
        }
        var stages = new List<string>();
        if (Prop(root, "stages") is { } sarr && sarr.ValueKind == JsonValueKind.Array)
        {
            foreach (var x in sarr.EnumerateArray()) stages.Add(x.GetString() ?? "");
        }
        var handles = new List<string>();
        if (Prop(root, "handles") is { } harr && harr.ValueKind == JsonValueKind.Array)
        {
            foreach (var x in harr.EnumerateArray()) handles.Add(x.GetString() ?? "");
        }
        return new
        {
            file = GetStr(root, "file"),
            sheet = GetStr(root, "sheet"),
            totalRows = GetInt(root, "totalRows"),
            minDate = GetStr(root, "minDate"),
            maxDate = GetStr(root, "maxDate"),
            months,
            lines,
            stages,
            handles
        };
    }

    /// <summary>GET /query：按型号模糊查询（可限定月份），返回平铺行列表（基于第一列日期）。</summary>
    public object Query(string model = "", string? month = null)
    {
        var (rows, version, total, file) = QueryInternal(model, month);
        return new { ok = true, file, total, version, rows };
    }

    /// <summary>查询内核：返回 (行列表, 版本号, 总条数, 数据源名)，供 /query 与只读 v1 复用。</summary>
    private (List<object> rows, string version, int total, string file) QueryInternal(string? model, string? month)
    {
        var args = new List<string> { "query", "--root", _root };
        if (!string.IsNullOrWhiteSpace(model)) args.AddRange(new[] { "--model", model.Trim() });
        if (!string.IsNullOrWhiteSpace(month)) args.AddRange(new[] { "--month", month.Trim() });
        var json = RunPython(args.ToArray(), isWrite: false);
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        var rows = new List<object>();
        if (Prop(root, "rows") is { } ra && ra.ValueKind == JsonValueKind.Array)
        {
            foreach (var r in ra.EnumerateArray())
            {
                rows.Add(new
                {
                    row = GetInt(r, "row"),
                    rowKey = GetStr(r, "rowKey"),
                    date = GetStr(r, "date"),
                    line = GetStr(r, "line"),
                    model = GetStr(r, "model"),
                    reason = GetStr(r, "reason"),
                    qty = GetStr(r, "qty"),
                    stage = GetStr(r, "stage"),
                    handle = GetStr(r, "handle"),
                    hasImage = GetBool(r, "hasImage"),
                    imgCount = GetInt(r, "imgCount")
                });
            }
        }
        return (rows, GetStr(root, "version"), GetInt(root, "total"), GetStr(root, "file"));
    }

    /// <summary>POST /add：单条录入（multipart：表单字段 + files["image"] 可多张）。发生工程/处理方式支持手动录入（自由文本）。</summary>
    public object Add(IFormCollection form, IFormFileCollection files)
    {
        var req = new AddRequest
        {
            Date = form["date"].ToString(),
            Line = form["line"].ToString(),
            Model = form["model"].ToString(),
            Reason = form["reason"].ToString(),
            Qty = form["qty"].ToString(),
            Stage = form["stage"].ToString(),
            Handle = form["handle"].ToString()
        };
        ValidateRequired(req.Date, "日期");
        ValidateRequired(req.Model, "型号");
        ValidateRequired(req.Reason, "问题原因");

        var imageFiles = new List<string>();
        var stamp = Guid.NewGuid().ToString("N")[..12];
        try
        {
            var idx = 0;
            foreach (var f in files)
            {
                if (f.Length == 0) continue;
                var ext = Path.GetExtension(f.FileName).ToLowerInvariant();
                if (ext != ".png" && ext != ".jpg" && ext != ".jpeg" && ext != ".bmp")
                    throw new DefectHistoryException("仅支持 png/jpg/bmp 图片");
                var saved = Path.Combine(_uploadDir, $"add_{stamp}_{idx}{ext}");
                using (var ms = new MemoryStream())
                {
                    f.CopyTo(ms);
                    File.WriteAllBytes(saved, ms.ToArray());
                }
                imageFiles.Add(saved);
                idx++;
            }

            var args = new List<string>
            {
                "add_single", "--root", _root,
                "--date", req.Date!.Trim(),
                "--model", req.Model!.Trim(),
                "--reason", req.Reason!.Trim()
            };
            AddOpt(args, "line", req.Line);
            AddOpt(args, "qty", req.Qty);
            AddOpt(args, "stage", req.Stage);
            AddOpt(args, "handle", req.Handle);
            if (imageFiles.Count > 0) args.AddRange(new[] { "--images", string.Join(",", imageFiles) });

            var json = RunPython(args.ToArray(), isWrite: true);
            using var doc = JsonDocument.Parse(json);
            var root = doc.RootElement;
            return new
            {
                ok = true,
                file = GetStr(root, "file"),
                inserted = GetInt(root, "inserted"),
                images = GetInt(root, "images")
            };
        }
        finally
        {
            foreach (var p in imageFiles)
            {
                try { if (File.Exists(p)) File.Delete(p); } catch { }
            }
        }
    }

    /// <summary>POST /batch：批量导入（?preview=true 仅预览；上传文件含 SMT 工作表将自动舍弃）。</summary>
    public object Batch(IFormFile file, bool preview)
    {
        if (file == null || file.Length == 0)
            throw new DefectHistoryException("未收到上传文件");
        var ext = Path.GetExtension(file.FileName).ToLowerInvariant();
        if (ext != ".xls" && ext != ".xlsx")
            throw new DefectHistoryException("仅支持 .xls / .xlsx 文件");

        var stamp = Guid.NewGuid().ToString("N")[..12];
        var saved = Path.Combine(_uploadDir, $"upload_{stamp}{ext}");
        string? archiveJson = null;      // DB 模式：归档 JSON 摘要，不留原始 xlsx
        try
        {
            using (var ms = new MemoryStream())
            {
                file.CopyTo(ms);
                File.WriteAllBytes(saved, ms.ToArray());
            }
            var args = new List<string> { "batch_import", "--root", _root, "--upload", saved };
            if (preview) args.AddRange(new[] { "--preview", "1" });
            var json = RunPython(args.ToArray(), isWrite: !preview);
            using var doc = JsonDocument.Parse(json);
            var root = doc.RootElement;
            var errors = new List<object>();
            if (Prop(root, "errors") is { } ea && ea.ValueKind == JsonValueKind.Array)
                foreach (var e in ea.EnumerateArray())
                    errors.Add(new { row = GetInt(e, "row"), error = GetStr(e, "error") });
            var previewRows = new List<object>();
            if (Prop(root, "rows") is { } pa && pa.ValueKind == JsonValueKind.Array)
            {
                foreach (var p in pa.EnumerateArray())
                {
                    previewRows.Add(new
                    {
                        row = GetInt(p, "row"),
                        sheet = GetStr(p, "sheet"),
                        date = GetStr(p, "date"),
                        model = GetStr(p, "model"),
                        line = GetStr(p, "line"),
                        stage = GetStr(p, "stage"),
                        valid = GetBool(p, "valid"),
                        error = GetStr(p, "error")
                    });
                }
            }
            var res = new
            {
                ok = true,
                preview = preview,
                total = GetInt(root, "total"),
                valid = GetInt(root, "valid"),
                imported = GetInt(root, "imported"),
                skipped = GetInt(root, "skipped"),
                droppedSmt = GetInt(root, "droppedSmt"),
                imgTotal = GetInt(root, "imgTotal"),
                imgImported = GetInt(root, "imgImported"),
                errors,
                rows = previewRows
            };
            // 归档策略（2026-10-31）：数据库模式下数据（含图片）已入库，原始 xlsx 再留一份毫无价值，
            // 且写盘后会被公司加密策略锁死（头 00005b00e58b8765）。改为归档同内容的 JSON 摘要，
            // 排查信息等价、体积小、永不被加密。
            if (DbMode) archiveJson = JsonSerializer.Serialize(res);
            return res;
        }
        finally
        {
            if (archiveJson != null)
            {
                try
                {
                    var archDir = Path.Combine(_uploadDir, "uploads");
                    Directory.CreateDirectory(archDir);
                    var dst = Path.Combine(archDir, $"import_{DateTime.Now:yyyyMMdd_HHmmss}_{Guid.NewGuid().ToString("N")[..6]}.json");
                    File.WriteAllText(dst, archiveJson, new System.Text.UTF8Encoding(false));
                }
                catch { }
                try { if (File.Exists(saved)) File.Delete(saved); } catch { }
            }
            else
            {
                // xlsx 回退模式：沿用旧行为（上传原件归档保留，便于事后排查丢图/数据问题）
                try
                {
                    if (File.Exists(saved))
                    {
                        var archDir = Path.Combine(_uploadDir, "uploads");
                        Directory.CreateDirectory(archDir);
                        var dst = Path.Combine(archDir, $"upload_{DateTime.Now:yyyyMMdd_HHmmss}_{Guid.NewGuid().ToString("N")[..6]}{ext}");
                        File.Move(saved, dst, overwrite: true);
                    }
                }
                catch { try { if (File.Exists(saved)) File.Delete(saved); } catch { } }
            }
        }
    }

    /// <summary>POST /delete：删除一条。优先按行稳定键 rowKey（不可变，事务内反解行号）+ version 乐观锁；
    /// 未提供 rowKey 时才按位置索引 row（兼容旧调用）。file/sheet 参数兼容保留。</summary>
    public object Delete(string? file, string? sheet, int row, string? rowKey = null, string? version = null)
    {
        if (row < 0 && string.IsNullOrWhiteSpace(rowKey))
            throw new DefectHistoryException("row / rowKey 需至少提供一个");
        var args = new List<string> { "delete_row", "--root", _root };
        if (!string.IsNullOrWhiteSpace(rowKey)) args.AddRange(new[] { "--row_key", rowKey!.Trim() });
        else args.AddRange(new[] { "--row", row.ToString() });
        if (!string.IsNullOrWhiteSpace(version)) args.AddRange(new[] { "--version", version!.Trim() });
        var json = RunPython(args.ToArray(), isWrite: true);
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        return new { ok = true, file = GetStr(root, "file"), row = GetInt(root, "row"),
                     deleted = GetInt(root, "deleted") };
    }

    /// <summary>POST /batch-delete：按行号数组批量删除（一次加载+一次写入，避免逐条全文件重写；行号去重后降序处理，杜绝索引位移误删）。
    /// body: {"rows":[3,5,7]} → {ok, deleted}</summary>
    public object BatchDelete(JsonElement body)
    {
        // 强一致删除：优先行稳定键 rowKeys（内容派生、不可变）+ version 乐观锁；
        // rows（位置索引）仅作兼容回退。服务端在写事务内由 rowKey 反解当前行号。
        var rowKeys = new List<string>();
        var version = "";
        if (body.TryGetProperty("rowKeys", out var rk) && rk.ValueKind == JsonValueKind.Array)
            foreach (var x in rk.EnumerateArray())
            { var t = x.GetString(); if (!string.IsNullOrWhiteSpace(t)) rowKeys.Add(t!); }
        if (body.TryGetProperty("version", out var vv) && vv.ValueKind == JsonValueKind.String)
            version = vv.GetString() ?? "";
        var rows = new List<int>();
        if (body.TryGetProperty("rows", out var ra) && ra.ValueKind == JsonValueKind.Array)
        {
            foreach (var x in ra.EnumerateArray())
            {
                if (x.TryGetInt32(out var v) && v >= 0)
                    rows.Add(v);
            }
        }
        if (rowKeys.Count == 0 && rows.Count == 0)
            throw new DefectHistoryException("rowKeys/rows 不能为空");
        var args = new List<string> { "batch_delete", "--root", _root };
        if (rowKeys.Count > 0) { args.Add("--row_keys"); args.Add(JsonSerializer.Serialize(rowKeys)); }
        if (rows.Count > 0) { args.Add("--rows"); args.Add(JsonSerializer.Serialize(rows)); }
        if (!string.IsNullOrWhiteSpace(version)) { args.Add("--version"); args.Add(version); }
        var json = RunPython(args.ToArray(), isWrite: true);
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        return new { ok = true, deleted = GetInt(root, "deleted"), file = GetStr(root, "file") };
    }

    /// <summary>当前是否走变更驱动增量备份（BackupMode=delta）。</summary>
    internal bool DeltaBackupMode => _backupMode == "delta";

    /// <summary>增量链自检（系统自动执行，不暴露给 H5）：base + delta 回放结果与 live 逐行比对。
    /// 只读、不写盘（临库落系统临时目录），单次几十毫秒级，可安全定时跑。</summary>
    internal (bool ok, int records, int mismatch, string error) VerifyDeltaInternal()
    {
        try
        {
            var json = RunPython(new[] { "deltabak_verify", "--root", _root }, isWrite: false);
            using var doc = JsonDocument.Parse(json);
            var r = doc.RootElement;
            var ok = r.TryGetProperty("ok", out var o) && o.ValueKind == JsonValueKind.True;
            var rec = r.TryGetProperty("records", out var rc) && rc.TryGetInt32(out var rcv) ? rcv : 0;
            var mm = r.TryGetProperty("mismatchCount", out var mc) && mc.TryGetInt32(out var mcv) ? mcv : 0;
            return (ok, rec, mm, ok ? "" : (r.TryGetProperty("error", out var e) ? e.ToString() : "链与实时库不一致"));
        }
        catch (Exception ex)
        {
            return (false, 0, 0, ex.Message);
        }
    }

    /// <summary>备份兜底（系统自动执行，不暴露给 H5）：每次成功写由 Python 自动落快照；
    /// 此处仅提供「是否需要补备份」的零成本判断 + 手动触发入口，供定时 Worker 调用。</summary>
    internal (bool needed, string newest) BackupNeededInternal()
    {
        // 数据库模式：备份产物集中到统一备份根目录（BackupRoot；未配置则 {DbRoot}/backups），
        // 文件为 dh_backup_*.zip（非 Office 格式）。
        // 触发条件（任一）：从未备份 / 数据比最新备份新 / 最新备份已超 20 小时（保证每天至少一份）。
        if (DbMode)
        {
            var bdirDb = _backupRoot.Length > 0 ? _backupRoot : Path.Combine(_dbRoot, "backups");
            string newestDb = "";
            var newestDbUtc = DateTime.MinValue;
            if (Directory.Exists(bdirDb))
            {
                foreach (var f in Directory.GetFiles(bdirDb, "dh_backup_*.zip"))
                {
                    var t = File.GetLastWriteTimeUtc(f);
                    if (t > newestDbUtc) { newestDbUtc = t; newestDb = Path.GetFileName(f); }
                }
            }
            if (newestDbUtc == DateTime.MinValue) return (true, "");
            var dataUtc = DateTime.MinValue;
            try
            {
                var dbFile = DbFilePath;
                if (File.Exists(dbFile)) dataUtc = File.GetLastWriteTimeUtc(dbFile);
                var walFile = dbFile + "-wal";
                if (File.Exists(walFile))
                {
                    var w = File.GetLastWriteTimeUtc(walFile);
                    if (w > dataUtc) dataUtc = w;
                }
            }
            catch { }
            if (dataUtc > newestDbUtc) return (true, newestDb);
            if (DateTime.UtcNow - newestDbUtc > TimeSpan.FromHours(20)) return (true, newestDb);
            return (false, newestDb);
        }

        var book = Path.Combine(_root, BOOK_FILE);
        if (!File.Exists(book)) return (false, "");
        var bdir = Path.Combine(_root, "_backup");
        string newest = "";
        var newestUtc = DateTime.MinValue;
        if (Directory.Exists(bdir))
        {
            foreach (var f in Directory.GetFiles(bdir, "*.xlsx"))
            {
                var t = File.GetLastWriteTimeUtc(f);
                if (t > newestUtc) { newestUtc = t; newest = Path.GetFileName(f); }
            }
        }
        if (newestUtc >= File.GetLastWriteTimeUtc(book)) return (false, newest);
        return (true, newest);
    }

    internal object BackupInternal()
    {
        var json = RunPython(new[] { "backup_now", "--root", _root }, isWrite: true);
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        return new { ok = true, backup = GetStr(root, "backup") };
    }

    /// <summary>GET /image：返回某行第 i 张不良图片（固定汇总工作簿；thumb=true 返回缩略图）。
    /// 性能优化：先确定性 sidecar 路径直读（零 Python 启动）；sidecar 缺失或过期才调 Python extract_images 重建。
    /// 并发安全：重建用串行锁（SemaphoreSlim），失败降级直读 stale sidecar，杜绝 Permission denied 400。</summary>
    private static readonly System.Threading.SemaphoreSlim ImageRebuildLock = new(1, 1);
    public IResult Image(HttpContext ctx, string? file, string? sheet, int row, int i, bool thumb, string? v)
    {
        if (row < 0 || i < 0)
            return ErrNoCache(ctx, "row/i 参数不合法");
        try
        {
            // 1) 确定性 sidecar 路径直读（快路径，避免每个图片请求都启动 Python）
            var target = "";
            var sideDir = Path.Combine(_root, "_images", Path.GetFileNameWithoutExtension(BOOK_FILE), SHEET_NAME);
            var sideUpDir = Path.Combine(_root, "_images", Path.GetFileNameWithoutExtension(BOOK_FILE));
            var bookPath = Path.Combine(_root, BOOK_FILE);
            var stamp = Path.Combine(sideUpDir, ".stamp");
            bool sideFresh = File.Exists(stamp) && File.Exists(bookPath)
                && File.GetLastWriteTimeUtc(stamp) >= File.GetLastWriteTimeUtc(bookPath);
            if (sideFresh && Directory.Exists(sideDir))
            {
                var prefix = $"row_{row}_{i}" + (thumb ? "_thumb" : "");
                foreach (var c in Directory.GetFiles(sideDir, prefix + ".*"))
                {
                    if (thumb || !c.Contains("_thumb."))
                    {
                        target = c;
                        break;
                    }
                }
            }
            // 2) 兜底：sidecar 缺失/过期 → Python extract_images 重建（串行锁防并发竞争；失败降级直读 stale sidecar，不 400）
            if (string.IsNullOrEmpty(target) || !File.Exists(target))
            {
                try
                {
                    ImageRebuildLock.Wait();
                    try
                    {
                        var json = RunPython(new[] { "extract_images", "--root", _root }, isWrite: false);
                        using var doc = JsonDocument.Parse(json);
                        var root = doc.RootElement;
                        if (Prop(root, "files") is { } fa && fa.ValueKind == JsonValueKind.Array)
                        {
                            foreach (var f in fa.EnumerateArray())
                            {
                                if (Prop(f, "sheets") is { } sa && sa.ValueKind == JsonValueKind.Array)
                                {
                                    foreach (var s in sa.EnumerateArray())
                                    {
                                        if (GetStr(s, "name") != SHEET_NAME) continue;
                                        if (Prop(s, "images") is { } ia && ia.ValueKind == JsonValueKind.Array)
                                        {
                                            foreach (var im in ia.EnumerateArray())
                                            {
                                                if (GetInt(im, "row") != row) continue;
                                                var listName = thumb ? "thumbs" : "files";
                                                if (Prop(im, listName) is { } fla && fla.ValueKind == JsonValueKind.Array)
                                                {
                                                    var list = new List<string>();
                                                    foreach (var fl in fla.EnumerateArray())
                                                        list.Add(fl.GetString() ?? "");
                                                    if (i >= 0 && i < list.Count)
                                                        target = list[i];
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                    finally
                    {
                        ImageRebuildLock.Release();
                    }
                }
                catch (Exception)
                {
                    // Python 重建失败（文件竞争/临时锁）→ 降级直读 stale sidecar，不 400
                }
            }
            // 3) 兜底：确定性路径再找一次（Python 重建后/失败降级）
            if (string.IsNullOrEmpty(target))
            {
                if (Directory.Exists(sideDir))
                {
                    var prefix = $"row_{row}_{i}" + (thumb ? "_thumb" : "");
                    foreach (var c in Directory.GetFiles(sideDir, prefix + ".*"))
                    {
                        if (thumb || !c.Contains("_thumb."))
                        {
                            target = c;
                            break;
                        }
                    }
                }
            }
            if (string.IsNullOrEmpty(target) || !File.Exists(target))
                return ErrNoCache(ctx, "未找到图片（该行可能无图）", 404);
            var ext = Path.GetExtension(target).ToLowerInvariant();
            var ct = ext == ".jpg" || ext == ".jpeg" ? "image/jpeg" : (ext == ".bmp" ? "image/bmp" : "image/png");
            // 缓存策略（2026-10-31 提速）：
            //  · ETag/Last-Modified 由**文件自身**（大小+修改时间）派生，换图/重排必然变化，可安全 304；
            //  · H5 带 v=<数据版本号>（DB 全表 version，任何写操作都会变）→ URL 即版本，允许浏览器
            //    在版本不变期间直接命中本地缓存（max-age=1d），同一页反复进出不再发请求；
            //  · 不带 v（外部直连/旧页面）→ max-age=0,must-revalidate，逐次校验，绝不吃陈旧图。
            var fi = new FileInfo(target);
            var etag = $"\"{fi.Length:x}-{fi.LastWriteTimeUtc.Ticks:x}\"";
            ctx.Response.Headers["ETag"] = etag;
            ctx.Response.Headers["Last-Modified"] = fi.LastWriteTimeUtc.ToString("R");
            ctx.Response.Headers["Cache-Control"] = string.IsNullOrWhiteSpace(v)
                ? "private, max-age=0, must-revalidate"
                : "private, max-age=86400";
            var inm = ctx.Request.Headers.IfNoneMatch.ToString();
            if (!string.IsNullOrEmpty(inm))
            {
                foreach (var raw in inm.Split(','))
                {
                    var tag = raw.Trim();
                    if (tag == "*" || tag == etag || tag == "W/" + etag)
                        return Results.StatusCode(304);
                }
            }
            return Results.File(target, ct);
        }
        catch (DefectHistoryException e)
        {
            return ErrNoCache(ctx, e.Message);
        }
        catch (Exception e)
        {
            return ErrNoCache(ctx, "服务异常：" + e.Message);
        }
    }

    private static IResult ErrNoCache(HttpContext ctx, string msg, int status = 400)
    {
        ctx.Response.Headers["Cache-Control"] = "no-store";
        return status == 404
            ? Results.NotFound(new { error = msg })
            : Results.BadRequest(new { error = msg });
    }

    /// <summary>GET /export：导出 .xlsx（full=true 全量；否则按 model[&month] 查询结果）。表头+框线+日期单元格+图片锚定。
    /// 产物落系统临时目录，下发后立即删除（不留 Office 档案）。</summary>
    public IResult Export(string? model, string? month, bool full)
    {
        var outPath = Path.Combine(_tempDir, $"dh_export_{Guid.NewGuid():N}.xlsx");
        var args = new List<string> { "export", "--root", _root, "--out", outPath };
        if (full) args.Add("--full");
        if (!string.IsNullOrWhiteSpace(model)) args.AddRange(new[] { "--model", model!.Trim() });
        if (!string.IsNullOrWhiteSpace(month)) args.AddRange(new[] { "--month", month!.Trim() });
        var json = RunPython(args.ToArray(), isWrite: false);
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        if (!File.Exists(outPath))
            return Results.BadRequest(new { error = "导出失败：" + GetStr(root, "error") });
        return FileOnce(outPath, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            $"不良履历导出_{DateTime.Now:yyyyMMdd_HHmmss}.xlsx");
    }

    /// <summary>GET /template：上传录入模板（含填写说明；示例行可删）。产物下发后立即删除。</summary>
    public IResult Template()
    {
        var path = Path.Combine(_tempDir, $"dh_template_{Guid.NewGuid():N}.xlsx");
        var json = RunPython(new[] { "template", "--out", path }, isWrite: false);
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        if (!File.Exists(path))
            return Results.BadRequest(new { error = "模板生成失败：" + GetStr(root, "error") });
        return FileOnce(path, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "不良履历录入模板.xlsx");
    }

    /// <summary>GET /analysis：按月×线别聚合 IPQC/QA 次数（JSON，供 H5 绘图）。model 可选，空=全型号。</summary>
    public object Analysis(string? month, string? model)
    {
        if (string.IsNullOrWhiteSpace(month))
            throw new DefectHistoryException("缺少 month（YYYY-MM）");
        var args = new List<string> { "analysis", "--root", _root, "--month", month!.Trim() };
        if (!string.IsNullOrWhiteSpace(model)) args.AddRange(new[] { "--model", model!.Trim() });
        var json = RunPython(args.ToArray(), isWrite: false);
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        var lines = new List<string?>();
        if (Prop(root, "lines") is { } la && la.ValueKind == JsonValueKind.Array)
            foreach (var l in la.EnumerateArray()) lines.Add(l.GetString());
        var data = new List<object>();
        if (Prop(root, "data") is { } da && da.ValueKind == JsonValueKind.Array)
        {
            foreach (var d in da.EnumerateArray())
                data.Add(new { month = GetStr(d, "month"), line = GetStr(d, "line"), model = GetStr(d, "model"),
                               ipqc = GetInt(d, "ipqc"), qa = GetInt(d, "qa"), total = GetInt(d, "total") });
        }
        var models = new List<string?>();
        if (Prop(root, "models") is { } ma && ma.ValueKind == JsonValueKind.Array)
            foreach (var m in ma.EnumerateArray()) models.Add(m.GetString());
        var all = GetBool(root, "all");
        var monthsList = new List<string?>();
        if (Prop(root, "months") is { } mo && mo.ValueKind == JsonValueKind.Array)
            foreach (var mm in mo.EnumerateArray()) if (mm.ValueKind == JsonValueKind.String) monthsList.Add(mm.GetString());
        return new { ok = true, all, month = GetStr(root, "month"), model = GetStr(root, "model"),
                     title = GetStr(root, "title"), months = monthsList, lines, models, data };
    }

    /// <summary>GET /analysis/export：生成分析报告。单月→docx（A4 可编辑）；跨月(all)→xlsx（X=月份 堆叠图）。</summary>
    public IResult AnalysisExport(string? month, string? model)
    {
        if (string.IsNullOrWhiteSpace(month))
            return Results.BadRequest(new { error = "缺少 month（YYYY-MM 或 all）" });
        var isAll = month!.Trim().Equals("all", StringComparison.OrdinalIgnoreCase);
        string outPath, contentType, fileName;
        if (isAll)
        {
            outPath = Path.Combine(_tempDir, $"dh_analysis_all_{Guid.NewGuid():N}.xlsx");
            contentType = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
            fileName = "品质分析_跨月.xlsx";
        }
        else
        {
            outPath = Path.Combine(_tempDir, $"dh_analysis_{Guid.NewGuid():N}.docx");
            contentType = "application/vnd.openxmlformats-officedocument.wordprocessingml.document";
            fileName = $"品质分析_{month.Trim()}.docx";
        }
        var args = new List<string> { "analysis", "--root", _root, "--month", month.Trim(), "--out", outPath };
        if (!string.IsNullOrWhiteSpace(model)) args.AddRange(new[] { "--model", model!.Trim() });
        var json = RunPython(args.ToArray(), isWrite: false);
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        if (!File.Exists(outPath))
            return Results.BadRequest(new { error = "分析导出失败：" + GetStr(root, "error") });
        return FileOnce(outPath, contentType, fileName);
    }

    /// <summary>GET /analysis/status：最新自动分析状态（每月 2 号生成上月全型号报告）。</summary>
    public object AnalysisStatus()
    {
        var json = RunPython(new[] { "analysis_status", "--root", _root }, isWrite: false);
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        var models = new List<string?>();
        if (Prop(root, "models") is { } ma && ma.ValueKind == JsonValueKind.Array)
            foreach (var m in ma.EnumerateArray()) models.Add(m.GetString());
        return new
        {
            ok = true,
            available = GetBool(root, "available"),
            month = GetStr(root, "month"),
            file = GetStr(root, "file"),            // 2026-10-31 起恒为空：报表不再落盘
            reportReady = GetBool(root, "reportReady"),
            hasData = GetBool(root, "hasData"),
            title = GetStr(root, "title"),
            generatedAt = GetStr(root, "generatedAt"),
            models
        };
    }

    /// <summary>定时任务调用：生成上月全型号分析报告（幂等）。</summary>
    public object AutoAnalysis()
    {
        var json = RunPython(new[] { "analysis_auto", "--root", _root }, isWrite: true);
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        return new { ok = true, month = GetStr(root, "month"), file = GetStr(root, "file"),
                     already = GetBool(root, "already"), message = GetStr(root, "message") };
    }

    /// <summary>供 Worker 判断是否已生成上月报告。返回 (month, file, available)。</summary>
    public (string month, string file, bool available) AnalysisStatusInternal()
    {
        var json = RunPython(new[] { "analysis_status", "--root", _root }, isWrite: false);
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        return (GetStr(root, "month"), GetStr(root, "file"), GetBool(root, "available"));
    }

    // ---------- 只读外部接口（IDefectHistoryReader → /api/defecthistory/v1/*） ----------

    /// <summary>分页查询：进程内切片（单次查询已取全量，当前量级 ≤ 数千条；limit 上限 1000）。</summary>
    public object QueryPage(string? model, string? month, int limit, int offset)
    {
        var (rows, version, total, file) = QueryInternal(model, month);
        var lim = limit <= 0 ? 100 : Math.Min(limit, 1000);
        var off = Math.Max(0, offset);
        var page = rows.Skip(off).Take(lim).ToList();
        return new
        {
            ok = true, file, total, offset = off, limit = lim,
            returned = page.Count, hasMore = off + page.Count < total, version, rows = page
        };
    }

    /// <summary>单条记录（按稳定 uid）。数据库模式直查；xlsx 模式返回明确错误。</summary>
    public object GetRecord(string uid)
    {
        if (string.IsNullOrWhiteSpace(uid)) throw new DefectHistoryException("缺少 uid");
        var json = RunPython(new[] { "record", "--root", _root, "--uid", uid.Trim() }, isWrite: false);
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        if (!GetBool(root, "found"))
            throw new DefectHistoryException("记录不存在：" + uid);
        var rec = root.GetProperty("record");
        var images = new List<object>();
        if (rec.TryGetProperty("images", out var ia) && ia.ValueKind == JsonValueKind.Array)
        {
            foreach (var m in ia.EnumerateArray())
                images.Add(new
                {
                    seq = GetInt(m, "seq"), sha256 = GetStr(m, "sha256"), ext = GetStr(m, "ext"),
                    mime = GetStr(m, "mime"), width = GetInt(m, "width"),
                    height = GetInt(m, "height"), bytes = GetInt(m, "bytes")
                });
        }
        return new
        {
            ok = true, found = true, version = GetStr(root, "version"),
            uid = GetStr(rec, "uid"), ord = GetInt(rec, "ord"),
            date = GetStr(rec, "date"), line = GetStr(rec, "line"), model = GetStr(rec, "model"),
            reason = GetStr(rec, "reason"), qty = GetStr(rec, "qty"), stage = GetStr(rec, "stage"),
            handle = GetStr(rec, "handle"), imgCount = GetInt(rec, "imgCount"),
            createdAt = GetStr(rec, "createdAt"), updatedAt = GetStr(rec, "updatedAt"),
            images
        };
    }

    /// <summary>记录内第 seq 张图（thumb=缩略图）。返回磁盘路径+Content-Type，由端点下发。</summary>
    public (string Path, string ContentType) GetImage(string uid, int seq, bool thumb)
    {
        if (string.IsNullOrWhiteSpace(uid)) throw new DefectHistoryException("缺少 uid");
        var args = new List<string> { "record_image", "--root", _root, "--uid", uid.Trim(),
                                      "--seq", Math.Max(0, seq).ToString() };
        if (thumb) args.AddRange(new[] { "--thumb", "1" });
        var json = RunPython(args.ToArray(), isWrite: false);
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        var path = GetStr(root, "path");
        if (string.IsNullOrWhiteSpace(path) || !File.Exists(path))
            throw new DefectHistoryException("图片文件不可用：" + uid);
        return (path, GetStr(root, "contentType"));
    }
}

/// <summary>单条录入请求（multipart 表单字段；发生工程/处理方式为自由文本可手动录入）。</summary>
public sealed class AddRequest
{
    public string? Date { get; set; }
    public string? Line { get; set; }
    public string? Model { get; set; }
    public string? Reason { get; set; }
    public string? Qty { get; set; }
    public string? Stage { get; set; }
    public string? Handle { get; set; }
}

/// <summary>业务错误（模块层捕获转 400）。</summary>
public sealed class DefectHistoryException : Exception
{
    /// <summary>给运维排查用的原始细节（退出码 / 英文 stderr 等）。
    /// 只随 400 响应体的 detail 字段返回，不拼进给用户看的 error 文本。</summary>
    public string? Detail { get; }

    public DefectHistoryException(string message, string? detail = null) : base(message) { Detail = detail; }
}
