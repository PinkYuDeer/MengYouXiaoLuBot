ARG WECHAT_AI_BASE=ghcr.io/chisbread/wechat-ai@sha256:5fd0156f5d74e55f0bed7f6a2dcc76d0e8f2353974528f23b41abc7e3fb98006
FROM ${WECHAT_AI_BASE}

COPY src/plugins/group-stats-plugin /tmp/group-stats-plugin
COPY deploy/docker/patch_default_config.py /tmp/patch_default_config.py
RUN /opt/venv-bot/bin/pip install --no-deps --no-build-isolation /tmp/group-stats-plugin \
    && /opt/venv-bot/bin/python /tmp/patch_default_config.py /app/config.example.yaml \
    && rm -rf /tmp/group-stats-plugin /tmp/patch_default_config.py

LABEL org.opencontainers.image.title="WeChat Group Stats"
LABEL org.opencontainers.image.description="WeChat-AI plus room-nickname-aware realtime collection"
