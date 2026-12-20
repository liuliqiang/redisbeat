#!/usr/bin/env bash
# End-to-end smoke test for one of the docker-compose demos under example/.
#
# Usage (from anywhere):
#
#   t/e2e.sh <example-dir> [--static-task]
#
#   t/e2e.sh example/celery5
#   t/e2e.sh example/celery3 --static-task
#
# What it checks:
#   1. `docker compose up --build`; the worker reports ready and beat starts.
#   2. With --static-task: the `tasks.add` entry from CELERYBEAT_SCHEDULE runs.
#      (Pass it only for demos that configure one.)
#   3. `python add_task.py` in the beat container; the dynamically added
#      `tasks.sub` runs repeatedly.
#   4. If the demo has rem_task.py: run it; `tasks.sub` stops running.
#   5. Neither worker nor beat restarted, and beat logged no traceback.
#
# The stack is torn down (containers, networks, volumes) on exit; built
# images are kept so reruns are fast.
#
# E2E_TIMEOUT sets how many seconds each wait may take (default 180).

set -euo pipefail

usage() {
    echo "usage: $0 <example-dir> [--static-task]" >&2
    exit 2
}

[ $# -ge 1 ] || usage
example_dir=$1
shift
static_task=false
for arg in "$@"; do
    case $arg in
        --static-task) static_task=true ;;
        *) usage ;;
    esac
done

[ -f "$example_dir/docker-compose.yml" ] || {
    echo "no docker-compose.yml in $example_dir" >&2
    exit 2
}
example_dir=$(cd "$example_dir" && pwd)
name=$(basename "$example_dir")
project="redisbeat-e2e-$name"
timeout=${E2E_TIMEOUT:-180}

# The demos schedule their tasks every 3 seconds.
interval=3

dc() {
    docker compose -f "$example_dir/docker-compose.yml" -p "$project" "$@"
}

log() {
    echo "[e2e $name] $*"
}

cleanup() {
    log "tearing down"
    dc down -v --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

fail() {
    log "FAIL: $*"
    echo "---------------- last logs ----------------"
    dc logs --no-color --tail 80 worker beat 2>&1 || true
    exit 1
}

# count <service> <extended-regex>: matching lines in the service's log.
count() {
    dc logs --no-color "$1" 2>/dev/null | grep -cE "$2" || true
}

# wait_for <service> <extended-regex> <min-count> <description>
wait_for() {
    local svc=$1 re=$2 want=$3 what=$4
    local deadline=$((SECONDS + timeout))
    while [ "$(count "$svc" "$re")" -lt "$want" ]; do
        [ "$SECONDS" -lt "$deadline" ] || fail "timed out after ${timeout}s waiting for: $what"
        sleep 1
    done
    log "ok: $what"
}

succeeded() {
    echo "Task tasks\\.$1\\[[^]]+\\] succeeded"
}

log "building and starting"
dc up -d --build

wait_for worker 'celery@[^ ]+ ready' 1 "worker is ready"
wait_for beat 'beat: Starting' 1 "beat started"

if $static_task; then
    wait_for worker "$(succeeded add)" 2 "static task tasks.add ran twice"
fi

log "adding tasks.sub via add_task.py"
dc exec -T beat python add_task.py >/dev/null || fail "add_task.py exited non-zero"
wait_for worker "$(succeeded sub)" 2 "dynamic task tasks.sub ran twice"

if [ -f "$example_dir/rem_task.py" ]; then
    log "removing tasks.sub via rem_task.py"
    out=$(dc exec -T beat python rem_task.py) || fail "rem_task.py exited non-zero"
    grep -q 'True' <<<"$out" || fail "rem_task.py did not report success: $out"
    # A run that beat sent just before the removal can still land; let it
    # through before taking the baseline.
    sleep $((interval + 1))
    before=$(count worker "$(succeeded sub)")
    sleep $((interval * 3 + 1))
    after=$(count worker "$(succeeded sub)")
    [ "$after" -eq "$before" ] || fail "tasks.sub still running after removal ($before -> $after runs)"
    log "ok: tasks.sub stopped after removal"
fi

for svc in worker beat; do
    restarts=$(docker inspect -f '{{.RestartCount}}' "$(dc ps -q "$svc")")
    [ "$restarts" -eq 0 ] || fail "$svc restarted $restarts time(s)"
done
[ "$(count beat 'Traceback|CRITICAL')" -eq 0 ] || fail "beat logged a traceback"
log "ok: no restarts, no tracebacks in beat"

log "PASS"
