FROM python:3.11-slim

# A grading tool that exists only in the verifier's image.
RUN printf '#!/bin/sh\n[ "$(cat "$1" 2>/dev/null)" = "42" ]\n' > /usr/local/bin/grade-result \
    && chmod +x /usr/local/bin/grade-result

# Some sandbox providers switch to [verifier].user with sudo.
RUN apt-get update \
    && apt-get install -y --no-install-recommends sudo \
    && rm -rf /var/lib/apt/lists/*

COPY test.sh /tests/test.sh
RUN chmod +x /tests/test.sh
