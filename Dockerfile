# Reuse our deployed NapCat bundle after the upstream AppImage repository was removed.
ARG NAPCAT_IMAGE
FROM ${NAPCAT_IMAGE} AS appimage-builder

FROM python:3.13-slim-bookworm
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/
ARG MAIBOT_VERSION=1.4.8
ARG MAIBOT_REF=edf42446f123149c57fc79765dd5a8b004b8524c
ARG ADAPTER_REF=2583f411c33b1e58a5e7d837a95fa283072e5842
ARG CLOUDFLARED_VERSION=2026.9.1
ENV DEBIAN_FRONTEND=noninteractive TZ=Asia/Shanghai PYTHONUNBUFFERED=1 \
    PATH="/MaiMBot/.venv/bin:${PATH}" WEBUI_HOST=0.0.0.0 \
    DATA_ROOT=/mnt/workspace/maibot \
    MAIBOT_LEGACY_0X_UPGRADE_CONFIRMED=1 MAIBOT_LOCALE=zh-CN \
    MAIBOT_STATISTICS_REPORT_PATH=/MaiMBot/data/maibot_statistics.html \
    R2SYNC_SYNC_METHOD=github \
    R2SYNC_GITHUB_BRANCH=main R2SYNC_TARGETS=snapshots/ \
    R2SYNC_STORAGE_CAP_BYTES=4294967296 BACKUP_INTERVAL_SECONDS=1800 \
    UV_LINK_MODE=copy UV_HTTP_TIMEOUT=120
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl git tini ffmpeg fonts-noto-cjk nginx xvfb xauth \
      libnss3 libnotify4 libsecret-1-0 libgbm1 libasound2 libglib2.0-0 \
      libdbus-1-3 libgtk-3-0 libxss1 libxtst6 libatspi2.0-0 libx11-xcb1 \
      libxkbfile1 libgssapi-krb5-2 libxdamage1 libxcomposite1 libxfixes3 \
      libxrender1 libxkbcommon0 libcups2 libxcursor1 libxinerama1 \
      libwayland-cursor0 libwayland-egl1 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /MaiMBot
COPY deploy/maibot-image-compat.patch /opt/maibot-image-compat.patch
COPY deploy/maibot.uv.lock /opt/maibot.uv.lock
# 上游代码只在云端构建获取，保留 Git 元数据供插件管理器识别版本。
RUN git init && git remote add origin https://github.com/Mai-with-u/MaiBot.git \
    && git fetch --depth 1 origin "${MAIBOT_REF}" && git checkout --detach FETCH_HEAD \
    && git apply --check /opt/maibot-image-compat.patch \
    && git apply /opt/maibot-image-compat.patch \
    && cp /opt/maibot.uv.lock uv.lock \
    && uv sync --locked --no-dev --no-install-project \
    && python -m playwright install-deps chromium \
    && rm -rf /var/lib/apt/lists/* /root/.cache/uv
RUN mkdir -p plugins/maibot-team_snowluma-adapter \
    && git -C plugins/maibot-team_snowluma-adapter init \
    && git -C plugins/maibot-team_snowluma-adapter remote add origin https://github.com/Mai-with-u/MaiBot-SnowLuma-Adapter.git \
    && git -C plugins/maibot-team_snowluma-adapter fetch --depth 1 origin "${ADAPTER_REF}" \
    && git -C plugins/maibot-team_snowluma-adapter checkout -b main FETCH_HEAD \
    && python -c "from src.config.config import global_config; print('Default configuration generated')" \
    && mkdir -p /opt/maibot-defaults \
    && for name in config data plugins prompts depends-data logs; do \
         mkdir -p "$name"; mv "$name" "/opt/maibot-defaults/$name"; \
       done \
    && curl -fL --retry 5 --connect-timeout 30 --max-time 600 \
      "https://github.com/cloudflare/cloudflared/releases/download/${CLOUDFLARED_VERSION}/cloudflared-linux-$(dpkg --print-architecture)" \
      -o /usr/local/bin/cloudflared \
    && chmod 755 /usr/local/bin/cloudflared && cloudflared --version
COPY --from=appimage-builder /opt/napcat /opt/napcat
COPY --from=appimage-builder /opt/napcat-defaults /opt/napcat-defaults
COPY deploy /opt/deploy
COPY tests /opt/tests
RUN MAIBOT_SOURCE=/MaiMBot MAIBOT_EXPECTED_VERSION=${MAIBOT_VERSION} \
      ADAPTER_SOURCE=/opt/maibot-defaults/plugins/maibot-team_snowluma-adapter \
      MAIBOT_STATISTICS_REPORT_PATH=/tmp/maibot-statistics-tests.html \
      python -m unittest discover -s /opt/tests -v \
    && python -m compileall -q /opt/deploy \
    && nginx -t -c /opt/deploy/nginx.conf
EXPOSE 7860
HEALTHCHECK --interval=30s --timeout=5s --start-period=600s --retries=10 \
    CMD curl -fsS http://127.0.0.1:7860/__combined/status > /dev/null || exit 1
ENTRYPOINT ["/usr/bin/tini", "--", "python", "/opt/deploy/merged_launch.py"]
