import hashlib
import json
import os
from itertools import product
from pathlib import Path
from urllib.parse import unquote
import shutil
import subprocess
import tempfile
import time
import numpy as np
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
        preview = media_info(get('videos', vid)['preview'])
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
        vid=j['video_id']
        preview = media_info(get('videos', vid)['preview'])
        assert [(s['codec_type'], s['codec_name']) for s in preview['streams']] == [('video', 'h264')]
        c=client.post(f'/api/videos/{vid}/clips',json={'start':1,'end':3}).json()
        j=client.post(f'/api/clips/{c["id"]}/export',json={}).json()
        assert wait(client,j['id'])['state']=='completed'
        j=client.post(f'/api/videos/{vid}/analyze',json={}).json()
        assert wait(client,j['id'])['state']=='completed'
        assert not [c for c in all_rows('clips') if c.get('job_id')==j['id']]
    put('jobs',dict(id='interrupted',state='exporting'))
    init_db()
    assert get('jobs','interrupted')['state']=='failed'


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
        assert 'missing or inaccessible' in error and 'Open local video' in error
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
        assert reopened['editor'] == edit['editor']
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

    def draft(captions, jid, visual, details):
        current = get('jobs', jid)
        assert current['state'] == 'writing TikTok post drafts'
        assert 'screen_text' in visual or visual['face_frames'] == 1
        steps.append(current['step'])
        return {'status': 'ready', 'title': 'Sample moment',
                'overview': 'The clip captures a distinct event.',
                'post': {'description': 'Draft for ' + captions[0]['text'], 'hashtags': '#ClipTest'}}

    monkeypatch.setattr(main, 'suggested_post', draft)

    def tracks(video, candidates, jid):
        return {index: [{'start': 0, 'end': 1, 'text': 'That prank was hilarious!' if clip['event'] < 5
                         else 'The squad can still respawn for a clutch round.'}]
                for index, clip in enumerate(candidates)}

    def visual(video, candidate, region, detector, read_text, jid):
        return {'face_frames': 1} if candidate['event'] < 5 else {'screen_text': 'ROUND WON'}

    monkeypatch.setattr(main, 'transcribe_candidates', tracks)
    monkeypatch.setattr(main, 'read_visual_context', visual)
    with TestClient(app) as client:
        with path.open('rb') as source:
            upload = client.post('/api/videos', files={'file': ('rank.mp4', source)}).json()
        assert wait(client, upload['id'])['state'] == 'completed'
        url = f'/api/videos/{upload["video_id"]}'
        still = client.get(url + '/still?time=2')
        assert still.headers['content-type'] == 'image/jpeg' and still.content.startswith(b'\xff\xd8')
        assert client.get(url + '/still?time=-1').status_code == 422
        for clip_type, expected in [('funny', 'prank'), ('gameplay', 'clutch')]:
            job = client.post(url + '/analyze', json={
                'clip_type': clip_type, 'count': 2, 'min_length': 2, 'max_length': 3,
                'before': 1, 'after': 2, 'sensitivity': 1,
                'audio_weight': 0, 'chat_weight': 1,
                'region': {'x': .5, 'y': 0, 'width': .5, 'height': 1},
            }).json()
            finished = wait(client, job['id'])
            assert finished['state'] == 'completed' and finished['result_count'] == 2
            clips = [c for c in client.get('/api/workspace').json()['clips'] if c.get('job_id') == job['id']]
            assert len(clips) == 2 and all(c['clip_type'] == clip_type and c['transcribed'] for c in clips)
            assert expected in clips[0]['captions'][0]['text']
            assert expected in clips[0]['suggested_post']['post']['description']
            assert clips[0]['title'] == 'Sample moment'
            assert clips[0]['overview'] == 'The clip captures a distinct event.'
            assert steps[-2:] == [{'current': 1, 'total': 2}, {'current': 2, 'total': 2}]
            clip_url = f'/api/clips/{clips[0]["id"]}'
            edited = client.put(clip_url + '/details', json={
                'title': 'My specific title', 'overview': 'My revised overview.',
            }).json()
            assert edited['title'] == 'My specific title'
            assert client.post(clip_url + '/suggested-post').json() == clips[0]['suggested_post']
            reopened = next(c for c in client.get('/api/workspace').json()['clips'] if c['id'] == edited['id'])
            assert reopened['title'] == edited['title'] and reopened['overview'] == 'My revised overview.'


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
