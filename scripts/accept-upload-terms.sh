#!/usr/bin/env bash
# i2v 前置：记录账号持有者对本 profile 的视频上传条款确认（按提示输入 profile 名 default）。
set -euo pipefail
C=${1:-gflow-api}
docker exec -it -e DISPLAY=:99 "$C" gflow auth accept-upload-terms
