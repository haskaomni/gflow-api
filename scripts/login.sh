#!/usr/bin/env bash
# 在容器里启动 Google 登录；到 noVNC 桌面完成账号登录，直到 Flow 编辑器出现。
set -euo pipefail
C=${1:-gflow-api}
ARCH=$(docker exec "$C" dpkg --print-architecture)
BROWSER=internal
if [ "$ARCH" = "amd64" ]; then BROWSER=chrome; fi
echo "容器架构: $ARCH，登录浏览器: $BROWSER"
echo "请打开 http://<主机>:6080 （noVNC），在 Chrome 里登录 Google 并进入到 Flow 编辑器。"
docker exec -it -u flow -e DISPLAY=:99 "$C" gflow auth login --browser "$BROWSER"
