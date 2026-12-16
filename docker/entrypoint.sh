#!/usr/bin/env bash
# gflow-api container entrypoint: prepare volumes, optional VNC password, then supervisord.
set -euo pipefail

mkdir -p /data/output /data/tasks /home/flow/.local/share/gflow-cli
chown -R flow:flow /data /home/flow

# 可选：给 noVNC 桌面设密码（公开网络务必设置，否则任何能访问 6080 的人都能操作 Chrome）
export X11VNC_EXTRA_ARGS=""
if [[ -n "${VNC_PASSWORD:-}" ]]; then
  install -m 600 /dev/null /run/vnc.pass
  x11vnc -storepasswd "$VNC_PASSWORD" /run/vnc.pass >/dev/null 2>&1
  export X11VNC_EXTRA_ARGS="-rfbauth /run/vnc.pass"
  echo "[gflow-api] VNC password enabled"
else
  echo "[gflow-api] WARNING: VNC has no password. Set VNC_PASSWORD or keep port 6080 private."
fi

if [[ -n "${GFLOW_MCP_TOKEN:-}" ]]; then
  echo "[gflow-api] API token from GFLOW_MCP_TOKEN"
else
  echo "[gflow-api] API token: /data/daemon.token（首次启动会自动生成并打印在下方日志）"
fi

exec /usr/bin/supervisord -c /etc/supervisor/supervisord.conf
