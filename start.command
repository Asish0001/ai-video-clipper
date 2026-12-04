#!/bin/bash
set -e
cd "$(dirname "$0")"
if [ ! -f backend/.venv/bin/python ]; then
  echo 'Run the first-time setup in README.md first.'
  exit 1
fi
# The full Homebrew build includes the filter for burned-in subtitles.
for ffmpeg_bin in /opt/homebrew/opt/ffmpeg-full/bin /usr/local/opt/ffmpeg-full/bin; do
  if [ -x "$ffmpeg_bin/ffmpeg" ] && [ -x "$ffmpeg_bin/ffprobe" ]; then
    export PATH="$ffmpeg_bin:$PATH"
    break
  fi
done
cd backend
exec .venv/bin/python -m app.launcher
