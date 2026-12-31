/* Settings -> APIs -> Hue Sync: the strip speed test. Shown only once a Hue
   gradient strip has joined ZMM. Backend: modules/hue_stream.py. */

import { escapeHtml } from './utils.js';

const URL = '/api/huesync/strip-test';
const POLL_MS = 2000;
const times = t => (Number.isFinite(t?.typical_ms) ? `${Math.round(t.typical_ms)} / ${Math.round(t.slow_ms)}` : '—');

async function call(method, body) {
    const res = await fetch(URL, { method, headers: { 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `Failed (${res.status})`);
    return data;
}

function stateText(s) {
    if (s.state === 'quiet') return 'Timing ordinary traffic first (30 seconds)…';
    if (s.state === 'streaming') return `Streaming ${s.rate} colours a second (step ${s.results.length + 1} of ${s.rates.length})…`;
    if (s.state === 'done') return 'Finished: every speed was tried. The strip is back as it was.';
    if (s.state === 'stopped' || s.state === 'failed') return `${s.reason}. The strip was put back.`;
    return '';
}

function resultsHtml(s) {
    if (!s.quiet && !s.results?.length) return '';
    const row = (name, r) => `<tr><td class="text-nowrap">${name}</td><td>${r.sent ?? '—'}</td><td>${r.failed ?? '—'}</td><td>${r.dropped ?? '—'}</td>
        <td class="text-nowrap">${times(r.send)}</td>
        <td><span class="text-nowrap">${times(r.commands)}</span>${r.commands_lost ? ` (${r.commands_lost} lost)` : ''}</td></tr>`;
    return `<div class="table-responsive mt-2"><table class="table table-sm small mb-1">
        <thead><tr><th>Speed</th><th>Sent</th><th>Failed</th><th>Dropped</th><th>Colours</th><th>Others</th></tr></thead>
        <tbody>${s.quiet ? row('Quiet', s.quiet) : ''}${s.results.map(r => row(`${r.rate}/s`, r)).join('')}</tbody></table></div>
        <div class="small text-muted">Milliseconds, typical / slow (1 in 20 is slower). Colours: sending one colour message. Others: another device answering.</div>`;
}

export function stripTestHtml(s) {
    if (!s?.strips?.length && !s?.running) return '';
    return `<div class="card mt-3"><div class="card-body">
        <strong>Strip speed test</strong>
        <p class="small text-muted mb-2">Streams a moving rainbow to the strip at ${s.rates.join(', ')} colours a second, a minute each,
            to see what this hub's Zigbee radio can carry. Other devices may respond more slowly while it runs.</p>
        <div class="d-flex flex-wrap gap-2 align-items-center">
            <select class="form-select form-select-sm" style="width:auto;max-width:100%" id="stripTestDevice" aria-label="Strip" ${s.running ? 'disabled' : ''}>
                ${(s.strips || []).map(d => `<option value="${escapeHtml(d.ieee)}">${escapeHtml(d.name)}</option>`).join('')}</select>
            ${s.running ? '<button type="button" class="btn btn-sm btn-danger" id="stripTestStop">Stop</button>'
                : '<button type="button" class="btn btn-sm btn-primary" id="stripTestStart">Start</button>'}
        </div>
        <div class="small mt-2" role="status">${escapeHtml(stateText(s))}</div>
        ${resultsHtml(s)}
    </div></div>`;
}

export async function mountStripTest(box) {
    if (!box) return;
    const show = s => {
        box.innerHTML = stripTestHtml(s);
        const on = (id, method, body) => box.querySelector(id)?.addEventListener('click', async ev => {
            ev.currentTarget.disabled = true;
            try { show(await call(method, body?.())); }
            catch (e) { window.toast?.error(e.message); refresh(); }
        });
        on('#stripTestStart', 'POST', () => ({ ieee: box.querySelector('#stripTestDevice').value }));
        on('#stripTestStop', 'DELETE');
        clearTimeout(box._stripTimer);
        if (s.running && document.contains(box)) box._stripTimer = setTimeout(refresh, POLL_MS);
    };
    const refresh = async () => {
        try { show(await call('GET')); }
        catch (e) { if (document.contains(box) && box.innerHTML) box._stripTimer = setTimeout(refresh, POLL_MS); }
    };
    await refresh();
}
