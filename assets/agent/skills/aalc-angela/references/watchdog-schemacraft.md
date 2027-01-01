# 值守图式构筑操作与排障手册

## 启动流程

1. 调用 `aalc_get_status` 确认 `phase == "idle"`（图式构筑与主任务互斥，不可并行）。
2. 调用 `aalc_start_watchdog(target="schemacraft")` 启动值守。

## 退出原因判断

- `limit_reached`：图式构筑已达本周通行证经验上限，或连续两局未获得经验保护触发。**属于正常结束，禁止重启。**
- `user_cancelled`：用户手动点停止或关闭。**禁止重启。**
- `waiting_for_user`：前台模式等待游戏窗口切回前台。只提醒用户，不计入停滞超时。
- `transient_failure`：如游戏窗口短暂失连、超时卡在结算/选奖励页。先拉日志与最新帧确认原因，再在预算内重启；连续两次同类卡死立即熔断，转入诊断报 bug。
