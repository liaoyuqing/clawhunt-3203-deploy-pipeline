# 证据索引

本目录是**一次完整本地演练**（2026-12-13）的真实输出，采集后被脱敏：

- 数据库与 Redis 的地址、口令替换为 `<redacted>` / `<pg-password>` / `<redis-password>`；
- Windows 绝对路径替换为 `<workdir>`；
- 每个文件头部有一行注释，说明它对应哪条验收、由哪条命令产生。

汇总文件是 `rehearsal-summary.json`：`results` 是逐项实测值，`failures` 为空数组表示四项验收全部通过。

| 文件 | 对应 |
| --- | --- |
| `ac0-dry-run.log` | 部署脚本 dry-run（只预检，不改动任何东西） |
| `ac1-*.log` / `ac1-*.json` | AC1：压测下的 2 节点滚动部署，k6 与备用压测器两条独立证据 |
| `ac2-*.log` | AC2：锁被占用时第二次部署立即退出并打印持有者 |
| `ac3-*.log` | AC3：健康检查失败 → 停止 → 自动回滚，state 落盘 `rolled_back` |
| `ac4-*.log` | AC4：prod 审批门禁的等待（exit 11）与批准后放行（exit 0） |
| `notify-payloads.log` | 通知只含环境、版本、结果、耗时四个字段 |

`docs/checks/prod-approval-wait.log` 是 AC4 的专门记录：本地未对 GitHub 界面截图，
以这份可复现的门禁状态日志代替，内容与 `ac4-prod-waiting.log` 一致。
