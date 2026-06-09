#!/usr/bin/env bash
# Activate (publish) all FLUX n8n workflows on the remote instance.
# Requires N8N_API_KEY in n8n-workspace/.env (create at n8n → Settings → API).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${SCRIPT_DIR}/.env"

if [[ -f "${ENV_FILE}" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "${ENV_FILE}"
  set +a
fi

: "${N8N_BASE_URL:=${N8N_WEBHOOK_BASE_URL:-https://n8n-uet.izetmolla.com}}"
: "${N8N_API_KEY:?Set N8N_API_KEY in n8n-workspace/.env (n8n → Settings → API)}"

N8N_BASE_URL="${N8N_BASE_URL%/}"

declare -A WORKFLOWS=(
  ["BE4CJuQ3i1jDQ2yb"]="FLUX API — Telegram Bot"
  ["LZlLlirXrQYkM56X"]="FLUX API — Generate from Prompt Link"
  ["j9cNmJ9r7NmrqJde"]="FLUX API — Generate Image"
  ["VCXUfQjVht705Xg3"]="FLUX API — List Available Models"
  ["wJLjzLGp466Xc51H"]="FLUX API — Download Model"
)

ok=0
fail=0

for id in "${!WORKFLOWS[@]}"; do
  name="${WORKFLOWS[$id]}"
  response="$(curl -sS -w "\n%{http_code}" -X POST \
    "${N8N_BASE_URL}/api/v1/workflows/${id}/activate" \
    -H "X-N8N-API-KEY: ${N8N_API_KEY}" \
    -H "Content-Type: application/json" \
    -d '{}')"
  body="${response%$'\n'*}"
  code="${response##*$'\n'}"

  if [[ "${code}" == "200" ]] && echo "${body}" | grep -q '"active":true'; then
    echo "✓ ${name} (${id})"
    ((ok++)) || true
  else
    echo "✗ ${name} (${id}) — HTTP ${code}"
    echo "  ${body}" | head -c 300
    echo
    ((fail++)) || true
  fi
done

echo
echo "Published ${ok}/$((ok + fail)) workflows."
[[ "${fail}" -eq 0 ]]
