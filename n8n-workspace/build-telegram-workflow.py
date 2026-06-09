#!/usr/bin/env python3
"""Build flux-telegram-create.json from embedded route + handler logic."""

import json
import os
import sys
from pathlib import Path


def _load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        val = val.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), val)


_load_env_file(Path(__file__).parent / ".env")

BASE_URL = os.getenv("FLUX_API_URL", "http://192.168.80.248:8000").rstrip("/")
TOKEN = os.getenv("FLUX_BEARER_TOKEN", "change-me-secret")
N8N_URL = os.getenv("N8N_WEBHOOK_BASE_URL", "https://n8n-uet.izetmolla.com").rstrip("/")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CRED = {"telegramApi": {"id": "QvBMEbwPATFj3PSB", "name": "Telegram account UET-SMG"}}

ROUTE_JS = r"""
const msg = $input.first().json.message;
const text = (msg.text || msg.caption || '').trim();
const chatId = msg.chat.id;
const userId = msg.from?.id;
const userFolder = userId != null ? `tg-${userId}` : 'public';

function out(command, extra = {}) {
  return [{ json: { chat_id: chatId, user_id: userId, user_folder: userFolder, command, ...extra } }];
}

if (/^\/help(?:@\w+)?(?:\s|$)/i.test(text)) return out('help');
if (/^\/health(?:@\w+)?(?:\s|$)/i.test(text)) return out('health');
if (/^\/models(?:@\w+)?(?:\s|$)/i.test(text)) return out('models');
if (/^\/available(?:@\w+)?(?:\s|$)/i.test(text)) return out('available');
if (/^\/myphotos(?:@\w+)?(?:\s|$)/i.test(text)) return out('myphotos');

let m;
if ((m = text.match(/^\/install(?:@\w+)?\s+(\S+)/i))) return out('install', { model: m[1] });
if ((m = text.match(/^\/status(?:@\w+)?\s+(\S+)/i))) return out('status', { job_id: m[1] });
if (/^\/folders(?:@\w+)?(?:\s|$)/i.test(text)) return out('folders');
if ((m = text.match(/^\/mkdir(?:@\w+)?\s+(\S+)/i))) return out('mkdir', { folder: m[1] });
if ((m = text.match(/^\/images(?:@\w+)?\s+(\S+)/i))) return out('images', { folder: m[1] });
if ((m = text.match(/^\/(?:show|get)(?:@\w+)?\s+(\S+)\s+(\S+)/i))) {
  return out('show', { folder: m[1], filename: m[2] });
}
if ((m = text.match(/^\/zip(?:@\w+)?\s+(\S+)/i))) return out('zip', { folder: m[1] });
if ((m = text.match(/^\/delete(?:@\w+)?\s+(\S+)\s+(\S+)/i))) {
  return out('delete', { folder: m[1], filename: m[2] });
}
if ((m = text.match(/^\/delfolder(?:@\w+)?\s+(\S+)/i))) return out('delfolder', { folder: m[1] });

if ((m = text.match(/^\/gn(?:@\w+)?\s+(.+)/i))) {
  let prompt = m[1].trim();
  if ((prompt.startsWith('"') && prompt.endsWith('"')) || (prompt.startsWith("'") && prompt.endsWith("'"))) {
    prompt = prompt.slice(1, -1);
  }
  if (!prompt) {
    return out('error', { text: 'Prompt required.\n\n/gn a cute cat on a windowsill\n/gn "your prompt here"' });
  }
  return out('gn', { prompt });
}

if ((m = text.match(/^\/create(?:@\w+)?\s+(\S+)\s+(.+)/i))) {
  const folder = m[1];
  let rest = m[2].trim();
  let model = 'schnell';
  if (/^(schnell|dev)\s+/i.test(rest)) {
    const parts = rest.match(/^(schnell|dev)\s+(.+)/i);
    model = parts[1].toLowerCase();
    rest = parts[2].trim();
  }
  let prompt = rest;
  if ((prompt.startsWith('"') && prompt.endsWith('"')) || (prompt.startsWith("'") && prompt.endsWith("'"))) {
    prompt = prompt.slice(1, -1);
  }
  if (!prompt) return out('error', { text: 'Invalid /create — prompt is required.\n\n/create folder "prompt"\n/create folder dev "prompt"' });
  return out('create', { folder, model, prompt });
}

if (/^\/edit_cancel(?:@\w+)?(?:\s|$)/i.test(text)) return out('edit_cancel', {});

const photos = msg.photo;
if (photos && photos.length) {
  const staticData = $getWorkflowStaticData('global');
  if (!staticData.pendingEdit) staticData.pendingEdit = {};
  const key = String(chatId);
  const fileId = photos[0].file_id;
  const caption = (msg.caption || '').trim();

  if (staticData.pendingEdit[key] && !caption) {
    return out('edit_extra_photo', {});
  }

  // Photo caption is the edit prompt — start immediately (unless it is a /command)
  if (caption && !/^\//.test(caption)) {
    delete staticData.pendingEdit[key];
    return out('edit_run', { prompt: caption, file_id: fileId });
  }

  if (staticData.pendingEdit[key]) {
    return out('edit_extra_photo', {});
  }
  staticData.pendingEdit[key] = { file_id: fileId, at: Date.now() };
  return out('edit_await_prompt', {});
}

if (text && !/^\//.test(text)) {
  const staticData = $getWorkflowStaticData('global');
  const pending = staticData.pendingEdit?.[String(chatId)];
  if (pending) {
    const age = Date.now() - (pending.at || 0);
    if (age > 10 * 60 * 1000) {
      delete staticData.pendingEdit[String(chatId)];
      return out('error', { text: 'Your photo upload expired (10 min). Send a new photo to start editing.' });
    }
    delete staticData.pendingEdit[String(chatId)];
    return out('edit_run', { prompt: text.trim(), file_id: pending.file_id });
  }
}

if (/^\//.test(text)) return out('error', { text: 'Unknown command. Send /help for the full command list.' });
return [];
""".strip()

HANDLER_JS = rf"""
const baseUrl = '{BASE_URL}'.replace(/\/$/, '');
const token = '{TOKEN}';
const telegramToken = {json.dumps(TELEGRAM_BOT_TOKEN)};
const n8nUrl = '{N8N_URL}';
const headers = {{ Authorization: `Bearer ${{token}}` }};
const pollMs = 3000;
const maxAttempts = 600;
const myPhotosMax = 30;

const input = $input.first().json;
const {{ chat_id, command, user_folder }} = input;

function ok(reply_type, fields) {{
  return [{{ json: {{ chat_id, status: 'ok', reply_type, ...fields }} }}];
}}
function photoItem(caption, image_download_url) {{
  return {{ json: {{ chat_id, status: 'ok', reply_type: 'photo', caption, image_download_url }} }};
}}
function err(text) {{
  return [{{ json: {{ chat_id, status: 'error', reply_type: 'text', text: String(text).slice(0, 4000) }} }}];
}}
function formatApiError(error, context) {{
  const parts = [];
  if (context) parts.push(context);

  let status = error.statusCode ?? error.httpCode ?? error.status ?? null;
  let detail = null;

  const tryParseDetail = (value) => {{
    if (value == null) return null;
    if (typeof value === 'string') {{
      const trimmed = value.trim();
      if (trimmed.startsWith('{{') || trimmed.startsWith('[')) {{
        try {{
          return tryParseDetail(JSON.parse(trimmed));
        }} catch {{
          return trimmed;
        }}
      }}
      const jsonMatch = trimmed.match(/\\{{[\\s\\S]*\\}}/);
      if (jsonMatch) {{
        try {{
          return tryParseDetail(JSON.parse(jsonMatch[0]));
        }} catch {{
          return trimmed;
        }}
      }}
      return trimmed;
    }}
    if (Array.isArray(value)) {{
      return value
        .map((item) => {{
          if (typeof item === 'string') return item;
          if (item && typeof item === 'object') {{
            const loc = Array.isArray(item.loc) ? item.loc.join('.') : '';
            const msg = item.msg || item.message || JSON.stringify(item);
            return loc ? `${{loc}}: ${{msg}}` : msg;
          }}
          return String(item);
        }})
        .join('\\n');
    }}
    if (typeof value === 'object') {{
      if (value.detail != null) return tryParseDetail(value.detail);
      if (value.message != null) return tryParseDetail(value.message);
      if (value.error != null) return tryParseDetail(value.error);
      return JSON.stringify(value);
    }}
    return String(value);
  }};

  const candidates = [
    error.response?.body,
    error.response?.data,
    error.response?.content,
    error.body,
    error.description,
    error.cause?.response?.body,
    error.cause?.response?.data,
    error.error,
    error.message,
  ];

  for (const candidate of candidates) {{
    detail = tryParseDetail(candidate);
    if (detail) break;
  }}

  if (status) parts.push(`HTTP ${{status}}`);
  parts.push(detail || error.message || String(error));
  return parts.join('\\n\\n');
}}

async function rawHttpRequest(opts) {{
  if (typeof $helpers !== 'undefined' && $helpers.httpRequest) {{
    return $helpers.httpRequest(opts);
  }}
  if (this && this.helpers && this.helpers.httpRequest) {{
    return this.helpers.httpRequest(opts);
  }}
  throw new Error(
    'HTTP helpers unavailable in n8n Code node. Enable n8n task runners or set NODE_FUNCTION_ALLOW_BUILTIN=* on the n8n server and restart.'
  );
}}

async function httpRequest(opts) {{
  try {{
    return await rawHttpRequest.call(this, opts);
  }} catch (error) {{
    const label = opts.method && opts.url ? `${{opts.method}} ${{opts.url}}` : 'HTTP request';
    throw new Error(formatApiError(error, label));
  }}
}}

async function api(method, path, body) {{
  const opts = {{ method, url: `${{baseUrl}}${{path}}`, headers, json: true }};
  if (body !== undefined) opts.body = body;
  return httpRequest.call(this, opts);
}}

function formatBytes(n) {{
  if (n == null) return '?';
  if (n >= 1024 * 1024) return `${{(n / 1024 / 1024).toFixed(1)}} MB`;
  if (n >= 1024) return `${{(n / 1024).toFixed(1)}} KB`;
  return `${{n}} B`;
}}
async function pollJob(jobId) {{
  let status;
  try {{
    status = await api.call(this, 'GET', `/status/${{jobId}}`);
  }} catch (error) {{
    throw new Error(formatApiError(error, `Polling job ${{jobId}}`));
  }}
  for (let i = 0; i < maxAttempts; i++) {{
    if (status.status === 'done' || status.status === 'failed') break;
    await new Promise((r) => setTimeout(r, pollMs));
    try {{
      status = await api.call(this, 'GET', `/status/${{jobId}}`);
    }} catch (error) {{
      throw new Error(formatApiError(error, `Polling job ${{jobId}}`));
    }}
  }}
  return status;
}}

function jobFailure(label, status, jobId) {{
  const lines = [`${{label}} failed`, `Job: ${{jobId}}`];
  if (status?.model) lines.push(`Model: ${{status.model}}`);
  if (status?.phase) lines.push(`Phase: ${{status.phase}}`);
  if (status?.error) lines.push(`Error: ${{status.error}}`);
  else lines.push('Error: Unknown error (no details returned by API)');
  return lines.join('\\n\\n');
}}

function helpText() {{
  return `FLUX Image Bot — Commands

GENERATION
/gn prompt — generate & save to your personal folder
/create folder "prompt"
/create folder dev "prompt"
/myphotos — send all your saved images
/status job_id

EDIT
Send a photo (optional caption = prompt) → edited image returned
Or send photo, then reply with prompt as a separate message
/edit_cancel — discard pending photo

MODELS
/models — cache & download status
/available — model names
/install schnell — download weights

FOLDERS
/folders — list folders
/mkdir name — create folder
/images folder — list images
/show folder file — send image
/get folder file — same as /show
/zip folder — send folder ZIP
/delete folder file — delete image
/delfolder folder — delete folder

SYSTEM
/health — API status
/help — this message

Examples:
/gn a cute cat on a windowsill
/create fox-sketches "sketch of a fox"
/install schnell
/images fox-sketches
/show fox-sketches 20250609_120000_123456.png

API: ${{baseUrl}}/docs`;
}}

async function downloadTelegramFile(fileId) {{
  if (!telegramToken) {{
    throw new Error(
      'TELEGRAM_BOT_TOKEN is not set. Add it to n8n-workspace/.env and run: python3 build-telegram-workflow.py && ./deploy-telegram.sh'
    );
  }}
  const fileInfo = await httpRequest.call(this, {{
    method: 'GET',
    url: `https://api.telegram.org/bot${{telegramToken}}/getFile?file_id=${{encodeURIComponent(fileId)}}`,
    json: true,
  }});
  if (!fileInfo.ok) {{
    throw new Error(
      `Telegram getFile failed${{fileInfo.description ? `: ${{fileInfo.description}}` : ''}}`
    );
  }}
  const fileBytes = await httpRequest.call(this, {{
    method: 'GET',
    url: `https://api.telegram.org/file/bot${{telegramToken}}/${{fileInfo.result.file_path}}`,
    encoding: 'arraybuffer',
  }});
  return Buffer.from(fileBytes);
}}

try {{
  switch (command) {{
    case 'help':
      return ok('text', {{ text: helpText() }});

    case 'health': {{
      const h = await httpRequest({{ method: 'GET', url: `${{baseUrl}}/health`, json: true }});
      const lines = [
        `Status: ${{h.status}}`,
        `CUDA: ${{h.cuda_available}}`,
        `GPU: ${{h.gpu || 'n/a'}}`,
        `Loaded models: ${{(h.models_loaded || []).join(', ') || 'none'}}`,
        `Cached: ${{Object.entries(h.models_cached || {{}}).map(([k,v]) => `${{k}}=${{v}}`).join(', ')}}`,
        `Folders: ${{h.folder_count ?? '?'}}`,
        `Jobs in memory: ${{h.jobs_in_memory ?? '?'}}`,
        `Default model: ${{h.default_model}}`,
      ];
      return ok('text', {{ text: lines.join('\\n') }});
    }}

    case 'models': {{
      const models = await api('GET', '/models');
      const lines = models.map((m) => {{
        const flags = [m.cached ? 'cached' : 'not cached', m.loaded ? 'loaded' : 'not loaded'];
        if (m.download_status) flags.push(`download: ${{m.download_status}}`);
        return `• ${{m.key}} — ${{flags.join(', ')}}\\n  ${{m.description}}`;
      }});
      return ok('text', {{ text: `Models (${{models.length}}):\\n\\n${{lines.join('\\n\\n')}}` }});
    }}

    case 'available': {{
      const data = await api('GET', '/models/available');
      return ok('text', {{ text: `Available models:\\n${{data.models.map((m) => `• ${{m}}`).join('\\n')}}\\n\\nUse /install <name> to download.` }});
    }}

    case 'install': {{
      const model = (input.model || 'schnell').toLowerCase();
      const res = await api('POST', `/models/${{model}}/download`);
      if (res.status === 'already_cached') {{
        return ok('text', {{ text: res.message || `Model ${{model}} is already cached.` }});
      }}
      let last = null;
      const downloadPolls = 2400;
      for (let i = 0; i < downloadPolls; i++) {{
        last = await api('GET', `/models/${{model}}/download/status`);
        if (last.status === 'cached' || last.status === 'done' || last.status === 'failed') break;
        await new Promise((r) => setTimeout(r, pollMs));
      }}
      const p = last || {{}};
      const lines = [
        `Model: ${{model}}`,
        `Status: ${{p.status || res.status}}`,
        p.bytes_downloaded_mb != null && p.bytes_downloaded_mb > 0 ? `Downloaded: ${{p.bytes_downloaded_mb}} MB` : null,
        p.files_total != null ? `Files: ${{p.files_completed || 0}}/${{p.files_total}} (${{p.percent_files ?? '?'}}%)` : null,
        p.current_file ? `File: ${{p.current_file}}` : null,
        p.error ? `Error: ${{p.error}}` : null,
        (p.status === 'done' || p.status === 'cached') ? '\\nReady — use /create to generate.' : '\\nStill downloading? Check /models',
      ].filter(Boolean);
      return ok('text', {{ text: lines.join('\\n') }});
    }}

    case 'status': {{
      let job;
      try {{
        job = await api.call(this, 'GET', `/status/${{input.job_id}}`);
      }} catch (error) {{
        return err(formatApiError(error, `Status for job ${{input.job_id}}`));
      }}
      const lines = [
        `Job: ${{job.job_id}}`,
        `Type: ${{job.job_type || 'generate'}}`,
        `Status: ${{job.status}}`,
        `Model: ${{job.model}}`,
        `Prompt: ${{job.prompt}}`,
      ];
      if (job.strength != null) lines.push(`Strength: ${{job.strength}}`);
      if (job.folder) lines.push(`Folder: ${{job.folder}}`);
      if (job.filename) lines.push(`File: ${{job.filename}}`);
      if (job.error) lines.push(`Error: ${{job.error}}`);
      if (job.status === 'done' && job.folder && job.filename) {{
        lines.push(`\\nUse: /show ${{job.folder}} ${{job.filename}}`);
      }}
      return ok('text', {{ text: lines.join('\\n') }});
    }}

    case 'folders': {{
      const folders = await api('GET', '/folders');
      if (!folders.length) return ok('text', {{ text: 'No folders yet. Use /mkdir name or /create folder "prompt".' }});
      const lines = folders.map((f) => `• ${{f.name}} — ${{f.image_count}} image(s), ${{(f.size_bytes / 1024).toFixed(1)}} KB`);
      return ok('text', {{ text: `Folders (${{folders.length}}):\\n\\n${{lines.join('\\n')}}` }});
    }}

    case 'mkdir': {{
      const res = await api('POST', '/folders', {{ name: input.folder, unique_name: true }});
      return ok('text', {{ text: res.created ? `Created folder: ${{res.name}}` : `Folder already exists: ${{res.name}}` }});
    }}

    case 'images': {{
      const images = await api('GET', `/folders/${{input.folder}}/images`);
      if (!images.length) return ok('text', {{ text: `Folder "${{input.folder}}" has no images.` }});
      const lines = images.map((img) => `• ${{img.filename}} (${{(img.size_bytes / 1024).toFixed(1)}} KB)`);
      const tail = images.length > 15 ? `\\n...and ${{images.length - 15}} more` : '';
      return ok('text', {{ text: `Images in "${{input.folder}}" (${{images.length}}):\\n\\n${{lines.slice(0, 15).join('\\n')}}${{tail}}\\n\\n/show ${{input.folder}} <filename>` }});
    }}

    case 'show': {{
      const url = `${{baseUrl}}/folders/${{input.folder}}/images/${{input.filename}}`;
      return ok('photo', {{
        image_download_url: url,
        caption: `${{input.folder}}/${{input.filename}}`,
      }});
    }}

    case 'zip': {{
      const url = `${{baseUrl}}/folders/${{input.folder}}/download`;
      return ok('document', {{
        document_download_url: url,
        document_filename: `${{input.folder}}.zip`,
        caption: `ZIP: ${{input.folder}}`,
      }});
    }}

    case 'delete': {{
      await httpRequest({{
        method: 'DELETE',
        url: `${{baseUrl}}/folders/${{input.folder}}/images/${{input.filename}}`,
        headers,
      }});
      return ok('text', {{ text: `Deleted ${{input.folder}}/${{input.filename}}` }});
    }}

    case 'delfolder': {{
      await httpRequest({{
        method: 'DELETE',
        url: `${{baseUrl}}/folders/${{input.folder}}`,
        headers,
      }});
      return ok('text', {{ text: `Deleted folder: ${{input.folder}}` }});
    }}

    case 'gn': {{
      const prompt = input.prompt;
      const folder = input.user_folder || user_folder;
      let queued;
      try {{
        queued = await api.call(this, 'POST', '/generate', {{
          prompt, model: 'schnell', folder, width: 1024, height: 1024,
        }});
      }} catch (error) {{
        return err(formatApiError(error, 'Submitting generation job'));
      }}
      let status;
      try {{
        status = await pollJob.call(this, queued.job_id);
      }} catch (error) {{
        return err(error.message || String(error));
      }}
      if (status.status === 'failed') {{
        return err(jobFailure('Generation', status, queued.job_id));
      }}
      if (status.status !== 'done') {{
        return err(`Timed out waiting for job ${{queued.job_id}}. Try /status ${{queued.job_id}}`);
      }}
      const imageUrl = status.image_url ? `${{baseUrl}}${{status.image_url}}` : null;
      if (!imageUrl) return err('Generation finished but no image URL returned.');
      return ok('photo', {{
        image_download_url: imageUrl,
        caption: `${{prompt}}\\n(saved: ${{folder}})`,
      }});
    }}

    case 'create': {{
      const {{ folder, prompt, model }} = input;
      let queued;
      try {{
        queued = await api.call(this, 'POST', '/generate', {{
          prompt, model, folder, width: 1024, height: 1024,
        }});
      }} catch (error) {{
        return err(formatApiError(error, 'Submitting generation job'));
      }}
      let status;
      try {{
        status = await pollJob.call(this, queued.job_id);
      }} catch (error) {{
        return err(error.message || String(error));
      }}
      if (status.status === 'failed') {{
        return err(jobFailure('Generation', status, queued.job_id));
      }}
      if (status.status !== 'done') {{
        return err(`Timed out waiting for job ${{queued.job_id}}. Try /status ${{queued.job_id}}`);
      }}
      const imageUrl = status.image_url ? `${{baseUrl}}${{status.image_url}}` : null;
      if (!imageUrl) return err('Generation finished but no image URL returned.');
      return ok('photo', {{
        image_download_url: imageUrl,
        caption: `${{folder}}: ${{prompt}}`,
      }});
    }}

    case 'edit_await_prompt':
      return ok('text', {{
        text: 'Photo received. Send your edit prompt as a plain message.\\n\\n/edit_cancel — discard this photo',
      }});

    case 'edit_extra_photo':
      return ok('text', {{
        text: 'Using your first photo — extra photos ignored.\\n\\nSend your edit prompt when ready, or /edit_cancel to start over.',
      }});

    case 'edit_cancel': {{
      const staticData = $getWorkflowStaticData('global');
      if (staticData.pendingEdit?.[String(chat_id)]) {{
        delete staticData.pendingEdit[String(chat_id)];
        return ok('text', {{ text: 'Pending edit cancelled.' }});
      }}
      return ok('text', {{ text: 'No pending photo to cancel.' }});
    }}

    case 'edit_run': {{
      const {{ prompt, file_id }} = input;
      if (!prompt) return err('Prompt is required.');
      let fileBuf;
      try {{
        fileBuf = await downloadTelegramFile.call(this, file_id);
      }} catch (error) {{
        return err(formatApiError(error, 'Downloading photo from Telegram'));
      }}
      let queued;
      try {{
        queued = await api.call(this, 'POST', '/edit/json', {{
          prompt,
          image_base64: fileBuf.toString('base64'),
          model: 'schnell',
          folder: input.user_folder || user_folder,
          strength: 0.85,
        }});
      }} catch (error) {{
        return err(formatApiError(error, 'Submitting edit job'));
      }}
      let status;
      try {{
        status = await pollJob.call(this, queued.job_id);
      }} catch (error) {{
        return err(error.message || String(error));
      }}
      if (status.status === 'failed') {{
        return err(jobFailure('Edit', status, queued.job_id));
      }}
      if (status.status !== 'done') {{
        return err(`Timed out waiting for job ${{queued.job_id}}. Try /status ${{queued.job_id}}`);
      }}
      const imageUrl = status.image_url ? `${{baseUrl}}${{status.image_url}}` : null;
      if (!imageUrl) return err('Edit finished but no image URL returned.');
      const folder = input.user_folder || user_folder;
      return ok('photo', {{
        image_download_url: imageUrl,
        caption: `${{prompt}}\\n(saved: ${{folder}})`,
      }});
    }}

    case 'myphotos': {{
      const folder = input.user_folder || user_folder;
      let images = [];
      try {{
        images = await api.call(this, 'GET', `/folders/${{folder}}/images`);
      }} catch (error) {{
        const msg = error.message || String(error);
        if (msg.includes('404') || /not found/i.test(msg)) {{
          return ok('text', {{
            text: `No photos yet in your folder (${{folder}}).\\n\\nUse /gn prompt or send a photo to edit.`,
          }});
        }}
        return err(formatApiError(error, 'Listing your photos'));
      }}
      if (!images.length) {{
        return ok('text', {{
          text: `Your folder (${{folder}}) is empty.\\n\\nUse /gn prompt or send a photo to edit.`,
        }});
      }}
      images.sort((a, b) => b.filename.localeCompare(a.filename));
      const total = images.length;
      const batch = images.slice(0, myPhotosMax);
      const items = batch.map((img, i) =>
        photoItem(`${{i + 1}}/${{total}} — ${{img.filename}}`, `${{baseUrl}}/folders/${{folder}}/images/${{img.filename}}`)
      );
      if (total > myPhotosMax) {{
        items.push({{
          json: {{
            chat_id,
            status: 'ok',
            reply_type: 'text',
            text: `Showing ${{myPhotosMax}} of ${{total}} photos from ${{folder}}.\\n\\n/zip ${{folder}} — download all as ZIP`,
          }},
        }});
      }} else {{
        items.push({{
          json: {{
            chat_id,
            status: 'ok',
            reply_type: 'text',
            text: `Sent ${{total}} photo(s) from your folder: ${{folder}}`,
          }},
        }});
      }}
      return items;
    }}

    case 'error':
      return err(input.text || 'Invalid command.');

    default:
      return err(`Unhandled command: ${{command}}`);
  }}
}} catch (error) {{
  return err(formatApiError(error, command ? `Command: /${{command}}` : 'Unexpected error'));
}}
""".strip()

def code_node(node_id, name, pos, js_code, *, type_version=2):
    params = {
        "mode": "runOnceForAllItems",
        "jsCode": js_code,
    }
    if type_version >= 2:
        params["language"] = "javaScript"
    return {
        "id": node_id,
        "name": name,
        "type": "n8n-nodes-base.code",
        "typeVersion": type_version,
        "position": pos,
        "parameters": params,
    }

workflow = {
    "name": "FLUX API — Telegram Bot",
    "nodes": [
        {
            "id": "e1b2c3d4-0001-4000-8000-000000000001",
            "name": "Telegram Trigger",
            "type": "n8n-nodes-base.telegramTrigger",
            "typeVersion": 1.3,
            "position": [0, 0],
            "parameters": {"updates": ["message"]},
            "credentials": CRED,
            "webhookId": "52e88211-5fe1-49a7-ab1b-6aabab19f69a",
        },
        code_node("e1b2c3d4-0002-4000-8000-000000000002", "Route Command", [260, 0], ROUTE_JS),
        # v1 Code node exposes this.helpers.httpRequest (v2 sandbox often lacks $helpers).
        code_node("e1b2c3d4-0003-4000-8000-000000000003", "API Handler", [520, 0], HANDLER_JS, type_version=1),
        {
            "id": "e1b2c3d4-0004-4000-8000-000000000004",
            "name": "Reply Router",
            "type": "n8n-nodes-base.switch",
            "typeVersion": 3.2,
            "position": [780, 0],
            "parameters": {
                "rules": {
                    "values": [
                        {
                            "conditions": {
                                "options": {"version": 2, "leftValue": "", "caseSensitive": True, "typeValidation": "strict"},
                                "conditions": [{
                                    "id": "r-text",
                                    "leftValue": "={{ $json.reply_type }}",
                                    "rightValue": "text",
                                    "operator": {"type": "string", "operation": "equals"},
                                }],
                                "combinator": "and",
                            },
                            "renameOutput": True,
                            "outputKey": "text",
                        },
                        {
                            "conditions": {
                                "options": {"version": 2, "leftValue": "", "caseSensitive": True, "typeValidation": "strict"},
                                "conditions": [{
                                    "id": "r-photo",
                                    "leftValue": "={{ $json.reply_type }}",
                                    "rightValue": "photo",
                                    "operator": {"type": "string", "operation": "equals"},
                                }],
                                "combinator": "and",
                            },
                            "renameOutput": True,
                            "outputKey": "photo",
                        },
                        {
                            "conditions": {
                                "options": {"version": 2, "leftValue": "", "caseSensitive": True, "typeValidation": "strict"},
                                "conditions": [{
                                    "id": "r-document",
                                    "leftValue": "={{ $json.reply_type }}",
                                    "rightValue": "document",
                                    "operator": {"type": "string", "operation": "equals"},
                                }],
                                "combinator": "and",
                            },
                            "renameOutput": True,
                            "outputKey": "document",
                        },
                    ]
                },
                "options": {},
            },
        },
        {
            "id": "e1b2c3d4-0005-4000-8000-000000000005",
            "name": "Send Text",
            "type": "n8n-nodes-base.telegram",
            "typeVersion": 1.2,
            "position": [1040, -120],
            "parameters": {
                "resource": "message",
                "operation": "sendMessage",
                "chatId": "={{ $json.chat_id }}",
                "text": "={{ $json.text }}",
                "additionalFields": {},
            },
            "credentials": CRED,
        },
        {
            "id": "e1b2c3d4-0006-4000-8000-000000000006",
            "name": "Download Photo",
            "type": "n8n-nodes-base.httpRequest",
            "typeVersion": 4.4,
            "position": [1040, 40],
            "parameters": {
                "method": "GET",
                "url": "={{ $json.image_download_url }}",
                "authentication": "none",
                "sendHeaders": True,
                "headerParameters": {"parameters": [{"name": "Authorization", "value": f"Bearer {TOKEN}"}]},
                "options": {"response": {"response": {"responseFormat": "file"}}},
            },
        },
        {
            "id": "e1b2c3d4-0007-4000-8000-000000000007",
            "name": "Send Photo",
            "type": "n8n-nodes-base.telegram",
            "typeVersion": 1.2,
            "position": [1280, 40],
            "parameters": {
                "resource": "message",
                "operation": "sendPhoto",
                "chatId": "={{ $json.chat_id }}",
                "binaryData": True,
                "binaryPropertyName": "data",
                "additionalFields": {
                    "caption": "={{ $json.caption || '' }}",
                },
            },
            "credentials": CRED,
        },
        {
            "id": "e1b2c3d4-0008-4000-8000-000000000008",
            "name": "Download Document",
            "type": "n8n-nodes-base.httpRequest",
            "typeVersion": 4.4,
            "position": [1040, 200],
            "parameters": {
                "method": "GET",
                "url": "={{ $json.document_download_url }}",
                "authentication": "none",
                "sendHeaders": True,
                "headerParameters": {"parameters": [{"name": "Authorization", "value": f"Bearer {TOKEN}"}]},
                "options": {"response": {"response": {"responseFormat": "file"}}},
            },
        },
        {
            "id": "e1b2c3d4-0009-4000-8000-000000000009",
            "name": "Send Document",
            "type": "n8n-nodes-base.telegram",
            "typeVersion": 1.2,
            "position": [1280, 200],
            "parameters": {
                "resource": "message",
                "operation": "sendDocument",
                "chatId": "={{ $json.chat_id }}",
                "binaryData": True,
                "binaryPropertyName": "data",
                "additionalFields": {
                    "caption": "={{ $json.caption || '' }}",
                    "fileName": "={{ $json.document_filename || 'download.zip' }}",
                },
            },
            "credentials": CRED,
        },
    ],
    "connections": {
        "Telegram Trigger": {"main": [[{"node": "Route Command", "type": "main", "index": 0}]]},
        "Route Command": {"main": [[{"node": "API Handler", "type": "main", "index": 0}]]},
        "API Handler": {"main": [[{"node": "Reply Router", "type": "main", "index": 0}]]},
        "Reply Router": {
            "main": [
                [{"node": "Send Text", "type": "main", "index": 0}],
                [{"node": "Download Photo", "type": "main", "index": 0}],
                [{"node": "Download Document", "type": "main", "index": 0}],
                [{"node": "Send Text", "type": "main", "index": 0}],
            ]
        },
        "Download Photo": {"main": [[{"node": "Send Photo", "type": "main", "index": 0}]]},
        "Download Document": {"main": [[{"node": "Send Document", "type": "main", "index": 0}]]},
    },
    "settings": {"executionOrder": "v1"},
}

out = Path(__file__).parent / "workflows" / "flux-telegram-create.json"
out.write_text(json.dumps(workflow, indent=2, ensure_ascii=False) + "\n")
print(f"Wrote {out} ({len(workflow['nodes'])} nodes)")
if not TELEGRAM_BOT_TOKEN:
    print(
        "Warning: TELEGRAM_BOT_TOKEN not set in n8n-workspace/.env — photo edit downloads will fail.",
        file=sys.stderr,
    )
