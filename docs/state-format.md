# 部署状态文件格式（`ops/deploy/state/{env}.json`）

每次部署在迁移前写入，迁移后、失败、回滚时各更新一次。文件是单环境单文件，`env` 取值为 `test` / `prod`。
写入使用「临时文件 + os.replace」的原子替换，读者不会看到半个 JSON。

## 字段

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `env` | string | 环境名，与文件名一致（`test` / `prod`） |
| `deploy_id` | string | 本次部署唯一 ID，格式 `YYYYMMDDTHHMMSSZ-<pid>` |
| `previous_tag` | string | 部署前的镜像标签，回滚目标 |
| `current_tag` | string | 本次要部署（迁移阶段已写）与最终运行的镜像标签 |
| `alembic_revision` | string | 迁移完成后的 `alembic heads` revision；迁移前写上一次的值 |
| `migration_reversible` | boolean | 本次待执行迁移是否可逆（每个 pending 迁移都有非空 downgrade） |
| `actor` | string | 触发人账号（`DEPLOY_ACTOR`，默认 `deployer`；工作流中为 `github.actor`） |
| `started_at` | string (ISO-8601 UTC) | 本次部署开始时间 |
| `updated_at` | string (ISO-8601 UTC) | 本文件最后一次写入时间 |
| `result` | string | `in_progress` / `success` / `failed` / `rolled_back` / `rollback_failed` |
| `finished_at` | string (ISO-8601 UTC) | 结束时间（成功、失败、回滚时写入） |
| `backup` | object | `{ref, method}`：备份引用（备份 schema 名或 dump 路径）与备份方式 |
| `lock` | object | `{holder, ttl_seconds}`：持有本次部署锁的账号与锁 TTL |
| `rollback_tag` | string 或 null | 回滚后实际恢复到的标签（仅回滚时写入） |

必填键（缺失即拒绝写入并返回 2）：`env`、`deploy_id`、`previous_tag`、`current_tag`、`alembic_revision`、
`migration_reversible`、`actor`、`started_at`、`updated_at`、`result`。

## 示例（test 环境一次成功的滚动发布）

```json
{
  "env": "test",
  "deploy_id": "20261213T230929Z-571",
  "previous_tag": "v1.0.0",
  "current_tag": "v1.1.0",
  "alembic_revision": "0003",
  "migration_reversible": true,
  "actor": "release-bot",
  "started_at": "2026-12-13T23:09:29Z",
  "updated_at": "2026-12-13T23:11:02Z",
  "result": "success",
  "finished_at": "2026-12-13T23:11:02Z",
  "backup": {"ref": "dg_bk_test_20261213t230929z", "method": "schema-snapshot"},
  "lock": {"holder": "release-bot", "ttl_seconds": 1800}
}
```

## 读取与写入

- 读：`python ops/deploy/lib/ops.py state show --dir ops/deploy/state --env test`
- 写：`python ops/deploy/lib/ops.py state write --dir ops/deploy/state --env test ...`（`deploy.sh` 在
  迁移前、迁移后、成功收尾时各调用一次；`rollback.sh` 在回滚完成时写 `result=rolled_back`）

回滚只依赖本文件的 `previous_tag`：文件缺失或 `previous_tag` 为空时回滚以 2 退出，不会猜测上一版本。
