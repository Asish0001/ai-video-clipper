# AI Video Clipper

A local video workspace for turning streams into portrait clips. Generate clips by type, trim and caption them, draft TikTok text, and export MP4 and SRT. Video, transcript, and note processing all run on your computer.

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

Open **http://127.0.0.1:8000**. The server runs in the terminal that launched it. Press Control-C there to stop it and release port 8000. Closing Safari or VS Code leaves a server running in a separate terminal. Run `./start.command` from the project root. If Clipper is already serving on port 8000, the launcher prints its URL and exits successfully. If the port is occupied by another app, it reports the conflict and leaves that app running. The launcher builds the frontend when production assets are missing and prefers Homebrew's `ffmpeg-full` for burned-in captions. Use Python 3.11 and a native arm64 terminal on Apple Silicon. Whisper runs locally on the CPU with int8 quantization. Node 22.12 or newer is recommended.

The first automatic transcription downloads the `base.en` Whisper model (internet and disk space required). Subsequent runs reuse the model cache. For multilingual speech set `export WHISPER_MODEL=base` before starting; `tiny.en` is a smaller English option. Install errors or model download failures do not disable analysis, manual captions, clipping, or export. For a SOCKS proxy, additionally install `httpx[socks]` in the venv.

Dependencies are pinned in manifests and `frontend/package-lock.json`. PyAV is pinned below 19 because faster-whisper 1.2.1 uses a decoder option removed in PyAV 19. See [VERIFICATION.md](VERIFICATION.md) for the tested environments and commands.

## Local drafting model

Install llama.cpp for original TikTok drafts and model-assisted clip ranking. The download is about 2.5 GB and is reused after setup. The app never sends media, transcripts, or notes to the model host.

```bash
brew install llama.cpp
mkdir -p backend/data/models
curl -fL 'https://huggingface.co/unsloth/Qwen3-4B-Instruct-2507-GGUF/resolve/1872720/Qwen3-4B-Instruct-2507-Q4_K_M.gguf' \
  -o backend/data/models/Qwen3-4B-Instruct-2507-Q4_K_M.gguf
```

The app also accepts a compatible local GGUF through the `CLIPPER_TEXT_MODEL` environment variable. Without the local model, clips still rank using available transcript and visual cues, and you can write post text manually. If Tesseract is installed, ranking can use text detected in candidate frames, such as an end-of-round screen.

## Workflow

### Generate clips

1. Use **Upload video**, select an existing source, or read the original in place with **Open local video**. To open in place, select the video in Finder, press Option–Command–C, and choose **Paste path** in Clipper.
2. Choose **Best moments**, **Funny reactions**, or **Gameplay highlights** and pick a **Tweet tone**. The default is **Witty**. Click **Generate clips**. Clipper ranks candidate peaks and drafts one short English tweet from each clip overview. The tweet and its two or three hashtags go on the ClipFrenzy video and into the suggested TikTok caption before the preview opens. Open **Advanced** to change detection settings or mark the chat region on a still. **Cancel** and **Retry** appear beside the progress status when applicable.
3. **Review queue** shows one clip at a time for the selected recording, with a playable 9:16 preview, source timestamps, an overview, and TikTok post text when available. **Keep** saves pending edits and moves the clip to **Saved clips**. **Skip** saves edits and sends the clip to the back of the queue. **Trash** deletes the clip record and preserves the source and existing exports. Queue order and saved clips persist across reloads. New generations append to the queue.

### Edit a clip

Use **Edit clip** to drag the trim handles or enter exact timestamps. New clips start in **ClipFrenzy**. Upload the shared profile picture from the workspace header, then drag the profile and tweet independently in the editor and save their positions per clip. The charcoal post card includes a decorative Follow pill, engagement counts, time, date, and views. The editor, gallery, TikTok dialog, and MP4 use the same artwork. Turn on an exact transcript quote to include a second line. **Framing** also offers **Full Frame** and **Facecam + Main Video**.

Use **Edit details** on the card to change the gallery title or overview. Use **Edit tweet** to change the on-video text directly. In **Edit clip**, choose a **Tweet tone** and use **Regenerate on-video tweet** or **Regenerate caption** to replace that field. Regeneration also refreshes the shared suggestion, and manual edits in the other field are preserved. **Save edits** applies the draft.

Automatic tweet drafting checks the reaction against the overview and dialogue. Drafting, review, and retries share a 75-second deadline. Clipper uses a grounded fallback when it has enough evidence. A clip with no accepted reaction shows **Needs editing**.

Subtitle timings stay anchored to the source as you change the trim. In ClipFrenzy, spoken subtitles sit in the center of the black space below the footage and are slightly larger than the tweet text. Correct subtitles, pick a style, and use **Show subtitles** to control their visibility in the preview and MP4. **Download SRT** uses the saved trim and caption track. Click **Save edits** to apply your changes. The editor automatically creates a playable excerpt if the saved preview is unavailable or the browser cannot decode the source. Use **Rebuild preview** to retry.

### Prepare a TikTok post

Open **Prepare TikTok post** to check the preview and edit the caption and hashtags in one box. **Save caption** keeps your edits. Clipper fills missing drafts on older cards as you view them, using the saved title and overview when they contain enough context. Use **Retry** after a draft error or **Add context** when a short note would clarify the clip.

**Prepare MP4** renders a 1080 × 1920 video on demand with the saved trim, framing, and subtitles. Open the dialog again to use an existing matching export. Changing a saved media setting makes the updated clip available to prepare. Finished files stay in **Export history**.

Once the MP4 is ready, **Download MP4** uses the clip title as the filename when one is saved. **Copy caption & hashtags** puts the tags on the very next line. **Open TikTok Studio** takes you to the manual upload page.

TikTok Inbox upload requires a registered developer app with the Content Posting API enabled, approval for `video.upload`, and authorization from the target TikTok account through OAuth. [TikTok’s Upload API prerequisites](https://developers.tiktok.com/docs/en/content-posting-api-get-started-upload-content)

**Delete** removes the clip and its captions and cancels any pending transcription for that clip. Its source video and existing MP4 exports stay available.

## Architecture and storage

- `backend/app/main.py`: validated API, SQLite records, one sequential background worker, process lifecycle, media operations and safe managed-file endpoints.
- `backend/app/detection.py`: peak detection and clip-type scoring.
- `backend/app/context.py`: local language model prompts and structured results.
- `backend/app/transcribe.py`: isolated cancellable Whisper inference/model download subprocess.
- `backend/app/editor.py`: saved edit models and portrait framing and subtitle filters.
- `backend/app/branding.py`: ClipFrenzy profile, post artwork, and decorative metadata used by previews and exports.
- `frontend/src/main.jsx`, `SuggestedClip.jsx`, `ClipEditor.jsx`, and `PrepareTikTokPost.jsx`: generation workspace, result cards, editor, and TikTok dialog.
- `backend/tests/test_workflow.py`: synthetic media and API integration tests.

SQLite uses WAL and one JSON record per entity in videos/clips/jobs/exports tables. Jobs are stored before queueing. On startup, the backend locks its workspace before opening SQLite and marking interrupted jobs failed. The lock is held until the worker stops. Use one Uvicorn worker and avoid development reload during ongoing jobs. The in-memory queue dispatches work. Interrupted jobs require explicit resubmission.

Default data layout:

```
backend/data/
  clipper.sqlite3
  sources/   # immutable uploaded originals, generated internal names
  cache/     # source and clip previews, posters, signal summaries, transcripts
  models/    # optional local drafting model
  branding/  # current ClipFrenzy picture and earlier versions used by exports
  temp/      # temporary audio/frame/subtitle files, removed after each job
  exports/   # verified MP4 results
```

Set `CLIPPER_DATA` in the launching shell to relocate the workspace. `.env.example` documents variables; it is not automatically loaded. Back up the data directory while the server is stopped. **Open local video** requires the original to be outside the data directory, so clearing that directory leaves it intact. Managed uploads and previews resolve from the current data folder after a workspace move. If an original is unavailable, select the saved video and use **Relink source** with its full path. This updates the source for all of its clips and keeps their edits. The editor prepares a missing preview on demand. All media URLs resolve saved IDs. Host and Origin checks limit access to the local browser. Keep the server bound to loopback.

FFmpeg writes low-rate audio/frame samples to temporary disk for both local and uploaded sources. Python reads bounded blocks and keeps per-second summaries in memory. The audio and chat caches use the video ID, signal type, extractor version, and chat rectangle. Ranking uses the current settings. Each local video keeps its most recent clip preview. Files interrupted by a hard crash may remain under temp. With the app stopped, you can delete the contents of `data/temp`. Source videos and old exports are retained.

Activity detection computes one-second mono RMS audio and one-frame-per-second grayscale chat differences (160×90, blurred with OpenCV). Scores use a rolling 31-second median/MAD baseline and a global variability floor, capped, filtered to reject isolated one-second spikes, and smoothed over two seconds. Available weighted signals are renormalized; absent chat does not penalize audio. Activity scoring selects non-overlapping candidate windows. The selected clip type and available transcript and visual evidence determine the final order. The event time is stored separately. Context may shift near source boundaries, or be capped to maximum length. Clips shorter than the minimum are possible only when the entire source is shorter.

Cancellation checks between stages and sample blocks, and terminates active FFmpeg or transcription subprocesses. The Cancel button applies to clip generation. A source upload finishes transferring before its background processing starts. The UI reports stages instead of fabricated percentages. CPU-only software encoding works without hardware acceleration.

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

- ClipFrenzy saves its on-video reaction separately from the gallery title. If the local model cannot draft a grounded reaction, the offline fallback only drafts when it can identify a specific action and why it stands out. **Needs editing** means the clip needs a written tweet or a more specific **What happened?** note before ClipFrenzy export.
- Start with short sections. Streams of 8–10 hours are unbenchmarked. Analysis reads the duration of the source and temporary samples grow with its length. Uploads also generate a full-length preview.
- Music, shouting, and scene changes can trigger false positives. Chat detection measures changes in a selected on-screen area. Optional OCR samples frames for readable text. Review the suggested clips for context.
- Highlight ranking was checked on controlled candidates. Ranking quality on full-length streams remains unbenchmarked.
- Missing ffprobe/ffmpeg: install Homebrew FFmpeg and restart the terminal. Invalid file/codec: check the job error; try converting the file to H.264/AAC MP4 externally.
- No audio: use visible-chat detection, manual clipping and manual captions; transcription is disabled for that source.
- Whisper unavailable: activate the backend venv, install `requirements-transcription.txt`, check network access and retry. If necessary choose `tiny.en`. CPU transcription is slower than accelerated alternatives.
- For subtitled exports, use `ffmpeg-full` with libass filters. Install fonts covering the language if subtitle glyphs are missing.
- Job interrupted by restart: submit it again. Failed/cancelled jobs terminate loading states. Completed outputs are verified with ffprobe.
- SQLite/permission/disk error: ensure the data directory is writable and disk has room for uploaded source, proxy, temporary samples and exports. This MVP has no disk quota or cleanup UI.

## Project timeline

### November 30, 2026

- Replaced Suggested moments with a persistent one-clip review queue and a separate Saved clips view. Verified Keep, Skip, Trash, failed-save handling, and reload persistence with three clips in Chrome.
- Added inline tweet editing on the clip card and kept gallery titles separate. Updated automatic drafting to reject copied descriptions and retry on the moment. Automatic tweet display remains an open issue. The backend suite passed 22 tests with the opt-in Whisper test skipped.

### November 29, 2026

- Made **Prepare MP4** render on demand and reuse matching TikTok exports. Grouped the download, caption copy, and TikTok Studio actions.
- Restored playback after the workspace move. Added **Relink source**, native editor playback for Full Frame and ClipFrenzy, and recovery for missing or rejected previews. Verified playback and decoded audio across 11 saved clips in Safari.
- Added the purple generation status bar with stage counts, Cancel, and Retry, plus **Paste path** for originals opened in place.
- Added ClipFrenzy as the default for new clips. The charcoal post card has a shared profile picture, optional transcript quote, decorative Follow and engagement, and a time, date, and views row. Profile and tweet positions are saved per clip.
- Linked the editable card title to the on-video tweet. New clips and **Regenerate** share one local generator for short, grounded reactions, and the editor previews the line before saving.
- Centered larger spoken subtitles below the footage and checked the finished artwork and captions in fresh 1080 × 1920 MP4s.

### November 28, 2026

- Simplified clip generation around three clip types and added playable vertical previews in a single-column results list.
- Added editable titles, clip overviews, TikTok draft prefill, and the **Prepare TikTok post** dialog.
