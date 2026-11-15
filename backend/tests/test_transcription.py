"""Opt-in real model smoke test; requires cached tiny.en or internet access."""
import os
import time
import pytest
from fastapi.testclient import TestClient
from app.main import app
from test_workflow import fixture, wait

@pytest.mark.skipif(os.environ.get('RUN_TRANSCRIPTION_TEST')!='1',reason='Opt-in model download/inference test')
def test_real_transcription(tmp_path,monkeypatch):
    monkeypatch.setenv('WHISPER_MODEL','tiny.en')
    path=tmp_path/'tone.mp4'; fixture(path)
    with TestClient(app) as c:
        with path.open('rb') as f:
            job=c.post('/api/videos',files={'file':('tone.mp4',f)}).json()
        assert wait(c,job['id'])['state']=='completed'
        clip=c.post('/api/videos/'+job['video_id']+'/clips',json={'start':1,'end':5}).json()
        job=c.post('/api/clips/'+clip['id']+'/transcribe').json()
        for _ in range(1200):
            result=next(j for j in c.get('/api/workspace').json()['jobs'] if j['id']==job['id'])
            if result['state'] in ('completed','failed','cancelled'): break
            time.sleep(.1)
        assert result['state']=='completed',result
        updated=next(x for x in c.get('/api/workspace').json()['clips'] if x['id']==clip['id'])
        assert isinstance(updated['captions'],list)
