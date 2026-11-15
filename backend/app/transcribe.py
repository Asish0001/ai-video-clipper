"""Isolated inference process: cancellation terminates downloads and inference too."""
import json
import os
from pathlib import Path
import sys


def main():
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise SystemExit('Install transcription support: pip install -r requirements-transcription.txt. The first transcription downloads a model; other features work without it.')
    try:
        model = WhisperModel(os.environ.get('WHISPER_MODEL','base.en'),device='cpu',compute_type='int8',cpu_threads=4,num_workers=1)
        segments,_ = model.transcribe(sys.argv[1],vad_filter=True)
        Path(sys.argv[2]).write_text(json.dumps([dict(start=s.start,end=s.end,text=s.text.strip()) for s in segments]))
    except Exception as exc:
        raise SystemExit(f'Local transcription failed: {exc}. Check internet access for the first model download, available disk space, and requirements-transcription.txt. Retry or add captions manually.')

if __name__=='__main__': main()
