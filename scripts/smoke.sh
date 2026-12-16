#!/usr/bin/env bash
# 自检：读 token、模型列表、Flow 余额（不生成、不扣费）。
set -euo pipefail
C=${1:-gflow-api}
TOK=$(docker exec "$C" sh -c 'cat /data/daemon.token 2>/dev/null || true')
if [ -z "$TOK" ]; then echo "没有 /data/daemon.token，若用了 GFLOW_MCP_TOKEN 环境变量请自行 export TOKEN"; exit 1; fi
BASE=${BASE:-http://127.0.0.1:9008}
echo "== GET /api/v1/models =="
curl -fsS -H "Authorization: Bearer $TOK" "$BASE/api/v1/models" | head -c 400; echo
echo "== MCP credits_get =="
curl -fsS -X POST "$BASE/mcp" -H "Authorization: Bearer $TOK" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"credits_get","arguments":{}}}' | head -c 500; echo
