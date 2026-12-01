using System.Text.Json;
using Microsoft.AspNetCore.Mvc;
using Platform.Core;

namespace Platform.Modules.DefectHistory;

/// <summary>
/// 不良履历查询模块（v2 底层重构）：单工作簿单 Sheet 数据源。
/// 端点：meta/query/add/batch/delete/image/export/template + analysis/analysis/export/analysis/status。
/// 每月 2 号由 DefectAnalysisWorker 自动生成上月全型号分析报告。
/// 只挂载本模块端点（/api/defecthistory/*），不影响其它模块。
/// </summary>
public class DefectHistoryModule : IModule
{
    public string Key => "defecthistory";
    public string Name => "不良履历查询";
    public string Icon => "📋";
    public int Order => 30;

    public void RegisterServices(IServiceCollection services)
    {
        services.AddSingleton<DefectHistoryService>();
        // 只读对外契约：其它模块注入 IDefectHistoryReader 即可，不接触写方法与数据文件
        services.AddSingleton<IDefectHistoryReader>(sp => sp.GetRequiredService<DefectHistoryService>());
        services.AddHostedService<DefectAnalysisWorker>();
    }

    public void MapEndpoints(WebApplication app)
    {
        var g = app.MapGroup("/api/defecthistory");

        // 数据源概览 + 月份清单（基于第一列日期统计）
        g.MapGet("/meta", (DefectHistoryService s) =>
            Safe(() => Results.Ok(s.Meta())));

        // 按型号模糊查询（可选月份过滤，返回平铺行列表）；model 可空=全部查询
        g.MapGet("/query", ([FromQuery] string? model, [FromQuery] string? month, DefectHistoryService s) =>
        {
            return Safe(() => Results.Ok(s.Query(model ?? "", month)));
        });

        // 单条录入（multipart：表单字段 + files["image"] 可多张；发生工程/处理方式手动录入）
        g.MapPost("/add", (HttpContext ctx, DefectHistoryService s) =>
        {
            if (!ctx.Request.HasFormContentType)
                return Results.BadRequest(new { error = "请使用 multipart/form-data 提交" });
            var form = ctx.Request.Form;
            return Safe(() => Results.Ok(s.Add(form, form.Files)));
        });

        // 批量导入（?preview=true 仅预览；上传含 SMT 工作表自动舍弃）
        g.MapPost("/batch", (HttpContext ctx, DefectHistoryService s) =>
        {
            if (!ctx.Request.HasFormContentType)
                return Results.BadRequest(new { error = "请使用 multipart/form-data 上传文件" });
            var file = ctx.Request.Form.Files["file"];
            var preview = string.Equals(ctx.Request.Query["preview"], "true", StringComparison.OrdinalIgnoreCase);
            if (file is null) return Results.BadRequest(new { error = "未收到上传文件（字段名 file）" });
            return Safe(() => Results.Ok(s.Batch(file, preview)));
        });

        // 删除一条（优先 rowKey + version 强一致；未给 rowKey 时按数据行索引 row）
        g.MapPost("/delete", (JsonElement body, DefectHistoryService s) =>
        {
            var file = TryGetString(body, "file");
            var sheet = TryGetString(body, "sheet");
            var row = TryGetInt(body, "row");
            var rowKey = TryGetString(body, "rowKey");
            var version = TryGetString(body, "version");
            if (row < 0 && string.IsNullOrWhiteSpace(rowKey))
                return Results.BadRequest(new { error = "row / rowKey 需至少提供一个" });
            return Safe(() => Results.Ok(s.Delete(file, sheet, row, rowKey, version)));
        });

        // 批量删除（一次写入删多行，body: {rows:[3,5,7]}；内部降序+图位移，杜绝误删）
        g.MapPost("/batch-delete", (JsonElement body, DefectHistoryService s) =>
        {
            try { return Results.Ok(s.BatchDelete(body)); }
            catch (DefectHistoryException ex) { return Results.BadRequest(new { error = ex.Message }); }
        });

        // 不良图片（某行第 i 张；thumb=true|1 返回缩略图；成功=private max-age=3600，失败=no-store）
        g.MapGet("/image", (HttpContext ctx, [FromQuery] string? file, [FromQuery] string? sheet,
            [FromQuery] int row, [FromQuery] int i, [FromQuery] string? thumb, [FromQuery] string? v,
            DefectHistoryService s) =>
        {
            var isThumb = thumb == "1" || string.Equals(thumb, "true", StringComparison.OrdinalIgnoreCase);
            return s.Image(ctx, file, sheet, row, i, isThumb, v);
        });

        // 导出（full=true|1 全量；否则按 model[&month] 查询结果；表头+框线+图片锚定）
        g.MapGet("/export", ([FromQuery] string? model, [FromQuery] string? month, [FromQuery] string? full, DefectHistoryService s) =>
            s.Export(model, month, full == "1" || string.Equals(full, "true", StringComparison.OrdinalIgnoreCase)));

        // 上传录入模板下载
        g.MapGet("/template", (DefectHistoryService s) =>
            s.Template());

        // 分析：按月×线别聚合 IPQC/QA 次数（JSON，供 H5 绘图；model 可选=全型号）
        g.MapGet("/analysis", ([FromQuery] string month, [FromQuery] string? model, DefectHistoryService s) =>
        {
            if (string.IsNullOrWhiteSpace(month)) return Results.BadRequest(new { error = "缺少 month（YYYY-MM）" });
            return Safe(() => Results.Ok(s.Analysis(month, model)));
        });

        // 分析导出：xlsx（原生堆叠柱状图 + 数据表表头框线）
        g.MapGet("/analysis/export", ([FromQuery] string month, [FromQuery] string? model, DefectHistoryService s) =>
            s.AnalysisExport(month, model));

        // 最新自动分析状态（每月 2 号生成上月全型号报告）
        g.MapGet("/analysis/status", (DefectHistoryService s) =>
            Safe(() => Results.Ok(s.AnalysisStatus())));

        // ============ 只读对外接口 v1（供其它模块/外部应用接入） ============
        // 只读：不提供任何写端点；返回结构与上方的内部端点一致，便于同一套解析逻辑。
        // 与内部接口分开版本化，后续内部接口调整不打断外部接入方。
        var v1 = app.MapGroup("/api/defecthistory/v1");

        v1.MapGet("/meta", (IDefectHistoryReader r) =>
            Safe(() => Results.Ok(r.Meta())));

        // 分页查询：?model=&month=YYYY-MM&limit=100&offset=0（limit 上限 1000）
        v1.MapGet("/records", ([FromQuery] string? model, [FromQuery] string? month,
            [FromQuery] int? limit, [FromQuery] int? offset, IDefectHistoryReader r) =>
            Safe(() => Results.Ok(r.QueryPage(model, month, limit ?? 100, offset ?? 0))));

        // 单条（稳定 uid，等价前端 rowKey）
        v1.MapGet("/records/{uid}", (string uid, IDefectHistoryReader r) =>
            Safe(() => Results.Ok(r.GetRecord(uid))));

        // 记录内第 seq 张图（?thumb=1 取缩略图）；缓存键为内容 sha256，可长缓存
        v1.MapGet("/records/{uid}/images/{seq:int}", (HttpContext ctx, string uid, int seq,
            [FromQuery] string? thumb, IDefectHistoryReader r) =>
        {
            var isThumb = thumb == "1" || string.Equals(thumb, "true", StringComparison.OrdinalIgnoreCase);
            try
            {
                var (path, ct) = r.GetImage(uid, seq, isThumb);
                // 内容寻址（缓存文件名即 sha256）→ 内容变则名字变，可长缓存 + 强 ETag + 304
                var fi = new FileInfo(path);
                var etag = $"\"{fi.Length:x}-{fi.LastWriteTimeUtc.Ticks:x}\"";
                ctx.Response.Headers["ETag"] = etag;
                ctx.Response.Headers["Last-Modified"] = fi.LastWriteTimeUtc.ToString("R");
                ctx.Response.Headers["Cache-Control"] = "private, max-age=604800";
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
                return Results.File(path, ct);
            }
            catch (DefectHistoryException e)
            {
                ctx.Response.Headers["Cache-Control"] = "no-store";
                return Results.NotFound(new { error = e.Message });
            }
            catch (Exception e)
            {
                ctx.Response.Headers["Cache-Control"] = "no-store";
                return Results.BadRequest(new { error = "图片读取失败，请刷新重试。", detail = e.Message });
            }
        });
    }

    private static string? TryGetString(JsonElement el, string name)
    {
        if (el.ValueKind == JsonValueKind.Object && el.TryGetProperty(name, out var v) && v.ValueKind == JsonValueKind.String)
            return v.GetString();
        return null;
    }

    private static int TryGetInt(JsonElement el, string name)
    {
        if (el.ValueKind == JsonValueKind.Object && el.TryGetProperty(name, out var v) && v.ValueKind == JsonValueKind.Number && v.TryGetInt32(out var i))
            return i;
        return -1;
    }

    private static IResult Safe(Func<IResult> act)
    {
        try { return act(); }
        catch (DefectHistoryException e) { return Results.BadRequest(new { error = e.Message, detail = e.Detail }); }
        // 未预期异常（空引用/SQL 等）：给用户一句中文结论，原始异常信息只放 detail 供排查，
        // 不再拼进 error 直接弹到 H5（2026-11-05 汉化要求）。
        catch (Exception e) { return Results.BadRequest(new { error = "服务异常，请稍后重试；若反复出现请联系管理员。", detail = e.Message }); }
    }
}
