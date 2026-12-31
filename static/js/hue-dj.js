/* DJ mode: a full-screen desk over the show a strip is playing (docs/hue-sync.md, "DJ mode").
   Every press shows at once, and then says what came of it. */

import { escapeHtml } from './utils.js';

const LIVE_MS = 250;                    // the strip's picture and the count
const FULL_EVERY = 40;                  // looks between asking for colours and shows too, made elsewhere
const SEND_MS = 120;                    // a fader being dragged
const HELD_MS = 1500;                   // a fader just let go isn't moved by an older answer
const TAP_BREAK_MS = 2500;
const TAPS = 4;
const ZONES = 7;
const CSS = `
.hue-dj{position:fixed;inset:0;z-index:2000;overflow-y:auto;background:#0d0f14;color:#e9ecf1;padding:.75rem;padding-bottom:max(.75rem,env(safe-area-inset-bottom));overscroll-behavior:contain;touch-action:pan-y}
.hue-dj .in{max-width:46rem;margin:0 auto}
.hue-dj h2{font-size:.8rem;font-weight:600;color:#9aa3b2;margin:1rem 0 .4rem}
.hue-dj .row1{display:flex;align-items:center;gap:.5rem;flex-wrap:wrap}
.hue-dj .pads{display:grid;gap:.5rem;grid-template-columns:repeat(4,minmax(0,1fr))}
.hue-dj .pads.wide{grid-template-columns:repeat(auto-fill,minmax(6.2rem,1fr))}
.hue-dj button{position:relative;min-height:3rem;border:1px solid #333a47;border-radius:.5rem;background:#1a1e27;color:inherit;padding:.35rem .6rem;font-size:.9rem;overflow-wrap:anywhere;touch-action:manipulation;user-select:none;-webkit-user-select:none}
.hue-dj .pads button{min-height:4rem}
.hue-dj button[aria-pressed=true]{background:#2f6fed;border-color:#7aa5ff;color:#fff}
.hue-dj button.cued{border:2px solid #ffc247;animation:hue-dj-cue 1.2s ease-in-out infinite}
.hue-dj button.alarm[aria-pressed=true]{background:#b3261e;border-color:#ff8a80}
.hue-dj button:disabled{opacity:.4}
.hue-dj button:focus-visible,.hue-dj input:focus-visible{outline:3px solid #ffc247;outline-offset:2px}
.hue-dj .hit::after{content:"";position:absolute;inset:-2px;border-radius:inherit;pointer-events:none;background:rgba(255,255,255,.55);animation:hue-dj-hit .35s ease-out forwards}
.hue-dj .busy::before{content:"";position:absolute;top:.35rem;right:.35rem;width:.6rem;height:.6rem;border-radius:50%;border:2px solid #ffc247;border-top-color:transparent;animation:hue-dj-spin .7s linear infinite}
.hue-dj .top{position:sticky;top:-.75rem;z-index:1;background:#0d0f14;padding:.5rem 0;margin-top:.25rem}
.hue-dj .strip{display:flex;height:2.6rem;border-radius:.6rem;overflow:hidden;background:#000;border:1px solid #333a47}
.hue-dj .strip i{flex:1;background:#000;transition:background-color .15s linear}
.hue-dj .next{display:flex;align-items:center;gap:.5rem;min-height:3.6rem;margin-top:.5rem;padding:.3rem .6rem;border:1px solid #333a47;border-radius:.5rem}
.hue-dj .next.on{border:2px solid #ffc247}
.hue-dj .next p{margin:0;flex:1;min-width:0;overflow-wrap:anywhere}
.hue-dj .next b{display:block;color:#ffc247}
.hue-dj .said{margin:.4rem 0 0;min-height:1.5em;font-size:.95rem}
.hue-dj .said.bad{color:#ff8a80}
.hue-dj .bar{display:block;height:.8rem;border-radius:.25rem;margin-bottom:.3rem}
.hue-dj .count{display:flex;gap:.35rem}
.hue-dj .count i{width:2rem;height:2rem;border-radius:50%;background:#262c38;display:grid;place-items:center;font-style:normal;font-size:.85rem}
.hue-dj .count i.on{background:#ffc247;color:#111}
.hue-dj .taps{display:inline-flex;gap:.2rem;margin-left:.4rem;vertical-align:middle}
.hue-dj .taps i{width:.6rem;height:.6rem;border-radius:50%;background:#3b4352}
.hue-dj .taps i.on{background:#ffc247}
.hue-dj .fader{display:grid;grid-template-columns:6rem 1fr 4.5rem;align-items:center;gap:.6rem;margin-top:.5rem}
.hue-dj input[type=range]{width:100%;height:2.75rem;touch-action:none}
@keyframes hue-dj-cue{50%{border-color:#6b5320}}
@keyframes hue-dj-hit{to{opacity:0;transform:scale(1.06)}}
@keyframes hue-dj-spin{to{transform:rotate(1turn)}}
@media (max-width:30rem){.hue-dj .pads:not(.wide){grid-template-columns:repeat(2,minmax(0,1fr))}}
@media (prefers-reduced-motion:reduce){.hue-dj button.cued,.hue-dj .busy::before{animation:none}}`;

let page = null;                        // { el, ieee, s, at, mode, taps, held, said, timer, frame, back }

const on = v => `aria-pressed="${!!v}"`;
const pace = f => (f == null ? 'As the pace' : f < 0.02 ? 'Glide' : f < 1 / 3 ? 'Every 4' : f < 2 / 3 ? 'Every 2' : 'Every beat');
const mod4 = n => ((n % 4) + 4) % 4;

/** The names of what waits, or null. */
export function waiting(s) {
    const cued = s?.dj?.cued || {}, lists = { show: s?.shows, pattern: s?.pattern_names, preset: s?.presets };
    const names = Object.keys(lists).filter(k => cued[k]).map(k => lists[k]?.find(x => x.id === cued[k])?.name || cued[k]);
    return names.length ? names.join(' and ') : null;
}

export const beatsLeft = bar => 4 - Math.floor(mod4(bar));
const inBeats = bar => { const n = beatsLeft(bar); return `in ${n} beat${n === 1 ? '' : 's'}`; };

/** What a press came to, in words. sent: what was asked; s: the hub's answer; was: the state before. */
export function outcome(sent, s, was) {
    const dj = s.dj || {}, find = (list, id) => list?.find(x => x.id === id)?.name || id;
    if (sent.taps) return s.tapped === 'matched' ? `Your taps match the beat ZMM found: ${s.bpm} BPM` : `The lights now follow your taps: ${s.bpm} BPM`;
    if (sent.cue) {
        const [what, id] = Object.entries(sent.cue)[0];
        const name = find({ show: s.shows, pattern: s.pattern_names, preset: s.presets }[what], id);
        if (dj.cued?.[what] === id) return s.bar == null ? `${name} starts now` : `${name} is lined up`;
        return was?.dj?.cued?.[what] === id ? `${name} cancelled` : `${name} started`;
    }
    if (sent.next) return `Next: ${waiting(s) || find(s.pattern_names, dj.pattern)}`;
    if (sent.go) return `${waiting(was) || 'It'} started`;
    if (sent.cancel) return 'Cancelled. Nothing is waiting';
    if (sent.one) return 'This beat is now 1, until the track ends';
    if ('mode' in sent) return sent.mode === 'auto' ? 'Autopilot on: ZMM runs the show' : 'Manual: nothing changes until you press a pad';
    if ('hold' in sent) return sent.hold ? 'Hold on: this pattern stays' : 'Hold off';
    if ('blackout' in sent) return sent.blackout ? 'Blackout on' : 'Blackout off: lights back';
    if ('build' in sent) return sent.build ? 'Build-up starts on the next bar' : 'Build-up stopped';
    if ('flash' in sent) return sent.flash == null ? 'Flashes follow the pace again' : `Flashes: ${pace(sent.flash).toLowerCase()}`;
    if ('brightness' in sent) return `Brightness ${sent.brightness}%`;
    return '';
}

export function desk(s) {
    const dj = s?.dj;
    const head = `<div class="row1"><strong class="me-auto">DJ mode</strong>
        <button type="button" data-dj-mode="cue" ${on(dj?.mode === 'cue')} ${dj ? '' : 'disabled'}>Manual</button>
        <button type="button" data-dj-mode="auto" ${on(dj?.mode === 'auto')} ${dj ? '' : 'disabled'}>Autopilot</button>
        <button type="button" data-dj-leave>Leave</button></div>`;
    if (!s) return `${head}<p class="mt-3">Loading…</p>`;
    if (!dj) return `${head}<p class="mt-3" role="status">${s.doing === 'tv' ? 'The strip is following the TV. DJ mode comes back with the music.' : 'Waiting for music in the strip\'s zone.'}</p>`;
    const pad = (what, id, text, bar = '') => `<button type="button" class="${dj.cued[what] === id ? 'cued' : ''}" data-dj-cue="${what}" data-id="${escapeHtml(id)}" ${on(dj[what] === id)}>${bar}${escapeHtml(text)}</button>`;
    const stripes = colours => `<span class="bar" style="background:linear-gradient(90deg,${colours.map(escapeHtml).join(',')})"></span>`;
    const next = waiting(s);
    return `${head}
        <div class="top"><div class="strip" role="img" aria-label="The strip as it is lit now" data-live>${'<i></i>'.repeat(ZONES)}</div>
            <div class="next ${next ? 'on' : ''}"><p>${next ? `<b>Next up: ${escapeHtml(next)}</b>` : `<span>${dj.mode === 'cue' ? 'Press a pad to line it up. It starts on the next bar.' : 'Autopilot is running the show. Press a pad to step in.'}</span>`}<span data-live data-dj-left></span></p>
                ${next ? '<button type="button" data-dj-do="go">Start now</button><button type="button" data-dj-do="cancel">Cancel</button>' : ''}</div>
            <p class="said" role="status" data-live></p></div>
        <div class="row1"><strong style="min-width:5rem">${s.bpm ? `${s.bpm} BPM` : 'No beat yet'}</strong>
            <span class="count" aria-hidden="true" data-live>${[1, 2, 3, 4].map(n => `<i>${n}</i>`).join('')}</span>
            <button type="button" data-dj-one ${s.bpm ? '' : 'disabled'}>This is 1</button>
            <button type="button" data-dj-tap>Tap tempo<span class="taps" aria-hidden="true" data-live>${'<i></i>'.repeat(TAPS)}</span></button></div>
        <h2>Patterns</h2><div class="pads">${s.pattern_names.map(p => pad('pattern', p.id, p.name)).join('')}</div>
        <h2>Now</h2><div class="pads">
            <button type="button" data-dj-do="next">Next pattern</button>
            <button type="button" data-dj-flip="hold" ${on(dj.hold)} ${dj.mode === 'auto' ? '' : 'disabled'}>Hold</button>
            <button type="button" data-dj-flip="build" ${on(dj.build)} ${s.bpm ? '' : 'disabled'}>Build-up</button>
            <button type="button" class="alarm" data-dj-flip="blackout" ${on(dj.blackout)}>Blackout</button></div>
        <div class="fader"><label for="djFlash">Flashes</label><input id="djFlash" type="range" min="0" max="100" value="${Math.round((dj.flash ?? 0) * 100)}" data-dj-fader="flash">
            <button type="button" data-dj-pace ${on(dj.flash == null)}>${pace(dj.flash)}</button></div>
        <div class="fader"><label for="djBright">Brightness</label><input id="djBright" type="range" min="1" max="100" value="${dj.brightness}" data-dj-fader="brightness"><span>${dj.brightness}%</span></div>
        <h2>Colours</h2><div class="pads wide">${s.presets.map(p => pad('preset', p.id, p.name, stripes(p.colours))).join('')}</div>
        ${s.shows.length ? `<h2>Shows</h2><div class="pads wide">${s.shows.map(x => pad('show', x.id, x.name)).join('')}</div>` : ''}
        ${s.problem ? `<p class="small text-danger mt-2">${escapeHtml(s.problem)}</p>` : ''}`;
}

/** Makes `old` like `next` without replacing what is the same, so nothing goes from under a finger. */
function same(old, next) {
    if (old.nodeType !== next.nodeType || old.nodeName !== next.nodeName) return old.replaceWith(next);
    if (old.nodeType !== 1) { if (old.data !== next.data) old.data = next.data; return; }
    if (old.matches('[data-live]') && next.matches('[data-live]')) return;       // moved by tick()
    const doing = ['hit', 'busy'].filter(c => old.classList.contains(c));
    for (const a of [...old.attributes]) if (!next.hasAttribute(a.name)) old.removeAttribute(a.name);
    for (const a of next.attributes) if (old.getAttribute(a.name) !== a.value) old.setAttribute(a.name, a.value);
    old.classList.add(...doing);
    if (old.matches('input') && performance.now() - page.held > HELD_MS) old.value = next.value;
    const have = [...old.childNodes], want = [...next.childNodes];
    want.forEach((n, i) => (have[i] ? same(have[i], n) : old.append(n)));
    have.slice(want.length).forEach(n => n.remove());
}

function draw() {
    const html = desk(page.s);
    if (page.html === html) return;
    page.html = html;
    const box = page.el.firstElementChild, next = document.createElement('div');
    next.className = 'in';
    next.innerHTML = html;
    same(box, next);
}

function say(text, bad = false) {
    if (page && text) page.said = { text, bad };
}

/** Moves what follows the music: the strip, the count, the countdown, the taps and the last word. */
function tick() {
    if (!page) return;
    const { el, s, at, taps, said } = page, now = performance.now();
    const bar = s?.bpm && s.bar != null ? s.bar + (now - at) / 60000 * s.bpm : null;
    el.querySelectorAll('.count i').forEach((d, i) => d.classList.toggle('on', bar !== null && Math.floor(mod4(bar)) === i));
    if (taps.length && now - taps.at(-1) > TAP_BREAK_MS) taps.length = 0;
    el.querySelectorAll('.taps i').forEach((d, i) => d.classList.toggle('on', i < taps.length));
    el.querySelectorAll('.strip i').forEach((d, i) => {
        const [level, colour] = s?.lit?.[i] || [0, '#000'];
        d.style.backgroundColor = `color-mix(in srgb, ${colour} ${Math.round(level * 100)}%, #000)`;
    });
    const put = (sel, text) => { const e = el.querySelector(sel); if (e && e.textContent !== text) e.textContent = text; return e; };
    put('[data-dj-left]', !waiting(s) ? '' : bar === null ? 'starting now' : `starts ${inBeats(bar)}`);
    put('.said', said?.text || '')?.classList.toggle('bad', !!said?.bad);
    page.frame = requestAnimationFrame(tick);
}

function take(here, out, sent) {
    const was = here.s;
    here.s = { ...was, ...out };
    here.at = (sent + performance.now()) / 2;       // when the hub gave the count
    return was;
}

async function call(data, live = false) {
    const here = page, sent = performance.now(), n = data ? (here.sent = (here.sent || 0) + 1) : here.sent;
    const res = await fetch(`/api/device/${encodeURIComponent(here.ieee)}/music/dj${live ? '/live' : ''}`, data ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) } : {});
    const out = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(typeof out.detail === 'string' ? out.detail : `The hub didn't take that (${res.status})`);
    // A look that left before a press was answered would undo it on the page.
    if (page !== here || !data && n !== here.sent) return null;
    const was = take(here, out, sent), waited = waiting(was);
    if (!data && waited && !waiting(here.s) && here.s.dj) say(`${waited} started`);
    draw();
    return { out: here.s, was };
}

/** b: what was pressed; it shows the hub is being asked until it answers. */
async function send(data, b) {
    const here = page;
    b?.classList.add('busy');
    try {
        const got = await call(data);
        if (got && !(data.tap && !data.taps)) say(outcome(data, got.out, got.was));
    } catch (err) {
        if (page === here) say(err instanceof TypeError ? 'The hub didn\'t answer. Is it reachable?' : err.message, true);
    }
    b?.classList.remove('busy');
}

async function poll(n = 0) {
    const here = page;
    if (!document.hidden) {
        await call(null, n % FULL_EVERY !== 0).catch(() => {});
        // The zone started again, or the TV ended: on with it as it was left.
        if (page === here && !here.s?.dj && n % 4 === 0) {
            await call().catch(() => {});
            if (page === here && here.s && !here.s.dj && here.s.doing === 'following') await call({ mode: here.mode }).catch(() => {});
        }
    }
    if (page === here) here.timer = setTimeout(() => poll(n + 1), LIVE_MS);
}

/** The press itself, before anything is asked of the hub. */
function felt(b) {
    b.classList.remove('hit');
    void b.offsetWidth;                 // starts the flash over
    b.classList.add('hit');
    setTimeout(() => b.classList.remove('hit'), 350);
    navigator.vibrate?.(15);
}

function tap() {
    const now = performance.now(), taps = page.taps;
    if (taps.length && now - taps.at(-1) > TAP_BREAK_MS) taps.length = 0;
    taps.push(now);
    const bpm = taps.length > 1 ? Math.round(60000 * (taps.length - 1) / (now - taps[0])) : null;
    if (taps.length < TAPS) say(`Tap ${taps.length} of ${TAPS}${bpm ? `: about ${bpm} BPM` : ''}`);
    send(taps.length < TAPS ? { tap: true } : { tap: true, taps: taps.slice(-8).map(t => (t - now) / 1000) });
}

function press(b) {
    const d = b.dataset, dj = page.s?.dj;
    if ('djLeave' in d) return close();
    if (d.djMode) { page.mode = d.djMode; return send({ mode: d.djMode }, b); }
    if (d.djCue) return send({ cue: { [d.djCue]: d.id } }, b);
    if (d.djFlip) return send({ [d.djFlip]: !dj?.[d.djFlip] }, b);
    if (d.djDo) return send({ [d.djDo]: true }, b);
    if ('djOne' in d) return send({ one: true }, b);
    if ('djPace' in d) return send({ flash: null }, b);
}

function fade(input, done) {
    const what = input.dataset.djFader, value = Number(input.value);
    page.held = performance.now();
    clearTimeout(page.later);
    page.later = setTimeout(() => page && send({ [what]: what === 'flash' ? value / 100 : value }), done ? 0 : SEND_MS);
    const shown = input.nextElementSibling;
    if (shown) shown.textContent = what === 'flash' ? pace(value / 100) : `${value}%`;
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
    page = { el, ieee, s: null, at: 0, mode: 'auto', taps: [], held: -HELD_MS, said: null, back: document.activeElement };
    el.addEventListener('click', e => { const b = e.target.closest('button'); if (b && !('djTap' in b.dataset)) press(b); });
    // On the way down: a click comes too late to keep time.
    el.addEventListener('pointerdown', e => {
        const b = e.target.closest('button');
        if (!b || b.disabled) return;
        felt(b);
        if ('djTap' in b.dataset) tap();
    });
    el.addEventListener('keydown', e => {
        const b = e.target.closest('button');
        if (!b || e.repeat || e.key !== ' ' && e.key !== 'Enter') return;
        felt(b);
        if ('djTap' in b.dataset) tap();
    });
    el.addEventListener('input', e => { if (e.target.dataset.djFader) fade(e.target, false); });
    el.addEventListener('change', e => { if (e.target.dataset.djFader) fade(e.target, true); });
    // Inside the device window, which keeps the focus to itself.
    (document.querySelector('.modal.show') || document.body).appendChild(el);
    document.addEventListener('keydown', key, true);
    el.querySelector('[data-dj-leave]')?.focus();
    poll();
    tick();
}
