/* The Music sub-tab of a Hue gradient strip's Control tab: the zone it follows, and its light show
   (docs/hue-sync.md, "Light shows"). Drawn and handled as hue-presets.js is, and for the same reason. */

import { escapeHtml } from './utils.js';
import { openDj } from './hue-dj.js';

const STRIPS = /^LCX00[123]$/;          // as ZONES in modules/hue_stream.py
const POLL_MS = 4000;
const STEP_MS = 25;
const MOST_COLOURS = 7;
const known = new Map();                // ieee -> last answer
const choices = new Map();              // ieee -> colours picked before any zone
const tabs = new Map();                 // ieee -> 'music' while that sub-tab is open
const drafts = new Map();               // ieee -> { set: {id, name, colours} } or { show: {name} }, being typed
const pressed = new Map();              // ieee -> the show last chosen, to save changes over
let sure = null;                        // the delete button pressed once
let timer = null;

const card = ieee => document.querySelector(`[data-strip-music="${ieee}"]`);
const LOOKS = { disco: 'Disco', pulse: 'Pulse' };
const PACES = { auto: 'Auto', glide: 'Flow', 4: 'Every 4 beats', 2: 'Every 2', 1: 'Every beat' };
const DOING = {
    waiting: 'Waiting for the zone to play.',
    following: 'Following the music. The brightness slider sets the most it reaches.',
    tv: 'The strip is following the TV. The music comes back afterwards.',
    ended: 'Stopped until the zone next starts, because the strip was switched off or given a colour. Press the zone to follow now.',
};
const look = on => `btn btn-sm ${on ? 'btn-primary' : 'btn-outline-secondary'}`;
const pick = (attr, on, text) => `<button type="button" class="${look(on)}" ${attr} aria-pressed="${on}">${text}</button>`;
const part = (title, html, hint = '') => `<div class="small text-muted mb-1">${title}</div>${html}${hint ? `<div class="small text-muted mt-1">${hint}</div>` : ''}<div class="mb-3"></div>`;
const wrap = html => `<div class="d-flex flex-wrap align-items-center" style="gap:.5rem">${html}</div>`;
const stripes = colours => `<span class="w-100 rounded mb-1" style="height:14px;background:linear-gradient(90deg,${colours.map(escapeHtml).join(',')})"></span>`;

function tempo(s) {
    if (s.doing !== 'following' || s.look !== 'disco' && !s.dj) return '';
    if (!s.finds_beat) return '<div class="small text-muted mb-3">Finding the beat needs the EQ engine, which this build lacks. The strip pulses instead.</div>';
    if (!s.bpm) return '<div class="small text-muted mb-3" data-music-bpm>Listening for the beat.</div>';
    const doing = s.stride === 0 ? 'gliding' : s.stride ? `a flash every ${s.stride === 1 ? 'beat' : `${s.stride} beats`}` : '';
    return `<div class="mb-3">${wrap(`<strong data-music-bpm>${s.bpm} BPM</strong>${doing ? `<span class="small">${doing}</span>` : ''}
        <button type="button" class="btn btn-sm btn-outline-secondary" data-music-times="0.5">Half</button>
        <button type="button" class="btn btn-sm btn-outline-secondary" data-music-times="2">Double</button>`)}
        <div class="small text-muted mt-1">Half or Double if this track is counted too fast or too slowly.</div></div>`;
}

function order(s) {
    const names = Object.fromEntries(s.pattern_names.map(p => [p.id, p.name]));
    const rest = s.pattern_names.map(p => p.id).filter(id => !s.patterns.includes(id));
    const row = (id, i) => {
        const on = i >= 0, name = escapeHtml(names[id]);
        const move = (by, icon, text) => `<button type="button" class="btn btn-sm btn-outline-secondary" data-music-move="${id}" data-by="${by}" aria-label="${name} ${text}" ${!on || s.shuffle || !s.patterns[i + by] ? 'disabled' : ''}><i class="fas fa-arrow-${icon}"></i></button>`;
        return `<div class="d-flex align-items-center mb-1" style="gap:.5rem">
            <button type="button" class="${look(on)} flex-grow-1 text-start" data-music-pattern="${id}" aria-pressed="${on}"><i class="fas fa-${on ? 'check' : 'minus'} fa-fw me-1"></i>${on && !s.shuffle ? `${i + 1}. ` : ''}${name}</button>
            ${move(-1, 'up', 'earlier')}${move(1, 'down', 'later')}</div>`;
    };
    return `<div style="max-width:24rem">${s.patterns.map(row).join('')}${rest.map(id => row(id, -1)).join('')}</div>
        ${pick('data-music-shuffle', s.shuffle, '<i class="fas fa-shuffle me-1"></i>Shuffle')}`;
}

function setEditor(draft) {
    return `<div class="border rounded p-2 mt-2">
        <input class="form-control form-control-sm mb-2" data-draft-name maxlength="40" placeholder="Name" aria-label="Name of the colours" value="${escapeHtml(draft.name)}">
        <div class="d-flex w-100 mb-2">${stripes(draft.colours)}</div>
        ${wrap(draft.colours.map((c, i) => `<span class="d-inline-flex align-items-center"><input type="color" class="form-control form-control-color form-control-sm" data-draft-colour="${i}" aria-label="Colour ${i + 1}" value="${escapeHtml(c)}">
            ${draft.colours.length > 2 ? `<button type="button" class="btn btn-sm" data-draft-less="${i}" aria-label="Remove colour ${i + 1}"><i class="fas fa-xmark"></i></button>` : ''}</span>`).join('')
        + (draft.colours.length < MOST_COLOURS ? '<button type="button" class="btn btn-sm btn-outline-secondary" data-draft-more><i class="fas fa-plus me-1"></i>Colour</button>' : ''))}
        <div class="mt-2">${wrap(`<button type="button" class="btn btn-sm btn-primary" data-draft-save="sets">Save colours</button>
            <button type="button" class="btn btn-sm btn-outline-secondary" data-draft-cancel>Cancel</button>
            ${draft.id ? remove('sets', draft.id) : ''}`)}</div></div>`;
}

const remove = (kind, id) => `<button type="button" class="btn btn-sm btn-outline-danger ms-auto" data-music-delete="${kind}/${escapeHtml(id)}">${sure === `${kind}/${id}` ? 'Press again to delete' : 'Delete'}</button>`;

function colours(s, preset, draft) {
    const now = s.presets.find(p => p.id === preset);
    return `<div class="row row-cols-3 row-cols-lg-5 g-2">${s.presets.map(p => `<div class="col">
        <button type="button" class="${look(p.id === preset)} d-flex flex-column align-items-center w-100 h-100 p-1 text-break" data-music-preset="${escapeHtml(p.id)}" aria-pressed="${p.id === preset}">${stripes(p.colours)}${escapeHtml(p.name)}</button></div>`).join('')}</div>
        ${draft ? setEditor(draft) : `<div class="mt-2">${wrap(`<button type="button" class="btn btn-sm btn-outline-secondary" data-draft-set><i class="fas fa-plus me-1"></i>New colours</button>
            ${now ? `<button type="button" class="btn btn-sm btn-outline-secondary text-break" data-draft-set="${escapeHtml(now.id)}">${now.own ? 'Edit' : 'Copy'} ${escapeHtml(now.name)}</button>` : ''}`)}</div>`}`;
}

function shows(s, ieee, draft) {
    const last = s.shows.find(x => x.id === pressed.get(ieee));
    return `${wrap(s.shows.map(x => pick(`data-music-show="${escapeHtml(x.id)}"`, x.id === s.show, escapeHtml(x.name))).join('')
        + (draft ? `<input class="form-control form-control-sm" style="width:11rem" data-draft-name maxlength="40" placeholder="Name" aria-label="Name of the show" value="${escapeHtml(draft.name)}">
            <button type="button" class="btn btn-sm btn-primary" data-draft-save="shows">Save</button>
            <button type="button" class="btn btn-sm btn-outline-secondary" data-draft-cancel>Cancel</button>
            ${draft.id ? remove('shows', draft.id) : ''}`
            : s.show ? `<button type="button" class="btn btn-sm btn-outline-secondary" data-draft-show="${escapeHtml(s.show)}">Rename or delete</button>`
                : `<button type="button" class="btn btn-sm btn-outline-secondary" data-draft-show><i class="fas fa-plus me-1"></i>Save this as a show</button>
            ${last ? `<button type="button" class="btn btn-sm btn-outline-secondary text-break" data-show-over="${escapeHtml(last.id)}">Save over ${escapeHtml(last.name)}</button>` : ''}`))}`;
}

function body(ieee) {
    const s = known.get(ieee);
    if (!s) return '<div class="small text-muted">Loading…</div>';
    if (!s.zones.length && !s.zone) return '<div class="small text-muted">Make an OpenZone zone on the Media page first. A zone can be a single speaker.</div>';
    const preset = s.preset || choices.get(ieee) || 'party', ms = s.offset_ms || 0, at = s.max_offset_ms;
    const draft = drafts.get(ieee) || {}, disco = s.zone && s.look === 'disco';
    return `
        ${s.zone ? `<button type="button" class="btn btn-primary w-100 mb-3" data-music-dj ${s.doing === 'following' ? '' : 'disabled'}><i class="fas fa-sliders me-1"></i>DJ mode</button>` : ''}
        ${part('Follow', wrap(pick('data-music-off', !s.zone, 'Nothing')
            + s.zones.map(z => pick(`data-music-zone="${escapeHtml(z.id)}"`, z.id === s.zone, escapeHtml(z.name))).join('')),
        s.zone ? `<span role="status">${s.zones.some(z => z.id === s.zone) ? DOING[s.doing] || '' : 'That zone no longer exists. Choose another.'}</span>` : '')}
        ${s.zone ? part('Look', wrap(Object.entries(LOOKS).map(([k, name]) => pick(`data-music-look="${k}"`, k === s.look, name)).join(''))) : ''}
        ${s.zone ? tempo(s) : ''}
        ${disco ? part('Flashes', wrap(s.paces.map(p => pick(`data-music-pace="${p}"`, p === s.pace, PACES[p] || p)).join('')),
        'Flow sends smooth waves of light round the strip. Auto flows with slow or quiet music, flashes with fast, full music, and bursts on a drop.')
            + part('Beats before the pattern changes', wrap(s.beat_choices.map(n => pick(`data-music-beats="${n}"`, n === s.beats, n || 'Never')).join('')))
            + part('Patterns', order(s)) : ''}
        ${part('Colours', colours(s, preset, draft.set))}
        ${disco ? part('Shows', shows(s, ieee, draft.show), 'A show keeps the flashes, beats, patterns and colours above.') : ''}
        ${s.zone ? part('Timing', wrap(`<button type="button" class="btn btn-sm btn-outline-secondary" data-music-shift="${-STEP_MS}" ${ms <= -at ? 'disabled' : ''}>Lights earlier</button>
            <span class="small" data-music-timing>${ms ? `${Math.abs(ms)} ms ${ms > 0 ? 'later' : 'earlier'}` : 'As measured'}</span>
            <button type="button" class="btn btn-sm btn-outline-secondary" data-music-shift="${STEP_MS}" ${ms >= at ? 'disabled' : ''}>Lights later</button>`)) : ''}
        ${s.problem ? `<div class="small text-danger text-break">${escapeHtml(s.problem)}</div>` : ''}
        ${s.others?.count ? `<div class="small text-muted">Other Zigbee devices answer in ${Math.round(s.others.typical_ms)} / ${Math.round(s.others.slow_ms)} ms (typical / slow).</div>` : ''}`;
}

/** The Control tab as Light and Music sub-tabs, for a light that can follow music; as it is for any other. */
export function withMusicTab(device, light) {
    if (!STRIPS.test(device.model || '')) return light;
    if (!timer) timer = setTimeout(() => poll(device.ieee), 0);
    const ieee = escapeHtml(device.ieee), open = tabs.get(device.ieee) || 'light';
    const tab = (id, icon, text) => `<li class="nav-item" role="presentation"><button type="button" class="nav-link py-1 ${open === id ? 'active' : ''}" role="tab" aria-selected="${open === id}" data-strip-tab="${id}" data-ieee="${ieee}"><i class="fas fa-${icon} me-1"></i>${text}</button></li>`;
    return `<ul class="nav nav-pills nav-fill mb-3" role="tablist">${tab('light', 'lightbulb', 'Light')}${tab('music', 'music', 'Music')}</ul>
        <div data-strip-pane="light" ${open === 'light' ? '' : 'hidden'}>${light}</div>
        <div data-strip-pane="music" ${open === 'music' ? '' : 'hidden'}><div class="card"><div class="card-body" data-strip-music="${ieee}">${body(device.ieee)}</div></div></div>`;
}

function draw(ieee, asked = false) {
    const el = card(ieee), html = body(ieee);
    if (!el || el._html === html) return;
    // Not under a finger: the tap would land on a button that is gone. Nor under a name being typed.
    if (!asked && (el.matches(':active') || el.querySelector?.('input:focus'))) return;
    el.innerHTML = html;
    el._html = html;
}

async function call(ieee, method, data, path = '') {
    const res = await fetch(`/api/device/${encodeURIComponent(ieee)}/music${path}`, { method, headers: { 'Content-Type': 'application/json' }, body: data ? JSON.stringify(data) : undefined });
    const out = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(typeof out.detail === 'string' ? out.detail : `Failed (${res.status})`);
    known.set(ieee, out);
    draw(ieee, method !== 'GET');
    return out;
}

async function poll(ieee) {
    if (card(ieee) && !document.hidden) await call(ieee, 'GET').catch(() => {});
    // The next draw of a strip's tab starts it again.
    timer = card(ieee) ? setTimeout(() => poll(ieee), POLL_MS) : null;
}

function openTab(b) {
    const { stripTab: id, ieee } = b.dataset;
    tabs.set(ieee, id);
    const root = b.closest('ul').parentElement;
    root.querySelectorAll('[data-strip-tab]').forEach(t => { t.classList.toggle('active', t === b); t.setAttribute('aria-selected', t === b); });
    root.querySelectorAll('[data-strip-pane]').forEach(p => { p.hidden = p.dataset.stripPane !== id; });
}

/** What a press on the draft of a set or show does; true when it was one. */
async function drafting(ieee, d, s) {
    const draft = drafts.get(ieee);
    if ('draftSet' in d) {
        const from = s.presets.find(p => p.id === d.draftSet);
        drafts.set(ieee, { set: { id: from?.own ? from.id : null, name: from ? (from.own ? from.name : `My ${from.name}`) : '', colours: from ? [...from.colours] : ['#ff0000', '#0000ff'] } });
    } else if ('draftShow' in d) {
        const from = s.shows.find(x => x.id === d.draftShow);
        drafts.set(ieee, { show: { id: from?.id || null, name: from?.name || '' } });
    } else if ('draftCancel' in d) drafts.delete(ieee);
    else if ('draftMore' in d) draft.set.colours.push(draft.set.colours.at(-1));
    else if ('draftLess' in d) draft.set.colours.splice(Number(d.draftLess), 1);
    else if (d.draftSave) {
        const what = draft.set || draft.show;
        const out = await call(ieee, 'PUT', { id: what.id, name: what.name, ...(draft.set ? { colours: draft.set.colours } : {}) }, `/${d.draftSave}`);
        drafts.delete(ieee);
        if (draft.set) {
            choices.set(ieee, out.saved);
            if (out.zone) await call(ieee, 'PUT', settings(ieee, { preset: out.saved }));
        } else pressed.set(ieee, out.saved);
    } else return false;
    sure = null;
    draw(ieee, true);
    return true;
}

function settings(ieee, change) {
    const s = known.get(ieee);
    return { zone: s.zone, look: s.look || 'disco', preset: s.preset || choices.get(ieee) || 'party', offset_ms: s.offset_ms || 0,
        pace: s.pace, beats: s.beats, patterns: s.patterns, shuffle: s.shuffle, ...change };
}

function changed(d, s) {
    const out = {};
    if (d.musicZone) out.zone = d.musicZone;
    if (d.musicLook) out.look = d.musicLook;
    if (d.musicPreset) out.preset = d.musicPreset;
    if (d.musicPace) out.pace = d.musicPace;
    if (d.musicBeats) out.beats = Number(d.musicBeats);
    if (d.musicShift) out.offset_ms = Math.max(-s.max_offset_ms, Math.min(s.max_offset_ms, (s.offset_ms || 0) + Number(d.musicShift)));
    if ('musicShuffle' in d) out.shuffle = !s.shuffle;
    if (d.musicPattern) {
        out.patterns = s.patterns.includes(d.musicPattern) ? s.patterns.filter(p => p !== d.musicPattern) : [...s.patterns, d.musicPattern];
        if (!out.patterns.length) throw new Error('Keep at least one pattern');
    }
    if (d.musicMove) {
        const i = s.patterns.indexOf(d.musicMove), to = i + Number(d.by);
        out.patterns = [...s.patterns];
        [out.patterns[i], out.patterns[to]] = [out.patterns[to], out.patterns[i]];
    }
    return out;
}

async function press(ieee, d, s) {
    if (await drafting(ieee, d, s)) return;
    if (d.musicDelete) {
        if (sure !== d.musicDelete) { sure = d.musicDelete; return draw(ieee, true); }
        sure = null;
        await call(ieee, 'DELETE', null, `/${d.musicDelete}`);
        drafts.delete(ieee);
        return draw(ieee, true);
    }
    if ('musicDj' in d) return openDj(ieee);
    if (d.musicTimes) return call(ieee, 'POST', { times: Number(d.musicTimes) }, '/tempo');
    if ('musicOff' in d) return call(ieee, 'DELETE');
    if (d.showOver) return call(ieee, 'PUT', { id: d.showOver, name: s.shows.find(x => x.id === d.showOver)?.name }, '/shows');
    if (d.musicShow) {
        pressed.set(ieee, d.musicShow);
        return call(ieee, 'PUT', { zone: s.zone, look: 'disco', offset_ms: s.offset_ms || 0, show: d.musicShow });
    }
    if (d.musicPreset) choices.set(ieee, d.musicPreset);
    const want = settings(ieee, changed(d, s));
    return want.zone ? call(ieee, 'PUT', want) : draw(ieee, true);
}

document.addEventListener('click', async e => {
    const tab = e.target.closest?.('[data-strip-tab]');
    if (tab) return openTab(tab);
    const b = e.target.closest?.('[data-strip-music] button');
    if (!b) return;
    const ieee = b.closest('[data-strip-music]').dataset.stripMusic, s = known.get(ieee);
    if (!s) return;
    b.disabled = true;
    try { await press(ieee, b.dataset, s); }
    catch (err) { window.toast?.error(err.message); }
    b.disabled = false;
});

// What is typed is kept here, since the tab may be drawn again at any time.
for (const type of ['input', 'change']) {
    document.addEventListener(type, e => {
        const box = e.target.closest?.('[data-strip-music]');
        const draft = box && drafts.get(box.dataset.stripMusic), d = e.target.dataset;
        if (!draft) return;
        if ('draftName' in d) (draft.set || draft.show).name = e.target.value;
        if ('draftColour' in d) draft.set.colours[Number(d.draftColour)] = e.target.value;
        // Not while the picker is still open.
        if ('draftColour' in d && type === 'change') draw(box.dataset.stripMusic, true);
    });
}
