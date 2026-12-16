# gflow-api: Google Flow API (MCP + OpenRouter-style REST) in one container.
# Includes gflow-cli, Playwright Chromium, Xvfb, x11vnc and noVNC.
# amd64 additionally installs real Google Chrome (gflow's --browser chrome path).

FROM ubuntu:24.04

ARG TARGETARCH
ENV DEBIAN_FRONTEND=noninteractive \
    DISPLAY=:99 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers \
    GFLOW_CLI_BROWSER_VISIBILITY=headed \
    GFLOW_MCP_HOST=0.0.0.0 \
    GFLOW_MCP_PORT=9008 \
    GFLOW_OUTPUT_DIR=/data/output \
    GFLOW_TASKS_DIR=/data/tasks \
    GFLOW_MCP_TOKEN_FILE=/data/daemon.token \
    HOME=/home/flow

RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 python3-pip python3-venv libatomic1 \
      xvfb x11vnc novnc websockify ffmpeg supervisor curl ca-certificates \
      fonts-noto-cjk fonts-liberation xdg-utils dbus-x11 \
    && rm -rf /var/lib/apt/lists/*

# Real Chrome only exists for amd64; arm64 uses Playwright's Chromium (--browser internal).
RUN if [ "$TARGETARCH" = "amd64" ]; then \
      curl -fsSL -o /tmp/chrome.deb https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb \
      && apt-get update && apt-get install -y /tmp/chrome.deb \
      && rm -f /tmp/chrome.deb && rm -rf /var/lib/apt/lists/*; \
    fi

ARG GFLOW_VERSION=0.119.0
RUN pip install --break-system-packages --ignore-installed --no-cache-dir "gflow-cli==${GFLOW_VERSION}" mcp httpx uvicorn python-multipart \
    && python3 -m playwright install --with-deps chromium \
    && chmod -R a+rX /opt/pw-browsers

RUN useradd -m -u 10000 -s /bin/bash flow \
    && mkdir -p /data/output /data/tasks /app \
    && chown -R flow:flow /data /home/flow

WORKDIR /app
COPY server.py /app/server.py
COPY docker/supervisord.conf /etc/supervisor/conf.d/gflow.conf
COPY docker/entrypoint.sh /entrypoint.sh
COPY docker/auto-login.sh /usr/local/bin/gflow-auto-login.sh
COPY docker/novnc-index.html /usr/share/novnc/index.html
RUN chmod +x /entrypoint.sh /usr/local/bin/gflow-auto-login.sh

EXPOSE 9008 6080
VOLUME ["/data", "/home/flow/.local/share/gflow-cli"]

HEALTHCHECK --interval=30s --timeout=10s --start-period=20s \
  CMD sh -c 'code=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:9008/api/v1/models); [ "$code" = 200 ] || [ "$code" = 401 ]'

ENTRYPOINT ["/entrypoint.sh"]
