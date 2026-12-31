#!/bin/bash
set -e

mkdir -p /app/out
echo "42" > /app/out/result.txt
# Left out of the transfer by the task's exclude pattern.
echo "scratch" > /app/out/notes.tmp
# Readable by its owner only: the non-root grader must still be able to read it.
chmod 600 /app/out/result.txt
# A link that points out of the artifact is left out; one that stays in is kept.
ln -s /etc/hostname /app/out/outside
ln -s result.txt /app/out/inside
