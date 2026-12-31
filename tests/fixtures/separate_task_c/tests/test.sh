#!/bin/bash
# Passes when the answer is right, the collected note arrived, the grader can
# write in the tree it grades. It prints the user it runs as: the image's
# non-root user where the sandbox provider honours the image's USER.
if [ "$(cat /app/work/answer.txt 2>/dev/null)" = "42" ] \
    && [ "$(cat /logs/artifacts/note.txt 2>/dev/null)" = "from the agent" ] \
    && touch /app/work/.graded; then
    echo 1 > /logs/verifier/reward.txt
    echo "PASS user=$(id -un)"
else
    echo 0 > /logs/verifier/reward.txt
    echo "FAIL: answer=$(cat /app/work/answer.txt 2>&1) user=$(id -un)"
    ls -la /app/work /logs/artifacts 2>&1
fi
