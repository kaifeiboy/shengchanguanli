namespace Platform.Modules.FixtureQuery;

/// <summary>夹具查询模块业务异常：message 恒为中文，code 供前端分支，detail 放英文排查信息。</summary>
public sealed class FixtureQueryException : Exception
{
    public string Code { get; }
    public string Detail { get; }

    public FixtureQueryException(string message, string code = "business", string detail = "") : base(message)
    {
        Code = code;
        Detail = detail;
    }
}

/// <summary>POST /add 请求体（无密码门禁，不携带任何令牌）。</summary>
public sealed class AddRequest
{
    public string? Sheet { get; set; }
    public int? Section { get; set; }
    public string? Seq { get; set; }
    public string? SeqKind { get; set; }   // 兼容旧客户端：服务端已忽略，序号类型由序号文本自动推导
    public string? Model { get; set; }
}

/// <summary>POST /update 请求体。</summary>
public sealed class UpdateRequest
{
    public string? Uid { get; set; }
    public int? Rev { get; set; }
    public string? Seq { get; set; }
    public string? SeqKind { get; set; }   // 兼容旧客户端：服务端已忽略，序号类型由序号文本自动推导
    public string? Model { get; set; }
}

/// <summary>POST /delete 请求体。</summary>
public sealed class DeleteRequest
{
    public string? Uid { get; set; }
    public int? Rev { get; set; }
}

/// <summary>版式清单里的一条分节（sheet × section），无论该段是否有记录都存在。</summary>
public sealed class FixtureSectionDto
{
    public string Sheet { get; set; } = "";
    public int SheetIdx { get; set; }
    public int Section { get; set; }
    public string Title { get; set; } = "";
    public int Count { get; set; }
}

/// <summary>单条夹具记录。Web 默认 camelCase 序列化后属性名即契约字段名。</summary>
public sealed class FixtureRecordDto
{
    public string Uid { get; set; } = "";
    public string Seq { get; set; } = "";
    public string SeqKind { get; set; } = "";
    public string Model { get; set; } = "";
    public string Sheet { get; set; } = "";
    public int SheetIdx { get; set; }
    public int Section { get; set; }
    public string SectionTitle { get; set; } = "";
    public int Group { get; set; }
    public int SrcRow { get; set; }
    public int Rev { get; set; }
}

/// <summary>Store.Meta 的强类型载体（Store → Service 内部传递用，不直接序列化给前端）。</summary>
public sealed class FixtureQueryMeta
{
    public int Total { get; init; }
    public List<object> Sheets { get; init; } = new();
    public List<object> Sections { get; init; } = new();
    public int IntCount { get; init; }
    public int StrCount { get; init; }
    public int ZeroLeading { get; init; }
    public string SchemaVersion { get; init; } = "";
    public string ImportedAt { get; init; } = "";
    public string ImportTotal { get; init; } = "";
}
