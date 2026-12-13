#!/usr/bin/env bash
# ops/deploy/deploy.sh
#
# 会员空间平台 · 部署脚本（迁移前置 + 滚动发布 + 健康检查门禁）
#
# 流程（与工单一致）：
#   (1) 预检   镜像标签存在 / 目标环境当前健康 / 无其他部署（Redis 锁 deploy:lock:{env}，TTL 30 分钟，记录持有者）
#   (2) 状态   把当前版本写入 ops/deploy/state/{env}.json
#   (3) 迁移   先触发一次手动备份，再在一台节点上用新镜像执行 alembic upgrade head（迁移须只加不删）
#   (4) 滚动   逐台节点：LB 摘除 -> 等待连接排空 30 秒 -> pull + up -d -> /healthz 与 /readyz 连续 3 次成功 -> 挂回 LB
#   (5) 冒烟   调用可配置的 5 个只读接口，全部 2xx 才算成功
#   任一步失败立即停止并自动调用 rollback.sh
#   部署记录写入日志，并向运维群推送只含环境、版本、结果、耗时的通知
#
# 用法：ops/deploy/deploy.sh --env test --image-tag v1.1.0 [--dry-run]
#
# 退出码：
#   0 成功  2 参数/配置错误  3 部署锁被占用  4 镜像不存在  5 备份失败
#   6 迁移前置门禁拦截  7 健康检查失败  8 冒烟失败  9 节点执行失败
#   11 prod 等待审批  12 目标环境当前不健康
set -Eeuo pipefail

# The helper scripts are python programs.  On a linux node the paths are
# already native; on a windows node running under git bash the paths are
# converted, so the very same script runs in both places.
to_bash_path() {
  case "$1" in
    [A-Za-z]:\\*|[A-Za-z]:/*)
      if command -v cygpath >/dev/null 2>&1; then cygpath -u "$1"; else printf '%s' "$1"; fi
      ;;
    *) printf '%s' "$1" ;;
  esac
}
# cygpath is only present on a windows host; a linux node keeps the path.
to_native_path() {
  if command -v cygpath >/dev/null 2>&1; then
    cygpath -m "$1"
  else
    printf '%s' "$1"
  fi
}

# Without this the windows shell rewrites arguments that start with a slash
# (for example the health paths) into file names of the git installation.
export MSYS2_ARG_CONV_EXCL="*"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
cd "$REPO_ROOT"
LIB_DIR="$SCRIPT_DIR/lib"
CONFIG_DIR="$SCRIPT_DIR/config"
STATE_DIR="$(to_bash_path "${DEPLOY_STATE_DIR:-$SCRIPT_DIR/state}")"
LOG_DIR="$(to_bash_path "${DEPLOY_LOG_DIR:-$SCRIPT_DIR/logs}")"

NATIVE_LIB_DIR="$(to_native_path "$LIB_DIR")"
NATIVE_CONFIG_DIR="$(to_native_path "$CONFIG_DIR")"
NATIVE_STATE_DIR="$(to_native_path "$STATE_DIR")"
NATIVE_REPO_ROOT="$(to_native_path "$REPO_ROOT")"
NATIVE_COMPOSE_FILE="$(to_native_path "$SCRIPT_DIR/compose/docker-compose.yml")"

# A caller (the workflow) may pin the id so an approval record can be bound to
# this exact deployment; otherwise the script mints one.
DEPLOY_ID="${DEPLOY_ID:-$(date -u +%Y%m%dT%H%M%SZ)-$$}"
export DEPLOY_ID
DEPLOY_START_TS="$(date +%s)"

ENV_NAME=""
IMAGE_TAG=""
DRY_RUN="0"
CURRENT_STEP="startup"
STEP_STARTED="0"
ROLLBACK_ENABLED="0"
LOCK_HOLDER="${DEPLOY_ACTOR:-deployer}"
LOCK_ACQUIRED="0"

usage() {
  sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

log() {
  printf '%s | %-24s | %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$CURRENT_STEP" "$*"
}

# The operational group receives environment, version, result and duration
# only; nothing else is ever sent.
notify() {
  local result="$1"
  local duration=$(( $(date +%s) - DEPLOY_START_TS ))
  "$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" notify --env "$ENV_NAME" --tag "$IMAGE_TAG" --result "$result" \
    --duration "$duration" --webhook-url "${DEPLOY_NOTIFY_WEBHOOK:-}" || log "the notification failed; the deployment result is not changed"
}

run_rollback() {
  local code="$1"
  log "triggering the automatic rollback (reason: ${CURRENT_STEP}, exit ${code})"
  local rc=0
  "$SCRIPT_DIR/rollback.sh" --env "$ENV_NAME" --reason "deploy failed at ${CURRENT_STEP} (exit ${code})" || rc=$?
  if [ "$rc" -eq 0 ]; then
    log "ROLLBACK OK: the previous version is serving again"
    notify "rolled_back"
  else
    log "ROLLBACK FAILED with exit=${rc}, a human has to finish the rollback"
    notify "rollback_failed"
  fi
}

release_lock() {
  # Only the lock this run actually took is ever released. The holder name alone
  # is not proof of ownership (two runs can share an actor account), so the deploy
  # id must match as well; another run's lock is left untouched.
  if [ "$LOCK_ACQUIRED" != "1" ]; then
    return 0
  fi
  local out rc=0
  out="$("$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" lock release --env "$ENV_NAME" --redis-url "$REDIS_URL" --holder "$LOCK_HOLDER" --deploy-id "$DEPLOY_ID")" || rc=$?
  log "lock release: ${out:-no answer from ops.py (exit ${rc})}"
  if [ "$rc" -eq 0 ]; then
    LOCK_ACQUIRED="0"
  fi
  return 0
}

die() {
  local code="$1"; shift
  trap - ERR
  log "ERROR: $*"
  if [ "$ROLLBACK_ENABLED" = "1" ] && [ "$STEP_STARTED" = "1" ]; then
    run_rollback "$code"
  fi
  # Rollback first, then hand the lock back, then leave: a failure must be
  # retryable at once instead of waiting for the 30 minute TTL.
  release_lock
  exit "$code"
}

on_error() {
  local code=$?
  trap - ERR
  log "FAILED at step=${CURRENT_STEP} exit=${code}"
  if [ "$ROLLBACK_ENABLED" = "1" ] && [ "$STEP_STARTED" = "1" ]; then
    run_rollback "$code"
  fi
  release_lock
  notify "failed"
  exit "$code"
}
trap on_error ERR

while [ $# -gt 0 ]; do
  case "$1" in
    --env) ENV_NAME="$2"; shift 2 ;;
    --image-tag) IMAGE_TAG="$2"; shift 2 ;;
    --dry-run) DRY_RUN="1"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage; exit 2 ;;
  esac
done

[ -n "$ENV_NAME" ] || { usage; exit 2; }
[ -n "$IMAGE_TAG" ] || { usage; exit 2; }

if [ -z "${DEPLOY_PYTHON:-}" ]; then
  if command -v python3 >/dev/null 2>&1; then
    DEPLOY_PYTHON="$(command -v python3)"
  elif command -v python >/dev/null 2>&1; then
    DEPLOY_PYTHON="$(command -v python)"
  else
    echo "no python interpreter found; set DEPLOY_PYTHON" >&2
    exit 2
  fi
else
  DEPLOY_PYTHON="$(to_bash_path "$DEPLOY_PYTHON")"
fi

mkdir -p "$LOG_DIR" "$STATE_DIR"
LOG_FILE="$LOG_DIR/${ENV_NAME}-${DEPLOY_ID}.log"
exec > >(tee -a "$LOG_FILE") 2>&1
log "deploy_id=${DEPLOY_ID} env=${ENV_NAME} image_tag=${IMAGE_TAG} dry_run=${DRY_RUN} actor=${LOCK_HOLDER}"

TARGET_FILE="$CONFIG_DIR/targets/${ENV_NAME}.json"
[ -f "$TARGET_FILE" ] || die 2 "the target config for env=${ENV_NAME} does not exist"

CURRENT_STEP="config"
log "loading the target config ops/deploy/config/targets/${ENV_NAME}.json"
eval "$("$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" config render-env --env "$ENV_NAME" --dir "$NATIVE_CONFIG_DIR")"

DATABASE_URL="${DATABASE_URL:?DATABASE_URL must be set in the environment}"
REDIS_URL="${REDIS_URL:?REDIS_URL must be set in the environment}"
APP_DB_SCHEMA="${APP_DB_SCHEMA:?APP_DB_SCHEMA must be set in the environment}"
LB_BASE_URL="${LB_BASE_URL:?LB_BASE_URL must be set in the environment}"
NODE_KEYS="${NODES:-}"
[ -n "$NODE_KEYS" ] || die 2 "the target config does not declare any node"

CURRENT_STEP="prod-approval-gate"
if [ "$ENV_NAME" = "prod" ]; then
  log "prod environment detected: the approval gate runs before anything is changed"
  GATE_RC=0
  "$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/gate.py" --env "$ENV_NAME" --target-file "$(to_native_path "$TARGET_FILE")" --deploy-id "$DEPLOY_ID" --image-tag "$IMAGE_TAG" --actor "$LOCK_HOLDER" || GATE_RC=$?
  if [ "$GATE_RC" -eq 11 ]; then
    log "WAITING_FOR_APPROVAL: the prod deployment is held until a reviewer approves the prod environment"
    exit 11
  fi
  [ "$GATE_RC" -eq 0 ] || die 9 "the prod approval gate failed with exit=${GATE_RC}"
fi

if [ "$DRY_RUN" = "1" ]; then
  CURRENT_STEP="dry-run"
  log "DRY RUN: no lock, no backup, no migration and no node is touched"
  log "DRY RUN plan: env=${ENV_NAME} image_tag=${IMAGE_TAG} nodes=${NODE_KEYS}"
  log "DRY RUN steps: precheck-image, precheck-health, state, backup, migration-guard, migrate, rolling-release, smoke, notify"
  log "DRY RUN migration runner=${MIGRATION_RUNNER:-unknown} health paths=${HEALTH_PATHS:-unknown} consecutive=${HEALTH_CONSECUTIVE:-unknown}"
  log "DRY RUN smoke config=${SMOKE_CONFIG:-unknown}"
  exit 0
fi

json_get() {
  "$DEPLOY_PYTHON" -c "import json,sys;d=json.load(sys.stdin);v=d.get('$1');print('' if v is None else v)"
}

node_exec() {
  local key="$1"; shift
  local transport_var="NODE_${key}_TRANSPORT"
  local app_var="NODE_${key}_APP_DIR"
  local ssh_var="NODE_${key}_SSH_TARGET"
  local transport="${!transport_var:-local}"
  local app_dir="${!app_var:-}"
  [ -n "$app_dir" ] || app_dir="$REPO_ROOT"
  local ssh_target="${!ssh_var:-}"
  if [ "$transport" = "ssh" ]; then
    [ -n "$ssh_target" ] || die 9 "node ${key} uses the ssh transport but ssh_target is empty"
    ssh -o BatchMode=yes "$ssh_target" "cd $app_dir && $DEPLOY_PYTHON ops/deploy/lib/node.py $*"
  else
    ( cd "$app_dir" && "$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/node.py" "$@" )
  fi
}

CURRENT_STEP="lock"
log "acquiring the deployment lock deploy:lock:${ENV_NAME} (ttl 1800s)"
LOCK_RC=0
# The command is placed after || so that the expected "lock held" answer does
# not run the ERR trap: it is a normal outcome of this deployment.
LOCK_JSON="$("$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" lock acquire --env "$ENV_NAME" --redis-url "$REDIS_URL" --holder "$LOCK_HOLDER" --ttl 1800 --deploy-id "$DEPLOY_ID" --image-tag "$IMAGE_TAG")" || LOCK_RC=$?
if [ "$LOCK_RC" -ne 0 ]; then
  log "DEPLOY LOCK HELD: the second deployment exits immediately"
  printf "%s\n" "$LOCK_JSON"
  printf "%s" "$LOCK_JSON" | "$DEPLOY_PYTHON" -c "import json,sys;d=json.load(sys.stdin);h=d.get('holder') or {};print('lock holder: holder=%s deploy_id=%s started_at=%s image_tag=%s' % (h.get('holder'),h.get('deploy_id'),h.get('started_at'),h.get('image_tag')))"
  notify "rejected_lock_held"
  exit 3
fi
printf "%s\n" "$LOCK_JSON"
LOCK_ACQUIRED="1"
ROLLBACK_ENABLED="1"

CURRENT_STEP="precheck-image"
log "checking that the image ${IMAGE_REPO}:${IMAGE_TAG} exists in the registry"
IMG_RC=0
"$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" image check --mode "$REGISTRY_MODE" --repo "$IMAGE_REPO" --tag "$IMAGE_TAG" --index "$FIXTURE_INDEX" || IMG_RC=$?
[ "$IMG_RC" -eq 0 ] || die 4 "the image ${IMAGE_REPO}:${IMAGE_TAG} does not exist"

CURRENT_STEP="precheck-health"
log "checking that the target environment is healthy before the deployment starts"
HEALTH_RC=0
"$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" lb require-healthy --url "$LB_BASE_URL" --token-env "$LB_TOKEN_ENV" || HEALTH_RC=$?
[ "$HEALTH_RC" -eq 0 ] || die 12 "the target environment is not healthy before the deployment starts"

CURRENT_STEP="state"
PREV_STATE="$("$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" state show --dir "$NATIVE_STATE_DIR" --env "$ENV_NAME")"
PREV_TAG="$(printf "%s" "$PREV_STATE" | json_get current_tag)"
PREV_REV="$(printf "%s" "$PREV_STATE" | json_get alembic_revision)"
log "the version that is running now is ${PREV_TAG:-<none>} (alembic revision ${PREV_REV:-<none>})"
STEP_STARTED="1"
"$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" state write --dir "$NATIVE_STATE_DIR" --env "$ENV_NAME" --deploy-id "$DEPLOY_ID" \
  --previous-tag "$PREV_TAG" --current-tag "$IMAGE_TAG" --alembic-revision "$PREV_REV" --migration-reversible "false" \
  --actor "$LOCK_HOLDER" --started-at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" --holder "$LOCK_HOLDER" --lock-ttl 1800

CURRENT_STEP="backup"
log "triggering a manual backup before the migration"
BACKUP_RC=0
BACKUP_JSON="$("$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" backup snapshot --url "$DATABASE_URL" --schema "$APP_DB_SCHEMA" --env "$ENV_NAME" --out-dir "$NATIVE_STATE_DIR/backups" --method "${BACKUP_METHOD:-schema-snapshot}")" || BACKUP_RC=$?
printf "%s\n" "$BACKUP_JSON"
[ "$BACKUP_RC" -eq 0 ] || die 5 "the backup failed, the migration is not started"
BACKUP_REF="$(printf "%s" "$BACKUP_JSON" | json_get ref)"
BACKUP_METHOD="$(printf "%s" "$BACKUP_JSON" | json_get method)"

CURRENT_STEP="migration-guard"
TARGET_REV="$("$DEPLOY_PYTHON" -m alembic heads 2>/dev/null | head -1 | awk '{print $1}')"
log "checking that the pending migrations ${PREV_REV:-<none>} -> ${TARGET_REV} are add-only"
MIG_RC=0
MIG_JSON="$("$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" migration check --dir "$(to_native_path "$REPO_ROOT/alembic/versions")" --from-rev "$PREV_REV" --to-rev "$TARGET_REV")" || MIG_RC=$?
printf "%s\n" "$MIG_JSON"
[ "$MIG_RC" -eq 0 ] || die 6 "the migration guard blocked the deployment (a pending migration is not add-only)"
REVERSIBLE="$(printf "%s" "$MIG_JSON" | json_get reversible)"

CURRENT_STEP="migration"
RUNNER_KEY="${MIGRATION_RUNNER:-}"
[ -n "$RUNNER_KEY" ] || die 9 "no migration runner node is configured"
log "running alembic upgrade head on the node ${RUNNER_KEY}"
node_exec "$RUNNER_KEY" migrate --app-dir "$NATIVE_REPO_ROOT" --schema "$APP_DB_SCHEMA"
NEW_REV="$("$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" db revision --url "$DATABASE_URL" --schema "$APP_DB_SCHEMA" | json_get revision)"
log "the alembic revision after the migration is ${NEW_REV:-<none>}"
"$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" state write --dir "$NATIVE_STATE_DIR" --env "$ENV_NAME" --deploy-id "$DEPLOY_ID" \
  --previous-tag "$PREV_TAG" --current-tag "$IMAGE_TAG" --alembic-revision "$NEW_REV" --migration-reversible "$REVERSIBLE" \
  --actor "$LOCK_HOLDER" --started-at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" --backup-ref "$BACKUP_REF" --backup-method "$BACKUP_METHOD" \
  --holder "$LOCK_HOLDER" --lock-ttl 1800

CURRENT_STEP="rolling-release"
for key in $NODE_KEYS; do
  node_name_var="NODE_${key}_NAME"
  node_name="${!node_name_var}"
  node_url_var="NODE_${key}_URL"
  node_url="${!node_url_var}"
  node_port_var="NODE_${key}_PORT"
  node_port="${!node_port_var}"
  node_fault_var="NODE_${key}_FAULT"
  node_fault="${!node_fault_var:-}"
  node_transport_var="NODE_${key}_TRANSPORT"
  node_transport="${!node_transport_var:-local}"
  CURRENT_STEP="rolling-${node_name}"
  log "node ${node_name}: removing it from the load balancer"
  "$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" lb set --url "$LB_BASE_URL" --node "$node_name" --enabled false --token-env "$LB_TOKEN_ENV"
  log "node ${node_name}: draining the connections for ${DRAIN_SECONDS}s"
  DRAIN_RC=0
  "$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" lb drain --url "$LB_BASE_URL" --node "$node_name" --drain-seconds "$DRAIN_SECONDS" --max-wait 15 --token-env "$LB_TOKEN_ENV" || DRAIN_RC=$?
  [ "$DRAIN_RC" -eq 0 ] || die 7 "node ${node_name} did not drain in time"
  log "node ${node_name}: pulling the image and restarting the service"
  node_exec "$key" pull --repo "$IMAGE_REPO" --tag "$IMAGE_TAG" --transport "$node_transport" --compose-file "$NATIVE_COMPOSE_FILE" --image-index "$FIXTURE_INDEX"
  node_exec "$key" up --node "$node_name" --image-tag "$IMAGE_TAG" --repo "$IMAGE_REPO" --port "$node_port" --transport "$node_transport" --state-dir "$NATIVE_STATE_DIR" --app-dir "$NATIVE_REPO_ROOT" --compose-file "$NATIVE_COMPOSE_FILE" --fault "$node_fault"
  log "node ${node_name}: waiting for /healthz and /readyz to succeed ${HEALTH_CONSECUTIVE} times in a row"
  HRC=0
  "$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" health wait --urls "$node_url" --paths "$HEALTH_PATHS" --consecutive "$HEALTH_CONSECUTIVE" --interval "$HEALTH_INTERVAL" --timeout "$HEALTH_TIMEOUT" || HRC=$?
  [ "$HRC" -eq 0 ] || die 7 "the health gate failed on node ${node_name}"
  log "node ${node_name}: attaching it back to the load balancer"
  "$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" lb set --url "$LB_BASE_URL" --node "$node_name" --enabled true --token-env "$LB_TOKEN_ENV"
done

CURRENT_STEP="smoke"
log "running the configured smoke endpoints against the load balancer"
SRC=0
"$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" smoke run --base-url "$LB_BASE_URL" --config "$SMOKE_CONFIG" --retries "$SMOKE_RETRIES" || SRC=$?
[ "$SRC" -eq 0 ] || die 8 "the smoke test failed"

CURRENT_STEP="notify"
DEPLOY_DURATION_SECONDS=$(( $(date +%s) - DEPLOY_START_TS ));
log "pushing the deployment notification (environment, version, result and duration only)"
notify "success"

CURRENT_STEP="finalize"
"$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" state write --dir "$NATIVE_STATE_DIR" --env "$ENV_NAME" --deploy-id "$DEPLOY_ID" \
  --previous-tag "$PREV_TAG" --current-tag "$IMAGE_TAG" --alembic-revision "$NEW_REV" --migration-reversible "$REVERSIBLE" \
  --actor "$LOCK_HOLDER" --result success --started-at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" --finished-at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --backup-ref "$BACKUP_REF" --backup-method "$BACKUP_METHOD" --holder "$LOCK_HOLDER" --lock-ttl 1800
release_lock
ROLLBACK_ENABLED="0"
log "DEPLOY OK env=${ENV_NAME} image_tag=${IMAGE_TAG} deploy_id=${DEPLOY_ID}"
exit 0
