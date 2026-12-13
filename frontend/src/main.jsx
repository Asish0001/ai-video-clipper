import React, {useEffect, useRef, useState} from 'react';
import {createRoot} from 'react-dom/client';
import ClipEditor from './ClipEditor.jsx';
import SuggestedClip from './SuggestedClip.jsx';
import TweetToneSelect from './TweetToneSelect.jsx';
import './style.css';

const initial = {
  clip_type: 'best', tweet_tone: 'witty', game: 'GTA 6', count: 5, min_length: 15, max_length: 45,
  before: 10, after: 20, sensitivity: .6, audio_weight: .6, chat_weight: .4, region: null,
};
const types = {
  best: ['Best moments', 'Standout stories, surprises, and payoffs'],
  funny: ['Funny reactions', 'Jokes, funny exchanges, and big reactions'],
  gameplay: ['Gameplay highlights', 'Clutch plays, wins, and turning points'],
};
const terminal = ['completed', 'failed', 'cancelled'];
const reviewPosition = clip => clip.review_position ?? (clip.review_status === 'skipped' ? 0 : -1);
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

function generationStep(job) {
  const {current, total} = job?.step ?? {};
  return Number.isInteger(current) && Number.isInteger(total) && current >= 1 && current <= total
    ? {current, total} : null;
}

function generationMessage(job, readyCount, step) {
  if (job.cancel_requested && !terminal.includes(job.state)) return 'Cancelling…';
  if (job.state === 'completed') return readyCount + (readyCount === 1 ? ' clip ready' : ' clips ready');
  if (job.state === 'failed') return 'Couldn’t generate clips.';
  if (job.state === 'cancelled') return 'Generation cancelled.';
  if (job.state === 'queued') return 'Waiting to start…';
  if (job.state === 'writing clip tweets' || job.state === 'describing and writing clip tweets') {
    const phase = 'Writing clip tweets';
    return step ? `${phase} · ${step.current} of ${step.total}` : phase + '…';
  }
  return 'Finding highlights…';
}

function App() {
  const [data, setData] = useState({videos: [], clips: [], jobs: [], exports: []});
  const [vid, setVid] = useState('');
  const [cid, setCid] = useState('');
  const [clipView, setClipView] = useState('queue');
  const [savedId, setSavedId] = useState('');
  const [reviewing, setReviewing] = useState(false);
  const [reviewError, setReviewError] = useState('');
  const [reviewNotice, setReviewNotice] = useState('');
  const [settings, setSettings] = useState(initial);
  const [sourceForm, setSourceForm] = useState(false);
  const [relinking, setRelinking] = useState(false);
  const [replacement, setReplacement] = useState('');
  const [path, setPath] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [submitting, setSubmitting] = useState('');
  const [submittedJob, setSubmittedJob] = useState(null);
  const [generationError, setGenerationError] = useState(null);
  const [unsupported, setUnsupported] = useState('');
  const [failedPreview, setFailedPreview] = useState('');
  const upload = useRef(null);
  const localPath = useRef(null);
  const profileUpload = useRef(null);
  const activePreview = useRef(null);
  const queueHeading = useRef(null);
  const editorRef = useRef(null);
  const restoreSource = useRef(new URLSearchParams(window.location.search).get('video'));
  const workspaceRequests = useRef({started: 0, applied: 0});
  const video = data.videos.find(v => v.id === vid);
  const clips = data.clips.filter(c => c.video_id === vid);
  const hasMissingTweets = clips.some(c =>
    c.editor?.layout === 'clipfrenzy' && !c.editor.hook?.trim() && !c.hook_edited);
  const queue = clips.filter(c => c.review_status !== 'kept').sort((a, b) => reviewPosition(a) - reviewPosition(b));
  const savedClips = clips.filter(c => c.review_status === 'kept');
  const current = clipView === 'queue' ? queue[0] : savedClips.find(c => c.id === savedId) ?? savedClips[0];
  const clip = current?.id === cid ? current : undefined;
  const jobs = data.jobs.filter(j => j.video_id === vid || j.clip?.video_id === vid);
  const exports = data.exports.filter(e => e.video_id === vid);
  const sourceReady = Boolean(video?.ready && !video.source_error);
  const needsPreview = unsupported === vid || Boolean(video && !video.local && video.full_preview === false);
  const previewJob = jobs.find(job => job.kind === 'preview' && !terminal.includes(job.state));
  const lastAnalysis = jobs.find(job => job.kind === 'analyze');
  const awaitingSnapshot = submittedJob?.video_id === vid && submittedJob.created > (lastAnalysis?.created ?? 0);
  const analysis = awaitingSnapshot ? submittedJob : lastAnalysis;
  const generating = Boolean(analysis && !terminal.includes(analysis.state));
  const starting = submitting === vid && Boolean(vid);
  const showProgress = starting || generating;
  const step = showProgress && !starting && !analysis?.cancel_requested ? generationStep(analysis) : null;
  const requestFailed = generationError?.videoId === vid;
  const readyCount = analysis?.result_count ?? clips.filter(item => item.job_id === analysis?.id).length;
  const inspect = jobs.find(job => job.kind === 'inspect');
  const cached = video?.clip_preview;
  const clipPreview = needsPreview && cached && cached.id !== failedPreview ? cached : null;
  const videoPath = '/videos/' + vid;
  const playbackUrl = clipPreview ? videoPath + '/clip-preview/' + clipPreview.id : videoPath + '/media?v=' + (video?.media_revision || '');
  const mediaUrl = sourceReady && (!needsPreview || clipPreview) ? '/api' + playbackUrl : '';

  async function refresh() {
    const requests = workspaceRequests.current;
    const request = ++requests.started;
    try {
      const snapshot = await api('/workspace', undefined, 'GET');
      if (request > requests.applied) {
        requests.applied = request;
        setData(snapshot);
        if (restoreSource.current) {
          const source = snapshot.videos.find(item => item.id === restoreSource.current);
          selectSource(source?.id ?? '', source);
        }
      }
    } catch (e) {if (request > requests.applied) setError(e.message);}
  }
  useEffect(() => {
    refresh();
    const timer = setInterval(refresh, generating ? 500 : 1500);
    return () => clearInterval(timer);
  }, [generating]);
  function selectSource(id, source = data.videos.find(item => item.id === id)) {
    restoreSource.current = null;
    const url = new URL(window.location.href);
    if (id) url.searchParams.set('video', id);
    else url.searchParams.delete('video');
    window.history.replaceState(null, '', url);
    setVid(id);
    setCid('');
    setClipView('queue');
    setSavedId('');
    setReviewError('');
    setReviewNotice('');
    setRelinking(false);
    setReplacement('');
    setUnsupported('');
    setFailedPreview('');
    setSettings({...initial, ...source?.settings});
    setError('');
  }
  async function action(work) {
    setBusy(true);
    setError('');
    try {await work(); await refresh();}
    catch (e) {setError(e.message);}
    finally {setBusy(false);}
  }

  function retryMissingTweets() {
    setReviewNotice('');
    setReviewError('');
    return action(async () => {
      const {filled, remaining} = await api(videoPath + '/retry-missing-tweets');
      const saved = filled === 1 ? 'Filled 1 missing tweet.' : `Filled ${filled} missing tweets.`;
      const pending = remaining === 1 ? ' 1 clip still needs editing.' : ` ${remaining} clips still need editing.`;
      setReviewNotice(filled || remaining ? saved + (remaining ? pending : '') : 'No missing tweets to retry.');
    });
  }

  async function reviewClip(decision, details, hook) {
    const id = current.id;
    setReviewing(true);
    setReviewError('');
    setReviewNotice('');
    try {
      const base = '/clips/' + id;
      let updated = null;
      if (decision === 'trash') {
        await api(base, undefined, 'DELETE');
      } else {
        const edit = editorRef.current?.pendingEdits() ?? null;
        const description = details ? {...details, title: details.title.trim() || null} : null;
        updated = await api(base + '/review', {decision, edit, details: description, hook}, 'PUT');
      }
      const requests = workspaceRequests.current;
      requests.applied = ++requests.started;
      setData(snapshot => ({
        ...snapshot,
        clips: updated ? snapshot.clips.map(item => item.id === id ? updated : item) :
          snapshot.clips.filter(item => item.id !== id),
      }));
      activePreview.current?.pause();
      setCid('');
      setReviewNotice({kept: 'Clip moved to Saved clips.', skipped: 'Clip moved to the back of the queue.',
        trash: 'Clip trashed.'}[decision]);
      queueHeading.current?.focus();
      refresh();
      return true;
    } catch (e) {
      setReviewError(e.message);
    } finally {
      setReviewing(false);
    }
  }

  function selectClipView(view, id = '') {
    action(async () => {
      const edit = editorRef.current?.pendingEdits();
      if (edit) await api('/clips/' + clip.id + '/editor', edit, 'PUT');
      setClipView(view);
      setSavedId(id);
      setCid('');
      setReviewError('');
      setReviewNotice('');
    });
  }
  async function generate(settingsToUse) {
    setSubmitting(vid);
    setGenerationError(null);
    try {
      setSubmittedJob(await api(videoPath + '/analyze', settingsToUse));
    } catch {
      setGenerationError({videoId: vid});
    } finally {
      setSubmitting('');
    }
  }

  function mediaError() {
    if (clipPreview) {
      setFailedPreview(clipPreview.id);
    } else {
      setUnsupported(vid);
      refresh();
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
      <div className="workspace-profile">
        <div className="workspace-status"><span className="status-dot" aria-hidden="true"/>Local workspace</div>
        <button type="button" disabled={busy} onClick={() => profileUpload.current.click()}>
          {data.avatar_id ? 'Change ClipFrenzy picture' : 'Upload ClipFrenzy picture'}
        </button>
        <input ref={profileUpload} type="file" accept="image/jpeg,image/png,image/webp" hidden onChange={event => {
          const file = event.target.files[0];
          event.target.value = '';
          if (!file) return;
          const form = new FormData();
          form.append('file', file);
          action(() => api('/branding/clipfrenzy/avatar', form, 'PUT'));
        }}/>
      </div>
    </header>
    {error && <div role="alert" className="alert">{error}<button onClick={() => setError('')}>Dismiss</button></div>}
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
            onChange={event => selectSource(event.target.value)} disabled={busy || reviewing}>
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
          <label>Video path
            <input ref={localPath} autoFocus required value={path} onChange={event => setPath(event.target.value)}
              aria-describedby="local-path-help"/>
          </label>
          <div className="local-open-actions">
            <button type="button" disabled={busy} onClick={async () => {
              try {
                const copied = await navigator.clipboard.readText();
                if (copied.trim()) setPath(copied);
              } catch {
                // The focused field also accepts a regular paste.
              }
              localPath.current?.focus();
            }}>Paste path</button>
            <button disabled={busy || !path.trim()}>Open video</button>
          </div>
          <small id="local-path-help">Select the video in Finder, press Option–Command–C, then paste the path here.</small>
        </form>}
        {video?.source_error && <div className="source-recovery">
          <p className="error-text" role="alert">{video.source_error}</p>
          <button type="button" aria-expanded={relinking} aria-controls="relink-source-form"
            disabled={busy} onClick={() => setRelinking(open => !open)}>Relink source</button>
          {relinking && <form id="relink-source-form" className="local-open" onSubmit={event => {
            event.preventDefault();
            activePreview.current?.pause();
            action(async () => {
              await api(videoPath + '/source', {path: replacement}, 'PUT');
              setUnsupported('');
              setFailedPreview('');
              setRelinking(false);
              setReplacement('');
            });
          }}>
            <label>Full path to the original video
              <input autoFocus required value={replacement} onChange={event => setReplacement(event.target.value)}/>
            </label>
            <button disabled={busy || !replacement.trim()}>Use this source</button>
            <small>This replaces the source for all saved clips from this video.</small>
          </form>}
        </div>}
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
      <div className="settings">
        <label>Game
          <input value={settings.game} maxLength={40} placeholder="GTA 6"
            onChange={event => set('game', event.target.value)} disabled={generating || Boolean(submitting)}/>
        </label>
        <TweetToneSelect value={settings.tweet_tone} onChange={tone => set('tweet_tone', tone)}
          disabled={generating || Boolean(submitting)}/>
      </div>
      <button className="primary generate-button" disabled={!sourceReady || busy || generating || submitting}
        onClick={() => generate(settings)}>Generate clips</button>
      {(analysis || starting || requestFailed) && <div className="generation-feedback">
        {showProgress && <div className={'generation-progress' + (step ? '' : ' indeterminate')}
          role="progressbar" aria-label="Clip generation" aria-describedby="generation-status-text"
          aria-valuemin={step ? 0 : undefined} aria-valuemax={step?.total}
          aria-valuenow={step ? step.current - 1 : undefined}
          aria-valuetext={step ? `${step.current - 1} of ${step.total} completed in this step` : undefined}>
          <span style={step ? {width: (step.current - 1) * 100 / step.total + '%'} : undefined}/>
        </div>}
        <div className="generation-status">
          <p id="generation-status-text" role={!showProgress && (requestFailed || analysis?.state === 'failed') ? 'alert' : 'status'}>
            {starting ? 'Starting generation…' : requestFailed ? 'Couldn’t start generation. Check your settings.' :
              generationMessage(analysis, readyCount, step)}
          </p>
          {showProgress && <button disabled={starting || busy || analysis?.cancel_requested}
            onClick={() => action(() => api('/jobs/' + analysis.id + '/cancel'))}>Cancel</button>}
          {!showProgress && (requestFailed || analysis?.state === 'failed') &&
            <button disabled={!sourceReady || busy || Boolean(submitting)}
              onClick={() => generate(requestFailed ? settings : analysis.settings ?? settings)}>Retry</button>}
        </div>
      </div>}
      {!showProgress && analysis?.state === 'completed' && analysis.warning && <p className="hint">{analysis.warning}</p>}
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
    {vid && <section className="panel" aria-labelledby="clip-workspace-heading">
      <div className="panelhead">
        <h2 id="clip-workspace-heading" ref={queueHeading} tabIndex={-1}>
          {clipView === 'queue' ? 'Review queue' : 'Saved clips'}
        </h2>
        <div className="editor-buttons">
          <button type="button" disabled={!hasMissingTweets || busy || reviewing || Boolean(clip)}
            title={clip ? 'Close the clip editor before retrying missing tweets.' : undefined}
            onClick={retryMissingTweets}>Retry missing tweets</button>
          <button disabled={!sourceReady || busy || reviewing} onClick={() => action(async () => {
            const edit = editorRef.current?.pendingEdits();
            if (edit) await api('/clips/' + clip.id + '/editor', edit, 'PUT');
            const result = await api(videoPath + '/clips', {start: 0, end: Math.min(30, video.duration)});
            setClipView('queue');
            setCid(queue.length ? '' : result.id);
          })}>Manual clip</button>
        </div>
      </div>
      <div className="editor-buttons clip-views" role="group" aria-label="Clip views">
        <button type="button" aria-pressed={clipView === 'queue'} disabled={busy || reviewing}
          onClick={() => selectClipView('queue')}>Review queue <span className="count">{queue.length}</span></button>
        <button type="button" aria-pressed={clipView === 'saved'} disabled={busy || reviewing}
          onClick={() => selectClipView('saved', savedId)}>Saved clips <span className="count">{savedClips.length}</span></button>
      </div>
      {reviewNotice && <p className="editor-notice" role="status">{reviewNotice}</p>}
      {reviewError && <p className="error-text" role="alert">{reviewError}</p>}
      {clipView === 'saved' && savedClips.length > 1 && <ul className="saved-clip-list">
        {savedClips.map((item, index) => <li key={item.id}>
          <button type="button" aria-pressed={current?.id === item.id} disabled={busy || reviewing}
            onClick={() => selectClipView('saved', item.id)}>
            {item.title || (item.score === null ? 'Manual clip' : 'Clip') + ' ' + (index + 1)}
            <small>{time(item.start)} – {time(item.end)}</small>
          </button>
        </li>)}
      </ul>}
      {current ? <SuggestedClip key={current.id} clip={current} sourceRevision={video?.media_revision}
        avatarId={data.avatar_id} index={clips.indexOf(current)} label={types[current.clip_type]?.[0]}
        formatTime={time} selected={cid === current.id} sourceReady={sourceReady} busy={busy || reviewing}
        api={api} refresh={refresh} onPrepare={() => activePreview.current?.pause()}
        onPlay={element => {
          if (activePreview.current !== element) activePreview.current?.pause();
          activePreview.current = element;
        }}
        onEdit={() => {
          activePreview.current?.pause();
          if (cid === current.id) document.getElementById('clip-editor')?.scrollIntoView({block: 'start'});
          else setCid(current.id);
        }}
        onReview={clipView === 'queue' ? reviewClip : undefined}
        onDelete={() => reviewClip('trash')}/> :
        <p className="muted">{clipView === 'saved' ? 'Kept clips appear here.' : 'Review queue is empty.'}</p>}
    </section>}
    {clip && <ClipEditor key={clip.id} clip={clip} avatarId={data.avatar_id} video={video} jobs={jobs} sourceReady={sourceReady}
      mediaUrl={mediaUrl} mediaSegment={clipPreview} needsPreview={needsPreview} previewJob={previewJob} failedPreview={failedPreview}
      ref={editorRef} reviewBusy={busy || reviewing} onClose={() => {
        setCid('');
        queueHeading.current?.focus();
      }}
      onMediaError={mediaError} checkVideoTrack={event => {
        if (!event.currentTarget.videoWidth) mediaError();
      }} api={api} refresh={refresh}/>}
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
