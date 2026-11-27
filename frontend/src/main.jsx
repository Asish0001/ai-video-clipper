import React,{useState,useEffect,useRef} from 'react';
import {createRoot} from 'react-dom/client';
import './style.css';
const initial={count:5,min_length:15,max_length:45,before:10,after:20,sensitivity:.6,audio_weight:.6,chat_weight:.4};
const terminal=['completed','failed','cancelled'];
const time=s=>`${Math.floor(s/60)}:${(s%60).toFixed(1).padStart(4,'0')}`;
async function api(path,body,method='POST'){const r=await fetch('/api'+path,{method,headers:body instanceof FormData?{}:{'Content-Type':'application/json'},body:body===undefined?undefined:body instanceof FormData?body:JSON.stringify(body)});if(!r.ok){let e;try{e=await r.json()}catch{e={detail:await r.text()}}throw Error(typeof e.detail==='string'?e.detail:JSON.stringify(e.detail))}return r.json()}
function App(){
 const [data,setData]=useState({videos:[],clips:[],jobs:[],exports:[]}),[vid,setVid]=useState(''),[cid,setCid]=useState(''),[settings,setSettings]=useState(initial),[region,setRegion]=useState(null),[selecting,setSelecting]=useState(false),[drag,setDrag]=useState(null),[draft,setDraft]=useState({start:0,end:15}),[caps,setCaps]=useState([]),[style,setStyle]=useState({burn:false,vertical:false,font_size:24,color:'#ffffff',background:false,position:'bottom'}),[error,setError]=useState(''),[busy,setBusy]=useState(false),[notice,setNotice]=useState(''),[playingTime,setPlayingTime]=useState(0);
 const source=useRef(),preview=useRef(),overlay=useRef(),upload=useRef();
 const video=data.videos.find(v=>v.id===vid),clip=data.clips.find(c=>c.id===cid),clips=data.clips.filter(c=>c.video_id===vid),jobs=data.jobs.filter(j=>j.video_id===vid||j.clip?.video_id===vid);
 async function refresh(){
  try{
   setData(await api('/workspace',undefined,'GET'));
  }catch(e){setError(e.message)}
 }
 useEffect(()=>{refresh();let i=setInterval(refresh,1500);return()=>clearInterval(i)},[]);
 useEffect(()=>{setCid('');setRegion(video?.settings?.region||null);setSettings({...initial,...video?.settings})},[vid]);
 useEffect(()=>{if(clip){setDraft({start:clip.start,end:clip.end});setCaps(clip.captions);if(preview.current)preview.current.currentTime=clip.start}},[cid,clip?.revision,JSON.stringify(clip?.captions)]);
 async function action(fn){setBusy(true);setError('');try{await fn();await refresh()}catch(e){setError(e.message)}finally{setBusy(false)}}
 const dirty=clip&&(draft.start!==clip.start||draft.end!==clip.end);
 function choose(c){setCid(c.id);setNotice('')}
 async function save(){const c=await api('/clips/'+cid,draft,'PATCH');setCaps(c.captions);setNotice('Boundaries saved. Captions cleared if the trim changed.');return c}
 async function removeClip(c){await api('/clips/'+c.id,undefined,'DELETE');setData(d=>({...d,clips:d.clips.filter(item=>item.id!==c.id)}));setCid(selected=>selected===c.id?'':selected);setNotice('Clip deleted.')}
 function point(e){const r=overlay.current.getBoundingClientRect();return {x:Math.max(0,Math.min(1,(e.clientX-r.left)/r.width)),y:Math.max(0,Math.min(1,(e.clientY-r.top)/r.height))}}
 function move(e){if(drag){const p=point(e);setRegion({x:Math.min(drag.x,p.x),y:Math.min(drag.y,p.y),width:Math.abs(p.x-drag.x),height:Math.abs(p.y-drag.y)})}}
 const currentCaption=caps.find(c=>playingTime-draft.start>=c.start&&playingTime-draft.start<c.end);
 function importVideo(e){
  const file=e.target.files[0];
  e.target.value='';
  if(!file)return;
  action(async()=>{
   const form=new FormData();
   form.append('file',file);
   const job=await api('/videos',form);
   setVid(job.video_id);
   setNotice('');
  });
 }
 function updateSetting(key,value){
  setSettings(current=>({...current,[key]:value}));
 }
 return <main>
  <header className="workspace-header">
   <div className="workspace-bar">
    <a className="logo" href="/"><span className="logo-mark" aria-hidden="true">◈</span> <span>clipper<span className="dot">.</span></span></a>
    <div className="projectbar">
     <label className="source-picker">
      Source
      <select aria-label="Source video" value={vid} onChange={e=>setVid(e.target.value)}>
       <option value="">Choose a video</option>
       {data.videos.map(v=><option key={v.id} value={v.id}>{v.name}</option>)}
      </select>
     </label>
     {video?.ready&&<small>{time(video.duration)} · {video.width} × {video.height} · {video.fps?.toFixed(1)} fps · {video.audio?'Audio available':'No audio'}</small>}
    </div>
    <div className="workspace-status"><span className="status-dot" aria-hidden="true"/>Local workspace</div>
    <button className="primary import-button" onClick={()=>upload.current.click()} disabled={busy}>＋ Import video</button>
    <input ref={upload} type="file" accept="video/*,.mkv,.mov" hidden onChange={importVideo}/>
   </div>
   {!vid&&<h1 className="upload-heading">Find the moments worth keeping.</h1>}
  </header>
 {error&&<div role="alert" className="alert">{error}<button onClick={()=>setError('')}>Dismiss</button></div>}{notice&&<div className="notice" role="status">{notice}</div>}
 <div className="layout"><section><div className="panel"><div className="panelhead"><h2>Source preview</h2><span className="badge">01 / INPUT</span></div>{video?.ready?<><div className="source-wrap" style={{aspectRatio:`${video.width}/${video.height}`}}><video key={vid} ref={source} src={'/api/videos/'+vid+'/media'} controls/>{selecting&&<div ref={overlay} className="region-overlay" onPointerDown={e=>{e.currentTarget.setPointerCapture(e.pointerId);setDrag(point(e));setRegion(null)}} onPointerMove={move} onPointerUp={e=>{move(e);setDrag(null)}}>{region&&<div className="region" style={{left:region.x*100+'%',top:region.y*100+'%',width:region.width*100+'%',height:region.height*100+'%'}}><span>CHAT</span></div>}</div>}</div><div className="toolbar"><button className={selecting?'selected':''} onClick={()=>setSelecting(!selecting)}>{selecting?'Done selecting':'▧ Select chat region'}</button><button disabled={!region} onClick={()=>{setRegion(null);setSelecting(false)}}>Clear region</button><small>{region?'Chat region selected':'Optional · drag over visible chat'}</small></div>{selecting&&<p className="hint">Drag a rectangle inside the video. Selection uses source coordinates and stays correct when resized.</p>}</>:<div className="empty large"><span>▣</span><h3>{video?'Preparing your video':'Start with a good moment'}</h3><p>{video?'Check processing status below.':'Import a video or a section from a stream.'}</p><small>MP4, MOV, MKV · validated by FFmpeg</small></div>}</div>
 <div className="panel"><div className="panelhead"><h2>Suggested moments <span className="count">{clips.length}</span></h2><button disabled={!video?.ready||busy} onClick={()=>action(async()=>{const c=await api('/videos/'+vid+'/clips',{start:0,end:Math.min(30,video.duration)});choose(c)})}>＋ Manual clip</button></div>{!clips.length?<div className="empty"><h3>No clips yet</h3><p>Run analysis to find activity peaks, or create a manual clip.</p></div>:<div className="clips">{clips.map((c,i)=><div key={c.id} className={'clip-row '+(cid===c.id?'chosen':'')}><button className="clip-card" onClick={()=>choose(c)}><span className="clip-number">{String(i+1).padStart(2,'0')}</span><div><strong>{time(c.start)} — {time(c.end)}</strong><p>{c.reasons.join(' · ')}</p><small>{(c.end-c.start).toFixed(1)}s{c.event!=null?` · Event ${time(c.event)}`:''}</small></div><span className="score">{c.score==null?'MANUAL':c.score.toFixed(1)}<small>{c.score==null?'':'activity score'}</small></span></button><button className="delete-clip" disabled={busy} aria-label={'Delete clip '+(i+1)+' ('+time(c.start)+' — '+time(c.end)+')'} onClick={()=>action(()=>removeClip(c))}>Delete</button></div>)}</div>}</div>
 <div className="panel"><div className="panelhead"><h2>Processing</h2><span className="badge">ONE WORKER</span></div>{!jobs.length?<p className="muted">Jobs will appear here when you import or analyze a video.</p>:jobs.slice(0,8).map(j=><div className="job" key={j.id}><div><strong>{j.kind}</strong><span className={'state '+j.state}>{j.state}</span>{j.error&&<p className="error-text">{j.error}</p>}{j.cancel_requested&&!terminal.includes(j.state)&&<small>Cancellation requested; waiting for a safe point.</small>}</div>{!terminal.includes(j.state)&&<button onClick={()=>action(()=>api('/jobs/'+j.id+'/cancel'))} disabled={j.cancel_requested}>Cancel</button>}</div>)}</div>
 </section><section>
  <div className="panel detection-panel">
   <div className="panelhead"><h2>Highlight detection</h2></div>
   <div className="detection-settings">
    <label>Suggestions<input type="number" min="1" max="30" value={settings.count} onChange={e=>updateSetting('count',+e.target.value)}/></label>
    <fieldset className="clip-length">
     <legend>Clip length (sec)</legend>
     <div>
      <input type="number" aria-label="Minimum clip length (seconds)" min="1" max="300" value={settings.min_length} onChange={e=>updateSetting('min_length',+e.target.value)}/>
      <span aria-hidden="true">–</span>
      <input type="number" aria-label="Maximum clip length (seconds)" min="1" max="300" value={settings.max_length} onChange={e=>updateSetting('max_length',+e.target.value)}/>
     </div>
    </fieldset>
   </div>
   <label className="slider-label">Sensitivity <span>{Math.round(settings.sensitivity*100)}%</span>
    <input type="range" min="0" max="1" step=".05" value={settings.sensitivity} onChange={e=>updateSetting('sensitivity',+e.target.value)}/>
   </label>
   <button className="primary full" disabled={!video?.ready||busy||jobs.some(j=>j.kind==='analyze'&&!terminal.includes(j.state))}
    onClick={()=>action(()=>api('/videos/'+vid+'/analyze',{...settings,region}))}>✦ Find highlights</button>
   <details className="advanced-settings">
    <summary>Advanced settings</summary>
    <div className="settings">
     <label>Before event (sec)<input type="number" min="0" max="300" value={settings.before} onChange={e=>updateSetting('before',+e.target.value)}/></label>
     <label>After event (sec)<input type="number" min="0" max="300" value={settings.after} onChange={e=>updateSetting('after',+e.target.value)}/></label>
    </div>
    {region?<label className="slider-label">Audio / chat weighting <span>{Math.round(settings.audio_weight*100)} / {Math.round(settings.chat_weight*100)}</span>
     <input type="range" min="0" max="1" step=".05" value={settings.audio_weight}
      onChange={e=>{const weight=+e.target.value;setSettings(current=>({...current,audio_weight:weight,chat_weight:1-weight}))}}/>
    </label>:<p className="hint">Select a chat region to adjust audio and chat weighting.</p>}
   </details>
  </div>
 <div className="panel editor"><div className="panelhead"><h2>Clip editor</h2><span className="badge">03 / REFINE</span></div>{!clip?<div className="empty"><h3>Pick a moment</h3><p>Select a suggestion or create a manual clip.</p></div>:<><div className="clip-preview"><video key={vid} ref={preview} src={'/api/videos/'+vid+'/media'} controls onLoadedMetadata={e=>{e.currentTarget.currentTime=draft.start}} onPlay={e=>{if(e.currentTarget.currentTime<draft.start||e.currentTarget.currentTime>=draft.end)e.currentTarget.currentTime=draft.start}} onTimeUpdate={e=>{const p=e.currentTarget;setPlayingTime(p.currentTime);if(!p.paused&&p.currentTime>=draft.end){p.pause();p.currentTime=draft.start}}} onSeeking={e=>{const p=e.currentTarget;if(p.currentTime<draft.start-.05||p.currentTime>draft.end+.05)p.currentTime=draft.start}}/>{currentCaption&&<div className={'caption-preview '+style.position} style={{fontSize:Math.min(28,style.font_size)+'px',color:style.color,background:style.background?'#000c':'transparent'}}>{currentCaption.text}</div>}</div><div className="settings bounds">{['start','end'].map(k=><label key={k}>{k} (seconds)<input type="number" step=".1" min="0" max={video.duration} value={draft[k]} onChange={e=>setDraft({...draft,[k]:+e.target.value})}/></label>)}</div><div className="toolbar"><button disabled={!dirty||busy} onClick={()=>action(save)}>Save trim</button><button onClick={()=>{preview.current.currentTime=draft.start;preview.current.play().catch(e=>setError(e.message))}}>▶ Play selection</button></div>{dirty&&<p className="hint">Save the trim before captioning or export. Changing boundaries clears existing captions.</p>}
 <hr/><div className="panelhead"><h3>Subtitles</h3><button disabled={dirty||busy||!video.audio} onClick={()=>action(()=>api('/clips/'+cid+'/transcribe'))}>✦ Transcribe</button></div><p className="hint">Local Whisper · first use downloads a model. You can also add captions manually.</p><div className="caption-list">{caps.map((c,i)=><div className="caption-row" key={i}><div className="caption-times"><input aria-label="Caption start" type="number" step=".1" value={c.start} onChange={e=>setCaps(caps.map((c,j)=>j===i?{...c,start:+e.target.value}:c))}/><span>→</span><input aria-label="Caption end" type="number" step=".1" value={c.end} onChange={e=>setCaps(caps.map((c,j)=>j===i?{...c,end:+e.target.value}:c))}/><button aria-label="Remove caption" onClick={()=>setCaps(caps.filter((_,j)=>j!==i))}>×</button></div><textarea aria-label="Caption text" value={c.text} onChange={e=>setCaps(caps.map((c,j)=>j===i?{...c,text:e.target.value}:c))}/></div>)}</div><div className="toolbar"><button disabled={dirty} onClick={()=>setCaps([...caps,{start:caps.at(-1)?.end||0,end:Math.min((caps.at(-1)?.end||0)+3,draft.end-draft.start),text:''}])}>＋ Caption</button><button disabled={dirty||busy} onClick={()=>action(async()=>{await api('/clips/'+cid+'/captions',{captions:caps},'PUT');setNotice('Captions saved.')})}>Save captions</button><a href={'/api/clips/'+cid+'/subtitles'}>SRT ↓</a></div><div className="settings"><label>Font size<input type="number" min="12" max="60" value={style.font_size} onChange={e=>setStyle({...style,font_size:+e.target.value})}/></label><label>Color<input type="color" value={style.color} onChange={e=>setStyle({...style,color:e.target.value})}/></label><label>Position<select value={style.position} onChange={e=>setStyle({...style,position:e.target.value})}><option>bottom</option><option>middle</option><option>top</option></select></label><label className="check"><input type="checkbox" checked={style.background} onChange={e=>setStyle({...style,background:e.target.checked})}/> Background</label></div><label className="check">
  <input
    type="checkbox"
    checked={style.vertical}
    onChange={e=>setStyle({...style,vertical:e.target.checked})}
  />
  TikTok Vertical (9:16)
</label><label className="check"><input type="checkbox" checked={style.burn} onChange={e=>setStyle({...style,burn:e.target.checked})}/> Burn subtitles into MP4</label><button className="primary full" disabled={dirty||busy} onClick={()=>action(async()=>{await api('/clips/'+cid+'/captions',{captions:caps},'PUT');await api('/clips/'+cid+'/export',style);setNotice('Export queued. Your download will appear below.');})}>Export MP4 ↗</button></>}</div></section></div>
 <div className="panel"><div className="panelhead"><h2>Export history</h2><span className="badge">04 / READY TO SHARE</span></div>{!data.exports.filter(e=>e.video_id===vid).length?<p className="muted">Finished MP4 files will appear here.</p>:data.exports.filter(e=>e.video_id===vid).map(e=><div className="job" key={e.id}><div><strong>{time(e.start)} — {time(e.end)}</strong><small> · {e.metadata.width} × {e.metadata.height} · {e.options.burn?'Subtitled':'Original framing'}</small></div><a className="button" href={'/api/exports/'+e.id+'/download'}>Download MP4 ↓</a></div>)}</div><footer>CLIPPER / LOCAL FIRST <span>Made for the moments in between.</span></footer></main>
}
createRoot(document.getElementById('root')).render(<App/>);
