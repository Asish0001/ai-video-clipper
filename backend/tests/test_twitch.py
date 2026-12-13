import functools
import json
import http.server
from pathlib import Path
import shutil
import subprocess
import threading
import time

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app import twitch
from app.main import app, all_rows, get
from tests.test_workflow import wait


@pytest.mark.parametrize('url', [
    'https://www.twitch.tv/videos/2934887631', 'twitch.tv/videos/2934887631'.join(['https://m.', '']),
    'http://twitch.tv/videos/2934887631/?t=1h2m3s',
])
def test_vod_urls(url):
    assert twitch.parse_vod_url(url) == '2934887631'


@pytest.mark.parametrize('url', ['https://www.twitch.tv/nickeh30', 'https://youtube.com/videos/1', '', None])
def test_rejects_non_vod_urls(url):
    with pytest.raises(ValueError):
        twitch.parse_vod_url(url)


@pytest.mark.parametrize('text, seconds', [
    ('1:02:03', 3723), ('62:03', 3723), ('3723', 3723), ('1h2m3s', 3723), ('45m', 2700), (90, 90), ('', None), (None, None),
])
def test_time_formats(text, seconds):
    assert twitch.parse_time(text) == seconds


@pytest.mark.parametrize('text', ['abc', '1:2:3:4', '-5', 'h'])
def test_rejects_bad_times(text):
    with pytest.raises(ValueError):
        twitch.parse_time(text)


def test_playlist_segments_use_vod_time_and_init_maps():
    text = '\n'.join(['#EXTM3U', '#EXT-X-MAP:URI="init-0.mp4"', '#EXTINF:10.000,', '0.mp4', '#EXTINF:10.000,',
                      '1.mp4', '#EXT-X-MAP:URI="init-1.mp4"', '#EXTINF:4.5,', '2.mp4', '#EXT-X-ENDLIST'])
    segments = twitch.parse_playlist(text, 'https://cdn.example/vod/chunked/index-dvr.m3u8')
    assert [(s['start'], s['duration']) for s in segments] == [(0, 10), (10, 10), (20, 4.5)]
    assert segments[1]['url'] == 'https://cdn.example/vod/chunked/1.mp4'
    assert [s['init'].rsplit('/', 1)[1] for s in segments] == ['init-0.mp4', 'init-0.mp4', 'init-1.mp4']
    with pytest.raises(RuntimeError):
        twitch.parse_playlist('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nx.m3u8', 'https://cdn.example/')


def test_import_rejects_bad_ranges():
    with TestClient(app) as client:
        assert client.post('/api/twitch', json={'url': 'https://www.twitch.tv/nickeh30'}).status_code == 422
        assert client.post('/api/twitch', json={'url': 'https://www.twitch.tv/videos/1', 'range_start': '10:00',
                                                 'range_end': '5:00'}).status_code == 422


def streams(duration=600.0):
    return twitch.VodStreams(vod_id='42', title='FAMILY FRIENDLY GTA 6!', channel='Streamer', duration=duration,
                             audio_url='https://cdn.example/audio.m3u8', audio_has_video=False,
                             video_url='https://cdn.example/1080p60.m3u8', video_label='1080p60', headers={})


def loud_at(*seconds, length=600):
    return [.8 if any(abs(t - s) <= 2 for s in seconds) else .01 for t in range(length)]


def mock_import(monkeypatch, tmp_path, *, fetched=None, scan=None):
    source = tmp_path / 'window.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=10:duration=90',
                    '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=8000:duration=90', '-c:v', 'libx264',
                    '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-shortest', str(source)], check=True)
    monkeypatch.setattr(main.twitch, 'resolve', lambda url: streams())
    monkeypatch.setattr(main, 'model_ready', lambda root=None: False)
    monkeypatch.setattr(main, 'judge', lambda *args: {})
    monkeypatch.setattr(main, 'transcribe_candidates', lambda video, candidates, jid: {})
    scans = []

    def scan_audio(url, start, length, *, check, progress, headers):
        scans.append((url, start, length))
        progress(.5)
        return scan(start, length) if scan else loud_at(260, 330)[int(start):int(start + length)]

    def fetch_window(url, start, end, folder, target, *, run, check, progress, headers):
        # Windows start on 10 s segment boundaries, like Twitch's.
        offset = start // 10 * 10
        if fetched is not None:
            fetched.append({'url': url, 'start': start, 'end': end, 'offset': offset, 'folder': folder,
                            'target': target})
        check()
        (folder / 'window.mp4').write_bytes(b'partial')
        shutil.copy(source, target)
        return offset

    def read_visual_context(video, candidate, region, detector, read_text, jid):
        # Media steps get a resolved file, like any other source.
        assert Path(video['path']).is_absolute() and Path(video['path']).is_file()
        return {}

    monkeypatch.setattr(main.twitch, 'scan_audio', scan_audio)
    monkeypatch.setattr(main.twitch, 'fetch_window', fetch_window)
    monkeypatch.setattr(main, 'read_visual_context', read_visual_context)
    return scans


def test_import_scans_audio_then_fetches_only_selected_windows(tmp_path, monkeypatch):
    fetched = []
    scans = mock_import(monkeypatch, tmp_path, fetched=fetched)
    with TestClient(app) as client:
        job = client.post('/api/twitch', json={'url': 'https://www.twitch.tv/videos/42', 'range_start': '4:00',
                                               'range_end': '6:00', 'count': 1, 'clip_type': 'best'}).json()
        done = wait(client, job['id'])
        assert done['state'] == 'completed', done.get('error')
        assert done['vod'] == {'title': 'FAMILY FRIENDLY GTA 6!', 'quality': '1080p60', 'scan_start': 240,
                               'scan_end': 360}
        # Only the requested range is scanned, and only one window per kept clip is fetched.
        assert scans == [('https://cdn.example/audio.m3u8', 240, 120)]
        assert len(fetched) == 1 and fetched[0]['url'] == 'https://cdn.example/1080p60.m3u8'
        assert not any(main.ROOT.joinpath('temp').iterdir())
        assert not fetched[0]['folder'].exists()

        state = client.get('/api/workspace').json()
        parent = next(v for v in state['videos'] if v['id'] == job['video_id'])
        assert parent['kind'] == 'twitch' and parent['title'] == 'FAMILY FRIENDLY GTA 6!'
        window = next(v for v in state['videos'] if v.get('parent') == parent['id'])
        assert window['kind'] == 'twitch-window' and window['vod_offset'] == fetched[0]['offset']
        assert (main.ROOT / get('videos', window['id'])['path']).is_file()
        clip, = [c for c in state['clips'] if c['video_id'] == window['id']]
        # The clip is stored relative to the window and lands on the loud moment in VOD time.
        vod_start = clip['start'] + window['vod_offset']
        assert fetched[0]['start'] <= vod_start and clip['end'] + window['vod_offset'] <= fetched[0]['end']
        assert any(vod_start - 3 <= peak <= clip['end'] + window['vod_offset'] + 3 for peak in (260, 330))
        assert clip['title'] == f'Best moments at {int(vod_start) // 60}:{int(vod_start) % 60:02}'
        assert main.group_ids(window['id']) == {parent['id'], window['id']}

        # Clips from a VOD go through the normal review and export endpoints.
        reviewed = client.put(f'/api/clips/{clip["id"]}/review',
                              json={'decision': 'kept', 'hook': 'He parked the getaway car in the pool 😂'})
        assert reviewed.status_code == 200, reviewed.text
        export = client.post(f'/api/clips/{clip["id"]}/export', json={}).json()
        done = wait(client, export['id'])
        assert done['state'] == 'completed', done.get('error')
        out = client.get(f'/api/exports/{export["id"]}/download')
        assert out.status_code == 200 and out.content[4:8] == b'ftyp'


def test_rescan_reuses_cached_audio_and_appends_to_the_same_queue(tmp_path, monkeypatch):
    scans = mock_import(monkeypatch, tmp_path)
    with TestClient(app) as client:
        job = client.post('/api/twitch', json={'url': 'https://www.twitch.tv/videos/42', 'range_start': 250,
                                               'range_end': 345, 'count': 1}).json()
        assert wait(client, job['id'])['state'] == 'completed'
        again = client.post(f'/api/videos/{job["video_id"]}/analyze', json={'count': 2}).json()
        assert wait(client, again['id'])['state'] == 'completed'
        assert len(scans) == 1
        windows = [v for v in all_rows('videos') if v.get('parent') == job['video_id']]
        clips = sorted((c for c in all_rows('clips') if c['video_id'] in {w['id'] for w in windows}),
                       key=lambda c: c['review_position'])
        assert len(clips) == 3 and [c['review_position'] for c in clips] == [1, 2, 3]
        # Skip sends a clip behind the import's other clips, though each sits on its own window.
        assert len({c['video_id'] for c in clips}) == 3
        client.put(f'/api/clips/{clips[0]["id"]}/review', json={'decision': 'skipped'}).raise_for_status()
        assert get('clips', clips[0]['id'])['review_position'] == 4


def pause_on_fetch(monkeypatch, fetched, number):
    """Hold the import inside its download of window `number` until released; check() then runs."""
    entered, release = threading.Event(), threading.Event()
    fetch = main.twitch.fetch_window

    def slow_fetch(*args, check, **kwargs):
        offset = fetch(*args, check=lambda: None, **kwargs)
        if len(fetched) == number:
            entered.set()
            assert release.wait(10)
            check()
        return offset

    monkeypatch.setattr(main.twitch, 'fetch_window', slow_fetch)
    return entered, release


def four_peaks(start, length):
    return loud_at(230, 290, 350, 410)[int(start):int(start + length)]


def import_clips(video_id):
    windows = {v['id'] for v in all_rows('videos') if v.get('parent') == video_id}
    return sorted((c for c in all_rows('clips') if c['video_id'] in windows), key=lambda c: c['review_position'])


def test_clips_join_the_queue_as_each_finishes_and_keep_review_decisions(tmp_path, monkeypatch):
    fetched = []
    mock_import(monkeypatch, tmp_path, fetched=fetched, scan=four_peaks)
    entered, release = pause_on_fetch(monkeypatch, fetched, 4)
    with TestClient(app) as client:
        job = client.post('/api/twitch', json={'url': 'https://www.twitch.tv/videos/42', 'range_start': 200,
                                               'range_end': 440, 'count': 4}).json()
        assert entered.wait(20)
        # Three clips are queued while the fourth downloads, each playable and editable.
        running = next(j for j in client.get('/api/workspace').json()['jobs'] if j['id'] == job['id'])
        assert running['state'] == 'fetching 1080p60 video' and running['step'] == {'current': 4, 'total': 4}
        assert running['ready'] == running['result_count'] == 3
        first, second, third = import_clips(job['video_id'])
        assert [c['review_position'] for c in (first, second, third)] == [1, 2, 3]
        media = client.get(f'/api/videos/{first["video_id"]}/media', headers={'Range': 'bytes=0-1023'})
        assert media.status_code == 206 and len(media.content) == 1024
        captions = [{'start': 0, 'end': 2, 'text': 'Edited while importing'}]
        client.put(f'/api/clips/{first["id"]}/captions', json={'captions': captions}).raise_for_status()
        client.put(f'/api/clips/{first["id"]}/review', json={'decision': 'kept'}).raise_for_status()
        client.put(f'/api/clips/{second["id"]}/review', json={'decision': 'skipped'}).raise_for_status()
        client.delete(f'/api/clips/{third["id"]}').raise_for_status()
        release.set()
        done = wait(client, job['id'])
        assert done['state'] == 'completed' and done['ready'] == done['result_count'] == 4

        clips = {c['id']: c for c in all_rows('clips')}
        assert clips[first['id']]['review_status'] == 'kept'
        assert clips[first['id']]['captions'][0]['text'] == 'Edited while importing'
        assert third['id'] not in clips
        # The skipped clip stays where Skip put it; the new clip joins behind it.
        fourth, = [c for c in import_clips(job['video_id']) if c['id'] not in (first['id'], second['id'])]
        assert clips[second['id']]['review_status'] == 'skipped'
        assert (clips[second['id']]['review_position'], fourth['review_position']) == (4, 5)


def test_cancel_keeps_ready_clips_and_removes_the_unfinished_download(tmp_path, monkeypatch):
    fetched = []
    mock_import(monkeypatch, tmp_path, fetched=fetched, scan=four_peaks)
    entered, release = pause_on_fetch(monkeypatch, fetched, 3)
    with TestClient(app) as client:
        job = client.post('/api/twitch', json={'url': 'https://www.twitch.tv/videos/42', 'range_start': 200,
                                               'range_end': 440, 'count': 4}).json()
        assert entered.wait(20)
        client.post(f'/api/jobs/{job["id"]}/cancel')
        release.set()
        done = wait(client, job['id'])
        assert done['state'] == 'cancelled' and done['result_count'] == done['ready'] == 2
        assert len(fetched) == 3
        kept = import_clips(job['video_id'])
        assert len(kept) == 2 and all(fetched[i]['target'].is_file() for i in (0, 1))
        assert {c['video_id'] for c in kept} == {v['id'] for v in all_rows('videos')
                                                 if v.get('parent') == job['video_id']}
        # The window that was downloading when Cancel arrived is gone, with its temporary files.
        assert not fetched[2]['target'].exists()
        assert not any(main.ROOT.joinpath('temp').iterdir())
        assert all(not f['folder'].exists() for f in fetched)


def test_scan_audio_measures_per_second_loudness(tmp_path):
    path = tmp_path / 'tone.m4a'
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i',
                    "aevalsrc=if(between(t\\,3\\,5)\\,0.8*sin(440*2*PI*t)\\,0):s=8000:d=8", str(path)], check=True)
    reports = []
    values = twitch.scan_audio(str(path), 1, 6, check=lambda: None, progress=reports.append)
    assert len(values) == 6 and reports[-1] == 1
    loud = [i + 1 for i, value in enumerate(values) if value > .1]
    assert loud == [3, 4]
    with pytest.raises(InterruptedError):
        twitch.scan_audio(str(path), 0, 8, check=lambda: (_ for _ in ()).throw(InterruptedError()),
                          progress=lambda f: None)


def test_fetch_window_downloads_covering_segments_and_reports_their_vod_time(tmp_path):
    hls = tmp_path / 'hls'
    hls.mkdir()
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=10:duration=40',
                    '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=8000:duration=40', '-c:v', 'libx264',
                    '-preset', 'ultrafast', '-g', '10', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-f', 'hls',
                    '-hls_time', '4', '-hls_segment_type', 'fmp4', '-hls_playlist_type', 'vod',
                    '-hls_segment_filename', str(hls / '%d.mp4'), str(hls / 'index.m3u8')], check=True)
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(hls))
    handler.log_message = lambda *args: None
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f'http://127.0.0.1:{server.server_port}/index.m3u8'
        segments = twitch.parse_playlist(twitch.fetch(url).decode(), url)
        work, target = tmp_path / 'work', tmp_path / 'sources-id'
        work.mkdir()
        reports = []
        # The target has no extension, like managed sources.
        offset = twitch.fetch_window(url, 13, 21, work, target, run=lambda args: subprocess.run(args, check=True),
                                     check=lambda: None, progress=reports.append)
        first = next(s for s in segments if s['start'] + s['duration'] > 13)
        last = next(s for s in reversed(segments) if s['start'] < 21)
        assert offset == first['start'] <= 13 and reports[-1] == 1
        assert not any(work.iterdir())
        info = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-show_format', '-show_streams',
                                                   '-of', 'json', str(target)]))
        assert {st['codec_type'] for st in info['streams']} == {'video', 'audio'}
        assert abs(float(info['format']['duration']) - (last['start'] + last['duration'] - offset)) < .3
        with pytest.raises(InterruptedError):
            twitch.fetch_window(url, 0, 8, work, tmp_path / 'other', run=lambda args: None,
                                check=lambda: (_ for _ in ()).throw(InterruptedError()), progress=reports.append)
    finally:
        server.shutdown()


def window_sizes(video_id):
    windows = [v for v in all_rows('videos') if v.get('parent') == video_id]
    return windows, sum((main.ROOT / 'sources' / w['id']).stat().st_size for w in windows)


def test_remove_completed_import_keeps_exported_mp4s(tmp_path, monkeypatch):
    mock_import(monkeypatch, tmp_path, scan=four_peaks)
    with TestClient(app) as client:
        others = {c['id'] for c in all_rows('clips')}
        job = client.post('/api/twitch', json={'url': 'https://www.twitch.tv/videos/42', 'range_start': 200,
                                               'range_end': 440, 'count': 3}).json()
        assert wait(client, job['id'])['state'] == 'completed'
        parent = job['video_id']
        clips = import_clips(parent)
        client.put(f'/api/clips/{clips[0]["id"]}/review',
                   json={'decision': 'kept', 'hook': 'Who parked the getaway car in the pool 😂'}).raise_for_status()
        export = client.post(f'/api/clips/{clips[0]["id"]}/export', json={})
        assert export.status_code == 200, export.text
        export = export.json()
        assert wait(client, export['id'])['state'] == 'completed'
        windows, used = window_sizes(parent)

        summary = client.get(f'/api/videos/{parent}/removal').json()
        assert summary == {'name': get('videos', parent)['name'], 'clips': 3, 'kept': 1, 'windows': 3,
                           'window_bytes': used, 'exports': 1, 'blocked': None}
        removed = client.delete(f'/api/videos/{parent}').json()
        assert removed == {'removed': parent, 'clips': 3, 'windows': 3, 'freed_bytes': used, 'exports': 1}

        assert not any((main.ROOT / 'sources' / w['id']).exists() for w in windows)
        ids = {parent, *(w['id'] for w in windows)}
        state = client.get('/api/workspace').json()
        assert not ids & {v['id'] for v in state['videos']}
        assert not ids & {c['video_id'] for c in state['clips']}
        assert {c['id'] for c in state['clips']} >= others
        assert not [j for j in state['jobs'] if j.get('video_id') in ids or j.get('clip', {}).get('video_id') in ids]
        # The export stays listed and downloadable, with its VOD time and source name.
        item, = [e for e in state['exports'] if e['id'] == export['id']]
        assert item['source_removed'] and item['source_name'].startswith('Twitch: FAMILY FRIENDLY GTA 6!')
        assert item['vod_offset'] == next(w['vod_offset'] for w in windows if w['id'] == item['video_id'])
        out = client.get(f'/api/exports/{export["id"]}/download')
        assert out.status_code == 200 and out.content[4:8] == b'ftyp'
        assert client.get(f'/api/videos/{parent}/removal').status_code == 404


def test_remove_waits_for_a_running_import_then_removes_its_finished_clips(tmp_path, monkeypatch):
    fetched = []
    mock_import(monkeypatch, tmp_path, fetched=fetched, scan=four_peaks)
    entered, release = pause_on_fetch(monkeypatch, fetched, 2)
    with TestClient(app) as client:
        job = client.post('/api/twitch', json={'url': 'https://www.twitch.tv/videos/42', 'range_start': 200,
                                               'range_end': 440, 'count': 3}).json()
        parent = job['video_id']
        assert entered.wait(20)
        message = 'This import is still running. Cancel it first, then remove it.'
        assert client.get(f'/api/videos/{parent}/removal').json()['blocked'] == message
        refused = client.delete(f'/api/videos/{parent}')
        assert refused.status_code == 409 and refused.json()['detail'] == message
        assert len(import_clips(parent)) == 1 and fetched[0]['target'].is_file()

        client.post(f'/api/jobs/{job["id"]}/cancel')
        release.set()
        assert wait(client, job['id'])['state'] == 'cancelled'
        windows, used = window_sizes(parent)
        summary = client.get(f'/api/videos/{parent}/removal').json()
        assert (summary['clips'], summary['windows'], summary['window_bytes'], summary['exports'],
                summary['blocked']) == (1, 1, used, 0, None)
        assert client.delete(f'/api/videos/{parent}').json()['freed_bytes'] == used
        assert not any(f['target'].exists() for f in fetched)
        assert not import_clips(parent) and parent not in {v['id'] for v in all_rows('videos')}


def test_only_vod_imports_can_be_removed(tmp_path):
    with TestClient(app) as client:
        local = tmp_path / 'local.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=size=160x90:rate=5:duration=2',
                        '-pix_fmt', 'yuv420p', str(local)], check=True)
        video = client.post('/api/videos/local', json={'path': str(local)}).json()['video_id']
        assert client.get(f'/api/videos/{video}/removal').status_code == 400
        assert client.delete(f'/api/videos/{video}').status_code == 400
        assert local.is_file()
