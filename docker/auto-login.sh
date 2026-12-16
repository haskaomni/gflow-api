#!/usr/bin/env bash
# 首次启动且未检测到 Google 登录态时，自动在 :99 拉起浏览器等待登录，避免打开 noVNC 看到黑屏。
# 设 GFLOW_AUTO_LOGIN=0 可关闭此行为。
set -euo pipefail

if [[ "${GFLOW_AUTO_LOGIN:-1}" == "0" || "${GFLOW_AUTO_LOGIN:-1}" == "false" ]]; then
  echo "[gflow-api] GFLOW_AUTO_LOGIN disabled; skipping auto-login"
  exit 0
fi

has_auth() {
  local d
  for d in /home/flow/.local/share/gflow-cli/profile_*; do
    [[ -d "$d" ]] || continue
    if [[ -s "$d/.gflow_account" && -s "$d/Default/Cookies" ]]; then
      return 0
    fi
  done
  return 1
}

if has_auth; then
  echo "[gflow-api] 检测到已有 Google 登录态，跳过自动拉起登录浏览器"
  exit 0
fi

# 等待 Xvfb :99 就绪
for _ in $(seq 1 30); do
  [[ -S /tmp/.X11-unix/X99 ]] && break
  sleep 0.5
done
if [[ ! -S /tmp/.X11-unix/X99 ]]; then
  echo "[gflow-api] Xvfb :99 未就绪，跳过自动登录" >&2
  exit 0
fi

ARCH=$(dpkg --print-architecture)
BROWSER="internal"
if [[ "$ARCH" == "amd64" ]]; then BROWSER="chrome"; fi

fast_fails=0
while ! has_auth; do
  # 清理上次异常残留的锁（前提：当前无 chrome 进程运行）
  if ! pgrep -x chrome >/dev/null 2>&1; then
    rm -f /home/flow/.local/share/gflow-cli/profile_*/Singleton* \
          /home/flow/.local/share/gflow-cli/locks/*.lock 2>/dev/null || true
  fi

  echo "[gflow-api] 未检测到 Google 登录态，自动拉起浏览器（$BROWSER）…"
  echo "[gflow-api] 请打开 noVNC（默认 http://127.0.0.1:6080）完成 Google 登录直到 Flow 编辑器出现。"

  t0=$(date +%s)
  if DISPLAY=:99 gflow auth login --browser "$BROWSER"; then
    if has_auth; then
      echo "[gflow-api] Google 登录完成，API 已就绪！"
      exit 0
    fi
  fi
  elapsed=$(( $(date +%s) - t0 ))

  if has_auth; then
    echo "[gflow-api] Google 登录完成，API 已就绪！"
    exit 0
  fi

  if (( elapsed < 10 )); then
    fast_fails=$((fast_fails + 1))
    if (( fast_fails >= 3 )); then
      echo "[gflow-api] 自动拉起浏览器连续快速失败（可能缺少 SYS_ADMIN / seccomp 配置），已停止重试；可稍后手动执行 ./scripts/login.sh。" >&2
      exit 0
    fi
    sleep 15
  else
    fast_fails=0
    echo "[gflow-api] 登录窗口已超时或关闭且尚未完成登录，5 秒后重新拉起…"
    sleep 5
  fi
done
