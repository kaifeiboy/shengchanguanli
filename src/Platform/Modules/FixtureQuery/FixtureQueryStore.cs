using System.Globalization;
using System.Text.Json;
using Microsoft.Data.Sqlite;

namespace Platform.Modules.FixtureQuery;

/// <summary>
/// 夹具台账仓储（独立 SQLite 库 fixture.db，与 app.db 完全隔离）。
/// 只做 CREATE TABLE IF NOT EXISTS 幂等建表，绝不导入数据（数据由离线 fq_import.py 灌入）。
/// 所有 SQL 参数化；每个写方法内含事务；写操作串行由 Service 层的 SemaphoreSlim 保证。
/// </summary>
public sealed class FixtureQueryStore
{
    private static readonly int[] SeqCols = { 1, 4, 7, 10 };

    private readonly string _connStr;
    private static readonly object _initLock = new();
    private static bool _initialized;

    public string DbPath { get; }

    public FixtureQueryStore(IConfiguration config)
    {
        DbPath = config["FixtureQuery:DbPath"]
            ?? Path.Combine(Path.GetDirectoryName(config["Database:Path"] ?? "") ?? AppContext.BaseDirectory, "fixture.db");
        var dir = Path.GetDirectoryName(DbPath);
        if (!string.IsNullOrEmpty(dir))
        {
            try { Directory.CreateDirectory(dir); } catch { }
        }
        _connStr = new SqliteConnectionStringBuilder
        {
            DataSource = DbPath,
            Mode = SqliteOpenMode.ReadWriteCreate,
            Cache = SqliteCacheMode.Shared
        }.ToString();
        Initialize();
    }

    /// <summary>每次开新连接；统一 PRAGMA（WAL / busy_timeout / foreign_keys）。</summary>
    public SqliteConnection Open()
    {
        var c = new SqliteConnection(_connStr);
        c.Open();
        using (var pragma = c.CreateCommand())
        {
            pragma.CommandText = "PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000; PRAGMA foreign_keys=ON;";
            pragma.ExecuteNonQuery();
        }
        return c;
    }

    /// <summary>幂等建表 + 索引（PRAGMA 由 Open() 应用）。与 fq_import.py 的 SCHEMA_STATEMENTS 同名同结构。</summary>
    public void Initialize()
    {
        if (_initialized) return;
        lock (_initLock)
        {
            if (_initialized) return;
            using var c = Open();
            using var cmd = c.CreateCommand();
            cmd.CommandText = @"
CREATE TABLE IF NOT EXISTS schema_meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS fixture_record (
  uid TEXT PRIMARY KEY, seq_text TEXT NOT NULL, seq_kind TEXT NOT NULL,
  seq_sort INTEGER NOT NULL, model TEXT NOT NULL DEFAULT '',
  sheet TEXT NOT NULL, sheet_idx INTEGER NOT NULL, section INTEGER NOT NULL,
  section_title TEXT NOT NULL DEFAULT '', grp INTEGER NOT NULL,
  src_row INTEGER NOT NULL, seq_col INTEGER NOT NULL, model_col INTEGER NOT NULL,
  slot TEXT NOT NULL UNIQUE, rev INTEGER NOT NULL DEFAULT 1,
  source TEXT NOT NULL DEFAULT 'import', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_fq_slot ON fixture_record(slot);
CREATE INDEX IF NOT EXISTS ix_fq_order ON fixture_record(sheet_idx, section, grp, src_row);
CREATE INDEX IF NOT EXISTS ix_fq_seq_text ON fixture_record(seq_text);
CREATE INDEX IF NOT EXISTS ix_fq_seq_sort ON fixture_record(seq_sort);
CREATE INDEX IF NOT EXISTS ix_fq_model ON fixture_record(model);
CREATE INDEX IF NOT EXISTS ix_fq_section ON fixture_record(sheet_idx, section);
-- 版式清单：源表每个工作表 × 每个架子分节一条，与「是否有记录」无关。
-- 作用：让「有架子但整段为空」的分节（如打标夹具的 2 号架）在新增时也能被选取。
CREATE TABLE IF NOT EXISTS fixture_section (
  sheet_idx INTEGER NOT NULL, section INTEGER NOT NULL,
  sheet TEXT NOT NULL, title TEXT NOT NULL DEFAULT '',
  row_start INTEGER NOT NULL, row_end INTEGER NOT NULL, slot_total INTEGER NOT NULL,
  PRIMARY KEY (sheet_idx, section)
);
-- 导出模板：源表版式以 BLOB 存在库内（不是磁盘上的 .xlsx），导出只读库、不再碰源文件。
CREATE TABLE IF NOT EXISTS fixture_layout (
  k TEXT PRIMARY KEY, v BLOB NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS change_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, uid TEXT NOT NULL, slot TEXT NOT NULL,
  action TEXT NOT NULL, before_json TEXT NOT NULL DEFAULT '',
  after_json TEXT NOT NULL DEFAULT '', at TEXT NOT NULL, via TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_fq_log_time ON change_log(at DESC);
";
            cmd.ExecuteNonQuery();
            _initialized = true;
        }
    }

    // ---------------- 概览 ----------------

    /// <summary>总数 / sheets / sections / 类型分布 / schema_meta。返回内部强类型载体。</summary>
    public object Meta()
    {
        using var c = Open();
        int total;
        using (var cnt = c.CreateCommand())
        {
            cnt.CommandText = "SELECT COUNT(*) FROM fixture_record";
            total = Convert.ToInt32(cnt.ExecuteScalar() ?? 0);
        }

        var sheets = new List<object>();
        using (var cmd = c.CreateCommand())
        {
            // 版式清单存在时以它为准（含 0 记录的工作表）；否则回退按记录聚合
            cmd.CommandText = @"
SELECT s.sheet_idx, s.sheet,
       (SELECT COUNT(*) FROM fixture_record r WHERE r.sheet_idx = s.sheet_idx) AS n
FROM (SELECT DISTINCT sheet_idx, sheet FROM fixture_section) s ORDER BY s.sheet_idx";
            using var r = cmd.ExecuteReader();
            while (r.Read())
                sheets.Add(new { idx = r.GetInt32(0), name = r.GetString(1), count = r.GetInt32(2) });
        }
        if (sheets.Count == 0)
        {
            using var cmd = c.CreateCommand();
            cmd.CommandText = "SELECT sheet_idx, sheet, COUNT(*) FROM fixture_record GROUP BY sheet_idx, sheet ORDER BY sheet_idx";
            using var r = cmd.ExecuteReader();
            while (r.Read())
                sheets.Add(new { idx = r.GetInt32(0), name = r.GetString(1), count = r.GetInt32(2) });
        }

        var sections = new List<object>();
        using (var cmd = c.CreateCommand())
        {
            // 同上：空分节必须照样列出（count=0），否则前端下拉里没有该架子，新增时无法选取
            cmd.CommandText = @"
SELECT s.sheet, s.sheet_idx, s.section, s.title,
       (SELECT COUNT(*) FROM fixture_record r
         WHERE r.sheet_idx = s.sheet_idx AND r.section = s.section) AS n
FROM fixture_section s ORDER BY s.sheet_idx, s.section";
            using var r = cmd.ExecuteReader();
            while (r.Read())
                sections.Add(new
                {
                    sheet = r.GetString(0), sheetIdx = r.GetInt32(1), section = r.GetInt32(2),
                    title = r.IsDBNull(3) ? "" : r.GetString(3), count = r.GetInt32(4)
                });
        }
        if (sections.Count == 0)
        {
            using var cmd = c.CreateCommand();
            cmd.CommandText = @"SELECT sheet, sheet_idx, section, MAX(section_title), COUNT(*)
                                FROM fixture_record GROUP BY sheet_idx, section ORDER BY sheet_idx, section";
            using var r = cmd.ExecuteReader();
            while (r.Read())
                sections.Add(new
                {
                    sheet = r.GetString(0), sheetIdx = r.GetInt32(1), section = r.GetInt32(2),
                    title = r.IsDBNull(3) ? "" : r.GetString(3), count = r.GetInt32(4)
                });
        }

        int nInt = 0, nStr = 0, nZero = 0;
        using (var cmd = c.CreateCommand())
        {
            cmd.CommandText = "SELECT seq_kind, seq_text FROM fixture_record";
            using var r = cmd.ExecuteReader();
            while (r.Read())
            {
                var kind = r.GetString(0);
                var st = r.GetString(1);
                if (kind == "str")
                {
                    nStr++;
                    if (st.Length > 1 && st[0] == '0' && st.All(char.IsDigit)) nZero++;
                }
                else nInt++;
            }
        }

        var meta = new Dictionary<string, string>();
        using (var cmd = c.CreateCommand())
        {
            cmd.CommandText = "SELECT k, v FROM schema_meta";
            using var r = cmd.ExecuteReader();
            while (r.Read()) meta[r.GetString(0)] = r.GetString(1);
        }

        return new FixtureQueryMeta
        {
            Total = total,
            Sheets = sheets,
            Sections = sections,
            IntCount = nInt,
            StrCount = nStr,
            ZeroLeading = nZero,
            SchemaVersion = meta.GetValueOrDefault("schema_version", ""),
            ImportedAt = meta.GetValueOrDefault("imported_at", ""),
            ImportTotal = meta.GetValueOrDefault("import_total", "")
        };
    }

    // ---------------- 查询 ----------------

    /// <summary>分页查询。kw 为统一搜索词（序号 OR 型号）；match='exact' 用相等否则 LIKE；sort/order 走白名单；SQL 全参数化。</summary>
    public (int total, List<FixtureRecordDto> items) Query(
        string? kw, string? seq, string? model, string match, string? sheet, int? section, int? group,
        string sort, string order, int page, int size)
    {
        size = Math.Clamp(size, 1, 500);
        if (page < 1) page = 1;

        bool exact = string.Equals(match, "exact", StringComparison.OrdinalIgnoreCase);
        var where = new List<string>();
        var ps = new List<(string name, object value)>();

        // 统一搜索：一个输入框同时命中「序号」或「型号」。
        // 型号在源表里含内对齐空格，故对 model 去空格后再匹配，用户输入不带空格也能命中。
        if (!string.IsNullOrWhiteSpace(kw))
        {
            string k = kw!.Trim();
            string kn = new string(k.Where(c => !char.IsWhiteSpace(c)).ToArray());
            where.Add(exact
                ? "(seq_text = @kw OR REPLACE(model, ' ', '') = @kwn)"
                : "(seq_text LIKE @kw OR REPLACE(model, ' ', '') LIKE @kwn)");
            ps.Add(("@kw", exact ? k : "%" + k + "%"));
            ps.Add(("@kwn", exact ? kn : "%" + kn + "%"));
        }
        if (!string.IsNullOrWhiteSpace(seq))
        {
            where.Add(exact ? "seq_text = @seq" : "seq_text LIKE @seq");
            ps.Add(("@seq", exact ? seq! : "%" + seq + "%"));
        }
        if (!string.IsNullOrWhiteSpace(model))
        {
            where.Add(exact ? "model = @model" : "model LIKE @model");
            ps.Add(("@model", exact ? model! : "%" + model + "%"));
        }
        if (!string.IsNullOrWhiteSpace(sheet))
        {
            where.Add("sheet = @sheet");
            ps.Add(("@sheet", sheet!));
        }
        if (section.HasValue) { where.Add("section = @section"); ps.Add(("@section", section.Value)); }
        if (group.HasValue) { where.Add("grp = @grp"); ps.Add(("@grp", group.Value)); }

        string whereSql = where.Count > 0 ? " WHERE " + string.Join(" AND ", where) : "";
        string dir = string.Equals(order, "desc", StringComparison.OrdinalIgnoreCase) ? "DESC" : "ASC";
        string orderBy = sort switch
        {
            "model" => $"model {dir}, uid",
            "sheet" => $"sheet_idx {dir}, section {dir}, grp {dir}, src_row {dir}",
            _ => $"seq_sort {dir}, seq_text {dir}, uid"
        };

        using var c = Open();
        int total;
        using (var cnt = c.CreateCommand())
        {
            cnt.CommandText = "SELECT COUNT(*) FROM fixture_record" + whereSql;
            foreach (var p in ps) cnt.Parameters.AddWithValue(p.name, p.value);
            total = Convert.ToInt32(cnt.ExecuteScalar() ?? 0);
        }

        var items = new List<FixtureRecordDto>();
        using (var cmd = c.CreateCommand())
        {
            cmd.CommandText = @"SELECT uid, seq_text, seq_kind, model, sheet, sheet_idx, section,
                                       section_title, grp, src_row, rev
                                FROM fixture_record" + whereSql +
                              " ORDER BY " + orderBy + " LIMIT @size OFFSET @off";
            foreach (var p in ps) cmd.Parameters.AddWithValue(p.name, p.value);
            cmd.Parameters.AddWithValue("@size", size);
            cmd.Parameters.AddWithValue("@off", (page - 1) * size);
            using var r = cmd.ExecuteReader();
            while (r.Read()) items.Add(ReadDto(r));
        }
        return (total, items);
    }

    /// <summary>
    /// 按序号精确查找已有记录，仅供「新增录入」的重复判断使用（不改变新增主流程）。
    /// 若同一序号存在多条（历史数据里当前为 0 组重复），优先返回已填内容的一条，
    /// 避免把有内容的记录误判为空白记录而直接覆盖。
    /// </summary>
    public FixtureRecordDto? FindBySeq(string seq)
    {
        using var c = Open();
        using var q = c.CreateCommand();
        q.CommandText = @"SELECT uid, seq_text, seq_kind, model, sheet, sheet_idx, section,
                                 section_title, grp, src_row, rev
                          FROM fixture_record
                          WHERE seq_text = @seq
                          ORDER BY CASE WHEN TRIM(model) <> '' THEN 0 ELSE 1 END,
                                   sheet_idx, section, grp, src_row
                          LIMIT 1";
        q.Parameters.AddWithValue("@seq", seq);
        using var r = q.ExecuteReader();
        if (!r.Read()) return null;
        return new FixtureRecordDto
        {
            Uid = r.GetString(0), Seq = r.GetString(1), SeqKind = r.GetString(2),
            Model = r.GetString(3), Sheet = r.GetString(4), SheetIdx = r.GetInt32(5),
            Section = r.GetInt32(6), SectionTitle = r.GetString(7), Group = r.GetInt32(8),
            SrcRow = r.GetInt32(9), Rev = r.GetInt32(10)
        };
    }

    // ---------------- 写 ----------------

    /// <summary>新增：在 (sheet,section) 的 52 个版式槽位里取第一个空位写入，source='manual'。</summary>
    public FixtureRecordDto Add(string sheet, int section, string seq, string model, string via)
    {
        using var c = Open();
        using var tx = c.BeginTransaction();

        var known = KnownSheets(c, tx);
        if (known.Count == 0)
            throw new FixtureQueryException("台账尚未初始化或没有可用工作表，请先完成数据导入", "not_initialized");
        int si = -1;
        foreach (var k in known) if (k.name == sheet) { si = k.idx; break; }
        if (si < 0)
            throw new FixtureQueryException("工作表名称不在已知范围内，请从列表中选择", "invalid_sheet");
        if (section < 1 || section > 3)
            throw new FixtureQueryException("分节编号必须为 1 到 3", "invalid_section");
        // 版式清单已建立时校验「该工作表确实有这个架子分节」；清单为空则放行（fail-open，不阻塞老库）
        EnsureSectionExists(c, tx, si, section);

        string kind = InferSeqKind(seq);
        EnsureSeqForKind(seq, kind);
        long sort = ComputeSeqSort(seq, kind);

        var used = new HashSet<string>();
        using (var q = c.CreateCommand())
        {
            q.Transaction = tx;
            q.CommandText = "SELECT slot FROM fixture_record WHERE sheet_idx=@si AND section=@sec";
            q.Parameters.AddWithValue("@si", si);
            q.Parameters.AddWithValue("@sec", section);
            using var r = q.ExecuteReader();
            while (r.Read()) used.Add(r.GetString(0));
        }

        var (r0, r1) = SectionRows(section);
        int freeGrp = 0, freeRow = 0;
        string? freeSlot = null;
        for (int grp = 1; grp <= 4 && freeSlot == null; grp++)
        {
            for (int row = r0; row <= r1; row++)
            {
                string slot = SlotOf(si, section, grp, row);
                if (!used.Contains(slot))
                {
                    freeGrp = grp; freeRow = row; freeSlot = slot;
                    break;
                }
            }
        }
        if (freeSlot == null)
            throw new FixtureQueryException(
                "该分节的 52 个位置已全部占满，无法新增；请先删除不再使用的记录，或联系管理员扩展版式",
                "slot_full");

        // 分节标题：优先版式清单（空架分节也有标题），再退回本段已有记录里的标题
        string title = SectionTitle(c, tx, si, section);

        string uid = "fq-" + Guid.NewGuid().ToString("N")[..12];
        string now = NowText();
        int seqCol = SeqCols[freeGrp - 1];
        int modelCol = seqCol + 1;
        using (var ins = c.CreateCommand())
        {
            ins.Transaction = tx;
            ins.CommandText = @"INSERT INTO fixture_record
                (uid, seq_text, seq_kind, seq_sort, model, sheet, sheet_idx, section, section_title,
                 grp, src_row, seq_col, model_col, slot, rev, source, created_at, updated_at)
                VALUES (@uid, @seq, @kind, @sort, @model, @sheet, @si, @sec, @title,
                        @grp, @row, @sc, @mc, @slot, 1, 'manual', @now, @now)";
            ins.Parameters.AddWithValue("@uid", uid);
            ins.Parameters.AddWithValue("@seq", seq);
            ins.Parameters.AddWithValue("@kind", kind);
            ins.Parameters.AddWithValue("@sort", sort);
            ins.Parameters.AddWithValue("@model", model);
            ins.Parameters.AddWithValue("@sheet", sheet);
            ins.Parameters.AddWithValue("@si", si);
            ins.Parameters.AddWithValue("@sec", section);
            ins.Parameters.AddWithValue("@title", title);
            ins.Parameters.AddWithValue("@grp", freeGrp);
            ins.Parameters.AddWithValue("@row", freeRow);
            ins.Parameters.AddWithValue("@sc", seqCol);
            ins.Parameters.AddWithValue("@mc", modelCol);
            ins.Parameters.AddWithValue("@slot", freeSlot);
            ins.Parameters.AddWithValue("@now", now);
            ins.ExecuteNonQuery();
        }

        var dto = new FixtureRecordDto
        {
            Uid = uid, Seq = seq, SeqKind = kind, Model = model, Sheet = sheet,
            SheetIdx = si, Section = section, SectionTitle = title,
            Group = freeGrp, SrcRow = freeRow, Rev = 1
        };
        Log(c, tx, uid, freeSlot, "add", "", RecJson(dto, freeSlot), now, via);
        tx.Commit();
        return dto;
    }

    /// <summary>乐观锁更新：rev 不匹配即冲突；写 change_log。</summary>
    public FixtureRecordDto Update(string uid, int rev, string seq, string model, string via)
    {
        using var c = Open();
        using var tx = c.BeginTransaction();
        var (before, slot) = ReadFull(c, tx, uid);
        if (before == null)
            throw new FixtureQueryException("该记录已被其他人修改，请刷新后重试", "conflict");

        string kind = InferSeqKind(seq);
        EnsureSeqForKind(seq, kind);
        long sort = ComputeSeqSort(seq, kind);
        string now = NowText();

        using (var up = c.CreateCommand())
        {
            up.Transaction = tx;
            up.CommandText = @"UPDATE fixture_record
                SET seq_text=@seq, seq_kind=@kind, seq_sort=@sort, model=@model,
                    rev=rev+1, updated_at=@now
                WHERE uid=@uid AND rev=@rev";
            up.Parameters.AddWithValue("@seq", seq);
            up.Parameters.AddWithValue("@kind", kind);
            up.Parameters.AddWithValue("@sort", sort);
            up.Parameters.AddWithValue("@model", model);
            up.Parameters.AddWithValue("@now", now);
            up.Parameters.AddWithValue("@uid", uid);
            up.Parameters.AddWithValue("@rev", rev);
            if (up.ExecuteNonQuery() == 0)
                throw new FixtureQueryException("该记录已被其他人修改，请刷新后重试", "conflict");
        }

        var after = new FixtureRecordDto
        {
            Uid = before.Uid, Seq = seq, SeqKind = kind, Model = model, Sheet = before.Sheet,
            SheetIdx = before.SheetIdx, Section = before.Section, SectionTitle = before.SectionTitle,
            Group = before.Group, SrcRow = before.SrcRow, Rev = rev + 1
        };
        Log(c, tx, uid, slot, "update", RecJson(before, slot), RecJson(after, slot), now, via);
        tx.Commit();
        return after;
    }

    /// <summary>乐观锁删除：rev 不匹配即冲突；change_log 的 before_json 含旧值。</summary>
    public bool Delete(string uid, int rev, string via)
    {
        using var c = Open();
        using var tx = c.BeginTransaction();
        var (before, slot) = ReadFull(c, tx, uid);
        using (var del = c.CreateCommand())
        {
            del.Transaction = tx;
            del.CommandText = "DELETE FROM fixture_record WHERE uid=@uid AND rev=@rev";
            del.Parameters.AddWithValue("@uid", uid);
            del.Parameters.AddWithValue("@rev", rev);
            if (del.ExecuteNonQuery() == 0)
                throw new FixtureQueryException("该记录已被其他人修改，请刷新后重试", "conflict");
        }
        Log(c, tx, uid, slot, "delete", before == null ? "" : RecJson(before, slot), "", NowText(), via);
        tx.Commit();
        return true;
    }

    // ---------------- 导出取数 ----------------

    /// <summary>
    /// 库内导出模板（源表版式的 xlsx 字节，导入/补录时一次性写入）。
    /// 导出不再读源表文件：源表常被办公软件独占或被系统强制加密，只有库内副本才稳定可用。
    /// 返回 null 表示尚未初始化。
    /// </summary>
    public byte[]? ExportTemplate()
    {
        using var c = Open();
        using var cmd = c.CreateCommand();
        cmd.CommandText = "SELECT v FROM fixture_layout WHERE k='xlsx_template'";
        var v = cmd.ExecuteScalar();
        if (v == null || v == DBNull.Value) return null;
        var bytes = (byte[])v;
        return bytes.Length == 0 ? null : bytes;
    }

    /// <summary>全量最新记录（恒全量，不受 query 筛选影响）；字段名严格对齐 fq_export.py 的 build_expected。</summary>
    public List<object> ExportAll()
    {
        var list = new List<object>();
        using var c = Open();
        using var cmd = c.CreateCommand();
        cmd.CommandText = "SELECT sheet_idx, section, grp, src_row, seq_text, seq_kind, model FROM fixture_record";
        using var r = cmd.ExecuteReader();
        while (r.Read())
        {
            list.Add(new
            {
                sheet_idx = r.GetInt32(0), section = r.GetInt32(1), grp = r.GetInt32(2),
                src_row = r.GetInt32(3), seq_text = r.GetString(4), seq_kind = r.GetString(5),
                model = r.GetString(6)
            });
        }
        return list;
    }

    // ---------------- 内部助手 ----------------

    private static string SlotOf(int si, int sec, int grp, int row) =>
        $"s{si:00}_c{sec}_g{grp}_r{row:00}";

    /// <summary>版式清单里是否存在该 (工作表, 分节)；清单为空时视为通过（fail-open，兼容未打清单的老库）。</summary>
    private static void EnsureSectionExists(SqliteConnection c, SqliteTransaction tx, int si, int sec)
    {
        int manifest;
        using (var q = c.CreateCommand())
        {
            q.Transaction = tx;
            q.CommandText = "SELECT COUNT(*) FROM fixture_section";
            manifest = Convert.ToInt32(q.ExecuteScalar() ?? 0);
        }
        if (manifest == 0) return;

        using (var q = c.CreateCommand())
        {
            q.Transaction = tx;
            q.CommandText = "SELECT COUNT(*) FROM fixture_section WHERE sheet_idx=@si AND section=@sec";
            q.Parameters.AddWithValue("@si", si);
            q.Parameters.AddWithValue("@sec", sec);
            if (Convert.ToInt32(q.ExecuteScalar() ?? 0) == 0)
                throw new FixtureQueryException(
                    "该工作表下没有这个架子分节，请从列表中选择", "invalid_section");
        }
    }

    /// <summary>分节标题：优先版式清单（空架分节也有标题），再退回本段已有记录里的非空标题。</summary>
    private static string SectionTitle(SqliteConnection c, SqliteTransaction tx, int si, int sec)
    {
        using (var q = c.CreateCommand())
        {
            q.Transaction = tx;
            q.CommandText = "SELECT title FROM fixture_section WHERE sheet_idx=@si AND section=@sec";
            q.Parameters.AddWithValue("@si", si);
            q.Parameters.AddWithValue("@sec", sec);
            var v = q.ExecuteScalar();
            if (v != null && v != DBNull.Value && !string.IsNullOrWhiteSpace(v.ToString()))
                return v.ToString() ?? "";
        }
        using (var q = c.CreateCommand())
        {
            q.Transaction = tx;
            q.CommandText = @"SELECT section_title FROM fixture_record
                              WHERE sheet_idx=@si AND section=@sec AND section_title<>'' LIMIT 1";
            q.Parameters.AddWithValue("@si", si);
            q.Parameters.AddWithValue("@sec", sec);
            var v = q.ExecuteScalar();
            return (v == null || v == DBNull.Value) ? "" : (v.ToString() ?? "");
        }
    }

    private static (int r0, int r1) SectionRows(int section) => section switch
    {
        1 => (7, 19),
        2 => (24, 36),
        _ => (41, 53)
    };

    /// <summary>
    /// 序号类型由序号文本自动推导，不再让录入者选择：
    /// 带前导零的数字串、或含非数字字符 → "str"（导出按文本原样写回，保住 0001）；
    /// 其余纯数字 → "int"。与 fq_import.py 依 Excel 单元格类型得到的现存 788 条记录 100% 一致
    /// （694 条 int 均无前导零、94 条 str 全部以 0 开头，推导零例外）。
    /// </summary>
    private static string InferSeqKind(string seq)
    {
        if (string.IsNullOrEmpty(seq)) return "int";
        bool asciiDigits = seq.All(c => c >= '0' && c <= '9');
        bool leadingZero = seq.Length > 1 && seq[0] == '0' && asciiDigits;
        return (asciiDigits && !leadingZero) ? "int" : "str";
    }

    /// <summary>int 型序号必须是数字，否则 fq_export.py 的 int(seq_text) 会毁掉整次导出。</summary>
    private static void EnsureSeqForKind(string seq, string kind)
    {
        if (kind == "int" && !long.TryParse(seq, NumberStyles.Integer, CultureInfo.InvariantCulture, out _))
            throw new FixtureQueryException("整数型序号必须为数字", "invalid_seq");
    }

    /// <summary>seq_sort：int 取数值；str 取去前导零后的数值，非数字记 0（与 fq_import.py 一致）。</summary>
    private static long ComputeSeqSort(string seqText, string seqKind)
    {
        if (seqKind == "str")
            return seqText.Length > 0 && seqText.All(char.IsDigit)
                   && long.TryParse(seqText, NumberStyles.None, CultureInfo.InvariantCulture, out long v) ? v : 0;
        return long.TryParse(seqText, NumberStyles.Integer, CultureInfo.InvariantCulture, out long vi) ? vi : 0;
    }

    private static string NowText() => DateTime.Now.ToString("s", CultureInfo.InvariantCulture);

    private static FixtureRecordDto ReadDto(SqliteDataReader r) => new()
    {
        Uid = r.GetString(0), Seq = r.GetString(1), SeqKind = r.GetString(2),
        Model = r.GetString(3), Sheet = r.GetString(4), SheetIdx = r.GetInt32(5),
        Section = r.GetInt32(6), SectionTitle = r.GetString(7), Group = r.GetInt32(8),
        SrcRow = r.GetInt32(9), Rev = r.GetInt32(10)
    };

    /// <summary>按 uid 读完整记录（含 slot），不存在返回 (null, "")。</summary>
    private static (FixtureRecordDto? dto, string slot) ReadFull(SqliteConnection c, SqliteTransaction tx, string uid)
    {
        using var q = c.CreateCommand();
        q.Transaction = tx;
        q.CommandText = @"SELECT uid, seq_text, seq_kind, model, sheet, sheet_idx, section,
                                 section_title, grp, src_row, rev, slot
                          FROM fixture_record WHERE uid=@uid";
        q.Parameters.AddWithValue("@uid", uid);
        using var r = q.ExecuteReader();
        if (!r.Read()) return (null, "");
        var dto = new FixtureRecordDto
        {
            Uid = r.GetString(0), Seq = r.GetString(1), SeqKind = r.GetString(2),
            Model = r.GetString(3), Sheet = r.GetString(4), SheetIdx = r.GetInt32(5),
            Section = r.GetInt32(6), SectionTitle = r.GetString(7), Group = r.GetInt32(8),
            SrcRow = r.GetInt32(9), Rev = r.GetInt32(10)
        };
        return (dto, r.GetString(11));
    }

    /// <summary>
    /// 已知工作表（含 sheet_idx）：优先取版式清单（含暂无任何记录的工作表），
    /// 其次取库中 DISTINCT，最后尝试 schema_meta 里的 sheet 名单兜底。
    /// </summary>
    private static List<(int idx, string name)> KnownSheets(SqliteConnection c, SqliteTransaction tx)
    {
        var list = new List<(int, string)>();
        using (var q = c.CreateCommand())
        {
            q.Transaction = tx;
            q.CommandText = "SELECT DISTINCT sheet_idx, sheet FROM fixture_section ORDER BY sheet_idx";
            using var r = q.ExecuteReader();
            while (r.Read()) list.Add((r.GetInt32(0), r.GetString(1)));
        }
        if (list.Count > 0) return list;

        using (var q = c.CreateCommand())
        {
            q.Transaction = tx;
            q.CommandText = "SELECT DISTINCT sheet_idx, sheet FROM fixture_record ORDER BY sheet_idx";
            using var r = q.ExecuteReader();
            while (r.Read()) list.Add((r.GetInt32(0), r.GetString(1)));
        }
        if (list.Count > 0) return list;

        using (var q = c.CreateCommand())
        {
            q.Transaction = tx;
            q.CommandText = "SELECT v FROM schema_meta WHERE k IN ('sheets','sheet_names','import_sheets')";
            var v = q.ExecuteScalar();
            if (v != null && v != DBNull.Value)
            {
                try
                {
                    using var doc = JsonDocument.Parse(v.ToString() ?? "");
                    if (doc.RootElement.ValueKind == JsonValueKind.Array)
                    {
                        int i = 0;
                        foreach (var el in doc.RootElement.EnumerateArray())
                        {
                            if (el.ValueKind == JsonValueKind.String) list.Add((i, el.GetString() ?? ""));
                            i++;
                        }
                    }
                }
                catch { /* 非 JSON 名单则忽略，由调用方给出中文提示 */ }
            }
        }
        return list;
    }

    private static string RecJson(FixtureRecordDto r, string slot) =>
        JsonSerializer.Serialize(new
        {
            uid = r.Uid, slot, seq_text = r.Seq, seq_kind = r.SeqKind, model = r.Model,
            sheet = r.Sheet, sheet_idx = r.SheetIdx, section = r.Section,
            section_title = r.SectionTitle, grp = r.Group, src_row = r.SrcRow, rev = r.Rev
        });

    private static void Log(SqliteConnection c, SqliteTransaction tx, string uid, string slot,
                            string action, string before, string after, string at, string via)
    {
        using var cmd = c.CreateCommand();
        cmd.Transaction = tx;
        cmd.CommandText = @"INSERT INTO change_log(uid, slot, action, before_json, after_json, at, via)
                            VALUES (@uid, @slot, @action, @before, @after, @at, @via)";
        cmd.Parameters.AddWithValue("@uid", uid);
        cmd.Parameters.AddWithValue("@slot", slot);
        cmd.Parameters.AddWithValue("@action", action);
        cmd.Parameters.AddWithValue("@before", before);
        cmd.Parameters.AddWithValue("@after", after);
        cmd.Parameters.AddWithValue("@at", at);
        cmd.Parameters.AddWithValue("@via", via);
        cmd.ExecuteNonQuery();
    }
}
