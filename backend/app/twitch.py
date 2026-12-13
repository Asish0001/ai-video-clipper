"""Import public Twitch VODs: resolve their streams, scan audio, and fetch selected windows.

Only the audio stream is read for the whole scan range, and only the video segments
that cover each selected clip are downloaded.
"""
from dataclasses import dataclass
import gzip
import re
import shutil
import subprocess
from tempfile import TemporaryFile
import time
import urllib.parse
import urllib.request

import numpy as np

VOD_URL = re.compile(r'^https?://(?:www\.|m\.)?twitch\.tv/videos/(\d+)/?(?:[?#].*)?$')
MAX_HEIGHT = 1080
SCAN_RATE = 8000


def parse_vod_url(text):
    match = VOD_URL.match((text or '').strip())
    if not match:
        raise ValueError('Enter a Twitch VOD link like https://www.twitch.tv/videos/123456789.')
    return match[1]


def parse_time(value):
    """Seconds from '1:02:03', '62:03', '3723', '1h2m3s', or None for blank."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
    else:
        text = value.strip().lower()
        if match := re.fullmatch(r'(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+(?:\.\d+)?)s)?', text):
            if not any(match.groups()):
                raise ValueError(f'Use a time like 1:02:03, not “{value}”.')
            hours, minutes, secs = match.groups()
            seconds = int(hours or 0) * 3600 + int(minutes or 0) * 60 + float(secs or 0)
        elif re.fullmatch(r'\d+(?:\.\d+)?(?::\d{1,2}(?:\.\d+)?){0,2}', text):
            seconds = 0.0
            for part in text.split(':'):
                seconds = seconds * 60 + float(part)
        else:
            raise ValueError(f'Use a time like 1:02:03, not “{value}”.')
    if seconds < 0:
        raise ValueError('Times can’t be negative.')
    return seconds


@dataclass(frozen=True)
class VodStreams:
    vod_id: str
    title: str
    channel: str
    duration: float
    audio_url: str
    audio_has_video: bool
    video_url: str
    video_label: str
    headers: dict


def resolve(url):
    """Look up a public VOD's playlists with yt-dlp. Raises RuntimeError with a readable message."""
    import yt_dlp

    vod_id = parse_vod_url(url)
    try:
        with yt_dlp.YoutubeDL({'quiet': True, 'no_warnings': True, 'noplaylist': True}) as ydl:
            info = ydl.extract_info(f'https://www.twitch.tv/videos/{vod_id}', download=False)
    except yt_dlp.utils.DownloadError as error:
        message = str(error).split('ERROR:', 1)[-1].strip()
        raise RuntimeError(f'Twitch couldn’t provide this VOD: {message}') from error
    if info.get('is_live'):
        raise RuntimeError('This stream is still live. Import it after the VOD is published.')
    formats = [f for f in info.get('formats') or [] if str(f.get('protocol', '')).startswith('m3u8') and f.get('url')]
    audio_only = [f for f in formats if f.get('vcodec') == 'none' and f.get('acodec') not in (None, 'none')]
    videos = [f for f in formats if f.get('vcodec') not in (None, 'none')]
    if not videos:
        raise RuntimeError('Twitch didn’t list any video streams for this VOD.')
    # Scan the audio-only stream; without one, the smallest video stream still carries the audio.
    with_audio = [f for f in videos if f.get('acodec') not in (None, 'none')]
    audio = audio_only[0] if audio_only else min(with_audio or videos, key=lambda f: f.get('tbr') or 0)
    eligible = [f for f in videos if (f.get('height') or 0) <= MAX_HEIGHT] or videos
    best = max(eligible, key=lambda f: (f.get('height') or 0, f.get('fps') or 0, f.get('tbr') or 0))
    return VodStreams(
        vod_id=vod_id, title=info.get('title') or f'VOD {vod_id}', channel=info.get('uploader') or '',
        duration=float(info.get('duration') or 0), audio_url=audio['url'], audio_has_video=audio in videos,
        video_url=best['url'], video_label=best.get('format_id') or f"{best.get('height')}p",
        headers=dict(best.get('http_headers') or {}),
    )


def fetch(url, headers=None, timeout=30):
    request = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read()
    return gzip.decompress(data) if data[:2] == b'\x1f\x8b' else data


def parse_playlist(text, base_url):
    """Segments of an HLS media playlist: start, duration, url, and init-map url, in VOD seconds."""
    if '#EXT-X-STREAM-INF' in text:
        raise RuntimeError('Expected a media playlist, got a master playlist.')
    segments, start, duration, init = [], 0.0, None, None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith('#EXT-X-MAP:'):
            if uri := re.search(r'URI="([^"]+)"', line):
                init = urllib.parse.urljoin(base_url, uri[1])
        elif line.startswith('#EXTINF:'):
            duration = float(line[8:].split(',', 1)[0])
        elif line and not line.startswith('#') and duration is not None:
            segments.append({'start': start, 'duration': duration,
                             'url': urllib.parse.urljoin(base_url, line), 'init': init})
            start += duration
            duration = None
    return segments


def scan_audio(audio_url, start, length, *, check, progress, headers=None):
    """Per-second RMS loudness of [start, start + length), streamed without writing media to disk."""
    args = ['ffmpeg', '-v', 'error', '-nostdin']
    if headers:
        args += ['-headers', ''.join(f'{key}: {value}\r\n' for key, value in headers.items())]
    args += ['-ss', f'{start:.3f}', '-t', f'{length:.3f}', '-i', audio_url,
             '-vn', '-ac', '1', '-ar', str(SCAN_RATE), '-f', 'f32le', 'pipe:1']
    block = SCAN_RATE * 4
    values, reported = [], time.monotonic()
    with TemporaryFile() as err:
        process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=err, stdin=subprocess.DEVNULL)
        try:
            buffer = b''
            while chunk := process.stdout.read(65536):
                buffer += chunk
                while len(buffer) >= block:
                    samples = np.frombuffer(buffer[:block], dtype='<f4')
                    values.append(float(np.sqrt(np.mean(samples * samples))))
                    buffer = buffer[block:]
                check()
                if time.monotonic() - reported >= .5:
                    progress(min(1.0, len(values) / max(1.0, length)))
                    reported = time.monotonic()
            if len(buffer) >= 4 * SCAN_RATE // 2:
                samples = np.frombuffer(buffer[:len(buffer) // 4 * 4], dtype='<f4')
                values.append(float(np.sqrt(np.mean(samples * samples))))
            if process.wait() != 0:
                err.seek(0)
                raise RuntimeError('The VOD audio couldn’t be read: ' + err.read().decode(errors='replace')[-500:])
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    progress(1.0)
    return values


def fetch_window(video_url, start, end, folder, target, *, run, check, progress, headers=None):
    """Download the video segments covering [start, end) and remux them to target.

    Returns the VOD time of the file's first frame.
    """
    segments = parse_playlist(fetch(video_url, headers).decode(), video_url)
    chosen = [s for s in segments if s['start'] + s['duration'] > start and s['start'] < end]
    if not chosen:
        raise RuntimeError('This time range isn’t in the VOD.')
    # A new init segment starts a discontinuity. Keep the part that shares the first init.
    chosen = [s for s in chosen if s['init'] == chosen[0]['init']]
    joined = folder / 'window.mp4'
    with joined.open('wb') as out:
        parts = ([chosen[0]['init']] if chosen[0]['init'] else []) + [s['url'] for s in chosen]
        for index, url in enumerate(parts, 1):
            check()
            request = urllib.request.Request(url, headers=headers or {})
            with urllib.request.urlopen(request, timeout=60) as response:
                shutil.copyfileobj(response, out, 1024 * 1024)
            progress(index / len(parts))
    # Twitch's media timestamps run a constant amount ahead of the VOD timeline (about 62 s on a
    # tested VOD), while players and the audio scan use playlist time. The window starts on a
    # segment boundary, so its playlist start is its VOD time once the timestamps are reset to zero.
    offset = chosen[0]['start']
    run(['ffmpeg', '-v', 'error', '-y', '-i', str(joined), '-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy',
         '-avoid_negative_ts', 'make_zero', '-movflags', '+faststart', '-f', 'mp4', str(target)])
    joined.unlink(missing_ok=True)
    return offset
