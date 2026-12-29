/* DJ mode: a full-screen desk over the show a strip is playing (docs/hue-sync.md, "DJ mode"). */

import { escapeHtml } from './utils.js';

const POLL_MS = 1000;                   // well inside the hub's GONE_S
const SEND_MS = 120;                    // a fader being dragged
const TAP_BREAK_MS = 2500;
const CSS = `
.hue-dj{position:fixed;inset:0;z-index:2000;overflow-y:auto;background:#0d0f14;color:#e9ecf1;padding:.75rem;padding-bottom:max(.75rem,env(safe-area-inset-bottom));overscroll-behavior:contain;touch-action:pan-y}
.hue-dj .in{max-width:46rem;margin:0 auto}
.hue-dj h2{font-size:.8rem;font-weight:600;color:#9aa3b2;margin:1rem 0 .4rem}
.hue-dj .row1{display:flex;align-items:center;gap:.5rem;flex-wrap:wrap}
.hue-dj .pads{display:grid;gap:.5rem;grid-template-columns:repeat(4,minmax(0,1fr))}
.hue-dj .pads.wide{grid-template-columns:repeat(auto-fill,minmax(6.2rem,1fr))}
.hue-dj button{min-height:3rem;border:1px solid #333a47;border-radius:.5rem;background:#1a1e27;color:inherit;padding:.35rem .6rem;font-size:.9rem;overflow-wrap:anywhere;touch-action:manipulation;user-select:none;-webkit-user-select:none}
.hue-dj .pads button{min-height:4rem}
.hue-dj button[aria-pressed=true]{background:#2f6fed;border-color:#7aa5ff;color:#fff}
.hue-dj button.cued{border:2px solid #ffc247;animation:hue-dj-cue 1.2s ease-in-out infinite}
.hue-dj button.alarm[aria-pressed=true]{background:#b3261e;border-color:#ff8a80}
.hue-dj button:disabled{opacity:.4}
.hue-dj button:focus-visible,.hue-dj input:focus-visible{outline:3px solid #ffc247;outline-offset:2px}
.hue-dj .bar{display:block;height:.8rem;border-radius:.25rem;margin-bottom:.3rem}
.hue-dj .count{display:flex;gap:.35rem}
.hue-dj .count i{width:2rem;height:2rem;border-radius:50%;background:#262c38;display:grid;place-items:center;font-style:normal;font-size:.85rem}
.hue-dj .count i.on{background:#ffc247;color:#111}
.hue-dj .fader{display:grid;grid-template-columns:6rem 1fr 4.5rem;align-items:center;gap:.6rem;margin-top:.5rem}
.hue-dj input[type=range]{width:100%;height:2.75rem;touch-action:none}
@keyframes hue-dj-cue{50%{border-color:#6b5320}}
@media (max-width:30rem){.hue-dj .pads:not(.wide){grid-template-columns:repeat(2,minmax(0,1fr))}}
@media (prefers-reduced-motion:reduce){.hue-dj button.cued{animation:none}}`;

let page = null;                        // { el, ieee, s, at, mode, taps, drag, timer, frame, back }

const on = v => `aria-pressed="${!!v}"`;
const name = f => (f == null ? 'As the pace' : f < 0.02 ? 'Glide' : f < 1 / 3 ? 'Every 4' : f < 2 / 3 ? 'Every 2' : 'Every beat');

export function desk(s) {
    const dj = s?.dj;
    const head = `<div class="row1"><strong class="me-auto">DJ mode</strong>
        <button type="button" data-dj-mode="cue" ${on(dj?.mode === 'cue')} ${dj ? '' : 'disabled'}>Cue</button>
        <button type="button" data-dj-mode="auto" ${on(dj?.mode === 'auto')} ${dj ? '' : 'disabled'}>Autopilot</button>
        <button type="button" data-dj-leave>Leave</button></div>`;
    if (!s) return `${head}<p class="mt-3">Loading…</p>`;
    if (!dj) return `${head}<p class="mt-3" role="status">${s.doing === 'tv' ? 'The strip is following the TV. DJ mode comes back with the music.' : 'Waiting for music in the strip\'s zone.'}</p>`;
    const pad = (what, id, text, bar = '') => `<button type="button" class="${dj.cued[what] === id ? 'cued' : ''}" data-dj-cue="${what}" data-id="${escapeHtml(id)}" ${on(dj[what] === id)}>${bar}${escapeHtml(text)}</button>`;
    const stripes = colours => `<span class="bar" style="background:linear-gradient(90deg,${colours.map(escapeHtml).join(',')})"></span>`;
    return `${head}
        <p class="small mt-2 mb-2" style="color:#9aa3b2">${dj.mode === 'cue' ? 'Nothing changes until you press a pad. It starts on the first beat of the next bar.' : 'ZMM runs the show from the music. A pad takes over on the next bar, for one turn or while Hold is on.'}</p>
        <div class="row1"><strong style="min-width:5rem">${s.bpm ? `${s.bpm} BPM` : 'No beat yet'}</strong>
            <span class="count" aria-hidden="true">${[1, 2, 3, 4].map(n => `<i>${n}</i>`).join('')}</span>
            <button type="button" data-dj-one ${s.bpm ? '' : 'disabled'}>This is 1</button>
            <button type="button" data-dj-tap>Tap tempo</button></div>
        <h2>Patterns</h2><div class="pads">${s.pattern_names.map(p => pad('pattern', p.id, p.name)).join('')}</div>
        <h2>Now</h2><div class="pads">
            <button type="button" data-dj-do="next">Next pattern</button>
            <button type="button" data-dj-flip="hold" ${on(dj.hold)} ${dj.mode === 'auto' ? '' : 'disabled'}>Hold</button>
            <button type="button" data-dj-flip="build" ${on(dj.build)} ${s.bpm ? '' : 'disabled'}>Build-up</button>
            <button type="button" class="alarm" data-dj-flip="blackout" ${on(dj.blackout)}>Blackout</button></div>
        <div class="fader"><label for="djFlash">Flashes</label><input id="djFlash" type="range" min="0" max="100" value="${Math.round((dj.flash ?? 0) * 100)}" data-dj-fader="flash">
            <button type="button" data-dj-pace ${on(dj.flash == null)}>${name(dj.flash)}</button></div>
        <div class="fader"><label for="djBright">Brightness</label><input id="djBright" type="range" min="1" max="100" value="${dj.brightness}" data-dj-fader="brightness"><span>${dj.brightness}%</span></div>
        <h2>Colours</h2><div class="pads wide">${s.presets.map(p => pad('preset', p.id, p.name, stripes(p.colours))).join('')}</div>
        ${s.shows.length ? `<h2>Shows</h2><div class="pads wide">${s.shows.map(x => pad('show', x.id, x.name)).join('')}</div>` : ''}
        ${s.problem ? `<p class="small text-danger mt-2">${escapeHtml(s.problem)}</p>` : ''}`;
}

function draw() {
    const html = desk(page.s), box = page.el.firstElementChild;
    // Not while a fader or pad is held: it would be gone from under the finger.
    if (page.html === html || page.drag || box.querySelector('button:active')) return;
    const focus = document.activeElement?.closest?.('.hue-dj') && [...box.querySelectorAll('button,input')].indexOf(document.activeElement);
    box.innerHTML = page.html = html;
    if (focus >= 0 && focus !== null) box.querySelectorAll('button,input')[focus]?.focus({ preventScroll: true });
}

async function call(data) {
    const here = page, sent = performance.now();
    const res = await fetch(`/api/device/${encodeURIComponent(here.ieee)}/music/dj`, data ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) } : {});
    const out = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(typeof out.detail === 'string' ? out.detail : `Failed (${res.status})`);
    if (page !== here) return;
    here.s = out;
    here.at = (sent + performance.now()) / 2;       // when the hub gave the count
    draw();
}

const send = data => call(data).catch(err => window.toast?.error(err.message));

async function poll() {
    const here = page;
    if (!document.hidden) {
        await call().catch(() => {});
        // The zone started again, or the TV ended: on with it as it was left.
        if (page === here && here.s && !here.s.dj && here.s.doing === 'following') await call({ mode: here.mode }).catch(() => {});
    }
    if (page === here) here.timer = setTimeout(poll, POLL_MS);
}

function count() {
    if (!page) return;
    const { s, at } = page, dots = page.el.querySelectorAll('.count i');
    const beat = s?.bpm && s.bar != null ? Math.floor(s.bar + (performance.now() - at) / 60000 * s.bpm) : null;
    dots.forEach((d, i) => d.classList.toggle('on', beat !== null && ((beat % 4) + 4) % 4 === i));
    page.frame = requestAnimationFrame(count);
}

function tap() {
    const now = performance.now(), taps = page.taps;
    if (taps.length && now - taps.at(-1) > TAP_BREAK_MS) taps.length = 0;
    taps.push(now);
    if (taps.length >= 4) send({ taps: taps.slice(-8).map(t => (t - now) / 1000) });
}

function press(b) {
    const d = b.dataset, dj = page.s?.dj;
    if ('djLeave' in d) return close();
    if (d.djMode) { page.mode = d.djMode; return send({ mode: d.djMode }); }
    if (d.djCue) return send({ cue: { [d.djCue]: d.id } });
    if (d.djFlip) return send({ [d.djFlip]: !dj?.[d.djFlip] });
    if (d.djDo) return send({ [d.djDo]: true });
    if ('djOne' in d) return send({ one: true });
    if ('djPace' in d) return send({ flash: null });
}

function fade(input, done) {
    const what = input.dataset.djFader, value = Number(input.value);
    page.drag = !done;
    clearTimeout(page.later);
    page.later = setTimeout(() => page && send({ [what]: what === 'flash' ? value / 100 : value }), done ? 0 : SEND_MS);
    const shown = input.nextElementSibling;
    if (shown) shown.textContent = what === 'flash' ? name(value / 100) : `${value}%`;
}

function key(e) {
    if (e.key !== 'Escape' || !page) return;
    e.stopPropagation();                // the device window behind would close too
    close();
}

export function close() {
    if (!page) return;
    const { el, timer, frame, later, back, ieee } = page;
    page = null;
    clearTimeout(timer);
    clearTimeout(later);
    cancelAnimationFrame(frame);
    el.remove();
    document.removeEventListener('keydown', key, true);
    back?.focus?.();
    fetch(`/api/device/${encodeURIComponent(ieee)}/music/dj`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{"leave":true}' }).catch(() => {});
}

export function openDj(ieee) {
    close();
    const el = document.createElement('div');
    el.className = 'hue-dj';
    el.setAttribute('role', 'dialog');
    el.setAttribute('aria-label', 'DJ mode');
    el.innerHTML = `<div class="in">${desk(null)}</div><style>${CSS}</style>`;
    page = { el, ieee, s: null, at: 0, mode: 'auto', taps: [], drag: false, back: document.activeElement };
    el.addEventListener('click', e => { const b = e.target.closest('button'); if (b && !('djTap' in b.dataset)) press(b); });
    // On the way down: a click comes too late to keep time.
    el.addEventListener('pointerdown', e => { if (e.target.closest('[data-dj-tap]')) tap(); });
    el.addEventListener('keydown', e => { if (e.target.closest('[data-dj-tap]') && !e.repeat && (e.key === ' ' || e.key === 'Enter')) tap(); });
    el.addEventListener('input', e => { if (e.target.dataset.djFader) fade(e.target, false); });
    el.addEventListener('change', e => { if (e.target.dataset.djFader) fade(e.target, true); });
    // Inside the device window, which keeps the focus to itself.
    (document.querySelector('.modal.show') || document.body).appendChild(el);
    document.addEventListener('keydown', key, true);
    el.querySelector('[data-dj-leave]')?.focus();
    poll();
    count();
}
