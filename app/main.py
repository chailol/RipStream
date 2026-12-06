from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import uuid
import zipfile
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from pydantic import BaseModel, Field

from app.downloader import NAMING_PRESETS, DownloadManager

INITIAL_DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", "/downloads")).resolve()
DATA_DIR = Path(os.environ.get("DATA_DIR", "/app/data")).resolve()
DEFAULT_QUALITY = os.environ.get("DEFAULT_AUDIO_QUALITY", "192")
CONCURRENT_TRACKS = int(os.environ.get("CONCURRENT_TRACKS", "6"))
STATIC_DIR = Path(__file__).parent / "static"

app = FastAPI(title="RipStream", version="1.3.0")
manager = DownloadManager(
    INITIAL_DOWNLOAD_DIR,
    data_dir=DATA_DIR,
    default_quality=DEFAULT_QUALITY,
    concurrent_tracks=CONCURRENT_TRACKS,
)
_zip_jobs: dict[str, dict[str, Any]] = {}
_zip_lock = threading.Lock()


class CreateJobRequest(BaseModel):
    urls: list[str] | str = Field(
        ..., description="List of URLs or newline-separated string"
    )
    quality: str = Field(default=DEFAULT_QUALITY)
    save_dir: str = Field(default="")
    subfolder: str = Field(default="")
    naming_template: str = Field(default="")
    embed_metadata: bool = Field(default=True)
    use_archive: bool = Field(default=True)


class SettingsRequest(BaseModel):
    download_dir: str | None = None
    subfolder: str | None = None
    naming_preset: str | None = None
    custom_template: str | None = None
    quality: str | None = None
    embed_metadata: bool | None = None
    use_archive: bool | None = None


class MkdirRequest(BaseModel):
    parent: str = Field(...)
    name: str = Field(...)


class ZipFilesRequest(BaseModel):
    paths: list[str] = Field(..., min_length=1)
    filename: str = Field(default="youtube-mp3s.zip")


class DeleteFilesRequest(BaseModel):
    paths: list[str] = Field(..., min_length=1)
    clear_archive: bool = Field(default=False)


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    index_file = STATIC_DIR / "index.html"
    return HTMLResponse(index_file.read_text(encoding="utf-8"))


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "download_dir": str(manager.download_dir)}


@app.get("/api/settings")
def get_settings() -> dict[str, Any]:
    return {
        "settings": manager.get_settings(),
        "presets": NAMING_PRESETS,
    }


@app.put("/api/settings")
def update_settings(req: SettingsRequest) -> dict[str, Any]:
    payload = req.model_dump(exclude_none=True)
    try:
        updated = manager.save_settings(payload)
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid save path: {exc}")
    return {
        "settings": updated,
        "presets": NAMING_PRESETS,
    }


@app.get("/api/browse")
def browse_dirs(path: str = Query(default="")) -> dict[str, Any]:
    target = Path(path).resolve() if path.strip() else manager.download_dir
    if not target.exists() or not target.is_dir():
        target = manager.download_dir

    roots: list[dict[str, str]] = [
        {"label": "Container /downloads", "path": "/downloads"}
    ]
    if Path("/host").is_dir():
        roots.append({"label": "Your User Folder (/host)", "path": "/host"})

    dirs: list[dict[str, str]] = []
    try:
        for entry in sorted(target.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_dir() and not entry.name.startswith("."):
                dirs.append({"name": entry.name, "path": str(entry)})
    except PermissionError:
        pass

    parent = str(target.parent) if target.parent != target else None
    return {
        "current": str(target),
        "parent": parent,
        "roots": roots,
        "dirs": dirs,
    }


@app.post("/api/mkdir")
def make_dir(req: MkdirRequest) -> dict[str, str]:
    clean_name = req.name.strip().replace("/", "_").replace("\\", "_")
    if not clean_name or clean_name in (".", ".."):
        raise HTTPException(status_code=400, detail="Invalid folder name")
    parent = Path(req.parent).resolve()
    if not parent.is_dir():
        raise HTTPException(status_code=400, detail="Parent directory does not exist")
    new_dir = parent / clean_name
    try:
        new_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"created": str(new_dir)}


@app.post("/api/jobs")
def create_job(req: CreateJobRequest) -> dict[str, Any]:
    if isinstance(req.urls, str):
        url_list = [line.strip() for line in req.urls.splitlines() if line.strip()]
    else:
        url_list = [u.strip() for u in req.urls if u.strip()]

    if not url_list:
        raise HTTPException(status_code=400, detail="Provide at least one URL.")

    try:
        job = manager.create_job(
            urls=url_list,
            quality=req.quality,
            save_dir=req.save_dir,
            subfolder=req.subfolder,
            naming_template=req.naming_template,
            embed_metadata=req.embed_metadata,
            use_archive=req.use_archive,
        )
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid save path: {exc}")
    return job.to_dict()


@app.get("/api/jobs")
def list_jobs() -> list[dict[str, Any]]:
    return manager.list_jobs()


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str) -> dict[str, Any]:
    job = manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


def _sanitize_filename(name: str, fallback: str) -> str:
    cleaned = "".join(c if c not in '<>:"/\\|?*' else "_" for c in name).strip(". ")
    return cleaned or fallback


@app.get("/api/jobs/{job_id}/logs")
def export_job_logs(job_id: str) -> PlainTextResponse:
    res = manager.get_job_logs_text(job_id)
    if not res:
        raise HTTPException(status_code=404, detail="Job not found")
    title, text = res
    safe_title = _sanitize_filename(title, f"job-{job_id}")
    return PlainTextResponse(
        content=text + "\n",
        headers={"Content-Disposition": f'attachment; filename="{safe_title}-logs.txt"'},
    )


@app.get("/api/jobs/{job_id}/failed")
def export_failed_tracks(job_id: str) -> PlainTextResponse:
    res = manager.get_failed_tracks_text(job_id)
    if not res:
        raise HTTPException(status_code=404, detail="Job not found")
    title, text = res
    safe_title = _sanitize_filename(title, f"job-{job_id}")
    return PlainTextResponse(
        content=(text + "\n") if text else "No failed tracks.\n",
        headers={"Content-Disposition": f'attachment; filename="{safe_title}-failed.txt"'},
    )


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict[str, Any]:
    if not manager.cancel_job(job_id):
        raise HTTPException(
            status_code=400, detail="Job not found or already finished"
        )
    return {"status": "cancelling", "id": job_id}


@app.post("/api/jobs/{job_id}/retry")
def retry_job(job_id: str) -> dict[str, Any]:
    if not manager.retry_failed(job_id):
        raise HTTPException(
            status_code=400, detail="No failed tracks to retry or job is active"
        )
    return {"status": "retrying", "id": job_id}


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: str) -> dict[str, str]:
    if not manager.delete_job(job_id):
        raise HTTPException(
            status_code=400, detail="Job not found or still active"
        )
    return {"deleted": job_id}


@app.post("/api/jobs/clear")
def clear_finished_jobs() -> dict[str, int]:
    removed = manager.clear_finished_jobs()
    return {"cleared": removed}


def _resolve_safe_path(rel_path: str) -> Path:
    base = manager.download_dir
    candidate = (base / rel_path).resolve()
    if not candidate.is_relative_to(base) or candidate == base:
        raise HTTPException(status_code=400, detail="Invalid file path")
    return candidate


@app.get("/api/files")
def list_files() -> list[dict[str, Any]]:
    base = manager.download_dir
    files: list[dict[str, Any]] = []
    if not base.exists():
        return files

    for path in sorted(base.rglob("*.mp3")):
        if path.is_file():
            stat = path.stat()
            rel = path.relative_to(base).as_posix()
            files.append(
                {
                    "name": path.name,
                    "path": rel,
                    "folder": path.parent.relative_to(base).as_posix()
                    if path.parent != base
                    else "",
                    "size_bytes": stat.st_size,
                    "modified": stat.st_mtime,
                }
            )
    files.sort(key=lambda f: f["modified"], reverse=True)
    return files


@app.get("/api/files/download")
def download_file(path: str = Query(...)) -> FileResponse:
    target = _resolve_safe_path(path)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(
        path=target,
        media_type="audio/mpeg",
        filename=target.name,
    )


def _resolve_zip_name(raw_name: str, paths: list[str]) -> str:
    name = raw_name.strip()
    if not name or name == "youtube-mp3s.zip":
        path_set = set(paths)
        for job in manager.list_jobs():
            if job.get("playlist_title") and path_set.intersection(
                job.get("downloaded_files") or []
            ):
                name = job["playlist_title"]
                break
    zip_name = _sanitize_filename(name, "youtube-mp3s")
    if not zip_name.endswith(".zip"):
        zip_name += ".zip"
    return zip_name


def _collect_zip_targets(paths: list[str]) -> list[tuple[Path, str]]:
    valid_targets: list[tuple[Path, str]] = []
    for rel in paths:
        target = _resolve_safe_path(rel)
        if target.is_file():
            valid_targets.append((target, rel))
    if not valid_targets:
        raise HTTPException(status_code=404, detail="No valid files found to zip")
    return valid_targets


@app.post("/api/files/zip/start")
def start_zip_job(req: ZipFilesRequest) -> dict[str, Any]:
    valid_targets = _collect_zip_targets(req.paths)

    zip_name = _resolve_zip_name(req.filename, req.paths)
    zip_id = uuid.uuid4().hex[:10]
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    tmp_path = Path(tmp.name)
    tmp.close()

    with _zip_lock:
        _zip_jobs[zip_id] = {
            "id": zip_id,
            "status": "zipping",
            "done": 0,
            "total": len(valid_targets),
            "percent": 0,
            "filename": zip_name,
            "tmp_path": str(tmp_path),
            "error": None,
        }

    def _build_zip() -> None:
        try:
            total = len(valid_targets)
            with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_STORED) as zf:
                for idx, (file_path, rel) in enumerate(valid_targets, start=1):
                    zf.write(file_path, arcname=rel)
                    with _zip_lock:
                        _zip_jobs[zip_id]["done"] = idx
                        _zip_jobs[zip_id]["percent"] = round((idx / total) * 100)
            with _zip_lock:
                _zip_jobs[zip_id]["status"] = "ready"
                _zip_jobs[zip_id]["percent"] = 100
        except Exception as exc:
            tmp_path.unlink(missing_ok=True)
            with _zip_lock:
                _zip_jobs[zip_id]["status"] = "failed"
                _zip_jobs[zip_id]["error"] = str(exc)

    threading.Thread(target=_build_zip, daemon=True).start()
    return {"zip_id": zip_id, "filename": zip_name, "total": len(valid_targets)}


@app.get("/api/files/zip/{zip_id}/status")
def get_zip_status(zip_id: str) -> dict[str, Any]:
    with _zip_lock:
        job = _zip_jobs.get(zip_id)
        if not job:
            raise HTTPException(status_code=404, detail="Zip job not found")
        return {
            "id": job["id"],
            "status": job["status"],
            "done": job["done"],
            "total": job["total"],
            "percent": job["percent"],
            "filename": job["filename"],
            "error": job["error"],
        }


@app.get("/api/files/zip/{zip_id}/download")
def download_zip_job(zip_id: str, background_tasks: BackgroundTasks) -> FileResponse:
    with _zip_lock:
        job = _zip_jobs.get(zip_id)
        if not job or job["status"] != "ready":
            raise HTTPException(status_code=404, detail="Zip not ready")
        tmp_path = Path(job["tmp_path"])
        zip_name = job["filename"]

    if not tmp_path.is_file():
        raise HTTPException(status_code=404, detail="Zip file missing")

    def _cleanup() -> None:
        tmp_path.unlink(missing_ok=True)
        with _zip_lock:
            _zip_jobs.pop(zip_id, None)

    background_tasks.add_task(_cleanup)
    return FileResponse(
        path=tmp_path,
        media_type="application/zip",
        filename=zip_name,
    )


@app.post("/api/files/zip")
def zip_files(
    req: ZipFilesRequest, background_tasks: BackgroundTasks
) -> FileResponse:
    valid_targets = _collect_zip_targets(req.paths)

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    tmp_path = Path(tmp.name)
    tmp.close()

    with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_STORED) as zf:
        for file_path, rel in valid_targets:
            zf.write(file_path, arcname=rel)

    background_tasks.add_task(lambda p: p.unlink(missing_ok=True), tmp_path)
    zip_name = _resolve_zip_name(req.filename, req.paths)
    return FileResponse(
        path=tmp_path,
        media_type="application/zip",
        filename=zip_name,
    )


def _cleanup_empty_parents(file_path: Path, stop_at: Path) -> None:
    parent = file_path.parent
    while parent != stop_at and parent.is_relative_to(stop_at):
        try:
            parent.rmdir()
            parent = parent.parent
        except OSError:
            break


@app.delete("/api/files")
def delete_file(path: str = Query(...)) -> dict[str, str]:
    target = _resolve_safe_path(path)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    target.unlink()
    _cleanup_empty_parents(target, manager.download_dir)
    manager.remove_downloaded_file_refs({path})
    return {"deleted": path}


@app.post("/api/files/delete")
def delete_files_bulk(req: DeleteFilesRequest) -> dict[str, int]:
    deleted = 0
    deleted_set: set[str] = set()
    for rel in req.paths:
        target = _resolve_safe_path(rel)
        if target.is_file():
            target.unlink()
            _cleanup_empty_parents(target, manager.download_dir)
            deleted_set.add(rel)
            deleted += 1
    manager.remove_downloaded_file_refs(deleted_set)
    if req.clear_archive:
        archive_file = manager.download_dir / ".yt-dlp-archive.txt"
        archive_file.unlink(missing_ok=True)
    return {"deleted_count": deleted}


@app.post("/api/ytdlp/update")
def update_ytdlp() -> dict[str, str]:
    result = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--no-cache-dir", "-U", "yt-dlp"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        raise HTTPException(
            status_code=500, detail=result.stderr or "Failed to update yt-dlp"
        )
    return {"status": "updated", "output": result.stdout.strip()}
