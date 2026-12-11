"""The settings screen for the audio moments (panel → Momenten instellen).

One page, no build step: the hub serves the HTML, the page loads /api/moments and
renders a card per moment. Uploaded sounds are converted in the browser (any format
→ 16 kHz mono 16-bit WAV, trimmed and faded) before they reach the hub.
"""

PAGE = r"""<!doctype html><html lang=nl><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Momenten</title>
<style>
:root{--bg:#f6f5f1;--card:#fff;--ink:#1d1c1a;--muted:#77736b;--line:#e3e0d8;--accent:#1d1c1a;--ok:#2f7d4f;--warn:#b5651d}
@media(prefers-color-scheme:dark){:root{--bg:#141413;--card:#1e1d1b;--ink:#eceae4;--muted:#9a968c;--line:#34322e;--accent:#eceae4}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:980px;margin:0 auto;padding:22px 18px 110px}
h1{font:600 26px/1.2 Georgia,serif;margin:0 0 4px}h2{font:600 18px/1.2 Georgia,serif;margin:34px 0 10px}
p.lead{color:var(--muted);margin:0 0 18px}a{color:inherit}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px 18px;margin:12px 0}
.card.off{opacity:.62}.card.off:hover{opacity:1}
.head{display:flex;align-items:center;gap:12px}.head .emo{font-size:24px;width:32px;text-align:center}
.head .t{font-weight:650;font-size:16px}.head .when{color:var(--muted);font-size:13px}.head .sp{flex:1}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:10px 14px;margin-top:14px}
label.f{display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--muted);font-weight:550;text-transform:uppercase;letter-spacing:.03em}
input,select,textarea{font:inherit;color:var(--ink);background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:7px 9px;width:100%}
textarea{min-height:58px;resize:vertical;text-transform:none;letter-spacing:0;font-size:14px}
input[type=range]{padding:0;accent-color:var(--accent)}
.help{font-size:12px;color:var(--muted);text-transform:none;letter-spacing:0;font-weight:400}
.texts{margin-top:12px;display:flex;flex-direction:column;gap:10px}
.btns{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px;align-items:center}
button{font:inherit;font-weight:600;border:1px solid var(--line);background:var(--bg);color:var(--ink);border-radius:999px;padding:6px 14px;cursor:pointer}
button.primary{background:var(--accent);color:var(--bg);border-color:var(--accent)}button:disabled{opacity:.5;cursor:default}
.said{font-size:13px;color:var(--muted);flex:1 1 260px}audio{height:32px;max-width:260px}
.switch{position:relative;width:44px;height:26px;flex:none}.switch input{opacity:0;width:0;height:0}
.switch span{position:absolute;inset:0;background:var(--line);border-radius:99px;transition:.15s;cursor:pointer}
.switch span:before{content:"";position:absolute;width:20px;height:20px;left:3px;top:3px;background:#fff;border-radius:50%;transition:.15s}
.switch input:checked+span{background:var(--ok)}.switch input:checked+span:before{transform:translateX(18px)}
table{width:100%;border-collapse:collapse}td{padding:8px 6px;border-top:1px solid var(--line);vertical-align:middle}
tr:first-child td{border-top:0}td.n{font-weight:600;white-space:nowrap}td.d{color:var(--muted);font-size:13px}
.tag{font-size:11px;border:1px solid var(--line);border-radius:99px;padding:1px 7px;color:var(--muted);margin-left:6px}
.bar{position:fixed;left:0;right:0;bottom:0;background:var(--card);border-top:1px solid var(--line);padding:12px 18px}
.bar div{max-width:980px;margin:0 auto;display:flex;gap:12px;align-items:center}.bar .msg{flex:1;color:var(--muted);font-size:14px}
.dirty .bar .msg{color:var(--warn)}.small{font-size:12px;color:var(--muted)}
.inline{display:flex;gap:6px;align-items:center}.inline input[type=number]{width:70px}
</style></head><body><main>
<a href=./ class=small>← Huisdisplay</a>
<h1>Momenten</h1>
<p class=lead>Korte radiomomentjes met een eigen tune. Kies per moment wanneer, welke stem en welk geluid; pas de tekst of de opdracht aan Claude aan. <b>Luister hier</b> speelt het af in je browser, zonder dat thuis iemand het hoort.</p>
<div class=card><div class=grid id=global></div></div>
<h2>Momenten</h2><div id=moments></div>
<h2>Geluiden</h2>
<p class=small>Elk geluid heeft een standaardtune. Upload een eigen fragment (mp3, wav, m4a…): het wordt hier in de browser ingekort, zachtjes uitgefaded en omgezet. Meerdere fragmenten voor één geluid (“als variant”) wisselen per dag.</p>
<div class=card><table id=sounds></table>
<div class=btns style="margin-top:14px"><span class=small>Nieuw geluid:</span><input id=newname placeholder="naam, bijv. pokemon" style="width:170px">
<label class=inline small>vanaf <input type=number id=newfrom value=0 min=0 step=0.5> s, max <input type=number id=newmax value=6 min=1 max=30 step=0.5> s</label>
<label class="primary" style="cursor:pointer;border-radius:999px;padding:6px 14px;background:var(--accent);color:var(--bg);font-weight:600">Kies bestand<input type=file id=newfile accept="audio/*" hidden></label></div></div>
</main>
<div class=bar><div><span class=msg id=msg>Alles opgeslagen.</span><button class=primary id=save>Opslaan</button></div></div>
<script>
let S = null, dirty = false;
const $ = (s, el = document) => el.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const setDirty = d => { dirty = d; document.body.classList.toggle('dirty', d);
  $('#msg').textContent = d ? 'Niet opgeslagen wijzigingen.' : 'Alles opgeslagen.'; };
const DAYS = ['dagelijks', 'werkdagen', 'weekend', 'schooldagen'];

async function load() {
  S = await (await fetch('api/moments')).json();
  renderGlobal(); renderMoments(); renderSounds(); setDirty(false);
}

function renderGlobal() {
  const c = S.conf;
  $('#global').innerHTML = `
    <label class=f>Naam kind<input data-g=name value="${esc(c.name)}" placeholder="voor {naam} en {naam_lang}"></label>
    <label class=f>Club (voetbal)<input data-g=team value="${esc(c.team)}" placeholder="bijv. Ajax"></label>
    <label class=f>Schoolregio<select data-g=region>${['noord','midden','zuid'].map(r => `<option ${c.region===r?'selected':''}>${r}</option>`).join('')}</select></label>
    <label class=f>Maximaal (seconden)<input data-g=max_seconds type=number min=5 max=45 value="${c.max_seconds}"><span class=help>Langer wordt afgekapt met een fade.</span></label>
    <label class=f>Alles pauzeren<span class=inline><span class=switch><input type=checkbox data-g=paused ${c.paused?'checked':''}><span></span></span><span class=help>bijv. op vakantie</span></span></label>`;
  $('#global').querySelectorAll('[data-g]').forEach(el => el.addEventListener('input', () => {
    S.conf[el.dataset.g] = el.type === 'checkbox' ? el.checked : el.type === 'number' ? +el.value : el.value; setDirty(true); }));
}

function voiceOptions(sel) {
  const roles = S.roles.map(r => `<option value="${r.id}" ${sel===r.id?'selected':''}>${esc(r.label)}</option>`).join('');
  const own = S.voices.filter(v => v.own), std = S.voices.filter(v => !v.own);
  const opt = v => `<option value="${v.id}" ${sel===v.id?'selected':''}>${esc(v.name)}</option>`;
  return `<optgroup label="Rollen (add-on-instellingen)">${roles}</optgroup>` +
    (own.length ? `<optgroup label="Jouw stemmen">${own.map(opt).join('')}</optgroup>` : '') +
    (std.length ? `<optgroup label="Standaardstemmen">${std.map(opt).join('')}</optgroup>` : '');
}
function soundOptions(sel) {
  return `<option value="">— geen —</option>` + Object.entries(S.sounds).map(([n, s]) =>
    `<option value="${n}" ${sel===n?'selected':''}>${n}${s.files.length ? ' (eigen)' : ''}</option>`).join('');
}

function renderMoments() {
  $('#moments').innerHTML = Object.entries(S.spec).map(([name, sp]) => {
    const m = S.conf.moments[name];
    const timed = !sp.event;
    const tunes = Object.entries(sp.tunes).map(([k, [label]]) =>
      `<label class=f>${esc(label)}<select data-k="tunes.${k}">${soundOptions(m.tunes[k])}</select></label>`).join('');
    const texts = Object.entries(sp.texts).map(([k, [label, , help]]) =>
      `<label class=f>${esc(label)}<textarea data-k="texts.${k}" rows="${k === 'prompt' ? 4 : 2}">${esc(m.texts[k])}</textarea>${help ? `<span class=help>${esc(help)}</span>` : ''}</label>`).join('');
    return `<div class="card ${m.on ? '' : 'off'}" data-m="${name}">
      <div class=head><span class=emo>${sp.emoji}</span><div><div class=t>${esc(sp.title)}</div><div class=when></div></div><span class=sp></span>
        <label class=switch title="aan/uit"><input type=checkbox data-k=on ${m.on ? 'checked' : ''}><span></span></label></div>
      <div class=grid>
        ${timed ? `<label class=f>Tijd<input type=time data-k=time value="${esc(m.time)}"><span class=help>${name === 'eten' ? 'leeg = alleen op verzoek' : ''}</span></label>
        <label class=f>Dagen<input data-k=days list=days value="${esc(m.days)}"><span class=help>of bijv. ma wo vr</span></label>` : ''}
        <label class=f>Stem<select data-k=voice>${voiceOptions(m.voice)}</select></label>
        ${tunes}
        <label class=f>Volume <span class=help data-v=volume>${Math.round(m.volume * 100)}%</span><input type=range min=0.1 max=1 step=0.05 data-k=volume value="${m.volume}"></label>
        <label class=f>Galm <span class=help data-v=galm>${Math.round(m.galm * 100)}%</span><input type=range min=0 max=0.8 step=0.05 data-k=galm value="${m.galm}"></label>
      </div>
      <div class=texts>${texts}</div>
      <div class=btns><button data-act=preview>▶︎ Luister hier</button><button data-act=play>📟 Op het display</button>
        <audio controls hidden></audio><span class=said></span></div></div>`;
  }).join('') + `<datalist id=days>${DAYS.map(d => `<option value="${d}">`).join('')}</datalist>`;
  document.querySelectorAll('[data-m]').forEach(card => {
    const name = card.dataset.m, m = S.conf.moments[name];
    const when = () => { card.querySelector('.when').textContent = !m.on ? 'uit'
      : S.spec[name].event ? (name === 'bui' ? 'bij een bui, max. 1× per dag' : 'bij doelpunten')
      : m.time ? `${m.time} · ${m.days}` : 'op verzoek'; card.classList.toggle('off', !m.on); };
    when();
    card.querySelectorAll('[data-k]').forEach(el => el.addEventListener('input', () => {
      const [a, b] = el.dataset.k.split('.');
      let v = el.type === 'checkbox' ? el.checked : el.type === 'range' ? +el.value : el.value;
      if (b) m[a][b] = v; else m[a] = v;
      if (el.type === 'range') card.querySelector(`[data-v=${a}]`).textContent = Math.round(v * 100) + '%';
      when(); setDirty(true); }));
    card.querySelector('[data-act=preview]').addEventListener('click', e => preview(name, card, e.target));
    card.querySelector('[data-act=play]').addEventListener('click', e => play(name, card, e.target));
  });
}

async function preview(name, card, btn) {
  const said = card.querySelector('.said'), au = card.querySelector('audio');
  btn.disabled = true; said.textContent = 'Maken… (tekst en stem)';
  try {
    const r = await fetch('api/moments/preview', {method: 'POST', headers: {'content-type': 'application/json'},
      body: JSON.stringify({name, conf: S.conf})});
    if (!r.ok) { said.textContent = await r.text(); return; }
    const text = decodeURIComponent(r.headers.get('X-Text') || '');
    au.src = URL.createObjectURL(await r.blob()); au.hidden = false; au.play();
    said.textContent = text ? '“' + text + '”' : '';
  } catch (e) { said.textContent = 'Lukte niet: ' + e; } finally { btn.disabled = false; }
}
async function play(name, card, btn) {
  const said = card.querySelector('.said');
  btn.disabled = true; said.textContent = 'Naar het display sturen…';
  const r = await fetch('api/moments/play', {method: 'POST', headers: {'content-type': 'application/json'},
    body: JSON.stringify({name, conf: S.conf})});
  btn.disabled = false;
  said.textContent = r.ok ? 'Verstuurd. Aan USB hoor je het binnen 10 seconden, op de accu bij de volgende keer wakker worden.' : await r.text();
}

function renderSounds() {
  $('#sounds').innerHTML = Object.entries(S.sounds).map(([n, s]) => `<tr data-s="${n}">
    <td class=n>${esc(n)}${s.files.length ? `<span class=tag>eigen${s.files.length > 1 ? ' ×' + s.files.length : ''}</span>` : ''}</td>
    <td class=d>${esc(s.desc)}</td>
    <td style="white-space:nowrap"><button data-a=play>▶︎</button>
      <label class=inline small style="display:inline-flex">vanaf <input type=number data-a=from value=0 min=0 step=0.5> max <input type=number data-a=max value=6 min=1 max=30 step=0.5> s</label></td>
    <td style="white-space:nowrap"><label style="cursor:pointer"><button onclick="this.nextElementSibling.click()">Upload</button><input type=file accept="audio/*" data-a=file hidden></label>
      <label class=small><input type=checkbox data-a=variant style="width:auto"> als variant</label>
      ${s.files.length ? `<button data-a=reset title="eigen geluid(en) weg">${s.builtin ? 'Standaard' : 'Verwijder'}</button>` : ''}</td></tr>`).join('');
  document.querySelectorAll('[data-s]').forEach(tr => {
    const n = tr.dataset.s;
    let player = null;
    tr.querySelector('[data-a=play]').addEventListener('click', () => {
      if (player) { player.pause(); player = null; return; }
      player = new Audio('api/sounds/' + n + '.wav?t=' + Date.now()); player.play(); player.onended = () => player = null; });
    tr.querySelector('[data-a=file]').addEventListener('change', e => upload(n, e.target.files[0],
      +tr.querySelector('[data-a=from]').value, +tr.querySelector('[data-a=max]').value, tr.querySelector('[data-a=variant]').checked));
    tr.querySelector('[data-a=reset]')?.addEventListener('click', async () => {
      await fetch('api/sounds/' + n, {method: 'DELETE'}); await reloadSounds(); });
  });
}
async function reloadSounds() { S.sounds = (await (await fetch('api/moments')).json()).sounds; renderSounds();
  document.querySelectorAll('[data-m]').forEach(card => card.querySelectorAll('select[data-k^="tunes."]').forEach(sel => {
    const k = sel.dataset.k.split('.')[1]; sel.innerHTML = soundOptions(S.conf.moments[card.dataset.m].tunes[k]); })); }

async function toWav(file, from, maxSec) {
  const dec = await new AudioContext().decodeAudioData(await file.arrayBuffer());
  const len = Math.max(0.2, Math.min(dec.duration - from, maxSec));
  const off = new OfflineAudioContext(1, Math.ceil(len * 16000), 16000);
  const src = off.createBufferSource(); src.buffer = dec;
  const g = off.createGain(); src.connect(g); g.connect(off.destination);
  const f = Math.min(0.5, len / 4);
  g.gain.setValueAtTime(from > 0 ? 0 : 1, 0); if (from > 0) g.gain.linearRampToValueAtTime(1, 0.05);
  g.gain.setValueAtTime(1, len - f); g.gain.linearRampToValueAtTime(0, len);
  src.start(0, from, len);
  const d = (await off.startRendering()).getChannelData(0);
  let peak = 0; for (const v of d) peak = Math.max(peak, Math.abs(v));
  const k = peak > 0 ? 0.89 / peak : 1;
  const buf = new ArrayBuffer(44 + d.length * 2), v = new DataView(buf);
  const w = (o, s) => [...s].forEach((c, i) => v.setUint8(o + i, c.charCodeAt(0)));
  w(0, 'RIFF'); v.setUint32(4, 36 + d.length * 2, true); w(8, 'WAVEfmt '); v.setUint32(16, 16, true);
  v.setUint16(20, 1, true); v.setUint16(22, 1, true); v.setUint32(24, 16000, true); v.setUint32(28, 32000, true);
  v.setUint16(32, 2, true); v.setUint16(34, 16, true); w(36, 'data'); v.setUint32(40, d.length * 2, true);
  for (let i = 0; i < d.length; i++) v.setInt16(44 + i * 2, Math.max(-1, Math.min(1, d[i] * k)) * 32767, true);
  return new Blob([buf], {type: 'audio/wav'});
}
async function upload(name, file, from, max, variant) {
  if (!file) return;
  $('#msg').textContent = 'Omzetten en uploaden…';
  try {
    const wav = await toWav(file, from || 0, max || 6);
    const r = await fetch('api/sounds/' + name + (variant ? '?variant=1' : ''), {method: 'POST', body: wav});
    $('#msg').textContent = r.ok ? `Geluid “${name}” opgeslagen.` : await r.text();
    await reloadSounds();
  } catch (e) { $('#msg').textContent = 'Dit bestand kan de browser niet lezen: ' + e; }
}
$('#newfile').addEventListener('change', e => {
  const n = $('#newname').value.trim().toLowerCase().replace(/[^a-z0-9_]/g, '_');
  if (!n) { $('#msg').textContent = 'Geef het nieuwe geluid eerst een naam.'; return; }
  upload(n, e.target.files[0], +$('#newfrom').value, +$('#newmax').value, false); $('#newname').value = ''; });

$('#save').addEventListener('click', async () => {
  const r = await fetch('api/moments', {method: 'POST', headers: {'content-type': 'application/json'}, body: JSON.stringify(S.conf)});
  if (r.ok) { S.conf = (await r.json()).conf; renderGlobal(); renderMoments(); setDirty(false); }
  else $('#msg').textContent = 'Opslaan lukte niet: ' + await r.text();
});
window.addEventListener('beforeunload', e => { if (dirty) { e.preventDefault(); e.returnValue = ''; } });
load();
</script></body></html>"""


def html() -> str:
    return PAGE
