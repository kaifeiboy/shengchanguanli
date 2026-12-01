using Microsoft.AspNetCore.Mvc;
using Platform.Core;

namespace Platform.Modules.FixtureQuery;

/// <summary>
/// 夹具查询模块（Key=fixturequery）。独立 fixture.db + 独立 Python 脚本，
/// 只挂 /api/fixturequery/*，不触碰 app.db、不写业务目录、不覆盖源 xlsx。
/// 写操作不再需要密码校验（按业务要求取消编辑密码管理）。
/// </summary>
public sealed class FixtureQueryModule : IModule
{
    public string Key => "fixturequery";
    public string Name => "夹具查询";
    public string Icon => "📐";
    public int Order => 50;

    public void RegisterServices(IServiceCollection services)
    {
        services.AddSingleton<FixtureQueryStore>();
        services.AddSingleton<FixtureQueryService>();
    }

    public void MapEndpoints(WebApplication app)
    {
        var s = app.Services.GetRequiredService<FixtureQueryService>();
        s.Initialize();

        var g = app.MapGroup("/api/fixturequery");

        // ---------- 只读 ----------
        g.MapGet("/meta", () => Safe(() => Results.Ok(s.Meta())));

        g.MapGet("/query", (
            [FromQuery] string? kw,
            [FromQuery] string? seq,
            [FromQuery] string? model,
            [FromQuery] string? match,
            [FromQuery] string? sheet,
            [FromQuery] int? section,
            [FromQuery(Name = "group")] int? grp,
            [FromQuery] string? sort,
            [FromQuery] string? order,
            [FromQuery] int? page,
            [FromQuery] int? size) =>
            Safe(() => Results.Ok(s.Query(kw, seq, model, match ?? "like", sheet, section, grp,
                                          sort ?? "seq", order ?? "asc", page ?? 1, size ?? 20))));

        g.MapGet("/export", () => Safe(() => s.Export()));
        g.MapGet("/qr/print", () => Safe(() => s.QrPrint()));
        g.MapGet("/qr/info", () => Safe(() => Results.Ok(s.QrInfo())));
        g.MapGet("/qr", ([FromQuery] string? mode, [FromQuery] string? dl) =>
            Safe(() => s.Qr(mode ?? "fixed", IsTrue(dl))));

        // ---------- 写（无密码门禁，直接落库） ----------
        g.MapPost("/add", ([FromBody] AddRequest? body) => Safe(() => Results.Ok(s.Add(body!))));

        g.MapPost("/update", ([FromBody] UpdateRequest? body) => Safe(() => Results.Ok(s.Update(body!))));

        g.MapPost("/delete", ([FromBody] DeleteRequest? body) => Safe(() => Results.Ok(s.Delete(body!))));
    }

    private static bool IsTrue(string? v) =>
        v == "1" || string.Equals(v, "true", StringComparison.OrdinalIgnoreCase);

    /// <summary>统一错误出口：业务异常带 code/detail；其它异常只回中文，英文细节进 detail。</summary>
    private static IResult Safe(Func<IResult> act)
    {
        try { return act(); }
        catch (FixtureQueryException e)
        {
            return Results.BadRequest(new { error = e.Message, code = e.Code, detail = e.Detail });
        }
        catch (Exception e)
        {
            return Results.BadRequest(new
            {
                error = "服务异常，请稍后重试。",
                code = "internal",
                detail = e.Message
            });
        }
    }
}
