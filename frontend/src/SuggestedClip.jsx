import React, {useEffect, useRef, useState} from 'react';
import {formatPostText} from './postText.js';

import PrepareTikTokPost from './PrepareTikTokPost.jsx';

function ClipPlayer({path, ready, onPlay}) {
  const player = useRef(null);
  const [starting, setStarting] = useState(false);
  const [started, setStarted] = useState(false);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    const element = player.current;
    return () => element.pause();
  }, []);

  async function play() {
    const video = player.current;
    if (!video.getAttribute('src')) video.src = path('preview.mp4');
    else if (failed) video.load();
    setStarting(true);
    setFailed(false);
    onPlay(video);
    try {
      await video.play();
      setStarted(true);
    } catch (error) {
      if (error.name !== 'AbortError') setFailed(true);
    } finally {
      setStarting(false);
    }
  }

  return <div className="result-player">
    <video ref={player} poster={ready ? path('poster.jpg') : undefined}
      preload="none" playsInline aria-label="Portrait clip preview" controls={started}
      onPlay={event => onPlay(event.currentTarget)}
      onError={() => {setFailed(true); setStarted(false);}}/>
    {!started && <button type="button" className="result-play" onClick={play} disabled={starting || !ready}>
      {starting ? 'Loading preview…' : <><span aria-hidden="true">▶</span> {failed ? 'Retry preview' : 'Play'}</>}
    </button>}
    {failed && <p className="result-media-error" role="status">Preview unavailable. Try again.</p>}
  </div>;
}

export default function SuggestedClip({
  clip, sourceRevision, avatarId, label, index, formatTime, selected, sourceReady, busy, api, refresh, onEdit, onDelete, onPlay, onPrepare,
}) {
  const card = useRef(null);
  const [nearby, setNearby] = useState(false);
  const [draftPending, setDraftPending] = useState(false);
  const [draftResponse, setDraftResponse] = useState(null);
  const draftRequest = useRef(null);
  const [copyState, setCopyState] = useState('');
  const [details, setDetails] = useState(null);
  const [savingDetails, setSavingDetails] = useState(false);
  const [detailsError, setDetailsError] = useState('');
  const [preparingPost, setPreparingPost] = useState(false);
  const draft = (draftResponse?.revision === clip.revision ? draftResponse.result : null) ?? clip.suggested_post;
  const branded = clip.editor?.layout === 'clipfrenzy';
  const manualPost = clip.editor?.post;
  const post = manualPost ?? draft?.post ?? clip.suggested_post?.post;
  const postText = formatPostText(post);
  const complete = Boolean(post?.description?.trim() && post?.hashtags?.trim());
  const needsBackfill = !manualPost && !complete && !draft?.version && draftResponse?.revision !== clip.revision;
  const draftStatus = manualPost ? 'ready' : draft?.status ?? 'needs_note';
  const title = clip.title || draft?.title || (clip.score === null ? 'Manual clip' : label || 'Suggested clip') + ' ' + (index + 1);
  const overview = clip.overview ?? draft?.overview ?? '';
  const mediaVersion = [clip.revision, sourceRevision, clip.editor?.layout === 'clipfrenzy' ? avatarId : null].join(':');
  const mediaPath = asset => `/api/clips/${clip.id}/card-media/${asset}?v=${encodeURIComponent(mediaVersion)}`;

  useEffect(() => {
    if (!('IntersectionObserver' in window)) {
      setNearby(true);
      return;
    }
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) {
        setNearby(true);
        observer.disconnect();
      }
    }, {rootMargin: '200px'});
    observer.observe(card.current);
    return () => observer.disconnect();
  }, []);

  function requestDraft(options = {}) {
    if (draftRequest.current) return draftRequest.current;
    const revision = clip.revision;
    setDraftPending(true);
    const request = api('/clips/' + clip.id + '/suggested-post', options)
      .then(result => {
        setDraftResponse({revision, result});
        refresh();
        return result;
      })
      .catch(() => {
        const result = {status: 'failed'};
        setDraftResponse({revision, result});
        return result;
      })
      .finally(() => {
        draftRequest.current = null;
        setDraftPending(false);
      });
    draftRequest.current = request;
    return request;
  }

  useEffect(() => {
    if (nearby && needsBackfill) requestDraft();
  }, [nearby, needsBackfill, clip.revision]);

  async function openPost() {
    onPrepare();
    if (needsBackfill || draftRequest.current) await requestDraft();
    setPreparingPost(true);
  }

  async function copyPost() {
    setCopyState('');
    try {
      await navigator.clipboard.writeText(postText);
      setCopyState('Copied');
    } catch {
      setCopyState('Could not copy post text.');
    }
  }

  async function saveDetails(event) {
    event.preventDefault();
    setSavingDetails(true);
    setDetailsError('');
    try {
      await api('/clips/' + clip.id + '/details', details, 'PUT');
      await refresh();
      setDetails(null);
    } catch {
      setDetailsError('Couldn’t save clip details. Try again.');
    } finally {
      setSavingDetails(false);
    }
  }

  const duration = clip.end - clip.start;
  const durationLabel = duration >= 60 ? formatTime(duration) : Number(duration.toFixed(1)) + ' s';
  return <article ref={card} className={'result-card' + (selected ? ' result-selected' : '')}
    aria-labelledby={'title-' + clip.id}>
    {sourceReady ? <ClipPlayer key={mediaVersion} path={mediaPath} ready={nearby} onPlay={onPlay}/> :
      <div className="result-player result-unavailable">Source unavailable</div>}
    <div className="result-details">
      {label && <span className="result-type">{label}</span>}
      <div className="result-heading">
        <h3 id={'title-' + clip.id}>{title}</h3>
        {!details && <button type="button" className="result-details-button" onClick={() => {
          setDetailsError('');
          setDetails({title, overview});
        }}>Edit details</button>}
      </div>
      <dl className="result-meta">
        <div><dt>Source</dt><dd>{formatTime(clip.start)} – {formatTime(clip.end)}</dd></div>
        <div><dt>Duration</dt><dd>{durationLabel}</dd></div>
      </dl>
      {details ? <form className="result-detail-form" onSubmit={saveDetails}>
        <label>{branded ? 'Clip title and on-video tweet' : 'Clip title'}
          <input required maxLength={branded ? 140 : 100} value={details.title}
          onChange={event => setDetails({...details, title: event.target.value})}/></label>
        <label>Clip overview<textarea maxLength={450} value={details.overview}
          onChange={event => setDetails({...details, overview: event.target.value})}/></label>
        <div className="result-actions">
          <button className="primary" disabled={savingDetails || !details.title.trim()}>Save details</button>
          <button type="button" disabled={savingDetails} onClick={() => setDetails(null)}>Cancel</button>
        </div>
        {detailsError && <p role="alert" className="error-text">{detailsError}</p>}
      </form> : <div className="result-overview">
        <h4>Clip overview</h4>
        <p>{overview || 'Add an overview in Edit details.'}</p>
      </div>}
      <div className="result-post">
        <h4>TikTok post text</h4>
        {postText ? <pre className="result-post-text">{postText}</pre> :
          <p className="muted">{draftPending ? 'Writing post text…' :
            draftStatus === 'failed' ? 'The draft could not be generated.' : 'Add context in Prepare TikTok post.'}</p>}
        <div className="result-actions">
          <button type="button" className="result-copy" disabled={!postText} onClick={copyPost}>Copy post text</button>
          <button type="button" onClick={onEdit}>Edit clip</button>
          <button type="button" className="primary" onClick={openPost}
            aria-busy={draftPending}>Prepare TikTok post</button>
          {copyState && <span role="status" className="result-copy-status">{copyState}</span>}
        </div>
      </div>
      <button type="button" className="result-delete" disabled={busy} onClick={onDelete} aria-label={'Delete ' + title}>Delete</button>
    </div>
    {preparingPost && <PrepareTikTokPost clipId={clip.id} mediaRevision={mediaVersion} title={title} postText={postText}
      sourceReady={sourceReady} api={api} refresh={refresh}
      draftStatus={draftStatus} draftPending={draftPending} onDraft={requestDraft}
      onClose={() => setPreparingPost(false)}
      preview={sourceReady ? <ClipPlayer key={mediaVersion} path={mediaPath} ready onPlay={onPlay}/> :
        <div className="result-player result-unavailable">Source unavailable</div>}/>}
  </article>;
}
