import hashlib
import json
import logging
import os
from pathlib import Path
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager

import numpy as np
from fastapi import FastAPI, UploadFile, HTTPException
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, model_validator
from .detection import rank

logging.basicConfig(level=logging.INFO)
log = logging.getLogger('clipper')
ROOT = Path(os.environ.get('CLIPPER_DATA', Path(__file__).resolve().parents[1]/'data')).resolve()
for name in ['sources','cache','temp','exports']:
    (ROOT/name).mkdir(parents=True,exist_ok=True)
DB = ROOT/'clipper.sqlite3'
TASKS = queue.Queue()
STOP = threading.Event()
JOB_LOCK = threading.RLock()
TERMINAL = ('completed','failed','cancelled')


def connect():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with connect() as c:
        c.execute('PRAGMA journal_mode=WAL')
        for name in ['videos','clips','jobs','exports']:
            c.execute(f'CREATE TABLE IF NOT EXISTS {name} (id TEXT PRIMARY KEY, data TEXT NOT NULL)')
    for job in all_rows('jobs'):
        if job['state'] not in TERMINAL:
            job.update(state='failed',error='Interrupted by application restart. Submit the job again.')
            put('jobs',job)


def put(table, data):
    with connect() as c:
        c.execute(f'INSERT OR REPLACE INTO {table} VALUES (?,?)',(data['id'],json.dumps(data)))
    return data


def get(table, ident):
    with connect() as c:
        row = c.execute(f'SELECT data FROM {table} WHERE id=?',(ident,)).fetchone()
    if not row:
        raise HTTPException(404, f'{table} item not found')
    return json.loads(row[0])


def all_rows(table):
    with connect() as c:
        return [json.loads(r[0]) for r in c.execute(f'SELECT data FROM {table} ORDER BY rowid DESC')]


def cancelled(jid):
    return STOP.is_set() or get('jobs',jid).get('cancel_requested',False)


def check(jid):
    if cancelled(jid):
        raise InterruptedError('Cancelled')


def stage(jid, state, progress=None):
    with JOB_LOCK:
        j = get('jobs',jid)
        j.update(state=state,progress=progress,updated=time.time())
        put('jobs',j)


def run(args, jid=None, cwd=None):
    # stderr goes to disk to avoid pipe deadlocks on long FFmpeg operations.
    with __import__('tempfile').TemporaryFile() as err:
        p = subprocess.Popen(args,stdout=subprocess.PIPE,stderr=err,cwd=cwd)
        try:
            while True:
                try:
                    out,_ = p.communicate(timeout=.2)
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
        if round(rotation)%180 == 90: width,height=height,width
        return dict(duration=duration,width=width,height=height,fps=float(rate[0])/float(rate[1]) if float(rate[1]) else None,audio=any(s['codec_type']=='audio' for s in info['streams']))
    except FileNotFoundError:
        raise RuntimeError('FFmpeg/ffprobe missing. Install with: brew install ffmpeg')
    except (ValueError,KeyError,StopIteration) as e:
        raise RuntimeError(f'Invalid or unsupported video: {e}')


class Region(BaseModel):
    x: float = Field(ge=0,lt=1)
    y: float = Field(ge=0,lt=1)
    width: float = Field(gt=.001,le=1)
    height: float = Field(gt=.001,le=1)
    @model_validator(mode='after')
    def valid(self):
        if self.x+self.width > 1.000001 or self.y+self.height > 1.000001:
            raise ValueError('Chat region must be inside video')
        return self


class Settings(BaseModel):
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


class Bounds(BaseModel):
    start: float = Field(ge=0,allow_inf_nan=False)
    end: float = Field(gt=0,allow_inf_nan=False)


class Caption(BaseModel):
    start: float = Field(ge=0,allow_inf_nan=False)
    end: float = Field(gt=0,allow_inf_nan=False)
    text: str = Field(max_length=2000)


class Captions(BaseModel):
    captions: list[Caption] = Field(max_length=5000)


class ExportOptions(BaseModel):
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
    key=hashlib.sha256(json.dumps([1,v['id'],kind,region],sort_keys=True).encode()).hexdigest()
    path=ROOT/'cache'/f'{key}.json'
    if path.exists():
        check(jid)
        return json.loads(path.read_text())
    values=audio_signal(v,jid) if kind=='audio' else chat_signal(v,region,jid)
    check(jid)
    path.write_text(json.dumps(values))
    return values


def process(j):
    jid=j['id']; check(jid)
    if j['kind']=='inspect':
        stage(jid,'inspecting')
        v=get('videos',j['video_id']); v.update(probe(v['path'],jid))
        # Browser-compatible proxy: source remains untouched, audio optional.
        stage(jid,'preparing preview')
        preview=ROOT/'cache'/f'{v["id"]}.mp4'
        try:
            run(['ffmpeg','-v','error','-y','-i',v['path'],'-map','0:v:0','-map','0:a:0?','-vf','scale=1280:720:force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2','-c:v','libx264','-preset','ultrafast','-crf','25','-c:a','aac','-movflags','+faststart',str(preview)],jid)
            v.update(ready=True,preview=str(preview)); put('videos',v)
        except BaseException:
            preview.unlink(missing_ok=True); raise
    elif j['kind']=='analyze':
        v=get('videos',j['video_id']); s=j['settings']; audio=chat=None
        if v['audio'] and s['audio_weight']>0:
            stage(jid,'analyzing audio'); audio=cached_signal(v, 'audio', None, jid)
        if s['region'] and s['chat_weight']>0:
            stage(jid,'analyzing chat'); chat=cached_signal(v, 'chat', s['region'], jid)
        stage(jid,'ranking'); check(jid)
        for candidate in rank(audio,chat,v['duration'],s):
            put('clips',dict(id=uuid.uuid4().hex,video_id=v['id'],job_id=jid,captions=[],revision=0,**candidate))
    elif j['kind']=='transcribe':
        stage(jid,'transcribing'); clip=j['clip']; v=get('videos',clip['video_id'])
        if not v['audio']: raise RuntimeError('This video has no audio track. You can still edit captions manually.')
        wav=ROOT/'temp'/f'{jid}.wav'
        transcript=ROOT/'temp'/f'{jid}.json'
        try:
            run(['ffmpeg','-v','error','-y','-ss',str(clip['start']),'-i',v['path'],'-t',str(clip['end']-clip['start']),'-vn','-ar','16000','-ac','1',str(wav)],jid)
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
                if current['revision']!=clip['revision']: raise RuntimeError('Clip changed during transcription. Transcribe again for the new boundaries.')
                current['captions']=captions; put('clips',current)
        finally:
            wav.unlink(missing_ok=True)
            transcript.unlink(missing_ok=True)
    elif j['kind']=='export':
        stage(jid,'exporting'); clip=j['clip']; options=j['options']; v=get('videos',clip['video_id'])
        target=ROOT/'exports'/f'{jid}.mp4'; sub=ROOT/'temp'/f'{jid}.srt'
        try:
            args=['ffmpeg','-v','error','-y','-ss',str(clip['start']),'-i',v['path'],'-t',str(clip['end']-clip['start']),'-map','0:a:0?']
            if options.get('vertical', False):
                vf = [
                    '[0:v]split=2[bg][fg];'
                    '[bg]scale=1080:1920:force_original_aspect_ratio=increase,'
                    'crop=1080:1920,boxblur=30:10[blur];'
                    '[fg]scale=1080:1920:force_original_aspect_ratio=decrease[front];'
                    '[blur][front]overlay=(W-w)/2:(H-h)/2[vout]'
                ]
            else:
                vf = ['scale=trunc(iw/2)*2:trunc(ih/2)*2']
            if options['burn']:
                if not clip['captions']: raise RuntimeError('Add or generate captions before exporting with subtitles.')
                # Strip subtitle control syntax; text remains literal in generated SRT.
                safe=[dict(c,text=re.sub(r'[{}<>\\]','',c['text'])) for c in clip['captions']]
                sub.write_text(srt(safe))
                color=options['color'].lstrip('#'); color=color[4:6]+color[2:4]+color[0:2]
                align={'bottom':2,'middle':5,'top':8}[options['position']]
                style=f'FontSize={options["font_size"]},PrimaryColour=&H00{color},Outline=2,BorderStyle={3 if options["background"] else 1},Alignment={align},MarginV=24'
                if not options.get('vertical', False):
                    vf.append(f"subtitles=filename='{sub.name}':force_style='{style}'")
            if options.get('vertical', False):
                graph = vf[0]

                if options['burn']:
                    graph += (
                        f";[vout]subtitles=filename='{sub.name}':"
                        f"force_style='{style}'[final]"
                    )
                    output_label = '[final]'
                else:
                    output_label = '[vout]'
                args += [
                    '-filter_complex', graph,
                    '-map', output_label
                ]
            else:
                args += ['-map', '0:v:0', '-vf', ','.join(vf)]

            args += ['-c:v','libx264',
                     '-preset','fast',
                     '-crf','20',
                    '-c:a','aac',
                    '-movflags','+faststart',
                    str(target)]
            run(args,jid,cwd=ROOT/'temp')
            metadata=probe(target,jid)
            check(jid)

            put('exports',dict(id=jid,clip_id=clip['id'],video_id=v['id'],path=str(target),created=time.time(),metadata=metadata,options=options,start=clip['start'],end=clip['end']))
        except BaseException:
            target.unlink(missing_ok=True); raise
        finally:
            sub.unlink(missing_ok=True)


def worker():
    while not STOP.is_set():
        try: jid=TASKS.get(timeout=.3)
        except queue.Empty: continue
        try:
            process(get('jobs',jid)); check(jid); stage(jid,'completed',1)
        except InterruptedError:
            stage(jid,'cancelled')
        except Exception as e:
            log.exception('Job %s failed',jid)
            j=get('jobs',jid); j.update(state='failed',error=str(e)); put('jobs',j)
        finally: TASKS.task_done()


@asynccontextmanager
async def lifespan(app):
    init_db(); STOP.clear(); thread=threading.Thread(target=worker,daemon=True); thread.start()
    yield
    STOP.set(); thread.join(timeout=5)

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

@app.get('/api/workspace')
def workspace():
    return dict(videos=[{k:v for k,v in row.items() if k not in ('path','preview')} for row in all_rows('videos')],clips=all_rows('clips'),jobs=all_rows('jobs'),exports=[{k:v for k,v in row.items() if k!='path'} for row in all_rows('exports')])

@app.post('/api/videos')
def upload(file: UploadFile):
    ident=uuid.uuid4().hex; path=ROOT/'sources'/ident
    try:
        with path.open('wb') as out: shutil.copyfileobj(file.file,out,1024*1024)
    except BaseException:
        path.unlink(missing_ok=True); raise
    put('videos',dict(id=ident,name=file.filename or 'Video',path=str(path),ready=False,created=time.time()))
    return submit('inspect',video_id=ident)

@app.get('/api/videos/{ident}/media')
def media(ident:str):
    v=get('videos',ident)
    if not v.get('ready'): raise HTTPException(409,'Preview is not ready')
    return FileResponse(v['preview'],media_type='video/mp4')

@app.post('/api/videos/{ident}/analyze')
def analyze(ident:str,settings:Settings):
    v=get('videos',ident)
    if not v.get('ready'): raise HTTPException(409,'Wait for inspection to complete')
    v['settings']=settings.model_dump(); put('videos',v)
    return submit('analyze',video_id=ident,settings=settings.model_dump())

@app.post('/api/videos/{ident}/clips')
def manual(ident:str,b:Bounds):
    v=get('videos',ident)
    if not v.get('ready'): raise HTTPException(409,'Video is not ready')
    bounds(v,b)
    return put('clips',dict(id=uuid.uuid4().hex,video_id=ident,start=b.start,end=b.end,event=None,score=None,reasons=['Manual clip'],captions=[],revision=0))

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
    clip=get('clips',ident); bounds(get('videos',clip['video_id']),b)
    if clip['start']!=b.start or clip['end']!=b.end:
        clip.update(start=b.start,end=b.end,captions=[],revision=clip['revision']+1)
    return put('clips',clip)

@app.put('/api/clips/{ident}/captions')
def captions(ident:str,data:Captions):
    clip=get('clips',ident); length=clip['end']-clip['start']
    result=[c.model_dump() for c in data.captions]
    last=0
    for c in result:
        if not last <= c['start'] < c['end'] <= length+.001: raise HTTPException(422,'Captions must be ordered, non-overlapping and inside the clip')
        last=c['end']
    clip['captions']=result; clip['revision']+=1
    return put('clips',clip)

@app.get('/api/clips/{ident}/subtitles')
def subtitles(ident:str):
    return Response(srt(get('clips',ident)['captions']),media_type='application/x-subrip',headers={'Content-Disposition':f'attachment; filename="{ident}.srt"'})

@app.post('/api/clips/{ident}/transcribe')
def transcribe(ident:str): return submit('transcribe',clip=get('clips',ident))

@app.post('/api/clips/{ident}/export')
def export(ident:str,options:ExportOptions): return submit('export',clip=get('clips',ident),options=options.model_dump())

@app.post('/api/jobs/{ident}/cancel')
def cancel(ident:str):
    with JOB_LOCK:
        j=get('jobs',ident)
        if j['state'] not in TERMINAL: j['cancel_requested']=True; put('jobs',j)
        return j

@app.get('/api/exports/{ident}/download')
def download(ident:str):
    e=get('exports',ident)
    return FileResponse(e['path'],media_type='video/mp4',filename=f'clip-{ident[:8]}.mp4')

DIST=Path(__file__).resolve().parents[2]/'frontend'/'dist'
if DIST.exists(): app.mount('/',StaticFiles(directory=DIST,html=True),name='frontend')
