FROM node:22-bookworm-slim
ARG CODEX_VERSION=0.175.0
RUN apt-get update && apt-get install -y --no-install-recommends python3 git bubblewrap ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g @openai/codex@${CODEX_VERSION}
WORKDIR /app
COPY dion /app/dion
COPY agents /app/agents
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DION_CONFIG=/config/config.toml
USER 1000:1000
ENTRYPOINT ["python3", "-m", "dion"]
