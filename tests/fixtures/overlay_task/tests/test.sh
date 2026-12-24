#!/bin/bash
# Passes only when the agent ran in a completed `main` service: the task.toml
# env won over the compose value, the compose-only variable survived, and the
# sidecar's files are visible through both log volumes: the verifier one, which
# `main` mounts itself, and the agent one, which only the sidecar mounts.

mkdir -p /logs/verifier

fail() {
    echo "0.0" > /logs/verifier/reward.txt
    echo "FAIL: $1"
    exit 1
}

[ "$(cat /workspace/done.txt 2>/dev/null)" = "done" ] || fail "done.txt missing"
[ "$GREETING" = "from-task-toml" ] || fail "GREETING is '$GREETING'"
[ "$TASK_ONLY" = "task-toml" ] || fail "TASK_ONLY is '$TASK_ONLY'"
[ "$COMPOSE_ONLY" = "compose" ] || fail "COMPOSE_ONLY is '$COMPOSE_ONLY'"

for _ in $(seq 1 20); do
    [ -f /logs/verifier/sidecar-marker ] && break
    sleep 0.5
done
[ -f /logs/verifier/sidecar-marker ] || fail "sidecar marker not visible"
[ -f /logs/agent/sidecar-state ] || fail "sidecar state not visible"

echo "1.0" > /logs/verifier/reward.txt
echo "PASS"
