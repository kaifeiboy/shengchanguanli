namespace Platform.Modules.DefectHistory;

/// <summary>
/// 每月 2 号 09:00 后自动生成上月全型号不良分析报告（analysis_auto，幂等）。
/// 每小时检查一次：命中（2 号 + ≥9 点 + 上月报告未生成）才执行，其余时间零开销。
/// 报告状态写入 {root}/_analysis/latest.json（JSON，不会被公司加密策略影响）；
/// 报表本身按需生成、流式下发后即删（/analysis/export?month=YYYY-MM），不在磁盘留档。
/// </summary>
public sealed class DefectAnalysisWorker : BackgroundService
{
    private readonly DefectHistoryService _svc;
    private readonly ILogger<DefectAnalysisWorker> _log;

    public DefectAnalysisWorker(DefectHistoryService svc, ILogger<DefectAnalysisWorker> log)
    {
        _svc = svc;
        _log = log;
    }

    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        // 启动时先跑一次（覆盖服务器在 2 号期间重启的情况）
        try { CheckAndRun(); }
        catch (Exception e) { _log.LogError("不良分析定时任务启动检查失败: {msg}", e.Message); }
        try { CheckBackup(); }
        catch (Exception e) { _log.LogError("备份定时任务启动检查失败: {msg}", e.Message); }

        while (!stoppingToken.IsCancellationRequested)
        {
            try { await Task.Delay(TimeSpan.FromHours(1), stoppingToken); }
            catch (OperationCanceledException) { break; }
            try { CheckAndRun(); }
            catch (Exception e) { _log.LogError("不良分析定时任务失败: {msg}", e.Message); }
            try { CheckBackup(); }
            catch (Exception e) { _log.LogError("备份定时任务失败: {msg}", e.Message); }
        }
    }

    /// <summary>备份守护：delta 模式下不再打全库 zip（每次写已由 Python 落增量，全量 base 只留 1 代），
    /// 改为每小时自检「增量链回放 == 实时库」，异常才告警；full 模式沿用旧的补全量备份。
    /// </summary>
    private void CheckBackup()
    {
        if (_svc.DeltaBackupMode)
        {
            var (ok, records, mismatch, err) = _svc.VerifyDeltaInternal();
            if (ok)
                _log.LogInformation("增量备份链自检通过（{n} 条，与实时库逐行一致）", records);
            else
                _log.LogError("增量备份链自检失败：{err}（不一致 {mm} 处，链记录 {n} 条）", err, mismatch, records);
            return;
        }
        var (needed, _newest) = _svc.BackupNeededInternal();
        if (!needed) return;
        var res = _svc.BackupInternal();
        _log.LogInformation("自动补备份不良履历（数据自最新快照后已变更）: backup={f}",
            res.GetType().GetProperty("backup")?.GetValue(res));
    }

    private void CheckAndRun()
    {
        var now = DateTime.Now;
        if (now.Day != 2 || now.Hour < 9) return;   // 仅每月 2 号 09:00 后执行

        var lastMonth = now.AddMonths(-1).ToString("yyyy-MM");
        var (stMonth, _stFile, available) = _svc.AnalysisStatusInternal();
        // 幂等只看「状态已记录且月份匹配」。2026-10-31 起报表不再落盘（落盘必被加密），
        // 因此不能再以 File.Exists(file) 作为完成判据，否则每月 2 号每小时都会重跑一次。
        if (available && stMonth == lastMonth)
        {
            _log.LogInformation("上月（{month}）分析报告已生成，跳过自动生成", lastMonth);
            return;
        }
        var res = _svc.AutoAnalysis();
        _log.LogInformation("自动生成上月不良分析：month={month} file={file} already={already}",
            res.GetType().GetProperty("month")?.GetValue(res),
            res.GetType().GetProperty("file")?.GetValue(res),
            res.GetType().GetProperty("already")?.GetValue(res));
    }
}
