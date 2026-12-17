"""Control panel (http://127.0.0.1:8095): every saved cut, replay one / some /
all of them on stream, demo video controls, live log."""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel


class ReplayReq(BaseModel):
    ids: list[int] | None = None       # None = all cuts
    title: str = "Replay"


def build_app(app_state) -> FastAPI:
    """app_state: run.App (highlighter, sender, obs, logs, status())."""
    app = FastAPI(title="TrueVAR highlights prototype")
    out: Path = app_state.out_dir
    app.mount("/media", StaticFiles(directory=str(out)), name="media")

    @app.get("/", response_class=HTMLResponse)
    def index():
        return PAGE

    @app.get("/api/state")
    def state():
        snap = app_state.highlighter.snapshot()
        for c in snap["clips"]:
            for k in ("file", "thumb", "slow_file"):
                if c[k]:
                    c[k + "_url"] = "/media/" + str(Path(c[k]).relative_to(out))
        snap["status"] = app_state.status()
        snap["log"] = list(app_state.logs)[-80:]
        return snap

    @app.post("/api/replay")
    async def replay(req: ReplayReq):
        n = app_state.highlighter.replay(req.ids, req.title)
        return {"queued": n}

    @app.post("/api/stop")
    async def stop():
        app_state.highlighter.stop_replay()
        return {"ok": True}

    @app.post("/api/video/{action}")
    async def video(action: str):
        if action == "restart":
            if app_state.sender:
                await app_state.sender.restart_video()
            return {"ok": True}
        media = {"pause": "PAUSE", "play": "PLAY"}.get(action)
        if media:
            await app_state.obs.acall("TriggerMediaInputAction", inputName="HL Camera",
                                      mediaAction=f"OBS_WEBSOCKET_MEDIA_INPUT_ACTION_{media}")
        return {"ok": bool(media)}

    return app


PAGE = r"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Highlights prototype</title>
<style>
:root{--bg:#f4f5f7;--card:#fff;--ink:#16181d;--mute:#69707d;--line:#e2e5ea;--blue:#1e5ac0;--red:#d02a2a;--ok:#1f8a4c}
*{box-sizing:border-box}body{margin:0;font:14px/1.4 system-ui,sans-serif;background:var(--bg);color:var(--ink)}
header{position:sticky;top:0;z-index:2;background:#fff;border-bottom:1px solid var(--line);padding:12px 20px;display:flex;gap:16px;align-items:center;flex-wrap:wrap}
h1{font-size:16px;margin:0 12px 0 0}
.stat{display:flex;gap:14px;color:var(--mute);font-variant-numeric:tabular-nums}
.stat b{color:var(--ink);font-weight:600}
.score{font-weight:700}.score .b{color:var(--blue)}.score .r{color:var(--red)}
.sp{flex:1}
button{font:inherit;border:1px solid var(--line);background:#fff;border-radius:6px;padding:6px 12px;cursor:pointer}
button:hover{border-color:#b9bfc9}
button.primary{background:var(--ink);color:#fff;border-color:var(--ink)}
button:disabled{opacity:.45;cursor:default}
main{display:grid;grid-template-columns:1fr 380px;gap:20px;padding:20px}
.air{background:#fff4f4;border:1px solid #f1c4c4;color:#8a1c1c;border-radius:8px;padding:10px 14px;margin-bottom:14px;display:flex;align-items:center;gap:12px}
.air:empty{display:none}
.match{margin:0 0 22px}
.match h2{font-size:13px;text-transform:uppercase;letter-spacing:.04em;color:var(--mute);margin:0 0 10px;display:flex;gap:10px;align-items:center}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:14px}
.clip{background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden;display:flex;flex-direction:column}
.clip.playing{outline:3px solid var(--red)}
.clip.void{opacity:.55}
.thumb{position:relative;aspect-ratio:16/9;background:#222;cursor:pointer}
.thumb img,.thumb video{width:100%;height:100%;object-fit:cover;display:block}
.dur{position:absolute;right:6px;bottom:6px;background:rgba(0,0,0,.7);color:#fff;font-size:12px;padding:1px 6px;border-radius:4px}
.corner{position:absolute;left:0;top:0;bottom:0;width:5px}
.body{padding:10px 12px;display:flex;flex-direction:column;gap:6px;flex:1}
.label{font-weight:600}
.meta{color:var(--mute);font-size:12px;display:flex;gap:8px;flex-wrap:wrap}
.tag{font-size:11px;padding:1px 6px;border-radius:4px;background:#eef0f3;color:var(--mute)}
.tag.aired{background:#e6f4ec;color:var(--ok)}.tag.void{background:#fdeaea;color:var(--red)}
.tag.pending{background:#fff6e0;color:#8a6400}.tag.slow{background:#eaf0fb;color:var(--blue)}
.row{display:flex;gap:8px;align-items:center;margin-top:auto}
.row label{margin-left:auto;color:var(--mute);font-size:12px;display:flex;gap:4px;align-items:center}
.empty{color:var(--mute);padding:40px;text-align:center;border:1px dashed var(--line);border-radius:10px;background:#fff}
aside{background:#fff;border:1px solid var(--line);border-radius:10px;padding:12px;height:calc(100vh - 110px);position:sticky;top:80px;display:flex;flex-direction:column}
aside h2{font-size:13px;margin:0 0 8px;color:var(--mute);text-transform:uppercase;letter-spacing:.04em}
#log{font:12px/1.45 ui-monospace,monospace;overflow:auto;flex:1;white-space:pre-wrap;color:#333}
#log .hl{color:var(--red);font-weight:600}
@media(max-width:1000px){main{grid-template-columns:1fr}aside{height:320px;position:static}}
</style></head><body>
<header>
  <h1>Highlights prototype</h1>
  <div class="stat"><span>Video <b id="vt">–</b></span><span id="match">–</span>
    <span>R<b id="rnd">–</b> <b id="clk">–</b></span><span class="score" id="score"></span><span id="st"></span></div>
  <span class="sp"></span>
  <button onclick="video('pause')">Pause video</button>
  <button onclick="video('play')">Play</button>
  <button onclick="if(confirm('Restart the demo video from 0:00?'))video('restart')">Restart demo</button>
  <button id="sel" onclick="replaySel()" disabled>Replay selected</button>
  <button class="primary" onclick="replay(null,'All cuts')">Replay all cuts</button>
</header>
<main><section>
  <div class="air" id="air"></div>
  <div id="clips"><div class="empty">No cuts yet — they appear here a few seconds after each head kick.</div></div>
</section>
<aside><h2>Log</h2><div id="log"></div></aside></main>
<script>
const $=id=>document.getElementById(id);let selected=new Set(),lastSig="",playingId=null;
async function post(u,b){const r=await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b||{})});return r.json()}
function replay(ids,title){post('/api/replay',{ids,title:title||'Replay'})}
function replaySel(){replay([...selected].sort((a,b)=>a-b),'Selected cuts')}
function video(a){post('/api/video/'+a)}
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function fmt(t){if(t==null)return'–';t=Math.max(0,t);return Math.floor(t/60)+':'+String(Math.floor(t%60)).padStart(2,'0')}
function toggle(id,on){on?selected.add(id):selected.delete(id);$('sel').disabled=!selected.size;$('sel').textContent=selected.size?`Replay selected (${selected.size})`:'Replay selected'}
function preview(el,url){if(el.querySelector('video'))return;const img=el.querySelector('img');const v=document.createElement('video');v.src=url;v.controls=true;v.autoplay=true;v.muted=true;if(img)img.replaceWith(v);else el.prepend(v)}
function renderClips(clips){
  const sig=JSON.stringify(clips.map(c=>[c.id,c.status,c.aired,c.voided,c.label,c.slow_file]));
  if(sig===lastSig)return;lastSig=sig;
  if(!clips.length){$('clips').innerHTML='<div class="empty">No cuts yet — they appear here a few seconds after each head kick.</div>';return}
  const groups={};for(const c of clips)(groups[c.match_label]??=[]).push(c);
  $('clips').innerHTML=Object.entries(groups).reverse().map(([m,cs])=>{
    const ready=cs.filter(c=>c.status==='ready'&&!c.voided).map(c=>c.id);
    return `<div class="match"><h2>${esc(m)} <button onclick='replay(${JSON.stringify(ready)},"Match highlights")' ${ready.length?'':'disabled'}>Replay match (${ready.length})</button></h2><div class="grid">`+
    cs.map(c=>{const col=c.corner==='blue'?'var(--blue)':'var(--red)';const ready=c.status==='ready';
      const tags=[c.status!=='ready'?`<span class="tag pending">${c.status}</span>`:'',ready?(c.slow_file_url?'<span class="tag slow">slow-mo</span>':'<span class="tag pending">rendering slow-mo…</span>'):'',c.aired?'<span class="tag aired">aired</span>':'',c.voided?`<span class="tag void">voided</span>`:''].join('');
      return `<div class="clip ${c.voided?'void':''}" data-id="${c.id}">
        <div class="thumb" onclick="${ready?`preview(this,'${c.slow_file_url||c.file_url}')`:''}"><span class="corner" style="background:${col}"></span>
          ${c.thumb_url?`<img src="${c.thumb_url}" alt="">`:''}<span class="dur">${ready?(c.slow_file_url?c.slow_duration:c.duration).toFixed(1)+' s':'…'}</span></div>
        <div class="body"><div class="label">#${c.id} ${esc(c.label)}</div>
          <div class="meta"><span>R${c.round} · ${esc(c.moments[0].clock)}</span>${c.moments[0].video_t!=null?`<span>video ${fmt(c.moments[0].video_t)}</span>`:''}${tags}</div>
          ${c.note?`<div class="meta">${esc(c.note)}</div>`:''}
          <div class="row"><button onclick="replay([${c.id}],'Replay #${c.id}')" ${ready?'':'disabled'}>▶ On stream</button>
          <label><input type="checkbox" ${selected.has(c.id)?'checked':''} ${ready?'':'disabled'} onchange="toggle(${c.id},this.checked)">select</label></div>
        </div></div>`}).join('')+'</div></div>'}).join('');
}
async function tick(){
  try{const s=await (await fetch('/api/state')).json();const st=s.status;
    $('vt').textContent=fmt(st.video_t);$('match').textContent=st.match||'–';$('rnd').textContent=st.round??'–';$('clk').textContent=st.clk||'';
    $('score').innerHTML=st.score?`<span class="b">${st.score.blue}</span> : <span class="r">${st.score.red}</span>`:'';
    $('st').textContent=st.state||'';
    renderClips(s.clips);
    const a=s.on_air;playingId=a?a.clip:null;
    document.querySelectorAll('.clip').forEach(e=>e.classList.toggle('playing',+e.dataset.id===playingId));
    $('air').innerHTML=a?`<b>ON AIR</b> ${esc(a.title)} — clip ${a.index}/${a.count} (#${a.clip})${a.slow?' · slow motion':''} <span class="sp"></span><button onclick="post('/api/stop')">Stop, back to live</button>`:'';
    const lg=$('log');const atBottom=lg.scrollTop+lg.clientHeight>=lg.scrollHeight-20;
    lg.innerHTML=s.log.map(l=>`<div class="${/Head kick|Clip #|Highlights|Replay|ON AIR/.test(l)?'hl':''}">${esc(l)}</div>`).join('');
    if(atBottom)lg.scrollTop=lg.scrollHeight;
  }catch(e){}
  setTimeout(tick,700);
}
tick();
</script></body></html>"""
