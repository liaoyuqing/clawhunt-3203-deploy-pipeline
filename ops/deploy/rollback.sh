#!/usr/bin/env bash
# ops/deploy/rollback.sh
#
# 自动回滚：把节点恢复到 state 文件里记录的 previous_tag，并恢复负载均衡状态。
# 迁移的处理原则：
#   - migration_reversible=true  -> 可以按需执行 alembic downgrade -1（需显式 --rollback-migration）
#   - migration_reversible=false -> 不自动改 schema，改为在日志中给出备份引用，交由人工按备份恢复
# 用法：ops/deploy/rollback.sh --env test [--reason "..."] [--rollback-migration]
# 退出码：0 回滚成功  2 配置/状态缺失  7 回滚后健康检查仍失败
set -Eeuo pipefail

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

ENV_NAME=""
REASON="manual rollback"
ROLLBACK_MIGRATION="0"
CURRENT_STEP="rollback-start"

usage() {
  sed -n '2,9p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

log() {
  printf '%s | %-24s | %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$CURRENT_STEP" "$*"
}

export ROLLBACK_IN_PROGRESS=1

while [ $# -gt 0 ]; do
  case "$1" in
    --env) ENV_NAME="$2"; shift 2 ;;
    --reason) REASON="$2"; shift 2 ;;
    --rollback-migration) ROLLBACK_MIGRATION="1"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage; exit 2 ;;
  esac
done

[ -n "$ENV_NAME" ] || { usage; exit 2; }

if [ -z "${DEPLOY_PYTHON:-}" ]; then
  if command -v python3 >/dev/null 2>&1; then
    DEPLOY_PYTHON="$(command -v python3)"
  else
    DEPLOY_PYTHON="$(command -v python)"
  fi
else
  DEPLOY_PYTHON="$(to_bash_path "$DEPLOY_PYTHON")"
fi

mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/${ENV_NAME}-rollback-$(date -u +%Y%m%dT%H%M%SZ)-$$.log"
exec > >(tee -a "$LOG_FILE") 2>&1
log "ROLLBACK START env=${ENV_NAME} reason=${REASON}"

eval "$("$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" config render-env --env "$ENV_NAME" --dir "$NATIVE_CONFIG_DIR")"

STATE_JSON="$("$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" state show --dir "$NATIVE_STATE_DIR" --env "$ENV_NAME")"
PREV_TAG="$(printf "%s" "$STATE_JSON" | "$DEPLOY_PYTHON" -c "import json,sys;print(json.load(sys.stdin).get('previous_tag') or '')")"
CUR_TAG="$(printf "%s" "$STATE_JSON" | "$DEPLOY_PYTHON" -c "import json,sys;print(json.load(sys.stdin).get('current_tag') or '')")"
MIG_REV="$(printf "%s" "$STATE_JSON" | "$DEPLOY_PYTHON" -c "import json,sys;print(json.load(sys.stdin).get('alembic_revision') or '')")"
MIG_REVERSIBLE="$(printf "%s" "$STATE_JSON" | "$DEPLOY_PYTHON" -c "import json,sys;d=json.load(sys.stdin);print('true' if d.get('migration_reversible') else 'false')")"
BACKUP_REF="$(printf "%s" "$STATE_JSON" | "$DEPLOY_PYTHON" -c "import json,sys;print((json.load(sys.stdin).get('backup') or {}).get('ref') or '')")"
log "state: previous_tag=${PREV_TAG:-<none>} current_tag=${CUR_TAG:-<none>} alembic_revision=${MIG_REV:-<none>} migration_reversible=${MIG_REVERSIBLE}"

if [ -z "$PREV_TAG" ]; then
  log "ERROR: the state file has no previous_tag, there is nothing to roll back to"
  exit 2
fi

CURRENT_STEP="rollback-migration"
if [ "$ROLLBACK_MIGRATION" = "1" ] && [ "$MIG_REVERSIBLE" = "true" ]; then
  log "reverting the migration with alembic downgrade -1"
  RUNNER_KEY="${MIGRATION_RUNNER:-}"
  if [ -n "$RUNNER_KEY" ]; then
    ( cd "$REPO_ROOT" && "$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/node.py" migrate --app-dir "$NATIVE_REPO_ROOT" --schema "${APP_DB_SCHEMA:-}" --direction down ) || log "the downgrade command failed, the schema is left unchanged"
  else
    log "no migration runner is configured, the schema is left unchanged"
  fi
else
  log "the schema is left as it is (migration_reversible=${MIG_REVERSIBLE}); restore it from the backup reference: ${BACKUP_REF:-<none>}"
fi

CURRENT_STEP="rollback-nodes"
for key in $NODES; do
  node_name_var="NODE_${key}_NAME"
  node_name="${!node_name_var}"
  node_url_var="NODE_${key}_URL"
  node_url="${!node_url_var}"
  node_port_var="NODE_${key}_PORT"
  node_port="${!node_port_var}"
  node_transport_var="NODE_${key}_TRANSPORT"
  node_transport="${!node_transport_var:-local}"
  CURRENT_STEP="rollback-${node_name}"
  log "node ${node_name}: taking it out of the load balancer"
  "$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" lb set --url "$LB_BASE_URL" --node "$node_name" --enabled false --token-env "$LB_TOKEN_ENV"
  log "node ${node_name}: restoring the image ${PREV_TAG}"
  ( cd "$REPO_ROOT" && "$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/node.py" pull --repo "$IMAGE_REPO" --tag "$PREV_TAG" --transport "$node_transport" --compose-file "$NATIVE_COMPOSE_FILE" --image-index "$FIXTURE_INDEX" ) || { log "ERROR: pull of ${PREV_TAG} failed on ${node_name}"; exit 7; }
  ( cd "$REPO_ROOT" && "$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/node.py" up --node "$node_name" --image-tag "$PREV_TAG" --repo "$IMAGE_REPO" --port "$node_port" --transport "$node_transport" --state-dir "$NATIVE_STATE_DIR" --app-dir "$NATIVE_REPO_ROOT" --compose-file "$NATIVE_COMPOSE_FILE" --fault clear ) || { log "ERROR: ${PREV_TAG} did not start on ${node_name}"; exit 7; }
  log "node ${node_name}: waiting for the health gate"
  HRC=0
  "$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" health wait --urls "$node_url" --paths "$HEALTH_PATHS" --consecutive "$HEALTH_CONSECUTIVE" --interval "$HEALTH_INTERVAL" --timeout "${HEALTH_TIMEOUT:-60}" || HRC=$?
  if [ "$HRC" -ne 0 ]; then
    log "ERROR: node ${node_name} is still unhealthy after the rollback"
    "$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" lb set --url "$LB_BASE_URL" --node "$node_name" --enabled true --token-env "$LB_TOKEN_ENV" || true
    exit 7
  fi
  log "node ${node_name}: putting it back into the load balancer"
  "$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" lb set --url "$LB_BASE_URL" --node "$node_name" --enabled true --token-env "$LB_TOKEN_ENV"
done

CURRENT_STEP="rollback-state"
"$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" state write --dir "$NATIVE_STATE_DIR" --env "$ENV_NAME" --deploy-id "${DEPLOY_ID:-manual}" \
  --previous-tag "$CUR_TAG" --current-tag "$PREV_TAG" --alembic-revision "$MIG_REV" --migration-reversible "$MIG_REVERSIBLE" \
  --actor "${DEPLOY_ACTOR:-rollback}" --result rolled_back --rollback-tag "$PREV_TAG" --finished-at "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
"$DEPLOY_PYTHON" "$NATIVE_LIB_DIR/ops.py" notify --env "$ENV_NAME" --tag "$PREV_TAG" --result rolled_back --duration 0 --webhook-url "${DEPLOY_NOTIFY_WEBHOOK:-}"
# The deploy lock is not released here on purpose: deploy.sh owns it and only
# releases it once the whole deployment (including this rollback) is over.
log "ROLLBACK OK env=${ENV_NAME} restored_tag=${PREV_TAG}"
exit 0
