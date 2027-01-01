# 值守镜牢操作与排障手册

## 启动流程

1. 调用 `aalc_get_status` 确认当前 `phase == "idle"`。
2. 调用 `aalc_get_config_summary` 确认 `set_mirror_count`、`hard_mirror` 与当前启用队伍数符合用户预期。
3. 使用 `aalc_start_watchdog(target="mirror", target_rounds=...)` 启动定向镜牢值守。定向模式只运行镜牢，不会误触发日常、狂气换体或完成后关机。

## 异常分级与处置

- **正常推进**：`aalc_get_events` 持续推进楼层或完成局数时不要干预。
- **等待用户或暂停**：`paused` / `waiting_for_user`（例如 HDR 确认弹窗、游戏窗口被切到后台）时只提示用户，不触发重启。
- **底层重连中**：`recovering` 状态由 AALC 内建 `retry_monitor` 处理，外层只观察不抢占。
- **偶发异常退出 (`transient_failure`) 或超时真停滞**：
  1. 拉取 `aalc_get_logs`（最后 60~80 条）与 `aalc_get_latest_frame` 判断停滞画面。
  2. 若属已知可恢复断线/卡画面且未触及熔断预算，按剩余未完成局数重启定向镜牢。
  3. 同一错误签名连续失败 2 次或达到最大恢复次数时立即熔断，汇总证据并提示用户介入。
- **疑似 AALC 缺陷**：例如识别模板失效、界面改版导致死循环，停止盲目重试，转入 [bug-and-pr.md](bug-and-pr.md)。
