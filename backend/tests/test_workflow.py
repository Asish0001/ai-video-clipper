import os
from pathlib import Path
import subprocess
import tempfile
import time
import numpy as np
from fastapi.testclient import TestClient
from app.main import app, get, put, init_db, all_rows, srt
from app.detection import rank


def fixture(path,audio=True):
    args=['ffmpeg','-v','error','-y','-f','lavfi','-i','testsrc2=size=320x180:rate=15:duration=12']
    if audio:
        args+=['-f','lavfi','-i',"aevalsrc=sin(440*2*PI*t)*if(between(t\\,5\\,8)\\,0.8\\,0.01):s=8000:d=12"]
    subprocess.run(args+['-c:v','libx264','-pix_fmt','yuv420p']+(['-c:a','aac'] if audio else [])+[str(path)],check=True)


def wait(client,jid):
    for _ in range(250):
        job=next(j for j in client.get('/api/workspace').json()['jobs'] if j['id']==jid)
        if job['state'] in ('completed','failed','cancelled'): return job
        time.sleep(.05)
    raise AssertionError('Job timeout')


def test_workflow(tmp_path):
    path=tmp_path/'fixture.mp4'; fixture(path)
    with TestClient(app) as client:
        assert client.get('/api/health').json()['ffmpeg']
        with path.open('rb') as f:
            j=client.post('/api/videos',files={'file':('fixture.mp4',f,'video/mp4')}).json()
        assert wait(client,j['id'])['state']=='completed'
        vid=j['video_id']; v=client.get('/api/workspace').json()['videos'][0]
        assert v['audio'] and abs(v['duration']-12)<.2 and v['width']==320
        media=client.get(f'/api/videos/{vid}/media',headers={'Range':'bytes=0-1023'})
        assert media.status_code==206 and len(media.content)==1024
        assert client.post(f'/api/videos/{vid}/clips',json={'start':4,'end':2}).status_code==422
        clip=client.post(f'/api/videos/{vid}/clips',json={'start':3,'end':9}).json(); cid=clip['id']
        captions=[{'start':0,'end':2,'text':'Hello world'},{'start':3,'end':5.5,'text':'Peak reaction'}]
        assert client.put(f'/api/clips/{cid}/captions',json={'captions':captions}).status_code==200
        assert '00:00:03,000 --> 00:00:05,500' in client.get(f'/api/clips/{cid}/subtitles').text
        for burn in [False,True]:
            j=client.post(f'/api/clips/{cid}/export',json={'burn':burn}).json()
            result=wait(client,j['id']); assert result['state']=='completed',result
            out=client.get(f'/api/exports/{j["id"]}/download'); assert out.status_code==200
            saved=tmp_path/f'{burn}.mp4'; saved.write_bytes(out.content)
            info=__import__('json').loads(subprocess.check_output(['ffprobe','-v','error','-show_format','-show_streams','-of','json',str(saved)]))
            assert abs(float(info['format']['duration'])-6)<.2
            assert any(s['codec_type']=='audio' for s in info['streams'])
        settings={'count':5,'min_length':2,'max_length':4,'before':1,'after':2,'sensitivity':1,'region':{'x':.5,'y':0,'width':.5,'height':.5}}
        j=client.post(f'/api/videos/{vid}/analyze',json=settings).json()
        result=wait(client,j['id']); assert result['state']=='completed',result
        found=[c for c in client.get('/api/workspace').json()['clips'] if c.get('job_id')==j['id']]
        assert found
        assert all(0<=c['start']<c['end']<=12.1 for c in found)
        for i,c in enumerate(found):
            assert all(min(c['end'],d['end'])<=max(c['start'],d['start']) for d in found[i+1:])
        trimmed=client.patch(f'/api/clips/{cid}',json={'start':4,'end':9}).json()
        assert trimmed['captions']==[]
        j=client.post(f'/api/videos/{vid}/analyze',json={}).json()
        cancellation=client.post(f'/api/jobs/{j["id"]}/cancel').json()
        result=wait(client,j['id'])
        assert result['state'] == ('completed' if cancellation['state']=='completed' else 'cancelled')
        assert client.post(f'/api/videos/{vid}/analyze',json={'region':{'x':.9,'y':0,'width':.5,'height':.5}}).status_code==422
        assert client.get('/api/health',headers={'Origin':'https://evil.example'}).status_code==403
        bad=client.post('/api/videos',files={'file':('fake.mp4',b'not a video')}).json()
        assert wait(client,bad['id'])['state']=='failed'


def test_silent_and_restart(tmp_path):
    path=tmp_path/'silent.mp4'; fixture(path,False)
    with TestClient(app) as client:
        with path.open('rb') as f: j=client.post('/api/videos',files={'file':('silent.mp4',f)}).json()
        assert wait(client,j['id'])['state']=='completed'
        vid=j['video_id']; c=client.post(f'/api/videos/{vid}/clips',json={'start':1,'end':3}).json()
        j=client.post(f'/api/clips/{c["id"]}/export',json={}).json()
        assert wait(client,j['id'])['state']=='completed'
        j=client.post(f'/api/videos/{vid}/analyze',json={}).json()
        assert wait(client,j['id'])['state']=='completed'
        assert not [c for c in all_rows('clips') if c.get('job_id')==j['id']]
    put('jobs',dict(id='interrupted',state='exporting'))
    init_db()
    assert get('jobs','interrupted')['state']=='failed'


def test_detection():
    settings=dict(count=5,min_length=5,max_length=10,before=3,after=5,sensitivity=.7,audio_weight=.6,chat_weight=.4)
    a=np.ones(90)*.01; a[30:34]=.8; a[60:63]=.7
    result=rank(a,None,90,settings)
    assert len(result)==2
    assert rank(np.ones(90),None,90,settings)==[]
    impulse=np.ones(90)*.01; impulse[30]=1
    assert rank(impulse,None,90,settings)==[]
    assert rank(None,None,90,settings)==[]
    assert '00:00:01,250' in srt([dict(start=1.25,end=2,text='test')])


def test_subprocess_cancellation():
    import sys
    import threading
    from app.main import run
    put('jobs',dict(id='cancel-process',state='exporting',cancel_requested=False))
    def cancel():
        time.sleep(.25)
        job=get('jobs','cancel-process'); job['cancel_requested']=True; put('jobs',job)
    thread=threading.Thread(target=cancel); thread.start()
    started=time.monotonic()
    import pytest
    with pytest.raises(InterruptedError):
        run([sys.executable,'-c','import time; time.sleep(10)'],'cancel-process')
    thread.join()
    assert time.monotonic()-started < 3
