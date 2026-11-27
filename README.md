# AI Video Clipper

A personal local video workspace: upload → analyze audio and optional visible chat → review or manually trim → caption → export MP4 and SRT. React/Vite frontend, FastAPI backend, SQLite persistence, FFmpeg media processing, NumPy activity scoring, OpenCV chat differences, optional faster-whisper speech recognition. No accounts, paid services, or cloud processing.

## First-time setup — macOS Apple Silicon

Install Homebrew if needed from https://brew.sh, then:

```bash
brew install ffmpeg-full node python@3.11
git clone https://github.com/Asish0001/ai-video-clipper.git
cd ai-video-clipper
python3.11 -m venv backend/.venv
source backend/.venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r backend/requirements-dev.txt
# Optional, required only for automatic speech recognition:
python -m pip install -r backend/requirements-transcription.txt
./start.command
```

Open **http://127.0.0.1:8000**. Keep the terminal open and stop the server with Control-C. Run `./start.command` from the project root each time. It builds the frontend when production assets are missing and prefers Homebrew's `ffmpeg-full` for burned-in captions. Use Python 3.11 and a native arm64 terminal on Apple Silicon. Whisper runs locally on the CPU with int8 quantization. Node 22.12 or newer is recommended.

The first automatic transcription downloads the `base.en` Whisper model (internet and disk space required). Subsequent runs reuse the model cache. For multilingual speech set `export WHISPER_MODEL=base` before starting; `tiny.en` is a smaller English option. Install errors or model download failures do not disable analysis, manual captions, clipping, or export. For a SOCKS proxy, additionally install `httpx[socks]` in the venv.

Dependencies are pinned in manifests and `frontend/package-lock.json`. PyAV is pinned below 19 because faster-whisper 1.2.1 uses a decoder option removed in PyAV 19. See [VERIFICATION.md](VERIFICATION.md) for the tested environments and commands.

## Use

1. Use **Import video** in the workspace header, or choose an existing video from the **Source** menu. Inspection validates the file with ffprobe, stores metadata, and builds a browser preview with H.264 video and AAC audio when the source has an audio track. Preparing the preview can take time.
2. Optional: press **Select chat region**, drag on the video itself, then **Done selecting**. Selection coordinates are normalized to the source rectangle. The video container keeps the source aspect ratio; no letterboxed padding participates in the selection. Clear the region to analyze audio only.
3. Set the suggestion count, clip length range, and sensitivity, then select **Find highlights**. Open **Advanced settings** to change how much time to include before and after an event. With a chat region selected, you can also adjust the audio and chat weighting. Follow the job in **Processing**. A flat signal may return zero candidates.
4. Select a suggestion or **Manual clip**. Edit start/end seconds and **Save trim**. **Play selection** seeks to its start and stops at its end; browser preview stopping has normal timeupdate granularity. The actual MP4 trim is re-encoded precisely by FFmpeg.
5. Transcribe on demand or add captions manually. Caption times are seconds relative to the clip, ordered and non-overlapping. Save edits before downloading SRT. Changing the clip boundaries clears captions to prevent stale timing. Live styling is an approximation of the final libass render; export a short sample to confirm appearance.
6. To export a portrait MP4, enable **TikTok Vertical (9:16)**. This centers the clip at its original aspect ratio on a blurred 1080 × 1920 background. To include visible captions, enable **Burn subtitles into MP4** and choose the font size, color, background, and position. **Export MP4** saves the current captions, takes a snapshot of the clip and options, and queues the export. Download completed files from **Export history**.

A list of recent jobs shows stage, errors, and cancellation. All videos, clips, jobs, captions, and export records persist across refreshes/restarts. Repeated analyses retain earlier suggestions so you can compare settings; scores compare activity, not humor probability.

Use **Delete** beside a suggested moment or manual clip to remove it and its captions from the workspace. Deletion persists across restarts; source videos and existing MP4 exports are kept. Any pending transcription for that clip is cancelled.

## Architecture and storage

- `backend/app/main.py`: validated API, SQLite records, one sequential background worker, process lifecycle, media operations and safe managed-file endpoints.
- `backend/app/detection.py`: signal normalization and ranking, independent of HTTP/UI.
- `backend/app/transcribe.py`: isolated cancellable Whisper inference/model download subprocess.
- `frontend/src/main.jsx`, `style.css`: desktop dark workspace with responsive layout.
- `backend/tests/test_workflow.py`: synthetic media and API integration tests.

SQLite uses WAL and one JSON record per entity in videos/clips/jobs/exports tables. Jobs are stored before queueing. Interrupted queued/running jobs are marked failed on restart with a retry message. Start only **one backend process**; do not use uvicorn `--workers` or development reload for ongoing jobs. The in-memory queue dispatches work; SQLite stores durable job state but interrupted jobs require explicit resubmission.

Default data layout:

```
backend/data/
  clipper.sqlite3
  sources/   # immutable uploaded originals, generated internal names
  cache/     # browser previews and reusable raw signal summaries
  temp/      # temporary audio/frame/subtitle files, removed after each job
  exports/   # verified MP4 results
```

Set `CLIPPER_DATA` in the launching shell to relocate it. `.env.example` documents variables; it is not automatically loaded. Back up the data directory while the server is stopped. No local-path input is exposed in this version, so the application never deletes an externally referenced original. All media URLs resolve IDs in the database, not user-supplied file paths. Host and Origin checks limit access to the local browser; keep the server bound to loopback. This is a personal app, not a hardened multiuser upload service.

FFmpeg writes low-rate audio/frame samples to temporary disk; Python reads bounded blocks. Only per-second summaries live in memory. Raw audio/chat caches key video ID, signal type, extractor version and exact chat rectangle; ranking is recalculated from current settings. There is no stale ranking cache. Preview generation and cache files consume additional disk space. Files interrupted by a hard crash may remain under temp; with the app stopped, deleting only `data/temp` contents is safe. There is no automatic deletion of source videos or old exports.

Activity detection computes one-second mono RMS audio and one-frame-per-second grayscale chat differences (160×90, blurred with OpenCV). Scores use a rolling 31-second median/MAD baseline and a global variability floor, capped, filtered to reject isolated one-second spikes, and smoothed over two seconds. Available weighted signals are renormalized; absent chat does not penalize audio. Non-overlapping windows are selected by descending score; event time is stored separately. Context may shift near source boundaries, or be capped to maximum length. Clips shorter than the minimum are possible only when the entire source is shorter.

Cancellation checks between stages and sample blocks, and terminates active FFmpeg or transcription subprocesses. Upload transfer itself is a normal streaming upload and cannot be cancelled via the job list before it finishes. The UI reports stages instead of fabricated percentages. CPU-only software encoding works without hardware acceleration.

## Development and verification

Backend:
```bash
cd backend
source .venv/bin/activate
python -m pytest -q
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```
Frontend, in another terminal:
```bash
cd frontend
npm ci
npm run dev
```
Open http://127.0.0.1:5173. Vite proxies `/api` to the local backend. After editing for production, run `npm run build` and restart the backend. API docs are at http://127.0.0.1:8000/docs.

See `VERIFICATION.md` for what was actually checked and remaining blockers. From the project root, `RUN_TRANSCRIPTION_TEST=1 python -m pytest -q` also runs the optional real-model smoke test (may download `tiny.en`).

## Limitations and troubleshooting

- Start with short sections (minutes). 8–10 hour streams are unbenchmarked; full preview generation and full signal passes can be expensive. Temp samples are bounded in RAM but grow on disk with duration. Future expansion can chunk extraction, preview segments and resumable checkpoints without changing ranking/UI contracts.
- Activity peaks are candidates only. Music, shouting, emotes and scene changes can trigger false positives. OCR, chat message counting, laughter understanding, and semantic video analysis are outside the current scope. Portrait exports use centered framing.
- No actual Twitch sample was supplied, so entertaining-highlight quality has not been evaluated.
- Missing ffprobe/ffmpeg: install Homebrew FFmpeg and restart the terminal. Invalid file/codec: check the job error; try converting the file to H.264/AAC MP4 externally.
- No audio: use visible-chat detection, manual clipping and manual captions; transcription is disabled for that source.
- Whisper unavailable: activate the backend venv, install `requirements-transcription.txt`, check network access and retry. If necessary choose `tiny.en`. CPU transcription is slower than accelerated alternatives.
- Subtitled export fails: verify the FFmpeg `subtitles` filter is installed. Retrying without burn-in should still work. Unicode glyph coverage depends on installed fonts; install fonts covering the language.
- Job interrupted by restart: submit it again. Failed/cancelled jobs terminate loading states. Completed outputs are verified with ffprobe.
- SQLite/permission/disk error: ensure the data directory is writable and disk has room for uploaded source, proxy, temporary samples and exports. This MVP has no disk quota or cleanup UI.
