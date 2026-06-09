"""
FLUX.1 Image Generation API  v3.0
─────────────────────────────────────────────────────────────────────────────
Models
  GET  /models/available          — list downloadable model names
  GET  /models                    — list all supported models + local cache status
  POST /models/{model_key}/download — download a model if not already cached
  GET  /models/{model_key}/download/status — poll download progress

Generation
  POST /generate                  — queue a job; choose model per-request
  POST /edit                      — upload image + prompt; queue img2img edit job
  POST /edit/json                 — same as /edit but image as base64 JSON body

Jobs
  GET  /jobs                      — list queued/running jobs with progress %
  GET  /status/{job_id}           — poll job status

Folders
  GET  /folders                              — list all folders
  POST /folders                              — create a named folder
  GET  /folders/{folder}/images              — list images in a folder
  GET  /folders/{folder}/images/{filename}   — download one image
  DELETE /folders/{folder}/images/{filename} — delete one image
  GET  /folders/{folder}/download            — download folder as zip
  DELETE /folders/{folder}                   — delete folder + contents

System
  GET  /health                    — no auth required
"""

import base64
import io
import os
import re
import uuid
import shutil
import asyncio
import zipfile
import threading
import time
import gc
from collections import deque
from dataclasses import dataclass
import httpx
import torch

from pathlib import Path
from datetime import datetime
from typing import Optional
from enum import Enum

from PIL import Image
from fastapi import FastAPI, HTTPException, Depends, BackgroundTasks, File, UploadFile, Form
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

# ── Config ────────────────────────────────────────────────────────────────────
BEARER_TOKEN   = os.getenv("BEARER_TOKEN", "change-me-secret")
HF_TOKEN       = os.getenv("HUGGING_FACE_HUB_TOKEN") or os.getenv("HF_TOKEN") or None
IMAGES_DIR     = Path(os.getenv("IMAGES_DIR", "/data/images"))
UPLOADS_DIR    = Path(os.getenv("UPLOADS_DIR", "/data/uploads"))
HF_CACHE_DIR   = Path(os.getenv("HF_HOME",    "/data/models"))
LORA_PATH      = os.getenv("LORA_PATH", "")
LORA_SCALE     = float(os.getenv("LORA_SCALE", "0.85"))
DEFAULT_STEPS  = int(os.getenv("DEFAULT_STEPS", "4"))       # Schnell default
DEFAULT_CFG    = float(os.getenv("DEFAULT_CFG", "0.0"))     # Schnell default
DEFAULT_WIDTH  = int(os.getenv("DEFAULT_WIDTH", "512"))
DEFAULT_HEIGHT = int(os.getenv("DEFAULT_HEIGHT", "512"))
DEFAULT_EDIT_STRENGTH = float(os.getenv("DEFAULT_EDIT_STRENGTH", "0.85"))
# Unload pipelines from VRAM after this many minutes without a queued generate/edit job.
# Set to 0 to disable idle unload.
MODEL_IDLE_UNLOAD_MINUTES = int(os.getenv("MODEL_IDLE_UNLOAD_MINUTES", "20"))
MODEL_IDLE_UNLOAD_SEC = MODEL_IDLE_UNLOAD_MINUTES * 60 if MODEL_IDLE_UNLOAD_MINUTES > 0 else 0
IDLE_UNLOAD_POLL_SEC = min(60, max(15, MODEL_IDLE_UNLOAD_SEC // 4 or 15))

IMAGES_DIR.mkdir(parents=True, exist_ok=True)
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
HF_CACHE_DIR.mkdir(parents=True, exist_ok=True)

# ── Model registry ────────────────────────────────────────────────────────────
# Each entry: hf_repo, recommended steps, recommended cfg, description
MODEL_REGISTRY = {
    "schnell": {
        "hf_repo":      "black-forest-labs/FLUX.1-schnell",
        "default_steps": 4,
        "default_cfg":   0.0,
        "description":  "FLUX.1 Schnell — distilled, 1-4 steps, fastest, Apache 2.0",
        "gated":        False,
    },
    "dev": {
        "hf_repo":      "black-forest-labs/FLUX.1-dev",
        "default_steps": 20,
        "default_cfg":   3.5,
        "description":  "FLUX.1 Dev — guidance-distilled, 20-30 steps, best quality, non-commercial",
        "gated":        True,
    },
}

DEFAULT_MODEL_KEY = os.getenv("DEFAULT_MODEL", "schnell")

# ── Pipeline cache  (one loaded pipe per model key) ───────────────────────────
_pipes:         dict[str, object]       = {}
_img2img_pipes: dict[str, object]       = {}
_pipe_locks:    dict[str, threading.Lock] = {k: threading.Lock() for k in MODEL_REGISTRY}

# Download progress tracking (model_key → status dict)
_download_status: dict[str, dict] = {}
_download_lock = threading.Lock()

# Idle unload — track last generate/edit prompt submission
_last_prompt_at: float = time.monotonic()
_activity_lock = threading.Lock()
_idle_unload_worker_started = False

# ── Helpers ───────────────────────────────────────────────────────────────────

def slugify(name: str) -> str:
    name = name.strip().lower()
    name = re.sub(r"[^\w\-]", "-", name)
    name = re.sub(r"-{2,}", "-", name).strip("-")
    return name or "folder"


def unique_folder(base: str) -> Path:
    slug = slugify(base)
    candidate = IMAGES_DIR / slug
    if not candidate.exists():
        return candidate
    counter = 2
    while True:
        candidate = IMAGES_DIR / f"{slug}_{counter}"
        if not candidate.exists():
            return candidate
        counter += 1


def ts_filename(ext: str = "png") -> str:
    """20250101_153045_123456.png — sortable, microsecond-unique."""
    return datetime.utcnow().strftime(f"%Y%m%d_%H%M%S_%f.{ext}")


def folder_path(folder: str) -> Path:
    p = IMAGES_DIR / slugify(folder)
    if not p.exists():
        raise HTTPException(status_code=404, detail=f"Folder '{folder}' not found")
    if not p.is_dir():
        raise HTTPException(status_code=400, detail=f"'{folder}' is not a directory")
    return p


def resolve_model_key(key: Optional[str]) -> str:
    k = (key or DEFAULT_MODEL_KEY).lower().strip()
    if k not in MODEL_REGISTRY:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown model '{k}'. Valid options: {list(MODEL_REGISTRY.keys())}",
        )
    return k


def model_cache_path(model_key: str) -> Path:
    """Returns the expected snapshot directory for a cached model."""
    repo = MODEL_REGISTRY[model_key]["hf_repo"]
    # HF stores as  models--org--name/snapshots/<hash>
    folder_name = "models--" + repo.replace("/", "--")
    return HF_CACHE_DIR / folder_name


def is_model_cached(model_key: str) -> bool:
    p = model_cache_path(model_key)
    if not p.exists():
        return False
    snapshots = list((p / "snapshots").glob("*")) if (p / "snapshots").exists() else []
    return len(snapshots) > 0


def model_cache_bytes(model_key: str) -> int:
    """Total bytes on disk for a model's HF cache (blobs only — avoids symlink double-count)."""
    p = model_cache_path(model_key)
    blobs = p / "blobs"
    if not blobs.is_dir():
        return 0
    total = 0
    for f in blobs.iterdir():
        if f.is_file():
            try:
                total += f.stat().st_size
            except OSError:
                pass
    return total


def model_cache_mb(model_key: str) -> float:
    return round(model_cache_bytes(model_key) / 1024 / 1024, 1)


# ── Pipeline loader ────────────────────────────────────────────────────────────

def get_pipeline(model_key: str, job_id: str | None = None):
    """Load (and cache) a pipeline for the given model key."""
    if model_key in _pipes:
        return _pipes[model_key]

    lock = _pipe_locks.setdefault(model_key, threading.Lock())
    with lock:
        if model_key in _pipes:
            return _pipes[model_key]

        from diffusers import FluxPipeline
        info   = MODEL_REGISTRY[model_key]
        hf_repo = info["hf_repo"]

        if job_id:
            _touch_job(job_id, phase="loading_pipeline", progress_percent=5.0)

        print(f"[FLUX] Loading pipeline: {model_key} ({hf_repo})")
        pipe = FluxPipeline.from_pretrained(
            hf_repo,
            torch_dtype=torch.bfloat16,
            cache_dir=str(HF_CACHE_DIR),
            token=HF_TOKEN,
        )

        if job_id:
            _touch_job(job_id, progress_percent=10.0)

        if not torch.cuda.is_available():
            raise RuntimeError("CUDA is not available — cannot load FLUX pipeline on GPU")

        # CPU offload: moves each component to GPU only when needed (lower peak RAM
        # during load; recommended for FLUX). Set FLUX_FULL_GPU=1 to load all weights
        # onto the device at once (faster inference, much higher peak memory).
        if os.getenv("FLUX_FULL_GPU", "").lower() in ("1", "true", "yes"):
            pipe.to("cuda")
        else:
            pipe.enable_model_cpu_offload()

        if job_id:
            _touch_job(job_id, progress_percent=15.0)

        if LORA_PATH:
            print(f"[FLUX] Attaching LoRA: {LORA_PATH}")
            pipe.load_lora_weights(LORA_PATH)
            pipe.fuse_lora(lora_scale=LORA_SCALE)

        _pipes[model_key] = pipe
        print(f"[FLUX] Pipeline ready: {model_key}")
    return _pipes[model_key]


def get_img2img_pipeline(model_key: str, job_id: str | None = None):
    """Load (and cache) an img2img pipeline for the given model key."""
    if model_key in _img2img_pipes:
        return _img2img_pipes[model_key]

    lock = _pipe_locks.setdefault(model_key, threading.Lock())
    with lock:
        if model_key in _img2img_pipes:
            return _img2img_pipes[model_key]

        from diffusers import FluxImg2ImgPipeline
        info    = MODEL_REGISTRY[model_key]
        hf_repo = info["hf_repo"]

        if job_id:
            _touch_job(job_id, phase="loading_pipeline", progress_percent=5.0)

        print(f"[FLUX] Loading img2img pipeline: {model_key} ({hf_repo})")
        pipe = FluxImg2ImgPipeline.from_pretrained(
            hf_repo,
            torch_dtype=torch.bfloat16,
            cache_dir=str(HF_CACHE_DIR),
            token=HF_TOKEN,
        )

        if job_id:
            _touch_job(job_id, progress_percent=10.0)

        if not torch.cuda.is_available():
            raise RuntimeError("CUDA is not available — cannot load FLUX pipeline on GPU")

        if os.getenv("FLUX_FULL_GPU", "").lower() in ("1", "true", "yes"):
            pipe.to("cuda")
        else:
            pipe.enable_model_cpu_offload()

        if job_id:
            _touch_job(job_id, progress_percent=15.0)

        if LORA_PATH:
            print(f"[FLUX] Attaching LoRA: {LORA_PATH}")
            pipe.load_lora_weights(LORA_PATH)
            pipe.fuse_lora(lora_scale=LORA_SCALE)

        _img2img_pipes[model_key] = pipe
        print(f"[FLUX] Img2img pipeline ready: {model_key}")
    return _img2img_pipes[model_key]


def _touch_prompt_activity():
    """Record that a generate/edit job was submitted (resets idle unload timer)."""
    global _last_prompt_at
    with _activity_lock:
        _last_prompt_at = time.monotonic()


def _seconds_since_last_prompt() -> float:
    with _activity_lock:
        return time.monotonic() - _last_prompt_at


def _unload_all_pipelines() -> list[str]:
    """Remove all loaded pipelines from memory and free GPU cache."""
    freed: list[str] = []
    for model_key in MODEL_REGISTRY:
        lock = _pipe_locks.setdefault(model_key, threading.Lock())
        with lock:
            if model_key in _pipes:
                del _pipes[model_key]
                freed.append(f"{model_key}:txt2img")
            if model_key in _img2img_pipes:
                del _img2img_pipes[model_key]
                freed.append(f"{model_key}:img2img")
    if freed:
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
            if hasattr(torch.cuda, "ipc_collect"):
                torch.cuda.ipc_collect()
        print(f"[FLUX] Idle unload — freed VRAM: {', '.join(freed)}")
    return freed


def _maybe_unload_idle_pipelines():
    """Unload cached pipelines when no prompts arrived within the idle window."""
    if MODEL_IDLE_UNLOAD_SEC <= 0:
        return
    if _seconds_since_last_prompt() < MODEL_IDLE_UNLOAD_SEC:
        return
    with _gen_queue_lock:
        if _current_job_id or _pending_generation:
            return
        if not _pipes and not _img2img_pipes:
            return
        _unload_all_pipelines()


def _idle_unload_worker():
    """Background thread: periodically unload models after idle timeout."""
    while True:
        time.sleep(IDLE_UNLOAD_POLL_SEC)
        try:
            _maybe_unload_idle_pipelines()
        except Exception as e:
            print(f"[FLUX] Idle unload check failed: {e}")


def _ensure_idle_unload_worker():
    global _idle_unload_worker_started
    if MODEL_IDLE_UNLOAD_SEC <= 0 or _idle_unload_worker_started:
        return
    t = threading.Thread(target=_idle_unload_worker, daemon=True, name="flux-idle-unload")
    t.start()
    _idle_unload_worker_started = True
    print(
        f"[FLUX] Idle unload enabled — pipelines evicted after "
        f"{MODEL_IDLE_UNLOAD_MINUTES} min without generate/edit prompts"
    )


def _round_dim(n: int) -> int:
    """FLUX expects dimensions divisible by 8."""
    return max(64, min(2048, (n // 8) * 8))


def _save_upload_bytes(data: bytes, job_id: str) -> Path:
    dest = UPLOADS_DIR / f"{job_id}_source.png"
    image = Image.open(io.BytesIO(data)).convert("RGB")
    image.save(str(dest), format="PNG")
    return dest


def _cleanup_upload(path: Path | None):
    if path and path.exists():
        try:
            path.unlink()
        except OSError:
            pass


def _publish_download_progress(model_key: str):
    """Recompute percent and on-disk size fields on the in-memory download status."""
    st = _download_status.get(model_key)
    if not st:
        return
    ft, fc = st.get("files_total"), st.get("files_completed")
    if ft:
        st["percent_files"] = round(100 * (fc or 0) / ft, 1)
    bt, bc = st.get("bytes_current_total"), st.get("bytes_current")
    if bt:
        st["percent_bytes"] = round(100 * (bc or 0) / bt, 1)
    downloaded = model_cache_bytes(model_key)
    st["bytes_downloaded"] = downloaded
    st["bytes_downloaded_mb"] = round(downloaded / 1024 / 1024, 1)


def _make_files_tqdm_class(track_key: str):
    """Build a tqdm subclass (not a lambda) for snapshot_download file progress."""
    from tqdm.auto import tqdm

    class FilesTqdm(tqdm):
        def update(self, n=1):
            result = super().update(n)
            with _download_lock:
                st = _download_status.get(track_key)
                if not st:
                    return result
                st["files_completed"] = int(self.n or 0)
                st["files_total"] = int(self.total) if self.total else st.get("files_total")
                if self.desc:
                    st["current_file"] = str(self.desc).strip()
                _publish_download_progress(track_key)
            return result

        def set_description(self, desc=None, refresh=True):
            result = super().set_description(desc, refresh)
            if desc:
                with _download_lock:
                    st = _download_status.get(track_key)
                    if st:
                        st["current_file"] = str(desc).strip()
            return result

    FilesTqdm.__name__ = "FilesTqdm"
    return FilesTqdm


def _do_download(model_key: str):
    """Background thread: pulls model weights via huggingface_hub snapshot_download."""
    from huggingface_hub import snapshot_download

    info    = MODEL_REGISTRY[model_key]
    hf_repo = info["hf_repo"]

    with _download_lock:
        _download_status[model_key] = {
            "status":           "downloading",
            "model_key":        model_key,
            "hf_repo":          hf_repo,
            "started_at":       datetime.utcnow().isoformat() + "Z",
            "finished_at":      None,
            "error":            None,
            "files_completed":  0,
            "files_total":      None,
            "percent_files":    None,
            "current_file":     None,
            "bytes_current":    0,
            "bytes_current_total": None,
            "percent_bytes":    None,
            "bytes_downloaded": 0,
            "bytes_downloaded_mb": 0.0,
        }

    print(f"[DOWNLOAD] Starting {model_key} ({hf_repo}) ...")
    try:
        snapshot_download(
            repo_id=hf_repo,
            cache_dir=str(HF_CACHE_DIR),
            ignore_patterns=["*.msgpack", "*.h5", "flax_model*"],
            tqdm_class=_make_files_tqdm_class(model_key),
            token=HF_TOKEN,
        )
        with _download_lock:
            _publish_download_progress(model_key)
            _download_status[model_key].update({
                "status":      "done",
                "finished_at": datetime.utcnow().isoformat() + "Z",
                "percent_files": 100.0,
            })
        print(f"[DOWNLOAD] Done: {model_key}")
    except Exception as e:
        with _download_lock:
            _download_status[model_key].update({
                "status":      "failed",
                "error":       str(e),
                "finished_at": datetime.utcnow().isoformat() + "Z",
            })
        print(f"[DOWNLOAD] Failed {model_key}: {e}")


# ── In-memory job store ────────────────────────────────────────────────────────
jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()

# Serial generation queue — only one image runs at a time; others wait in FIFO order.
_pending_generation: deque[tuple[str, str, object]] = deque()
_current_job_id: Optional[str] = None
_gen_queue_lock = threading.Lock()
_gen_queue_cond = threading.Condition(_gen_queue_lock)
_gen_worker_started = False


def _gpu_info() -> dict:
    """Runtime GPU diagnostics (GB10 / sm_121 needs PyTorch cu130+)."""
    if not torch.cuda.is_available():
        return {"cuda_available": False, "device": None, "memory_mb": None, "compatible": False}
    name = torch.cuda.get_device_name(0)
    props = torch.cuda.get_device_properties(0)
    arch = f"sm_{props.major}{props.minor}"
    arch_list = torch.cuda.get_arch_list() if hasattr(torch.cuda, "get_arch_list") else []
    has_blackwell = any(
        a.startswith("sm_12") or a.startswith("compute_12") for a in arch_list
    )
    # GB10 is sm_121; needs PyTorch cu130+ (sm_120 kernels). cu124 only ships up to sm_90a.
    compatible = props.major < 12 or has_blackwell
    mem = round(torch.cuda.memory_allocated(0) / 1024 / 1024, 1)
    return {
        "cuda_available": True,
        "device": name,
        "arch": arch,
        "memory_mb": mem,
        "compatible": compatible,
        "arch_list": arch_list,
    }


def _touch_job(job_id: str, **fields):
    with _jobs_lock:
        if job_id in jobs:
            jobs[job_id].update(fields)


def _queue_ahead(job_id: str) -> Optional[int]:
    """How many jobs will finish before this one starts (0 = running or next up)."""
    with _gen_queue_lock:
        if job_id == _current_job_id:
            return 0
        for i, (jid, _) in enumerate(_pending_generation):
            if jid == job_id:
                return i + (1 if _current_job_id else 0)
    return None


def _generation_worker():
    """Process queued generation jobs one at a time."""
    global _current_job_id
    while True:
        with _gen_queue_cond:
            while not _pending_generation:
                _gen_queue_cond.wait()
            job_id, kind, req = _pending_generation.popleft()
            _current_job_id = job_id
        try:
            if kind == "generate":
                run_generation(job_id, req)
            elif kind == "edit":
                run_edit(job_id, req)
            else:
                raise ValueError(f"Unknown job kind: {kind}")
        finally:
            with _gen_queue_lock:
                _current_job_id = None
                _gen_queue_cond.notify_all()


def _ensure_generation_worker():
    global _gen_worker_started
    _ensure_idle_unload_worker()
    with _gen_queue_lock:
        if _gen_worker_started:
            return
        t = threading.Thread(target=_generation_worker, daemon=True, name="flux-gen-worker")
        t.start()
        _gen_worker_started = True


def _enqueue_job(job_id: str, kind: str, req: object) -> int:
    """Add a job to the FIFO queue. Returns jobs_ahead (0 = next when queue drains)."""
    _touch_prompt_activity()
    _ensure_generation_worker()
    with _gen_queue_cond:
        jobs_ahead = len(_pending_generation) + (1 if _current_job_id else 0)
        _pending_generation.append((job_id, kind, req))
        _gen_queue_cond.notify()
    return jobs_ahead

# ── App ────────────────────────────────────────────────────────────────────────
app = FastAPI(
    title="FLUX.1 Image Generation API",
    docs_url=None,
    swagger_ui_parameters={"persistAuthorization": True},
    description="""
## FLUX.1 local image generation on DGX Spark

All endpoints (except `/health`) require `Authorization: Bearer <token>`.

### Supported models

| Key | Model | Steps | Speed |
|-----|-------|-------|-------|
| `schnell` *(default)* | FLUX.1-Schnell | 1–4 | Fastest |
| `dev` | FLUX.1-Dev | 20–30 | Best quality |

### Quick start
1. **POST /models/schnell/download** — pull weights if not cached (one-time, runs in background)
2. **GET  /models** — check cache status
3. **POST /generate** — submit prompt; set `model` to `schnell` or `dev`
4. **POST /edit** — upload image + prompt for img2img editing
5. **GET  /status/{job_id}** — poll until done

### Folder management
- **POST /folders** — create a folder (`unique_name=true` auto-appends `_2`, `_3` …)
- **GET  /folders/{folder}/download** — stream entire folder as `.zip`
- **DELETE /folders/{folder}** — delete folder + all images
    """,
    version="3.0.0",
    contact={"name": "Local AI Pipeline"},
    license_info={"name": "MIT"},
)

if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.on_event("startup")
async def _startup_idle_unload():
    _ensure_idle_unload_worker()


@app.get("/", include_in_schema=False)
async def root():
    """Redirect browsers to the interactive API docs."""
    return RedirectResponse(url="/docs")


@app.get("/docs", include_in_schema=False)
async def swagger_ui():
    """Swagger UI with self-hosted assets (works without CDN access)."""
    return get_swagger_ui_html(
        openapi_url="/openapi.json",
        title=f"{app.title} - Swagger UI",
        swagger_js_url="/static/swagger-ui-bundle.js",
        swagger_css_url="/static/swagger-ui.css",
        swagger_ui_parameters=app.swagger_ui_parameters,
    )


# ── Auth ───────────────────────────────────────────────────────────────────────
security = HTTPBearer()

def verify_token(credentials: HTTPAuthorizationCredentials = Depends(security)):
    if credentials.credentials != BEARER_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid or missing Bearer token")
    return credentials.credentials

# ── Schemas ────────────────────────────────────────────────────────────────────

class ModelKey(str, Enum):
    schnell = "schnell"
    dev     = "dev"


class AvailableModelsResponse(BaseModel):
    models: list[str] = Field(
        ...,
        description="Short model keys accepted by POST /models/{model_key}/download and the generate `model` field.",
        example=["schnell", "dev"],
    )


class ModelInfo(BaseModel):
    key:           str
    hf_repo:       str
    description:   str
    gated:         bool
    cached:        bool   = Field(..., description="True if weights are present in HF cache")
    loaded:        bool   = Field(..., description="True if pipeline is currently loaded in VRAM")
    default_steps: int
    default_cfg:   float
    download_status: Optional[str] = Field(None, description="none | downloading | done | failed")


class DownloadResponse(BaseModel):
    model_key:  str
    hf_repo:    str
    status:     str = Field(..., description="already_cached | started | downloading")
    message:    str


class DownloadProgressResponse(BaseModel):
    model_key:           str
    hf_repo:             Optional[str] = None
    status:              str = Field(..., description="idle | downloading | done | failed | cached")
    started_at:          Optional[str] = None
    finished_at:         Optional[str] = None
    error:               Optional[str] = None
    files_completed:     Optional[int] = None
    files_total:         Optional[int] = None
    percent_files:       Optional[float] = None
    current_file:        Optional[str] = None
    bytes_current:       Optional[int] = None
    bytes_current_total: Optional[int] = None
    percent_bytes:       Optional[float] = None
    bytes_downloaded:    Optional[int] = Field(None, description="Total bytes on disk in model cache")
    bytes_downloaded_mb: Optional[float] = Field(None, description="Total MB downloaded to model cache")
    message:             Optional[str] = None


def _download_size_fields(model_key: str, dl: Optional[dict] = None) -> dict:
    """Disk usage for progress responses (live during download)."""
    if dl and dl.get("bytes_downloaded_mb") is not None and dl.get("status") == "downloading":
        return {
            "bytes_downloaded": dl.get("bytes_downloaded"),
            "bytes_downloaded_mb": dl.get("bytes_downloaded_mb"),
        }
    mb = model_cache_mb(model_key)
    if mb <= 0:
        return {"bytes_downloaded": 0, "bytes_downloaded_mb": 0.0}
    return {
        "bytes_downloaded": model_cache_bytes(model_key),
        "bytes_downloaded_mb": mb,
    }


def build_download_progress(model_key: str) -> DownloadProgressResponse:
    info = MODEL_REGISTRY[model_key]
    dl = _download_status.get(model_key)
    if dl and dl.get("status") == "downloading":
        _publish_download_progress(model_key)
        dl = _download_status.get(model_key, dl)
        size = _download_size_fields(model_key, dl)
        return DownloadProgressResponse(
            model_key=model_key,
            hf_repo=dl.get("hf_repo", info["hf_repo"]),
            status="downloading",
            started_at=dl.get("started_at"),
            files_completed=dl.get("files_completed"),
            files_total=dl.get("files_total"),
            percent_files=dl.get("percent_files"),
            current_file=dl.get("current_file"),
            bytes_current=dl.get("bytes_current"),
            bytes_current_total=dl.get("bytes_current_total"),
            percent_bytes=dl.get("percent_bytes"),
            bytes_downloaded=size["bytes_downloaded"],
            bytes_downloaded_mb=size["bytes_downloaded_mb"],
            message=dl.get("current_file"),
        )
    if is_model_cached(model_key):
        size = _download_size_fields(model_key)
        return DownloadProgressResponse(
            model_key=model_key,
            hf_repo=info["hf_repo"],
            status="cached",
            bytes_downloaded=size["bytes_downloaded"],
            bytes_downloaded_mb=size["bytes_downloaded_mb"],
            message=f"Model '{model_key}' is cached ({size['bytes_downloaded_mb']} MB on disk).",
        )
    if not dl:
        return DownloadProgressResponse(
            model_key=model_key,
            hf_repo=info["hf_repo"],
            status="idle",
            message=f"No download in progress for '{model_key}'. POST /models/{model_key}/download to start.",
        )
    size = _download_size_fields(model_key, dl)
    msg = dl.get("error") or dl.get("current_file")
    if dl.get("status") == "done" and size["bytes_downloaded_mb"]:
        msg = f"Download complete ({size['bytes_downloaded_mb']} MB on disk)."
    return DownloadProgressResponse(
        model_key=model_key,
        hf_repo=dl.get("hf_repo", info["hf_repo"]),
        status=dl.get("status", "idle"),
        started_at=dl.get("started_at"),
        finished_at=dl.get("finished_at"),
        error=dl.get("error"),
        files_completed=dl.get("files_completed"),
        files_total=dl.get("files_total"),
        percent_files=dl.get("percent_files"),
        current_file=dl.get("current_file"),
        bytes_current=dl.get("bytes_current"),
        bytes_current_total=dl.get("bytes_current_total"),
        percent_bytes=dl.get("percent_bytes"),
        bytes_downloaded=size["bytes_downloaded"],
        bytes_downloaded_mb=size["bytes_downloaded_mb"],
        message=msg,
    )


class GenerateRequest(BaseModel):
    prompt: str = Field(
        ...,
        description="Text prompt describing the image to generate.",
        example="simple sketch of a fox on a hill, pencil lineart, white background",
        min_length=1,
        max_length=2000,
    )
    negative_prompt: Optional[str] = Field(
        None,
        description="Things to avoid in the image.",
        example="blurry, noisy, photorealistic, color",
    )
    model: ModelKey = Field(
        ModelKey.schnell,
        description=(
            "Model to use for generation.\n"
            "- `schnell` — fastest (1–4 steps, CFG 0.0), Apache 2.0\n"
            "- `dev`     — best quality (20–30 steps, CFG 3.5), non-commercial"
        ),
    )
    folder: Optional[str] = Field(
        None,
        description="Target folder name. Created automatically if it does not exist.",
        example="fox-sketches",
    )
    width:  int   = Field(DEFAULT_WIDTH,  ge=64, le=2048, description="Image width in pixels.")
    height: int   = Field(DEFAULT_HEIGHT, ge=64, le=2048, description="Image height in pixels.")
    num_inference_steps: Optional[int] = Field(
        None, ge=1, le=100,
        description="Denoising steps. Defaults to model recommended value (Schnell: 4, Dev: 20).",
    )
    guidance_scale: Optional[float] = Field(
        None, ge=0.0, le=20.0,
        description="CFG scale. Defaults to model recommended value (Schnell: 0.0, Dev: 3.5).",
    )
    seed: Optional[int] = Field(None, ge=0, description="Seed for reproducibility. Omit for random.")
    lora_scale: Optional[float] = Field(None, ge=0.0, le=2.0, description="Override LoRA strength.")
    callback_url: Optional[str] = Field(
        None,
        description="Webhook URL — receives a PostbackPayload POST when the job finishes.",
        example="https://your-server.com/hooks/image-ready",
    )


@dataclass
class EditJobParams:
    prompt: str
    source_path: Path
    model: "ModelKey"
    folder: Optional[str] = None
    strength: float = DEFAULT_EDIT_STRENGTH
    negative_prompt: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None
    num_inference_steps: Optional[int] = None
    guidance_scale: Optional[float] = None
    seed: Optional[int] = None
    callback_url: Optional[str] = None


class EditJsonRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=2000)
    image_base64: str = Field(..., description="Base64-encoded source image (PNG/JPEG/WebP).")
    negative_prompt: Optional[str] = None
    model: ModelKey = ModelKey.schnell
    folder: Optional[str] = None
    strength: float = Field(DEFAULT_EDIT_STRENGTH, ge=0.0, le=1.0)
    width: Optional[int] = Field(None, ge=64, le=2048)
    height: Optional[int] = Field(None, ge=64, le=2048)
    num_inference_steps: Optional[int] = Field(None, ge=1, le=100)
    guidance_scale: Optional[float] = Field(None, ge=0.0, le=20.0)
    seed: Optional[int] = Field(None, ge=0)
    callback_url: Optional[str] = None


class GenerateResponse(BaseModel):
    job_id:      str
    status:      str
    job_type:    str = Field("generate", description="generate | edit")
    prompt:      str
    model:       str
    folder:      Optional[str]
    steps:       int
    cfg:         float
    strength:    Optional[float] = Field(None, description="Img2img strength (edit jobs only)")
    queued_at:   str
    queue_ahead: int = Field(
        ...,
        description="Jobs that will finish before this one starts (0 = running now or next up)",
    )


class JobStatus(BaseModel):
    job_id:            str
    status:            str = Field(..., description="queued | running | done | failed")
    job_type:          str = Field("generate", description="generate | edit")
    phase:             Optional[str] = Field(
        None,
        description="queued | loading_pipeline | generating | saving | done | failed",
    )
    progress_percent:  Optional[float] = Field(
        None, description="0–100; inference steps drive 15–95% during generating",
    )
    step_current:      Optional[int] = None
    step_total:        Optional[int] = None
    queue_ahead:       Optional[int] = Field(
        None,
        description="Jobs ahead in queue (0 = running or next; null when done/failed)",
    )
    model:             str
    prompt:            str
    folder:            Optional[str]
    created_at:        str
    completed_at:      Optional[str]  = None
    filename:          Optional[str]  = None
    image_url:         Optional[str]  = None
    error:             Optional[str]  = None
    seed_used:         Optional[int]  = None
    width:             int
    height:            int
    steps:             int
    cfg:               float
    strength:          Optional[float] = Field(None, description="Img2img strength (edit jobs only)")


class JobListResponse(BaseModel):
    total:              int
    queued:             int
    running:            int
    done:               int
    failed:             int
    serial_queue:       bool = Field(True, description="Only one generation runs at a time")
    current_job_id:     Optional[str] = Field(None, description="Job ID currently generating")
    jobs:               list[JobStatus]
    gpu:                dict = Field(..., description="CUDA device info for the API process")


def _job_to_status(j: dict) -> JobStatus:
    ahead = _queue_ahead(j["job_id"]) if j["status"] in ("queued", "running") else None
    return JobStatus(
        job_id=j["job_id"],
        status=j["status"],
        job_type=j.get("job_type", "generate"),
        phase=j.get("phase"),
        progress_percent=j.get("progress_percent"),
        step_current=j.get("step_current"),
        step_total=j.get("step_total"),
        queue_ahead=ahead,
        model=j.get("model", DEFAULT_MODEL_KEY),
        prompt=j["prompt"],
        folder=j.get("folder"),
        created_at=j["created_at"],
        completed_at=j.get("completed_at"),
        filename=j.get("filename"),
        image_url=j.get("image_url"),
        error=j.get("error"),
        seed_used=j.get("seed_used"),
        width=j["width"],
        height=j["height"],
        steps=j.get("steps", DEFAULT_STEPS),
        cfg=j.get("cfg", DEFAULT_CFG),
        strength=j.get("strength"),
    )


class PostbackPayload(BaseModel):
    job_id:       str
    status:       str
    model:        str
    folder:       Optional[str]
    filename:     Optional[str]
    image_url:    Optional[str]
    seed_used:    Optional[int]
    prompt:       str
    completed_at: str
    error:        Optional[str] = None


class CreateFolderRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80, example="fox-sketches")
    unique_name: bool = Field(
        True,
        description="Append _2, _3 … if name is taken. False returns existing folder.",
    )


class CreateFolderResponse(BaseModel):
    name:    str
    created: bool
    path:    str


class FolderInfo(BaseModel):
    name:        str
    image_count: int
    size_bytes:  int
    created_at:  Optional[str]
    path:        str


class ImageInfo(BaseModel):
    filename:   str
    size_bytes: int
    created_at: str
    url:        str


# ── Postback helper ────────────────────────────────────────────────────────────

async def fire_postback(url: str, payload: dict):
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(url, json=payload)
            print(f"[POSTBACK] → {url}")
    except Exception as e:
        print(f"[POSTBACK] Failed → {url}: {e}")


# ── Generation worker ──────────────────────────────────────────────────────────

def run_generation(job_id: str, req: GenerateRequest):
    _touch_job(
        job_id,
        status="running",
        phase="loading_pipeline",
        progress_percent=0.0,
        step_current=None,
        step_total=None,
    )
    model_key = req.model.value
    info      = MODEL_REGISTRY[model_key]

    # Resolve step/cfg defaults per model
    steps = req.num_inference_steps if req.num_inference_steps is not None else info["default_steps"]
    cfg   = req.guidance_scale      if req.guidance_scale      is not None else info["default_cfg"]
    _touch_job(job_id, steps=steps, cfg=cfg, step_total=steps)

    try:
        pipe = get_pipeline(model_key, job_id=job_id)

        seed_used = req.seed
        if seed_used is None:
            seed_used = int(torch.randint(0, 2**31, (1,)).item())
        generator = torch.Generator("cuda").manual_seed(seed_used)

        _touch_job(
            job_id,
            phase="generating",
            progress_percent=15.0,
            step_current=0,
            step_total=steps,
        )

        def callback_on_step_end(pipe_obj, step_index, timestep, callback_kwargs):
            # Map denoising steps to 15–95% of overall progress.
            pct = 15.0 + (80.0 * (step_index + 1) / max(steps, 1))
            _touch_job(
                job_id,
                step_current=step_index + 1,
                progress_percent=round(min(pct, 95.0), 1),
            )
            return callback_kwargs

        kwargs = dict(
            prompt=req.prompt,
            width=req.width,
            height=req.height,
            num_inference_steps=steps,
            guidance_scale=cfg,
            generator=generator,
            callback_on_step_end=callback_on_step_end,
        )
        if req.negative_prompt:
            kwargs["negative_prompt"] = req.negative_prompt

        result = pipe(**kwargs)
        image  = result.images[0]

        _touch_job(job_id, phase="saving", progress_percent=98.0)

        # Resolve destination folder
        if req.folder:
            dest_dir = IMAGES_DIR / slugify(req.folder)
            dest_dir.mkdir(parents=True, exist_ok=True)
        else:
            dest_dir = IMAGES_DIR

        filename  = ts_filename("png")
        dest_path = dest_dir / filename
        image.save(str(dest_path))

        folder_slug = slugify(req.folder) if req.folder else None
        image_url   = (
            f"/folders/{folder_slug}/images/{filename}"
            if folder_slug else f"/images/{filename}"
        )

        _touch_job(
            job_id,
            status="done",
            phase="done",
            progress_percent=100.0,
            image_path=str(dest_path),
            image_url=image_url,
            filename=filename,
            folder=folder_slug,
            seed_used=seed_used,
            steps=steps,
            cfg=cfg,
            completed_at=datetime.utcnow().isoformat() + "Z",
        )

    except Exception as e:
        _touch_job(
            job_id,
            status="failed",
            phase="failed",
            error=str(e),
            completed_at=datetime.utcnow().isoformat() + "Z",
        )
        print(f"[FLUX] Job {job_id} failed: {e}")

    if req.callback_url:
        payload = PostbackPayload(
            job_id=job_id,
            status=jobs[job_id]["status"],
            model=model_key,
            folder=jobs[job_id].get("folder"),
            filename=jobs[job_id].get("filename"),
            image_url=jobs[job_id].get("image_url"),
            seed_used=jobs[job_id].get("seed_used"),
            prompt=req.prompt,
            completed_at=jobs[job_id]["completed_at"],
            error=jobs[job_id].get("error"),
        ).model_dump()
        asyncio.run(fire_postback(req.callback_url, payload))


def run_edit(job_id: str, req: EditJobParams):
    _touch_job(
        job_id,
        status="running",
        phase="loading_pipeline",
        progress_percent=0.0,
        step_current=None,
        step_total=None,
    )
    model_key = req.model.value
    info      = MODEL_REGISTRY[model_key]

    steps = req.num_inference_steps if req.num_inference_steps is not None else info["default_steps"]
    cfg   = req.guidance_scale      if req.guidance_scale      is not None else info["default_cfg"]
    _touch_job(job_id, steps=steps, cfg=cfg, step_total=steps)

    try:
        pipe = get_img2img_pipeline(model_key, job_id=job_id)

        init_image = Image.open(req.source_path).convert("RGB")
        w = _round_dim(req.width or init_image.width)
        h = _round_dim(req.height or init_image.height)
        if init_image.size != (w, h):
            init_image = init_image.resize((w, h), Image.LANCZOS)

        seed_used = req.seed
        if seed_used is None:
            seed_used = int(torch.randint(0, 2**31, (1,)).item())
        generator = torch.Generator("cuda").manual_seed(seed_used)

        _touch_job(
            job_id,
            phase="generating",
            progress_percent=15.0,
            step_current=0,
            step_total=steps,
            width=w,
            height=h,
        )

        def callback_on_step_end(pipe_obj, step_index, timestep, callback_kwargs):
            pct = 15.0 + (80.0 * (step_index + 1) / max(steps, 1))
            _touch_job(
                job_id,
                step_current=step_index + 1,
                progress_percent=round(min(pct, 95.0), 1),
            )
            return callback_kwargs

        kwargs = dict(
            prompt=req.prompt,
            image=init_image,
            strength=req.strength,
            width=w,
            height=h,
            num_inference_steps=steps,
            guidance_scale=cfg,
            generator=generator,
            callback_on_step_end=callback_on_step_end,
        )
        if req.negative_prompt:
            kwargs["negative_prompt"] = req.negative_prompt

        result = pipe(**kwargs)
        image  = result.images[0]

        _touch_job(job_id, phase="saving", progress_percent=98.0)

        if req.folder:
            dest_dir = IMAGES_DIR / slugify(req.folder)
            dest_dir.mkdir(parents=True, exist_ok=True)
        else:
            dest_dir = IMAGES_DIR

        filename  = ts_filename("png")
        dest_path = dest_dir / filename
        image.save(str(dest_path))

        folder_slug = slugify(req.folder) if req.folder else None
        image_url   = (
            f"/folders/{folder_slug}/images/{filename}"
            if folder_slug else f"/images/{filename}"
        )

        _touch_job(
            job_id,
            status="done",
            phase="done",
            progress_percent=100.0,
            image_path=str(dest_path),
            image_url=image_url,
            filename=filename,
            folder=folder_slug,
            seed_used=seed_used,
            steps=steps,
            cfg=cfg,
            completed_at=datetime.utcnow().isoformat() + "Z",
        )

    except Exception as e:
        _touch_job(
            job_id,
            status="failed",
            phase="failed",
            error=str(e),
            completed_at=datetime.utcnow().isoformat() + "Z",
        )
        print(f"[FLUX] Edit job {job_id} failed: {e}")

    finally:
        _cleanup_upload(req.source_path)

    if req.callback_url:
        payload = PostbackPayload(
            job_id=job_id,
            status=jobs[job_id]["status"],
            model=model_key,
            folder=jobs[job_id].get("folder"),
            filename=jobs[job_id].get("filename"),
            image_url=jobs[job_id].get("image_url"),
            seed_used=jobs[job_id].get("seed_used"),
            prompt=req.prompt,
            completed_at=jobs[job_id]["completed_at"],
            error=jobs[job_id].get("error"),
        ).model_dump()
        asyncio.run(fire_postback(req.callback_url, payload))


def _queue_edit_job(
    *,
    job_id: str,
    source_path: Path,
    prompt: str,
    model: ModelKey,
    folder: Optional[str],
    strength: float,
    negative_prompt: Optional[str],
    width: Optional[int],
    height: Optional[int],
    num_inference_steps: Optional[int],
    guidance_scale: Optional[float],
    seed: Optional[int],
    callback_url: Optional[str],
) -> GenerateResponse:
    key  = model.value
    info = MODEL_REGISTRY[key]

    if not is_model_cached(key) and _download_status.get(key, {}).get("status") == "downloading":
        _cleanup_upload(source_path)
        raise HTTPException(
            status_code=409,
            detail=f"Model '{key}' is still downloading. Poll GET /models and retry when cached=true.",
        )

    steps = num_inference_steps if num_inference_steps is not None else info["default_steps"]
    cfg   = guidance_scale      if guidance_scale      is not None else info["default_cfg"]

    now = datetime.utcnow().isoformat() + "Z"
    resolved_folder = slugify(folder) if folder else None

    jobs[job_id] = {
        "job_id":           job_id,
        "job_type":         "edit",
        "status":           "queued",
        "phase":            "queued",
        "progress_percent": 0.0,
        "model":            key,
        "prompt":           prompt,
        "folder":           resolved_folder,
        "created_at":       now,
        "width":            width or DEFAULT_WIDTH,
        "height":           height or DEFAULT_HEIGHT,
        "steps":            steps,
        "cfg":              cfg,
        "strength":         strength,
    }

    edit_req = EditJobParams(
        prompt=prompt,
        source_path=source_path,
        model=model,
        folder=folder,
        strength=strength,
        negative_prompt=negative_prompt,
        width=width,
        height=height,
        num_inference_steps=num_inference_steps,
        guidance_scale=guidance_scale,
        seed=seed,
        callback_url=callback_url,
    )

    jobs_ahead = _enqueue_job(job_id, "edit", edit_req)
    return GenerateResponse(
        job_id=job_id,
        status="queued",
        job_type="edit",
        prompt=prompt,
        model=key,
        folder=resolved_folder,
        steps=steps,
        cfg=cfg,
        strength=strength,
        queued_at=now,
        queue_ahead=jobs_ahead,
    )


# ══════════════════════════════════════════════════════════════════════════════
# MODEL ENDPOINTS
# ══════════════════════════════════════════════════════════════════════════════

@app.get(
    "/models/available",
    response_model=AvailableModelsResponse,
    summary="List downloadable model names",
    tags=["Models"],
)
async def list_available_models(_token: str = Depends(verify_token)):
    """
    Return the short names of every model that can be downloaded from HuggingFace.

    Use a name from this list with **POST /models/{model_key}/download**.
    """
    return AvailableModelsResponse(models=list(MODEL_REGISTRY.keys()))


@app.get(
    "/models",
    response_model=list[ModelInfo],
    summary="List supported models and cache status",
    tags=["Models"],
)
async def list_models(_token: str = Depends(verify_token)):
    """
    Returns all supported models with:
    - `cached` — whether weights are present in the local HF cache
    - `loaded` — whether the pipeline is currently hot in VRAM
    - `download_status` — progress if a download is in flight
    """
    result = []
    for key, info in MODEL_REGISTRY.items():
        dl = _download_status.get(key)
        result.append(ModelInfo(
            key=key,
            hf_repo=info["hf_repo"],
            description=info["description"],
            gated=info["gated"],
            cached=is_model_cached(key),
            loaded=key in _pipes or key in _img2img_pipes,
            default_steps=info["default_steps"],
            default_cfg=info["default_cfg"],
            download_status=dl["status"] if dl else None,
        ))
    return result


@app.post(
    "/models/{model_key}/download",
    response_model=DownloadResponse,
    status_code=202,
    summary="Download a model's weights",
    tags=["Models"],
)
async def download_model(
    model_key: ModelKey,
    background_tasks: BackgroundTasks,
    _token: str = Depends(verify_token),
):
    """
    Trigger a background download of model weights from HuggingFace Hub.

    - Returns immediately with status `started` or `already_cached`.
    - Poll **GET /models** to check `cached` and `download_status`.
    - For gated models (Dev), set `HF_TOKEN` in `.env` (passed as
      `HUGGING_FACE_HUB_TOKEN` in Docker) and accept the license on huggingface.co.
    - `.msgpack` and `.h5` (JAX/Flax) files are skipped to save space.
    """
    key  = model_key.value
    info = MODEL_REGISTRY[key]

    if info.get("gated") and not HF_TOKEN:
        raise HTTPException(
            status_code=400,
            detail=f"Model '{key}' is gated. Set HF_TOKEN in .env and accept the license on huggingface.co.",
        )

    if is_model_cached(key):
        return DownloadResponse(
            model_key=key,
            hf_repo=info["hf_repo"],
            status="already_cached",
            message=f"Model '{key}' is already in the local cache. Ready to use.",
        )

    current = _download_status.get(key, {})
    if current.get("status") == "downloading":
        return DownloadResponse(
            model_key=key,
            hf_repo=info["hf_repo"],
            status="downloading",
            message=f"Download for '{key}' is already in progress.",
        )

    background_tasks.add_task(
        asyncio.get_event_loop().run_in_executor, None, _do_download, key
    )
    return DownloadResponse(
        model_key=key,
        hf_repo=info["hf_repo"],
        status="started",
        message=f"Download started for '{key}' ({info['hf_repo']}). Poll GET /models/{key}/download/status for progress.",
    )


@app.get(
    "/models/{model_key}/download/status",
    response_model=DownloadProgressResponse,
    summary="Poll model download progress",
    tags=["Models"],
)
async def get_download_status(
    model_key: ModelKey,
    _token: str = Depends(verify_token),
):
    """
    Returns live download progress for a model.

    - `percent_files` — files completed / total files in the repo snapshot
    - `percent_bytes` — progress for the file currently being downloaded
    - Poll every few seconds after **POST /models/{model_key}/download**
    """
    return build_download_progress(model_key.value)


# ══════════════════════════════════════════════════════════════════════════════
# GENERATION ENDPOINTS
# ══════════════════════════════════════════════════════════════════════════════

@app.post(
    "/generate",
    response_model=GenerateResponse,
    status_code=202,
    summary="Submit an image generation job",
    tags=["Generation"],
)
async def generate_image(
    req: GenerateRequest,
    _token: str = Depends(verify_token),
):
    """
    Queue an image generation job. Returns immediately with a `job_id`.

    Jobs run **one at a time** (FIFO). If another job is running, yours waits
    in queue until it finishes.

    **Model selection**
    - `schnell` *(default)* — 4 steps, CFG 0.0, fastest
    - `dev` — 20 steps, CFG 3.5, best quality

    Per-request `num_inference_steps` and `guidance_scale` override the model defaults.

    **Output**
    Files are saved as `YYYYMMDD_HHMMSS_microseconds.png` — timestamped and naturally sortable.
    Set `folder` to route output into a named subfolder (auto-created if needed).
    """
    key  = req.model.value
    info = MODEL_REGISTRY[key]

    # Check model is available (cached or will be downloaded on first use)
    if not is_model_cached(key) and _download_status.get(key, {}).get("status") == "downloading":
        raise HTTPException(
            status_code=409,
            detail=f"Model '{key}' is still downloading. Poll GET /models and retry when cached=true.",
        )

    steps = req.num_inference_steps if req.num_inference_steps is not None else info["default_steps"]
    cfg   = req.guidance_scale      if req.guidance_scale      is not None else info["default_cfg"]

    job_id = str(uuid.uuid4())
    now    = datetime.utcnow().isoformat() + "Z"
    resolved_folder = slugify(req.folder) if req.folder else None

    jobs[job_id] = {
        "job_id":           job_id,
        "job_type":         "generate",
        "status":           "queued",
        "phase":            "queued",
        "progress_percent": 0.0,
        "model":            key,
        "prompt":           req.prompt,
        "folder":           resolved_folder,
        "created_at":       now,
        "width":            req.width,
        "height":           req.height,
        "steps":            steps,
        "cfg":              cfg,
    }

    jobs_ahead = _enqueue_job(job_id, "generate", req)
    return GenerateResponse(
        job_id=job_id,
        status="queued",
        job_type="generate",
        prompt=req.prompt,
        model=key,
        folder=resolved_folder,
        steps=steps,
        cfg=cfg,
        queued_at=now,
        queue_ahead=jobs_ahead,
    )


@app.post(
    "/edit",
    response_model=GenerateResponse,
    status_code=202,
    summary="Submit an image edit (img2img) job",
    tags=["Generation"],
)
async def edit_image(
    image: UploadFile = File(..., description="Source image to edit (PNG, JPEG, WebP)."),
    prompt: str = Form(..., min_length=1, max_length=2000),
    model: ModelKey = Form(ModelKey.schnell),
    folder: Optional[str] = Form(None),
    strength: float = Form(DEFAULT_EDIT_STRENGTH, ge=0.0, le=1.0),
    negative_prompt: Optional[str] = Form(None),
    width: Optional[int] = Form(None, ge=64, le=2048),
    height: Optional[int] = Form(None, ge=64, le=2048),
    num_inference_steps: Optional[int] = Form(None, ge=1, le=100),
    guidance_scale: Optional[float] = Form(None, ge=0.0, le=20.0),
    seed: Optional[int] = Form(None, ge=0),
    callback_url: Optional[str] = Form(None),
    _token: str = Depends(verify_token),
):
    """
    Upload a source image and queue an img2img edit job.

    Uses **FluxImg2ImgPipeline** with the same models as `/generate`.
    `strength` controls how much the output diverges from the input (0.0–1.0;
    default 0.85). Poll **GET /status/{job_id}** for progress and result.
    """
    if not image.content_type or not image.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="Uploaded file must be an image.")

    job_id = str(uuid.uuid4())
    try:
        data = await image.read()
        if not data:
            raise HTTPException(status_code=400, detail="Empty image upload.")
        source_path = _save_upload_bytes(data, job_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid image: {e}") from e

    return _queue_edit_job(
        job_id=job_id,
        source_path=source_path,
        prompt=prompt.strip(),
        model=model,
        folder=folder,
        strength=strength,
        negative_prompt=negative_prompt,
        width=width,
        height=height,
        num_inference_steps=num_inference_steps,
        guidance_scale=guidance_scale,
        seed=seed,
        callback_url=callback_url,
    )


@app.post(
    "/edit/json",
    response_model=GenerateResponse,
    status_code=202,
    summary="Submit an image edit job (JSON + base64 image)",
    tags=["Generation"],
)
async def edit_image_json(
    req: EditJsonRequest,
    _token: str = Depends(verify_token),
):
    """
    Same as **POST /edit** but accepts a JSON body with `image_base64` instead
    of multipart upload. Useful for programmatic clients and n8n workflows.
    """
    job_id = str(uuid.uuid4())
    try:
        raw = req.image_base64
        if raw.startswith("data:"):
            raw = raw.split(",", 1)[1]
        data = base64.b64decode(raw)
        if not data:
            raise HTTPException(status_code=400, detail="Empty image_base64.")
        source_path = _save_upload_bytes(data, job_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid image_base64: {e}") from e

    return _queue_edit_job(
        job_id=job_id,
        source_path=source_path,
        prompt=req.prompt.strip(),
        model=req.model,
        folder=req.folder,
        strength=req.strength,
        negative_prompt=req.negative_prompt,
        width=req.width,
        height=req.height,
        num_inference_steps=req.num_inference_steps,
        guidance_scale=req.guidance_scale,
        seed=req.seed,
        callback_url=req.callback_url,
    )


@app.get(
    "/jobs",
    response_model=JobListResponse,
    summary="List generation jobs with progress",
    tags=["Generation"],
)
async def list_jobs(
    active_only: bool = False,
    status: Optional[str] = None,
    _token: str = Depends(verify_token),
):
    """
    List all in-memory generation jobs, newest first.

    - `active_only=true` — only `queued` and `running` jobs
    - `status` — filter by one status: `queued`, `running`, `done`, or `failed`

    Each job includes `phase` and `progress_percent` (0–100).
    """
    with _jobs_lock:
        all_jobs = sorted(jobs.values(), key=lambda j: j["created_at"], reverse=True)

    if active_only:
        all_jobs = [j for j in all_jobs if j["status"] in ("queued", "running")]
    elif status:
        all_jobs = [j for j in all_jobs if j["status"] == status]

    counts = {"queued": 0, "running": 0, "done": 0, "failed": 0}
    for j in jobs.values():
        if j["status"] in counts:
            counts[j["status"]] += 1

    with _gen_queue_lock:
        current_id = _current_job_id

    return JobListResponse(
        total=len(all_jobs),
        queued=counts["queued"],
        running=counts["running"],
        done=counts["done"],
        failed=counts["failed"],
        current_job_id=current_id,
        jobs=[_job_to_status(j) for j in all_jobs],
        gpu=_gpu_info(),
    )


@app.get(
    "/status/{job_id}",
    response_model=JobStatus,
    summary="Poll job status",
    tags=["Generation"],
)
async def get_job_status(job_id: str, _token: str = Depends(verify_token)):
    """
    Returns the current state of a generation job.

    - `queued`  — waiting to start
    - `running` — model is generating (`phase` + `progress_percent` update live)
    - `done`    — finished; `image_url` and `filename` are set
    - `failed`  — error; check `error` field
    """
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
    return _job_to_status(jobs[job_id])


# ══════════════════════════════════════════════════════════════════════════════
# FOLDER ENDPOINTS
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/folders", response_model=list[FolderInfo], summary="List all folders", tags=["Folders"])
async def list_folders(_token: str = Depends(verify_token)):
    """Return all subfolders with image counts and total sizes."""
    result = []
    for p in sorted(IMAGES_DIR.iterdir()):
        if not p.is_dir():
            continue
        images = list(p.glob("*.png")) + list(p.glob("*.jpg"))
        total  = sum(f.stat().st_size for f in images)
        stat   = p.stat()
        result.append(FolderInfo(
            name=p.name, image_count=len(images), size_bytes=total,
            created_at=datetime.utcfromtimestamp(stat.st_ctime).isoformat() + "Z",
            path=str(p),
        ))
    return result


@app.post("/folders", response_model=CreateFolderResponse, status_code=201, summary="Create a folder", tags=["Folders"])
async def create_folder(req: CreateFolderRequest, _token: str = Depends(verify_token)):
    """
    Create a named output folder.
    - `unique_name=true` (default): appends `_2`, `_3` … if name is taken.
    - `unique_name=false`: returns existing folder without error.
    """
    slug = slugify(req.name)
    candidate = IMAGES_DIR / slug
    if candidate.exists() and not req.unique_name:
        return CreateFolderResponse(name=slug, created=False, path=str(candidate))
    if req.unique_name:
        candidate = unique_folder(req.name)
    candidate.mkdir(parents=True, exist_ok=True)
    return CreateFolderResponse(name=candidate.name, created=True, path=str(candidate))


@app.get("/folders/{folder}/images", response_model=list[ImageInfo], summary="List images in a folder", tags=["Folders"])
async def list_images(folder: str, _token: str = Depends(verify_token)):
    """List all images inside a folder, sorted chronologically by filename."""
    p = folder_path(folder)
    images = sorted(
        [f for f in p.iterdir() if f.suffix in (".png", ".jpg")],
        key=lambda x: x.name,
    )
    return [
        ImageInfo(
            filename=f.name, size_bytes=f.stat().st_size,
            created_at=datetime.utcfromtimestamp(f.stat().st_ctime).isoformat() + "Z",
            url=f"/folders/{folder}/images/{f.name}",
        )
        for f in images
    ]


@app.get("/folders/{folder}/images/{filename}", summary="Download a single image", tags=["Folders"], response_class=FileResponse)
async def download_image(folder: str, filename: str, _token: str = Depends(verify_token)):
    """Stream a single image from the specified folder."""
    p = folder_path(folder) / filename
    if not p.exists() or not p.is_file():
        raise HTTPException(status_code=404, detail=f"Image '{filename}' not found in folder '{folder}'")
    return FileResponse(str(p), media_type="image/png" if filename.endswith(".png") else "image/jpeg", filename=filename)


@app.delete("/folders/{folder}/images/{filename}", status_code=204, summary="Delete a single image", tags=["Folders"])
async def delete_image(folder: str, filename: str, _token: str = Depends(verify_token)):
    """Permanently delete one image from a folder."""
    p = folder_path(folder) / filename
    if not p.exists() or not p.is_file():
        raise HTTPException(status_code=404, detail=f"Image '{filename}' not found in folder '{folder}'")
    p.unlink()


@app.get("/folders/{folder}/download", summary="Download folder as ZIP", tags=["Folders"])
async def download_folder_zip(folder: str, _token: str = Depends(verify_token)):
    """Stream all images in the folder as a single `.zip` file."""
    p = folder_path(folder)
    images = sorted([f for f in p.iterdir() if f.suffix in (".png", ".jpg")], key=lambda x: x.name)
    if not images:
        raise HTTPException(status_code=404, detail=f"Folder '{folder}' contains no images")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for img in images:
            zf.write(img, arcname=img.name)
    buf.seek(0)
    return StreamingResponse(
        buf, media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{folder}.zip"'},
    )


@app.delete("/folders/{folder}", status_code=204, summary="Delete folder and all images", tags=["Folders"])
async def delete_folder(folder: str, _token: str = Depends(verify_token)):
    """Permanently delete a folder and every image inside it. Cannot be undone."""
    shutil.rmtree(str(folder_path(folder)))


# ══════════════════════════════════════════════════════════════════════════════
# SYSTEM
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/health", tags=["System"], summary="Health check (no auth required)")
async def health():
    folders = [p for p in IMAGES_DIR.iterdir() if p.is_dir()] if IMAGES_DIR.exists() else []
    gpu = _gpu_info()
    active = sum(1 for j in jobs.values() if j["status"] in ("queued", "running"))
    idle_sec = round(_seconds_since_last_prompt(), 1)
    return {
        "status":          "ok",
        "default_model":   DEFAULT_MODEL_KEY,
        "models_cached":   {k: is_model_cached(k) for k in MODEL_REGISTRY},
        "models_loaded":   list(set(_pipes.keys()) | set(_img2img_pipes.keys())),
        "idle_unload_min": MODEL_IDLE_UNLOAD_MINUTES if MODEL_IDLE_UNLOAD_SEC > 0 else None,
        "seconds_since_last_prompt": idle_sec,
        "cuda_available":  gpu["cuda_available"],
        "gpu":             gpu.get("device"),
        "gpu_arch":        gpu.get("arch"),
        "gpu_compatible":  gpu.get("compatible"),
        "gpu_memory_mb":   gpu.get("memory_mb"),
        "jobs_in_memory":  len(jobs),
        "jobs_active":     active,
        "folder_count":    len(folders),
    }
