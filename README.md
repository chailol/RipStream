# RipStream (Docker + yt-dlp)

A Dockerized web application for bulk-downloading YouTube playlists and videos as MP3s using `yt-dlp` and `ffmpeg`.

## Features

- **Bulk URL Queue**: Paste multiple playlist or video URLs at once.
- **Custom Save Location**: Set the host download folder in `.env` (`HOST_DOWNLOAD_DIR`) and organize downloads into nested subfolders from the Web UI.
- **Customizable File Naming**: Choose from built-in presets (e.g., `Playlist Folder / 01 - Title`, `01 - Artist - Title`, `Artist - Title`, `Title Only`) or write a custom `yt-dlp` output template, and save your defaults.
- **MP3 Conversion**: Powered by `yt-dlp` + `ffmpeg` with selectable quality (`320`, `192`, `128` kbps CBR, or `0` Best VBR).
- **ID3 Metadata & Cover Art**: Automatically embeds track metadata and thumbnails into MP3 files.
- **Duplicate Skipping**: Uses a `.yt-dlp-archive.txt` file in `/downloads` so re-running a playlist skips already-downloaded tracks.

## Quick Start (Docker Compose)

1. Clone the repository and navigate to the project directory:

   ```bash
   git clone https://github.com/chailol/RipStream.git
   cd RipStream
   ```

2. *(Optional)* Create or edit `.env` to change where files are saved on your computer:

   ```env
   HOST_DOWNLOAD_DIR=./downloads
   ```

3. Build and start the container:

   ```bash
   docker compose up -d --build
   ```

4. Open your browser to `http://localhost:5056`.

### Or Run Directly from Docker Hub

Pre-built images are available on Docker Hub at `chailol/ripstream`:

```bash
docker run -d -p 5056:5056 -v ./downloads:/downloads chailol/ripstream
```

## Changing Save Location & File Naming

- **Host folder**: Edit `HOST_DOWNLOAD_DIR` in `.env` (default is `./downloads`) and re-run `docker compose up -d`.
- **Subfolder per job / default**: Enter a relative path like `Rock/90s` in **Save Subfolder** in the Web UI, and click **Save as Defaults** to remember it.
- **File naming structure**: Pick a preset from **File Naming Structure** or choose **Custom yt-dlp template...** to use tokens like `%(artist,uploader|Unknown)s - %(title)s.%(ext)s`.

## API Endpoints

- `GET /api/health` — Health check
- `GET /api/settings` / `PUT /api/settings` — Read or save default subfolder, naming template, and options
- `POST /api/jobs` — Queue a bulk download job (`urls`, `quality`, `subfolder`, `naming_template`, `embed_metadata`, `use_archive`)
- `GET /api/jobs` — List all jobs
- `GET /api/jobs/{job_id}` — Get job status & logs
- `POST /api/jobs/{job_id}/cancel` — Cancel a queued or active job
- `GET /api/files` — List downloaded MP3 files
- `GET /api/files/download?path=...` — Download a file
- `DELETE /api/files?path=...` — Delete a file
- `POST /api/ytdlp/update` — Upgrade `yt-dlp` inside the container
