#!/usr/bin/env bash
# FLUX API CLI — list/install models and generate images via curl.
# Works on the host (reads .env) or inside the container (docker exec).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONTAINER_CLI_PATH="/app/run.sh"
CONTAINER_NAME="${FLUX_CONTAINER_NAME:-flux-api}"

# Set FLUX_IN_DOCKER=1 in the flux-api image (not generic /.dockerenv — dev shells may have that too).
in_flux_api_container() {
  [[ -n "${FLUX_IN_DOCKER:-}" ]]
}

# Host shortcut: ./run.sh --docker models list  →  docker exec flux-api /app/run.sh ...
if [[ "${1:-}" == "--docker" ]] && ! in_flux_api_container; then
  shift
  if ! command -v docker >/dev/null 2>&1; then
    echo "Error: docker not found (install Docker or run without --docker)" >&2
    exit 1
  fi
  if ! docker ps --format '{{.Names}}' | grep -qx "${CONTAINER_NAME}"; then
    echo "Error: container '${CONTAINER_NAME}' is not running" >&2
    echo "Start it with: docker compose up -d" >&2
    exit 1
  fi
  exec docker exec -i "${CONTAINER_NAME}" "${CONTAINER_CLI_PATH}" "$@"
fi

if in_flux_api_container; then
  API_URL="${API_URL:-http://127.0.0.1:8000}"
  TOKEN="${BEARER_TOKEN:?BEARER_TOKEN not set in container environment}"
else
  if [[ -f "${SCRIPT_DIR}/.env" ]]; then
    set -a
    # shellcheck disable=SC1091
    source "${SCRIPT_DIR}/.env"
    set +a
  fi
  API_URL="${API_URL:-http://localhost:${API_PORT:-8000}}"
  TOKEN="${BEARER_TOKEN:?Set BEARER_TOKEN in .env}"
fi

API_URL="${API_URL%/}"
AUTH=(-H "Authorization: Bearer ${TOKEN}")

usage() {
  cat <<EOF
FLUX API CLI

Usage:
  ./run.sh models list                 List models (cache / load status)
  ./run.sh models available            List downloadable model names
  ./run.sh models install <name>       Download model weights (polls progress)
  ./run.sh models progress <name>        Watch an in-progress download

  ./run.sh jobs list                   List queued/running jobs with progress %
    --active                           Only queued + running (default)
    --all                              Include done/failed jobs
    --watch                            Refresh every few seconds

  ./run.sh generate --prompt <text>    Queue image generation and wait for result
    --folder, -f <name>                Output folder (optional)
    --model, -m <name>                 Model: schnell (default) or dev
    --width <px>                       Default: 1024
    --height <px>                      Default: 1024
    --output, -o <file.png>            Save image to file
    --no-wait                          Return job JSON without polling

  ./run.sh health                      API health check (no auth)

Docker (host → container):
  ./run.sh --docker models list
  ./run.sh --docker models install schnell
  ./run.sh --docker generate -p "a red apple" -f tests -o /data/images/tests/apple.png

  docker exec -it ${CONTAINER_NAME} ${CONTAINER_CLI_PATH} models list

Inside the container, API_URL defaults to http://127.0.0.1:8000 and BEARER_TOKEN
comes from the container environment. Save images under /data/images/ (host: ./data/images/).

Environment:
  BEARER_TOKEN            API auth token
  API_URL                 Base URL (host .env or container default)
  API_PORT                Host port when API_URL unset (default: 8000)
  FLUX_CONTAINER_NAME     Container for --docker (default: flux-api)
EOF
}

api_json() {
  local method="$1" path="$2"
  shift 2
  curl -sS -X "${method}" "${API_URL}${path}" "${AUTH[@]}" "$@"
}

pretty_json() {
  python3 -m json.tool 2>/dev/null || cat
}

format_bytes() {
  python3 -c "n=int('${1:-0}'); print(f'{n/1024/1024:.1f} MB' if n>=1024*1024 else f'{n/1024:.1f} KB' if n>=1024 else f'{n} B')"
}

show_download_progress() {
  local model="$1" body="$2"
  python3 -c "
import json, sys
d = json.loads(sys.argv[1])
model = sys.argv[2]
status = d.get('status', '')
if status in ('cached', 'done'):
    mb = d.get('bytes_downloaded_mb')
    suffix = f' ({mb:.1f} MB)' if mb else ''
    print(f'[{model}] complete{suffix} — {d.get(\"message\", status)}')
    sys.exit(0)
if status == 'failed':
    print(f'[{model}] failed — {d.get(\"error\") or d.get(\"message\")}', file=sys.stderr)
    sys.exit(1)
if status == 'idle':
    print(f'[{model}] idle — {d.get(\"message\", \"no download running\")}')
    sys.exit(3)

pf = d.get('percent_files')
pb = d.get('percent_bytes')
pct = pb if pb is not None else pf
fc, ft = d.get('files_completed'), d.get('files_total')
mb = d.get('bytes_downloaded_mb')
cur = d.get('current_file') or ''

parts = [f'[{model}] {status}']
if mb is not None and mb > 0:
    parts.append(f'{mb:.1f} MB')
if ft:
    parts.append(f'files {fc or 0}/{ft}')
if pct is not None:
    width = 28
    filled = int(width * float(pct) / 100)
    bar = '#' * filled + '-' * (width - filled)
    parts.append(f'[{bar}] {pct:.1f}%')
if cur:
    parts.append(cur[:48])
print(' '.join(parts))
sys.exit(2)
" "${body}" "${model}"
}

poll_model_download() {
  local model="$1"
  local poll_s="${FLUX_POLL_INTERVAL_MS:-3000}"
  poll_s="$(python3 -c "print(max(1, int(${poll_s})/1000))")"
  local max_attempts="${FLUX_DOWNLOAD_MAX_ATTEMPTS:-3600}"
  local body status_code=0

  for ((i = 0; i < max_attempts; i++)); do
    body="$(api_json GET "/models/${model}/download/status")"
    set +e
    show_download_progress "${model}" "${body}"
    status_code=$?
    set -e
    if [[ "${status_code}" -eq 0 ]]; then
      echo "${body}" | pretty_json
      return 0
    fi
    if [[ "${status_code}" -eq 1 ]]; then
      echo "${body}" | pretty_json >&2
      return 1
    fi
    if [[ "${status_code}" -eq 3 ]]; then
      echo "${body}" | pretty_json
      return 0
    fi
    sleep "${poll_s}"
  done
  echo "Timed out waiting for download of '${model}'." >&2
  return 1
}

resolve_output_path() {
  local path="$1"
  if [[ -z "${path}" ]]; then
    return 0
  fi
  if [[ "${path}" == /* ]]; then
    echo "${path}"
    return 0
  fi
  if in_flux_api_container; then
    echo "/data/images/${path}"
  else
    echo "${path}"
  fi
}

cmd_models() {
  local sub="${1:-}"
  shift || true
  case "${sub}" in
    list)
      api_json GET /models | pretty_json
      ;;
    available|names)
      api_json GET /models/available | pretty_json
      ;;
    install|download)
      local model="" wait=1
      while [[ $# -gt 0 ]]; do
        case "$1" in
          --no-wait) wait=0; shift ;;
          *)
            if [[ -z "${model}" ]]; then model="$1"; shift
            else echo "Unknown argument: $1" >&2; exit 1; fi
            ;;
        esac
      done
      if [[ -z "${model}" ]]; then
        echo "Usage: ./run.sh models install <schnell|dev> [--no-wait]" >&2
        exit 1
      fi
      local started
      started="$(api_json POST "/models/${model}/download")"
      echo "${started}" | pretty_json
      local post_status
      post_status="$(echo "${started}" | python3 -c "import sys,json; print(json.load(sys.stdin).get('status',''))")"
      if [[ "${wait}" -eq 0 || "${post_status}" == "already_cached" ]]; then
        return 0
      fi
      echo "Watching download progress (Ctrl+C to stop watching; download continues in API)..." >&2
      poll_model_download "${model}"
      ;;
    progress|watch)
      local model="${1:-}"
      if [[ -z "${model}" ]]; then
        echo "Usage: ./run.sh models progress <schnell|dev>" >&2
        exit 1
      fi
      poll_model_download "${model}"
      ;;
    *)
      echo "Unknown models command: ${sub:-}" >&2
      echo "Use: list | available | install <name> | progress <name>" >&2
      exit 1
      ;;
  esac
}

show_jobs_table() {
  local body="$1"
  python3 -c "
import json, sys
data = json.loads(sys.argv[1])
gpu = data.get('gpu') or {}
print(f\"Jobs: {data.get('total', 0)} shown | queued={data.get('queued', 0)} running={data.get('running', 0)} done={data.get('done', 0)} failed={data.get('failed', 0)}\")
if gpu.get('cuda_available'):
    compat = 'ok' if gpu.get('compatible') else 'WARN: PyTorch may lack GB10 kernels'
    mem = gpu.get('memory_mb')
    mem_s = f'{mem:.0f} MB' if mem is not None else 'n/a'
    print(f\"GPU: {gpu.get('device')} ({gpu.get('arch', '?')}) VRAM in use: {mem_s} [{compat}]\")
else:
    print('GPU: not available (generation will fail or use CPU)')
jobs = data.get('jobs') or []
if not jobs:
    print('(no jobs)')
    sys.exit(0)
cur = data.get('current_job_id')
if cur:
    print(f'Currently processing: {cur}')
print(f\"{'JOB':<38} {'STATUS':<8} {'WAIT':>4} {'PHASE':<18} {'PCT':>5}  {'MODEL':<8} PROMPT\")
print('-' * 118)
for j in jobs:
    jid = j.get('job_id', '')[:36]
    pct = j.get('progress_percent')
    pct_s = f\"{pct:5.1f}%\" if pct is not None else '    -'
    phase = (j.get('phase') or j.get('status') or '')[:18]
    prompt = (j.get('prompt') or '')[:36]
    if len(j.get('prompt') or '') > 36:
        prompt += '…'
    ahead = j.get('queue_ahead')
    wait_s = f'{ahead:4d}' if ahead is not None else '   -'
    step = ''
    sc, st = j.get('step_current'), j.get('step_total')
    if sc is not None and st:
        step = f' step {sc}/{st}'
    print(f\"{jid:<38} {j.get('status',''):<8} {wait_s} {phase:<18} {pct_s}  {j.get('model',''):<8} {prompt}{step}\")
" "${body}"
}

cmd_jobs() {
  local sub="${1:-list}"
  shift || true
  case "${sub}" in
    list|ls|queue)
      local scope="active" watch=0
      while [[ $# -gt 0 ]]; do
        case "$1" in
          --active) scope="active"; shift ;;
          --all) scope="all"; shift ;;
          --watch|-w) watch=1; shift ;;
          -h|--help)
            echo "Usage: ./run.sh jobs list [--active|--all] [--watch]"
            exit 0
            ;;
          *)
            echo "Unknown option: $1" >&2
            exit 1
            ;;
        esac
      done
      local query="/jobs"
      if [[ "${scope}" == "active" ]]; then
        query="/jobs?active_only=true"
      fi
      local poll_ms="${FLUX_POLL_INTERVAL_MS:-3000}"
      while true; do
        local body
        body="$(api_json GET "${query}")"
        if [[ "${watch}" -eq 0 ]]; then
          echo "${body}" | pretty_json
          echo ""
        fi
        show_jobs_table "${body}"
        if [[ "${watch}" -eq 0 ]]; then
          break
        fi
        sleep "$(python3 -c "print(${poll_ms}/1000)")"
        echo "" >&2
      done
      ;;
    *)
      echo "Unknown jobs command: ${sub:-}" >&2
      echo "Use: list [--active|--all] [--watch]" >&2
      exit 1
      ;;
  esac
}

cmd_generate() {
  local prompt="" folder="" model="schnell" width=1024 height=1024 output="" wait=1

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --prompt|-p) prompt="${2:?}"; shift 2 ;;
      --folder|-f) folder="${2:?}"; shift 2 ;;
      --model|-m) model="${2:?}"; shift 2 ;;
      --width) width="${2:?}"; shift 2 ;;
      --height) height="${2:?}"; shift 2 ;;
      --output|-o) output="${2:?}"; shift 2 ;;
      --no-wait) wait=0; shift ;;
      -h|--help)
        echo "Usage: ./run.sh generate --prompt <text> [--folder name] [--model schnell|dev] [--output file.png]"
        exit 0
        ;;
      *)
        echo "Unknown option: $1" >&2
        exit 1
        ;;
    esac
  done

  if [[ -z "${prompt}" ]]; then
    echo "Error: --prompt is required" >&2
    exit 1
  fi

  output="$(resolve_output_path "${output}")"

  local payload
  payload="$(
    PROMPT="${prompt}" FOLDER="${folder}" MODEL="${model}" WIDTH="${width}" HEIGHT="${height}" \
    python3 -c "
import json, os
p = {
    'prompt': os.environ['PROMPT'],
    'model': os.environ.get('MODEL', 'schnell'),
    'width': int(os.environ.get('WIDTH', 1024)),
    'height': int(os.environ.get('HEIGHT', 1024)),
}
if os.environ.get('FOLDER'):
    p['folder'] = os.environ['FOLDER']
print(json.dumps(p))
"
  )"

  local queued
  queued="$(api_json POST /generate -H "Content-Type: application/json" -d "${payload}")"
  echo "${queued}" | pretty_json

  if [[ "${wait}" -eq 0 ]]; then
    return 0
  fi

  local job_id status
  job_id="$(echo "${queued}" | python3 -c "import sys,json; print(json.load(sys.stdin)['job_id'])")"
  echo "Polling job ${job_id}..." >&2

  local poll_ms="${FLUX_POLL_INTERVAL_MS:-3000}"
  local max_attempts="${FLUX_POLL_MAX_ATTEMPTS:-120}"

  for ((i = 0; i < max_attempts; i++)); do
    status="$(api_json GET "/status/${job_id}")"
    local state
    state="$(echo "${status}" | python3 -c "import sys,json; print(json.load(sys.stdin).get('status',''))")"
    if [[ "${state}" == "done" || "${state}" == "failed" ]]; then
      break
    fi
    sleep "$(python3 -c "print(${poll_ms}/1000)")"
  done

  echo "${status}" | pretty_json

  state="$(echo "${status}" | python3 -c "import sys,json; print(json.load(sys.stdin).get('status',''))")"
  if [[ "${state}" != "done" ]]; then
    echo "Generation did not complete successfully." >&2
    exit 1
  fi

  local image_path
  image_path="$(echo "${status}" | python3 -c "import sys,json; print(json.load(sys.stdin).get('image_url',''))")"
  if [[ -z "${image_path}" ]]; then
    echo "No image_url in response." >&2
    exit 1
  fi

  if [[ -n "${output}" ]]; then
    mkdir -p "$(dirname "${output}")"
    curl -sS -o "${output}" "${API_URL}${image_path}" "${AUTH[@]}"
    echo "Saved: ${output}" >&2
    if in_flux_api_container && [[ "${output}" == /data/images/* ]]; then
      echo "Host path: ./data/images/${output#/data/images/}" >&2
    fi
  else
    echo "Image: ${API_URL}${image_path}" >&2
    if in_flux_api_container; then
      echo "Tip: use -o /data/images/<folder>/<name>.png to save on the mounted volume" >&2
    fi
  fi
}

cmd_health() {
  curl -sS "${API_URL}/health" | pretty_json
}

main() {
  local cmd="${1:-help}"
  shift || true

  case "${cmd}" in
    models) cmd_models "$@" ;;
    jobs|queue) cmd_jobs "$@" ;;
    generate|gen) cmd_generate "$@" ;;
    health) cmd_health ;;
    help|-h|--help) usage ;;
    *)
      echo "Unknown command: ${cmd}" >&2
      usage >&2
      exit 1
      ;;
  esac
}

main "$@"
