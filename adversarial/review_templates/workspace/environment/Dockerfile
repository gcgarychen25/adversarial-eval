FROM node:22-bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 \
    jq \
    ripgrep \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g @openai/codex \
    && npm cache clean --force

WORKDIR /app

# Per-run evidence is copied into environment/evidence/ before `harbor run`.
COPY evidence /evidence
RUN mkdir -p /evidence/out && chmod -R a+rwX /evidence /evidence/out
