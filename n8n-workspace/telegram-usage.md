# Telegram Bot — Commands

Workflow: **FLUX API — Telegram Bot** (`BE4CJuQ3i1jDQ2yb`)  
Credential: **Telegram account UET-SMG**  
Bot: **@uet_smg_bot**

## Status

Active on [n8n](https://n8n-uet.izetmolla.com/workflow/BE4CJuQ3i1jDQ2yb).

> Only one Telegram trigger per bot is allowed.

## All commands

Send `/help` in chat for the live command list.

### Generation

| Command | Description |
|---------|-------------|
| `/gn prompt` | Quick generate — saves to **your folder** (`tg-<user_id>`), sends photo |
| `/create folder "prompt"` | Generate 1024×1024 image (default model: schnell) |
| `/create folder dev "prompt"` | Generate with FLUX dev model |
| `/myphotos` | Send all images from your personal folder |
| `/status job_id` | Poll a generation job |

### Edit (img2img)

| Command / action | Description |
|------------------|-------------|
| Send a **photo with caption** | Caption is used as the edit prompt; edit starts immediately |
| Send a **photo** (no caption) | Bot asks for a prompt; reply with plain text |
| Plain text reply | Runs img2img edit when a photo is pending |
| `/edit_cancel` | Discard pending photo |

If you send multiple photos while one is pending, only the first is kept; extras are ignored.

**Setup:** add `TELEGRAM_BOT_TOKEN` (from @BotFather) to `n8n-workspace/.env`, then rebuild and deploy:

```bash
python3 build-telegram-workflow.py
./deploy-telegram.sh
```

### Models

| Command | Description |
|---------|-------------|
| `/models` | List models with cache/load/download status |
| `/available` | List downloadable model names |
| `/install schnell` | Download model weights from HuggingFace |

### Folders & images

| Command | Description |
|---------|-------------|
| `/folders` | List all image folders |
| `/mkdir name` | Create a folder |
| `/images folder` | List images in a folder |
| `/show folder file` | Send an image to chat |
| `/get folder file` | Alias for `/show` |
| `/zip folder` | Send folder as ZIP file |
| `/delete folder file` | Delete one image |
| `/delfolder folder` | Delete folder and all images |

### System

| Command | Description |
|---------|-------------|
| `/health` | FLUX API health (CUDA, models, folders) |
| `/help` | Full command reference |

## Examples

```
/gn a cute cat on a windowsill
/install schnell
/create fox-sketches "simple sketch of a fox on a hill"
/folders
/images fox-sketches
/show fox-sketches 20250609_120000_123456.png
/zip fox-sketches
/status 550e8400-e29b-41d4-a716-446655440000
```

## First-time setup

Download model weights before generating:

```
/install schnell
/models
```

Wait until `cached=true` in `/models`, then use `/create`.

## Rebuild workflow

```bash
python3 build-telegram-workflow.py
# deploy + publish (needs N8N_API_KEY in .env):
./deploy-telegram.sh
# or all workflows:
./publish-all.sh
```
