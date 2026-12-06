from __future__ import annotations

import json
import os
import queue
import re
import threading
import time
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yt_dlp


class DownloadCancelled(Exception):
    """Raised when a user cancels an active download job."""


NAMING_PRESETS: dict[str, dict[str, str]] = {
    "playlist_title": {
        "label": "Playlist Folder / Title",
        "template": "%(playlist_title|Singles)s/%(title)s.%(ext)s",
    },
    "artist_title": {
        "label": "Artist - Title",
        "template": "%(artist,uploader|Unknown)s - %(title)s.%(ext)s",
    },
    "playlist_artist_title": {
        "label": "Playlist Folder / Artist - Title",
        "template": "%(playlist_title|Singles)s/%(artist,uploader|Unknown)s - %(title)s.%(ext)s",
    },
    "title_only": {
        "label": "Title Only",
        "template": "%(title)s.%(ext)s",
    },
}

DEFAULT_NAMING_PRESET = "playlist_title"
MAX_RETRY_ROUNDS = 5


def sanitize_subfolder(name: str) -> str:
    """Sanitize a relative subfolder path (supports nested folders like 'Music/Rock')."""
    cleaned = name.strip().replace("\\", "/")
    parts: list[str] = []
    for segment in cleaned.split("/"):
        seg = segment.strip()
        if seg in ("", ".", ".."):
            continue
        seg = re.sub(r'[<>:"|?*]', "_", seg).strip(". ")
        if seg:
            parts.append(seg)
    return "/".join(parts)


def sanitize_naming_template(template: str) -> str:
    """Validate and normalize a yt-dlp output filename template."""
    cleaned = template.strip().replace("\\", "/")
    cleaned = re.sub(r"^[A-Za-z]:", "", cleaned).lstrip("/")
    parts = [p for p in cleaned.split("/") if p not in ("", ".", "..")]
    if not parts:
        return NAMING_PRESETS[DEFAULT_NAMING_PRESET]["template"]
    normalized = "/".join(parts)
    if not normalized.endswith(".%(ext)s"):
        normalized = f"{normalized}.%(ext)s"
    return normalized


def _clean_music_query(text: str) -> str:
    cleaned = re.sub(r"\s*-\s*Topic$", "", text, flags=re.IGNORECASE)
    cleaned = re.sub(
        r"\s*[\(\[](official\s*(audio|video|music\s*video|lyric\s*video)|lyrics|hd|4k)[\)\]]",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    return cleaned.strip()


_EDITION_WORDS = re.compile(
    r"\b(deluxe|expanded|edition|anniversary|bonus|remaster(?:ed)?|special|complete|platinum|super)\b",
    re.IGNORECASE,
)
_album_cache: dict[tuple[str, str], dict[str, tuple[int | None, int | None, int | None]]] = {}
_album_cache_lock = threading.Lock()


def _normalize_match(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _fetch_itunes_json(url: str) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": "yt-mp3-dl/1.0"})
    with urllib.request.urlopen(req, timeout=4) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _score_itunes_item(
    item: dict[str, Any],
    title_norm: str,
    album_norm: str,
    artist_norm: str,
    expected_tracks: int | None,
) -> int:
    score = 0
    item_title = _normalize_match(item.get("trackName") or "")
    item_album = _normalize_match(item.get("collectionName") or "")
    item_artist = _normalize_match(item.get("artistName") or "")

    if artist_norm and (artist_norm in item_artist or item_artist in artist_norm):
        score += 30
    if title_norm and item_title == title_norm:
        score += 50
    elif title_norm and (title_norm in item_title or item_title in title_norm):
        score += 25

    if album_norm:
        if item_album == album_norm:
            score += 120
        elif album_norm in item_album:
            score += 40
            # Penalize deluxe/expanded editions when the requested album is standard
            extra = item_album.replace(album_norm, "")
            if _EDITION_WORDS.search(extra) and not _EDITION_WORDS.search(album_norm):
                score -= 60
        elif item_album in album_norm:
            score += 30

    if expected_tracks and isinstance(item.get("trackCount"), int):
        diff = abs(item["trackCount"] - expected_tracks)
        if diff == 0:
            score += 60
        else:
            score -= min(40, diff * 4)

    return score


def _match_track_in_map(
    track_map: dict[str, tuple[int | None, int | None, int | None]],
    title_norm: str,
) -> tuple[int | None, int | None, int | None] | None:
    if title_norm in track_map:
        return track_map[title_norm]
    for k, val in track_map.items():
        if title_norm and (title_norm in k or k in title_norm):
            return val
    return None


def _lookup_album_track_info(
    artist: str,
    title: str,
    album: str = "",
    expected_tracks: int | None = None,
) -> tuple[int | None, int | None, int | None]:
    """Look up real album trackNumber, discNumber, and discCount via iTunes Search API, locking to the same edition."""
    clean_artist = _clean_music_query(artist)
    clean_title = _clean_music_query(title)
    clean_album = _clean_music_query(album)
    title_norm = _normalize_match(clean_title)
    album_norm = _normalize_match(clean_album)
    artist_norm = _normalize_match(clean_artist)

    if album_norm and artist_norm:
        cache_key = (artist_norm, album_norm)
        with _album_cache_lock:
            cached_album = _album_cache.get(cache_key)
        if cached_album is not None:
            matched = _match_track_in_map(cached_album, title_norm)
            if matched is not None:
                return matched

    query = f"{clean_artist} {clean_title}".strip()
    if not query:
        return None, None, None

    url = (
        "https://itunes.apple.com/search?"
        + urllib.parse.urlencode(
            {"term": query, "media": "music", "entity": "song", "limit": 15}
        )
    )
    try:
        data = _fetch_itunes_json(url)
    except Exception:
        return None, None, None

    results = data.get("results") or []
    if not results:
        return None, None, None

    best = max(
        results,
        key=lambda item: _score_itunes_item(
            item, title_norm, album_norm, artist_norm, expected_tracks
        ),
    )

    collection_id = best.get("collectionId")
    if album_norm and artist_norm and collection_id:
        try:
            col_data = _fetch_itunes_json(
                f"https://itunes.apple.com/lookup?id={collection_id}&entity=song"
            )
            track_map: dict[str, tuple[int | None, int | None, int | None]] = {}
            for entry in col_data.get("results") or []:
                if entry.get("wrapperType") == "track":
                    t_name = _normalize_match(entry.get("trackName") or "")
                    t_num = entry.get("trackNumber")
                    d_num = entry.get("discNumber")
                    d_cnt = entry.get("discCount")
                    if t_name:
                        track_map[t_name] = (
                            int(t_num) if isinstance(t_num, int) else None,
                            int(d_num) if isinstance(d_num, int) else None,
                            int(d_cnt) if isinstance(d_cnt, int) else None,
                        )
            if track_map:
                with _album_cache_lock:
                    _album_cache[(artist_norm, album_norm)] = track_map
                matched = _match_track_in_map(track_map, title_norm)
                if matched is not None:
                    return matched
        except Exception:
            pass

    track_num = best.get("trackNumber")
    disc_num = best.get("discNumber")
    disc_count = best.get("discCount")
    return (
        int(track_num) if isinstance(track_num, int) else None,
        int(disc_num) if isinstance(disc_num, int) else None,
        int(disc_count) if isinstance(disc_count, int) else None,
    )


@dataclass
class TrackTask:
    url: str
    title: str = ""
    playlist_title: str = ""
    playlist_index: int | None = None
    attempts: int = 0
    last_error: str = ""


@dataclass
class JobStatus:
    id: str
    urls: list[str]
    quality: str
    save_dir: str
    subfolder: str
    naming_template: str
    embed_metadata: bool
    use_archive: bool
    status: str = "queued"  # queued | downloading | retrying | completed | failed | cancelled
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    total_tracks: int = 0
    completed_tracks: int = 0
    playlist_title: str = ""
    failed_tracks: list[dict[str, Any]] = field(default_factory=list)
    downloaded_files: list[str] = field(default_factory=list)
    current_track: str = ""
    progress_percent: float = 0.0
    error: str | None = None
    logs: list[str] = field(default_factory=list)
    cancel_requested: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add_log(self, message: str) -> None:
        timestamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
        with self._lock:
            self.logs.append(f"[{timestamp}] {message}")
            if len(self.logs) > 250:
                self.logs = self.logs[-250:]

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "id": self.id,
                "urls": self.urls,
                "quality": self.quality,
                "save_dir": self.save_dir,
                "subfolder": self.subfolder,
                "naming_template": self.naming_template,
                "embed_metadata": self.embed_metadata,
                "use_archive": self.use_archive,
                "status": self.status,
                "created_at": self.created_at,
                "total_tracks": self.total_tracks,
                "completed_tracks": self.completed_tracks,
                "playlist_title": self.playlist_title,
                "failed_count": len(self.failed_tracks),
                "failed_tracks": self.failed_tracks,
                "downloaded_files": self.downloaded_files,
                "current_track": self.current_track,
                "progress_percent": round(self.progress_percent, 1),
                "error": self.error,
                "logs": self.logs[-50:],
            }


class _JobLogger:
    def __init__(self, job: JobStatus) -> None:
        self._job = job

    def debug(self, msg: str) -> None:
        if msg.startswith("[ExtractAudio] Destination: "):
            self._job.add_log(msg)

    def info(self, msg: str) -> None:
        self._job.add_log(msg)

    def warning(self, msg: str) -> None:
        self._job.add_log(f"WARN: {msg}")

    def error(self, msg: str) -> None:
        self._job.add_log(f"ERROR: {msg}")


class DownloadManager:
    """Manages queued and active yt-dlp MP3 download jobs and persistent settings."""

    def __init__(
        self,
        download_dir: str | Path,
        data_dir: str | Path = "/app/data",
        default_quality: str = "192",
        concurrent_tracks: int = 12,
    ) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings_file = self.data_dir / "settings.json"
        self.default_quality = default_quality
        self.concurrent_tracks = max(1, concurrent_tracks)
        self._default_download_dir = Path(download_dir).resolve()
        self.download_dir = self._load_initial_download_dir()
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self._jobs: dict[str, JobStatus] = {}
        self._lock = threading.Lock()
        self._queue: queue.Queue[str] = queue.Queue()
        self._worker = threading.Thread(target=self._worker_loop, daemon=True)
        self._worker.start()

    def _load_initial_download_dir(self) -> Path:
        if self.settings_file.is_file():
            try:
                saved = json.loads(self.settings_file.read_text(encoding="utf-8"))
                if isinstance(saved, dict) and saved.get("download_dir"):
                    return Path(str(saved["download_dir"])).resolve()
            except (OSError, json.JSONDecodeError):
                pass
        return self._default_download_dir

    def get_settings(self) -> dict[str, Any]:
        defaults: dict[str, Any] = {
            "download_dir": str(self._default_download_dir),
            "subfolder": "",
            "naming_preset": DEFAULT_NAMING_PRESET,
            "custom_template": NAMING_PRESETS[DEFAULT_NAMING_PRESET]["template"],
            "quality": self.default_quality,
            "embed_metadata": True,
            "use_archive": True,
        }
        if self.settings_file.is_file():
            try:
                saved = json.loads(self.settings_file.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    defaults.update(saved)
            except (OSError, json.JSONDecodeError):
                pass
        return defaults

    def save_settings(self, data: dict[str, Any]) -> dict[str, Any]:
        current = self.get_settings()
        if "download_dir" in data and str(data["download_dir"]).strip():
            new_dir = Path(str(data["download_dir"]).strip()).resolve()
            new_dir.mkdir(parents=True, exist_ok=True)
            self.download_dir = new_dir
            current["download_dir"] = str(new_dir)
        if "subfolder" in data:
            current["subfolder"] = sanitize_subfolder(str(data["subfolder"]))
        if "naming_preset" in data:
            preset = str(data["naming_preset"])
            if preset in NAMING_PRESETS or preset == "custom":
                current["naming_preset"] = preset
        if "custom_template" in data and str(data["custom_template"]).strip():
            current["custom_template"] = sanitize_naming_template(
                str(data["custom_template"])
            )
        if "quality" in data and str(data["quality"]) in {"0", "128", "192", "256", "320"}:
            current["quality"] = str(data["quality"])
        if "embed_metadata" in data:
            current["embed_metadata"] = bool(data["embed_metadata"])
        if "use_archive" in data:
            current["use_archive"] = bool(data["use_archive"])

        self.settings_file.write_text(json.dumps(current, indent=2), encoding="utf-8")
        return current

    def create_job(
        self,
        urls: list[str],
        quality: str = "192",
        save_dir: str = "",
        subfolder: str = "",
        naming_template: str = "",
        embed_metadata: bool = True,
        use_archive: bool = True,
    ) -> JobStatus:
        clean_urls = [u.strip() for u in urls if u.strip()]
        if not clean_urls:
            raise ValueError("At least one valid URL is required.")

        allowed_qualities = {"0", "128", "192", "256", "320"}
        if quality not in allowed_qualities:
            quality = "192"

        base_dir = (
            Path(save_dir.strip()).resolve()
            if save_dir.strip()
            else self.download_dir
        )
        base_dir.mkdir(parents=True, exist_ok=True)

        safe_subfolder = sanitize_subfolder(subfolder)
        if naming_template.strip():
            safe_template = sanitize_naming_template(naming_template)
        else:
            safe_template = NAMING_PRESETS[DEFAULT_NAMING_PRESET]["template"]

        job_id = uuid.uuid4().hex[:10]
        job = JobStatus(
            id=job_id,
            urls=clean_urls,
            quality=quality,
            save_dir=str(base_dir),
            subfolder=safe_subfolder,
            naming_template=safe_template,
            embed_metadata=embed_metadata,
            use_archive=use_archive,
        )
        dest_label = f"{base_dir}/{safe_subfolder}" if safe_subfolder else str(base_dir)
        job.add_log(
            f"Queued {len(clean_urls)} URL(s) -> {dest_label} ({quality} kbps MP3, {self.concurrent_tracks}x parallel)."
        )
        with self._lock:
            self._jobs[job_id] = job
        self._queue.put(job_id)
        return job

    def retry_failed(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or not job.failed_tracks:
                return False
            if job.status in ("queued", "downloading", "retrying"):
                return False
            failed_urls = [t["url"] for t in job.failed_tracks if t.get("url")]
            if not failed_urls:
                return False
            job.urls = failed_urls
            job.failed_tracks = []
            job.cancel_requested = False
            job.status = "queued"
            job.add_log(f"Re-queued {len(failed_urls)} failed track(s) for retry.")
        self._queue.put(job_id)
        return True

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            jobs = list(self._jobs.values())
        jobs.sort(key=lambda j: j.created_at, reverse=True)
        return [j.to_dict() for j in jobs]

    def remove_downloaded_file_refs(self, deleted_paths: set[str]) -> None:
        if not deleted_paths:
            return
        with self._lock:
            for job in self._jobs.values():
                with job._lock:
                    job.downloaded_files = [
                        p for p in job.downloaded_files if p not in deleted_paths
                    ]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
        return job.to_dict() if job else None

    def get_job_logs_text(self, job_id: str) -> tuple[str, str] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return None
            with job._lock:
                title = job.playlist_title or f"job-{job.id}"
                return title, "\n".join(job.logs)

    def get_failed_tracks_text(self, job_id: str) -> tuple[str, str] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return None
            with job._lock:
                title = job.playlist_title or f"job-{job.id}"
                lines = [
                    f"{ft.get('title') or ft.get('url')} | {ft.get('url')} | {ft.get('attempts', 0)} attempts | {ft.get('error') or ''}"
                    for ft in job.failed_tracks
                ]
                return title, "\n".join(lines)

    def cancel_job(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return False
            if job.status in ("completed", "failed", "cancelled"):
                return False
            job.cancel_requested = True
            if job.status == "queued":
                job.status = "cancelled"
                job.add_log("Job cancelled while queued.")
            else:
                job.add_log("Cancellation requested...")
            return True

    def delete_job(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.status in ("queued", "downloading", "retrying"):
                return False
            del self._jobs[job_id]
            return True

    def clear_finished_jobs(self) -> int:
        with self._lock:
            to_remove = [
                jid
                for jid, j in self._jobs.items()
                if j.status in ("completed", "failed", "cancelled")
            ]
            for jid in to_remove:
                del self._jobs[jid]
            return len(to_remove)

    def _worker_loop(self) -> None:
        while True:
            job_id = self._queue.get()
            job: JobStatus | None = None
            try:
                with self._lock:
                    job = self._jobs.get(job_id)
                if job and not job.cancel_requested:
                    self._run_job(job)
            except Exception as exc:  # pragma: no cover - defensive
                if job:
                    job.status = "failed"
                    job.error = str(exc)
                    job.add_log(f"Unexpected error: {exc}")
            finally:
                self._queue.task_done()

    def _expand_urls(self, job: JobStatus) -> list[TrackTask]:
        """Expand playlist URLs into individual TrackTasks for parallel downloading."""
        tasks: list[TrackTask] = []
        flat_opts: dict[str, Any] = {
            "extract_flat": "in_playlist",
            "quiet": True,
            "no_warnings": True,
            "ignoreerrors": True,
            "socket_timeout": 15,
        }
        with yt_dlp.YoutubeDL(flat_opts) as ydl:
            for url in job.urls:
                if job.cancel_requested:
                    raise DownloadCancelled("Cancelled by user")
                try:
                    info = ydl.extract_info(url, download=False)
                except Exception as exc:
                    job.add_log(f"Failed to inspect {url}: {exc}")
                    tasks.append(TrackTask(url=url, title=url))
                    continue

                if not info:
                    tasks.append(TrackTask(url=url, title=url))
                    continue

                if "entries" in info and info["entries"] is not None:
                    pl_title = info.get("title") or "Playlist"
                    if not job.playlist_title:
                        job.playlist_title = pl_title
                    entries = [e for e in info["entries"] if e]
                    job.add_log(f"Expanded '{pl_title}': {len(entries)} track(s).")
                    for idx, entry in enumerate(entries, start=1):
                        entry_url = entry.get("url") or entry.get("webpage_url")
                        if not entry_url and entry.get("id"):
                            entry_url = f"https://www.youtube.com/watch?v={entry['id']}"
                        if entry_url:
                            tasks.append(
                                TrackTask(
                                    url=entry_url,
                                    title=entry.get("title") or entry_url,
                                    playlist_title=pl_title,
                                    playlist_index=entry.get("playlist_index") or idx,
                                )
                            )
                else:
                    tasks.append(
                        TrackTask(
                            url=info.get("webpage_url") or url,
                            title=info.get("title") or url,
                        )
                    )
        return tasks

    def _download_single_track(
        self,
        job: JobStatus,
        task: TrackTask,
        base_dir: Path,
        target_dir: Path,
        retry_round: int = 0,
    ) -> tuple[bool, str | None, str]:
        """Download and convert a single track to MP3. Returns (success, rel_path, error)."""
        if job.cancel_requested:
            return False, None, "Cancelled"

        task.attempts += 1
        # Preserve playlist metadata in template if expanded from a playlist
        tpl = job.naming_template
        if task.playlist_title:
            safe_pl = re.sub(r'[<>:"/\\|?*]', "_", task.playlist_title).strip(". ")
            tpl = re.sub(r"%\(playlist_title[^)]*\)s", lambda _: safe_pl, tpl)
        if task.playlist_index is not None:
            tpl = re.sub(
                r"%\(playlist_index[^)]*\)s",
                f"{task.playlist_index:02d} - ",
                tpl,
            )
        else:
            tpl = re.sub(r"%\(playlist_index[^)]*\)s", "", tpl)

        needs_album_lookup = bool(re.search(r"%\((track_number|disc_number)", tpl))

        # Avoid accidental leading spaces in folder or filename segments
        tpl = "/".join(part.lstrip() for part in tpl.split("/"))

        ffmpeg_args = ["-threads", "2"]

        outtmpl = str(target_dir / tpl)
        captured_files: list[str] = []

        postprocessors: list[dict[str, Any]] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": job.quality,
            }
        ]
        if job.embed_metadata:
            postprocessors.append({"key": "FFmpegMetadata", "add_metadata": True})

        def postprocessor_hook(d: dict[str, Any]) -> None:
            if d.get("status") == "finished":
                filepath = (d.get("info_dict") or {}).get("filepath")
                if filepath and str(filepath).endswith(".mp3"):
                    try:
                        rel = Path(filepath).resolve().relative_to(base_dir).as_posix()
                        captured_files.append(rel)
                    except ValueError:
                        pass

        def progress_hook(d: dict[str, Any]) -> None:
            if job.cancel_requested:
                raise DownloadCancelled("Cancelled by user")

        ydl_opts: dict[str, Any] = {
            "format": "bestaudio/best",
            "outtmpl": outtmpl,
            "ignoreerrors": False,
            "noplaylist": True,
            "writethumbnail": False,
            "postprocessors": postprocessors,
            "postprocessor_args": {"ffmpeg": ffmpeg_args},
            "concurrent_fragment_downloads": 4,
            "http_chunk_size": 10485760,
            "socket_timeout": 20,
            "retries": 5,
            "fragment_retries": 5,
            "extractor_retries": 3,
            "progress_hooks": [progress_hook],
            "postprocessor_hooks": [postprocessor_hook],
            "logger": _JobLogger(job),
            "quiet": True,
            "no_warnings": True,
        }

        if retry_round > 0 and retry_round % 2 == 1:
            ydl_opts["extractor_args"] = {"youtube": {"player_client": ["tv", "web"]}}

        if job.use_archive:
            ydl_opts["download_archive"] = str(base_dir / ".yt-dlp-archive.txt")

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                if needs_album_lookup:
                    info = ydl.extract_info(task.url, download=False)
                    if not info:
                        return False, None, "Failed to extract track info"
                    track_num = info.get("track_number")
                    disc_num = info.get("disc_number")
                    disc_count = info.get("disc_count")
                    if track_num is None or disc_num is None or disc_count is None:
                        artist = info.get("artist") or info.get("uploader") or ""
                        title = info.get("track") or info.get("title") or task.title
                        album = info.get("album") or ""
                        lu_track, lu_disc, lu_disc_count = _lookup_album_track_info(
                            artist, title, album, expected_tracks=job.total_tracks
                        )
                        if track_num is None:
                            track_num = lu_track
                        if disc_num is None:
                            disc_num = lu_disc
                        if disc_count is None:
                            disc_count = lu_disc_count

                    is_multi_disc = disc_num is not None and (
                        disc_num > 1 or (disc_count is not None and disc_count > 1)
                    )
                    if is_multi_disc:
                        tpl = re.sub(r"%\(disc_number[^)]*\)s", f"{disc_num}-", tpl)
                    else:
                        tpl = re.sub(r"%\(disc_number[^)]*\)s", "", tpl)

                    if track_num is not None:
                        tpl = re.sub(
                            r"%\(track_number[^)]*\)s", f"{track_num:02d} - ", tpl
                        )
                    else:
                        tpl = re.sub(r"%\(track_number[^)]*\)s", "", tpl)

                    tpl = "/".join(part.lstrip() for part in tpl.split("/"))
                    ydl.params["outtmpl"]["default"] = str(target_dir / tpl)
                    ydl.process_ie_result(info, download=True)
                    ret = getattr(ydl, "_download_retcode", 0)
                else:
                    ret = ydl.download([task.url])
            if ret != 0:
                return False, None, f"yt-dlp exited with code {ret}"
            rel_path = captured_files[-1] if captured_files else None
            return True, rel_path, ""
        except DownloadCancelled:
            return False, None, "Cancelled"
        except Exception as exc:
            msg = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).strip()
            first_line = msg.splitlines()[0] if msg else "Download failed"
            return False, None, first_line[:220]

    def _run_job(self, job: JobStatus) -> None:
        job.status = "downloading"
        job.add_log("Expanding URLs...")

        base_dir = Path(job.save_dir).resolve()
        target_dir = base_dir / job.subfolder if job.subfolder else base_dir
        target_dir.mkdir(parents=True, exist_ok=True)

        try:
            tasks = self._expand_urls(job)
        except DownloadCancelled:
            job.status = "cancelled"
            job.add_log("Job cancelled.")
            return

        if not tasks:
            job.status = "failed"
            job.error = "No downloadable tracks found."
            job.add_log(job.error)
            return

        with job._lock:
            job.total_tracks = len(tasks)
            job.completed_tracks = 0
            job.failed_tracks = []
            job.progress_percent = 0.0

        pending = list(tasks)
        round_num = 0

        while pending and round_num <= MAX_RETRY_ROUNDS:
            if job.cancel_requested:
                job.status = "cancelled"
                job.add_log("Job cancelled by user.")
                return

            if round_num > 0:
                job.status = "retrying"
                wait_sec = min(10, round_num * 2)
                job.add_log(
                    f"Retry round {round_num}/{MAX_RETRY_ROUNDS} for {len(pending)} failed track(s) in {wait_sec}s..."
                )
                time.sleep(wait_sec)

            next_failed: list[TrackTask] = []
            workers = (
                self.concurrent_tracks
                if round_num == 0
                else max(1, min(3, self.concurrent_tracks))
            )
            with ThreadPoolExecutor(max_workers=workers) as pool:
                future_map = {
                    pool.submit(
                        self._download_single_track,
                        job,
                        t,
                        base_dir,
                        target_dir,
                        round_num,
                    ): t
                    for t in pending
                }
                for future in as_completed(future_map):
                    task = future_map[future]
                    if job.cancel_requested:
                        continue
                    ok, rel_path, err = future.result()
                    with job._lock:
                        job.current_track = task.title
                        if ok:
                            job.completed_tracks += 1
                            if rel_path and rel_path not in job.downloaded_files:
                                job.downloaded_files.append(rel_path)
                            job.progress_percent = min(
                                100.0,
                                (job.completed_tracks / max(1, job.total_tracks)) * 100.0,
                            )
                        else:
                            task.last_error = err
                            next_failed.append(task)

                    if ok:
                        job.add_log(f"Done ({job.completed_tracks}/{job.total_tracks}): {task.title}")
                    else:
                        job.add_log(f"Failed ({task.title}): {err}")

            pending = next_failed
            round_num += 1

        if job.cancel_requested:
            job.status = "cancelled"
            job.add_log("Job cancelled by user.")
            return

        with job._lock:
            job.failed_tracks = [
                {
                    "url": t.url,
                    "title": t.title,
                    "error": t.last_error,
                    "attempts": t.attempts,
                }
                for t in pending
            ]

        if pending:
            job.status = "completed"
            job.error = f"{len(pending)} track(s) still failed after {MAX_RETRY_ROUNDS} retries."
            job.add_log(job.error)
            for t in pending:
                job.add_log(f"Permanently failed ({t.attempts} attempts): {t.title} - {t.last_error}")
        else:
            job.status = "completed"
            job.progress_percent = 100.0
            job.add_log(
                f"All {job.completed_tracks} track(s) downloaded and converted to MP3."
            )
