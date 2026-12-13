import hashlib
import json
import os
from itertools import product
from pathlib import Path
from urllib.parse import unquote
import shutil
import subprocess
import tempfile
import threading
import time
import numpy as np
import pytest
from fastapi.testclient import TestClient
import app.main as main
from app.main import app, get, put, init_db, all_rows, srt
from app.detection import rank


def fixture(path,audio=True):
    args=['ffmpeg','-v','error','-y','-f','lavfi','-i','testsrc2=size=320x180:rate=15:duration=12']
    if audio:
        args+=['-f','lavfi','-i',"aevalsrc=sin(440*2*PI*t)*if(between(t\\,5\\,8)\\,0.8\\,0.01):s=8000:d=12"]
    subprocess.run(args+['-c:v','libx264','-pix_fmt','yuv420p']+(['-c:a','aac'] if audio else [])+[str(path)],check=True)


def fake_model(monkeypatch, respond):
    """Replace the local model with respond(prompt, schema, images); returns the list of calls."""
    calls = []

    def model_call(jid=None, seconds=120):
        def ask(prompt, schema, *, tokens=230, temperature=0, images=()):
            calls.append({'prompt': prompt, 'schema': schema, 'temperature': temperature,
                          'images': list(images), 'seconds': seconds})
            result = respond(prompt, schema, images)
            if isinstance(result, Exception):
                raise result
            return result if isinstance(result, schema) else schema.model_validate(result)
        ask.deadline = time.monotonic() + seconds
        ask.check = lambda: None
        return ask

    monkeypatch.setattr(main, 'model_call', model_call)
    monkeypatch.setattr(main, 'model_ready', lambda root=None: True)
    return calls


def wait(client,jid):
    for _ in range(250):
        job=next(j for j in client.get('/api/workspace').json()['jobs'] if j['id']==jid)
        if job['state'] in ('completed','failed','cancelled'): return job
        time.sleep(.05)
    raise AssertionError('Job timeout')


def media_info(path):
    return json.loads(subprocess.check_output([
        'ffprobe', '-v', 'error', '-show_format', '-show_streams', '-of', 'json', str(path)
    ]))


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
        preview = media_info(main.managed_preview(get('videos', vid)))
        assert {(s['codec_type'], s['codec_name']) for s in preview['streams']} == {
            ('video', 'h264'), ('audio', 'aac')
        }
        assert client.post(f'/api/videos/{vid}/clips',json={'start':4,'end':2}).status_code==422
        clip=client.post(f'/api/videos/{vid}/clips',json={'start':3,'end':9}).json(); cid=clip['id']
        captions=[{'start':0,'end':2,'text':'Hello world'},{'start':3,'end':5.5,'text':'Peak reaction'}]
        assert client.put(f'/api/clips/{cid}/captions',json={'captions':captions}).status_code==200
        assert '00:00:03,000 --> 00:00:05,500' in client.get(f'/api/clips/{cid}/subtitles').text
        for vertical, burn in product([False, True], repeat=2):
            j=client.post(f'/api/clips/{cid}/export',json={'vertical':vertical,'burn':burn}).json()
            result=wait(client,j['id']); assert result['state']=='completed',result
            out=client.get(f'/api/exports/{j["id"]}/download'); assert out.status_code==200
            saved=tmp_path/f'{vertical}-{burn}.mp4'; saved.write_bytes(out.content)
            info=media_info(saved)
            assert abs(float(info['format']['duration'])-6)<.2
            assert any(s['codec_type']=='audio' for s in info['streams'])
            video = next(s for s in info['streams'] if s['codec_type'] == 'video')
            assert (video['width'], video['height']) == ((1080, 1920) if vertical else (320, 180))
        settings={'count':5,'min_length':2,'max_length':4,'before':1,'after':2,'sensitivity':1,'region':{'x':.5,'y':0,'width':.5,'height':.5}}
        j=client.post(f'/api/videos/{vid}/analyze',json=settings).json()
        result=wait(client,j['id']); assert result['state']=='completed',result
        found=[c for c in client.get('/api/workspace').json()['clips'] if c.get('job_id')==j['id']]
        assert found
        assert all(0<=c['start']<c['end']<=12.1 for c in found)
        for i,c in enumerate(found):
            assert all(min(c['end'],d['end'])<=max(c['start'],d['start']) for d in found[i+1:])
        trimmed=client.patch(f'/api/clips/{cid}',json={'start':4,'end':9}).json()
        assert trimmed['captions'] == [
            {'start': 0, 'end': 1, 'text': 'Hello world'},
            {'start': 2, 'end': 4.5, 'text': 'Peak reaction'},
        ]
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
        vid=j['video_id']
        preview = media_info(main.managed_preview(get('videos', vid)))
        assert [(s['codec_type'], s['codec_name']) for s in preview['streams']] == [('video', 'h264')]
        c=client.post(f'/api/videos/{vid}/clips',json={'start':1,'end':3}).json()
        clip_url = f'/api/clips/{c["id"]}'
        assert client.put(clip_url + '/details', json={'hook': 'That test pattern can hold its own in silence.'}).status_code == 200
        j=client.post(clip_url + '/export',json={}).json()
        assert wait(client,j['id'])['state']=='completed'
        j=client.post(f'/api/videos/{vid}/analyze',json={}).json()
        assert wait(client,j['id'])['state']=='completed'
        assert not [c for c in all_rows('clips') if c.get('job_id')==j['id']]
    put('jobs',dict(id='interrupted',state='exporting'))
    init_db()
    assert get('jobs','interrupted')['state']=='failed'


def test_duplicate_start_does_not_recover_live_generation(tmp_path, monkeypatch):
    root = tmp_path / 'workspace'
    monkeypatch.setattr(main, 'ROOT', root)
    monkeypatch.setattr(main, 'DB', root / 'clipper.sqlite3')
    path = tmp_path / 'fixture.mp4'
    fixture(path)
    analyzing = threading.Event()
    resume = threading.Event()
    audio_signal = main.audio_signal

    def pause_audio(video, job_id):
        analyzing.set()
        assert resume.wait(15), 'Timed out waiting for duplicate startup check'
        return audio_signal(video, job_id)

    monkeypatch.setattr(main, 'audio_signal', pause_audio)
    with TestClient(app) as client:
        inspection = client.post('/api/videos/local', json={'path': str(path)}).json()
        assert wait(client, inspection['id'])['state'] == 'completed'
        video_id = inspection['video_id']
        job = client.post(f'/api/videos/{video_id}/analyze', json={
            'min_length': 2, 'max_length': 4,
        }).json()
        try:
            assert analyzing.wait(5)
            before = get('jobs', job['id'])
            assert before['state'] == 'analyzing audio'
            with pytest.raises(RuntimeError, match='already using this workspace'):
                with TestClient(app):
                    pytest.fail('Duplicate backend started')
            assert get('jobs', job['id']) == before
        finally:
            resume.set()
        assert wait(client, job['id'])['state'] == 'completed'


def test_open_local_video(tmp_path, monkeypatch):
    root = tmp_path / 'workspace'
    for directory in ('sources', 'cache', 'temp', 'exports'):
        (root / directory).mkdir(parents=True)
    monkeypatch.setattr(main, 'ROOT', root)
    monkeypatch.setattr(main, 'DB', root / 'clipper.sqlite3')
    sample = tmp_path / 'sample.mp4'
    fixture(sample)
    original = tmp_path / 'Local stream sample.mkv'
    subprocess.run(['ffmpeg', '-v', 'error', '-stream_loop', '3', '-i', str(sample),
                    '-c:v', 'ffv1', '-c:a', 'copy', str(original)], check=True)
    digest = hashlib.sha256(original.read_bytes()).digest()
    with TestClient(app) as client:
        assert client.post('/api/videos/local', json={'path': 'relative.mkv'}).status_code == 422
        assert client.post('/api/videos/local', json={'path': str(root)}).status_code == 422
        workspace_link = tmp_path / 'workspace-link.mkv'
        (root / 'temp' / 'video.mkv').touch()
        workspace_link.symlink_to(root / 'temp' / 'video.mkv')
        assert client.post('/api/videos/local', json={'path': str(workspace_link)}).status_code == 422
        workspace_link.unlink()
        (root / 'temp' / 'video.mkv').unlink()

        job = client.post('/api/videos/local', json={'path': str(original)}).json()
        assert wait(client, job['id'])['state'] == 'completed'
        vid = job['video_id']
        url = f'/api/videos/{vid}'
        workspace_video = client.get('/api/workspace').json()['videos'][0]
        assert workspace_video['local'] and workspace_video['ready']
        assert 'path' not in workspace_video and 'source_identity' not in workspace_video
        assert get('videos', vid)['path'] == str(original.resolve())
        media = client.get(f'{url}/media', headers={'Range': 'bytes=0-1023'})
        assert media.status_code == 206 and media.content == original.read_bytes()[:1024]
        assert not list((root / 'sources').iterdir()) and not list((root / 'cache').iterdir())

        settings = {'min_length': 2, 'max_length': 4, 'before': 1, 'after': 2, 'sensitivity': 1,
                    'region': {'x': .5, 'y': 0, 'width': .5, 'height': .5}}
        analysis = client.post(f'{url}/analyze', json=settings).json()
        assert wait(client, analysis['id'])['state'] == 'completed'
        assert client.get('/api/workspace').json()['clips']
        assert not list((root / 'temp').iterdir()) and not list((root / 'cache').glob('*.mp4'))

        selected = {'start': 3, 'end': 9}
        clip = client.post(f'{url}/clips', json=selected).json()
        capped = client.post(f'{url}/clip-preview', json={'start': 3, 'end': 45}).json()
        assert capped['segment'] == {'start': 3, 'end': 33}
        result = wait(client, capped['id'])
        assert result['state'] == 'completed', result
        assert abs(float(media_info(main.clip_preview_path(capped['id']))['format']['duration']) - 30) < .2
        preview = client.post(f'{url}/clip-preview', json=selected).json()
        result = wait(client, preview['id'])
        assert result['state'] == 'completed', result
        assert not main.clip_preview_path(capped['id']).exists()
        preview_url = f'{url}/clip-preview/{preview["id"]}'
        assert client.get(preview_url).status_code == 200
        info = media_info(main.clip_preview_path(preview['id']))
        assert abs(float(info['format']['duration']) - 6) < .2
        assert [(s['codec_type'], s['codec_name']) for s in info['streams']] == [('video', 'h264'), ('audio', 'aac')]
        assert (info['streams'][0]['width'], info['streams'][0]['height']) == (320, 180)

        clip_url = f'/api/clips/{clip["id"]}'
        assert client.patch(clip_url, json={'start': 3, 'end': 45}).status_code == 200
        assert client.put(clip_url + '/details', json={'hook': 'The test pattern keeps coming back for another round.'}).status_code == 200
        export = client.post(f'{clip_url}/export', json={}).json()
        result = wait(client, export['id'])
        assert result['state'] == 'completed', result
        download = f'/api/exports/{export["id"]}/download'
        assert client.get(download).status_code == 200
        info = media_info(get('exports', export['id'])['path'])
        assert abs(float(info['format']['duration']) - 42) < .2
        assert not list((root / 'sources').iterdir())
        assert list((root / 'cache').glob('*.mp4')) == [main.clip_preview_path(preview['id'])]

        editor_preview = client.post(f'{url}/clip-preview', json={
            'start': 3, 'end': 45, 'full_selection': True,
        }).json()
        assert editor_preview['segment'] == {'start': 3, 'end': 45}
        result = wait(client, editor_preview['id'])
        assert result['state'] == 'completed', result
        editor_preview_path = main.clip_preview_path(editor_preview['id'])
        assert abs(float(media_info(editor_preview_path)['format']['duration']) - 42) < .2
        assert list((root / 'cache').glob('*.mp4')) == [editor_preview_path]

        moved = original.with_name('Moved stream.mkv')
        original.rename(moved)
        error = client.get('/api/workspace').json()['videos'][0]['source_error']
        assert 'missing or inaccessible' in error and 'Relink source' in error
        assert client.get(f'{url}/media').status_code == 410
        assert client.get(preview_url).status_code == 410
        assert client.post(f'{url}/analyze', json=settings).status_code == 410
        assert client.post(f'{clip_url}/export', json={}).status_code == 410
        assert client.get(download).status_code == 200

    shutil.rmtree(root)
    assert hashlib.sha256(moved.read_bytes()).digest() == digest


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


def test_delete_clip(tmp_path):
    from app.main import connect
    init_db()
    client=TestClient(app)
    video=put('videos',dict(id='delete-video',ready=True,duration=12))
    main.managed_original(video).touch()
    clip=client.post(f'/api/videos/{video["id"]}/clips',json={'start':1,'end':4}).json()
    other=client.post(f'/api/videos/{video["id"]}/clips',json={'start':5,'end':8}).json()
    cid=clip['id']
    output=tmp_path/'existing.mp4'; output.write_bytes(b'existing export')
    put('exports',dict(id='delete-export',clip_id=cid,video_id=video['id'],path=str(output)))
    put('jobs',dict(id='delete-transcription',kind='transcribe',state='transcribing',clip=clip))
    put('jobs',dict(id='delete-export-job',kind='export',state='exporting',clip=clip))

    assert client.delete(f'/api/clips/{cid}').json()=={'deleted':cid}
    # Check a fresh database connection, rather than only the response or UI state.
    with connect() as db:
        assert db.execute('SELECT id FROM clips WHERE id=?',(cid,)).fetchone() is None
    workspace=client.get('/api/workspace').json()
    assert cid not in [c['id'] for c in workspace['clips']]
    assert get('clips',other['id'])==other
    assert get('videos',video['id'])==video
    assert get('jobs','delete-transcription')['cancel_requested']
    assert not get('jobs','delete-export-job').get('cancel_requested')
    assert client.get('/api/exports/delete-export/download').content==b'existing export'
    assert client.delete(f'/api/clips/{cid}').status_code==404
    assert client.patch(f'/api/clips/{cid}',json={'start':1,'end':3}).status_code==404
    assert client.post(f'/api/clips/{cid}/transcribe').status_code==404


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


def test_portrait_editor_keeps_source_caption_times(tmp_path):
    path = tmp_path / 'editor.mp4'
    subprocess.run([
        'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
        'color=red:s=320x180:r=15:d=7,drawbox=x=160:y=0:w=160:h=180:color=blue:t=fill',
        '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(path),
    ], check=True)
    with TestClient(app) as client:
        with path.open('rb') as source:
            job = client.post('/api/videos', files={'file': ('editor.mp4', source)}).json()
        assert wait(client, job['id'])['state'] == 'completed'
        clip = client.post(f'/api/videos/{job["video_id"]}/clips', json={'start': 1, 'end': 6}).json()
        url = f'/api/clips/{clip["id"]}'
        assert client.put(url + '/captions', json={
            'captions': [{'start': 1, 'end': 3, 'text': 'Corrected caption'}],
        }).status_code == 200
        edit = {
            'start': 2.5, 'end': 5,
            'editor': {
                'layout': 'split',
                'facecam': {'x': 0, 'y': 0, 'width': .5, 'height': 1},
                'main': {'x': .5, 'y': 0, 'width': .5, 'height': 1},
                'subtitles': False, 'subtitle_style': 'bold',
                'note': 'A final attempt', 'post': {'description': 'Final attempt!', 'hashtags': '#clip'},
            },
        }
        assert client.put(url + '/editor', json=edit).status_code == 200

    with TestClient(app) as client:
        reopened = client.get('/api/workspace').json()['clips'][0]
        assert reopened['editor'] == main.EditorSettings.model_validate(edit['editor']).model_dump()
        assert reopened['source_captions'] == [{'start': 2, 'end': 4, 'text': 'Corrected caption'}]
        assert reopened['captions'] == [{'start': 0, 'end': 1.5, 'text': 'Corrected caption'}]
        assert '00:00:00,000 --> 00:00:01,500' in client.get(url + '/subtitles').text
        poster = client.get(url + '/card-media/poster.jpg')
        assert poster.status_code == 200 and poster.content.startswith(b'\xff\xd8')
        preview_url = url + '/card-media/preview.mp4'
        preview = client.get(preview_url)
        assert preview.status_code == 200
        partial = client.get(preview_url, headers={'Range': 'bytes=0-255'})
        assert partial.status_code == 206 and partial.content == preview.content[:256]
        proxy = tmp_path / 'portrait-preview.mp4'
        proxy.write_bytes(preview.content)
        preview_info = media_info(proxy)
        stream = preview_info['streams'][0]
        assert (stream['width'], stream['height']) == (360, 640)
        assert abs(float(preview_info['format']['duration']) - 2.5) < .1

        paths = {}
        for layout, subtitles in [('split', False), ('split', True), ('full', True)]:
            edit['editor'].update(layout=layout, subtitles=subtitles)
            if layout == 'full':
                edit['editor']['subtitle_style'] = 'clean'
            job = client.post(url + '/export', json={'edit': edit}).json()
            result = wait(client, job['id'])
            assert result['state'] == 'completed', result
            path = get('exports', job['id'])['path']
            metadata = media_info(path)
            assert abs(float(metadata['format']['duration']) - 2.5) < .1
            stream = metadata['streams'][0]
            assert (stream['width'], stream['height']) == (1080, 1920)
            paths[layout, subtitles] = path

        def frame(path, at):
            return subprocess.check_output([
                'ffmpeg', '-v', 'error', '-ss', str(at), '-i', path, '-frames:v', '1',
                '-vf', 'scale=270:480', '-pix_fmt', 'rgb24', '-f', 'rawvideo', 'pipe:1',
            ])

        def subtitle_band(path, at):
            pixels = np.frombuffer(frame(path, at), dtype=np.uint8).reshape(480, 270, 3)
            return pixels[380:435, :, :]

        def yellow_subtitle_pixels(path, at):
            red, green, blue = subtitle_band(path, at).transpose(2, 0, 1)
            return np.count_nonzero((red > 180) & (green > 140) & (blue < 110))

        # The solid red and blue source contains no yellow pixels.
        assert yellow_subtitle_pixels(paths['split', False], .5) == 0
        assert yellow_subtitle_pixels(paths['split', True], .5) > 20
        assert yellow_subtitle_pixels(paths['split', True], 1.9) == 0
        assert np.count_nonzero(np.all(subtitle_band(paths['full', True], .5) > 180, axis=2)) > 20
        restored = client.put(url + '/editor', json={**edit, 'start': 1}).json()
        assert restored['captions'] == [{'start': 1, 'end': 3, 'text': 'Corrected caption'}]
        edit['editor'].update(layout='split', subtitles=False, subtitle_style='bold')
        before = client.put(url + '/editor', json=edit).json()
        post = {'description': 'Updated hook', 'hashtags': '#Clip #FinalAttempt'}
        saved = client.put(url + '/post-text', json=post).json()
        assert saved['editor'] == {**before['editor'], 'post': post}
        assert saved['revision'] == before['revision']
        assert saved['captions'] == before['captions']
        reopened = next(c for c in client.get('/api/workspace').json()['clips'] if c['id'] == saved['id'])
        assert reopened['editor']['post'] == post
        client.put(url + '/details', json={'title': 'Final Kickflip / 東京', 'overview': 'A final attempt.'})

        prior = next(row for row in all_rows('exports') if row.get('path') == paths['split', False])
        # Reuse a portrait export from the editor, including records from before render keys.
        prior.pop('render_key')
        put('exports', prior)
        prior_job = get('jobs', prior['id'])
        prior_job.pop('render_key')
        put('jobs', prior_job)
        starting_count = len(all_rows('exports'))
        prepare_url = url + '/export?tiktok=true'
        status_url = url + '/tiktok-export'
        assert client.get(status_url).json() == {'state': 'completed', 'export_id': prior['id']}
        for _ in range(2):
            reused = client.post(prepare_url, json={}).json()
            assert reused['id'] == prior['id'] and reused['state'] == 'completed'
        assert len(all_rows('exports')) == starting_count
        download_url = f'/api/exports/{prior["id"]}/download'
        assert 'Final Kickflip - 東京.mp4' in unquote(client.get(download_url).headers['content-disposition'])

        def prepare_updated():
            assert client.get(status_url).json() == {'state': 'idle'}
            job = client.post(prepare_url, json={}).json()
            assert client.post(prepare_url, json={}).json()['id'] == job['id']
            assert wait(client, job['id'])['state'] == 'completed'
            assert client.get(status_url).json() == {'state': 'completed', 'export_id': job['id']}
            return get('exports', job['id'])

        edit['end'] = 5.5
        client.put(url + '/editor', json=edit)
        trimmed = prepare_updated()
        assert abs(trimmed['metadata']['duration'] - 3) < .1

        edit['editor']['facecam'] = {'x': .5, 'y': 0, 'width': .5, 'height': 1}
        client.put(url + '/editor', json=edit)
        reframed = prepare_updated()
        before_pixels = np.frombuffer(frame(trimmed['path'], .5), dtype=np.uint8).reshape(480, 270, 3)
        after_pixels = np.frombuffer(frame(reframed['path'], .5), dtype=np.uint8).reshape(480, 270, 3)
        assert before_pixels[120, 135, 0] > 200 and after_pixels[120, 135, 2] > 200

        edit['editor']['subtitles'] = True
        client.put(url + '/editor', json=edit)
        captioned = prepare_updated()
        assert yellow_subtitle_pixels(reframed['path'], .5) == 0
        assert yellow_subtitle_pixels(captioned['path'], .5) > 20
        assert (captioned['metadata']['width'], captioned['metadata']['height']) == (1080, 1920)
        assert len(all_rows('exports')) == starting_count + 3
        assert all(Path(path).is_file() for path in paths.values())


def test_generation_changes_order_with_clip_type(tmp_path, monkeypatch):
    path = tmp_path / 'rank.mp4'
    fixture(path, audio=False)
    monkeypatch.setattr(main, 'model_ready', lambda root: True)
    monkeypatch.setattr(main, 'judge', lambda *args: {})
    monkeypatch.setattr(main, 'cached_signal', lambda *args: [0, 4, 4, 0, 0, 0, 0, 4, 4, 0, 0, 0])
    steps = []

    def draft(ask, transcript, visual, *, game, frames):
        assert 'screen_text' in visual or visual['face_frames'] == 1
        assert game == 'GTA 6' and frames == []
        return {'title': 'Sample moment', 'overview': 'The clip captures a distinct event.'}

    monkeypatch.setattr(main, 'describe_clip', draft)
    jobs = []

    def write_tweet(ask, *, transcript, scene, note, previous, recent, game, tone, descriptions):
        from app.context import SharedTweet

        assert {'Sample moment', 'The clip captures a distinct event.'} <= set(descriptions)
        current = get('jobs', jobs[-1])
        assert current['state'] == 'describing and writing clip tweets'
        steps.append(current['step'])
        assert ask.deadline - time.monotonic() <= main.AUTO_TWEET_DEADLINE_SECONDS
        assert scene == 'The clip captures a distinct event.'
        assert (tone, game) == ('hype', 'GTA 6')
        if recent:
            assert len(recent) == 1 and '#' not in recent[0]
        if 'prank' in transcript:
            return SharedTweet(description='That prank deserves its own laugh track!', hashtags='#GTA6 #Comedy')
        return SharedTweet(description='Respawn just filed a clutch comeback request!', hashtags='#GTA6 #Clutch')

    monkeypatch.setattr(main, 'draft_tweet', write_tweet)

    def tracks(video, candidates, jid):
        return {index: [{'start': 0, 'end': 1, 'text': 'That prank was hilarious!' if clip['event'] < 5
                         else 'The squad can still respawn for a clutch round.'}]
                for index, clip in enumerate(candidates)}

    def visual(video, candidate, region, detector, read_text, jid):
        return {'face_frames': 1} if candidate['event'] < 5 else {'screen_text': 'ROUND WON'}

    monkeypatch.setattr(main, 'transcribe_candidates', tracks)
    monkeypatch.setattr(main, 'read_visual_context', visual)
    with TestClient(app) as client:
        from io import BytesIO
        from PIL import Image
        avatar = BytesIO()
        Image.new('RGB', (100, 100), '#ed2030').save(avatar, format='PNG')
        branding = client.put('/api/branding/clipfrenzy/avatar', files={'file': ('avatar.png', avatar.getvalue())})
        assert branding.status_code == 200
        avatar_id = branding.json()['avatar_id']
        assert client.get('/api/workspace').json()['avatar_id'] == avatar_id
        with path.open('rb') as source:
            upload = client.post('/api/videos', files={'file': ('rank.mp4', source)}).json()
        assert wait(client, upload['id'])['state'] == 'completed'
        url = f'/api/videos/{upload["video_id"]}'
        still = client.get(url + '/still?time=2')
        assert still.headers['content-type'] == 'image/jpeg' and still.content.startswith(b'\xff\xd8')
        assert client.get(url + '/still?time=-1').status_code == 422
        for clip_type, expected in [('funny', 'prank'), ('gameplay', 'clutch')]:
            job = client.post(url + '/analyze', json={
                'clip_type': clip_type, 'tweet_tone': 'hype', 'count': 2, 'min_length': 2, 'max_length': 3,
                'before': 1, 'after': 2, 'sensitivity': 1,
                'audio_weight': 0, 'chat_weight': 1,
                'region': {'x': .5, 'y': 0, 'width': .5, 'height': 1},
            }).json()
            jobs.append(job['id'])
            finished = wait(client, job['id'])
            assert finished['state'] == 'completed' and finished['result_count'] == 2
            clips = [c for c in client.get('/api/workspace').json()['clips'] if c.get('job_id') == job['id']]
            assert len(clips) == 2 and all(c['clip_type'] == clip_type and c['transcribed'] for c in clips)
            assert all(c['game'] == 'GTA 6' for c in clips)
            assert expected in clips[0]['captions'][0]['text']
            for clip in clips:
                post = clip['suggested_post']['post']
                assert clip['editor']['hook'] == f"{post['description']}\n{post['hashtags']}"
                assert clip['editor']['tweet_tone'] == 'hype'
                assert len(clip['editor']['hook']) <= 140
            assert expected in clips[0]['suggested_post']['post']['description']
            assert clips[0]['title'] == 'Sample moment'
            assert clips[0]['overview'] == 'The clip captures a distinct event.'
            assert steps[-2:] == [{'current': 1, 'total': 2}, {'current': 2, 'total': 2}]
            assert all(clip['editor']['layout'] == 'clipfrenzy' for clip in clips)
            assert clips[0]['editor']['hook'] != clips[1]['editor']['hook']
            if clip_type == 'funny':
                frames = []
                for index, clip in enumerate(clips):
                    media_url = f'/api/clips/{clip["id"]}'
                    editor = clip['editor'].copy()
                    assert editor['quote'] in [cue['text'] for cue in clip['captions']]
                    editor['show_quote'] = True
                    if index == 1:
                        editor['profile_position'] = {'x': 530, 'y': 140}
                        editor['hook_position'] = {'x': 132, 'y': 350}
                        editor['hook'] = ('The teammates turn the final second into an overtime win '
                                          'after their last player survives a clutch round with the squad.')
                    saved = client.put(media_url + '/editor', json={'start': clip['start'], 'end': clip['end'], 'editor': editor})
                    assert saved.status_code == 200 and saved.json()['editor'] == editor
                    reopened = next(item for item in client.get('/api/workspace').json()['clips']
                                    if item['id'] == clip['id'])
                    assert reopened['editor'] == editor
                    assert reopened['title'] == 'Sample moment'
                    poster = client.get(media_url + '/card-media/poster.jpg')
                    assert poster.status_code == 200 and Image.open(BytesIO(poster.content)).size == (360, 640)
                    job = client.post(media_url + '/export?tiktok=true', json={}).json()
                    assert job['options']['editor']['brand']['avatar_id'] == avatar_id
                    assert job['options']['editor']['brand']['quote'] == editor['quote']
                    counts = job['options']['editor']['brand']['engagement']
                    assert counts == main.decorative_counts(clip['id'])
                    for key, limit in (('comments', (1, 10)), ('retweets', (1, 10)),
                                       ('likes', (10, 100)), ('bookmarks', (1, 15))):
                        assert limit[0] <= counts[key] <= limit[1]
                    stats = client.get('/api/branding/clipfrenzy/header', params={'part': 'engagement', 'clip_id': clip['id']})
                    assert stats.status_code == 200 and Image.open(BytesIO(stats.content)).size == (936, 88)
                    metadata = job['options']['editor']['brand']['post_metadata']
                    assert metadata == main.decorative_metadata(clip['id'])
                    assert 1000 <= metadata['views'] <= 5000
                    assert wait(client, job['id'])['state'] == 'completed'
                    output = get('exports', job['id'])['path']
                    stream = media_info(output)['streams'][0]
                    assert (stream['width'], stream['height']) == (1080, 1920)
                    raw = subprocess.check_output(['ffmpeg', '-v', 'error', '-i', output, '-frames:v', '1',
                                                   '-pix_fmt', 'rgb24', '-f', 'rawvideo', 'pipe:1'])
                    frame = np.frombuffer(raw, dtype=np.uint8).reshape(1920, 1080, 3)
                    frames.append(frame)
                    profile = editor['profile_position']
                    hook = editor['hook_position']
                    for x, y, height, width in (
                        (profile['x'] + 139, profile['y'], 116, 261),
                        (hook['x'], hook['y'], 108, 936),
                        (hook['x'], hook['y'] + 122, 64, 936),
                    ):
                        assert np.all(frame[y:y + height, x:x + width] > 160, axis=2).sum() > 180
                    frame_top = min(profile['y'], hook['y']) - 28
                    frame_left = min(profile['x'], hook['x']) - 28
                    np.testing.assert_allclose(frame[frame_top + 1, frame_left + 45], (65, 65, 65), atol=8)
                    np.testing.assert_allclose(frame[frame_top + 10, frame_left + 45], (24, 24, 24), atol=8)
                    frame_right = min(1080, hook['x'] + 936 + 28)
                    follow_x = frame_right - 28 - 144
                    if profile['x'] + 400 + 28 > follow_x:
                        follow_x = frame_left + 28
                    np.testing.assert_allclose(frame[profile['y'] + 50, follow_x + 25], (187, 164, 240), atol=12)
                    footer_y = max(profile['y'] + 116, hook['y'] + 186) + 14
                    row = frame[footer_y:footer_y + 38, frame_left + 28:frame_left + 660].astype(float)
                    assert np.sum(np.all(abs(row - (187, 170, 204)) < 22, axis=2)) > 100
                    footer = frame[footer_y + 50:footer_y + 87]
                    for x in range(frame_left + 28, frame_left + 28 + 4 * 234, 234):
                        samples = footer[:, x:x + 78].astype(float)
                        assert np.sum(np.all(abs(samples - (201, 184, 225)) < 22, axis=2)) > 25
                    # The 16:9 footage ends at y=1326 after even-pixel scaling.
                    # The subtitle should be centered in the black area below it.
                    center = (1326 + 1920) // 2
                    assert job['options']['editor']['subtitle_center'] == center
                    assert client.get('/api/workspace').json()['videos'][0]['clipfrenzy_subtitle_center'] == center
                    rows, columns = np.where(np.all(frame[1326:1920] > 160, axis=2))
                    assert len(rows) > 180
                    assert abs(1326 + (rows.min() + rows.max()) / 2 - center) < 12
                    assert abs((columns.min() + columns.max()) / 2 - 540) < 12
                assert np.abs(frames[0][260:360, 80:180].astype(float) -
                              frames[1][148:248, 538:638]).mean() < 2
                assert np.all(frames[1][260:360, 80:99] < 32)
                assert not np.array_equal(frames[0][410:570], frames[1][410:570])
            clip_url = f'/api/clips/{clips[0]["id"]}'
            before_details = get('clips', clips[0]['id'])
            edited = client.put(clip_url + '/details', json={
                'title': 'My specific title', 'overview': 'My revised overview.',
            }).json()
            assert edited['gallery_title'] == 'My specific title'
            assert edited['editor']['hook'] == before_details['editor']['hook']
            assert edited['revision'] == before_details['revision']
            assert client.post(clip_url + '/suggested-post').json() == clips[0]['suggested_post']
            reopened = next(c for c in client.get('/api/workspace').json()['clips'] if c['id'] == edited['id'])
            assert reopened['title'] == edited['gallery_title'] and reopened['overview'] == 'My revised overview.'


def test_draft_uses_full_evidence_and_discards_dialogue_tags(monkeypatch):
    from app import context

    transcript = 'Hello everyone. The skateboard breaks as she lands on the final attempt.'
    note = 'The skateboarder lands a kickflip but the board breaks in two.'
    pending = context.DraftResult(
        hook='Her last kickflip lands, but the board leaves in two pieces.',
        topics=['#SkateboardingClips', '#KickflipFail', '#fyp', '#hello'],
    )

    def respond(prompt, schema, images):
        assert transcript in prompt and note in prompt and schema is context.DraftResult
        return pending

    fake_model(monkeypatch, respond)
    client = TestClient(app)
    assert client.post('/api/post-draft', json={'transcript': 'Oh!', 'note': ''}).json() == {'status': 'needs_note'}
    result = client.post('/api/post-draft', json={'transcript': transcript, 'note': note}).json()
    assert result == {'status': 'ready', 'post': {
        'description': pending.hook, 'hashtags': '#SkateboardingClips #KickflipFail',
    }}


def test_legacy_tiktok_draft_backfill_keeps_manual_caption(monkeypatch):
    init_db()
    monkeypatch.setattr(main, 'model_ready', lambda root: False)
    title = '16-Year-Old Wins $3 Million in Fortnite'
    overview = 'A report about a teenager winning $3 million in a Fortnite tournament leaves the streamer in disbelief.'
    clip = put('clips', {
        'id': 'legacy-fortnite', 'video_id': 'legacy-source', 'start': 10, 'end': 40,
        'captions': [{'start': 0, 'end': 2, 'text': 'He was 16 when he won three million?'}],
        'revision': 0, 'title': title, 'overview': overview,
        'suggested_post': {'status': 'needs_note', 'title': title, 'overview': overview},
    })
    with TestClient(app) as client:
        url = f'/api/clips/{clip["id"]}'
        result = client.post(url + '/suggested-post', json={}).json()
        assert result['status'] == 'ready'
        assert result['post']['description'] == overview
        assert '#Fortnite' in result['post']['hashtags']
        assert get('clips', clip['id'])['suggested_post'] == result
        edited = {'description': 'My edited Fortnite caption.', 'hashtags': '#MyTag'}
        assert client.put(url + '/post-text', json=edited).status_code == 200
        assert client.post(url + '/suggested-post', json={'retry': True}).json()['post'] == edited
        assert get('clips', clip['id'])['editor']['post'] == edited


def test_generated_post_uses_details_and_distinguishes_failure(monkeypatch):
    monkeypatch.setattr(main, 'model_ready', lambda root: True)
    overview = 'The streamer reacts to a Fortnite player winning three million dollars in a tournament.'
    monkeypatch.setattr(main, 'draft_post', lambda *args, **kwargs: {
        'title': 'A Fortnite Tournament Win',
        'overview': overview,
    })
    result = main.suggested_post([{'text': 'He was sixteen?'}], visual={'screen_text': 'Fortnite'})
    assert result['status'] == 'ready'
    assert result['post']['description'] == overview
    assert '#Fortnite' in result['post']['hashtags']
    other = main.suggested_post([], details={
        'title': 'Potters Fire A Clay Kiln',
        'overview': 'The potters watch the clay kiln heat up for their first firing.',
    })
    assert other['status'] == 'ready' and other['post']['hashtags'] == '#PottersFireClay'
    assert main.suggested_post([])['status'] == 'needs_note'

    def fail(*args, **kwargs):
        raise RuntimeError('model unavailable')

    monkeypatch.setattr(main, 'draft_post', fail)
    assert main.suggested_post([{'text': 'The player landed a kickflip.'}])['status'] == 'failed'
    monkeypatch.setattr(main, 'model_ready', lambda root: False)
    known = main.suggested_post([{'text': 'The cops chased him across the whole map in GTA 6.'}], jid='test-job',
                                details={'title': 'The GTA 6 chase across the map',
                                         'overview': 'The clip includes the line “The cops chased him”.'})
    assert known['status'] == 'ready' and known['post']['hashtags'] == '#GTA6'


def test_relocated_media_and_relink_preserve_clips(tmp_path, monkeypatch):
    root = tmp_path / 'Desktop workspace'
    for folder in ('sources', 'cache', 'temp', 'exports'):
        (root / folder).mkdir(parents=True)
    monkeypatch.setattr(main, 'ROOT', root)
    monkeypatch.setattr(main, 'DB', root / 'clipper.sqlite3')
    original = tmp_path / 'original.mp4'
    fixture(original, audio=False)

    with TestClient(app) as client:
        job = client.post('/api/videos', files={'file': ('original.mp4', original.read_bytes())}).json()
        assert wait(client, job['id'])['state'] == 'completed'
        vid = job['video_id']
        url = f'/api/videos/{vid}'
        clips = [client.post(url + '/clips', json={'start': start, 'end': start + 2}).json()
                 for start in (1, 5)]
        video = get('videos', vid)
        preview = main.managed_preview(video)
        video.update(path=f'/old/Downloads/data/sources/{vid}', preview=f'/old/Downloads/data/cache/{vid}.mp4')
        put('videos', video)
        assert client.get(url + '/media', headers={'Range': 'bytes=0-127'}).content == preview.read_bytes()[:128]
        for clip in clips:
            assert client.get(f'/api/clips/{clip["id"]}/card-media/poster.jpg').status_code == 200

    with TestClient(app) as client:
        video = get('videos', vid)
        assert (video['path'], video['preview']) == (f'sources/{vid}', f'cache/{vid}.mp4')
        preview.unlink()
        assert not client.get('/api/workspace').json()['videos'][0]['full_preview']
        params = {'start': 1, 'end': 3, 'full_selection': True}
        first = client.post(url + '/clip-preview', json=params).json()
        assert wait(client, first['id'])['state'] == 'completed'
        main.clip_preview_path(first['id']).unlink()
        assert 'clip_preview' not in client.get('/api/workspace').json()['videos'][0]
        replacement = client.post(url + '/clip-preview', json=params).json()
        assert replacement['id'] != first['id']
        assert wait(client, replacement['id'])['state'] == 'completed'
        assert client.get(url + '/clip-preview/' + replacement['id']).status_code == 200
        main.clip_preview_path(replacement['id']).write_bytes(b'broken cached preview')
        retry = client.post(url + '/clip-preview', json={**params, 'failed_preview_id': replacement['id']}).json()
        assert retry['id'] != replacement['id']
        assert wait(client, retry['id'])['state'] == 'completed'
        assert client.get(url + '/clip-preview/' + retry['id']).status_code == 200
        assert not main.clip_preview_path(replacement['id']).exists()

        main.managed_original(video).unlink()
        assert 'Relink source' in client.get('/api/workspace').json()['videos'][0]['source_error']
        assert client.get(url + '/media').status_code == 410
        short = tmp_path / 'short.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-i', str(original), '-t', '2', '-c', 'copy', str(short)], check=True)
        assert client.put(url + '/source', json={'path': str(short)}).status_code == 422
        assert client.put(url + '/source', json={'path': str(original)}).json() == {'video_id': vid}
        assert not get('videos', vid).get('clip_preview')
        workspace = client.get('/api/workspace').json()
        assert len(workspace['videos']) == 1 and workspace['videos'][0]['id'] == vid
        assert 'source_error' not in workspace['videos'][0]
        assert client.get(url + '/media', headers={'Range': 'bytes=0-127'}).content == original.read_bytes()[:128]
        for clip in clips:
            assert get('clips', clip['id']) == clip
            assert client.get(f'/api/clips/{clip["id"]}/card-media/preview.mp4').status_code == 200
        assert not any(job['kind'] == 'analyze' for job in workspace['jobs'])


def gta_draft_evidence():
    return {
        'transcript': 'Okay I just need to get to the safehouse.\nWhy are there five cop cars behind me?',
        'scene': 'The player drives a stolen sports car while several police cars chase them through Vice City.',
    }


def test_draft_tweet_filters_drafts_and_lets_the_model_pick(monkeypatch):
    from app import context

    monkeypatch.setattr(context, 'random', lambda: .1)

    evidence = gta_draft_evidence()
    copied = 'why are there five cop cars behind me'
    reused = 'Vice City traffic laws are a suggestion apparently'
    calls = []

    def ask(prompt, schema, *, tokens=230, temperature=0, images=()):
        calls.append((schema, temperature))
        data = json.loads(prompt.split('\n', 1)[1])
        if schema is context.TweetDrafts:
            assert data['game'] == 'GTA 6' and data['what_happens'] == evidence['scene']
            assert 'Playfully Jealous' in prompt and 'GTA 6' in prompt
            assert data['already_used'] == [reused]
            return schema(drafts=[
                copied,
                'Vice City traffic laws are optional for this guy',
                '"a five star getaway with zero plan 😂😂😂😂 #fyp"',
                'the safehouse is a myth at this point',
            ], hashtag='Police Chase!')
        assert schema is context.TweetPick
        assert data['drafts'] == {'1': 'a five star getaway with zero plan 😂😂😂', '2': 'the safehouse is a myth at this point'}
        return schema(choice=2)

    post = context.draft_tweet(ask, transcript=evidence['transcript'], scene=evidence['scene'],
                               recent=[reused + '\n#GTA6'], tone='jealous')
    assert post.text == 'the safehouse is a myth at this point\n#GTA6 #PoliceChase'
    assert calls == [(context.TweetDrafts, .8), (context.TweetPick, 0)]


def test_draft_tweet_retries_once_then_reports_nothing(monkeypatch):
    from app import context

    evidence = gta_draft_evidence()
    calls = []

    def ask(prompt, schema, *, tokens=230, temperature=0, images=()):
        calls.append(schema)
        if schema is context.TweetPick:
            assert 'invented heist' in prompt
            return schema(choice=0)
        if len(calls) == 1:
            return schema(drafts=['he totally pulled off the invented heist'], hashtag='')
        # The second round repeats the rejected draft and adds one too short to use.
        return schema(drafts=['he totally pulled off the invented heist', 'lol'], hashtag='')

    assert context.draft_tweet(ask, transcript=evidence['transcript'], scene=evidence['scene']) is None
    assert calls == [context.TweetDrafts, context.TweetPick, context.TweetDrafts]
    assert context.draft_tweet(ask, transcript='Uh. Wow. Okay.') is None
    assert len(calls) == 3


def test_tweet_rejects_copied_title_or_overview_but_allows_shared_details(monkeypatch):
    from app import context

    title = 'Lamar Jumps the Pier to Escape the Cops'
    overview = ('Lamar drives a sports car off the pier while police cars brake at the edge. '
                'The car lands in the water and the wanted level drops.')
    descriptions = (title, overview)
    copies = [
        'lamar jumps the pier to escape the cops',                    # the title, verbatim
        'Lamar jumps the pier to escape cops',                        # the title, lightly edited
        'lamar drives a sports car off the pier while police brake',  # most of an overview sentence
        'the car lands in the water and the wanted level drops 😂',   # a whole overview sentence
    ]
    reuses = [
        'lamar really said the pier is a valid getaway route 😂',     # shares a name and a detail
        'the cops braking at the edge like they forgot cars swim',    # shares a few words
        'wanted level gone the second that sports car hit water',     # shares specific details
    ]
    for line in copies:
        assert context.copies_description(line, descriptions), line
    for line in reuses:
        assert not context.copies_description(line, descriptions), line

    # In drafting, copies are dropped before the pick and a detail-sharing draft can win.
    monkeypatch.setattr(context, 'random', lambda: .99)

    def ask(prompt, schema, *, tokens=230, temperature=0, images=()):
        if schema is context.TweetDrafts:
            return schema(drafts=[*copies[1:], reuses[0]], hashtag='')
        assert json.loads(prompt.split('\n', 1)[1])['drafts'] == {'1': reuses[0]}
        return schema(choice=1)

    post = context.draft_tweet(ask, transcript='', scene=overview, descriptions=(title,))
    assert post.text == reuses[0] + '\n#GTA6'


def test_tweet_hashtags_lead_with_the_game_and_fit_140_characters(monkeypatch):
    from app import context

    monkeypatch.setattr(context, 'random', lambda: .1)

    assert context.game_hashtag('GTA 6') == '#GTA6'
    assert context.game_hashtag('Grand Theft Auto VI') == '#GrandTheftAutoVI'
    assert context.game_hashtag('') == ''
    assert context.build_tweet('cops said not today', 'GTA 6', '#fyp').hashtags == '#GTA6'
    assert context.build_tweet('cops said not today', 'GTA 6', 'gta6').hashtags == '#GTA6'
    assert context.build_tweet('cops said not today', '', 'WantedLevel').hashtags == '#WantedLevel'
    assert context.build_tweet('cops said not today', '', '').hashtags == '#Gaming'
    long_line = 'x' * 125
    assert context.build_tweet(long_line, 'GTA 6', 'PoliceChase').hashtags == '#GTA6'
    assert context.build_tweet('cops said not today', 'GTA 6', 'tAlK').hashtags == '#GTA6'
    assert not context.usable_tweet('two words', '')
    assert not context.usable_tweet('the cops said not today again', '', ['The cops said not today\n#GTA6'])


@pytest.mark.parametrize(('draw', 'tags'), [(.199, '#GTA6 #PoliceChase'), (.2, '#GTA6'), (.99, '#GTA6')])
def test_tweet_style_uses_one_hashtag_80_percent_of_the_time(monkeypatch, draw, tags):
    from app import context

    monkeypatch.setattr(context, 'random', lambda: draw)
    assert context.build_tweet('the cops really said not today', 'GTA 6', 'PoliceChase').hashtags == tags
    # Only one relevant tag: the 20% draw can't invent a second.
    assert context.build_tweet('the cops really said not today', 'GTA 6', '#fyp').hashtags == '#GTA6'


def test_tweet_style_keeps_up_to_three_fitting_emojis():
    from app import context

    assert context.clean_tweet('he really tried that 😂🤣😂🤣') == 'he really tried that 😂🤣😂'
    # Only the reaction set is kept; other emojis are dropped.
    assert context.clean_tweet('wasted by a mailbox 💀😭🙃😅') == 'wasted by a mailbox 😅'
    assert context.REACTION_EMOJIS == '😂🤣😅😳🔥'
    prompt = context.TWEET_PROMPT
    assert 'zero to three emojis only where they fit' in prompt and 'Prefer 😂 or 🤣' in prompt


def test_model_calls_for_one_tweet_share_one_deadline(monkeypatch):
    from app import context

    deadlines = []

    def complete(content, schema, *, tokens, temperature, deadline, check):
        deadlines.append(deadline)
        if schema['title'] == 'TweetDrafts':
            return {'drafts': ['the safehouse is a myth at this point'], 'hashtag': ''}
        return {'choice': 1}

    monkeypatch.setattr(main.LLM, 'complete', complete)
    ask = main.model_call(None, 90)
    assert context.draft_tweet(ask, transcript='', scene='A police chase ends at the docks.')
    assert len(deadlines) == 2 and set(deadlines) == {ask.deadline}

    def slow(*args, **kwargs):
        raise TimeoutError('out of time')

    monkeypatch.setattr(main.LLM, 'complete', slow)
    with pytest.raises(main.LocalProcessingTimeout):
        main.model_call(None, 90)('prompt', context.TweetPick)


def test_clip_tweet_reports_missing_model_timeout_and_thin_context(monkeypatch):
    from app.context import SharedTweet

    monkeypatch.setattr(main.LLM, 'sees_images', lambda: False)
    monkeypatch.setattr(main, 'model_ready', lambda root=None: False)
    missing = main.draft_clip_tweet({}, 'The cops are right behind me.', None)
    assert not missing.text and 'isn’t installed' in missing.issue

    calls = fake_model(monkeypatch, lambda *args: pytest.fail('draft_tweet is mocked'))
    seen = []

    def write(ask, **kwargs):
        seen.append({**kwargs, 'seconds': round(ask.deadline - time.monotonic())})
        if 'timeout' in kwargs['transcript']:
            raise main.LocalProcessingTimeout('Timed out')
        if 'broken' in kwargs['transcript']:
            raise RuntimeError('The local model did not return a usable result.')
        return SharedTweet(description='the safehouse is a myth at this point', hashtags='#GTA6')

    monkeypatch.setattr(main, 'draft_tweet', write)
    clip = {'overview': 'The player escapes the police by jumping a car off a pier.', 'game': 'GTA 6'}
    draft = main.draft_clip_tweet(clip, 'Watch this jump.', None, previous='old tweet\n#GTA6',
                                  recent=['another one\n#GTA6 #Chase'], tone='dry', automatic=True)
    assert draft.text == 'the safehouse is a myth at this point\n#GTA6'
    assert seen[0]['scene'] == clip['overview'] and seen[0]['tone'] == 'dry' and seen[0]['game'] == 'GTA 6'
    assert seen[0]['previous'] == 'old tweet' and seen[0]['recent'] == ['another one']
    assert seen[0]['seconds'] == main.AUTO_TWEET_DEADLINE_SECONDS == 75

    cue = 'The getaway driver forgot to bring the timeout car.'
    timed_out = main.draft_clip_tweet({'overview': 'The clip centers on a peak where audio rises.'}, cue, None)
    assert not timed_out.text and 'ran out of time' in timed_out.issue
    assert timed_out.suggested_post()['tweet_cue'] == cue
    assert seen[1]['seconds'] == main.TWEET_DEADLINE_SECONDS == 90

    broken = main.draft_clip_tweet({}, 'The broken getaway car rolls into the bay.', None)
    assert not broken.text and 'couldn’t return a usable draft' in broken.issue

    thin = main.draft_clip_tweet({'overview': 'The clip centers on a peak where the audio rises.'},
                                 'Oh. Yeah, okay. Wow.', None)
    assert thin.issue == main.TWEET_NEEDS_CONTEXT and 'tweet_cue' not in thin.suggested_post()
    assert len(seen) == 3 and calls == []


def test_clip_tweet_describes_frames_when_the_overview_is_missing(tmp_path, monkeypatch):
    from app import context
    from app.context import SharedTweet

    monkeypatch.setattr(main, 'ROOT', tmp_path)
    (tmp_path / 'cache').mkdir()
    monkeypatch.setattr(main.LLM, 'sees_images', lambda: True)
    monkeypatch.setattr(main, 'source_video', lambda ident: {'id': ident, 'path': 'unused'})
    frames = []

    def clip_frames(video, start, end, jid=None, count=main.SCENE_FRAMES):
        frames.append((start, end))
        return [b'frame-1', b'frame-2']

    monkeypatch.setattr(main, 'clip_frames', clip_frames)

    def respond(prompt, schema, images):
        assert schema is context.ClipOverview and images == [b'frame-1', b'frame-2']
        assert '2 frames' in prompt and 'GTA 6' in prompt
        return {'title': 'Pier jump escape', 'overview': 'A sports car flies off the pier as police cars brake.'}

    calls = fake_model(monkeypatch, respond)
    scenes = []

    def write(ask, **kwargs):
        scenes.append(kwargs['scene'])
        return SharedTweet(description='the pier was the getaway plan all along', hashtags='#GTA6')

    monkeypatch.setattr(main, 'draft_tweet', write)
    clip = {'video_id': 'source', 'start': 3, 'end': 9,
            'overview': 'The clip centers on a peak where the audio rises.'}
    assert main.draft_clip_tweet(clip, '', None).text
    assert main.draft_clip_tweet(clip, '', None).text
    assert main.draft_clip_tweet(clip, '', None, bounds=(4, 8)).text
    assert scenes == ['A sports car flies off the pier as police cars brake.'] * 3
    # The saved selection is described once and cached. A pending trim is described from its own frames.
    assert frames == [(3, 9), (4, 8)] and len(calls) == 2


def test_backfill_saved_tweet_and_block_empty_clipfrenzy_exports(tmp_path, monkeypatch):
    monkeypatch.setattr(main, 'DB', tmp_path / 'backfill.sqlite3')
    init_db()
    put('videos', {'id': 'source', 'duration': 20, 'path': 'sources/source', 'width': 320, 'height': 180})
    editor = main.EditorSettings(layout='clipfrenzy', note="The player is crouching so they don't see her.").model_dump()
    clip = {'video_id': 'source', 'job_id': 'batch', 'start': 1, 'end': 5, 'revision': 1,
            'gallery_title': 'A separate gallery title', 'captions': []}
    put('clips', {**clip, 'id': 'blank', 'editor': editor})
    edited = put('clips', {**clip, 'id': 'edited', 'editor': {**editor, 'hook': 'My edited reaction'}})
    put('clips', {**clip, 'id': 'no-context', 'editor': {**editor, 'note': ''}})
    put('clips', {**clip, 'id': 'legacy', 'captions': [{'start': 0, 'end': 2, 'text': "It has an alarm. You gotta test it."}]})
    with main.connect() as db:
        db.execute('PRAGMA user_version=0')

    with TestClient(app) as client:
        blank = get('clips', 'blank')
        assert blank['editor']['hook'] == '' and blank['revision'] == 1
        assert get('clips', 'edited') == edited
        legacy = get('clips', 'legacy')
        assert legacy['editor']['layout'] == 'clipfrenzy' and legacy['editor']['hook'] == ''
        assert legacy['revision'] == 2
        url = '/api/clips/no-context'
        assert client.get(url + '/tiktok-export').json()['state'] == 'blocked'
        for suffix, options in [('', {'edit': {'start': 1, 'end': 5, 'editor': {'layout': 'clipfrenzy'}}}),
                                ('?tiktok=true', {})]:
            response = client.post(url + '/export' + suffix, json=options)
            assert response.status_code == 422 and 'Add an on-video tweet' in response.json()['detail']
        assert get('clips', 'no-context')['revision'] == 1
        assert client.put('/api/clips/blank/details', json={'hook': ''}).status_code == 200
    with TestClient(app):
        assert get('clips', 'blank')['editor']['hook'] == ''


@pytest.mark.parametrize('count', [1, 30])
def test_generation_drafts_every_clip_without_reusing_reactions(tmp_path, monkeypatch, count):
    from app import context

    root = tmp_path / 'workspace'
    monkeypatch.setattr(main, 'ROOT', root)
    monkeypatch.setattr(main, 'DB', root / 'clipper.sqlite3')
    fake_model(monkeypatch, lambda *args: pytest.fail('describe_clip and draft_tweet are mocked'))
    monkeypatch.setattr(main.LLM, 'sees_images', lambda: False)
    monkeypatch.setattr(main, 'describe_clip', lambda ask, transcript, visual, **kwargs: {
        'title': 'Hiding from the cops', 'overview': 'The player crouches behind a car while police search the lot.'})
    observed = []
    draft = main.draft_clip_tweet
    seen_recent = []

    def write(ask, *, recent, **kwargs):
        seen_recent.append(list(recent))
        return context.SharedTweet(description=f'stealth attempt number {len(seen_recent)} went perfectly',
                                   hashtags='#GTA6')

    monkeypatch.setattr(main, 'draft_tweet', write)

    def draft_reaction(clip, transcript, visual, **kwargs):
        assert kwargs['automatic'] is True
        observed.append(transcript)
        return draft(clip, transcript, visual, **kwargs)

    def saved_candidates(video, settings, audio, chat, job_id):
        return [dict(start=i * 10, end=i * 10 + 5, event=i * 10 + 2, score=1, reasons=['Audio peak'],
                     transcript=[{'start': 0, 'end': 3, 'text': "I'm ducking down so they don't see me."}],
                     has_transcript=True, visual={}) for i in range(settings['count'])], None

    monkeypatch.setattr(main, 'draft_clip_tweet', draft_reaction)
    monkeypatch.setattr(main, 'rank_candidates', saved_candidates)
    monkeypatch.setattr(main, 'render_card_media', lambda *args: None)
    with TestClient(app) as client:
        put('videos', {'id': 'source', 'duration': 300, 'ready': True, 'audio': False})
        (root / 'sources' / 'source').touch()
        job = client.post('/api/videos/source/analyze', json={'count': count}).json()
        assert wait(client, job['id'])['result_count'] == count
        clips = [clip for clip in all_rows('clips') if clip['job_id'] == job['id']]
        assert len(observed) == len(clips) == count
        hooks = [clip['editor']['hook'] for clip in clips]
        assert len(set(hooks)) == count and all(hook.endswith('\n#GTA6') for hook in hooks)
        # Each draft sees every earlier tweet from the batch, without hashtags.
        assert [len(recent) for recent in seen_recent] == list(range(count))
        assert all('#' not in line for recent in seen_recent for line in recent)
        assert all(clip['editor']['tweet_tone'] == 'witty' for clip in clips)
        assert all(clip['gallery_title'] == 'Hiding from the cops' for clip in clips)


def test_tweet_moment_keeps_the_following_caption_when_dialogue_spans_cues():
    from app.context import tweet_moment

    overview = 'The speaker suggested a walk with Lacey. The screen shows a talking face.'
    transcript = 'They go over the weekend schedule.\nI tried telling Lacey, I’m like,\nDo you want to go for a walk?\nHe said he was good.\nThey discuss next week.'
    moment, excerpt = tweet_moment(overview, '', transcript)
    assert moment == 'The speaker suggested a walk with Lacey.'
    assert 'He said he was good.' in excerpt
    assert 'They discuss next week.' not in excerpt


def test_tweet_editing_cue_prefers_a_sentence_supported_by_the_overview():
    from app.context import tweet_moment

    overview = 'An old clip prompts the streamer to roast his own look. He also says he tried calling an old friend.'
    transcript = 'I was so ugly.\nStay over. No don’t on this dream of the year\nThanks, man. I tried calling him.'
    assert tweet_moment(overview, '', transcript, cue_only=True)[1] == 'I tried calling him.'


def test_retry_missing_tweets_drafts_with_the_model_and_preserves_manual_fields(tmp_path, monkeypatch):
    from app import context

    monkeypatch.setattr(main, 'ROOT', tmp_path)
    monkeypatch.setattr(main, 'DB', tmp_path / 'clipper.sqlite3')
    monkeypatch.setattr(main.LLM, 'sees_images', lambda: False)
    fake_model(monkeypatch, lambda *args: pytest.fail('draft_tweet is mocked'))
    body = 'that controller never stood a chance'
    monkeypatch.setattr(main, 'draft_tweet', lambda ask, **kwargs: context.SharedTweet(
        description=body, hashtags='#GTA6'))
    manual_post = {'description': 'My caption', 'hashtags': '#Manual'}
    editor = main.EditorSettings(layout='clipfrenzy', post=manual_post).model_dump()
    base = {'video_id': 'source', 'start': 0, 'end': 5, 'revision': 2, 'editor': editor,
            'captions': [{'start': 0, 'end': 2, 'text': 'I just dropped my controller.'}]}
    with TestClient(app) as client:
        put('videos', {'id': 'source'})
        put('clips', {**base, 'id': 'failed', 'review_status': 'skipped',
                      'suggested_post': main.ClipTweetDraft(issue='Earlier failure').suggested_post()})
        untouched = [
            put('clips', {**base, 'id': 'manual', 'editor': {**editor, 'hook': 'I wrote this tweet.'}}),
            put('clips', {**base, 'id': 'cleared', 'hook_edited': True, 'review_status': 'kept'}),
            put('clips', {**base, 'id': 'thin', 'captions': []}),
            put('clips', {**base, 'id': 'other-source', 'video_id': 'elsewhere'}),
            put('clips', {**base, 'id': 'other-layout', 'editor': {**editor, 'layout': 'full'}}),
        ]
        url = '/api/videos/source/retry-missing-tweets'
        assert client.post(url).json() == {'filled': 1, 'remaining': 1}
        updated = get('clips', 'failed')
        assert updated['editor']['hook'] == body + '\n#GTA6'
        assert updated['editor']['post'] == manual_post
        assert updated['suggested_post']['post'] == {'description': body, 'hashtags': '#GTA6'}
        assert updated['revision'] == 3 and updated['review_status'] == 'skipped'
        assert client.post(url).json() == {'filled': 0, 'remaining': 1}
        assert get('clips', 'failed') == updated
        assert [get('clips', clip['id']) for clip in untouched] == untouched


def test_shared_tweet_backfill_and_regeneration_preserve_manual_fields(tmp_path, monkeypatch):
    from app.context import SharedTweet

    overview = 'The skateboard snaps right after the skater lands a kickflip.'
    draft = SharedTweet(description='That kickflip asked too much of one skateboard.', hashtags='#Skateboarding #Kickflip')
    regenerated = SharedTweet(description='The kickflip made it all the way to the snap!', hashtags='#Skateboarding #Kickflip')
    manual_caption = {'description': 'My saved caption', 'hashtags': '#Personal'}
    requests = []

    def generate(clip, transcript, visual, *, tone, **kwargs):
        requests.append((main.saved_overview(clip), tone))
        return main.ClipTweetDraft(post=regenerated if tone == 'hype' else draft)

    monkeypatch.setattr(main, 'draft_clip_tweet', generate)
    monkeypatch.setattr(main, 'ROOT', tmp_path)
    monkeypatch.setattr(main, 'DB', tmp_path / 'clipper.sqlite3')
    monkeypatch.setattr(main, 'model_ready', lambda root: False)
    with TestClient(app) as client:
        put('videos', {'id': 'source', 'duration': 20})
        editor = main.EditorSettings(layout='clipfrenzy', hook='My saved tweet', post=manual_caption).model_dump()
        url = '/api/clips/clip'
        put('clips', {'id': 'clip', 'video_id': 'source', 'start': 2, 'end': 4, 'revision': 0,
                      'suggested_post': {'overview': overview}, 'captions': [], 'editor': editor})
        assert client.post(url + '/suggested-post').json()['post'] == manual_caption
        cached = get('clips', 'clip')
        assert cached['editor'] == editor
        assert cached['overview'] == overview
        assert cached['suggested_post']['post'] == draft.model_dump()
        request = {'start': 2, 'end': 4, 'editor': editor, 'tone': 'hype'}
        response = client.post(url + '/video-tweet', json=request)
        assert response.json() == {'tweet': regenerated.text, 'post': regenerated.model_dump()}
        assert get('clips', 'clip') == cached
        assert requests == [(overview, 'witty'), (overview, 'hype')]
        saved = client.put(url + '/editor', json={**request, 'editor': {
            **editor, 'hook': regenerated.text, 'tweet_tone': 'hype',
        }, 'tweet_draft': response.json()['post']}).json()
        assert saved['editor']['post'] == manual_caption
        assert saved['editor']['hook'] == regenerated.text
        assert saved['suggested_post']['post'] == regenerated.model_dump()
        manual_hook = 'One last caption-independent edit'
        assert client.put(url + '/details', json={'hook': manual_hook}).status_code == 200
        editor_with_manual_hook = {**saved['editor'], 'hook': manual_hook, 'post': None, 'tweet_tone': 'witty'}
        saved = client.put(url + '/editor', json={**request, 'editor': editor_with_manual_hook,
                                                'tweet_draft': draft.model_dump()}).json()
        assert saved['editor']['hook'] == manual_hook
        assert saved['editor']['post'] is None
        assert client.post(url + '/suggested-post').json()['post'] == draft.model_dump()


def test_legacy_clipfrenzy_title_does_not_mask_missing_hook(tmp_path, monkeypatch):
    monkeypatch.setattr(main, 'DB', tmp_path / 'hooks.sqlite3')
    with TestClient(app) as client:
        put('videos', {'id': 'source', 'duration': 100, 'path': 'sources/source', 'width': 320, 'height': 180})
        clip = put('clips', {
            'id': 'legacy', 'video_id': 'source', 'job_id': 'generated', 'clip_type': 'best',
            'start': 62.5, 'end': 85, 'title': 'This whole opening line is just cut off at',
            'editor': main.EditorSettings(layout='clipfrenzy', hook='  ').model_dump(),
            'captions': [{'start': 0, 'end': 2, 'text': 'This whole opening line is just cut off at the wrong word.'}],
            'revision': 0,
        })
        assert main.fallback_clip_details(clip, {})['title'] == 'Best moments at 1:02'
        assert client.get('/api/workspace').json()['clips'][0]['title'] == 'Best moments at 1:02'
        options = main.tiktok_options(clip)
        assert options['editor']['brand']['hook'] == ''
        before_key = main.portrait_export_key(clip, options)
        url = '/api/clips/legacy/details'
        assert client.put(url, json={'overview': 'Edited the overview.'}).json()['editor']['hook'] == '  '
        title = 'A sudden interruption ends the attempt'
        hook = 'that interruption had perfect timing for ruining the attempt'
        response = client.put(url, json={'title': title, 'hook': hook, 'overview': 'Edited the overview.',
                                         'only_if_hook_missing': True})
        assert response.status_code == 200
        saved = response.json()
        assert saved['editor']['hook'] == hook
        assert saved['revision'] == 1
        assert saved['start'] == clip['start']
        assert client.get('/api/workspace').json()['clips'][0]['title'] == title
        options = main.tiktok_options(saved)
        assert options['editor']['brand']['hook'] == hook
        assert main.portrait_export_key(saved, options) != before_key
        conflict = client.put(url, json={'title': 'Replacement', 'hook': 'Overwrite', 'overview': '',
                                         'only_if_hook_missing': True})
        assert conflict.status_code == 409
        assert get('clips', 'legacy') == saved


def test_missing_tweet_stays_separate_from_description_and_supports_inline_edits(tmp_path, monkeypatch):
    from io import BytesIO
    from PIL import Image

    monkeypatch.setattr(main, 'DB', tmp_path / 'tweets.sqlite3')
    main.init_db()
    editor = main.EditorSettings(layout='clipfrenzy').model_dump()
    clip = {'video_id': 'source', 'job_id': 'batch', 'start': 15, 'end': 75, 'revision': 0,
            'captions': [{'start': 1, 'end': 3, 'text': "Wait, no, they're hiding something."}],
            'overview': 'The narrator suspects Rockstar is hiding something in the game.',
            'editor': editor}
    put('clips', {**clip, 'id': 'missing', 'gallery_title': 'Rockstar Hiding Something'})
    put('clips', {**clip, 'id': 'edited', 'gallery_title': 'Rockstar Hiding Something',
                  'editor': {**editor, 'hook': 'My existing tweet'}})
    put('clips', {**clip, 'id': 'copied', 'title': "Wait, no, they're hiding something",
                  'overview': 'The clip includes the line “Wait, no, they’re hiding something.”'})

    with TestClient(app) as client:
        saved = get('clips', 'missing')
        assert (saved['editor']['hook'], saved['revision']) == ('', 0)
        assert get('clips', 'edited')['editor']['hook'] == 'My existing tweet'
        assert get('clips', 'copied')['editor']['hook'] == ''

        url = '/api/clips/missing'
        hook = 'Rockstar turned a boat ride into a mystery'
        response = client.get(url + '/tweet-preview', params={'hook': hook})
        assert response.status_code == 200
        assert Image.open(BytesIO(response.content)).size == (360, 240)
        assert response.content != client.get(url + '/tweet-preview', params={'hook': saved['editor']['hook']}).content
        assert get('clips', 'missing') == saved

        updated = client.put(url + '/details', json={'hook': hook}).json()
        assert updated['editor']['hook'] == hook
        assert updated['overview'] == clip['overview']
        assert updated['gallery_title'] == 'Rockstar Hiding Something'
        kept = client.put(url + '/review', json={'decision': 'kept', 'hook': 'My final inline tweet'}).json()
        assert (kept['review_status'], kept['editor']['hook']) == ('kept', 'My final inline tweet')


def test_regenerate_video_tweet_uses_pending_trim_and_preserves_saved_editor(tmp_path, monkeypatch):
    from app.editor import EditorSettings

    monkeypatch.setattr(main, 'ROOT', tmp_path)
    main.init_db()
    editor = EditorSettings(layout='clipfrenzy', hook='My saved edit', show_quote=False).model_dump()
    saved_track = [{'start': 2, 'end': 3, 'text': 'Already saved'}]
    put('videos', {'id': 'source', 'duration': 20, 'path': 'sources/source', 'local': False})
    put('clips', {'id': 'clip', 'video_id': 'source', 'start': 2, 'end': 4, 'revision': 0,
                  'overview': 'The saved clip is about an old road trip.',
                  'captions': [{'start': 0, 'end': 1, 'text': 'Already saved'}],
                  'source_captions': saved_track, 'editor': editor, 'visual_context': {'screen_text': 'stale'}})
    fake_model(monkeypatch, lambda *args: pytest.fail('draft_tweet is mocked'))
    monkeypatch.setattr(main.LLM, 'sees_images', lambda: False)
    calls = []

    def write_tweet(ask, *, transcript, scene, note, previous, recent, game, tone, descriptions):
        calls.append((transcript, scene, note, previous, recent))
        assert descriptions == ('The saved clip is about an old road trip.',)
        return main.SharedTweet(description='The itinerary just became a pop quiz.', hashtags='#TripPoster')

    monkeypatch.setattr(main, 'draft_tweet', write_tweet)
    with TestClient(app) as client:
        jobs_before = all_rows('jobs')
        pending = {'start': 5, 'end': 8, 'editor': {**editor, 'note': 'Reads the trip poster'},
                   'source_captions': [
                       {'start': 2, 'end': 3, 'text': 'Outside selection'},
                       {'start': 5, 'end': 6, 'text': 'First line'},
                       {'start': 7, 'end': 8, 'text': 'Last line'},
                   ]}
        response = client.post('/api/clips/clip/video-tweet', json=pending)
        assert response.status_code == 200, response.text
        assert response.json() == {'tweet': 'The itinerary just became a pop quiz.\n#TripPoster',
                                   'post': {'description': 'The itinerary just became a pop quiz.',
                                            'hashtags': '#TripPoster'}}
        assert calls == [('First line\nLast line', '', 'Reads the trip poster', 'My saved edit', [])]
        clip = get('clips', 'clip')
        assert clip['editor'] == editor and clip['source_captions'] == saved_track
        assert clip['overview'] == 'The saved clip is about an old road trip.'
        assert all_rows('jobs') == jobs_before



def test_editor_review_saves_edits_and_keeps_suggestion_order(tmp_path, monkeypatch):
    monkeypatch.setattr(main, 'DB', tmp_path / 'review.sqlite3')
    with TestClient(app) as client:
        put('videos', {'id': 'review-source', 'duration': 20, 'path': 'sources/review-source'})
        for ident in ('second', 'first'):
            put('clips', {'id': ident, 'video_id': 'review-source', 'start': 1, 'end': 6,
                          'revision': 0, 'captions': []})

        clips = client.get('/api/workspace').json()['clips']
        assert [(clip['id'], clip['review_status']) for clip in clips] == [
            ('first', 'unreviewed'), ('second', 'unreviewed')]

        url = '/api/clips/second/editor'
        edit = {'start': 2, 'end': 5, 'editor': {'layout': 'clipfrenzy', 'hook': 'Edited hook'}}
        assert client.put(url, json={**edit, 'end': 21, 'review_status': 'kept'}).status_code == 422
        assert client.put(url, json={**edit, 'review_status': 'invalid'}).status_code == 422
        assert get('clips', 'second')['start'] == 1
        assert 'review_status' not in get('clips', 'second')

        response = client.put(url, json={**edit, 'review_status': 'kept'})
        assert response.status_code == 200
        assert response.json()['review_status'] == 'kept'
        assert client.put(url, json=edit).json()['review_status'] == 'kept'
        assert client.put(url, json={**edit, 'review_status': 'skipped'}).json()['review_status'] == 'skipped'

    with TestClient(app) as client:
        clips = client.get('/api/workspace').json()['clips']
        assert [(clip['id'], clip['review_status']) for clip in clips] == [
            ('first', 'unreviewed'), ('second', 'skipped')]
        assert (clips[1]['start'], clips[1]['end'], clips[1]['title']) == (2, 5, 'Edited hook')


def test_review_queue_saves_edits_and_persists_rotation(tmp_path, monkeypatch):
    monkeypatch.setattr(main, 'DB', tmp_path / 'queue.sqlite3')
    with TestClient(app) as client:
        put('videos', {'id': 'queue-source', 'duration': 20, 'path': 'sources/queue-source'})
        for ident in ('third', 'second', 'first'):
            put('clips', {'id': ident, 'video_id': 'queue-source', 'start': 1, 'end': 6,
                          'revision': 0, 'captions': []})

        url = '/api/clips/first/review'
        edit = {'start': 2, 'end': 5, 'editor': {'layout': 'clipfrenzy', 'hook': 'Edited hook'}}
        details = {'title': 'Edited title', 'overview': 'Edited overview'}
        failed = client.put(url, json={'decision': 'skipped', 'edit': {**edit, 'end': 21}, 'details': details})
        assert failed.status_code == 422
        unchanged = get('clips', 'first')
        assert unchanged['start'] == 1 and 'review_position' not in unchanged and 'gallery_title' not in unchanged

        skipped = client.put(url, json={'decision': 'skipped', 'edit': edit, 'details': details}).json()
        assert (skipped['review_status'], skipped['review_position']) == ('skipped', 1)
        assert (skipped['start'], skipped['title'], skipped['editor']['hook']) == (2, 'Edited title', 'Edited hook')
        for position, ident in enumerate(('second', 'third'), 2):
            outcome = client.put(f'/api/clips/{ident}/review', json={'decision': 'skipped'}).json()
            assert outcome['review_position'] == position

    with TestClient(app) as client:
        clips = client.get('/api/workspace').json()['clips']
        assert [clip['id'] for clip in sorted(clips, key=lambda clip: clip['review_position'])] == [
            'first', 'second', 'third']
        kept = client.put(url, json={'decision': 'kept', 'edit': {**edit, 'start': 3}}).json()
        assert (kept['review_status'], kept['start'], kept['title']) == ('kept', 3, 'Edited title')
        assert client.put(url, json={'decision': 'skipped'}).status_code == 409
        assert client.delete('/api/clips/second').status_code == 200

    with TestClient(app) as client:
        clips = {clip['id']: clip for clip in client.get('/api/workspace').json()['clips']}
        assert set(clips) == {'first', 'third'}
        assert clips['first']['review_status'] == 'kept' and clips['third']['review_position'] == 3


def test_decorative_metadata_uses_daytime_ranges_and_real_calendar_bounds():
    from datetime import date, datetime

    today = date(2026, 11, 29)
    for index in range(200):
        clip_id = f'sample-{index}'
        metadata = main.decorative_metadata(clip_id, today)
        assert metadata == main.decorative_metadata(clip_id, today)
        hour = datetime.strptime(metadata['time'], '%I:%M %p').hour
        assert hour < 3 or hour >= 12
        assert date(2026, 1, 1) <= date.fromisoformat(metadata['date']) <= today
        assert 1000 <= metadata['views'] <= 5000
