FROM python:3.11-slim

# /solution exists for the oracle solver, which uploads the reference solution
# as the image's default user.
# Some sandbox providers become root through sudo to prepare a sandbox whose
# default user is not root.
RUN apt-get update \
    && apt-get install -y --no-install-recommends sudo \
    && rm -rf /var/lib/apt/lists/* \
    && echo 'agent ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/agent
RUN useradd --create-home agent && mkdir /app /solution && chown agent /app /solution
USER agent
WORKDIR /app
