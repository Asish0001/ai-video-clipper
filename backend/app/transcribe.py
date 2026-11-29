"""Isolated inference process: cancellation terminates downloads and inference too."""
import json
import os
from pathlib import Path
import sys


def main():
    try:
        from faster_whisper import WhisperModel
        from huggingface_hub.errors import LocalEntryNotFoundError
    except ImportError:
        raise SystemExit('Install transcription support: pip install -r requirements-transcription.txt. The first transcription downloads a model; other features work without it.')
    try:
        name = os.environ.get('WHISPER_MODEL', 'base.en')
        options = dict(device='cpu', compute_type='int8', cpu_threads=4, num_workers=1)
        try:
            model = WhisperModel(name, local_files_only=True, **options)
        except LocalEntryNotFoundError:
            model = WhisperModel(name, **options)
        def transcribe(path):
            segments, _ = model.transcribe(path, vad_filter=True)
            return [dict(start=s.start, end=s.end, text=s.text.strip()) for s in segments]

        source = Path(sys.argv[1])
        if len(sys.argv) > 3 and sys.argv[3] == '--batch':
            result = [transcribe(path) for path in json.loads(source.read_text())]
        else:
            result = transcribe(str(source))
        Path(sys.argv[2]).write_text(json.dumps(result))
    except Exception as exc:
        raise SystemExit(f'Local transcription failed: {exc}. Check internet access for the first model download, available disk space, and requirements-transcription.txt. Retry or add captions manually.')

if __name__=='__main__': main()
