# FLUX Prompt Links

Clickable URLs that generate an image and redirect to the PNG when done.

**Base URL:** `https://n8n-uet.izetmolla.com/webhook/flux/prompt`

> Workflows must be **active** in n8n. First run may take a minute while the model loads.

## Quick links

### Fox sketch (default)
[Generate fox sketch](https://n8n-uet.izetmolla.com/webhook/flux/prompt?prompt=simple%20sketch%20of%20a%20fox%20on%20a%20hill%2C%20pencil%20lineart%2C%20white%20background)

### Mountain landscape
[Generate mountain landscape](https://n8n-uet.izetmolla.com/webhook/flux/prompt?prompt=serene%20mountain%20landscape%20at%20sunset%2C%20oil%20painting%20style&folder=landscapes)

### Cyberpunk city
[Generate cyberpunk city](https://n8n-uet.izetmolla.com/webhook/flux/prompt?prompt=futuristic%20cyberpunk%20city%20street%20at%20night%2C%20neon%20lights%2C%20rain&width=1024&height=1024)

## Query parameters

| Parameter | Required | Default | Description |
|-----------|----------|---------|-------------|
| `prompt` | Yes | — | Image description |
| `model` | No | `schnell` | `schnell` or `dev` |
| `folder` | No | `prompt-links` | Output folder on FLUX API |
| `width` | No | `1024` | Image width (px) |
| `height` | No | `1024` | Image height (px) |
| `negative_prompt` | No | — | Things to avoid |
| `seed` | No | random | Reproducibility seed |

## Build your own link

```
https://n8n-uet.izetmolla.com/webhook/flux/prompt?prompt=YOUR+PROMPT+HERE
```

URL-encode the prompt (spaces → `%20`, commas → `%2C`).

**Example curl** (returns 302 redirect to the image):

```bash
curl -L "https://n8n-uet.izetmolla.com/webhook/flux/prompt?prompt=a%20red%20apple%20on%20white%20background" -o apple.png
```

## JSON API (POST)

For programmatic use with a JSON body, use the **Generate Image** workflow instead:

```
POST https://n8n-uet.izetmolla.com/webhook/flux/generate
```
