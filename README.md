# AI Video Clipper

Turn long recordings into vertical clips on your computer. Find highlights, review them in a saved queue, edit the framing and subtitles, and export a **1080 × 1920 MP4** or **SRT**.

- **Find highlights.** Upload a recording or open a local file in place. Choose Best moments, Funny reactions, or Gameplay highlights.
- **Review and edit.** Preview clips in 9:16, keep or skip suggestions, trim the video, and correct subtitles.
- **Prepare a post.** Use the ClipFrenzy layout with an editable tweet, then export an MP4 and copy a caption for manual upload.

Twitch VOD URL import and progressive review are available on the [`gta6-tweets` branch](https://github.com/Asish0001/ai-video-clipper/tree/gta6-tweets).

## Quick start

Use a native arm64 terminal on macOS Apple Silicon, Python 3.11, and Node 22.12 or newer. Install [Homebrew](https://brew.sh/) if needed.

```bash
brew install ffmpeg-full node python@3.11
git clone https://github.com/Asish0001/ai-video-clipper.git
cd ai-video-clipper
python3.11 -m venv backend/.venv
source backend/.venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r backend/requirements-dev.txt
./start.command
```

Open [localhost:8000](http://127.0.0.1:8000). The launcher builds the frontend when needed and prefers `ffmpeg-full` for burned-in subtitles. Press **Control-C** in the terminal that launched the server to stop it.

### Optional local models

**Transcription.** With the backend virtual environment active, run:

```bash
python -m pip install -r backend/requirements-transcription.txt
```

The first transcription downloads Whisper's `base.en` model and caches it locally. Set `WHISPER_MODEL=base` in the launch shell for multilingual speech, or use `tiny.en` for a smaller English model. Manual captions, clipping, and export also work without Whisper.

**Drafting and ranking.** Install llama.cpp and download the local model (about 2.5 GB):

```bash
brew install llama.cpp
mkdir -p backend/data/models
curl -fL 'https://huggingface.co/unsloth/Qwen3-4B-Instruct-2507-GGUF/resolve/1872720/Qwen3-4B-Instruct-2507-Q4_K_M.gguf' \
  -o backend/data/models/Qwen3-4B-Instruct-2507-Q4_K_M.gguf
```

Use `CLIPPER_TEXT_MODEL` in the launch shell to select a compatible GGUF. Media, transcripts, and notes are processed locally. With Tesseract installed, ranking can also use text detected in sampled frames.

## Workflow

1. **Import.** Choose **Upload video** or **Open local video**. To open in place on macOS, select the file in Finder, press Option–Command–C, and choose **Paste path** in Clipper.
2. **Generate and review.** Pick a clip type and tweet tone, then click **Generate clips**. **Advanced** contains detection settings and the optional on-screen chat region. In the review queue, **Keep** saves a clip, **Skip** sends it to the back, and **Trash** removes the clip record while retaining its source and exports.
3. **Edit.** Trim with handles or exact timestamps. Choose **ClipFrenzy**, **Full Frame**, or **Facecam + Main Video**. Correct subtitles, edit the tweet, and use **Save edits** to apply changes. **Download SRT** uses the saved trim and caption track.
4. **Export.** Use **Export MP4** or open **Prepare TikTok post** to review the video and caption together. **Prepare MP4** renders the saved edit. Download the file from the dialog or **Export history**, then upload manually in TikTok Studio.

The on-video tweet is editable separately from the gallery title. If a draft shows **Needs editing**, edit it manually, improve the clip overview, or add context and regenerate. A manually saved TikTok caption takes priority over the suggested text.

## How it works

| Layer | Implementation |
| --- | --- |
| Frontend | React and Vite for the review queue, clip editor, and export dialog |
| Backend | FastAPI, SQLite in WAL mode, and one sequential background worker |
| Highlight detection | FFmpeg samples audio and visible chat activity. Clip type, transcript, and visual evidence guide ranking |
| Media processing | FFmpeg renders previews, portraits, and subtitles. Whisper and llama.cpp provide optional local inference |

The default workspace is `backend/data/`. It holds the database, uploaded sources, previews, models, temporary files, and exports. Set `CLIPPER_DATA` in the launching shell to change it. See [backend/.env.example](backend/.env.example) for configuration. Keep the server bound to loopback and back up the workspace with the server stopped. Use **Relink source** if an in-place recording moves.

## Development

Run the backend from the repository root:

```bash
source backend/.venv/bin/activate
python -m pytest -q
cd backend
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

In a second terminal, from the repository root:

```bash
cd frontend
npm ci
npm run dev
```

Open [Vite on port 5173](http://127.0.0.1:5173) for development or [the API docs](http://127.0.0.1:8000/docs) for backend endpoints. See [VERIFICATION.md](VERIFICATION.md) for tested environments and commands.

## Limitations

- Start with a short recording. Longer sources take more time and disk space to analyze, and uploads also generate a full-length preview.
- Music, shouting, and scene changes can produce false positives. Review suggested clips and draft text before posting.
- Use `ffmpeg-full` for subtitle rendering. For playback or codec issues, try an H.264/AAC MP4.
- If a restart interrupts a job, submit it again. Clip generation supports cancellation.
