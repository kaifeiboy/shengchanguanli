namespace Platform.Modules.DefectHistory;

/// <summary>
/// 不良履历「只读」对外契约（2026-10-31）。
///
/// 用途：平台内其它模块或后续应用接入不良履历数据时，只依赖本接口（DI 注入），
/// 不依赖 DefectHistoryService 的写方法，也不直接触碰数据源文件/数据库文件。
///
/// 注册方式（模块内部完成，无需改 Program.cs）：
///   services.AddSingleton&lt;IDefectHistoryReader&gt;(sp =&gt; sp.GetRequiredService&lt;DefectHistoryService&gt;());
///
/// HTTP 等价入口：GET /api/defecthistory/v1/*（同样只读）。
/// 语义保证：返回结构与既有 /api/defecthistory/* 一致；不产生任何写入或副作用。
/// </summary>
public interface IDefectHistoryReader
{
    /// <summary>数据源概览：总条数、月份分布、线别/发生工程/处理方式选项、日期范围。</summary>
    object Meta();

    /// <summary>全量查询（model 模糊包含匹配；month=YYYY-MM）。返回 { ok, file, total, version, rows }。</summary>
    object Query(string model = "", string? month = null);

    /// <summary>分页查询（limit 上限 1000，offset 从 0 起）。返回 { total, offset, limit, returned, hasMore, version, rows }。</summary>
    object QueryPage(string? model, string? month, int limit, int offset);

    /// <summary>单条记录（按稳定 uid，含图片元数据）。不存在时抛 DefectHistoryException。</summary>
    object GetRecord(string uid);

    /// <summary>记录内第 seq 张图（thumb=true 取缩略图）。返回磁盘路径与 Content-Type。</summary>
    (string Path, string ContentType) GetImage(string uid, int seq, bool thumb);
}
