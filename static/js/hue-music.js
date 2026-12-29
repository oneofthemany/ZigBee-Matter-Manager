/* The OpenZone zone a Hue gradient strip follows, on its Control tab (docs/hue-sync.md).
   Drawn and handled as hue-presets.js is, and for the same reason. */

import { escapeHtml } from './utils.js';

const STRIPS = /^LCX00[123]$/;          // as ZONES in modules/hue_stream.py
const POLL_MS = 4000;
const STEP_MS = 25;
const known = new Map();                // ieee -> last answer
const choices = new Map();              // ieee -> colours picked before any zone
let timer = null;

const card = ieee => document.querySelector(`[data-strip-music="${ieee}"]`);
const LOOKS = { disco: 'Disco', pulse: 'Pulse' };
const DOING = {
    waiting: 'Waiting for the zone to play.',
    following: 'Following the music. The brightness slider sets the most it reaches.',
    tv: 'The strip is following the TV. The music comes back afterwards.',
    ended: 'Stopped until the zone next starts, because the strip was switched off or given a colour. Press the zone to follow now.',
};

function tempo(s) {
    if (s.doing !== 'following' || s.look !== 'disco') return '';
    if (!s.finds_beat) return '<div class="small text-muted mb-3">Finding the beat needs the EQ engine, which this build lacks. The strip pulses instead.</div>';
    if (!s.bpm) return '<div class="small text-muted mb-3" data-music-bpm>Listening for the beat. The strip pulses until it is found.</div>';
    return `<div class="d-flex flex-wrap mb-3 align-items-center" style="gap:.5rem">
        <strong data-music-bpm>${s.bpm} BPM</strong>
        <button type="button" class="btn btn-sm btn-outline-secondary" data-music-times="0.5">Half</button>
        <button type="button" class="btn btn-sm btn-outline-secondary" data-music-times="2">Double</button>
        <span class="small text-muted">if the rays change too fast or too slowly for this track</span></div>`;
}

function body(ieee) {
    const s = known.get(ieee);
    if (!s) return '<div class="small text-muted">Loading…</div>';
    if (!s.zones.length && !s.zone) return '<div class="small text-muted">Make an OpenZone zone on the Media page first. A zone can be a single speaker.</div>';
    const preset = s.preset || choices.get(ieee) || 'party', ms = s.offset_ms || 0, at = s.max_offset_ms;
    const look = on => `btn btn-sm ${on ? 'btn-primary' : 'btn-outline-secondary'}`;
    return `
        <div class="small text-muted mb-1">Follow</div>
        <div class="d-flex flex-wrap gap-2 mb-3">
            <button type="button" class="${look(!s.zone)}" data-music-off aria-pressed="${!s.zone}">Nothing</button>
            ${s.zones.map(z => `<button type="button" class="${look(z.id === s.zone)} text-break" data-music-zone="${escapeHtml(z.id)}" aria-pressed="${z.id === s.zone}">${escapeHtml(z.name)}</button>`).join('')}
        </div>
        ${s.zone ? `<div class="small text-muted mb-1">Look</div>
        <div class="d-flex flex-wrap mb-3 align-items-center" style="gap:.5rem">
            ${Object.entries(LOOKS).map(([k, name]) => `<button type="button" class="${look(k === s.look)}" data-music-look="${k}" aria-pressed="${k === s.look}">${name}</button>`).join('')}
        </div>${tempo(s)}` : ''}
        <div class="small text-muted mb-1">Colours</div>
        <div class="row row-cols-3 g-2 mb-3">${s.presets.map(p => `<div class="col">
            <button type="button" class="${look(p.id === preset)} d-flex flex-column align-items-center w-100 h-100 p-1" data-music-preset="${escapeHtml(p.id)}" aria-pressed="${p.id === preset}">
                <span class="w-100 rounded mb-1" style="height:14px;background:linear-gradient(90deg,${p.colours.map(escapeHtml).join(',')})"></span>${escapeHtml(p.name)}</button></div>`).join('')}</div>
        ${s.zone ? `<div class="small text-muted mb-1">Timing</div>
        <div class="d-flex flex-wrap align-items-center" style="gap:.5rem">
            <button type="button" class="btn btn-sm btn-outline-secondary" data-music-shift="${-STEP_MS}" ${ms <= -at ? 'disabled' : ''}>Lights earlier</button>
            <span class="small" data-music-timing>${ms ? `${Math.abs(ms)} ms ${ms > 0 ? 'later' : 'earlier'}` : 'As measured'}</span>
            <button type="button" class="btn btn-sm btn-outline-secondary" data-music-shift="${STEP_MS}" ${ms >= at ? 'disabled' : ''}>Lights later</button>
        </div>
        <div class="small text-muted mt-2" role="status">${s.zones.some(z => z.id === s.zone) ? DOING[s.doing] || '' : 'That zone no longer exists. Choose another.'}</div>` : ''}
        ${s.problem ? `<div class="small text-danger mt-2 text-break">${escapeHtml(s.problem)}</div>` : ''}
        ${s.others?.count ? `<div class="small text-muted mt-2">Other Zigbee devices answer in ${Math.round(s.others.typical_ms)} / ${Math.round(s.others.slow_ms)} ms (typical / slow).</div>` : ''}`;
}

export function stripMusicHtml(device) {
    if (!STRIPS.test(device.model || '')) return '';
    if (!timer) timer = setTimeout(() => poll(device.ieee), 0);
    return `<div class="col-12 col-md-6 mb-3"><div class="card h-100">
        <div class="card-header"><strong><i class="fas fa-music text-primary"></i> Music</strong></div>
        <div class="card-body" data-strip-music="${escapeHtml(device.ieee)}">${body(device.ieee)}</div></div></div>`;
}

function draw(ieee) {
    const el = card(ieee), html = body(ieee);
    // Not under a finger: the tap would land on a button that is gone.
    if (el && el._html !== html && !el.matches(':active')) { el.innerHTML = html; el._html = html; }
}

async function call(ieee, method, data, path = '') {
    const res = await fetch(`/api/device/${encodeURIComponent(ieee)}/music${path}`, { method, headers: { 'Content-Type': 'application/json' }, body: data ? JSON.stringify(data) : undefined });
    const out = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(typeof out.detail === 'string' ? out.detail : `Failed (${res.status})`);
    known.set(ieee, out);
    draw(ieee);
}

async function poll(ieee) {
    if (card(ieee) && !document.hidden) await call(ieee, 'GET').catch(() => {});
    // The next draw of a strip's tab starts it again.
    timer = card(ieee) ? setTimeout(() => poll(ieee), POLL_MS) : null;
}

document.addEventListener('click', async e => {
    const b = e.target.closest?.('[data-strip-music] button');
    if (!b) return;
    const ieee = b.closest('[data-strip-music]').dataset.stripMusic, s = known.get(ieee), d = b.dataset;
    if (!s) return;
    if (d.musicPreset) choices.set(ieee, d.musicPreset);
    const want = { zone: d.musicZone || s.zone, look: d.musicLook || s.look || 'disco', preset: d.musicPreset || s.preset || choices.get(ieee) || 'party',
        offset_ms: Math.max(-s.max_offset_ms, Math.min(s.max_offset_ms, (s.offset_ms || 0) + Number(d.musicShift || 0))) };
    if (!want.zone) return draw(ieee);
    b.disabled = true;
    try { await (d.musicTimes ? call(ieee, 'POST', { times: Number(d.musicTimes) }, '/tempo') : 'musicOff' in d ? call(ieee, 'DELETE') : call(ieee, 'PUT', want)); }
    catch (err) { window.toast?.error(err.message); }
    b.disabled = false;
});
