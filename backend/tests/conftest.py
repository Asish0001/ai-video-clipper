import os
from pathlib import Path
import tempfile
# Set before app imports: never point integration tests at a user's workspace.
os.environ['CLIPPER_DATA'] = tempfile.mkdtemp(prefix='clipper-test-')
# Tests mock the language model. Never load a configured one.
os.environ.pop('CLIPPER_TEXT_MODEL', None)
os.environ.pop('CLIPPER_MMPROJ', None)
# Match start.command: Homebrew's ffmpeg-full has the subtitle filters that exports use.
for folder in ('/opt/homebrew/opt/ffmpeg-full/bin', '/usr/local/opt/ffmpeg-full/bin'):
    if (Path(folder) / 'ffmpeg').exists() and (Path(folder) / 'ffprobe').exists():
        os.environ['PATH'] = folder + os.pathsep + os.environ.get('PATH', '')
        break
