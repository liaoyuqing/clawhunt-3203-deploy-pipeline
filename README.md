# 会员空间平台 · 部署流水线（迁移前置 / 滚动发布 / 健康检查门禁）

本仓库是【S2-INFRA-028】的交付代码：一个可本地一键复现的最小平台（FastAPI 只读 API + Alembic 迁移 + 两节点 + 负载均衡），
用来承载部署脚本、GitHub Actions 工作流和四项验收条件的实测证据。全部业务数据均为虚构演示数据。

## 1. 目录结构

| 路径 | 作用 |
| --- | --- |
| `ops/deploy/deploy.sh` | 部署主脚本：预检 → 状态 → 备份 → 迁移 → 逐节点滚动 → 冒烟 → 通知，失败自动回滚 |
| `ops/deploy/rollback.sh` | 回滚脚本：按 `state/{env}.json` 的 `previous_tag` 恢复节点，恢复负载均衡 |
| `ops/deploy/lib/ops.py` | 运维原子命令：锁、状态、镜像、迁移守卫、备份、健康门禁、冒烟、LB、通知 |
| `ops/deploy/lib/node.py` | 单节点命令：pull / up / stop / migrate（compose 传输或本地进程传输） |
| `ops/deploy/lib/gate.py` | prod 审批门禁的脚本侧孪生：无审批记录时以 11 退出并输出 waiting 状态 |
| `ops/deploy/config/targets/*.json` | 环境目标配置（节点、LB、迁移节点、健康门禁参数、冒烟配置） |
| `ops/deploy/config/smoke.json` | 冒烟接口清单：5 个只读接口，全部 2xx 才通过 |
| `ops/deploy/config/image-index.json` | 本地演练用的镜像标签 fixture（真实环境走 `docker manifest inspect`） |
| `ops/deploy/compose/docker-compose.yml` | 单节点容器编排，镜像标签由部署脚本注入 |
| `.github/workflows/deploy.yml` | workflow_dispatch（env / image_tag），prod 经 GitHub Environments 审批 |
| `ops/deploy/state/{env}.json` | 部署状态文件，格式见 [docs/state-format.md](docs/state-format.md) |
| `ops/deploy/rehearsal/` | 本地演练：两节点、LB 模拟器、压测器、四项验收驱动器 |
| `alembic/versions/` | 迁移脚本（0001 初始表、0002/0003 只加不删的增量） |
| `app/` | 只读 API（`/healthz`、`/readyz` 与 5 个只读接口） |
| `tests/` | 门禁单测（锁、状态、迁移守卫、健康、冒烟、审批门禁、通知字段） |

## 2. 运行环境

- Python 3.11（实测 3.11.9）
- PostgreSQL 16（`dazi_test16` 实例实测 16.16），Redis 7.2
- 真实节点上用 Docker + Docker Compose v2；本地演练用进程传输，不要求 Docker
- 依赖版本见 `requirements.txt`（fastapi 0.115.6 / SQLAlchemy 2.0.36 / alembic 1.14.0 / psycopg 3.2.3 / redis 8.2.0 / uvicorn 0.32.1）

全部配置与凭据只从环境变量读取，仓库内不出现口令。部署脚本打印的 DSN 一律掩码。

## 3. 本地一键复现（四项验收）

```bash
python -m pip install -r requirements.txt

# 数据库与缓存：用自己的库和 schema，演练结束会删除该 schema
export DATABASE_URL='postgresql+psycopg://<user>:<password>@<host>:<port>/<db>'
export REDIS_URL='redis://:<password>@<host>:6379/5'
export APP_DB_SCHEMA=dg_rehearsal_3203

python ops/deploy/rehearsal/rehearsal.py \
  --repo-root . --evidence-dir evidence --state-dir state --log-dir logs \
  --schema dg_rehearsal_3203 --python "$(command -v python)" --bash "$(command -v bash)"
```

演练会：建独立 schema → 迁移 → 造演示数据 → 起两节点与 LB → 压测下滚动发布（AC1）→ 锁冲突（AC2）→
健康失败自动回滚（AC3）→ prod 审批等待（AC4）→ 收尾清理；每个命令的输入、输出与退出码写入 `evidence/`，
汇总在 `evidence/rehearsal-summary.json`。

单测：`python -m pytest -q tests`

## 4. 单次部署

```bash
ops/deploy/deploy.sh --env test --image-tag v1.1.0          # 正常部署
ops/deploy/deploy.sh --env test --image-tag v1.1.0 --dry-run # 只打印计划
```

必备环境变量：`DATABASE_URL`、`REDIS_URL`、`APP_DB_SCHEMA`、`DEPLOY_PYTHON`（节点上的 python）；
目标地址默认值见 `ops/deploy/config/targets/*.json`，可用 `TEST_LB_BASE_URL`、`TEST_NODE_A_URL` 等覆盖。

退出码：

| 码 | 含义 |
| --- | --- |
| 0 | 成功 |
| 2 | 参数或配置错误 |
| 3 | 部署锁被占用（立即退出并打印锁持有者） |
| 4 | 镜像标签不存在 |
| 5 | 备份失败（不会开始迁移） |
| 6 | 迁移守卫拦截（存在非只加迁移） |
| 7 | 健康检查门禁失败（触发自动回滚） |
| 8 | 冒烟失败（触发自动回滚） |
| 9 | 节点命令失败 |
| 11 | prod 等待审批 |
| 12 | 目标环境部署前不健康 |

## 5. 流程要点

1. **预检**：镜像标签存在性、目标环境健康、Redis 锁 `deploy:lock:{env}`（TTL 1800 秒，值为持有者 JSON）。
   锁已存在时第二个部署在 1 秒内以 3 退出，并打印 `lock holder: holder=... deploy_id=... started_at=...`。
2. **状态**：迁移前先写 `state/{env}.json`（previous_tag/current_tag/alembic_revision/migration_reversible/触发人/时间），
   迁移后再写一次真实 revision，失败与回滚也会落盘。
3. **迁移前置**：先做一次可验证的备份（`schema-snapshot`：逐表 `CREATE TABLE AS` 到备份 schema 并比对行数；
   可切换 `BACKUP_METHOD=pg-dump`），再由迁移节点用新镜像执行 `alembic upgrade head`；迁移守卫拒绝 `drop_*`
   与破坏性 `alter_column`，只允许只加不删。
4. **滚动发布**：逐节点摘流 → 排空 30 秒 → `pull` + `up -d` → `/healthz` 与 `/readyz`（查 DB 与 Redis）连续 3 次成功 → 挂回。
5. **冒烟**：按 `config/smoke.json` 调用 5 个只读接口，全部 2xx 才算成功。
6. **失败**：任一步失败立即停止，`deploy.sh` 调用 `rollback.sh` 恢复上一版本并落盘 `result=rolled_back`；
   回滚完成后用同一次部署的 holder + deploy_id 释放自己持有的锁（别人的锁不动），失败后可立即重试。
7. **通知**：只推送环境、版本、结果、耗时四个字段到 `DEPLOY_NOTIFY_WEBHOOK`。

## 6. GitHub Actions 与 prod 审批

`.github/workflows/deploy.yml` 使用 `workflow_dispatch`，输入 `env`（test/prod）与 `image_tag`；
job 绑定 `environment: ${{ inputs.env }}`，在仓库 Settings → Environments → `prod` 配置 Required reviewers 后，
未批准时 job 停在 Waiting for approval，批准后才执行部署。工作流只读仓库，凭据全部来自 Environment secrets。

prod 的审批等待有两份可复现证据：`docs/checks/prod-approval-wait.log`（脚本门禁的状态日志）与
`docs/checks/github-prod-run-waiting.json`（平台侧记录：`workflow_dispatch` 触发的 run 49180881855 被
`prod` 环境保护规则挡住，`status=waiting`，`pending_deployments[0].environment=prod`，未跑任何 step）。
本仓库未截 GitHub 界面截图，以这两份状态记录代替，交付正文与复核单均如实说明。

工作流在 prod 分支上先用 `DEPLOY_ID` 固定本次 run 的部署号，再把 GitHub Environment 的批准结果写成一条
`ops/deploy/state/prod-approval.json` 审批记录，交给 `gate.py` 校验；这样平台门禁与脚本门禁对同一次部署
给出同一个结论，不会出现「平台放行、脚本仍等待」的分裂状态。

## 7. 实测结果（2026-12-13 一次完整演练）

| 验收 | 实测值 | 证据 |
| --- | --- | --- |
| AC1 test 滚动部署 | 部署 exit 0；迁移 0002→0003；两节点各出流约 36.5 秒 | [docs/evidence/ac1-deploy.log](docs/evidence/ac1-deploy.log) |
| AC1 压测无 5xx | k6 1992 请求 / http_5xx=0 / 失败率 0.00% / p95 420ms；备用压测器 973 请求全 200、0 个 5xx | [docs/evidence/ac1-k6-summary.json](docs/evidence/ac1-k6-summary.json)、[ac1-loadtest.json](docs/evidence/ac1-loadtest.json) |
| AC2 锁冲突 | 第二次部署 exit 3，1 秒内退出并打印 `holder=alice.ops deploy_id=deploy-alice-001` | [docs/evidence/ac2-second-deploy.log](docs/evidence/ac2-second-deploy.log) |
| AC3 健康失败回滚 | 注入 `/healthz` 503 后部署 exit 7，自动回滚，两节点回到 v1.1.0 且健康；state `result=rolled_back` | [docs/evidence/ac3-health-failure.log](docs/evidence/ac3-health-failure.log)、[ac3-state-after-rollback.log](docs/evidence/ac3-state-after-rollback.log) |
| AC3 失败后可重试 | 回滚完成后 `lock show` 为 `held:false`；1 秒后同一环境重试 exit 0，两节点滚动到 v1.1.0 | [ac3-lock-released.log](docs/evidence/ac3-lock-released.log)、[ac3-retry-deploy.log](docs/evidence/ac3-retry-deploy.log) |
| AC4 prod 审批等待 | 脚本门禁 exit 11 输出 `WAITING_FOR_APPROVAL`；平台侧 run 49180881855 `status=waiting`（prod 环境保护规则） | [prod-approval-wait.log](docs/checks/prod-approval-wait.log)、[github-prod-run-waiting.json](docs/checks/github-prod-run-waiting.json)、[ac4-prod-waiting.log](docs/evidence/ac4-prod-waiting.log) |
| 通知 | 5 条通知，字段仅 env/image_tag/result/duration_seconds | [docs/evidence/notify-payloads.log](docs/evidence/notify-payloads.log) |

单元测试 38 项全部通过（`python -m pytest -q tests`）；部署脚本与回滚脚本 `bash -n` 语法检查通过。
一次演练的汇总结果见 [docs/evidence/rehearsal-summary.json](docs/evidence/rehearsal-summary.json)（`failures` 为空数组）。
k6 在滚动结束由脚本发中断信号停止，因此退出码是 105（k6 对 SIGINT/SIGBREAK 的约定），阈值判定全绿。

## 8. 已知限制（如实说明）

- 本地演练用两个 `uvicorn` 进程代表节点、用 `ops/deploy/rehearsal/lb_sim.py` 代表负载均衡，这样在两节点滚动期间
  可以精确断言「节点确实被摘流」；真实节点走 `transport=compose`（`docker compose pull/up -d`），由 `node.py` 同一套命令驱动。
- 镜像仓库在演练中用 fixture 清单代替，生产用 `docker manifest inspect`（`registry_mode=docker`）。
- prod 节点命令经堡垒机 ssh 执行（`NODE_<KEY>_TRANSPORT=ssh`），仓库与脚本不保存私钥。
