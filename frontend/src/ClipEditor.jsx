import React, {useEffect, useImperativeHandle, useRef, useState} from 'react';
import {formatPostText} from './postText.js';
import TweetToneSelect from './TweetToneSelect.jsx';

const defaults = {
  layout: 'full', facecam: null, main: null, subtitles: true,
  subtitle_style: 'clean', note: '', hook: '', quote: '', show_quote: false, tweet_tone: 'witty',
  profile_position: {x: 72, y: 252}, hook_position: {x: 72, y: 410},
};
const regionNames = {facecam: 'Facecam', main: 'Main video'};
const terminal = ['completed', 'failed', 'cancelled'];
const emptyPost = {description: '', hashtags: ''};
const stamp = t => {
  const tenths = Math.round(Math.max(0, t) * 10);
  return Math.floor(tenths / 600) + ':' + ((tenths % 600) / 10).toFixed(1).padStart(4, '0');
};

// Artwork and drag bounds use the same reference pixels as the MP4 renderer.
const brandWidth = 1080;
const brandHeight = 1920;
const headerHeight = 720;
const blocks = {profile: {width: 400, height: 116}, hook: {width: 936, height: 280}};

const profileFooterMaxY = 488;
const quoteHookMaxY = 418;

function brandBox(x, y, width, height) {
  return {
    left: x / brandWidth * 100 + '%', top: y / brandHeight * 100 + '%',
    width: width / brandWidth * 100 + '%', height: height / brandHeight * 100 + '%',
  };
}

function TweetFrame({profile, hook, hasQuote, clipId}) {
  const padding = 28;
  const left = Math.max(0, Math.min(profile.x, hook.x) - padding);
  const top = Math.max(0, Math.min(profile.y, hook.y) - padding);
  const right = Math.min(brandWidth, Math.max(profile.x + blocks.profile.width, hook.x + blocks.hook.width) + padding);
  const textHeight = hasQuote ? 186 : 108;
  const rowTop = Math.max(profile.y + blocks.profile.height, hook.y + textHeight) + 14;
  const bottom = rowTop + 88 + 14;
  const rightFollow = right - padding - 144;
  const followX = profile.x + blocks.profile.width + padding > rightFollow ? left + padding : rightFollow;
  const art = '/api/branding/clipfrenzy/header?';
  return <>
    <div className="clipfrenzy-tweet-frame" aria-hidden="true" style={brandBox(left, top, right - left, bottom - top)}/>
    <img className="clipfrenzy-tweet-decoration" src={art + 'part=follow'} alt="" draggable={false}
      style={brandBox(followX, profile.y + 30, 144, 56)}/>
    <img className="clipfrenzy-tweet-decoration"
      src={art + new URLSearchParams({part: 'engagement', clip_id: clipId})} alt="" draggable={false}
      style={brandBox(left + padding, rowTop, right - left - padding * 2, 88)}/>
  </>;
}

function BrandBlock({part, position, onMove, params, label, alt, maxY}) {
  const drag = useRef(null);
  const {width, height} = blocks[part];
  useEffect(() => () => drag.current?.abort(), []);

  function move(x, y) {
    onMove({
      x: Math.max(0, Math.min(brandWidth - width, Math.round(x))),
      y: Math.max(0, Math.min(maxY ?? headerHeight - height, Math.round(y))),
    });
  }
  return <button type="button" className="clipfrenzy-block" aria-label={label} title={label}
    style={brandBox(position.x, position.y, width, height)}
    onPointerDown={event => {
      if (event.button !== 0) return;
      event.preventDefault();
      const target = event.currentTarget;
      target.focus({preventScroll: true});
      const {clientX, clientY, pointerId} = event;
      const scale = brandWidth / target.parentElement.getBoundingClientRect().width;
      drag.current?.abort();
      const controller = drag.current = new AbortController();
      const options = {signal: controller.signal};
      target.setPointerCapture(pointerId);
      window.addEventListener('pointermove', moveEvent => {
        if (moveEvent.pointerId !== pointerId) return;
        move(position.x + (moveEvent.clientX - clientX) * scale,
          position.y + (moveEvent.clientY - clientY) * scale);
      }, options);
      const finish = endEvent => {
        if (endEvent.pointerId === pointerId) controller.abort();
      };
      window.addEventListener('pointerup', finish, options);
      window.addEventListener('pointercancel', finish, options);
    }}
    onKeyDown={event => {
      const delta = {ArrowLeft: [-8, 0], ArrowRight: [8, 0], ArrowUp: [0, -8], ArrowDown: [0, 8]}[event.key];
      if (!delta) return;
      event.preventDefault();
      move(position.x + delta[0], position.y + delta[1]);
    }}>
    <img src={'/api/branding/clipfrenzy/header?' + new URLSearchParams({...params, part})}
      alt={alt} draggable={false}/>
  </button>;
}

function drawFit(ctx, video, region, top, height) {
  if (!region) return;
  const sourceWidth = video.videoWidth;
  const sourceHeight = video.videoHeight;
  const x = Math.min(sourceWidth - 1, Math.round(region.x * sourceWidth));
  const y = Math.min(sourceHeight - 1, Math.round(region.y * sourceHeight));
  const width = Math.max(1, Math.round((region.x + region.width) * sourceWidth) - x);
  const cropHeight = Math.max(1, Math.round((region.y + region.height) * sourceHeight) - y);
  const scale = Math.min(540 / width, height / cropHeight);
  const w = width * scale;
  const h = cropHeight * scale;
  ctx.drawImage(video, x, y, width, cropHeight, (540 - w) / 2, top + (height - h) / 2, w, h);
}

function FramingPicker({videoRef, playing, regions, active, setActive, chooseRegion, mediaUrl}) {
  const canvas = useRef(null);
  const origin = useRef(null);
  const [box, setBox] = useState(null);

  useEffect(() => {
    const video = videoRef.current;
    const frame = canvas.current;
    function draw() {
      if (video?.readyState < 2 || !video?.videoWidth || !frame) return;
      if (playing && frame.dataset.ready) return;
      frame.width = Math.min(640, video.videoWidth);
      frame.height = Math.max(1, Math.round(frame.width * video.videoHeight / video.videoWidth));
      frame.getContext('2d').drawImage(video, 0, 0, frame.width, frame.height);
      frame.dataset.ready = 'true';
    }
    draw();
    video?.addEventListener('seeked', draw);
    return () => video?.removeEventListener('seeked', draw);
  }, [mediaUrl, playing, videoRef]);

  function point(event) {
    const rect = event.currentTarget.getBoundingClientRect();
    const clamp = n => Math.max(0, Math.min(1, n));
    return {x: clamp((event.clientX - rect.left) / rect.width),
      y: clamp((event.clientY - rect.top) / rect.height)};
  }

  function rectangle(event) {
    const {x, y} = point(event);
    return {x: Math.min(origin.current.x, x), y: Math.min(origin.current.y, y),
      width: Math.abs(origin.current.x - x), height: Math.abs(origin.current.y - y)};
  }

  return <div className="framing-picker">
    <div className="editor-buttons">
      {Object.entries(regionNames).map(([key, label]) =>
        <button key={key} aria-pressed={active === key} onClick={() => setActive(key)}>
          {label}{regions[key] ? ' ✓' : ''}
        </button>)}
    </div>
    <p className="hint">Drag over the {regionNames[active].toLowerCase()} on the source frame.</p>
    <div className="framing-source">
      <canvas ref={canvas} aria-label="Source frame for region selection"/>
      <div className="region-overlay"
        onPointerDown={event => {
          if (event.button !== 0) return;
          videoRef.current?.pause();
          event.currentTarget.setPointerCapture(event.pointerId);
          origin.current = point(event);
        }}
        onPointerMove={event => {if (origin.current) setBox(rectangle(event));}}
        onPointerUp={event => {
          if (!origin.current) return;
          const region = rectangle(event);
          origin.current = null;
          setBox(null);
          if (region.width > .001 && region.height > .001) chooseRegion(active, region);
        }}
        onPointerCancel={() => {origin.current = null; setBox(null);}}>
        {Object.entries(regionNames).map(([key, label]) => {
          const r = key === active && box ? box : regions[key];
          return r && <div className={'region region-' + key} key={key} style={{
            left: r.x * 100 + '%', top: r.y * 100 + '%', width: r.width * 100 + '%', height: r.height * 100 + '%',
          }}><span>{label}</span></div>;
        })}
      </div>
    </div>
  </div>;
}

function Timeline({start, end, position, range, updateTrim, seek}) {
  const track = useRef(null);
  const drag = useRef(null);
  const percent = t => (t - range.start) / (range.end - range.start) * 100 + '%';
  function move(event, target) {
    const rect = track.current.getBoundingClientRect();
    const fraction = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
    const t = Math.round((range.start + fraction * (range.end - range.start)) * 100) / 100;
    if (target === 'position') seek(Math.max(start, Math.min(end, t)));
    else updateTrim(target, t);
  }
  return <div className="editor-timeline" aria-label="Clip timeline">
    <div className="timeline-track" ref={track}
      onPointerDown={event => {
        if (event.button !== 0) return;
        drag.current = event.target.dataset.handle || 'position';
        event.currentTarget.setPointerCapture(event.pointerId);
        if (drag.current === 'position') move(event, 'position');
      }}
      onPointerMove={event => {if (drag.current) move(event, drag.current);}}
      onPointerUp={() => {drag.current = null;}}
      onPointerCancel={() => {drag.current = null;}}>
      <div className="timeline-window" style={{left: percent(start), right: 100 - parseFloat(percent(end)) + '%'}}/>
      <div className="timeline-playhead" style={{left: percent(position)}}/>
      {['start', 'end'].map(key => <button key={key} className={'trim-handle trim-' + key}
        type="button" data-handle={key} role="slider" aria-label={'Trim ' + key + ' handle'}
        aria-valuemin={range.start} aria-valuemax={range.end} aria-valuenow={key === 'start' ? start : end}
        aria-valuetext={stamp(key === 'start' ? start : end)} style={{left: percent(key === 'start' ? start : end)}}
        onKeyDown={event => {
          const step = {ArrowLeft: -.1, ArrowDown: -.1, ArrowRight: .1, ArrowUp: .1}[event.key];
          if (!step) return;
          event.preventDefault();
          updateTrim(key, (key === 'start' ? start : end) + step * (event.shiftKey ? 10 : 1));
        }}/>)}
    </div>
    <div className="timeline-labels">
      <span>{stamp(range.start)}</span><span>{(end - start).toFixed(2)}s selected</span><span>{stamp(range.end)}</span>
    </div>
  </div>;
}

export default function ClipEditor({
  clip, avatarId, video, jobs, sourceReady, mediaUrl, mediaSegment, needsPreview, previewJob, failedPreview,
  ref, reviewBusy, onClose, onMediaError, checkVideoTrack, api, refresh,
}) {
  const [settings, setSettings] = useState(() => ({...defaults, ...clip.editor}));
  const savedTweet = clip.editor?.hook ?? '';
  const previousSavedTweet = useRef(savedTweet);
  useEffect(() => {
    const prior = previousSavedTweet.current;
    if (savedTweet === prior) return;
    previousSavedTweet.current = savedTweet;
    setSettings(current => current.hook === prior ? {...current, hook: savedTweet} : current);
  }, [savedTweet]);
  const [postEdits, setPostEdits] = useState();
  const savedPost = clip.editor?.post;
  const manualPost = postEdits === undefined ? savedPost : postEdits;
  const [tweetDraft, setTweetDraft] = useState(null);
  const [trim, setTrim] = useState(() => ({start: clip.start, end: clip.end}));
  const [captionEdits, setCaptionEdits] = useState(null);
  const [savedNote] = useState(() => clip.editor?.note ?? '');
  const [automaticDraft, setAutomaticDraft] = useState(null);
  const [draftPending, setDraftPending] = useState(false);
  const [draftError, setDraftError] = useState('');
  const [tweetPending, setTweetPending] = useState(false);
  const [tweetError, setTweetError] = useState('');
  const [activeRegion, setActiveRegion] = useState('facecam');
  const [position, setPosition] = useState(clip.start);
  const [frameReady, setFrameReady] = useState(false);
  const [playing, setPlaying] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const editorHeading = useRef(null);
  const [initialTrim] = useState(() => ({start: clip.start, end: clip.end}));
  const editor = useRef(null);
  const videoRef = useRef(null);
  const preview = useRef(null);
  const autoPreview = useRef(null);
  const base = '/clips/' + clip.id;
  const offset = mediaSegment?.start ?? 0;
  const mediaEnd = mediaSegment?.end ?? video.duration;
  const visibleEnd = Math.min(trim.end, mediaEnd);
  const hasFullPreview = mediaUrl && trim.start >= offset && trim.end <= mediaEnd + .001;
  const canPlay = frameReady && trim.start >= offset && trim.start < visibleEnd;
  const captionTrack = captionEdits ?? clip.source_captions ?? clip.captions.map(c =>
    ({...c, start: c.start + clip.start, end: c.end + clip.start}));
  const visibleCaptions = captionTrack.map((caption, index) => ({caption, index}))
    .filter(({caption}) => caption.start < trim.end && caption.end > trim.start);
  const at = Math.max(trim.start, Math.min(trim.end - .001, position));
  const cue = settings.subtitles && visibleCaptions.find(({caption}) => at >= caption.start && at < caption.end)?.caption;
  const subtitle = cue?.text?.trim();
  const transcription = jobs.find(job => job.kind === 'transcribe' && job.clip?.id === clip.id);
  const editorExport = jobs.find(job => job.kind === 'export' && !job.purpose && job.clip?.id === clip.id);
  const latestPreview = jobs.find(job => job.kind === 'preview');
  const transcribing = transcription && !terminal.includes(transcription.state);
  const padding = Math.max(5, (initialTrim.end - initialTrim.start) * .5);
  const range = {
    start: Math.max(0, Math.min(initialTrim.start - padding, trim.start)),
    end: Math.min(video.duration, Math.max(initialTrim.end + padding, trim.end)),
  };
  const transcript = visibleCaptions.map(({caption}) => caption.text.trim()).filter(Boolean).join(' ');
  const branded = settings.layout === 'clipfrenzy';
  const autoInput = JSON.stringify([transcript, savedNote]);
  const savedTranscript = clip.captions.map(caption => caption.text.trim()).filter(Boolean).join(' ');
  const savedDraft = clip.suggested_post?.kind === 'shared_tweet' ||
    (transcript === savedTranscript && savedNote === settings.note) ? clip.suggested_post : null;
  const currentDraft = tweetDraft ? {status: 'ready', post: tweetDraft} :
    !branded && automaticDraft?.transcript === transcript ? automaticDraft.result : savedDraft;
  const post = manualPost ?? currentDraft?.post ?? emptyPost;
  const splitReady = settings.layout !== 'split' || Boolean(settings.facecam && settings.main);
  const tweet = settings.hook.trim();
  const tweetQuote = settings.show_quote ? settings.quote.trim() : '';
  const framedTweet = Boolean(tweet || tweetQuote);
  const profilePosition = framedTweet
    ? {...settings.profile_position, y: Math.min(settings.profile_position.y, profileFooterMaxY)}
    : settings.profile_position;
  const hookPosition = tweetQuote
    ? {...settings.hook_position, y: Math.min(settings.hook_position.y, quoteHookMaxY)}
    : settings.hook_position;
  const quoteOptions = [settings.quote, ...visibleCaptions.map(({caption}) => caption.text)]
    .filter(text => text && text.length <= 180);
  useEffect(() => {
    if (!sourceReady || !needsPreview || hasFullPreview || previewJob) return;
    const key = JSON.stringify([video.id, video.media_revision, clip.id]);
    if (autoPreview.current === key) return;
    autoPreview.current = key;
    let active = true;
    api('/videos/' + video.id + '/clip-preview', {...trim, full_selection: true, failed_preview_id: failedPreview || null})
      .then(refresh, error => {if (active) setError(error.message);});
    return () => {active = false;};
  }, [sourceReady, needsPreview, hasFullPreview, previewJob?.id, video.id, video.media_revision, trim.start, trim.end, failedPreview]);

  useEffect(() => {
    editor.current.scrollIntoView({block: 'start'});
    editorHeading.current.focus({preventScroll: true});
  }, []);

  useEffect(() => {
    if (!sourceReady || !video.audio) return;
    let active = true;
    api(base + '/transcribe?automatic=true').then(
      () => {if (active) refresh();},
      e => {if (active) setError(e.message);},
    );
    return () => {active = false;};
  }, [base, sourceReady, video.audio]);

  useEffect(() => {
    if (branded || manualPost || savedDraft || (transcribing && !savedNote.trim())) return;
    const [fullTranscript, note] = JSON.parse(autoInput);
    if (!fullTranscript && !note.trim()) return;
    let ignored = false;
    const timer = setTimeout(() => {
      setDraftPending(true);
      setDraftError('');
      api('/post-draft', {transcript: fullTranscript, note}).then(
        result => {if (!ignored) setAutomaticDraft({transcript: fullTranscript, result});},
        error => {if (!ignored) setDraftError(error.message);},
      ).finally(() => {if (!ignored) setDraftPending(false);});
    }, 700);
    return () => {
      ignored = true;
      clearTimeout(timer);
      setDraftPending(false);
    };
  }, [autoInput, branded, Boolean(manualPost), Boolean(savedDraft), Boolean(transcribing)]);

  async function regenerateTweet(target) {
    const edit = payload();
    const sharedPost = tweetDraft ?? (savedDraft?.kind === 'shared_tweet' ? savedDraft.post : null);
    setTweetPending(true);
    setTweetError('');
    setNotice('');
    try {
      const {tweet, post} = await api(base + '/video-tweet', {...edit, tone: settings.tweet_tone});
      if (target === 'caption') setPostEdits(null);
      if (target === 'tweet' || (!edit.editor.hook.trim() && !savedTweet.trim() && !clip.hook_edited) ||
          (sharedPost && (tweetDraft || !clip.hook_edited) && edit.editor.hook === formatPostText(sharedPost))) {
        setSettings(current => current.hook === edit.editor.hook ? {...current, hook: tweet} : current);
      }
      setTweetDraft(post);
    } catch (e) {
      if (target === 'caption') setDraftError(e.message);
      else setTweetError(e.message);
    } finally {
      setTweetPending(false);
    }
  }

  async function regeneratePost() {
    setDraftError('');
    if (branded) return regenerateTweet('caption');
    const prior = postEdits;
    setDraftPending(true);
    try {
      const result = await api('/post-draft', {transcript, note: settings.note});
      setAutomaticDraft({transcript, result});
      if (result.post) {
        setPostEdits(current => current === prior ? result.post : current);
      }
    } catch (e) {
      setDraftError(e.message);
    } finally {
      setDraftPending(false);
    }
  }

  useEffect(() => {
    setFrameReady(false);
    setPlaying(false);
  }, [mediaUrl]);

  useEffect(() => {
    const element = videoRef.current;
    const ctx = preview.current?.getContext('2d');
    let frame;
    function draw() {
      cancelAnimationFrame(frame);
      if (!element) return;
      if (!element.paused && element.currentTime + offset >= visibleEnd) {
        element.pause();
        element.currentTime = Math.max(0, trim.start - offset);
        return;
      }
      if (ctx && splitReady && !element.seeking && element.readyState >= 2 && element.videoWidth) {
        ctx.fillStyle = '#000';
        ctx.fillRect(0, 0, 540, 960);
        drawFit(ctx, element, settings.facecam, 0, 480);
        drawFit(ctx, element, settings.main, 480, 480);
      }
      if (!element.paused) {
        setPosition(element.currentTime + offset);
        frame = requestAnimationFrame(draw);
      }
    }
    const events = ['loadeddata', 'canplay', 'seeked', 'playing', 'pause', 'resize'];
    events.forEach(event => element?.addEventListener(event, draw));
    draw();
    return () => {
      cancelAnimationFrame(frame);
      events.forEach(event => element?.removeEventListener(event, draw));
    };
  }, [mediaUrl, offset, trim.start, visibleEnd, settings.layout, settings.facecam, settings.main, splitReady]);

  async function run(callback, succeeded) {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      await callback();
      await refresh();
      succeeded?.();
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }

  function seek(at) {
    const target = Math.max(offset, Math.min(at, mediaEnd - .001));
    const element = videoRef.current;
    if (element?.readyState) element.currentTime = target - offset;
    setPosition(target);
  }

  function updateTrim(key, value) {
    if (!Number.isFinite(value)) return;
    const minimum = Math.min(.01, trim.end - trim.start);
    const next = key === 'start'
      ? Math.max(0, Math.min(value, trim.end - minimum))
      : Math.min(video.duration, Math.max(value, trim.start + minimum));
    setTrim({...trim, [key]: next});
    videoRef.current?.pause();
    seek(key === 'start' ? next : Math.max(trim.start, next - .04));
  }

  function acceptFrame(event) {
    const element = event.currentTarget;
    if (!element.seeking && element.readyState >= 2 && element.videoWidth) setFrameReady(true);
  }

  function updatePosition(event) {
    setPosition(event.currentTarget.currentTime + offset);
  }

  async function togglePlay() {
    const element = videoRef.current;
    if (!element.paused) return element.pause();
    if (position < trim.start || position >= visibleEnd - .01) seek(trim.start);
    try {await element.play();} catch (e) {setError(e.message);}
  }

  function payload() {
    const autoPost = !branded && automaticDraft?.transcript === transcript ? automaticDraft.result.post : null;
    return {...trim, editor: {...settings, post: manualPost ?? autoPost ?? null},
      source_captions: captionEdits, tweet_draft: tweetDraft};
  }

  function saveEdits(afterSave) {
    return run(() => api(base + '/editor', payload(), 'PUT'), () => {
      setCaptionEdits(current => current === captionEdits ? null : current);
      setPostEdits(current => current === postEdits ? undefined : current);
      setTweetDraft(current => current === tweetDraft ? null : current);
      afterSave();
    });
  }

  function pendingEdits() {
    const settingsChanged = Object.keys(defaults).some(key =>
      JSON.stringify(settings[key]) !== JSON.stringify(clip.editor?.[key] ?? defaults[key]));
    if (settingsChanged || captionEdits || postEdits !== undefined || tweetDraft || trim.start !== clip.start || trim.end !== clip.end) {
      return payload();
    }
    return null;
  }

  useImperativeHandle(ref, () => ({
    pendingEdits() {
      if (busy || tweetPending) throw Error('Wait for the editor to finish.');
      return pendingEdits();
    },
  }));

  function updateSetting(key, value) {
    setSettings(previous => ({...previous, [key]: value}));
  }

  function availableCaptionSlot() {
    let start = trim.start;
    for (const {caption, index} of visibleCaptions) {
      if (caption.start - start >= .1) return {index, start, end: Math.min(start + 3, caption.start)};
      start = Math.max(start, caption.end);
    }
    const index = captionTrack.findIndex(caption => caption.start >= trim.end);
    if (trim.end - start >= .1) {
      return {index: index < 0 ? captionTrack.length : index, start, end: Math.min(start + 3, trim.end)};
    }
  }

  const captionSlot = availableCaptionSlot();

  function addCaption() {
    const {index, start, end} = captionSlot;
    setCaptionEdits([...captionTrack.slice(0, index), {start, end, text: ''}, ...captionTrack.slice(index)]);
  }

  function updateCaption(index, changes) {
    setCaptionEdits(captionTrack.map((caption, i) => index === i ? {...caption, ...changes} : caption));
  }

  function updateCaptionTime(index, key, seconds) {
    if (!Number.isFinite(seconds)) return;
    const cue = captionTrack[index];
    const at = trim.start + seconds;
    const lower = key === 'start' ? (captionTrack[index - 1]?.end ?? 0) : cue.start + .001;
    const upper = key === 'start' ? cue.end - .001 : (captionTrack[index + 1]?.start ?? video.duration);
    updateCaption(index, {[key]: Math.max(lower, Math.min(upper, at))});
    seek(Math.max(trim.start, key === 'start' ? Math.min(trim.end, at) : cue.start));
  }

  return <section id="clip-editor" className="panel portrait-editor" aria-label="Clip editor" ref={editor}>
    <div className="panelhead editor-heading">
      <div><h2 ref={editorHeading} tabIndex={-1}>Clip editor</h2><p>{stamp(trim.start)} – {stamp(trim.end)}</p></div>
      <div className="editor-buttons">
        <button disabled={busy || reviewBusy || tweetPending} onClick={() => saveEdits(() => setNotice('Edits saved.'))}>Save edits</button>
        <button disabled={busy || reviewBusy || tweetPending}
          onClick={() => pendingEdits() ? saveEdits(onClose) : onClose()}>Close editor</button>
      </div>
    </div>
    {error && <p className="error-text" role="alert">{error}</p>}
    {notice && <p className="editor-notice" role="status">{notice}</p>}
    {editorExport?.state === 'failed' && <p className="error-text" role="alert">MP4 export failed. Try again.</p>}
    {needsPreview && latestPreview?.state === 'failed' && <p className="error-text" role="alert">Clip preview preparation failed. Try again.</p>}
    <fieldset className="editor-grid" disabled={reviewBusy || tweetPending}>
      <div className="editor-media">
        <div className={'portrait-stage' + (branded ? ' with-tweet-editor' : '')}>
          <div className={'portrait-preview' + (branded ? ' clipfrenzy-preview' : '')}>
            {mediaUrl && <video ref={videoRef} key={mediaUrl} src={mediaUrl} preload="auto" playsInline
              className={'editor-video-source' + (settings.layout === 'split' ? ' split-source' : '')}
              aria-hidden={settings.layout === 'split'} aria-label="Portrait video" onError={onMediaError}
              onLoadedMetadata={event => {
                checkVideoTrack(event);
                if (Math.abs(event.currentTarget.currentTime + offset - trim.start) > .001) seek(trim.start);
              }}
              onLoadedData={acceptFrame} onCanPlay={acceptFrame}
              onSeeked={event => {updatePosition(event); acceptFrame(event);}} onTimeUpdate={updatePosition}
              onPlaying={() => setPlaying(true)} onPause={() => setPlaying(false)}
              onEnded={() => {setPlaying(false); seek(trim.start);}}/>}
            {settings.layout === 'split' && <canvas ref={preview} width="540" height="960" aria-label="Portrait preview"/>}
            {!canPlay && <div className="portrait-placeholder">
              {!sourceReady ? 'Source unavailable' : previewJob ? 'Preparing preview…' :
                needsPreview ? 'Preview unavailable' : 'Loading preview…'}
            </div>}
            {branded && <>
              {framedTweet && <TweetFrame profile={profilePosition} hook={hookPosition}
                hasQuote={Boolean(tweetQuote)} clipId={clip.id}/>}
              <BrandBlock part="profile" position={profilePosition} maxY={framedTweet ? profileFooterMaxY : undefined}
                onMove={value => updateSetting('profile_position', value)}
                params={{v: avatarId || ''}} label="Move ClipFrenzy profile" alt="ClipFrenzy, @clipfrenzy420"/>
              {(tweet || tweetQuote) && <BrandBlock part="hook"
                position={hookPosition} maxY={tweetQuote ? quoteHookMaxY : undefined}
                onMove={value => updateSetting('hook_position', value)}
                params={{hook: tweet, quote: tweetQuote}}
                label="Move on-video tweet"
                alt={[tweet, tweetQuote].filter(Boolean).join(', ')}/>}
            </>}
            {canPlay && subtitle && <div className={'portrait-subtitle ' + settings.subtitle_style}
              style={branded ? {top: video.clipfrenzy_subtitle_center * 100 / brandHeight + '%'} : undefined}>{subtitle}</div>}
          </div>
          <div className="portrait-sidebar">
            {branded && <div className="tweet-editor">
              <label>On-video tweet
                <textarea rows={3} maxLength={140} value={settings.hook}
                  placeholder={clip.suggested_post?.tweet_issue}
                  aria-describedby="tweet-preview-hint" onChange={event => updateSetting('hook', event.target.value)}/>
              </label>
              <p className="hint" id="tweet-preview-hint">{tweet ? 'The video preview updates as you type.' :
                'Needs editing. Write an on-video tweet or add a What happened? note and regenerate before exporting.'}</p>
              <TweetToneSelect value={settings.tweet_tone} onChange={tone => updateSetting('tweet_tone', tone)}/>
              <div className="editor-buttons">
                <button aria-label="Regenerate on-video tweet" disabled={tweetPending || busy}
                  onClick={() => regenerateTweet('tweet')}>Regenerate on-video tweet</button>
                {tweetPending && <span className="hint" role="status">Writing the tweet locally…</span>}
              </div>
              {tweetError && <p className="error-text" role="alert">{tweetError}</p>}
            </div>}
            <div className="portrait-actions">
              <button className="primary" disabled={!sourceReady || busy || !splitReady || (branded && !tweet)}
                onClick={() => run(() => api(base + '/export', {edit: payload()}), () => {
                  setCaptionEdits(current => current === captionEdits ? null : current);
                  setPostEdits(current => current === postEdits ? undefined : current);
                  setTweetDraft(current => current === tweetDraft ? null : current);
                  setNotice('Export queued. Download it from Export history when it finishes.');
                })}>Export MP4</button>
              <span>9:16 · 1080 × 1920</span>
              <button disabled={!canPlay} onClick={togglePlay}>{playing ? 'Pause' : 'Play'}</button>
              {needsPreview && !hasFullPreview && sourceReady && <button disabled={busy || Boolean(previewJob)}
                onClick={() => run(() => api('/videos/' + video.id + '/clip-preview',
                  {...trim, full_selection: true, failed_preview_id: failedPreview || null}))}>
                {previewJob ? 'Preparing preview…' : 'Rebuild preview'}
              </button>}
            </div>
          </div>
        </div>
        <Timeline {...trim} position={Math.max(range.start, Math.min(range.end, position))} range={range}
          updateTrim={updateTrim} seek={at => {videoRef.current?.pause(); seek(at);}}/>
        <div className="settings bounds">
          {['start', 'end'].map(key => <label key={key}>{key} (seconds)
            <input type="number" step=".01" min="0" max={video.duration} value={Number(trim[key].toFixed(3))}
              onChange={event => updateTrim(key, event.target.valueAsNumber)}/>
          </label>)}
        </div>
      </div>
      <div className="editor-controls">
        <details className="editor-section saved-framing">
          <summary>{clip.editor?.layout === 'split' ? 'Saved split layout' : 'Framing'}</summary>
          <div className="framing-picker">
            <div className="editor-buttons" aria-label="Framing layout">
              <button aria-pressed={branded} onClick={() => updateSetting('layout', 'clipfrenzy')}>ClipFrenzy</button>
              <button aria-pressed={settings.layout === 'full'} onClick={() => updateSetting('layout', 'full')}>Full Frame</button>
              <button aria-pressed={settings.layout === 'split'} onClick={() => updateSetting('layout', 'split')}>Facecam + Main Video</button>
            </div>
            {settings.layout === 'split' && (frameReady ?
              <FramingPicker key={mediaUrl} videoRef={videoRef} mediaUrl={mediaUrl} playing={playing} regions={settings}
                active={activeRegion} setActive={region => {videoRef.current?.pause(); setActiveRegion(region);}}
                chooseRegion={(key, region) => {
                  updateSetting(key, region);
                  if (key === 'facecam' && !settings.main) setActiveRegion('main');
                }}/> : <p className="hint">Load the preview to select both regions.</p>)}
          </div>
        </details>
        {branded && <div className="editor-section clipfrenzy-fields">
          <h3>ClipFrenzy</h3>
          <p className="hint">Drag the profile and tweet in the preview. Save edits to keep your changes.</p>
          <label>Exact transcript quote
            <select value={settings.quote} onChange={event => {
              const quote = event.target.value;
              setSettings(current => ({...current, quote, show_quote: Boolean(quote)}));
            }}>
              <option value="">Choose a line</option>
              {[...new Set(quoteOptions)].map(text => <option key={text} value={text}>{text}</option>)}
            </select>
          </label>
          <label className="check"><input type="checkbox" checked={settings.show_quote} disabled={!settings.quote}
            onChange={event => updateSetting('show_quote', event.target.checked)}/> Show transcript quote</label>
        </div>}
        <div className="editor-section">
          <div className="panelhead">
            <h3>Subtitles</h3>
            <label className="check"><input type="checkbox" checked={settings.subtitles}
              onChange={event => updateSetting('subtitles', event.target.checked)}/> Show subtitles</label>
          </div>
          <div className="editor-buttons" aria-label="Subtitle style">
            {['clean', 'bold'].map(style => <button key={style} aria-pressed={settings.subtitle_style === style}
              onClick={() => updateSetting('subtitle_style', style)}>{style === 'clean' ? 'Clean' : 'Bold'}</button>)}
          </div>
          {transcribing && <p className="hint" role="status">Transcribing with local Whisper…</p>}
          {!transcribing && !visibleCaptions.length && <p className="hint">
            {transcription?.state === 'failed' ? transcription.error :
              clip.transcribed ? 'No captions in this selection.' : video.audio ? 'No captions yet.' : 'This video has no audio track.'}
          </p>}
          <div className="caption-list">
            {visibleCaptions.map(({caption, index}) => <div className="caption-row" key={index}>
              <div className="caption-times">
                <span>{stamp(Math.max(trim.start, caption.start) - trim.start)} – {stamp(Math.min(trim.end, caption.end) - trim.start)}</span>
                <button className="seek-caption" onClick={() => {
                  videoRef.current?.pause();
                  seek(Math.max(trim.start, caption.start));
                }}>Preview</button>
                <button aria-label={'Remove caption ' + (index + 1)}
                  onClick={() => setCaptionEdits(captionTrack.filter((_, i) => i !== index))}>×</button>
              </div>
              <textarea aria-label={'Caption ' + (index + 1)} maxLength={2000} value={caption.text}
                onFocus={() => {videoRef.current?.pause(); seek(Math.max(trim.start, caption.start));}}
                onChange={event => updateCaption(index, {text: event.target.value})}/>
              <details className="caption-timing">
                <summary>Timing</summary>
                <div className="settings">
                  {['start', 'end'].map(key => <label key={key}>{key === 'start' ? 'Start' : 'End'} (seconds from trim)
                    <input type="number" step=".01" value={Number((caption[key] - trim.start).toFixed(3))}
                      onChange={event => updateCaptionTime(index, key, event.target.valueAsNumber)}/>
                  </label>)}
                </div>
              </details>
            </div>)}
          </div>
          <div className="editor-buttons">
            <button disabled={transcribing || !captionSlot} onClick={addCaption}>Add caption</button>
            {video.audio && !transcribing && !captionTrack.length && !clip.transcribed && <button disabled={!sourceReady || busy}
              onClick={() => run(() => api(base + '/transcribe'))}>Transcribe</button>}
            <a href={'/api' + base + '/subtitles'}>Download SRT</a>
          </div>
        </div>
        <div className="editor-section post-fields">
          <h3>TikTok post text</h3>
          {draftPending && <p className="hint" role="status">Writing a draft locally…</p>}
          {draftError && <p className="error-text" role="alert">{draftError}</p>}
          {currentDraft?.status === 'model_missing' && <p className="hint">Set up the local drafting model in the README to generate text here.</p>}
          {!draftPending && (currentDraft?.status === 'needs_note' ||
            (!manualPost && !transcribing && !transcript && !settings.note.trim())) &&
            <p className="hint">Add a short note describing what happened on screen, then regenerate.</p>}
          <label>Description<textarea value={post.description} maxLength={2200}
            onChange={event => setPostEdits({...post, description: event.target.value})}/></label>
          <label>Hashtags<input value={post.hashtags} maxLength={500}
            onChange={event => setPostEdits({...post, hashtags: event.target.value})}/></label>
          <label>What happened? <span className="field-detail">Optional context</span>
            <textarea value={settings.note} maxLength={500} onChange={event => updateSetting('note', event.target.value)}/>
          </label>
          <div className="editor-buttons">
            <button disabled={draftPending || (!settings.note.trim() && !transcript && !(branded && clip.overview?.trim()))}
              onClick={regeneratePost}>Regenerate caption</button>
            <button disabled={!post.description && !post.hashtags} onClick={async () => {
              setError('');
              try {
                await navigator.clipboard.writeText(formatPostText(post));
                setNotice('Post text copied.');
              } catch (e) {setError(e.message);}
            }}>Copy</button>
          </div>
        </div>
      </div>
    </fieldset>
  </section>;
}
