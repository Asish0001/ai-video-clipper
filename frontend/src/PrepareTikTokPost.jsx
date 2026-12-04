import React, {useEffect, useId, useRef, useState} from 'react';
import {formatPostText, parsePostText} from './postText.js';

const studio = 'https://www.tiktok.com/tiktokstudio/upload';
const inboxGuide = 'https://developers.tiktok.com/docs/en/content-posting-api-get-started-upload-content';

export default function PrepareTikTokPost({
  clipId, mediaRevision, title, postText, preview, sourceReady, needsHook, api, refresh, onClose,
  draftStatus, draftPending, onDraft,
}) {
  const dialog = useRef(null);
  const heading = useId();
  const [editedCaption, setEditedCaption] = useState(null);
  const [savedOverride, setSavedOverride] = useState(null);
  const savedCaption = savedOverride ?? postText;
  const caption = editedCaption ?? savedCaption;
  const [saving, setSaving] = useState(false);
  const [requestingExport, setRequestingExport] = useState(false);
  const [exportStatus, setExportStatus] = useState(null);
  const [statusVersion, setStatusVersion] = useState(0);
  const [notice, setNotice] = useState('');
  const [addingContext, setAddingContext] = useState(false);
  const [context, setContext] = useState('');
  const [error, setError] = useState('');
  const formattedCaption = formatPostText(parsePostText(caption));
  const mediaStatus = exportStatus?.revision === mediaRevision ? exportStatus : null;
  const exportId = needsHook ? null : mediaStatus?.export_id;
  const exporting = requestingExport || ['queued', 'exporting'].includes(mediaStatus?.state);
  const base = '/clips/' + clipId;

  useEffect(() => {
    const element = dialog.current;
    element.showModal();
    return () => {if (element.open) element.close();};
  }, []);

  useEffect(() => {
    let active = true;
    let timer;
    async function loadExportStatus() {
      try {
        const status = await api(base + '/tiktok-export', undefined, 'GET');
        if (!active) return;
        setExportStatus({...status, revision: mediaRevision});
        if (['queued', 'exporting'].includes(status.state)) {
          timer = setTimeout(loadExportStatus, 1000);
        }
      } catch {
        if (active) setExportStatus({state: 'idle', revision: mediaRevision});
      }
    }
    loadExportStatus();
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [base, mediaRevision, statusVersion]);

  async function saveCaption() {
    setNotice('');
    setError('');
    const post = parsePostText(caption);
    if (post.description.length > 2200 || post.hashtags.length > 500) {
      setError('Use up to 2,200 characters for the caption and 500 for the hashtag line.');
      return;
    }
    setSaving(true);
    try {
      await api(base + '/post-text', post, 'PUT');
      setSavedOverride(formattedCaption);
      setEditedCaption(null);
      setNotice('Caption saved.');
      await refresh();
    } catch {
      setError('Couldn’t save the caption. Try again.');
    } finally {
      setSaving(false);
    }
  }

  async function copyCaption() {
    setNotice('');
    setError('');
    try {
      await navigator.clipboard.writeText(formattedCaption);
      setNotice('Post text copied.');
    } catch {
      setError('Couldn’t copy post text. Try again.');
    }
  }

  async function generateDraft(options) {
    setNotice('');
    setError('');
    const result = await onDraft(options);
    if (result.status === 'ready') {
      setAddingContext(false);
      setNotice('Draft ready.');
    }
  }

  async function prepareMp4() {
    setRequestingExport(true);
    setError('');
    try {
      const job = await api(base + '/export?tiktok=true', {});
      setExportStatus({state: job.state, export_id: job.state === 'completed' ? job.id : undefined,
        revision: mediaRevision});
      setStatusVersion(version => version + 1);
      await refresh();
    } catch (e) {
      setError(e.message);
    } finally {
      setRequestingExport(false);
    }
  }

  function closeDialog() {
    dialog.current.close();
    onClose();
  }

  return <dialog ref={dialog} className="tiktok-dialog" aria-labelledby={heading} onClose={onClose}
    onCancel={event => {event.preventDefault(); closeDialog();}}>
    <div className="tiktok-dialog-header">
      <div>
        <h2 id={heading}>Prepare TikTok post</h2>
        <p>{title}</p>
      </div>
      <button type="button" onClick={closeDialog}>Close</button>
    </div>
    <div className="tiktok-dialog-grid">
      {preview}
      <div className="tiktok-dialog-fields">
        <label>Caption and hashtags
          <textarea rows={7} maxLength={2701} value={caption} disabled={saving}
            onChange={event => {
              setEditedCaption(event.target.value);
              setNotice('');
            }}/>
        </label>
        <div className="result-actions">
          {!exportId && <button type="button" disabled={!formattedCaption} onClick={copyCaption}>Copy caption &amp; hashtags</button>}
          <button type="button" disabled={saving || formattedCaption === savedCaption} onClick={saveCaption}>Save caption</button>
        </div>
        {draftPending && <p className="hint" role="status">Writing post text…</p>}
        {!draftPending && draftStatus === 'failed' && <div className="result-actions">
          <p className="error-text" role="alert">Couldn’t generate post text.</p>
          <button type="button" onClick={() => generateDraft({retry: true})}>Retry</button>
        </div>}
        {!draftPending && draftStatus === 'needs_note' && !addingContext && <div className="result-actions">
          <p className="hint">This clip needs a little more context.</p>
          <button type="button" onClick={() => setAddingContext(true)}>Add context</button>
        </div>}
        {addingContext && <div className="tiktok-dialog-context">
          <label>What happens in the clip?
            <textarea rows={3} maxLength={500} value={context}
              onChange={event => setContext(event.target.value)}/>
          </label>
          <div className="result-actions">
            <button type="button" disabled={draftPending || !context.trim()}
              onClick={() => generateDraft({note: context.trim()})}>Generate draft</button>
            <button type="button" onClick={() => setAddingContext(false)}>Cancel</button>
          </div>
        </div>}
        <div className="tiktok-dialog-export">
          <h3>Portrait MP4 <span>1080 × 1920</span></h3>
          {exportId ? <div className="result-actions result-downloads">
            <a className="button" href={'/api/exports/' + exportId + '/download'}>Download MP4</a>
            <button type="button" disabled={!formattedCaption} onClick={copyCaption}>Copy caption &amp; hashtags</button>
            <a className="button" href={studio} target="_blank" rel="noopener noreferrer">Open TikTok Studio</a>
          </div> : <button type="button" className="primary" disabled={!sourceReady || exporting || needsHook} onClick={prepareMp4}>
            {exporting ? 'Preparing MP4…' : 'Prepare MP4'}
          </button>}
          {needsHook && <p className="hint">Add an on-video tweet in the clip editor before preparing this MP4.</p>}
          <p className="hint">
            Inbox upload requires a TikTok developer app with Content Posting API approval for <code>video.upload</code>
            {' '}and authorization from the TikTok account. <a href={inboxGuide} target="_blank" rel="noopener noreferrer">Inbox requirements</a>
          </p>
        </div>
        {notice && <p className="result-copy-status" role="status">{notice}</p>}
        {error && <p className="error-text" role="alert">{error}</p>}
        {!error && mediaStatus?.state === 'failed' && !exporting &&
          <p className="error-text" role="alert">TikTok export failed. Try preparing the MP4 again.</p>}
      </div>
    </div>
  </dialog>;
}
