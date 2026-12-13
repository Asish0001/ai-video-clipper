import fcntl
import hashlib
from dataclasses import dataclass
from datetime import date
import json
import logging
import mimetypes
import os
from pathlib import Path
import queue
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Literal
import uuid
from contextlib import asynccontextmanager

import numpy as np
from fastapi import FastAPI, UploadFile, HTTPException, Query
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, model_validator
from PIL import Image
from .context import (DEFAULT_GAME, DraftInput, SharedTweet, TYPE_LABELS, TweetTone, describe_clip, draft_post,
                      draft_tweet, grounded_hashtags, judge, summary_post, tweet_anchors, tweet_body, tweet_moment,
                      tweet_overview, tweet_words)
from .llm import LocalModel, image_part
from .branding import (BRAND_RENDER_VERSION, HOOK_ORIGIN, MAX_AVATAR_BYTES, PROFILE_ORIGIN,
                       avatar_id, decorative_counts, decorative_metadata, header_png, save_avatar, subtitle_center)
from .detection import rank, rank_by_type
from . import twitch
from .editor import (
    Bounds, Caption, EditorEdits, EditorSettings, PostText, Region, clip_captions, portrait_graph,
    portrait_subtitles, source_captions,
)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger('clipper')
ROOT = Path(os.environ.get('CLIPPER_DATA', Path(__file__).resolve().parents[1]/'data')).resolve()
DB = ROOT/'clipper.sqlite3'
TASKS = queue.Queue()
STOP = threading.Event()
JOB_LOCK = threading.RLock()
CARD_MEDIA_LOCK = threading.Lock()
POST_DRAFT_LOCK = threading.Lock()
TERMINAL = ('completed','failed','cancelled')
CLIP_PREVIEW_SECONDS = 30
POST_DRAFT_VERSION = 2
TWEET_DEADLINE_SECONDS = 90
# The first clip also waits for the model to load, which takes about 30 seconds.
AUTO_TWEET_DEADLINE_SECONDS = 75
SCENE_FRAMES = 4
SHARED_TWEET = 'shared_tweet'
MISSING_TWEET = 'Add an on-video tweet before exporting in ClipFrenzy. Write one or add context and regenerate.'
TWEET_NEEDS_CONTEXT = 'The clip overview, dialogue, and scene note don’t identify a specific action or reaction.'


class LocalProcessingTimeout(RuntimeError):
    pass


LLM = LocalModel(ROOT)


def model_ready(root=ROOT):
    return LLM.ready()


def model_call(jid=None, seconds=120):
    """Return ask(prompt, schema, ...) bound to one deadline and to the job's cancellation."""
    deadline = time.monotonic() + seconds

    def check_job():
        if jid:
            check(jid)

    def ask(prompt, schema, *, tokens=230, temperature=0, images=()):
        content = [*map(image_part, images), {'type': 'text', 'text': prompt}] if images else prompt
        try:
            data = LLM.complete(content, schema.model_json_schema(), tokens=tokens, temperature=temperature,
                                deadline=deadline, check=check_job)
        except TimeoutError as error:
            raise LocalProcessingTimeout('Local drafting timed out.') from error
        return schema.model_validate(data)

    ask.deadline = deadline
    ask.check = check_job
    return ask


def connect():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    for name in ('sources', 'cache', 'temp', 'exports'):
        (ROOT / name).mkdir(parents=True, exist_ok=True)
    with connect() as c:
        c.execute('PRAGMA journal_mode=WAL')
        for name in ['videos','clips','jobs','exports']:
            c.execute(f'CREATE TABLE IF NOT EXISTS {name} (id TEXT PRIMARY KEY, data TEXT NOT NULL)')
        for row in c.execute('SELECT data FROM videos').fetchall():
            video = json.loads(row[0])
            if video.get('local'):
                continue
            paths = {'path': f'sources/{video["id"]}'}
            if video.get('preview'):
                paths['preview'] = f'cache/{video["id"]}.mp4'
            if any(video.get(key) != value for key, value in paths.items()):
                video.update(paths)
                c.execute('UPDATE videos SET data=? WHERE id=?', (json.dumps(video), video['id']))
        # Run once so a later edit that clears a tweet is preserved on restart.
        if c.execute('PRAGMA user_version').fetchone()[0] == 0:
            backfill_clip_tweets(c)
            c.execute('PRAGMA user_version=1')
    # Only one backend holds the workspace lock, so nothing else is using temporary media.
    for item in (ROOT / 'temp').iterdir():
        shutil.rmtree(item, ignore_errors=True) if item.is_dir() else item.unlink(missing_ok=True)
    interrupted = set()
    for job in all_rows('jobs'):
        if job['state'] not in TERMINAL:
            job.update(state='failed',error='Interrupted by application restart. Submit the job again.')
            put('jobs',job)
            if job.get('kind') == 'twitch':
                interrupted.add(job['video_id'])
    if interrupted:
        # Remove VOD windows an interrupted import downloaded but never turned into clips.
        used = {clip['video_id'] for clip in all_rows('clips')}
        with connect() as c:
            for video in all_rows('videos'):
                if video.get('parent') in interrupted and video['id'] not in used:
                    (ROOT / 'sources' / video['id']).unlink(missing_ok=True)
                    c.execute('DELETE FROM videos WHERE id=?', (video['id'],))


def put(table, data):
    with connect() as c:
        c.execute(f'INSERT OR REPLACE INTO {table} VALUES (?,?)',(data['id'],json.dumps(data)))
    return data


def update_clip_record(clip):
    # Updating in place preserves result order and the current media revision.
    with connect() as db:
        db.execute('UPDATE clips SET data=? WHERE id=?', (json.dumps(clip), clip['id']))
    return clip


def get(table, ident):
    with connect() as c:
        row = c.execute(f'SELECT data FROM {table} WHERE id=?',(ident,)).fetchone()
    if not row:
        raise HTTPException(404, f'{table} item not found')
    return json.loads(row[0])


def all_rows(table):
    with connect() as c:
        return [json.loads(r[0]) for r in c.execute(f'SELECT data FROM {table} ORDER BY rowid DESC')]


def next_review_position(video_id):
    # A Twitch import's clips sit on separate VOD windows but share one queue.
    members = group_ids(video_id)
    return max((clip.get('review_position', 0) for clip in all_rows('clips')
                if clip['video_id'] in members), default=0) + 1


def file_identity(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def managed_original(video):
    return ROOT / 'sources' / video['id']


def managed_preview(video):
    return ROOT / 'cache' / f'{video["id"]}.mp4'


def source_stat(video):
    path = Path(video['path']) if video.get('local') else managed_original(video)
    try:
        info = path.stat()
    except OSError as exc:
        raise HTTPException(410, 'Original video is missing or inaccessible. Use Relink source.') from exc
    if not stat.S_ISREG(info.st_mode):
        raise HTTPException(410, 'Original video is unavailable. Use Relink source.')
    if video.get('local') and file_identity(info) != video['source_identity']:
        raise HTTPException(410, 'Original video has changed. Use Relink source.')
    return info


def source_video(ident):
    video = get('videos', ident)
    source_stat(video)
    if not video.get('local'):
        video['path'] = str(managed_original(video))
    return video


def export_file_path(record):
    saved = Path(record['path'])
    name = f'{record["id"]}.mp4'
    return ROOT / 'exports' / name if saved.name == name else saved


def cancelled(jid):
    return STOP.is_set() or get('jobs',jid).get('cancel_requested',False)


def check(jid):
    if cancelled(jid):
        raise InterruptedError('Cancelled')


def stage(jid, state, progress=None, *, step=None):
    with JOB_LOCK:
        j = get('jobs',jid)
        j.update(state=state, progress=progress, step=step, updated=time.time())
        put('jobs',j)


def run(args, jid=None, cwd=None, timeout=None):
    deadline = time.monotonic() + timeout if timeout else None
    # stderr goes to disk to avoid pipe deadlocks on long FFmpeg operations.
    with __import__('tempfile').TemporaryFile() as err:
        p = subprocess.Popen(args,stdout=subprocess.PIPE,stderr=err,cwd=cwd)
        try:
            while True:
                remaining = deadline - time.monotonic() if deadline else .2
                if remaining <= 0:
                    p.kill()
                    p.wait()
                    raise LocalProcessingTimeout("Local processing timed out. Try again.")
                try:
                    out,_ = p.communicate(timeout=min(.2, remaining))
                    break
                except subprocess.TimeoutExpired:
                    if jid:
                        check(jid)
            if p.returncode:
                err.seek(0)
                raise RuntimeError(err.read().decode(errors='replace')[-2000:])
            return out
        finally:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(3)
                except subprocess.TimeoutExpired:
                    p.kill(); p.wait()


def probe(path,jid=None):
    try:
        info = json.loads(run(['ffprobe','-v','error','-show_format','-show_streams','-of','json',str(path)],jid))
        v = next(s for s in info['streams'] if s['codec_type']=='video')
        duration = float(info['format'].get('duration') or v.get('duration',0))
        if duration <= 0 or v['width'] <= 0 or v['height'] <= 0:
            raise ValueError('No finite video duration or dimensions')
        rate = v.get('avg_frame_rate','0/1').split('/')
        rotation = float(v.get('tags',{}).get('rotate',0))
        for side in v.get('side_data_list',[]):
            rotation = float(side.get('rotation',rotation))
        width,height=v['width'],v['height']
        display_aspect_ratio = width / height
        ratio = (v.get('display_aspect_ratio') or '').split(':')
        if len(ratio) == 2 and all(part.isdecimal() and int(part) > 0 for part in ratio):
            display_aspect_ratio = int(ratio[0]) / int(ratio[1])
        if round(rotation)%180 == 90:
            width,height=height,width
            display_aspect_ratio = 1 / display_aspect_ratio
        return dict(duration=duration,width=width,height=height,display_aspect_ratio=display_aspect_ratio,
                    fps=float(rate[0])/float(rate[1]) if float(rate[1]) else None,audio=any(s['codec_type']=='audio' for s in info['streams']))
    except FileNotFoundError:
        raise RuntimeError('FFmpeg/ffprobe missing. Install with: brew install ffmpeg')
    except (ValueError,KeyError,StopIteration) as e:
        raise RuntimeError(f'Invalid or unsupported video: {e}')


class Settings(BaseModel):
    clip_type: Literal['best', 'funny', 'gameplay'] = 'best'
    tweet_tone: TweetTone = 'witty'
    game: str = Field(default=DEFAULT_GAME, max_length=40)
    count: int = Field(default=5,ge=1,le=30)
    min_length: float = Field(default=15,ge=1,le=300)
    max_length: float = Field(default=45,ge=1,le=300)
    before: float = Field(default=10,ge=0,le=300)
    after: float = Field(default=20,ge=0,le=300)
    sensitivity: float = Field(default=.6,ge=0,le=1)
    audio_weight: float = Field(default=.6,ge=0,le=1)
    chat_weight: float = Field(default=.4,ge=0,le=1)
    region: Region | None = None
    @model_validator(mode='after')
    def valid(self):
        if self.min_length > self.max_length:
            raise ValueError('Minimum length must not exceed maximum')
        return self


class TwitchImport(Settings):
    url: str = Field(min_length=1, max_length=300)
    range_start: str | float | None = None
    range_end: str | float | None = None

    @model_validator(mode='after')
    def valid_vod(self):
        twitch.parse_vod_url(self.url)
        self.range_start = twitch.parse_time(self.range_start)
        self.range_end = twitch.parse_time(self.range_end)
        if self.range_start is not None and self.range_end is not None and self.range_end <= self.range_start:
            raise ValueError('The end time must come after the start time.')
        return self


class PreviewBounds(Bounds):
    full_selection: bool = False
    failed_preview_id: str | None = None


class LocalVideo(BaseModel):
    path: str = Field(min_length=1)


class Captions(BaseModel):
    captions: list[Caption] = Field(max_length=5000)


class ClipDescription(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=140, pattern=r'\S')
    overview: str | None = Field(default=None, max_length=450)


class ClipDetails(ClipDescription):
    hook: str | None = Field(default=None, max_length=140)
    only_if_hook_missing: bool = False


class ClipEditorSave(EditorEdits):
    review_status: Literal['kept', 'skipped'] | None = None


class ClipReview(BaseModel):
    decision: Literal['kept', 'skipped']
    edit: EditorEdits | None = None
    details: ClipDescription | None = None
    hook: str | None = Field(default=None, max_length=140)


class DraftRequest(BaseModel):
    retry: bool = False
    note: str | None = Field(default=None, max_length=500)


class TweetDraftRequest(EditorEdits):
    tone: TweetTone | None = None


class ExportOptions(BaseModel):
    edit: EditorEdits | None = None
    burn: bool = False
    vertical: bool = False
    font_size: int = Field(default=24,ge=12,le=60)
    color: str = Field(default='#ffffff',pattern=r'^#[0-9a-fA-F]{6}$')
    background: bool = False
    position: str = Field(default='bottom',pattern='^(bottom|middle|top)$')


def bounds(video,b):
    if not 0 <= b.start < b.end <= video['duration']+.001:
        raise HTTPException(422,'Choose 0 ≤ start < end ≤ video duration')


def submit(kind, **payload):
    j = dict(id=uuid.uuid4().hex,kind=kind,state='queued',progress=None,error=None,cancel_requested=False,created=time.time(),**payload)
    put('jobs',j); TASKS.put(j['id'])
    return j


def srt(captions):
    def stamp(t):
        ms = round(t*1000); h,ms=divmod(ms,3600000); m,ms=divmod(ms,60000); s,ms=divmod(ms,1000)
        return f'{h:02}:{m:02}:{s:02},{ms:03}'
    return '\n\n'.join(f'{i+1}\n{stamp(c["start"])} --> {stamp(c["end"])}\n{c["text"]}' for i,c in enumerate(captions))+'\n'


def audio_signal(v,jid):
    target = ROOT/'temp'/f'{jid}.pcm'
    try:
        run(['ffmpeg','-v','error','-y','-i',v['path'],'-vn','-ac','1','-ar','8000','-f','f32le',str(target)],jid)
        values=[]
        with target.open('rb') as f:
            while block := f.read(8000*4):
                check(jid)
                a=np.frombuffer(block,dtype='<f4')
                values.append(float(np.sqrt(np.mean(a*a))))
        return values
    finally:
        target.unlink(missing_ok=True)


def chat_signal(v,region,jid):
    import cv2
    w,h=v['width'],v['height']
    x,y=int(region['x']*w),int(region['y']*h)
    cw,ch=max(2,int(region['width']*w)),max(2,int(region['height']*h))
    target=ROOT/'temp'/f'{jid}.gray'
    try:
        run(['ffmpeg','-v','error','-y','-i',v['path'],'-vf',f'fps=1,crop={cw}:{ch}:{x}:{y},scale=160:90,format=gray','-f','rawvideo',str(target)],jid)
        values=[]; prev=None
        with target.open('rb') as f:
            while block := f.read(160*90):
                check(jid)
                if len(block)!=160*90: break
                frame=np.frombuffer(block,dtype=np.uint8).reshape(90,160)
                frame=cv2.GaussianBlur(frame,(3,3),0)
                values.append(0 if prev is None else float(cv2.absdiff(frame,prev).mean()/255))
                prev=frame
        return values
    finally:
        target.unlink(missing_ok=True)


def cached_signal(v, kind, region, jid):
    key=hashlib.sha256(json.dumps([1,v['id'],kind,region] + ([v['media_revision']] if v.get('media_revision') else []),sort_keys=True).encode()).hexdigest()
    path=ROOT/'cache'/f'{key}.json'
    if path.exists():
        check(jid)
        return json.loads(path.read_text())
    values=audio_signal(v,jid) if kind=='audio' else chat_signal(v,region,jid)
    check(jid)
    path.write_text(json.dumps(values))
    return values


def extract_audio(video, window, target, jid):
    run(['ffmpeg', '-v', 'error', '-y', '-ss', str(window['start']), '-i', video['path'],
         '-t', str(window['end'] - window['start']), '-vn', '-ar', '16000', '-ac', '1',
         str(target)], jid)


def transcribe_candidates(video, candidates, jid):
    if not video['audio'] or not candidates:
        return {}
    results, pending = {}, {}
    for index, candidate in enumerate(candidates):
        key = hashlib.sha256(json.dumps(
            ['transcript-v1', video['id'], candidate['start'], candidate['end'],
             os.environ.get('WHISPER_MODEL', 'base.en')] +
            ([video['media_revision']] if video.get('media_revision') else [])
        ).encode()).hexdigest()
        cached = ROOT / 'cache' / f'{key}.json'
        if cached.is_file():
            results[index] = json.loads(cached.read_text())
        else:
            pending[index] = cached
    if not pending:
        return results
    with TemporaryDirectory(dir=ROOT / 'temp') as folder:
        folder = Path(folder)
        files = []
        for index in pending:
            wav = folder / f'{index}.wav'
            extract_audio(video, candidates[index], wav, jid)
            files.append(str(wav))
        manifest, output = folder / 'batch.json', folder / 'results.json'
        manifest.write_text(json.dumps(files))
        run([sys.executable, str(Path(__file__).with_name('transcribe.py')),
             str(manifest), str(output), '--batch'], jid)
        for (index, path), cues in zip(pending.items(), json.loads(output.read_text()), strict=True):
            path.write_text(json.dumps(cues))
            results[index] = cues
    return results


def read_screen_text(video, candidate, jid):
    event = candidate.get('event')
    if event is None or not candidate['start'] <= event < candidate['end']:
        event = (candidate['start'] + candidate['end']) / 2
    at = min(candidate['end'] - .15, event + .75)
    with NamedTemporaryFile(suffix='.png', dir=ROOT / 'temp') as frame:
        run(['ffmpeg', '-v', 'error', '-y', '-ss', str(max(candidate['start'], at)), '-i', video['path'],
             '-map', '0:v:0', '-frames:v', '1', '-vf', 'scale=720:-2', frame.name], jid, timeout=15)
        raw = run(['tesseract', frame.name, 'stdout', '--psm', '11'], jid, timeout=8)
    lines = [' '.join(line.split()) for line in raw.decode(errors='replace').splitlines()]
    return ' / '.join(line for line in lines if sum(c.isalnum() for c in line) >= 5)[:600]


def read_visual_context(video, candidate, region, detector, read_text, jid):
    import cv2

    width, height = 224, 126
    raw = run(['ffmpeg', '-v', 'error', '-ss', str(candidate['start']), '-i', video['path'],
               '-t', str(candidate['end'] - candidate['start']), '-an', '-sn',
               '-vf', f'fps=2,scale={width}:{height},format=gray', '-f', 'rawvideo', 'pipe:1'], jid)
    if not raw:
        return {}
    frames = np.frombuffer(raw, np.uint8).reshape(-1, height, width).copy()
    if region:
        x, box_width = (int(region[key] * width) for key in ('x', 'width'))
        y, box_height = (int(region[key] * height) for key in ('y', 'height'))
        frames[:, y:y + box_height, x:x + box_width] = 0
    changes = [float(cv2.absdiff(a, b).mean()) for a, b in zip(frames, frames[1:])]
    samples = frames[::4]
    faces = sum(len(detector.detectMultiScale(frame, scaleFactor=1.15, minNeighbors=4,
                                             minSize=(18, 18))) > 0 for frame in samples)
    visual = {'active_motion': round(sum(d > 8 for d in changes) / max(1, len(changes)), 2),
              'scene_changes': sum(d > 27 for d in changes),
              'face_frames': round(faces / len(samples), 2)}
    if read_text:
        try:
            visual['screen_text'] = read_screen_text(video, candidate, jid)
        except (RuntimeError, OSError):
            pass
    return visual


def rank_candidates(video, settings, audio, chat, jid):
    import cv2

    pool = min(60, max(settings['count'] + 4, settings['count'] * 2))
    candidates = rank(audio, chat, video['duration'], dict(settings, count=pool))
    if not candidates:
        return [], None
    stage(jid, 'reading candidate transcripts and frames')
    warning = None
    try:
        tracks = transcribe_candidates(video, candidates, jid)
    except (RuntimeError, OSError, ValueError) as error:
        log.warning('Candidate transcription unavailable: %s', error)
        tracks = {}
        warning = 'Local Whisper was unavailable. Ranking used the available visual and peak cues.'
    detector = cv2.CascadeClassifier(cv2.data.haarcascades + 'haarcascade_frontalface_default.xml')
    read_text = shutil.which('tesseract') is not None
    for index, candidate in enumerate(candidates):
        check(jid)
        candidate['transcript'] = tracks.get(index, [])
        candidate['has_transcript'] = index in tracks
        try:
            candidate['visual'] = read_visual_context(video, candidate, settings['region'], detector, read_text, jid)
        except (RuntimeError, cv2.error, ValueError):
            candidate['visual'] = {}
    stage(jid, 'ranking ' + settings['clip_type'] + ' clips')
    scores, judge_warning = judge_scores(candidates, settings['clip_type'], jid)
    return rank_by_type(candidates, settings['clip_type'], scores)[:settings['count']], judge_warning or warning


def judge_scores(candidates, clip_type, jid):
    scores = {}
    if not model_ready(ROOT):
        return scores, None
    for start in range(0, len(candidates), 4):
        batch = candidates[start:start + 4]
        try:
            batch_scores = judge(model_call(jid, 90), batch, clip_type)
            scores.update({start + i: score for i, score in batch_scores.items() if 0 <= i < len(batch)})
        except (RuntimeError, OSError, ValueError) as error:
            log.warning('Local clip judge unavailable: %s', error)
            return scores, 'Some clips used transcript and visual cues without the local language model.'
    return scores, None


def encode_preview(source, target, jid, segment=None):
    args = ['ffmpeg', '-v', 'error', '-y']
    size = '1280:720'
    if segment:
        args += ['-ss', str(segment['start'])]
        size = "'min(1280,iw)':'min(720,ih)'"
    args += ['-i', source]
    if segment:
        args += ['-t', str(segment['end'] - segment['start'])]
    args += ['-map', '0:v:0', '-map', '0:a:0?', '-vf',
             f'scale={size}:force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2',
             '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-preset', 'ultrafast', '-crf', '25', '-c:a', 'aac',
             '-movflags', '+faststart', str(target)]
    run(args, jid)


def clip_preview_path(jid):
    return ROOT / 'cache' / f'clip-preview-{jid}.mp4'


def draft_evidence(captions, note):
    transcript = ' '.join(c['text'].strip() for c in captions if c['text'].strip())
    return DraftInput(transcript=transcript, note=note)


def suggested_post(captions, note='', jid=None, visual=None, details=None, game=DEFAULT_GAME):
    details = details or {}
    transcript = ' '.join(c['text'].strip() for c in captions if c['text'].strip())
    clues = ' '.join([transcript, note, (visual or {}).get('screen_text', '')])
    saved_fallback = summary_post(details.get('title', ''), details.get('overview', ''), clues)
    # Older clips with a specific saved summary can be filled as soon as their card is opened.
    if jid is None and not note and saved_fallback:
        return {'status': 'ready', 'version': POST_DRAFT_VERSION, 'post': saved_fallback}
    if not (clues.strip() or details.get('overview') or details.get('title')):
        return {'status': 'needs_note', 'version': POST_DRAFT_VERSION}

    result = None
    failed = not model_ready(ROOT)
    if not failed:
        try:
            evidence = draft_evidence(captions, note)
            with POST_DRAFT_LOCK:
                if jid:
                    check(jid)
                result = draft_post(model_call(jid, 45 if saved_fallback else 120), evidence, for_card=True,
                                    visual=visual, details=details, game=game)
        except InterruptedError:
            raise
        except (RuntimeError, OSError, ValueError) as error:
            failed = True
            log.warning('Suggested post draft failed: %s', error)
    result = result or {}
    generated_details = {key: result[key] for key in ('title', 'overview') if result.get(key)}
    description, hashtags = result.get('description', ''), result.get('hashtags', '')
    if description and not hashtags:
        hashtags = ' '.join(grounded_hashtags(f'{clues} {description} ' + ' '.join(generated_details.values()))[:4])
    post = {'description': description, 'hashtags': hashtags} if description and hashtags else None
    post = post or summary_post(generated_details.get('title', ''), generated_details.get('overview', ''), clues)
    post = post or saved_fallback
    status = 'ready' if post else 'failed' if failed or description else 'needs_note'
    return {'status': status, 'version': POST_DRAFT_VERSION, **generated_details,
            **({'post': post} if post else {})}


def generated_clip_label(clip):
    # Clips from a Twitch VOD window are labelled with their time in the VOD.
    seconds = int(clip['start'] + clip.get('source_offset', 0))
    label = TYPE_LABELS.get(clip.get('clip_type'), 'Suggested clip')
    return f'{label} at {clock(seconds) if seconds >= 3600 else f"{seconds // 60}:{seconds % 60:02}"}'


def fallback_clip_details(record, visual):
    # Use a short piece of available evidence when local text generation is unavailable.
    cues = [' '.join(c['text'].split()) for c in record['captions'] if c['text'].strip()]
    cue = next((text for text in cues if len(text.split()) >= 4), cues[0] if cues else '')
    screen = visual.get('screen_text', '').split(' / ')[0].strip()
    evidence = cue or screen
    if evidence:
        words = evidence.split()
        excerpt = ' '.join(words[:25]).rstrip('.!?')[:175]
        overview = f'The clip includes {"the line" if cue else "the on-screen text"} “{excerpt}”.'
    else:
        signals = ' and '.join(reason.rstrip('.').lower() for reason in record['reasons'][:2])
        overview = f'The clip centers on a peak where {signals}.'
    return {'title': generated_clip_label(record), 'overview': overview}


def clip_post_metadata(clip):
    created = clip.get('created')
    # Older clips inherit a stable cutoff from their generation job or source.
    for table, ident in (('jobs', clip.get('job_id')), ('videos', clip.get('video_id'))):
        if created or not ident:
            continue
        try:
            created = get(table, ident).get('created')
        except HTTPException as error:
            if error.status_code != 404:
                raise
    today = date.today()
    cutoff = min(today, date.fromtimestamp(created)) if created else today
    return decorative_metadata(clip['id'], cutoff)


def clipfrenzy_text(editor, clip):
    return {'avatar_id': avatar_id(ROOT), 'hook': editor.get('hook', '').strip(),
            'engagement': decorative_counts(clip['id']),
            'post_metadata': clip_post_metadata(clip),
            'quote': editor.get('quote', '') if editor.get('show_quote') else '',
            'profile_position': editor.get('profile_position', PROFILE_ORIGIN),
            'hook_position': editor.get('hook_position', HOOK_ORIGIN)}


def tweet_transcript(captions):
    return '\n'.join(cue['text'].strip() for cue in captions if cue['text'].strip())


def tweet_descriptions(clip):
    # Titles and overviews a generated tweet must not restate.
    draft = clip.get('suggested_post') or {}
    return tuple(dict.fromkeys(text for text in (
        clip.get('gallery_title'), clip.get('title'), clip.get('overview'), draft.get('title'), draft.get('overview'),
    ) if text))


def saved_overview(clip):
    cached = clip.get('suggested_post') or {}
    return clip.get('overview', cached.get('overview')) or ''


@dataclass(frozen=True)
class ClipTweetDraft:
    post: SharedTweet | None = None
    issue: str = ''
    cue: str = ''

    @property
    def text(self):
        return self.post.text if self.post else ''

    def suggested_post(self, previous_post=None):
        draft = {'kind': SHARED_TWEET, 'version': POST_DRAFT_VERSION}
        if self.post:
            return {**draft, 'status': 'ready', 'post': self.post.model_dump()}
        draft.update(status='needs_note', tweet_issue=self.issue)
        if self.cue:
            draft['tweet_cue'] = self.cue
        if previous_post:
            draft['post'] = previous_post
        return draft


def clip_game(clip):
    return clip.get('game') or DEFAULT_GAME


def clip_frames(video, start, end, jid=None, count=SCENE_FRAMES):
    """JPEG frames spread evenly across a selection, in time order."""
    frames = []
    length = max(.1, end - start)
    for index in range(count):
        at = start + length * (index + .5) / count
        frame = run(['ffmpeg', '-v', 'error', '-ss', f'{at:.3f}', '-i', video['path'], '-map', '0:v:0',
                     '-frames:v', '1', '-vf', 'scale=512:-2', '-q:v', '4', '-f', 'image2pipe', '-c:v', 'mjpeg',
                     'pipe:1'], jid, timeout=20)
        if frame:
            frames.append(frame)
    return frames


def describe_selection(video, start, end, transcript, visual, game, ask, jid=None):
    """Title and overview for a selection, from its frames when the model can see them. Cached on disk."""
    sees = LLM.sees_images()
    key = hashlib.sha256(json.dumps(
        ['scene-v1', video['id'], round(start, 2), round(end, 2), video.get('media_revision'), game, sees, transcript]
    ).encode()).hexdigest()
    cached = ROOT / 'cache' / f'{key}.json'
    if cached.is_file():
        return json.loads(cached.read_text())
    frames = clip_frames(video, start, end, jid) if sees else []
    details = describe_clip(ask, transcript, visual, game=game, frames=frames)
    cached.write_text(json.dumps(details))
    return details


def wait_for_drafting(ask):
    # One draft at a time keeps the shared model responsive and the deadline honest.
    while not POST_DRAFT_LOCK.acquire(timeout=max(0, min(.2, ask.deadline - time.monotonic()))):
        ask.check()
        if time.monotonic() >= ask.deadline:
            raise LocalProcessingTimeout('Local tweet drafting timed out.')


def draft_clip_tweet(clip, transcript, visual=None, *, note=None, previous='', recent=(), tone=None, jid=None,
                     automatic=False, bounds=None):
    """Draft the ClipFrenzy tweet for a clip or for pending trim bounds."""
    if note is None:
        note = (clip.get('editor') or {}).get('note', '')
    if not model_ready(ROOT):
        return ClipTweetDraft(issue='The local model isn’t installed, so write the tweet yourself. '
                                    'See “Local drafting model” in the README to install it.')
    ask = model_call(jid, AUTO_TWEET_DEADLINE_SECONDS if automatic else TWEET_DEADLINE_SECONDS)
    issue = 'None of the drafts matched the clip. Add a scene note and try again.'
    try:
        wait_for_drafting(ask)
        try:
            ask.check()
            # A saved overview describes the saved selection only.
            scene = tweet_overview(saved_overview(clip)) if bounds is None else ''
            descriptions = tweet_descriptions(clip)
            if not scene and LLM.sees_images():
                start, end = bounds or (clip['start'], clip['end'])
                try:
                    details = describe_selection(source_video(clip['video_id']), start, end, transcript,
                                                 visual or {}, clip_game(clip), ask, jid)
                    scene = details['overview']
                    descriptions = (*descriptions, details['title'])
                except HTTPException:
                    scene = ''
            if not (scene or note.strip() or tweet_anchors(transcript)):
                return ClipTweetDraft(issue=TWEET_NEEDS_CONTEXT)
            post = draft_tweet(ask, transcript=transcript, scene=scene, note=note, previous=tweet_body(previous),
                               recent=[tweet_body(line) for line in recent], game=clip_game(clip),
                               tone=tone or 'witty', descriptions=descriptions)
        finally:
            POST_DRAFT_LOCK.release()
        if post:
            return ClipTweetDraft(post=post)
    except InterruptedError:
        raise
    except LocalProcessingTimeout as error:
        issue = 'The local model ran out of time. Try Regenerate.'
        log.warning('On-video tweet draft failed: %s', error)
    except (RuntimeError, OSError, ValueError) as error:
        issue = 'The local model couldn’t return a usable draft. Try Regenerate.'
        log.warning('On-video tweet draft failed: %s', error)
    _, cue = tweet_moment(tweet_overview(saved_overview(clip)), note, transcript, cue_only=True)
    return ClipTweetDraft(issue=issue, cue=cue)


def is_shared_draft(clip):
    return (clip.get('suggested_post') or {}).get('kind') == SHARED_TWEET


def invalidate_legacy_post(clip):
    if not is_shared_draft(clip):
        clip.pop('suggested_post', None)


def branded_editor(hook, captions, tone='witty'):
    quotes = [cue['text'] for cue in captions if 15 <= len(cue['text']) <= 180]
    quote = max(quotes, key=lambda text: (text.endswith(('.', '!', '?')), -abs(len(text) - 76)), default='')
    return EditorSettings(layout='clipfrenzy', hook=hook, quote=quote, tweet_tone=tone).model_dump()


def backfill_clip_tweets(db):
    for row in db.execute('SELECT data FROM clips').fetchall():
        clip = json.loads(row[0])
        editor = clip.get('editor') or {}
        # Generated clips from before the editor existed open in ClipFrenzy with an empty tweet.
        if editor or not clip.get('job_id'):
            continue
        captions = clip_captions(source_captions(clip), clip['start'], clip['end'])
        clip['editor'] = branded_editor('', captions)
        clip['revision'] += 1
        db.execute('UPDATE clips SET data=? WHERE id=?', (json.dumps(clip), clip['id']))


def render_card_media(clip, video, asset, jid=None):
    editor = {'layout': 'full', 'subtitles': True, 'subtitle_style': 'clean', **(clip.get('editor') or {})}
    layout = {key: editor.get(key) for key in ('layout', 'facecam', 'main')}
    if layout['layout'] == 'split' and not (layout['facecam'] and layout['main']):
        layout['layout'] = 'full'
    is_poster = asset == 'poster.jpg'
    captions = clip['captions'] if editor['subtitles'] and not is_poster else []
    brand = clipfrenzy_text(editor, clip) if layout['layout'] == 'clipfrenzy' else None
    center_y = subtitle_center(video) if brand and captions else None
    signature = [1, clip['id'], clip['start'], clip['end'], layout, captions, editor['subtitle_style']]
    if center_y is not None:
        signature.append(center_y)
    if video.get('media_revision'):
        signature.append(video['media_revision'])
    if brand:
        signature.extend([BRAND_RENDER_VERSION, brand])
    key = hashlib.sha256(json.dumps(signature, sort_keys=True).encode()).hexdigest()
    path = ROOT / 'cache' / f'card-{key}-{asset}'
    with CARD_MEDIA_LOCK:
        if jid:
            check(jid)
        if path.is_file():
            return path
        with TemporaryDirectory(dir=ROOT / 'temp') as folder:
            folder = Path(folder)
            target = folder / asset
            graph = portrait_graph(layout, 360, 640)
            output = '[vout]'
            args = ['ffmpeg', '-v', 'error', '-y', '-ss', str(clip['start']), '-i', video['path']]
            if brand:
                (folder / 'header.png').write_bytes(header_png(ROOT, brand, 360))
                args += ['-i', 'header.png']
            if is_poster:
                args += ['-frames:v', '1', '-an', '-c:v', 'mjpeg', '-f', 'image2']
            else:
                ass = portrait_subtitles(captions, editor['subtitle_style'], center_y=center_y)
                if ass:
                    (folder / 'card.ass').write_text(ass, encoding='utf-8')
                    graph += ';[vout]ass=filename=card.ass[captioned]'
                    output = '[captioned]'
                args += ['-t', str(clip['end'] - clip['start']), '-map', '0:a:0?',
                         '-r', '24', '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
                         '-preset', 'ultrafast', '-crf', '27', '-c:a', 'aac', '-movflags', '+faststart']
            run(args + ['-filter_complex', graph, '-map', output, str(target)], jid, cwd=folder, timeout=90)
            if not target.is_file() or not target.stat().st_size:
                raise RuntimeError('No preview frames could be decoded.')
            target.replace(path)
    return path


def group_ids(video_id):
    """A recording and the VOD windows imported under it share one review queue."""
    videos = all_rows('videos')
    parent = next((video.get('parent') for video in videos if video['id'] == video_id), None) or video_id
    return {parent, *(video['id'] for video in videos if video.get('parent') == parent)}


def build_clip_record(j, v, s, candidate, records, can_draft, step):
    """Turn one ranked candidate on video v into a ClipFrenzy clip with captions, details, and a tweet."""
    jid = j['id']
    segments = candidate.pop('transcript')
    has_transcript = candidate.pop('has_transcript')
    visual = candidate.pop('visual')
    captions = clip_captions(segments, 0, candidate['end'] - candidate['start'])
    record = dict(id=uuid.uuid4().hex, video_id=v['id'], job_id=jid, created=j['created'],
                  clip_type=s['clip_type'], game=s.get('game') or DEFAULT_GAME, captions=captions,
                  revision=0, **candidate)
    if has_transcript:
        offset = candidate['start']
        record.update(transcribed=True, source_captions=[
            dict(c, start=c['start'] + offset, end=c['end'] + offset) for c in captions
        ])
    record.update(fallback_clip_details(record, visual))
    transcript = tweet_transcript(captions)
    record['visual_context'] = visual
    record['gallery_title'] = record['title']
    details = {}
    if can_draft:
        stage(jid, 'describing and writing clip tweets', step=step)
        if LLM.sees_images() or len(tweet_anchors(transcript)) >= 2 or visual.get('screen_text'):
            ask = model_call(jid, AUTO_TWEET_DEADLINE_SECONDS)
            try:
                wait_for_drafting(ask)
                try:
                    details = describe_selection(v, record['start'], record['end'], transcript, visual,
                                                 record['game'], ask, jid)
                finally:
                    POST_DRAFT_LOCK.release()
            except InterruptedError:
                raise
            except (RuntimeError, OSError, ValueError) as error:
                log.warning('Clip description draft failed: %s', error)
    record.update({key: details[key] for key in ('title', 'overview') if details.get(key)})
    title = ' '.join(tweet_words(details.get('title', '')))
    if title and f' {title} ' not in f" {' '.join(tweet_words(transcript))} ":
        record['gallery_title'] = details['title']
    recent = [item['editor']['hook'] for item in records if item['editor']['hook']]
    tone = s.get('tweet_tone', 'witty')
    draft = draft_clip_tweet(record, transcript, visual, tone=tone, recent=recent, jid=jid, automatic=True)
    record['editor'] = branded_editor(draft.text, captions, tone)
    record['suggested_post'] = draft.suggested_post()
    return record


def save_generated_clips(jid, records, warning, video_id, **result):
    """Finish a generation job and append its clips to the end of the shared review queue."""
    with JOB_LOCK:
        check(jid)
        current = get('jobs', jid)
        current.update(state='completed', progress=1, step=None, updated=time.time(),
                       result_count=len(records), warning=warning, **result)
        for position, record in enumerate(records, next_review_position(video_id)):
            record['review_position'] = position
        with connect() as db:
            db.executemany('INSERT INTO clips VALUES (?,?)',
                           ((record['id'], json.dumps(record)) for record in reversed(records)))
            db.execute('UPDATE jobs SET data=? WHERE id=?', (json.dumps(current), jid))


TWITCH_PAD = 15


def clock(seconds):
    seconds = int(seconds)
    return f'{seconds // 3600}:{seconds // 60 % 60:02}:{seconds % 60:02}'


def import_twitch_vod(j):
    """Scan a VOD's audio, rank highlights, fetch only their video, and queue them as clips."""
    jid = j['id']
    s = {'clip_type': 'best', **j['settings']}
    stage(jid, 'resolving VOD')
    parent = get('videos', j['video_id'])
    streams = twitch.resolve(parent['url'])
    check(jid)
    start = min(parent.get('range_start') or 0, streams.duration)
    end = min(parent.get('range_end') or streams.duration, streams.duration)
    if end - start < 5:
        raise RuntimeError('Choose a time range that covers at least 5 seconds of the VOD.')
    with JOB_LOCK:
        parent = get('videos', parent['id'])
        span = '' if (start, end) == (0, streams.duration) else f' ({clock(start)}–{clock(end)})'
        parent.update(name=f'Twitch: {streams.title}' + (f' · {streams.channel}' if streams.channel else '') + span,
                      title=streams.title, channel=streams.channel, vod_duration=streams.duration,
                      scan_start=start, scan_end=end)
        put('videos', parent)

    # A rescan with different settings reuses the loudness of the same range.
    key = hashlib.sha256(json.dumps(['twitch-audio-v1', streams.vod_id, round(start, 3), round(end, 3)]).encode())
    cached = ROOT / 'cache' / f'{key.hexdigest()}.json'
    if cached.is_file():
        audio = json.loads(cached.read_text())
    else:
        reported = [-1.0]

        def scanned(fraction):
            if fraction - reported[0] >= .01 or fraction >= 1:
                reported[0] = fraction
                stage(jid, 'scanning VOD audio', round(fraction, 3))

        scanned(0)
        audio = twitch.scan_audio(streams.audio_url, start, end - start, check=lambda: check(jid),
                                  progress=scanned, headers=streams.headers)
        cached.write_text(json.dumps(audio))
    if not audio:
        raise RuntimeError('This part of the VOD has no readable audio.')

    count = s['count']
    candidates = rank(audio, None, end - start,
                      dict(s, count=min(60, max(count + 4, count * 2)), audio_weight=1, chat_weight=0))
    for candidate in candidates:
        for field in ('start', 'end', 'event'):
            candidate[field] = round(candidate[field] + start, 3)
    warning = None
    if candidates:
        stage(jid, 'reading candidate transcripts')
        # Transcribe from the audio stream: no video is downloaded for candidates that won't be kept.
        source = {'id': f'twitch-{streams.vod_id}', 'path': streams.audio_url, 'audio': True}
        try:
            tracks = transcribe_candidates(source, candidates, jid)
        except (RuntimeError, OSError, ValueError) as error:
            log.warning('Candidate transcription unavailable: %s', error)
            tracks = {}
            warning = 'Local Whisper was unavailable. Ranking used audio peaks only.'
        for index, candidate in enumerate(candidates):
            candidate.update(transcript=tracks.get(index, []), has_transcript=index in tracks, visual={})
        stage(jid, 'ranking ' + s['clip_type'] + ' clips')
        scores, judge_warning = judge_scores(candidates, s['clip_type'], jid)
        warning = warning or judge_warning
    ranked = rank_by_type(candidates, s['clip_type'], scores)[:count] if candidates else []

    import cv2
    detector = cv2.CascadeClassifier(cv2.data.haarcascades + 'haarcascade_frontalface_default.xml')
    read_text = shutil.which('tesseract') is not None
    can_draft = model_ready(ROOT)
    total = len(ranked)
    with JOB_LOCK:
        current = get('jobs', jid)
        current.update(ready=0, result_count=0, warning=warning,
                       vod={'title': streams.title, 'quality': streams.video_label, 'scan_start': start, 'scan_end': end})
        put('jobs', current)
    # Each clip is downloaded, described, and queued before the next starts, so review can begin at once.
    records = []
    for index, candidate in enumerate(ranked, 1):
        step = {'current': index, 'total': total}
        ident = uuid.uuid4().hex
        target = ROOT / 'sources' / ident
        try:
            check(jid)
            stage(jid, f'fetching {streams.video_label} video', step=step)
            with TemporaryDirectory(dir=ROOT / 'temp') as folder:
                offset = twitch.fetch_window(
                    streams.video_url, max(0, candidate['start'] - TWITCH_PAD),
                    min(streams.duration, candidate['end'] + TWITCH_PAD), Path(folder), target,
                    run=lambda args: run(args, jid), check=lambda: check(jid), progress=lambda fraction: None,
                    headers=streams.headers)
            metadata = probe(target, jid)
            # Clip times become relative to the downloaded window.
            local = dict(candidate)
            local['start'] = max(0.0, candidate['start'] - offset)
            local['end'] = min(metadata['duration'], candidate['end'] - offset)
            if local['end'] - local['start'] < 1:
                raise RuntimeError(f'Twitch returned video that doesn’t cover {clock(candidate["start"])}.')
            local['event'] = min(local['end'], max(local['start'], candidate['event'] - offset))
            local['source_offset'] = offset
            put('videos', dict(id=ident, name=f'{streams.title} {clock(candidate["start"])}.mp4', parent=parent['id'],
                               kind='twitch-window', vod_id=streams.vod_id, vod_offset=offset,
                               quality=streams.video_label, path=f'sources/{ident}', ready=True,
                               created=time.time(), **metadata))
            # Media steps need the resolved file path, as for any other source.
            window = source_video(ident)
            try:
                local['visual'] = read_visual_context(window, local, None, detector, read_text, jid)
            except (RuntimeError, cv2.error, ValueError):
                local['visual'] = {}
            record = build_clip_record(j, window, s, local, records, can_draft, step)
        except BaseException:
            # Keep clips that are already queued. Remove only this unfinished window.
            target.unlink(missing_ok=True)
            with connect() as db:
                db.execute('DELETE FROM videos WHERE id=?', (ident,))
            raise
        with JOB_LOCK:
            # Join the end of the queue as it stands now, behind any clip skipped meanwhile.
            record['review_position'] = next_review_position(parent['id'])
            records.append(record)
            current = get('jobs', jid)
            current.update(ready=len(records), result_count=len(records), updated=time.time())
            with connect() as db:
                db.execute('INSERT INTO clips VALUES (?,?)', (record['id'], json.dumps(record)))
                db.execute('UPDATE jobs SET data=? WHERE id=?', (json.dumps(current), jid))
    with JOB_LOCK:
        check(jid)
        current = get('jobs', jid)
        current.update(state='completed', progress=1, step=None, updated=time.time())
        put('jobs', current)


def process(j):
    jid=j['id']; check(jid)
    if j['kind']=='inspect':
        stage(jid,'inspecting')
        v=source_video(j['video_id']); v.update(probe(v['path'],jid))
        if v.get('local'):
            source_stat(v)
            v['ready'] = True
            put('videos', v)
            return
        # Browser-compatible proxy: source remains untouched, audio optional.
        stage(jid,'preparing preview')
        preview = managed_preview(v)
        try:
            encode_preview(v['path'], preview, jid)
            v.update(ready=True, path=f'sources/{v["id"]}', preview=f'cache/{v["id"]}.mp4')
            put('videos', v)
        except BaseException:
            preview.unlink(missing_ok=True); raise
    elif j['kind']=='preview':
        stage(jid, 'preparing clip preview')
        v = source_video(j['video_id'])
        target = clip_preview_path(jid)
        try:
            encode_preview(v['path'], target, jid, j['segment'])
            probe(target, jid)
            with JOB_LOCK:
                check(jid)
                source_stat(v)
                v = get('videos', v['id'])
                previous = v.get('clip_preview')
                v['clip_preview'] = dict(id=jid, **j['segment'])
                put('videos', v)
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        if previous:
            clip_preview_path(previous['id']).unlink(missing_ok=True)
    elif j['kind']=='analyze':
        v=source_video(j['video_id']); s={'clip_type': 'best', **j['settings']}; audio=chat=None
        if v['audio'] and s['audio_weight']>0:
            stage(jid,'analyzing audio'); audio=cached_signal(v, 'audio', None, jid)
        if s['region'] and s['chat_weight']>0:
            stage(jid,'analyzing chat'); chat=cached_signal(v, 'chat', s['region'], jid)
        ranked, warning = rank_candidates(v, s, audio, chat, jid)
        can_draft = model_ready(ROOT)
        records = []
        for index, candidate in enumerate(ranked, 1):
            check(jid)
            records.append(build_clip_record(j, v, s, candidate, records, can_draft,
                                             step={'current': index, 'total': len(ranked)}))
        save_generated_clips(jid, records, warning, v['id'])
    elif j['kind'] == 'twitch':
        import_twitch_vod(j)
    elif j['kind']=='transcribe':
        stage(jid,'transcribing'); clip=j['clip']; v=source_video(clip['video_id'])
        if not v['audio']: raise RuntimeError('This video has no audio track. You can still edit captions manually.')
        wav=ROOT/'temp'/f'{jid}.wav'
        transcript=ROOT/'temp'/f'{jid}.json'
        try:
            extract_audio(v, clip, wav, jid)
            run([sys.executable,str(Path(__file__).with_name('transcribe.py')),str(wav),str(transcript)],jid)
            segments=json.loads(transcript.read_text())
            captions=[]; length=clip['end']-clip['start']
            for seg in segments:
                check(jid)
                start=max(0,seg['start']); end=min(length,seg['end'])
                if start < end:
                    captions.append(dict(start=start,end=end,text=seg['text']))
            with JOB_LOCK:
                check(jid)
                current=get('clips',clip['id'])
                if source_captions(current) != source_captions(clip):
                    raise RuntimeError('Captions were edited during transcription. Saved edits were kept.')
                absolute = [
                    dict(c, start=c['start'] + clip['start'], end=c['end'] + clip['start'])
                    for c in captions
                ]
                invalidate_legacy_post(current)
                current.update(source_captions=absolute, transcribed=True,
                               captions=clip_captions(absolute, current['start'], current['end']),
                               revision=current['revision'] + 1)
                update_clip_record(current)
        finally:
            wav.unlink(missing_ok=True)
            transcript.unlink(missing_ok=True)
    elif j['kind']=='export':
        stage(jid,'exporting'); clip=j['clip']; options=j['options']; v=source_video(clip['video_id'])
        target = ROOT / 'exports' / f'{jid}.mp4'
        editor = options.get('editor')
        sub = ROOT / 'temp' / f'{jid}{".ass" if editor else ".srt"}'
        header = ROOT / 'temp' / f'{jid}-header.png'
        brand = editor.get('brand') if editor else None
        try:
            args = ['ffmpeg', '-v', 'error', '-y', '-ss', str(clip['start']), '-i', v['path']]
            if brand:
                header.write_bytes(header_png(ROOT, brand))
                args += ['-i', header.name]
            args += ['-t', str(clip['end'] - clip['start']), '-map', '0:a:0?']
            subtitle_filter = None
            if editor:
                vf = [portrait_graph(editor)]
            elif options.get('vertical', False):
                vf = [
                    '[0:v]split=2[bg][fg];'
                    '[bg]scale=1080:1920:force_original_aspect_ratio=increase,'
                    'crop=1080:1920,boxblur=30:10[blur];'
                    '[fg]scale=1080:1920:force_original_aspect_ratio=decrease[front];'
                    '[blur][front]overlay=(W-w)/2:(H-h)/2[vout]'
                ]
            else:
                vf = ['scale=trunc(iw/2)*2:trunc(ih/2)*2']
            if options['burn'] and not editor:
                if not clip['captions']: raise RuntimeError('Add or generate captions before exporting with subtitles.')
                # Strip subtitle control syntax; text remains literal in generated SRT.
                safe=[dict(c,text=re.sub(r'[{}<>\\]','',c['text'])) for c in clip['captions']]
                sub.write_text(srt(safe))
                color=options['color'].lstrip('#'); color=color[4:6]+color[2:4]+color[0:2]
                align={'bottom':2,'middle':5,'top':8}[options['position']]
                style=f'FontSize={options["font_size"]},PrimaryColour=&H00{color},Outline=2,BorderStyle={3 if options["background"] else 1},Alignment={align},MarginV=24'
                subtitle_filter = f"subtitles=filename='{sub.name}':force_style='{style}'"
                if not options.get('vertical', False):
                    vf.append(subtitle_filter)
            if editor and options['burn']:
                ass = portrait_subtitles(clip['captions'], editor['subtitle_style'], center_y=editor.get('subtitle_center'))
                if ass:
                    sub.write_text(ass, encoding='utf-8')
                    subtitle_filter = f"ass=filename='{sub.name}'"
            if editor or options.get('vertical', False):
                graph = vf[0]
                output_label = '[vout]'
                if subtitle_filter:
                    graph += f';[vout]{subtitle_filter}[final]'
                    output_label = '[final]'
                args += [
                    '-filter_complex', graph,
                    '-map', output_label
                ]
            else:
                args += ['-map', '0:v:0', '-vf', ','.join(vf)]

            if editor:
                args += ['-pix_fmt', 'yuv420p']
            args += ['-c:v','libx264',
                     '-preset','fast',
                     '-crf','20',
                    '-c:a','aac',
                    '-movflags','+faststart',
                    str(target)]
            run(args,jid,cwd=ROOT/'temp')
            metadata=probe(target,jid)
            check(jid)

            put('exports', dict(id=jid, clip_id=clip['id'], video_id=v['id'], path=str(target),
                                created=time.time(), metadata=metadata, options=options,
                                start=clip['start'], end=clip['end'], title=saved_clip_title(clip),
                                render_key=portrait_export_key(clip, options)))
        except BaseException:
            target.unlink(missing_ok=True); raise
        finally:
            sub.unlink(missing_ok=True)
            header.unlink(missing_ok=True)


def worker():
    while not STOP.is_set():
        try: jid=TASKS.get(timeout=.3)
        except queue.Empty: continue
        try:
            process(get('jobs', jid))
            with JOB_LOCK:
                if get('jobs', jid)['state'] not in TERMINAL:
                    check(jid)
                    stage(jid, 'completed', 1)
        except InterruptedError:
            stage(jid,'cancelled')
        except Exception as e:
            log.exception('Job %s failed',jid)
            j=get('jobs',jid)
            detail = e.detail if isinstance(e, HTTPException) else str(e)
            video_id = j.get('video_id') or j.get('clip', {}).get('video_id')
            # A VOD import has no source file, so a missing file isn't the cause of its failure.
            if video_id and j['kind'] != 'twitch' and not isinstance(e, HTTPException):
                try:
                    source_video(video_id)
                except HTTPException as source_error:
                    if source_error.status_code == 410:
                        detail = source_error.detail
            j.update(state='failed',error=detail); put('jobs',j)
        finally: TASKS.task_done()


@asynccontextmanager
async def lifespan(app):
    ROOT.mkdir(parents=True, exist_ok=True)
    # Keep the lock file in place so all processes lock the same inode.
    with (ROOT / '.clipper.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(f'A Clipper backend is already using this workspace ({ROOT}).') from error

        init_db()
        STOP.clear()
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        try:
            yield
        finally:
            STOP.set()
            thread.join()
            LLM.stop()

app=FastAPI(title='AI Video Clipper',lifespan=lifespan)

# No permissive CORS: Vite proxies same-origin API calls. Bind only to loopback.
@app.middleware('http')
async def local_only(request, call_next):
    host=request.headers.get('host','').split(':')[0]
    origin=request.headers.get('origin')
    if host not in ('127.0.0.1','localhost','testserver'):
        return Response('Local application only',status_code=403)
    if origin and origin not in ('http://localhost:5173','http://127.0.0.1:5173','http://127.0.0.1:8000','http://localhost:8000'):
        return Response('Untrusted origin',status_code=403)
    return await call_next(request)

@app.get('/api/health')
def health():
    return dict(ok=True,ffmpeg=bool(shutil.which('ffmpeg')),ffprobe=bool(shutil.which('ffprobe')))


def workspace_clip(clip):
    result = {'review_status': 'unreviewed', **clip}
    if title := saved_clip_title(clip):
        result['title'] = title
    return result


@app.get('/api/workspace')
def workspace():
    videos = []
    for video in all_rows('videos'):
        if video.get('kind') != 'twitch':
            try:
                source_stat(video)
            except HTTPException as exc:
                video['source_error'] = exc.detail
        # Imported VOD windows are browser-ready H.264 MP4s and need no preview proxy.
        video['full_preview'] = video.get('kind') == 'twitch-window' or (
            not video.get('local') and managed_preview(video).is_file())
        excerpt = video.get('clip_preview')
        if excerpt and not clip_preview_path(excerpt['id']).is_file():
            video.pop('clip_preview')
        if video.get('width') and video.get('height'):
            video['clipfrenzy_subtitle_center'] = subtitle_center(video)
        videos.append({k: v for k, v in video.items() if k not in ('path', 'preview', 'source_identity')})
    clips = [workspace_clip(clip) for clip in all_rows('clips')]
    return dict(avatar_id=avatar_id(ROOT),videos=videos,clips=clips,jobs=all_rows('jobs'),exports=[{k:v for k,v in row.items() if k!='path'} for row in all_rows('exports')])

@app.put('/api/branding/clipfrenzy/avatar')
def upload_clipfrenzy_avatar(file: UploadFile):
    data = file.file.read(MAX_AVATAR_BYTES + 1)
    if len(data) > MAX_AVATAR_BYTES:
        raise HTTPException(413, 'Choose a profile image smaller than 8 MB.')
    try:
        return {'avatar_id': save_avatar(ROOT, data)}
    except (OSError, ValueError, Image.DecompressionBombError) as error:
        raise HTTPException(422, 'Choose a readable JPEG, PNG, or WebP under 24 megapixels.') from error


@app.get('/api/branding/clipfrenzy/header')
def clipfrenzy_header(hook: str = '', quote: str = '', clip_id: str = '',
                     part: Literal['profile', 'hook', 'follow', 'engagement'] | None = None):
    clip = {'id': clip_id}
    if clip_id:
        try:
            clip = get('clips', clip_id)
        except HTTPException as error:
            if error.status_code != 404:
                raise
    brand = {'avatar_id': avatar_id(ROOT), 'hook': hook[:140], 'quote': quote[:180],
             'engagement': decorative_counts(clip_id), 'post_metadata': clip_post_metadata(clip)}
    return Response(header_png(ROOT, brand, part=part),
                    media_type='image/png', headers={'Cache-Control': 'no-store'})


@app.post('/api/videos')
def upload(file: UploadFile):
    ident=uuid.uuid4().hex; path=ROOT/'sources'/ident
    try:
        with path.open('wb') as out: shutil.copyfileobj(file.file,out,1024*1024)
    except BaseException:
        path.unlink(missing_ok=True); raise
    put('videos',dict(id=ident,name=file.filename or 'Video',path=f'sources/{ident}',ready=False,created=time.time()))
    return submit('inspect',video_id=ident)

def external_source(path_text):
    try:
        path = Path(path_text).expanduser()
        if not path.is_absolute():
            raise HTTPException(422, 'Enter the full path to a video file.')
        path = path.resolve(strict=True)
        info = path.stat()
    except (OSError, ValueError, RuntimeError) as exc:
        raise HTTPException(422, 'Video file not found or inaccessible. Check the full path and try again.') from exc
    if not stat.S_ISREG(info.st_mode):
        raise HTTPException(422, 'Choose a regular video file.')
    if path.is_relative_to(ROOT):
        raise HTTPException(422, 'Choose an original outside the Clipper workspace so workspace cleanup cannot remove it.')
    return path, info


@app.post('/api/videos/local')
def open_local_video(data: LocalVideo):
    path, info = external_source(data.path)
    ident = uuid.uuid4().hex
    put('videos', dict(id=ident, name=path.name, path=str(path), local=True,
                       source_identity=file_identity(info), ready=False, created=time.time()))
    return submit('inspect', video_id=ident)


@app.put('/api/videos/{ident}/source')
def relink_source(ident: str, data: LocalVideo):
    path, info = external_source(data.path)
    try:
        metadata = probe(path)
        if file_identity(info) != file_identity(path.stat()):
            raise HTTPException(409, 'The replacement file changed while it was being checked.')
    except (OSError, RuntimeError) as error:
        raise HTTPException(422, 'The replacement file could not be read as a video.') from error
    with JOB_LOCK:
        video = get('videos', ident)
        if any(job['state'] not in TERMINAL and
               (job.get('video_id') == ident or job.get('clip', {}).get('video_id') == ident)
               for job in all_rows('jobs')):
            raise HTTPException(409, 'Wait for this video’s current jobs to finish before relinking.')
        required_end = max((clip['end'] for clip in all_rows('clips') if clip['video_id'] == ident), default=0)
        if metadata['duration'] + .001 < required_end:
            raise HTTPException(422, 'The replacement must cover all saved clip timestamps.')
        video.update(metadata, path=str(path), local=True, ready=True, source_identity=file_identity(info),
                     media_revision=uuid.uuid4().hex)
        video.pop('preview', None)
        video.pop('clip_preview', None)
        with connect() as db:
            db.execute('UPDATE videos SET data=? WHERE id=?', (json.dumps(video), ident))
    return {'video_id': ident}


@app.get('/api/videos/{ident}/media')
def media(ident: str):
    video = source_video(ident)
    if not video.get('ready'):
        raise HTTPException(409, 'Preview is not ready.')
    preview = managed_preview(video)
    if not video.get('local') and preview.is_file():
        return FileResponse(preview, media_type='video/mp4')
    media_type, _ = mimetypes.guess_type(video['path'] if video.get('local') else video['name'])
    return FileResponse(video['path'], media_type=media_type if (media_type or '').startswith('video/') else
                        'application/octet-stream', headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})


@app.get('/api/videos/{ident}/still')
def still_frame(ident: str, time: float = 0):
    video = source_video(ident)
    if not video.get('ready'):
        raise HTTPException(409, 'Wait for inspection to complete')
    if not 0 <= time < video['duration']:
        raise HTTPException(422, 'Choose a time inside the video.')
    try:
        image = run(['ffmpeg', '-v', 'error', '-ss', str(time), '-i', video['path'],
                     '-map', '0:v:0', '-frames:v', '1', '-vf', 'scale=720:-2',
                     '-c:v', 'mjpeg', '-f', 'image2pipe', 'pipe:1'], timeout=15)
    except RuntimeError as error:
        raise HTTPException(422, 'A still frame could not be decoded at that time.') from error
    if not image:
        raise HTTPException(422, 'A still frame could not be decoded at that time.')
    return Response(image, media_type='image/jpeg', headers={'Cache-Control': 'no-store'})


@app.post('/api/post-draft')
def post_draft(data: DraftInput):
    if not model_ready(ROOT):
        return {'status': 'model_missing'}
    try:
        with POST_DRAFT_LOCK:
            result = draft_post(model_call(None, 120), data)
    except (RuntimeError, OSError, ValueError) as error:
        log.warning('Local post draft failed: %s', error)
        raise HTTPException(503, 'The local draft could not be generated. Try again.') from error
    return {'status': 'ready', 'post': result} if result else {'status': 'needs_note'}


@app.get('/api/clips/{ident}/card-media/{asset}')
def card_media(ident: str, asset: Literal['poster.jpg', 'preview.mp4']):
    clip = get('clips', ident)
    video = source_video(clip['video_id'])
    if needs_shared_backfill(clip):
        fill_shared_post(clip, DraftRequest())
        clip = get('clips', ident)
    try:
        path = render_card_media(clip, video, asset)
    except (RuntimeError, OSError) as error:
        log.warning('Card media failed: %s', error)
        raise HTTPException(422, 'The portrait preview could not be prepared.') from error
    media_type = 'image/jpeg' if asset == 'poster.jpg' else 'video/mp4'
    return FileResponse(path, media_type=media_type, headers={'Cache-Control': 'no-cache'})


@app.get('/api/clips/{ident}/tweet-preview')
def tweet_preview(ident: str, hook: str = Query(max_length=140)):
    clip = get('clips', ident)
    editor = clip.get('editor') or {}
    if editor.get('layout') != 'clipfrenzy':
        raise HTTPException(422, 'Choose ClipFrenzy to preview an on-video tweet.')
    brand = clipfrenzy_text({**editor, 'hook': hook}, clip)
    return Response(header_png(ROOT, brand, 360), media_type='image/png',
                    headers={'Cache-Control': 'no-store'})


def shared_post_response(clip):
    manual_post = (clip.get('editor') or {}).get('post')
    if manual_post is not None:
        return {'status': 'ready', 'post': manual_post}
    return clip['suggested_post']


def can_fill_clip_hook(clip):
    editor = clip.get('editor') or {}
    return (editor.get('layout') == 'clipfrenzy' and not editor.get('hook', '').strip()
            and not clip.get('hook_edited'))


def fill_shared_post(clip, data):
    editor = clip.get('editor') or {}
    cached = clip.get('suggested_post') or {}
    automatic = not data.retry and data.note is None
    if is_shared_draft(clip) and automatic:
        return shared_post_response(clip)
    note = data.note.strip() if data.note is not None else editor.get('note', '')
    draft = draft_clip_tweet(clip, tweet_transcript(clip['captions']), clip.get('visual_context'),
                            note=note, tone=editor.get('tweet_tone', 'witty'))
    with JOB_LOCK:
        current = get('clips', clip['id'])
        current_editor = current.get('editor') or {}
        if automatic and is_shared_draft(current):
            return shared_post_response(current)
        if (current['revision'] != clip['revision'] or current.get('overview') != clip.get('overview')
                or current_editor.get('note', '') != editor.get('note', '')):
            raise HTTPException(409, 'The clip changed while drafting. Try again.')
        if data.note is not None:
            current_editor['note'] = note
        if draft.text and can_fill_clip_hook(current):
            current_editor['hook'] = draft.text
            current['revision'] += 1
        current['editor'] = current_editor
        overview = saved_overview(clip)
        if overview:
            current.setdefault('overview', overview)
        current['suggested_post'] = draft.suggested_post(previous_post=cached.get('post'))
        update_clip_record(current)
    return shared_post_response(current)


@app.post('/api/videos/{ident}/retry-missing-tweets')
def retry_missing_tweets(ident: str):
    get('videos', ident)
    members = group_ids(ident)
    clips = [clip for clip in all_rows('clips') if clip['video_id'] in members]
    recent = [editor['hook'] for clip in clips if (editor := clip.get('editor') or {}).get('hook', '').strip()]
    drafts = []
    # Draft without holding the job lock: each clip can take several seconds.
    for clip in clips:
        if not can_fill_clip_hook(clip):
            continue
        editor = clip['editor']
        draft = draft_clip_tweet(clip, tweet_transcript(clip['captions']), clip.get('visual_context'),
                                 recent=recent, tone=editor.get('tweet_tone', 'witty'))
        drafts.append((clip, draft))
        if draft.post:
            recent.append(draft.text)
    filled = 0
    with JOB_LOCK:
        for clip, draft in drafts:
            if not draft.post:
                continue
            try:
                current = get('clips', clip['id'])
            except HTTPException:
                continue
            # Skip clips edited while drafting.
            if current['revision'] != clip['revision'] or not can_fill_clip_hook(current):
                continue
            if overview := saved_overview(current):
                current.setdefault('overview', overview)
            current['editor']['hook'] = draft.text
            current['suggested_post'] = draft.suggested_post()
            current['revision'] += 1
            update_clip_record(current)
            filled += 1
    return {'filled': filled, 'remaining': len(drafts) - filled}


def needs_shared_backfill(clip):
    editor = clip.get('editor') or {}
    return (editor.get('layout') == 'clipfrenzy' and not is_shared_draft(clip)
            and bool(saved_overview(clip).strip()))


@app.post('/api/clips/{ident}/suggested-post')
def get_suggested_post(ident: str, data: DraftRequest | None = None):
    data = data or DraftRequest()
    clip = get('clips', ident)
    editor = clip.get('editor') or {}
    cached = clip.get('suggested_post') or {}
    if editor.get('layout') == 'clipfrenzy' and (is_shared_draft(clip) or needs_shared_backfill(clip)
                                               or data.note or data.retry):
        return fill_shared_post(clip, data)
    if editor.get('post') is not None:
        return {'status': 'ready', 'post': editor['post']}
    post = cached.get('post') or {}
    if not data.retry and data.note is None:
        if post.get('description') and post.get('hashtags'):
            return cached
        if cached.get('version') == POST_DRAFT_VERSION:
            return cached
    note = data.note.strip() if data.note is not None else editor.get('note', '')
    details = {field: clip.get(field) or cached.get(field) or '' for field in ('title', 'overview')}
    if title := clip.get('gallery_title'):
        details['title'] = title
    draft = suggested_post(clip['captions'], note, visual=clip.get('visual_context'), details=details,
                           game=clip_game(clip))
    if draft['status'] != 'ready' and post:
        draft['post'] = post
    with JOB_LOCK:
        current = get('clips', ident)
        current_editor = current.get('editor') or {}
        if current_editor.get('post') is not None:
            return {'status': 'ready', 'post': current_editor['post']}
        if current['revision'] != clip['revision'] or current_editor.get('note', '') != editor.get('note', ''):
            raise HTTPException(409, 'The clip changed while drafting. Try again.')
        current['suggested_post'] = draft
        for key in ('title', 'overview'):
            if draft.get(key) and key not in current:
                current[key] = draft[key]
        if data.note is not None:
            current['editor'] = EditorSettings.model_validate({**current_editor, 'note': note}).model_dump()
        update_clip_record(current)
    return draft


@app.post('/api/videos/{ident}/clip-preview')
def request_clip_preview(ident: str, selection: PreviewBounds):
    with JOB_LOCK:
        video = source_video(ident)
        if not video.get('ready'):
            raise HTTPException(409, 'Wait for inspection before requesting a clip preview.')
        bounds(video, selection)
        end = selection.end if selection.full_selection else min(
            selection.end, selection.start + CLIP_PREVIEW_SECONDS
        )
        segment = dict(start=selection.start, end=min(end, video['duration']))
        if segment['end'] <= segment['start']:
            raise HTTPException(422, 'Choose a preview start before the end of the video.')
        current = video.get('clip_preview')
        if (current and current['id'] != selection.failed_preview_id
                and all(current[k] == value for k, value in segment.items())
                and clip_preview_path(current['id']).is_file()):
            return get('jobs', current['id'])
        pending = next((job for job in all_rows('jobs') if job.get('kind') == 'preview'
                        and job.get('video_id') == ident and job['state'] not in TERMINAL), None)
        if pending:
            if pending['segment'] == segment:
                return pending
            raise HTTPException(409, 'A clip preview is already being prepared for this video.')
        return submit('preview', video_id=ident, segment=segment)

@app.get('/api/videos/{ident}/clip-preview/{preview_id}')
def clip_preview_media(ident: str, preview_id: str):
    video = source_video(ident)
    current = video.get('clip_preview')
    if not current or current['id'] != preview_id:
        raise HTTPException(404, 'Clip preview is no longer available. Generate it again.')
    path = clip_preview_path(preview_id)
    if not path.is_file():
        raise HTTPException(404, 'Clip preview is missing. Generate it again.')
    return FileResponse(path, media_type='video/mp4', headers={'Cache-Control': 'no-store'})

@app.post('/api/twitch')
def import_twitch(data: TwitchImport):
    vod_id = twitch.parse_vod_url(data.url)
    ident = uuid.uuid4().hex
    settings = data.model_dump(exclude={'url', 'range_start', 'range_end'})
    settings.update(audio_weight=1, chat_weight=0, region=None)
    with JOB_LOCK:
        put('videos', dict(id=ident, name=f'Twitch VOD {vod_id}', kind='twitch',
                           url=f'https://www.twitch.tv/videos/{vod_id}', vod_id=vod_id,
                           range_start=data.range_start, range_end=data.range_end,
                           ready=True, created=time.time(), settings=settings))
        return submit('twitch', video_id=ident, settings=settings)


def vod_import(ident):
    """A Twitch import with its downloaded windows, their clips and exports, and its unfinished jobs."""
    parent = get('videos', ident)
    if parent.get('kind') != 'twitch':
        raise HTTPException(400, 'Only Twitch VOD imports can be removed.')
    windows = [video for video in all_rows('videos') if video.get('parent') == ident]
    ids = {ident, *(window['id'] for window in windows)}
    clips = [clip for clip in all_rows('clips') if clip['video_id'] in ids]
    exports = [item for item in all_rows('exports') if item['video_id'] in ids]
    active = [job for job in all_rows('jobs') if job['state'] not in TERMINAL and
              (job.get('video_id') in ids or job.get('clip', {}).get('video_id') in ids)]
    return parent, windows, clips, exports, active


def window_files(window):
    """The downloaded window and the previews made from it."""
    files = [ROOT / 'sources' / window['id'], managed_preview(window)]
    if excerpt := window.get('clip_preview'):
        files.append(clip_preview_path(excerpt['id']))
    return files


def removal_block(active):
    if any(job['kind'] == 'twitch' for job in active):
        return 'This import is still running. Cancel it first, then remove it.'
    if active:
        return 'Wait for this import’s exports and previews to finish, then remove it.'
    return None


@app.get('/api/videos/{ident}/removal')
def removal_summary(ident: str):
    with JOB_LOCK:
        parent, windows, clips, exports, active = vod_import(ident)
        return dict(name=parent['name'], clips=len(clips),
                    kept=sum(clip.get('review_status') == 'kept' for clip in clips), windows=len(windows),
                    window_bytes=sum(path.stat().st_size for window in windows for path in window_files(window)
                                     if path.is_file()),
                    exports=sum(export_file_path(item).is_file() for item in exports), blocked=removal_block(active))


@app.delete('/api/videos/{ident}')
def remove_vod_import(ident: str):
    """Remove a Twitch import, its clips, and its downloaded windows. Exported MP4s stay downloadable."""
    with JOB_LOCK:
        parent, windows, clips, exports, active = vod_import(ident)
        if blocked := removal_block(active):
            raise HTTPException(409, blocked)
        offsets = {window['id']: window.get('vod_offset', 0) for window in windows}
        freed = 0
        for window in windows:
            for path in window_files(window):
                if path.is_file():
                    freed += path.stat().st_size
                    path.unlink()
        ids = {ident, *offsets}
        jobs = [job['id'] for job in all_rows('jobs')
                if job.get('video_id') in ids or job.get('clip', {}).get('video_id') in ids]
        with connect() as db:
            for item in exports:
                # Keep enough to list and name the export without its clip or source.
                item.update(source_removed=True, source_name=parent['name'], source_url=parent['url'],
                            vod_offset=offsets.get(item['video_id'], 0))
                db.execute('UPDATE exports SET data=? WHERE id=?', (json.dumps(item), item['id']))
            db.executemany('DELETE FROM clips WHERE id=?', ((clip['id'],) for clip in clips))
            db.executemany('DELETE FROM videos WHERE id=?', ((video_id,) for video_id in ids))
            db.executemany('DELETE FROM jobs WHERE id=?', ((job_id,) for job_id in jobs))
        return dict(removed=ident, clips=len(clips), windows=len(windows), freed_bytes=freed,
                    exports=sum(export_file_path(item).is_file() for item in exports))


@app.post('/api/videos/{ident}/analyze')
def analyze(ident:str,settings:Settings):
    with JOB_LOCK:
        saved = get('videos', ident)
        if saved.get('kind') == 'twitch':
            # Generating again rescans the same VOD range with the new settings.
            if any(job['state'] not in TERMINAL and job.get('video_id') == ident for job in all_rows('jobs')):
                raise HTTPException(409, 'Wait for the current import to finish.')
            options = dict(settings.model_dump(), audio_weight=1, chat_weight=0, region=None)
            saved['settings'] = options
            put('videos', saved)
            return submit('twitch', video_id=ident, settings=options)
        v=source_video(ident)
        if not v.get('ready'): raise HTTPException(409,'Wait for inspection to complete')
        saved = get('videos', ident)
        saved['settings'] = settings.model_dump()
        put('videos', saved)
        return submit('analyze',video_id=ident,settings=settings.model_dump())

@app.post('/api/videos/{ident}/clips')
def manual(ident:str,b:Bounds):
    with JOB_LOCK:
        v = source_video(ident)
        if not v.get('ready'): raise HTTPException(409,'Video is not ready')
        bounds(v, b)
        return put('clips', dict(id=uuid.uuid4().hex, video_id=ident, start=b.start, end=b.end,
                                 event=None, score=None, reasons=['Manual clip'], captions=[], revision=0,
                                 created=time.time(), editor=EditorSettings(layout='clipfrenzy').model_dump(),
                                 review_position=next_review_position(ident)))

@app.delete('/api/clips/{ident}')
def delete_clip(ident:str):
    with JOB_LOCK:
        get('clips',ident)
        with connect() as c:
            c.execute('DELETE FROM clips WHERE id=?',(ident,))
        for job in all_rows('jobs'):
            if job.get('kind')=='transcribe' and job.get('clip',{}).get('id')==ident and job['state'] not in TERMINAL:
                job['cancel_requested']=True
                put('jobs',job)
    return dict(deleted=ident)

@app.patch('/api/clips/{ident}')
def trim(ident:str,b:Bounds):
    with JOB_LOCK:
        clip = get('clips', ident)
        bounds(get('videos', clip['video_id']), b)
        if clip['start'] != b.start or clip['end'] != b.end:
            track = source_captions(clip) if 'editor' in clip else []
            invalidate_legacy_post(clip)
            clip.update(start=b.start, end=b.end, source_captions=track,
                        captions=clip_captions(track, b.start, b.end), revision=clip['revision'] + 1)
        return update_clip_record(clip)


def validate_captions(track, duration):
    last = 0
    for c in track:
        if not last <= c['start'] < c['end'] <= duration + .001:
            raise HTTPException(422, 'Captions must be ordered, non-overlapping and inside the video range.')
        last = c['end']


@app.put('/api/clips/{ident}/captions')
def captions(ident:str,data:Captions):
    with JOB_LOCK:
        clip = get('clips', ident)
        result = [c.model_dump() for c in data.captions]
        validate_captions(result, clip['end'] - clip['start'])
        start = clip['start']
        if clip['captions'] != result:
            invalidate_legacy_post(clip)
        clip.update(captions=result, revision=clip['revision'] + 1,
                    source_captions=[dict(c, start=c['start'] + start, end=c['end'] + start)
                                     for c in result])
        return update_clip_record(clip)


def editor_caption_track(clip, video, edit):
    if edit.source_captions is None:
        return source_captions(clip)
    track = [cue.model_dump() for cue in edit.source_captions]
    validate_captions(track, video['duration'])
    return track


def apply_editor_edits(clip, video, edit):
    bounds(video, edit)
    track = editor_caption_track(clip, video, edit)
    captions = clip_captions(track, edit.start, edit.end)
    saved_editor = clip.get('editor') or {}
    saved_quote = saved_editor.get('quote', '')
    if edit.editor.quote and edit.editor.quote != saved_quote and not any(cue['text'] == edit.editor.quote for cue in track):
        raise HTTPException(422, 'Choose the quote from the transcript.')
    if clip['captions'] != captions or saved_editor.get('note', '') != edit.editor.note:
        invalidate_legacy_post(clip)
    if edit.editor.hook != saved_editor.get('hook', ''):
        clip['hook_edited'] = not (edit.tweet_draft and edit.editor.hook == edit.tweet_draft.text)
    if edit.tweet_draft:
        clip['suggested_post'] = ClipTweetDraft(post=edit.tweet_draft).suggested_post()
    clip.update(start=edit.start, end=edit.end, editor=edit.editor.model_dump(),
                source_captions=track, captions=captions,
                revision=clip['revision'] + 1)


def apply_clip_description(clip, details):
    if details.title is not None:
        clip['gallery_title'] = details.title.strip()
    if details.overview is not None:
        if details.overview.strip() != clip.get('overview', '') and is_shared_draft(clip) and not clip['suggested_post'].get('post'):
            clip.pop('suggested_post')
        clip['overview'] = details.overview.strip()


def apply_clip_hook(clip, hook):
    editor = clip.get('editor') or {}
    if editor.get('layout') != 'clipfrenzy':
        raise HTTPException(422, 'Choose ClipFrenzy to save an on-video hook.')
    hook = hook.strip()
    if hook != editor.get('hook', ''):
        clip['editor'] = {**editor, 'hook': hook}
        clip['hook_edited'] = True
        clip['revision'] += 1


def apply_review_decision(clip, decision):
    clip['review_status'] = decision
    if decision == 'skipped':
        clip['review_position'] = next_review_position(clip['video_id'])


@app.put('/api/clips/{ident}/details')
def edit_clip_details(ident: str, details: ClipDetails):
    with JOB_LOCK:
        clip = get('clips', ident)
        editor = clip.get('editor') or {}
        if details.only_if_hook_missing and editor.get('hook', '').strip():
            raise HTTPException(409, 'This clip already has a saved hook.')
        apply_clip_description(clip, details)
        if details.hook is not None:
            apply_clip_hook(clip, details.hook)
        return update_clip_record(clip)


@app.put('/api/clips/{ident}/post-text')
def save_post_text(ident: str, post: PostText):
    with JOB_LOCK:
        clip = get('clips', ident)
        editor = EditorSettings.model_validate(clip.get('editor') or {})
        clip['editor'] = {**editor.model_dump(), 'post': post.model_dump()}
        return update_clip_record(clip)


@app.put('/api/clips/{ident}/editor')
def edit_clip(ident: str, edit: ClipEditorSave):
    with JOB_LOCK:
        clip = get('clips', ident)
        apply_editor_edits(clip, get('videos', clip['video_id']), edit)
        if edit.review_status is not None:
            apply_review_decision(clip, edit.review_status)
        return update_clip_record(clip)


@app.put('/api/clips/{ident}/review')
def review_clip(ident: str, review: ClipReview):
    with JOB_LOCK:
        clip = get('clips', ident)
        if clip.get('review_status') == 'kept':
            raise HTTPException(409, 'This clip is already in Saved clips.')
        if review.edit is not None:
            apply_editor_edits(clip, get('videos', clip['video_id']), review.edit)
        if review.details is not None:
            apply_clip_description(clip, review.details)
        if review.hook is not None:
            apply_clip_hook(clip, review.hook)
        apply_review_decision(clip, review.decision)
        return workspace_clip(update_clip_record(clip))


@app.post('/api/clips/{ident}/video-tweet')
def regenerate_video_tweet(ident: str, edit: TweetDraftRequest):
    clip = get('clips', ident)
    video = get('videos', clip['video_id'])
    bounds(video, edit)
    track = editor_caption_track(clip, video, edit)
    transcript = tweet_transcript(clip_captions(track, edit.start, edit.end))
    if len(transcript) > 30000:
        raise HTTPException(422, 'Shorten the selection before regenerating the on-video tweet.')
    tone = edit.tone or edit.editor.tweet_tone
    same_trim = (edit.start, edit.end) == (clip['start'], clip['end'])
    members = group_ids(clip['video_id'])
    recent = [(item.get('editor') or {}).get('hook', '') for item in all_rows('clips')
              if item['video_id'] in members and item['id'] != ident]
    # The saved overview describes the saved selection. Describe pending edits from their own frames and dialogue.
    pending_context = not same_trim or transcript != tweet_transcript(clip['captions'])
    draft = draft_clip_tweet(clip, transcript, clip.get('visual_context') if same_trim else None,
                             note=edit.editor.note, previous=edit.editor.hook,
                             recent=[line for line in recent if line.strip()], tone=tone,
                             bounds=(edit.start, edit.end) if pending_context else None)
    if not draft.text:
        cue = f' Caption cue: “{draft.cue}”' if draft.cue else ''
        raise HTTPException(422, f'{draft.issue}{cue}')
    response = {'tweet': draft.text}
    if draft.post:
        response['post'] = draft.post.model_dump()
    return response


@app.get('/api/clips/{ident}/subtitles')
def subtitles(ident:str):
    return Response(srt(get('clips',ident)['captions']),media_type='application/x-subrip',headers={'Content-Disposition':f'attachment; filename="{ident}.srt"'})


@app.post('/api/clips/{ident}/transcribe')
def transcribe(ident: str, automatic: bool = False):
    with JOB_LOCK:
        clip = get('clips', ident)
        video = source_video(clip['video_id'])
        if automatic and (not video['audio'] or clip.get('transcribed') or source_captions(clip)):
            return None
        for job in all_rows('jobs'):
            if job['kind'] == 'transcribe' and job['clip']['id'] == ident:
                if automatic or job['state'] not in TERMINAL:
                    return job
        return submit('transcribe', clip=clip)


def portrait_options(editor, video, clip):
    framing = {key: editor[key] for key in ('layout', 'facecam', 'main', 'subtitle_style')}
    if framing['layout'] == 'clipfrenzy':
        framing['brand'] = clipfrenzy_text(editor, clip)
        framing['subtitle_center'] = subtitle_center(video)
    return {'editor': framing, 'vertical': True, 'burn': editor['subtitles']}


def tiktok_options(clip):
    defaults = EditorSettings().model_dump()
    video = get('videos', clip['video_id'])
    render = portrait_options({**defaults, **(clip.get('editor') or {})}, video, clip)
    revision = video.get('media_revision')
    if revision:
        render['media_revision'] = revision
    return render


def needs_export_tweet(render):
    editor = render.get('editor') or {}
    return editor.get('layout') == 'clipfrenzy' and not editor['brand']['hook']


def portrait_export_key(clip, options):
    editor = options.get('editor')
    if not editor or not options.get('vertical'):
        # Older vertical exports used a different framing filter.
        return None
    layout = editor['layout']
    regions = [editor.get(key) for key in ('facecam', 'main')] if layout == 'split' else []
    burn = bool(options.get('burn'))
    if burn and 'captions' not in clip:
        return None
    regions = [{name: float(value) for name, value in region.items()} if region else None for region in regions]
    signature = [clip['video_id'], float(clip['start']), float(clip['end']), layout, regions,
                 burn, editor['subtitle_style'], clip['captions'] if burn else None]
    if layout == 'clipfrenzy':
        signature.extend([BRAND_RENDER_VERSION, editor.get('brand')])
        if burn and clip['captions'] and editor.get('subtitle_center') is not None:
            signature.append(editor['subtitle_center'])
    if options.get('media_revision'):
        signature.append(options['media_revision'])
    return hashlib.sha256(json.dumps(signature, sort_keys=True).encode()).hexdigest()


def existing_tiktok_export(clip, render):
    key = portrait_export_key(clip, render)
    matching_jobs = [
        job for job in all_rows('jobs')
        if job.get('kind') == 'export' and job.get('clip', {}).get('id') == clip['id']
        and (job.get('render_key') or portrait_export_key(job['clip'], job.get('options', {}))) == key
    ]
    for file in all_rows('exports'):
        if file['clip_id'] != clip['id'] or not export_file_path(file).is_file():
            continue
        file_key = file.get('render_key')
        if not file_key:
            # For exports saved before render keys, a job supplies the original subtitle track.
            if any(job['id'] == file['id'] for job in matching_jobs):
                file_key = key
            else:
                file_key = portrait_export_key(file, file.get('options', {}))
        if file_key == key:
            return file, None
    active = next((job for job in matching_jobs
                   if job['state'] not in TERMINAL and not job.get('cancel_requested')), None)
    failed = next((job for job in matching_jobs if job['state'] == 'failed'
                   and job.get('purpose') == 'tiktok'), None)
    return None, active or failed


@app.get('/api/clips/{ident}/tiktok-export')
def tiktok_export_status(ident: str):
    clip = get('clips', ident)
    render = tiktok_options(clip)
    if needs_export_tweet(render):
        return {'state': 'blocked', 'detail': MISSING_TWEET}
    file, job = existing_tiktok_export(clip, render)
    if file:
        return {'state': 'completed', 'export_id': file['id']}
    return {'state': job['state'] if job else 'idle'}


@app.post('/api/clips/{ident}/export')
def export(ident: str, options: ExportOptions, tiktok: bool = False):
    with JOB_LOCK:
        clip = get('clips', ident)
        video = get('videos', clip['video_id'])
        render = options.model_dump(exclude={'edit'})
        if options.edit:
            render.update(portrait_options(options.edit.editor.model_dump(), video, clip))
        elif tiktok:
            render.update(tiktok_options(clip))
        elif not options.model_fields_set and clip.get('editor'):
            render.update(portrait_options(clip['editor'], video, clip))
        editor = render.get('editor')
        if editor and editor['layout'] == 'split' and not (editor['facecam'] and editor['main']):
            raise HTTPException(422, 'Select both the facecam and main video regions before exporting.')
        if needs_export_tweet(render):
            raise HTTPException(422, MISSING_TWEET)
        if options.edit:
            apply_editor_edits(clip, source_video(clip['video_id']), options.edit)
            update_clip_record(clip)
        revision = video.get('media_revision')
        if revision:
            render['media_revision'] = revision
        if tiktok:
            file, job = existing_tiktok_export(clip, render)
            if file:
                return dict(id=file['id'], kind='export', state='completed', clip=clip,
                            options=render, purpose='tiktok')
            if job and job['state'] not in TERMINAL:
                return job
        source_video(clip['video_id'])
        return submit('export', clip=clip, options=render, render_key=portrait_export_key(clip, render),
                      **({'purpose': 'tiktok'} if tiktok else {}))


@app.post('/api/jobs/{ident}/cancel')
def cancel(ident:str):
    with JOB_LOCK:
        j=get('jobs',ident)
        if j['state'] not in TERMINAL: j['cancel_requested']=True; put('jobs',j)
        return j

def saved_clip_title(clip):
    if title := clip.get('gallery_title'):
        return title
    editor = clip.get('editor') or {}
    if editor.get('layout') == 'clipfrenzy':
        if hook := editor.get('hook', '').strip():
            return hook
        if clip.get('job_id'):
            return generated_clip_label(clip)
    return clip.get('title') or (clip.get('suggested_post') or {}).get('title')


@app.get('/api/exports/{ident}/download')
def download(ident:str):
    file = get('exports', ident)
    title = file.get('title')
    try:
        title = saved_clip_title(get('clips', file['clip_id'])) or title
    except HTTPException as error:
        if error.status_code != 404:
            raise
    stem = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]+', '-', title or '').strip(' .-')
    if stem.lower().endswith('.mp4'):
        stem = stem[:-4].rstrip(' .')
    stem = stem.encode('utf-8')[:200].decode('utf-8', errors='ignore').rstrip(' .')
    return FileResponse(export_file_path(file), media_type='video/mp4',
                        filename=f'{stem or "clip-" + ident[:8]}.mp4')

DIST=Path(__file__).resolve().parents[2]/'frontend'/'dist'
if DIST.exists(): app.mount('/',StaticFiles(directory=DIST,html=True),name='frontend')
