# FLUX API — n8n Workspace

n8n workflows that call the local [FLUX.1 Image Generation API](../README.md).

## Prerequisites

1. **FLUX API running** on the DGX Spark (`docker compose up -d` in the repo root).
2. **n8n can reach the API** — set `FLUX_API_URL` to a URL n8n can access (not `localhost` if n8n is remote).
3. **n8n environment variables** (copy from [`.env.example`](./.env.example)):

| Variable | Required | Description |
|----------|----------|-------------|
| `FLUX_API_URL` | Yes | e.g. `http://192.168.1.50:8000` |
| `FLUX_BEARER_TOKEN` | Yes | Same as `BEARER_TOKEN` in flux-api `.env` |
| `FLUX_POLL_INTERVAL_MS` | No | Poll interval while generating (default `3000`) |
| `FLUX_POLL_MAX_ATTEMPTS` | No | Max polls before timeout (default `120`) |

## Workflows

| Workflow | Webhook path | What it does |
|----------|--------------|--------------|
| **FLUX API — Telegram Bot** | Telegram bot commands | Full FLUX API via `/` commands — generate, models, folders, images (`/help`) |
| **FLUX API — Generate from Prompt Link** | `GET /webhook/flux/prompt?prompt=...` | Clickable link — generates image, redirects to PNG |
| **FLUX API — Generate Image** | `POST /webhook/flux/generate` | Submit prompt, poll until done, return image metadata + download URL |
| **FLUX API — List Available Models** | `GET /webhook/flux/models/available` | Returns `["schnell", "dev"]` |
| **FLUX API — Download Model** | `POST /webhook/flux/models/download` | Start HuggingFace weight download |

**Prompt links:** see [`prompt-links.md`](./prompt-links.md) for ready-made clickable URLs.

> Webhook URLs use your n8n base URL, e.g. `https://n8n.example.com/webhook/flux/generate`.

## Import manually

1. In n8n: **Workflows → Import from file**
2. Import each JSON from [`workflows/`](./workflows/)
3. Set environment variables
4. **Activate** each workflow

## Deployed on n8n (n8n-uet.izetmolla.com)

| Workflow | n8n ID |
|----------|--------|
| FLUX API — Telegram Bot | `BE4CJuQ3i1jDQ2yb` |
| FLUX API — Generate from Prompt Link | `LZlLlirXrQYkM56X` |
| FLUX API — Generate Image | `j9cNmJ9r7NmrqJde` |
| FLUX API — List Available Models | `VCXUfQjVht705Xg3` |
| FLUX API — Download Model | `wJLjzLGp466Xc51H` |

Workflows are redeployed with values from [`.env`](./.env) (`FLUX_API_URL`, `FLUX_BEARER_TOKEN`). **Publish (activate)** all workflows:

```bash
# Add N8N_API_KEY to n8n-workspace/.env (n8n → Settings → API), then:
./publish-all.sh
```

## Example: generate an image

```bash
curl -X POST "https://<n8n-host>/webhook/flux/generate" \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "simple sketch of a fox on a hill, pencil lineart, white background",
    "model": "schnell",
    "folder": "n8n-tests",
    "width": 1024,
    "height": 1024
  }'
```

**Response** (when done):

```json
{
  "job_id": "...",
  "status": "done",
  "filename": "20250609_123456_789012.png",
  "image_url": "/folders/n8n-tests/images/20250609_123456_789012.png",
  "image_download_url": "http://<flux-host>:8000/folders/n8n-tests/images/20250609_123456_789012.png"
}
```

## Example: download model weights first

```bash
curl -X POST "https://<n8n-host>/webhook/flux/models/download" \
  -H "Content-Type: application/json" \
  -d '{"model": "schnell"}'
```

Then poll `GET /models` on the FLUX API until `cached: true`, or call the list workflow and check download status via `GET /models` on FLUX API directly.

## Suggested order

1. **List Available Models** — confirm connectivity
2. **Download Model** — pull `schnell` weights (~20 GB, one-time)
3. **Generate Image** — create images from prompts
