# Verification report

## macOS workspace update (2026-11-27)

- On Apple Silicon with Python 3.11.6, Node 22.19.0, and Homebrew `ffmpeg-full` 9.0.2, the backend suite passed 5 tests. The optional real Whisper model test was skipped in this run.
- The tests check H.264 previews with AAC audio when available, silent previews, and MP4 downloads in original and 1080 × 1920 portrait layouts. They exercise both layouts with and without subtitle burn-in and check output dimensions, duration, and audio with ffprobe.
- The deletion test checks persistence in SQLite, cancellation of pending transcription for the deleted clip, and continued access to the source and an existing export.
- `npm run build`, `bash -n start.command`, and `git diff --check` passed. The updated layout and subtitle appearance were not reviewed in a browser in this run.

## Linux MVP checks (2026-11-13)

The original MVP ran in a Linux container with Python 3.12, Node, and software FFmpeg.

## Checks completed

- Dependency installation from the pinned backend manifests, including optional faster-whisper and compatible PyAV 18.1.0.
- `npm ci` and the Vite production build succeeded.
- `RUN_TRANSCRIPTION_TEST=1 python3 -m pytest -q` from the project root: 5 integration/signal tests, including real CPU Whisper inference.
- Generated video/audio fixtures validate metadata, range-based media serving, manual trim validation, MP4 download, actual output duration/audio via ffprobe, SRT timestamps, and burned-in subtitle export using libass.
- Audio and cropped-frame chat analysis execute real FFmpeg/OpenCV extraction and produce valid, non-overlapping clip candidates. Flat signals, absent signals and isolated one-second spikes return no candidates.
- Caption invalidation after trim, invalid region rejection, corrupt video failure, empty silent-video analysis and silent-video export.
- Persistent job completion/failure, interrupted-job recovery and active subprocess cancellation; cancellation terminates a real long-running subprocess promptly.
- Real `tiny.en` model download and inference through the background transcription job completed on a generated tone clip. This verifies the model/inference integration and empty speech result; it does not measure speech-recognition accuracy. Production default is `base.en`, which was not separately benchmarked.

## Problems found and fixed

- PyAV 19 removed a decoder argument used by faster-whisper 1.2.1. Pinned PyAV 18.1.0 and retested inference.
- Native runtime diagnostics can write to stdout. Transcription results now use a temporary JSON file rather than parsing stdout logs.
- Transcription subprocess discovery now uses an absolute script path and works independently of the launching working directory.
- Cache hits can finish before a cancellation request arrives; tests correctly distinguish a completed job from a running job cancelled at a safe point.
- Media subtitle filters use a generated relative filename with a controlled working directory, avoiding source-directory quoting problems.

## Not verified / deferred

- Browser interaction and visual inspection: attempted with Playwright; installed Chromium cannot create its process-singleton socket in this environment (`Operation not permitted`). A browser download fallback also failed. Frontend compilation passed, but no browser workflow or screenshot is claimed.
- Actual Twitch stream highlight quality: no sample provided. The generated fixture establishes mechanics only.
- A clean Apple Silicon installation, speech accuracy, multilingual fonts, Safari interaction, very large files, and 8–10 hour processing performance remain unverified.
- Optional direct local-path input is deferred. Imports duplicate files; preview and intermediate files require additional disk space.
- Source and export cleanup, a draggable trim timeline, semantic humor detection, OCR, and hardware acceleration are deferred.

## Reproduce

```bash
# From ai-video-clipper, with backend/.venv activated:
python -m pytest -q
# Include optional real inference; may download tiny.en:
RUN_TRANSCRIPTION_TEST=1 python -m pytest -q
cd frontend
npm ci
npm run build
```

Default tests do not require a model download; the real inference test is explicitly opt-in. Integration tests always use a separate temporary data directory.
