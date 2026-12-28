/* Settings -> APIs -> Hue Sync: ZMM in the Hue bridge's place. Shown once a Hue
   gradient strip has joined ZMM. Backend: modules/hue_bridge.py. */

import { escapeHtml } from './utils.js';

const URL = '/api/huesync/bridge';
const POLL_MS = 3000, BUTTON_MS = 60000, BUTTON_EVERY_MS = 2000;
const times = t => (Number.isFinite(t?.typical_ms) ? `${Math.round(t.typical_ms)} / ${Math.round(t.slow_ms)} ms` : '—');

async function call(method, path = '', body) {
    const res = await fetch(URL + path, { method, headers: { 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `Failed (${res.status})`);
    return data;
}

function summary(s) {
    if (s.moving) return `Moving the box to ${s.moving === 'zmm' ? 'ZMM' : 'the Hue bridge'}. This can take up to a minute…`;
    if (!s.box) return s.box_error || 'The sync box isn\'t answering.';
    if (s.box.uses === 'zmm') return s.stream?.streaming ? 'The box uses ZMM, and the strip is following the TV.' : 'The box uses ZMM. Light sync is off.';
    if (s.box.uses !== 'hue') return 'The box has no bridge.';
    return s.strips?.length ? 'The box uses the Hue bridge but the strip is on ZMM, so the strip can\'t follow the TV yet.' : 'The box uses the Hue bridge.';
}

function numbers(s) {
    if (!s.on || !s.sender) return '';
    const n = s.sender, row = (k, v) => `<div class="d-flex justify-content-between gap-3"><span class="text-muted">${k}</span><span class="text-end">${v}</span></div>`;
    return `<div class="small mt-2">
        ${row('Colours from the box', s.stream?.received ?? '—')}
        ${row('Sent to the strip', `${n.sent} (${n.failed} failed)`)}
        ${row('Skipped for newer ones', n.skipped)}
        ${row('Sending one', times(n.send))}
        ${row('Other devices, syncing', times(n.others.syncing))}
        ${row('Other devices, not syncing', times(n.others.not_syncing))}
        <div class="text-muted">Times: typical / slow (1 in 20 is slower).</div></div>
        <details class="small mt-2"><summary>What the box asked ZMM</summary>
            <div class="font-monospace text-break">${(s.stream?.requests || []).map(escapeHtml).join('<br>') || 'Nothing yet'}</div></details>`;
}

export function bridgeHtml(s) {
    if (!s?.built || (!s.strips?.length && !s.on)) return '';
    const zmm = s.box?.uses === 'zmm' || (s.on && !s.moving), busy = s.moving ? 'disabled' : '';
    const problem = s.error || s.sender?.problem || s.stream?.problem;
    return `<div class="card mt-3"><div class="card-body">
        <strong>Without the Hue bridge</strong>
        <p class="small text-muted mb-2">The box sends its colours to ZMM, and ZMM sends them to the strip.</p>
        <div class="small" role="status">${escapeHtml(summary(s))}</div>
        ${problem ? `<div class="small text-danger mt-1 text-break">${escapeHtml(problem)}</div>` : ''}
        ${zmm ? '' : `<div class="small mt-2"><i class="fas fa-${s.way_back ? 'circle-check text-success' : 'circle text-muted'} me-1"></i>
            Way back to the Hue bridge ${s.way_back ? 'saved' : 'not saved yet. The Hue bridge must be plugged in for this.'}</div>`}
        <div class="d-flex flex-wrap gap-2 mt-2">
            ${zmm ? `<button type="button" class="btn btn-sm btn-outline-secondary" id="hueBridgeBack" ${busy}>Move the box back to the Hue bridge</button>`
                : `<button type="button" class="btn btn-sm btn-${s.way_back ? 'outline-secondary' : 'primary'}" id="hueBridgeSave" ${busy}>${s.way_back ? 'Save it again' : 'Save the way back'}</button>
                   <button type="button" class="btn btn-sm btn-primary" id="hueBridgeMove" ${busy || (s.way_back ? '' : 'disabled')}>Move the box to ZMM</button>`}
        </div>
        ${zmm ? `<div class="small text-muted mt-2">This moves only the box. For TV lighting through the Hue bridge, the strip has to be
            removed from ZMM and added to the Hue bridge again too.</div>` : ''}
        <div id="hueBridgeNote" class="small mt-2" role="status"></div>
        ${numbers(s)}
    </div></div>`;
}

export async function mountHueBridge(box) {
    if (!box) return;
    let waiting = false;
    const later = () => { clearTimeout(box._timer); if (document.contains(box)) box._timer = setTimeout(refresh, POLL_MS); };
    const say = text => { const n = box.querySelector('#hueBridgeNote'); if (n) n.textContent = text; };
    const show = s => {
        const open = box.querySelector('details')?.open;
        box.innerHTML = bridgeHtml(s);
        if (open) box.querySelector('details')?.setAttribute('open', '');
        const on = (id, fn) => box.querySelector(id)?.addEventListener('click', async ev => {
            ev.currentTarget.disabled = true;
            try { await fn(); } catch (e) { window.toast?.error(e.message); }
            waiting = false;
            refresh();
        });
        on('#hueBridgeSave', save);
        on('#hueBridgeMove', () => call('PUT', '', { to: 'zmm' }));
        on('#hueBridgeBack', () => call('PUT', '', { to: 'hue' }));
        if (box.innerHTML) later();
    };
    const save = async () => {
        waiting = true;
        for (const until = Date.now() + BUTTON_MS; Date.now() < until && document.contains(box);) {
            if (!(await call('POST', '/way-back')).waiting) return;
            say('Press the round button on top of the Hue bridge now.');
            await new Promise(done => setTimeout(done, BUTTON_EVERY_MS));
        }
        throw new Error('The Hue bridge\'s button wasn\'t pressed within a minute. Try again.');
    };
    const refresh = async () => {
        // A redraw would wipe the instruction while the button is awaited.
        if (waiting) return;
        try { const s = await call('GET'); if (!waiting) show(s); }
        catch { if (box.innerHTML) later(); }
    };
    await refresh();
}
