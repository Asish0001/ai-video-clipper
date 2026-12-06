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

    def draft(root, run, transcript, visual, *, jid):
        current = get('jobs', jid)
        assert current['state'] == 'writing clip tweets'
        assert 'screen_text' in visual or visual['face_frames'] == 1
        steps.append(current['step'])
        return {'title': 'Sample moment', 'overview': 'The clip captures a distinct event.'}

    monkeypatch.setattr(main, 'describe_clip', draft)

    def write_tweet(transcript, visual, *, note, previous, recent, descriptions, overview, tone, jid, time_limit):
        from app.context import SharedTweet

        assert 'Sample moment' in descriptions
        assert overview == 'The clip captures a distinct event.'
        assert tone == 'hype'
        assert time_limit == 15
        if recent:
            assert len(recent) == 1
        if 'prank' in transcript:
            return SharedTweet(description='That prank deserves its own laugh track!', hashtags='#Pranks #Comedy')
        return SharedTweet(description='Respawn just filed a clutch comeback request!', hashtags='#Respawn #Clutch')

    monkeypatch.setattr(main, 'generate_video_tweet', write_tweet)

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
            finished = wait(client, job['id'])
            assert finished['state'] == 'completed' and finished['result_count'] == 2
            clips = [c for c in client.get('/api/workspace').json()['clips'] if c.get('job_id') == job['id']]
            assert len(clips) == 2 and all(c['clip_type'] == clip_type and c['transcribed'] for c in clips)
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

    monkeypatch.setattr(main, 'model_ready', lambda root: True)
    transcript = 'Hello everyone. The skateboard breaks as she lands on the final attempt.'
    note = 'The skateboarder lands a kickflip but the board breaks in two.'
    pending = context.DraftResult(
        hook='Her last kickflip lands, but the board leaves in two pieces.',
        topics=['#SkateboardingClips', '#KickflipFail', '#fyp', '#hello'],
    )

    def generate(root, run, jid, prompt, schema, tokens=230):
        assert transcript in prompt and note in prompt
        return pending

    monkeypatch.setattr(context, 'generate', generate)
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
    known = main.suggested_post([{'text': 'The skateboard snapped when the skater landed the kickflip.'}], jid='test-job',
                                details={'title': 'The skateboard snapped on landing',
                                         'overview': 'The clip includes the line “The skateboard snapped”.'})
    assert known['status'] == 'ready' and '#Skateboarding' in known['post']['hashtags']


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


def test_video_tweet_rewrites_dialogue_using_full_clip_evidence(monkeypatch, tmp_path):
    from app import context

    transcript = (
        "The trailer says the show starts at nine in the morning, JST.\n"
        "Where is Japan? Is it in the east or the west?"
    )
    first = "Where is Japan? Is it in the east or the west?"
    paraphrase = "Is Japan in the east or in the west?"
    final = "Bro saw JST and unlocked the geography final."
    visual = {'screen_text': '9AM JST'}
    prompts = []
    drafts = iter([
        context.VideoTweet.model_construct(detail='JST', moment='A trailer time turns into a geography question.', tweet=first, alternate=paraphrase),
        context.VideoTweet(detail='JST', moment='A trailer time turns into a geography question.', tweet=final, alternate=''),
    ])

    def generate(root, run, jid, prompt, schema, *, tokens, temperature=0):
        if schema is context.VideoTweetReview:
            return context.VideoTweetReview(choice=1)
        prompts.append(prompt)
        assert schema in (context.VideoTweet, context.VideoTweetRetry)
        assert 'The trailer says the show starts at nine in the morning, JST.' in prompt
        assert 'Where is Japan?' in prompt
        assert '9AM JST' in prompt
        return next(drafts)

    monkeypatch.setattr(context, 'generate', generate)
    assert context.draft_video_tweet(tmp_path, None, transcript, visual=visual) == final
    assert len(prompts) == 2
    assert 'specific_moment' in prompts[-1] and 'is japan in' in prompts[-1]
    assert paraphrase not in prompts[-1]
    assert not context.usable_video_tweet(final, transcript, previous=final)
    assert not context.usable_video_tweet(' '.join(['word'] * 13), transcript)
    assert not context.usable_video_tweet('Only four words here', transcript)
    assert not context.usable_video_tweet('JST? That’s just a time zone, not a country.', transcript)
    assert not context.usable_video_tweet('Ron just made a trailer look like homework.', transcript,
                                          previous='Ron just made the doorway a background character.')
    assert not context.usable_video_tweet('Where is Japan? This geography quiz came out of nowhere.', transcript)
    drafts = iter([context.VideoTweet(
        detail='JST', moment='A trailer time turns into a geography question.',
        tweet='The controller just switched teams at match point.',
        alternate=final,
    )])
    assert context.draft_video_tweet(tmp_path, None, transcript, visual=visual) == final
    drafts = iter([context.VideoTweet(
        detail='JST', moment='A trailer time turns into a geography question.',
        tweet='JST just started a whole travel trend in 2024.',
        alternate=final,
    )])
    assert context.draft_video_tweet(tmp_path, None, transcript, visual=visual) == final


def test_video_tweet_retries_after_review_rejects_an_invented_event(monkeypatch, tmp_path):
    from app import context

    transcript = "The trailer starts at nine, JST. What does JST even mean?"
    invented = 'JST made him rip up the schedule on stream'
    accepted = 'jst already got him sitting a pop quiz'
    drafts = iter([
        context.VideoTweet(detail='JST', moment='The time zone confuses him.', tweet=invented, alternate=''),
        context.VideoTweet(detail='JST', moment='The time zone confuses him.', tweet=accepted, alternate=''),
    ])
    reviews = []

    def generate(root, run, jid, prompt, schema, *, tokens, temperature=0):
        if schema in (context.VideoTweet, context.VideoTweetRetry):
            return next(drafts)
        assert schema is context.VideoTweetReview
        assert transcript in prompt
        assert 'rejected_lines' not in prompt
        reviews.append(prompt)
        return context.VideoTweetReview(choice=0 if len(reviews) == 1 else 1)

    monkeypatch.setattr(context, 'generate', generate)
    assert context.draft_video_tweet(tmp_path, None, transcript) == accepted
    assert invented in reviews[0] and accepted in reviews[1]


@pytest.mark.parametrize('dash', ['-', '–', '—', '‑', '−'])
def test_video_tweet_retries_without_dashes(monkeypatch, tmp_path, dash):
    from app import context

    transcript = 'She pulled the lever and waited.\nThe bridge finally lowered.'
    reaction = 'That bridge took its sweet time making an entrance.'
    dashed = reaction.replace('time ', f'time {dash} ')
    calls = []

    def generate(root, run, jid, prompt, schema, **kwargs):
        calls.append(schema)
        if schema is context.VideoTweet:
            return schema(detail='bridge', moment='The bridge lowered after a wait.', tweet=dashed, alternate='')
        if schema is context.VideoTweetRetry:
            assert 'no hyphens or dashes' in prompt
            return schema(tweet=reaction)
        assert reaction in prompt and dashed not in prompt
        return schema(choice=1)

    monkeypatch.setattr(context, 'generate', generate)
    assert context.draft_video_tweet(tmp_path, None, transcript) == reaction
    assert calls == [context.VideoTweet, context.VideoTweetRetry, context.VideoTweetReview]
    assert context.fallback_video_tweet("It's got three high-speed motors. That's my kind of cart.") is None


def test_video_tweet_skips_transcript_opening_reused_opening_and_fragments(monkeypatch, tmp_path):
    from app import context

    transcript = 'She pulled the lever and waited.\nDeadass, the bridge finally lowered.'
    recent = ['Bro saw a checkpoint and called it a holiday.'] + [
        f'Reaction {i} has a different opening.' for i in range(5)
    ]
    duplicate = 'Bro saw the bridge and unlocked a new shortcut.'
    complete = 'That bridge took its sweet time making an entrance.'
    drafts = iter([
        context.VideoTweet(detail='bridge', moment='The bridge lowered after a wait.',
                           tweet=duplicate, alternate='She pulled the lever for a bridge worthy of'),
        context.VideoTweetRetry(tweet=complete),
    ])

    def generate(root, run, jid, prompt, schema, **kwargs):
        assert 'bro saw a checkpoint and' in prompt
        if schema is context.VideoTweetReview:
            assert 'Deadass' in prompt
            assert complete in prompt
            assert duplicate not in prompt
            return context.VideoTweetReview(choice=1)
        assert 'Deadass' not in prompt
        return next(drafts)

    monkeypatch.setattr(context, 'generate', generate)
    assert context.draft_video_tweet(tmp_path, None, transcript, recent=recent) == complete
    assert not context.usable_video_tweet('This bridge kept everyone waiting because', transcript)
    assert context.draft_video_tweet(tmp_path, None, '', visual={'scene_changes': 2}) is None


def test_video_tweet_retries_descriptive_copy_with_the_specific_moment(monkeypatch, tmp_path):
    from app import context

    transcript = '\n'.join([
        'Welcome back, today we are checking out the airport.',
        'I still have to find the next mission.',
        'This parking lot really goes on forever.',
        "I'm ducking so they don’t see me.",
        'Let’s see if the metal detector can still see me.',
    ])
    title = 'Ducking Through the Airport Metal Detector'
    overview = 'The player crouches as they approach the metal detector.'
    beat = 'The player tries to hide by crouching at the metal detector.'
    reaction = 'that detector never got the memo about stealth mode 😭'
    drafts = iter([
        context.VideoTweet(detail='detector', moment=beat, tweet=title, alternate=overview),
        context.VideoTweet(detail='detector', moment=beat, tweet=reaction, alternate=''),
    ])
    prompts = []

    def generate(root, run, jid, prompt, schema, **kwargs):
        if schema is context.VideoTweetReview:
            assert reaction in prompt
            assert 'descriptive_wording' in prompt
            return context.VideoTweetReview(choice=1)
        prompts.append(prompt)
        return next(drafts)

    monkeypatch.setattr(context, 'generate', generate)
    assert context.draft_video_tweet(tmp_path, None, transcript, descriptions=(title, overview)) == reaction
    assert 'specific_moment' in prompts[1] and beat in prompts[1]
    assert 'next mission' in prompts[0] and 'next mission' not in prompts[1]
    assert context.copies_tweet_description('Ducking Through Airport Metal Detector',
                                           ('Ducking Through Airport Metal Detector in live',))
    assert context.copies_tweet_description('A person speaks in disbelief as they realize they’re in an unexpected location',
                                           ('A person speaks in disbelief as they realize they’re in an unexpected location, saying more.',))
    banana = 'I balanced a banana on my controller. The banana fell straight into my coffee.'
    assert context.copies_tweet_description('Banana fell straight into coffee, deadass.', (banana,))
    assert not context.copies_tweet_description(
        'Nobody told that controller it was making a smoothie', (banana,))
    assert context.usable_video_tweet(
        'Fourth guard claps? Bro, that’s the most awkward peace treaty ever.',
        'He rolls the ball down the hallway.\nThe fourth guard claps for him.',
    )


@pytest.mark.parametrize('model_result', ['unavailable', 'empty', 'rejected', 'error'])
def test_clip_tweet_falls_back_to_saved_evidence(monkeypatch, model_result):
    from app import context

    monkeypatch.setattr(main, 'model_ready', lambda root: model_result != 'unavailable')
    calls = []

    def generate(root, run, jid, prompt, schema, **kwargs):
        calls.append(schema)
        if model_result == 'error':
            raise RuntimeError('No usable result')
        if schema is context.VideoTweetReview:
            return schema(choice=0)
        if schema is context.VideoTweetRetry:
            return schema(tweet='', alternate='')
        return schema(detail='controller', moment='Controller lands in a blender', alternate='',
                      tweet='Nobody told that controller it was making a smoothie' if model_result == 'rejected' else '')

    monkeypatch.setattr(context, 'generate', generate)
    result = main.draft_clip_tweet(
        {}, 'The controller lands in the spinning blender.\nHow does this thing have an alarm? You gotta test it.', None)
    assert result.text == 'The alarm would’ve talked me out of testing that.'
    if model_result == 'unavailable':
        assert not calls
    if model_result == 'rejected':
        assert calls == [context.VideoTweet, context.VideoTweetReview, context.VideoTweetRetry]
    assert main.draft_clip_tweet({}, '', None, note="She crouches. She is crouching so they don't see her.").text == (
        'Would crouching really keep anyone from spotting you?')
    assert not main.draft_clip_tweet({}, 'Uh, yeah. Wow. Okay.', {'active_motion': .5}).text
    assert context.fallback_video_tweet('They got an actual full-on airport here.') is None
    assert not context.usable_video_tweet('The airport alarm is the part I’d replay.', 'The alarm went off.')
    assert not context.usable_video_tweet('I can’t believe that airport alarm just happened.', 'The alarm went off.')
    assert not context.fallback_video_tweet("I'm ducking so they don't see me.", recent=(
        'Would crouching really keep anyone from spotting you?',))
    assert not context.fallback_video_tweet('It has an alarm. You gotta test it.',
                                            descriptions=('The alarm would’ve talked me out of testing that.',))
    assert context.fallback_video_tweet("It's got three motors. That's my kind of cart.") == (
        'Three motors and that cart’s already got a fan.')
    assert context.fallback_video_tweet('Where are we? A station. Wait, we were just here.') == (
        'I’d be checking the station map after ending up back here.')
    assert context.draft_video_tweet(None, None, '', visual={'screen_text': 'TERMINAL EXIT'}) is None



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
        repaired = get('clips', 'blank')
        assert 'crouching' in repaired['editor']['hook']
        assert repaired['gallery_title'] == clip['gallery_title'] and repaired['revision'] == 2
        assert get('clips', 'edited') == edited
        assert get('clips', 'legacy')['editor']['hook']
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
    monkeypatch.setattr(main, 'model_ready', lambda root: False)
    monkeypatch.setattr(context, 'random', lambda: .8)
    observed = []
    draft = main.draft_clip_tweet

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
        assert [clip['editor']['hook'] for clip in clips if clip['editor']['hook']] == [
            'Sometimes stealth is just ducking with a lot of confidence.\n#Stealth']
        assert all(clip['editor']['tweet_tone'] == 'witty' for clip in clips)
        assert all('ducking' not in clip['gallery_title'].lower() for clip in clips)


def test_automatic_tweets_use_fallback_first_and_report_model_timeout(monkeypatch):
    from app import context

    monkeypatch.setattr(main, 'model_ready', lambda root: True)
    monkeypatch.setattr(context, 'random', lambda: .8)
    calls = []

    def timeout(*args, **kwargs):
        calls.append(kwargs['time_limit'])
        raise main.LocalProcessingTimeout('Timed out')

    monkeypatch.setattr(main, 'generate_video_tweet', timeout)
    draft = main.draft_clip_tweet({}, 'I just dropped my controller.', None, tone='witty', automatic=True)
    assert draft.text == 'A controller always seems to find the floor eventually.\n#Controller'
    assert calls == []

    cue = 'The drummer trips over the stool on the way to the stage.'
    draft = main.draft_clip_tweet({}, cue, None, tone='witty', automatic=True)
    assert calls == [15]
    assert not draft.text
    assert 'ran out of time' in draft.suggested_post()['tweet_issue']
    assert draft.suggested_post()['tweet_cue'] == cue

    thin = main.draft_clip_tweet({}, 'Oh. Yeah, okay. Wow.', None, tone='witty', automatic=True)
    assert thin.issue == main.TWEET_NEEDS_CONTEXT
    assert 'tweet_cue' not in thin.suggested_post()
    assert calls == [15]


def test_shared_tweet_uses_overview_and_one_deadline_for_retries(tmp_path, monkeypatch):
    from app import context

    overview = 'The skateboard snaps right after the skater lands a kickflip.'
    dialogue = 'That was the last chance to try.'
    monkeypatch.setattr(main, 'model_ready', lambda root: True)
    monkeypatch.setattr(context, 'random', lambda: .1)
    monkeypatch.setattr(main, 'ROOT', tmp_path)
    now = [0]
    budgets = []
    monkeypatch.setattr(main.time, 'monotonic', lambda: now[0])

    def run(args, jid, *, timeout):
        budgets.append(timeout)
        now[0] += 20
        return b''

    def generate(root, run, jid, prompt, schema, **kwargs):
        assert overview in prompt
        assert 'Playfully Jealous' in prompt or schema is context.VideoTweetReview
        assert (dialogue in prompt) == (schema is context.VideoTweetReview)
        assert 'The kickflip sent her to the hospital.' not in prompt or schema is context.VideoTweetReview
        assert kwargs['repack'] is False
        run([], jid, timeout=120)
        if schema is context.VideoTweetReview:
            return schema(choice=0 if len(budgets) == 2 else 1)
        if len(budgets) == 1:
            return schema(tweet='The kickflip sent her to the hospital.', topics=['#Viral'])
        return schema(tweet='Wish my kickflip had that much dramatic timing.', topics=['#Kickflip', '#Irrelevant'])

    monkeypatch.setattr(main, 'run', run)
    monkeypatch.setattr(context, 'generate', generate)
    monkeypatch.setattr(main, 'TWEET_DEADLINE_SECONDS', 85)
    tweet = main.draft_clip_tweet({'overview': overview}, dialogue, None, tone='jealous')
    assert tweet.text == 'Wish my kickflip had that much dramatic timing.\n#Skateboarding #Kickflip'
    assert budgets == [85, 65, 45, 25]


def test_shared_tweet_timeout_uses_grounded_fallback_and_skips_signal_only(monkeypatch):
    from app import context

    calls = []
    monkeypatch.setattr(main, 'model_ready', lambda root: True)
    monkeypatch.setattr(context, 'random', lambda: .1)

    def timeout(*args, **kwargs):
        calls.append(args)
        raise main.LocalProcessingTimeout('Local processing timed out. Try again.')

    monkeypatch.setattr(context, 'generate', timeout)
    overview = 'The trailer says 9 a.m. JST and the streamer asks if Japan is east or west.'
    tweet = main.draft_clip_tweet({'overview': overview}, '', None, tone='dry')
    assert 'JST' in tweet.post.description
    assert len(tweet.text) <= 140
    assert {'#TimeZones', '#Geography'} <= set(tweet.post.hashtags.split())
    thin_overview = 'The clip centers on a peak where the audio rises.'
    thin_draft = main.draft_clip_tweet({'overview': thin_overview}, '', None, tone='witty')
    assert not thin_draft.text
    assert thin_draft.suggested_post()['tweet_issue'] == main.TWEET_NEEDS_CONTEXT
    assert len(calls) == 1
    timeout_draft = main.draft_clip_tweet(
        {'overview': 'The drummer trips over the stool on the way to the stage.'}, '', None, tone='witty')
    assert not timeout_draft.text
    assert 'ran out of time' in timeout_draft.issue


@pytest.mark.parametrize('source', ['caption', 'saved note'])
def test_shared_tweet_can_fall_back_from_one_clear_line(monkeypatch, source):
    from app import context

    cue = 'I just dropped my controller.'
    clip = {'overview': 'The clip includes the line “I just dropped my controller.”'}
    transcript = cue + '\nThe other screen shows Fortnite.'
    if source == 'saved note':
        clip['overview'] = 'The speaker seems surprised and reacts.'
        clip['editor'] = {'note': cue}
        transcript = ''
    monkeypatch.setattr(main, 'model_ready', lambda root: True)
    monkeypatch.setattr(context, 'random', lambda: .1)

    def unusable_draft(root, run, jid, prompt, schema, **kwargs):
        evidence = json.loads(prompt.split('\n', 1)[1])
        assert evidence['clip_overview'] == ''
        assert cue in evidence['excerpt'] or cue in evidence['scene_note']
        return schema(tweet=cue, topics=['Controller'])

    monkeypatch.setattr(context, 'generate', unusable_draft)
    result = main.draft_clip_tweet(clip, transcript, None, tone='witty')
    assert result.text == 'A controller always seems to find the floor eventually.\n#Controller'


def test_shared_tweet_asks_for_a_topic_and_rejects_generic_filler(monkeypatch):
    from app import context

    monkeypatch.setattr(main, 'model_ready', lambda root: True)
    monkeypatch.setattr(context, 'random', lambda: .8)
    overview = 'The speaker describes the heavy fog over the past few days.'
    calls = []

    def generate(root, run, jid, prompt, schema, **kwargs):
        calls.append(schema)
        if schema is context.VideoTweetReview:
            assert 'The topic must be clear from the body alone.' in prompt
            return schema(choice=1)
        assert 'Make a broad observation about one topic in the clip.' in prompt
        if len(calls) == 1:
            return schema(tweet='Some days are just like that, I guess.', topics=['Fog'])
        return schema(tweet='Fog makes familiar streets feel like a different place.', topics=['Fog'])

    monkeypatch.setattr(context, 'generate', generate)
    result = main.draft_clip_tweet({'overview': overview}, '', None, tone='witty')
    assert calls == [context.OverviewReaction, context.OverviewReaction, context.VideoTweetReview]
    assert result.text == 'Fog makes familiar streets feel like a different place.\n#Fog'


@pytest.mark.parametrize(('draw', 'tags'), [(.199, '#Christmas #Emotes'), (.2, '#Christmas'), (.99, '#Christmas')])
def test_shared_tweet_selects_tag_count_and_caps_emojis(monkeypatch, draw, tags):
    from app import context

    monkeypatch.setattr(context, 'random', lambda: draw)
    post = context.shared_tweet(
        'The emotes were ready for Christmas before the streamer 😂🤣😂🤣',
        'The streamer reacts to the Christmas emotes.')
    assert post.hashtags == tags
    assert post.description.endswith('😂🤣😂')
    assert len(post.text) <= 140


def test_shared_tweet_excludes_talk_from_suggested_and_automatic_tags(monkeypatch):
    from app import context

    monkeypatch.setattr(context, 'random', lambda: .1)
    overview = 'The AI streamer explains how they talk to chat.'
    body = 'Even the AI streamer clocks in to talk to chat.'
    for suggestions in ((), ('#tAlK',)):
        post = context.shared_tweet(body, overview, suggested_tags=suggestions)
        assert post.hashtags.split()[0] == '#AIStreamer'
        assert '#talk' not in post.hashtags.casefold().split()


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


def test_retry_missing_tweets_uses_fallback_and_preserves_manual_fields(tmp_path, monkeypatch):
    from app import context

    monkeypatch.setattr(main, 'ROOT', tmp_path)
    monkeypatch.setattr(main, 'DB', tmp_path / 'clipper.sqlite3')
    monkeypatch.setattr(context, 'random', lambda: .8)

    def unexpected_model(*args, **kwargs):
        pytest.fail('Retry missing tweets must use the fallback only')

    monkeypatch.setattr(main, 'model_ready', unexpected_model)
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
        body = 'A controller always seems to find the floor eventually.'
        assert updated['editor']['hook'] == body + '\n#Controller'
        assert updated['editor']['post'] == manual_post
        assert updated['suggested_post']['post'] == {'description': body, 'hashtags': '#Controller'}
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
    monkeypatch.setattr(main, 'model_ready', lambda root: True)
    calls = []

    def write_tweet(transcript, visual, *, note, previous, recent, descriptions, overview, tone, jid):
        calls.append((transcript, visual, note, previous, recent, overview))
        return main.SharedTweet(description='The itinerary just became a pop quiz.', hashtags='#TripPoster')

    monkeypatch.setattr(main, 'generate_video_tweet', write_tweet)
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
        assert calls == [('First line\nLast line', None, 'Reads the trip poster', 'My saved edit', (), '')]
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
