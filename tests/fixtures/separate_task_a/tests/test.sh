#!/bin/bash
# Passes when the answer file that was moved into this container holds 42.
if [ "$(cat /app/answer.txt 2>/dev/null)" = "42" ]; then
    echo 1 > /logs/verifier/reward.txt
    echo "PASS"
else
    echo 0 > /logs/verifier/reward.txt
    echo "FAIL: answer=$(cat /app/answer.txt 2>&1)"
fi
