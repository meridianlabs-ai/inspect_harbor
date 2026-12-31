#!/bin/bash
# Passes when the result is right, the excluded file and the link that left
# the artifact were not transferred, the script runs as the non-root verifier
# user, and the container cannot resolve a host name. A name lookup is asked,
# not a network interface or a bare connection, because sandbox providers
# cut the network in different ways.
network=$(python3 -c 'import socket
try:
    socket.gethostbyname("example.com")
    print("open")
except OSError:
    print("closed")')

if grade-result /app/out/result.txt \
    && grade-result /app/out/inside \
    && [ ! -e /app/out/notes.tmp ] \
    && [ ! -L /app/out/outside ] \
    && [ "$(id -u)" != "0" ] \
    && [ "$network" = "closed" ]; then
    echo '{"reward": 1.0}' > /logs/verifier/reward.json
    echo "PASS"
else
    echo '{"reward": 0.0}' > /logs/verifier/reward.json
    echo "FAIL: result=$(cat /app/out/result.txt 2>&1) uid=$(id -u) net=$network"
    ls -la /app/out 2>&1
fi
