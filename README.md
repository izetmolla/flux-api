# FLUX.1 Image Generation API

Local FLUX.1 image generation served via FastAPI + Swagger UI, optimised for the NVIDIA DGX Spark (GB10 Grace Blackwell, 128 GB unified memory).

---

## Project layout

```
flux-api/
├── app/
│   └── main.py            ← FastAPI application
├── data/                  ← ALL runtime data lives here (bind-mounted)
│   ├── images/            ← generated PNGs, one subfolder per project
│   ├── models/            ← HuggingFace weights cache (~20 GB / model)
│   ├── loras/             ← drop .safetensors LoRA files here
│   └── logs/              ← uvicorn access + error logs
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── .env.example
├── .gitignore
└── .dockerignore
```

> **Nothing in `data/` is ever built into the Docker image.** Weights survive container rebuilds because `data/models/` is bind-mounted from the host.

---

## Docker image

### Build

```bash
# Standard build (uses default UID/GID 1000)
docker build -t flux-api .

# Match the image user to your host user (avoids permission issues on bind mounts)
docker build \
  --build-arg UID=$(id -u) \
  --build-arg GID=$(id -g) \
  -t flux-api .

# Tag for a registry
docker build -t your-registry/flux-api:latest .
```

### Run (standalone, without Compose)

```bash
docker run --rm -it \
  --gpus all \
  -p 8000:8000 \
  -v $(pwd)/data/images:/data/images \
  -v $(pwd)/data/models:/data/models \
  -v $(pwd)/data/loras:/data/loras \
  -v $(pwd)/data/logs:/data/logs \
  --env-file .env \
  flux-api
```

### Push to a registry

```bash
docker tag flux-api your-registry/flux-api:latest
docker push your-registry/flux-api:latest
```

### Useful Docker commands

```bash
# View container logs
docker logs -f <container_name>

# Open a shell inside a running container
docker exec -it <container_name> bash

# Inspect image layers / size
docker image inspect flux-api
docker history flux-api
```

---

## Quick start

```bash
# 1. Configure
cp .env.example .env
#    → set BEARER_TOKEN (required)
#    → set HF_TOKEN (required for FLUX.1-dev)
#    → set HOST_UID / HOST_GID (run: id -u && id -g)

# 2. Build & start
docker-compose up --build -d

# 3. Download model weights (one-time, ~20 GB, runs in background)
curl -X POST http://localhost:8000/models/schnell/download \
     -H "Authorization: Bearer your-token"

# 4. Watch download progress
curl http://localhost:8000/models \
     -H "Authorization: Bearer your-token"

# 5. Open Swagger UI
open http://localhost:8000/docs
```

### n8n integration

Pre-built workflows for image generation live in [`n8n-workspace/`](./n8n-workspace/). They call this API via webhooks and are deployed to your n8n instance — see the README there for setup (`FLUX_API_URL`, `FLUX_BEARER_TOKEN`).

---

## API overview

### Models


| Method | Endpoint                 | Description                              |
| ------ | ------------------------ | ---------------------------------------- |
| `GET`  | `/models`                | List models with cache + download status |
| `POST` | `/models/{key}/download` | Download weights in background           |


### Generation


| Method | Endpoint           | Description                               |
| ------ | ------------------ | ----------------------------------------- |
| `POST` | `/generate`        | Queue a job; returns `job_id` immediately |
| `GET`  | `/status/{job_id}` | Poll until `done` or `failed`             |


### Folders


| Method   | Endpoint                              | Description                              |
| -------- | ------------------------------------- | ---------------------------------------- |
| `GET`    | `/folders`                            | List all folders                         |
| `POST`   | `/folders`                            | Create a folder (unique name guaranteed) |
| `GET`    | `/folders/{folder}/images`            | List images in a folder                  |
| `GET`    | `/folders/{folder}/images/{filename}` | Download one image                       |
| `DELETE` | `/folders/{folder}/images/{filename}` | Delete one image                         |
| `GET`    | `/folders/{folder}/download`          | Download folder as `.zip`                |
| `DELETE` | `/folders/{folder}`                   | Delete folder + all images               |


All endpoints require `Authorization: Bearer <token>` except `GET /health`.

---

## Example: full generation flow

```bash
TOKEN="your-token"

# Generate into a named folder
JOB=$(curl -s -X POST http://localhost:8000/generate \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "simple sketch of a fox, pencil lineart, white background",
    "model": "schnell",
    "folder": "fox-sketches",
    "width": 512, "height": 512,
    "callback_url": "https://your-server.com/hooks/ready"
  }')

JOB_ID=$(echo $JOB | python3 -c "import sys,json; print(json.load(sys.stdin)['job_id'])")

# Poll status
curl -s http://localhost:8000/status/$JOB_ID \
  -H "Authorization: Bearer $TOKEN" | python3 -m json.tool

# Download as zip
curl -o fox-sketches.zip \
  http://localhost:8000/folders/fox-sketches/download \
  -H "Authorization: Bearer $TOKEN"
```

---

## Models


| Key                   | Repo             | Steps | CFG | Licence        |
| --------------------- | ---------------- | ----- | --- | -------------- |
| `schnell` *(default)* | `FLUX.1-schnell` | 1–4   | 0.0 | Apache 2.0     |
| `dev`                 | `FLUX.1-dev`     | 20–30 | 3.5 | Non-commercial |


FLUX.1-dev is a **gated model** — accept the licence at  
`https://huggingface.co/black-forest-labs/FLUX.1-dev` before downloading.

## Using a LoRA

1. Place your `.safetensors` file in `./data/loras/`
2. Set in `.env`:
  ```
   LORA_PATH=/data/loras/my_sketch.safetensors
   LORA_SCALE=0.85
  ```
3. Restart: `docker-compose up -d`

---

## Postback / webhook

Pass `callback_url` in the generate request. When the job finishes the API POSTs:

```json
{
  "job_id": "abc-123",
  "status": "done",
  "model": "schnell",
  "folder": "fox-sketches",
  "filename": "20251001_153045_123456.png",
  "image_url": "/folders/fox-sketches/images/20251001_153045_123456.png",
  "seed_used": 1234567,
  "prompt": "simple sketch of a fox...",
  "completed_at": "2025-10-01T15:30:45Z"
}
```

