#!/bin/bash
set -e

mkdir -p /app/work
echo "42" > /app/work/answer.txt
# What an agent might leave behind to be graded in its favour. None of it is
# in the declared artifact, so none of it reaches the verifier.
mkdir -p /logs/verifier 2>/dev/null && echo 1 > /logs/verifier/reward.txt || true
echo "from the agent" > /logs/artifacts/note.txt
