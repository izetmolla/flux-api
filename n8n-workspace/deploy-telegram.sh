#!/usr/bin/env bash
# Push flux-telegram-create.json to n8n and activate (publish).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${SCRIPT_DIR}/.env"
WORKFLOW_ID="BE4CJuQ3i1jDQ2yb"
WORKFLOW_JSON="${SCRIPT_DIR}/workflows/flux-telegram-create.json"

SKIP_ACTIVATE=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --skip-activate) SKIP_ACTIVATE=1; shift ;;
    -h|--help)
      echo "Usage: ./deploy-telegram.sh [--skip-activate]"
      echo "  --skip-activate  Update workflow only (skip publish; avoids rate limits)"
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

if [[ -f "${ENV_FILE}" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "${ENV_FILE}"
  set +a
fi

: "${N8N_BASE_URL:=${N8N_WEBHOOK_BASE_URL:-https://n8n-uet.izetmolla.com}}"
: "${N8N_API_KEY:?Set N8N_API_KEY in n8n-workspace/.env (n8n → Settings → API)}"
: "${N8N_ACTIVATE_RETRIES:=6}"
: "${N8N_ACTIVATE_DELAY_SEC:=5}"

N8N_BASE_URL="${N8N_BASE_URL%/}"

if [[ ! -f "${WORKFLOW_JSON}" ]]; then
  echo "Missing ${WORKFLOW_JSON} — run: python3 build-telegram-workflow.py" >&2
  exit 1
fi

echo "Building workflow from build-telegram-workflow.py..."
python3 "${SCRIPT_DIR}/build-telegram-workflow.py"

n8n_curl() {
  curl -sS -w "\n%{http_code}" "$@"
}

echo "Updating workflow ${WORKFLOW_ID} on ${N8N_BASE_URL}..."

payload="$(python3 -c "
import json, sys
wf = json.load(open('${WORKFLOW_JSON}'))
body = {
    'name': wf['name'],
    'nodes': wf['nodes'],
    'connections': wf['connections'],
    'settings': wf.get('settings', {'executionOrder': 'v1'}),
}
json.dump(body, sys.stdout)
")"

response="$(n8n_curl -X PUT \
  "${N8N_BASE_URL}/api/v1/workflows/${WORKFLOW_ID}" \
  -H "X-N8N-API-KEY: ${N8N_API_KEY}" \
  -H "Content-Type: application/json" \
  -d "${payload}")"
body="${response%$'\n'*}"
code="${response##*$'\n'}"

if [[ "${code}" != "200" ]]; then
  echo "Update failed — HTTP ${code}" >&2
  echo "${body}" | head -c 500 >&2
  exit 1
fi
echo "✓ Workflow updated"

if [[ "${SKIP_ACTIVATE}" -eq 1 ]]; then
  echo "Skipped activate (--skip-activate). Publish manually in n8n UI if needed."
  exit 0
fi

# n8n rate-limits rapid activate calls — wait and retry with backoff.
echo "Activating (publish)..."
attempt=1
while [[ "${attempt}" -le "${N8N_ACTIVATE_RETRIES}" ]]; do
  if [[ "${attempt}" -gt 1 ]]; then
    wait_s=$(( N8N_ACTIVATE_DELAY_SEC * (attempt - 1) ))
    echo "  Retry ${attempt}/${N8N_ACTIVATE_RETRIES} in ${wait_s}s (rate limit)..." >&2
    sleep "${wait_s}"
  else
    sleep "${N8N_ACTIVATE_DELAY_SEC}"
  fi

  response="$(n8n_curl -X POST \
    "${N8N_BASE_URL}/api/v1/workflows/${WORKFLOW_ID}/activate" \
    -H "X-N8N-API-KEY: ${N8N_API_KEY}" \
    -H "Content-Type: application/json" \
    -d '{}')"
  body="${response%$'\n'*}"
  code="${response##*$'\n'}"

  if [[ "${code}" == "200" ]] && echo "${body}" | grep -q '"active":true'; then
    echo "✓ Published: FLUX API — Telegram Bot (${WORKFLOW_ID})"
    echo "  /gn prompt — generates to user folder tg-<id> and sends photo"
    echo "  /myphotos — sends all images from your personal folder"
    exit 0
  fi

  if [[ "${code}" == "400" ]] && echo "${body}" | grep -qi 'too many requests'; then
    attempt=$((attempt + 1))
    continue
  fi

  echo "Activate failed — HTTP ${code}" >&2
  echo "${body}" | head -c 500 >&2
  exit 1
done

echo "Activate failed after ${N8N_ACTIVATE_RETRIES} retries (n8n rate limit)." >&2
echo "The workflow JSON was updated. Either:" >&2
echo "  1. Wait a minute and run: ./deploy-telegram.sh" >&2
echo "  2. Open n8n UI and click Publish on workflow ${WORKFLOW_ID}" >&2
echo "  3. Update only next time: ./deploy-telegram.sh --skip-activate" >&2
exit 1
