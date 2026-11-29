import React, {useEffect, useRef, useState} from 'react';
import {createRoot} from 'react-dom/client';
import ClipEditor from './ClipEditor.jsx';
import SuggestedClip from './SuggestedClip.jsx';
import './style.css';

const initial = {
  clip_type: 'best', count: 5, min_length: 15, max_length: 45,
  before: 10, after: 20, sensitivity: .6, audio_weight: .6, chat_weight: .4, region: null,
};
const types = {
  best: ['Best moments', 'Standout stories, surprises, and payoffs'],
  funny: ['Funny reactions', 'Jokes, funny exchanges, and big reactions'],
  gameplay: ['Gameplay highlights', 'Clutch plays, wins, and turning points'],
};
const terminal = ['completed', 'failed', 'cancelled'];
const time = s => {
  const tenths = Math.round(s * 10);
  return Math.floor(tenths / 600) + ':' + ((tenths % 600) / 10).toFixed(1).padStart(4, '0');
};

async function api(path, body, method = 'POST') {
  const form = body instanceof FormData;
  const response = await fetch('/api' + path, {
    method,
    headers: body === undefined || form ? {} : {'Content-Type': 'application/json'},
    body: body === undefined || form ? body : JSON.stringify(body),
  });
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}));
    throw Error(typeof payload.detail === 'string'
      ? payload.detail : payload.detail ? JSON.stringify(payload.detail) : 'Request failed.');
  }
  return response.json();
}

function ChatRegion({video, region, setRegion, ready}) {
  const [seconds, setSeconds] = useState('0');
  const [frame, setFrame] = useState(null);
  const [error, setError] = useState(false);
  const [draft, setDraft] = useState(null);
  const origin = useRef(null);
  const rectangle = (event) => {
    const rect = event.currentTarget.getBoundingClientRect();
    const clamp = value => Math.max(0, Math.min(1, value));
    return {x: clamp((event.clientX - rect.left) / rect.width), y: clamp((event.clientY - rect.top) / rect.height)};
  };
  function draw(event) {
    const {x, y} = rectangle(event);
    return {x: Math.min(x, origin.current.x), y: Math.min(y, origin.current.y),
      width: Math.abs(x - origin.current.x), height: Math.abs(y - origin.current.y)};
  }
  const box = draft || region;
  return <div className="chat-region-settings">
    <h3>Visible chat region</h3>
    <p className="hint">If the stream shows chat on screen, load a still and draw around the chat panel.</p>
    <form className="toolbar" onSubmit={event => {
      event.preventDefault();
      setError(false);
      setFrame({at: Number(seconds), request: Date.now()});
    }}>
      <label>Still frame (seconds)
        <input type="number" value={seconds} onChange={event => setSeconds(event.target.value)}
          disabled={!ready} min="0" max={Math.max(0, (video?.duration ?? 1) - .01)} step="any" required/>
      </label>
      <button disabled={!ready}>Load still frame</button>
      {region && <button type="button" onClick={() => setRegion(null)}>Clear chat region</button>}
    </form>
    {frame && ready && <div className="chat-still">
      <img src={`/api/videos/${video.id}/still?time=${frame.at}&request=${frame.request}`}
        alt="Source still for locating visible chat" onError={() => setError(true)}/>
      {!error && <div className="region-overlay" aria-label="Draw the visible chat region"
        onPointerDown={event => {
          if (event.button !== 0) return;
          event.currentTarget.setPointerCapture(event.pointerId);
          origin.current = rectangle(event);
        }}
        onPointerMove={event => {if (origin.current) setDraft(draw(event));}}
        onPointerUp={event => {
          if (!origin.current) return;
          const next = draw(event);
          origin.current = null;
          setDraft(null);
          if (next.width > .001 && next.height > .001) setRegion(next);
        }}
        onPointerCancel={() => {origin.current = null; setDraft(null);}}>
        {box && <div className="region" style={{
          left: box.x * 100 + '%', top: box.y * 100 + '%',
          width: box.width * 100 + '%', height: box.height * 100 + '%',
        }}/>}
      </div>}
    </div>}
    {error && <p className="error-text" role="alert">The still could not be loaded. Try another timestamp.</p>}
  </div>;
}

function generationMessage(job, readyCount) {
  if (job.cancel_requested && !terminal.includes(job.state)) return 'Cancelling…';
  if (job.state === 'completed') return readyCount + (readyCount === 1 ? ' clip ready' : ' clips ready');
  if (job.state === 'failed') return 'Couldn’t generate clips.';
  if (job.state === 'cancelled') return 'Generation cancelled.';
  if (job.state === 'queued') return 'Waiting to start…';
  if (job.state === 'preparing previews') return 'Preparing previews…';
  if (job.state === 'writing TikTok post drafts') {
    const {current, total} = job.step ?? {};
    return total ? `Writing TikTok drafts (${current} of ${total})` : 'Writing TikTok drafts…';
  }
  return 'Finding highlights…';
}

function App() {
  const [data, setData] = useState({videos: [], clips: [], jobs: [], exports: []});
  const [vid, setVid] = useState('');
  const [cid, setCid] = useState('');
  const [settings, setSettings] = useState(initial);
  const [sourceForm, setSourceForm] = useState(false);
  const [path, setPath] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [generationError, setGenerationError] = useState(null);
  const [unsupported, setUnsupported] = useState('');
  const [failedPreview, setFailedPreview] = useState('');
  const upload = useRef(null);
  const activePreview = useRef(null);
  const video = data.videos.find(v => v.id === vid);
  const clips = data.clips.filter(c => c.video_id === vid);
  const clip = clips.find(c => c.id === cid);
  const jobs = data.jobs.filter(j => j.video_id === vid || j.clip?.video_id === vid);
  const exports = data.exports.filter(e => e.video_id === vid);
  const sourceReady = Boolean(video?.ready && !video.source_error);
  const needsPreview = video?.local && unsupported === vid;
  const previewJob = jobs.find(job => job.kind === 'preview' && !terminal.includes(job.state));
  const analysis = jobs.find(job => job.kind === 'analyze');
  const generating = Boolean(analysis && !terminal.includes(analysis.state));
  const requestFailed = generationError?.videoId === vid;
  const readyCount = analysis?.result_count ?? clips.filter(item => item.job_id === analysis?.id).length;
  const inspect = jobs.find(job => job.kind === 'inspect');
  const cached = video?.clip_preview;
  const clipPreview = needsPreview && cached?.id !== failedPreview ? cached : null;
  const videoPath = '/videos/' + vid;
  const playbackUrl = clipPreview ? videoPath + '/clip-preview/' + clipPreview.id : videoPath + '/media';
  const mediaUrl = sourceReady && (!needsPreview || clipPreview) ? '/api' + playbackUrl : '';

  async function refresh() {
    try {setData(await api('/workspace', undefined, 'GET'));}
    catch (e) {setError(e.message);}
  }
  useEffect(() => {
    refresh();
    const timer = setInterval(refresh, 1500);
    return () => clearInterval(timer);
  }, []);
  function selectSource(id) {
    setVid(id);
    setCid('');
    setUnsupported('');
    setFailedPreview('');
    setSettings({...initial, ...data.videos.find(item => item.id === id)?.settings});
    setError('');
  }
  async function action(work) {
    setBusy(true);
    setError('');
    try {await work(); await refresh();}
    catch (e) {setError(e.message);}
    finally {setBusy(false);}
  }
  async function generate(settingsToUse) {
    setSubmitting(true);
    setGenerationError(null);
    try {
      await api(videoPath + '/analyze', settingsToUse);
      await refresh();
    } catch {
      setGenerationError({videoId: vid});
    } finally {
      setSubmitting(false);
    }
  }

  function mediaError() {
    if (clipPreview) {
      setFailedPreview(clipPreview.id);
      setError('The clip preview could not be played. Try generating it again.');
    } else if (video?.local) {
      setUnsupported(vid);
      refresh();
    } else {
      setError('The clip preview could not be played.');
    }
  }
  const set = (key, value) => setSettings(current => ({...current, [key]: value}));
  const numeric = (label, key, min, max) => <label>{label}
    <input type="number" min={min} max={max} value={settings[key]}
      onChange={event => set(key, +event.target.value)}/>
  </label>;

  return <main>
    <header className="workspace-header workspace-bar">
      <a className="logo" href="/" aria-label="AI Video Clipper"><span className="logo-mark" aria-hidden="true">◈</span>
        <span>clipper<span className="dot">.</span></span>
      </a>
      <div className="workspace-status"><span className="status-dot" aria-hidden="true"/>Local workspace</div>
    </header>
    {(error || video?.source_error) && <div role="alert" className="alert">{error || video.source_error}
      {error && <button onClick={() => setError('')}>Dismiss</button>}
    </div>}
    <section className="panel generation-panel" aria-label="Generate clips">
      <div className="generation-source">
        <h1>Upload or open a video</h1>
        <div className="source-actions">
          <button onClick={() => upload.current.click()} disabled={busy}>Upload video</button>
          <button aria-expanded={sourceForm} aria-controls="open-local-form" disabled={busy}
            onClick={() => setSourceForm(open => !open)}>Open local video</button>
          <input ref={upload} type="file" accept="video/*,.mkv,.mov" hidden onChange={event => {
            const file = event.target.files[0];
            event.target.value = '';
            if (!file) return;
            action(async () => {
              const form = new FormData();
              form.append('file', file);
              selectSource((await api('/videos', form)).video_id);
            });
          }}/>
          {data.videos.length > 0 && <select aria-label="Source video" value={vid}
            onChange={event => selectSource(event.target.value)} disabled={busy}>
            <option value="">Choose an existing video</option>
            {data.videos.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
          </select>}
        </div>
        {sourceForm && <form id="open-local-form" className="local-open" onSubmit={event => {
          event.preventDefault();
          action(async () => {
            selectSource((await api('/videos/local', {path})).video_id);
            setSourceForm(false);
            setPath('');
          });
        }}>
          <label>Full path to the video file
            <input autoFocus required value={path} onChange={event => setPath(event.target.value)} aria-describedby="local-path-help"/>
          </label>
          <button disabled={busy || !path.trim()}>Open video</button>
          <small id="local-path-help">In Finder, select a file and press Option–Command–C to copy its path.</small>
        </form>}
        {video?.ready && <p className="hint">{time(video.duration)} · {video.width} × {video.height}{video.audio ? '' : ' · No audio'}</p>}
        {inspect?.state === 'failed' && <p className="error-text" role="alert">Couldn’t prepare this source. Try opening it again.</p>}
        {inspect && !terminal.includes(inspect.state) && <p className="hint" role="status">Preparing source…</p>}
      </div>
      <fieldset className="clip-type">
        <legend>Choose clip type</legend>
        <div className="type-grid">
          {Object.entries(types).map(([key, [label, description]]) =>
            <label className="type-option" key={key}>
              <input type="radio" name="clip-type" checked={settings.clip_type === key}
                onChange={() => set('clip_type', key)}/>
              <span><strong>{label}</strong><small>{description}</small></span>
            </label>)}
        </div>
      </fieldset>
      <button className="primary generate-button" disabled={!sourceReady || busy || generating || submitting}
        onClick={() => generate(settings)}>Generate clips</button>
      {(analysis || submitting || requestFailed) && <div className="generation-status">
        <p role={requestFailed || analysis?.state === 'failed' ? 'alert' : 'status'}>
          {submitting ? 'Starting generation…' : requestFailed ? 'Couldn’t start generation. Check your settings.' :
            generationMessage(analysis, readyCount)}
        </p>
        {generating && <button disabled={busy || analysis.cancel_requested}
          onClick={() => action(() => api('/jobs/' + analysis.id + '/cancel'))}>Cancel</button>}
        {!generating && !submitting && (requestFailed || analysis?.state === 'failed') &&
          <button disabled={!sourceReady || busy}
            onClick={() => generate(requestFailed ? settings : analysis.settings ?? settings)}>Retry</button>}
      </div>}
      {analysis?.state === 'completed' && analysis.warning && <p className="hint">{analysis.warning}</p>}
      <details className="advanced-settings">
        <summary>Advanced</summary>
        <div className="settings">
          {numeric('Suggestions', 'count', 1, 30)}
          {numeric('Minimum clip length (seconds)', 'min_length', 1, 300)}
          {numeric('Maximum clip length (seconds)', 'max_length', 1, 300)}
          {numeric('Before event (seconds)', 'before', 0, 300)}
          {numeric('After event (seconds)', 'after', 0, 300)}
        </div>
        <label className="slider-label">Sensitivity <span>{Math.round(settings.sensitivity * 100)}%</span>
          <input type="range" min="0" max="1" step=".05" value={settings.sensitivity}
            onChange={event => set('sensitivity', +event.target.value)}/>
        </label>
        <ChatRegion key={vid} video={video} region={settings.region} ready={sourceReady}
          setRegion={region => set('region', region)}/>
        {settings.region && <label className="slider-label">Audio / chat weighting
          <span>{Math.round(settings.audio_weight * 100)} / {Math.round(settings.chat_weight * 100)}</span>
          <input type="range" min="0" max="1" step=".05" value={settings.audio_weight}
            onChange={event => {
              const audio_weight = +event.target.value;
              setSettings(previous => ({...previous, audio_weight, chat_weight: 1 - audio_weight}));
            }}/>
        </label>}
      </details>
    </section>
    {vid && <section className="panel">
      <div className="panelhead"><h2>Suggested moments <span className="count">{clips.length}</span></h2>
        <button disabled={!sourceReady || busy} onClick={() => action(async () => {
          const result = await api(videoPath + '/clips', {start: 0, end: Math.min(30, video.duration)});
          setCid(result.id);
        })}>Manual clip</button>
      </div>
      {!clips.length ? <p className="muted">{analysis?.state === 'completed' ? 'No sustained peaks produced clips.' : 'Generated clips appear here.'}</p> :
        <div className="result-list">{clips.map((item, index) =>
          <SuggestedClip key={item.id} clip={item} index={index} label={types[item.clip_type]?.[0]}
            formatTime={time} selected={cid === item.id} sourceReady={sourceReady} busy={busy} api={api} refresh={refresh}
            onPrepare={() => activePreview.current?.pause()}
            onPlay={element => {
              if (activePreview.current !== element) activePreview.current?.pause();
              activePreview.current = element;
            }}
            onEdit={() => {
              activePreview.current?.pause();
              if (cid === item.id) document.getElementById('clip-editor')?.scrollIntoView({block: 'start'});
              else setCid(item.id);
            }}
            onDelete={() => action(async () => {
              await api('/clips/' + item.id, undefined, 'DELETE');
              setCid(selected => selected === item.id ? '' : selected);
            })}/>)}</div>}
    </section>}
    {clip && <ClipEditor key={clip.id} clip={clip} video={video} jobs={jobs} sourceReady={sourceReady}
      mediaUrl={mediaUrl} mediaSegment={clipPreview} needsPreview={needsPreview} previewJob={previewJob}
      onMediaError={mediaError} checkVideoTrack={event => {
        if (video.local && !event.currentTarget.videoWidth) mediaError();
      }} api={api} refresh={refresh} retryPreview={() => setFailedPreview('')}/>}
    {exports.length > 0 && <section className="panel">
      <div className="panelhead"><h2>Export history</h2></div>
      {exports.map(item => <div className="job" key={item.id}>
        <div><strong>{time(item.start)} – {time(item.end)}</strong>
          <small> · {item.metadata.width} × {item.metadata.height}
            {item.options.editor?.layout === 'split' ? ' · Facecam + Main Video' : ''}
            {item.options.burn ? ' · Subtitles on' : ''}
          </small>
        </div>
        <a className="button" href={'/api/exports/' + item.id + '/download'}>Download MP4</a>
      </div>)}
    </section>}
  </main>;
}

createRoot(document.getElementById('root')).render(<App/>);
