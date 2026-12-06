import React, {useEffect, useRef, useState} from 'react';
import {formatPostText} from './postText.js';

import PrepareTikTokPost from './PrepareTikTokPost.jsx';

const reviewLabels = {unreviewed: 'Unreviewed', kept: 'Kept', skipped: 'Skipped'};

function ClipPlayer({path, ready, onPlay, tweetPreview}) {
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
    {tweetPreview && <img className="result-tweet-preview" src={tweetPreview} alt="" draggable={false}/>}
    {!started && <button type="button" className="result-play" onClick={play} disabled={starting || !ready}>
      {starting ? 'Loading preview…' : <><span aria-hidden="true">▶</span> {failed ? 'Retry preview' : 'Play'}</>}
    </button>}
    {failed && <p className="result-media-error" role="status">Preview unavailable. Try again.</p>}
  </div>;
}

export default function SuggestedClip({
  clip, sourceRevision, avatarId, label, index, formatTime, selected, sourceReady, busy, api, refresh, onEdit, onReview, onDelete, onPlay, onPrepare,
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
  const [tweetDraft, setTweetDraft] = useState(null);
  const [savingTweet, setSavingTweet] = useState(false);
  const [tweetError, setTweetError] = useState('');
  const [preparingPost, setPreparingPost] = useState(false);
  const draft = (draftResponse?.revision === clip.revision ? draftResponse.result : null) ?? clip.suggested_post;
  const branded = clip.editor?.layout === 'clipfrenzy';
  const hook = clip.editor?.hook?.trim();
  const needsHook = branded && !hook;
  const tweetIssue = draft?.tweet_issue ?? clip.suggested_post?.tweet_issue;
  const tweetCue = draft?.tweet_cue ?? clip.suggested_post?.tweet_cue;
  const editingTweet = tweetDraft !== null;
  const emptyTweet = editingTweet && !tweetDraft.trim();
  const manualPost = clip.editor?.post;
  const post = manualPost ?? draft?.post ?? clip.suggested_post?.post;
  const postText = formatPostText(post);
  const complete = Boolean(post?.description?.trim() && post?.hashtags?.trim());
  const overview = clip.overview ?? draft?.overview ?? '';
  const canBackfillTweet = branded && overview.trim() && clip.suggested_post?.kind !== 'shared_tweet';
  const needsBackfill = draftResponse?.revision !== clip.revision &&
    (canBackfillTweet || (!manualPost && !complete && !draft?.version));
  const draftingBeforePreview = canBackfillTweet && (needsBackfill || draftPending);
  const draftStatus = manualPost ? 'ready' : draft?.status ?? 'needs_note';
  const title = clip.title || (!branded && draft?.title) ||
    (clip.score === null ? 'Manual clip' : label || 'Suggested clip') + ' ' + (index + 1);
  const mediaVersion = [clip.revision, sourceRevision, clip.editor?.layout === 'clipfrenzy' ? avatarId : null].join(':');
  const mediaPath = asset => `/api/clips/${clip.id}/card-media/${asset}?v=${encodeURIComponent(mediaVersion)}`;
  const tweetPreview = editingTweet ? `/api/clips/${clip.id}/tweet-preview?` +
    new URLSearchParams({hook: tweetDraft, v: mediaVersion}) : undefined;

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
      .then(async result => {
        setDraftResponse({revision, result});
        await refresh();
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

  async function submitReview(decision) {
    if (await onReview(decision, details, tweetDraft)) {
      setDetails(null);
      setTweetDraft(null);
    }
  }

  async function saveTweet(event) {
    event.preventDefault();
    if (emptyTweet) return;
    setSavingTweet(true);
    setTweetError('');
    try {
      await api('/clips/' + clip.id + '/details', {hook: tweetDraft}, 'PUT');
      await refresh();
      setTweetDraft(null);
    } catch (error) {
      setTweetError(error.message);
    } finally {
      setSavingTweet(false);
    }
  }

  const duration = clip.end - clip.start;
  const durationLabel = duration >= 60 ? formatTime(duration) : Number(duration.toFixed(1)) + ' s';
  return <article ref={card} className={'result-card' + (selected ? ' result-selected' : '')}
    aria-labelledby={'title-' + clip.id}>
    <div className="result-preview">
      {sourceReady ? <ClipPlayer key={mediaVersion} path={mediaPath} ready={nearby && !draftingBeforePreview}
        onPlay={onPlay} tweetPreview={tweetPreview}/> :
        <div className="result-player result-unavailable">Source unavailable</div>}
      <div className="review-actions" role="group" aria-label="Clip review">
        {onReview && <>
          <button type="button" className="primary" disabled={busy || savingDetails || savingTweet || emptyTweet}
            onClick={() => submitReview('kept')}>Keep</button>
          <button type="button" disabled={busy || savingDetails || savingTweet || emptyTweet}
            onClick={() => submitReview('skipped')}>Skip</button>
        </>}
        <button type="button" className="review-trash" disabled={busy || savingDetails || savingTweet} onClick={onDelete}>Trash</button>
      </div>
    </div>
    <div className="result-details">
      {label && <span className="result-type">{label}</span>}
      <div className="result-heading">
        <h3 id={'title-' + clip.id}>{title}</h3>
        {!details && <button type="button" className="result-details-button" disabled={busy} onClick={() => {
          setDetailsError('');
          setDetails({title: needsHook && !clip.gallery_title ? '' : title, overview});
        }}>Edit details</button>}
      </div>
      <dl className="result-meta">
        <div><dt>Source</dt><dd>{formatTime(clip.start)} – {formatTime(clip.end)}</dd></div>
        <div><dt>Duration</dt><dd>{durationLabel}</dd></div>
        <div><dt>Review</dt><dd>{reviewLabels[clip.review_status]}</dd></div>
        {needsHook && <div><dt>On-video tweet</dt><dd>Needs editing</dd></div>}
      </dl>
      {needsHook && tweetIssue && !editingTweet && <p className="hint">{tweetIssue}</p>}
      {needsHook && tweetCue && <p className="hint">Caption cue <q>{tweetCue}</q></p>}
      {details ? <form className="result-detail-form" onSubmit={saveDetails}>
        <label>Gallery title
          <input required maxLength={140} value={details.title} disabled={busy}
          onChange={event => setDetails({...details, title: event.target.value})}/></label>
        <label>Clip overview<textarea maxLength={450} value={details.overview} disabled={busy}
          onChange={event => setDetails({...details, overview: event.target.value})}/></label>
        <div className="result-actions">
          <button className="primary" disabled={busy || savingDetails || !details.title.trim()}>Save details</button>
          <button type="button" disabled={busy || savingDetails} onClick={() => setDetails(null)}>Cancel</button>
        </div>
        {detailsError && <p role="alert" className="error-text">{detailsError}</p>}
      </form> : <div className="result-overview">
        <h4>Clip overview</h4>
        <p>{overview || 'Add an overview in Edit details.'}</p>
      </div>}
      {editingTweet && <form className="result-tweet-form" onSubmit={saveTweet}>
        <label>On-video tweet
          <textarea autoFocus required rows={2} maxLength={140} value={tweetDraft} disabled={busy || savingTweet}
            placeholder={tweetIssue}
            onChange={event => setTweetDraft(event.target.value)}/>
        </label>
        <div className="result-actions">
          <button type="submit" className="primary" disabled={busy || savingTweet || emptyTweet}>Save tweet</button>
          <button type="button" disabled={busy || savingTweet} onClick={() => setTweetDraft(null)}>Cancel tweet</button>
        </div>
        {tweetError && <p role="alert" className="error-text">{tweetError}</p>}
      </form>}
      <div className="result-post">
        <h4>TikTok post text</h4>
        {postText ? <pre className="result-post-text">{postText}</pre> :
          <p className="muted">{draftPending ? 'Writing post text…' :
            draftStatus === 'failed' ? 'The draft could not be generated.' : 'Add context in Prepare TikTok post.'}</p>}
        <div className="result-actions">
          <button type="button" className="result-copy" disabled={!postText} onClick={copyPost}>Copy post text</button>
          <button type="button" disabled={busy || editingTweet || draftingBeforePreview} onClick={onEdit}>Edit clip</button>
          {branded && !editingTweet && <button type="button" disabled={busy || selected} onClick={() => {
            setTweetError('');
            setTweetDraft(hook || '');
          }}>Edit tweet</button>}
          <button type="button" className="primary" disabled={busy || editingTweet} onClick={openPost}
            aria-busy={draftPending}>Prepare TikTok post</button>
          {copyState && <span role="status" className="result-copy-status">{copyState}</span>}
        </div>
      </div>
    </div>
    {preparingPost && <PrepareTikTokPost clipId={clip.id} mediaRevision={mediaVersion} title={title} postText={postText}
      needsHook={needsHook}
      sourceReady={sourceReady} api={api} refresh={refresh}
      draftStatus={draftStatus} draftPending={draftPending} onDraft={requestDraft}
      onClose={() => setPreparingPost(false)}
      preview={sourceReady ? <ClipPlayer key={mediaVersion} path={mediaPath} ready onPlay={onPlay}/> :
        <div className="result-player result-unavailable">Source unavailable</div>}/>}
  </article>;
}
