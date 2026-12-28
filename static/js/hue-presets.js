/* A Hue gradient strip's colour presets, on its Control tab (docs/hue-sync.md).
   The tab redraws whenever the device reports, so the card is drawn from the last
   answer and its buttons are handled here, on the document. */

import { escapeHtml } from './utils.js';

const STRIPS = /^LCX00[123]$/;          // as ZONES in modules/hue_stream.py
const POLL_MS = 4000;
const known = new Map();                // ieee -> last answer
const choices = new Map();              // ieee -> { motion, speed }, for the next preset
let timer = null;

const card = ieee => document.querySelector(`[data-strip-presets="${ieee}"]`);
const choice = ieee => {
    const s = known.get(ieee);
    return s?.playing ? { motion: s.motion, speed: s.speed } : { motion: true, speed: 'medium', ...choices.get(ieee) };
};
const times = t => (Number.isFinite(t?.typical_ms) ? `${Math.round(t.typical_ms)} / ${Math.round(t.slow_ms)} ms` : '—');

function body(ieee) {
    const s = known.get(ieee);
    if (!s) return '<div class="small text-muted">Loading…</div>';
    const { motion, speed } = choice(ieee);
    const pick = (attr, on, text) => `<button type="button" class="btn btn-sm ${on ? 'btn-primary' : 'btn-outline-secondary'}" ${attr} aria-pressed="${on}">${text}</button>`;
    return `
        <div class="row row-cols-3 g-2 mb-3">${s.presets.map(p => `<div class="col">
            <button type="button" class="btn btn-sm d-flex flex-column align-items-center w-100 h-100 p-1 ${p.id === s.playing ? 'btn-primary' : 'btn-outline-secondary'}" data-preset="${escapeHtml(p.id)}" aria-pressed="${p.id === s.playing}">
                <span class="w-100 rounded mb-1" style="height:14px;background:linear-gradient(90deg,${p.colours.map(escapeHtml).join(',')})"></span>${escapeHtml(p.name)}</button></div>`).join('')}</div>
        <div class="d-flex flex-wrap gap-3 align-items-end">
            <div><div class="small text-muted mb-1">Motion</div><div class="btn-group" role="group" aria-label="Motion">${pick('data-preset-motion="1"', motion, 'On')}${pick('data-preset-motion=""', !motion, 'Off')}</div></div>
            ${motion ? `<div><div class="small text-muted mb-1">Speed</div><div class="btn-group" role="group" aria-label="Speed">${s.speeds.map(v => pick(`data-preset-speed="${escapeHtml(v)}"`, v === speed, escapeHtml(v[0].toUpperCase() + v.slice(1)))).join('')}</div></div>` : ''}
            ${s.playing ? '<button type="button" class="btn btn-sm btn-outline-danger ms-auto" data-preset-stop>Stop</button>' : ''}
        </div>
        ${s.playing ? `<div class="small text-muted mt-2" role="status">${s.waiting ? `The strip is following the ${escapeHtml(s.waiting)}. The preset comes back afterwards.` : 'The brightness slider sets the preset\'s brightness. Stop puts the strip back as it was.'}</div>` : ''}
        ${s.problem ? `<div class="small text-danger mt-2 text-break">${escapeHtml(s.problem)}</div>` : ''}
        ${s.playing && s.motion && s.others?.playing?.count ? `<div class="small text-muted mt-2">Other Zigbee devices answer in ${times(s.others.playing)} (typical / slow); before the preset, ${times(s.others.before)}.</div>` : ''}`;
}

export function stripPresetsHtml(device) {
    if (!STRIPS.test(device.model || '')) return '';
    if (!timer) timer = setTimeout(() => poll(device.ieee), 0);
    return `<div class="col-12 col-md-6 mb-3"><div class="card h-100">
        <div class="card-header"><strong><i class="fas fa-palette text-primary"></i> Colour presets</strong></div>
        <div class="card-body" data-strip-presets="${escapeHtml(device.ieee)}">${body(device.ieee)}</div></div></div>`;
}

function draw(ieee) {
    const el = card(ieee), html = body(ieee);
    // Not under a finger: the tap would land on a button that is gone.
    if (el && el._html !== html && !el.matches(':active')) { el.innerHTML = html; el._html = html; }
}

async function call(ieee, method, data) {
    const res = await fetch(`/api/device/${encodeURIComponent(ieee)}/preset`, { method, headers: { 'Content-Type': 'application/json' }, body: data ? JSON.stringify(data) : undefined });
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
    const b = e.target.closest?.('[data-strip-presets] button');
    if (!b) return;
    const ieee = b.closest('[data-strip-presets]').dataset.stripPresets, s = known.get(ieee), d = b.dataset;
    const want = { ...choice(ieee) };
    if ('presetMotion' in d) want.motion = !!d.presetMotion;
    if (d.presetSpeed) want.speed = d.presetSpeed;
    choices.set(ieee, want);
    const preset = d.preset || s?.playing;
    if (!preset) return draw(ieee);
    b.disabled = true;
    try { await ('presetStop' in d ? call(ieee, 'DELETE') : call(ieee, 'PUT', { ...want, preset })); }
    catch (err) { window.toast?.error(err.message); }
    b.disabled = false;
});
