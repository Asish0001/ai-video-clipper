# Verification report

## Safari editor playback and ClipFrenzy positioning (2026-11-29)

- Reproduced an intermittent blank initial editor frame in Safari 27.2 while the same video element returned visible pixels. The baseline playback sampled one or more clips from all three managed sources.
- After the fix, opened **Edit clip** and clicked **Play** for each of the 11 saved clips in the audit snapshot. Safari presented changing, non-black video frames and decoded non-silent audio for all 11. The snapshot retained every clip and export, and the checks added no generation jobs.
- Safari automatically built and played an excerpt when a copy of the full preview was unreadable. Backend tests covered replacing a rejected cached excerpt and rebuilding one whose file was missing.
- Used mouse drags on two saved clip copies, reopened both, and compared the editor, card poster, and decoded 1080 × 1920 export frames. Each clip kept its own profile and hook positions. Both exports used the shared profile artwork and showed the active subtitle in the black space below the footage.
- The production build and whitespace check passed. Backend tests reported 12 passed and 1 skipped.

## Playback after the workspace move

- Audited all three saved videos and recovered their managed source and preview paths from the current data folder. The migration preserves clip records, edits, and export history.
- In Chrome, loaded all 11 saved cards from an isolated copy of the moved workspace and played one clip per source in both the gallery and editor. The editor rebuilt a deliberately missing preview. Generate clips never ran during the check.
- A backend regression test removed a managed original, relinked its replacement to the same video ID, and checked that both saved clips were unchanged and playable.

## Reusing prepared TikTok exports

- In Chrome, opening Prepare TikTok post created zero export jobs. Clicking Prepare MP4 created one export, and reopening showed the same download. The download used the clip title. The grouped copy action copied one newline before the hashtags.
- The backend test reused a completed portrait export from the editor across two prepare requests. Separate changes to the trim, facecam region, and subtitles each created a new MP4. FFprobe confirmed the updated duration and portrait dimensions. Decoded frames confirmed the new framing and subtitle pixels, and the earlier files remained available.

## TikTok draft prefill

- Reproduced the empty Prepare TikTok post dialog for **16-Year-Old Wins $3 Million in Fortnite**. The saved record and workspace API both had a title and overview but a needs_note status with no caption or hashtags. Backfilled the saved record with a caption and #Fortnite #Esports, preserving its editor data and revision.
- In Safari 27.2, read both dialog text boxes immediately after opening them. The saved Fortnite clip and a clip newly generated from a speaking test video each contained a caption followed by one hashtag line, with the player still at zero seconds. Chrome also confirmed both prefills. Backend checks cover summary fallback, manual-caption preservation, and the distinction between failed drafting and missing context.

## Prepare TikTok post dialog (2026-11-28)

- In Chrome, opened the dialog on a Ron source excerpt and played its 9:16 preview. The caption and hashtags prefilled one text box. Copy produced exactly one line break before the hashtags. Saved edits appeared in the open editor, survived reload, and prefilled the dialog on reopening. Escape closed the dialog and paused its player.
- Prepared and downloaded the 1080 × 1920 MP4 from the dialog with saved split framing and subtitles off. Checked the TikTok Studio link and confirmed the browser made no TikTok requests during verification. The production build and `git diff --check` passed. Backend tests reported 9 passed and 1 skipped.

## Generation status and TikTok export (2026-11-28)

- In Chrome, checked Finding highlights, Preparing previews, counted TikTok drafts, completion, cancellation, and Retry using controlled job states. The backend test checked the worker's real draft progression and published result count.
- In Chrome, saved a card's title and overview, reloaded, and confirmed both edits persisted. Compared the rendered TikTok text and clipboard contents byte for byte. Both used one LF between the caption and the hashtag line.
- Exported a Ron source excerpt from its card with saved split framing and subtitles switched off. Verified the 1080 × 1920 MP4, byte-range download, and TikTok Studio upload link. The backend regression test also decoded frames to check subtitles were off. No TikTok account was needed for these checks.

## Suggested moment cards (2026-11-28)

- Chrome played the Ron source segment from its card without opening the editor or changing scroll position. The second card paused the first, Copy matched the displayed draft, and Edit clip opened trim, framing, and subtitle controls.
- Checked side-by-side desktop layout and player-above-details layout at 390 pixels wide. The browser reported a 360 × 640 playable preview. The backend test also checked the poster, the trimmed preview duration, and byte-range playback.
- The installed local model generated a title, description, and hashtags from the Ron transcript excerpt and scene note. The backend test confirmed generated suggestions store the title and draft.
- The production build and `git diff --check` passed. The backend suite reported 9 passed and 1 skipped. Safari was outside this check.

## Clip types and TikTok drafting (2026-11-28)

- In Chrome, the workspace opened without a full-stream player. Advanced loaded a still from the Ron source and accepted a manually drawn chat region. A backend regression test fed identical peaks to Funny reactions and Gameplay highlights and confirmed the first result changed with the selected type. The installed model also preferred the prank for Funny reactions and the clutch round for Gameplay highlights.
- Used the saved Ron clip at 23:39.5–24:09.5 in an isolated workspace. The transcript-only draft asked for more context. With a short note about the montage, the local model wrote “Ron reacts to a fan-made montage showing him and his old duo, then jokes he was replaced first.” It suggested `#FanEdit #StreamReaction #StreamingDuo`. Manual changes copied to the clipboard and survived saving and reopening.
- Exported the Ron clip twice with subtitles enabled and disabled. Both MP4s were downloadable, 30 seconds long, and 1080 × 1920. Decoded output frames contained subtitle pixels only when enabled, matching the preview toggle.
- The frontend production build and `git diff --check` passed, and the backend suite reported 9 passed and 1 skipped (the opt-in Whisper model-download test). Live-stream ranking quality was checked with controlled candidates, and Safari was outside the browser verification.

## Portrait clip editor (2026-11-28)

- In headless Chrome on macOS, a generated speaking clip went through highlight detection and opened from Suggested moments. Cached `base.en` ran locally with the model hub offline. The preview played, both trim handles moved, and manually selected facecam and main regions appeared in the correct halves.
- The clip reopened after a page reload with its trim, split regions, corrected subtitle, Bold preset, subtitle visibility, and edited TikTok text. Regenerating from a note produced a relevant hashtag. Copy placed the edited description and hashtags on the clipboard.
- FFprobe measured 1080 × 1920 exports for both layouts. Decoded frames confirmed the selected regions, the full source framing, and the presence of Bold subtitles with subtitles enabled. The same split layout exported without visible subtitles after disabling them in the preview.
- Backend regression checks cover trim-relative caption timing, restored captions when the trim expands, Clean and Bold export, and a local-source proxy spanning the full selection. Safari and a first-time model download were outside this verification.

## Open local video (2026-11-27)

- In headless Chrome on macOS, the app played a local H.264 MP4 directly. For a 12-second FFV1/MKV sample, it analyzed the original, played a six-second clip preview, and exported six seconds as an MP4. The source directory stayed empty and the cache held only the requested 312,215-byte clip preview plus signal summaries. Moving the original showed the recovery message and disabled export. Importing the MP4 through the existing upload control still created a copy and played its full-length preview.
- The backend suite passed six tests with the optional real Whisper test skipped. The local-source test checks the 30-second preview cap, a 42-second export from the original, audio and chat analysis, and the original file’s checksum after removing the isolated workspace.
- The Vite production build and `git diff --check` passed. Full-length streams and Safari were not tested for this update.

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
- The original MVP copied uploads and generated full-length previews.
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
