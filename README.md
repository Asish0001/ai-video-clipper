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

Install llama.cpp and the Qwen3-VL vision model for clip descriptions, tweets, TikTok drafts, and model-assisted ranking. The download is about 3 GB and is reused after setup. The model runs on the Apple Silicon GPU, and the app never sends media, transcripts, or notes off your computer.

```bash
brew install llama.cpp
mkdir -p backend/data/models
base='https://huggingface.co/Qwen/Qwen3-VL-4B-Instruct-GGUF/resolve/1cd86afb9a95c410a6038ab3b40d8b578c892266'
curl -fL "$base/Qwen3VL-4B-Instruct-Q4_K_M.gguf" -o backend/data/models/Qwen3VL-4B-Instruct-Q4_K_M.gguf
curl -fL "$base/mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf" -o backend/data/models/mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf
```

Clipper starts one `llama-server` the first time it needs the model and keeps it loaded until you stop Clipper. The first draft after startup waits about 30 seconds while the model loads; later requests take a few seconds each. The vision model looks at four frames of each clip, so tweets can describe gameplay that has little dialogue. The earlier text-only `Qwen3-4B-Instruct-2507-Q4_K_M.gguf` still works if the vision files are missing, but it can't see the video. You can delete it once the vision model is installed.

To use a different GGUF, set `CLIPPER_TEXT_MODEL`, plus `CLIPPER_MMPROJ` for a vision model's projector. Without a local model, clips still rank using transcript and visual cues, and you write tweets and captions yourself. If Tesseract is installed, ranking can use text detected in candidate frames, such as a WASTED or end-of-round screen. The model shares memory with everything else on the Mac: on an 8 GB machine, close large apps before generating a batch.

## Workflow

### Generate clips

1. Use **Upload video**, select an existing source, or read the original in place with **Open local video**. To open in place, select the video in Finder, press Option–Command–C, and choose **Paste path** in Clipper.
2. Choose **Best moments**, **Funny reactions**, or **Gameplay highlights**, enter the **Game** (default **GTA 6**), and pick a **Tweet tone**. The default is **Witty**. Click **Generate clips**. Clipper ranks candidate peaks, describes each clip from its frames and dialogue, and drafts a short tweet in a gamer's voice from that description, the trimmed captions, and any saved scene note. The tweet and its one or two relevant hashtags go on the ClipFrenzy video and into the suggested TikTok caption before the preview opens. Open **Advanced** to change detection settings or mark the chat region on a still. **Cancel** and **Retry** appear beside the progress status when applicable.
3. **Review queue** shows one clip at a time for the selected recording, with a playable 9:16 preview, source timestamps, an overview, and the on-video tweet. **Keep** saves pending edits and moves the clip to **Saved clips**. **Skip** saves edits and sends the clip to the back of the queue. **Trash** deletes the clip record and preserves the source and existing exports. Queue order and saved clips persist across reloads. New generations append to the queue.

### Import a Twitch VOD

Use this only for public VODs you have permission to process. Click **Import Twitch VOD**, paste a link like `https://www.twitch.tv/videos/123456789`, and optionally enter a **Start** and **End** (`1:02:03`, `62:03`, `1h2m3s`, or seconds; blank means the start or end of the VOD). Set **Clips**, then click **Scan VOD**. Clipper resolves the VOD with yt-dlp and streams its audio-only rendition to measure loudness without saving it. The progress bar shows how much of the range has been scanned. It ranks peaks with the same highlight detector as local videos, transcribes and ranks candidates from that audio stream, then downloads only the HLS segments around each kept clip (15 s of padding, rounded out to Twitch's 10 s segments) at up to 1080p. Each clip is downloaded, described, and given its tweet in turn, and joins the end of the review queue as soon as it's ready, so you can play, edit, keep, skip, or trash it while the rest are still processing. The status shows how many are ready, such as “2 of 5 clips ready”. Clips go through the same review queue, tweet drafting, editor, and MP4 export as uploaded videos. Card and editor times are VOD times, and **Open on Twitch** links to the VOD.

**Cancel** keeps the clips that are already ready and deletes the download in progress. Temporary segment files are removed after each window and on restart. **Generate clips** on an imported VOD rescans the same range with new settings, reusing the cached loudness. **Remove VOD import** on the VOD's info line shows how many clips will be deleted and how much disk the downloaded windows use. After you confirm, it deletes the import, its clips, and its windows. MP4s you already exported stay downloadable under **Export history · removed VOD imports**. Cancel a running import before removing it. Chat-region detection and manual clips aren't available for VODs. Subscriber-only, deleted, and still-live streams can't be imported.

Use **Retry missing tweets** to fill blank ClipFrenzy tweets on clips from the selected recording. This drafts with the local model and preserves existing tweets, manually cleared tweets, and manually saved TikTok captions.

### Edit a clip

Use **Edit clip** to drag the trim handles or enter exact timestamps. New clips start in **ClipFrenzy**. Upload the shared profile picture from the workspace header, then drag the profile and tweet independently in the editor and save their positions per clip. The charcoal post card includes a decorative Follow pill, engagement counts, time, date, and views. The editor, gallery, TikTok dialog, and MP4 use the same artwork. Turn on an exact transcript quote to include a second line. **Framing** also offers **Full Frame** and **Facecam + Main Video**.

Use **Edit details** on the card to change the gallery title or overview. Use **Edit tweet** to change the on-video text directly. In **Edit clip**, choose a **Tweet tone** and use **Regenerate on-video tweet** to draft from the pending trim and captions. **Save edits** applies the draft and refreshes the shared suggestion. Use **Prepare TikTok post** to edit the post caption. A manually saved caption keeps priority.

Tweets react to what happens in the clip. The model writes four drafts, Clipper drops drafts that copy the dialogue or reuse a phrase from another tweet in the recording, and the model picks the best remaining one. Tweets use one hashtag 80% of the time and two 20% of the time: the game's tag, such as #GTA6, then a tag about the moment when one fits. They use up to three emojis only where they fit, mostly 😂 or 🤣. The body and hashtags fit within 140 characters. **Generate clips** gives each clip up to 75 seconds, including the description and the first model load. **Regenerate on-video tweet** gives the model up to 90 seconds and describes a pending trim from its own frames. When no draft is accepted, **Needs editing** shows the reason and a caption cue when available.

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
- `backend/app/context.py`: prompts and structured results for clip descriptions, tweets, captions, and ranking.
- `backend/app/twitch.py`: Twitch VOD links, yt-dlp stream lookup, streamed audio scans, and segment downloads for selected windows.
- `backend/app/llm.py`: the persistent local `llama-server` used for text and image prompts.
- `backend/app/transcribe.py`: isolated cancellable Whisper inference/model download subprocess.
- `backend/app/editor.py`: saved edit models and portrait framing and subtitle filters.
- `backend/app/branding.py`: ClipFrenzy profile, post artwork, and decorative metadata used by previews and exports.
- `frontend/src/main.jsx`, `SuggestedClip.jsx`, `ClipEditor.jsx`, and `PrepareTikTokPost.jsx`: generation workspace, result cards, editor, and TikTok dialog.
- `backend/tests/test_workflow.py`: synthetic media and API integration tests.
- `backend/tests/test_twitch.py`: VOD link and time parsing, playlists, audio scans, and import, rescan, and cancellation with Twitch mocked.

SQLite uses WAL and one JSON record per entity in videos/clips/jobs/exports tables. Jobs are stored before queueing. On startup, the backend locks its workspace before opening SQLite and marking interrupted jobs failed. The lock is held until the worker stops. Use one Uvicorn worker and avoid development reload during ongoing jobs. The in-memory queue dispatches work. Interrupted jobs require explicit resubmission.

Default data layout:

```
backend/data/
  clipper.sqlite3
  sources/   # immutable uploaded originals and downloaded VOD windows, generated internal names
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

- ClipFrenzy saves its on-video tweet separately from the gallery title. A single clear caption line can establish the topic. If the clip shows **Needs editing**, write a tweet, edit the clip overview, or add context in **Prepare TikTok post** before regenerating.
- Start with short sections. Streams of 8–10 hours are unbenchmarked. Analysis reads the duration of the source and temporary samples grow with its length. Uploads also generate a full-length preview.
- Music, shouting, and scene changes can trigger false positives. Chat detection measures changes in a selected on-screen area. Optional OCR samples frames for readable text. Review the suggested clips for context.
- Highlight ranking was checked on controlled candidates. Ranking quality on full-length streams remains unbenchmarked.
- Missing ffprobe/ffmpeg: install Homebrew FFmpeg and restart the terminal. Invalid file/codec: check the job error; try converting the file to H.264/AAC MP4 externally.
- No audio: use visible-chat detection, manual clipping and manual captions; transcription is disabled for that source.
- Whisper unavailable: activate the backend venv, install `requirements-transcription.txt`, check network access and retry. If necessary choose `tiny.en`. CPU transcription is slower than accelerated alternatives.
- For subtitled exports, use `ffmpeg-full` with libass filters. Install fonts covering the language if subtitle glyphs are missing.
- Job interrupted by restart: submit it again. Failed/cancelled jobs terminate loading states. Completed outputs are verified with ffprobe.
- SQLite/permission/disk error: ensure the data directory is writable and disk has room for uploaded source, proxy, temporary samples and exports. This MVP has no disk quota or cleanup UI.
