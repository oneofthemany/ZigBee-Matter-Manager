/**
 * Mesh health (docs/mesh-health.md §3-6): the Mesh health sub-tab of the mesh
 * view, and the Mesh card in the device modal's Overview.
 */

import { state } from './state.js';
import { escapeHtml, formatTime, whileVisible } from './utils.js';

const REFRESH_MS = 15000;
let timer = null;

const badge = (cls, text) => `<span class="badge ${cls}">${escapeHtml(text)}</span>`;
const when = sec => formatTime(sec * 1000);

/** Unnamed on purpose: it sits inside the Overview's settings form, whose Apply
 *  sends every named control. */
function switchedToggle(ieee, on) {
    return `
        <label class="form-check form-switch small mb-0">
            <input class="form-check-input" type="checkbox" role="switch"
                   data-mesh-switched="${escapeHtml(ieee)}" ${on ? 'checked' : ''}>
            <span class="form-check-label">On a switched supply</span>
        </label>`;
}

const adviceHtml = p => (p.advice || [])
    .map(a => `<div class="small text-warning-emphasis"><i class="fas fa-triangle-exclamation me-1"></i>${escapeHtml(a)}</div>`)
    .join('');

const childNames = kids => kids?.length
    ? kids.map(k => escapeHtml(k.name)).join(', ')
    : 'none known';

/** The device modal's card; empty for a device the mesh watch says nothing about. */
export function meshCardHtml(device) {
    const m = device.mesh;
    if (!m || (!m.router && !m.parent && !m.lost)) return '';
    let body = '';
    if (m.lost) body += `<div class="small mb-1">${badge('bg-danger', 'Dropped off the mesh')}</div>`;
    if (m.router) {
        body += `
            ${m.silent ? `<div class="small mb-1">${badge('bg-danger', 'Not responding')}</div>` : ''}
            ${switchedToggle(device.ieee, m.switched)}
            <div class="form-text x-small mt-0">Turn on if a wall switch or socket can cut its power:
                battery devices that talk through it are then flagged.</div>
            <div class="small mt-1 text-break">Battery devices and routers below it: ${childNames(m.children)}</div>`;
    } else if (m.parent) {
        const p = m.parent;
        body += `
            <div class="small text-break">Talks through <strong>${escapeHtml(p.name)}</strong>
                ${p.lqi != null ? `<span class="text-muted">LQI ${escapeHtml(p.lqi)}</span>` : ''}
                ${p.silent ? badge('bg-danger', 'Not responding') : ''}</div>
            ${adviceHtml(p)}`;
    }
    return `
        <div class="card mb-3" data-mesh-card="${escapeHtml(device.ieee)}">
            <div class="card-header py-1 bg-white fw-bold text-primary small">Mesh</div>
            <div class="card-body p-2">${body}</div>
        </div>`;
}

function section(title, items, empty) {
    return `
        <h6 class="mt-3 mb-2">${title}</h6>
        ${items.length
            ? `<div class="list-group">${items.map(i => `<div class="list-group-item py-2 text-break">${i}</div>`).join('')}</div>`
            : `<div class="small text-muted">${empty}</div>`}`;
}

function rescueHtml(r) {
    const removed = r.removed?.length ? ` ${r.removed.length} unknown device(s) removed.` : '';
    return `
        <div class="d-flex flex-wrap gap-2 align-items-center">
            <strong>${escapeHtml(r.name)}</strong>
            ${r.back ? badge('bg-success', 'Back') : badge('bg-secondary', 'Still lost')}
            <span class="small text-muted">${escapeHtml(when(r.start))}</span>
        </div>
        ${r.ended_by || removed ? `<div class="small">${r.ended_by ? `Ended early: ${escapeHtml(r.ended_by)}.` : ''}${removed}</div>` : ''}`;
}

/** The sub-tab's whole content, from GET /api/network/mesh-health. */
export function meshHealthHtml(h) {
    if (!h?.success) {
        return `<div class="alert alert-info mb-0">${escapeHtml(h?.error || 'Mesh health is not available.')}</div>`;
    }
    const open = h.window && h.lost.find(l => l.ieee === h.window.ieee);
    const lost = h.lost.map(l => `
        <strong>${escapeHtml(l.name)}</strong>
        <div class="small text-muted">Last heard ${escapeHtml(when(l.last_seen))}</div>`);
    const weak = h.weak.map(w => `
        <div><strong>${escapeHtml(w.name)}</strong> <span class="small text-muted">via ${escapeHtml(w.parent.name)}</span></div>
        ${adviceHtml(w.parent)}`);
    const routers = h.routers.map(r => `
        <div class="d-flex flex-wrap justify-content-between gap-2 align-items-center">
            <div><strong>${escapeHtml(r.name)}</strong> ${r.silent ? badge('bg-danger', 'Not responding') : ''}</div>
            ${switchedToggle(r.ieee, r.switched)}
        </div>
        <div class="small text-muted">Below it: ${childNames(r.children)}</div>`);
    return `
        ${h.window ? `<div class="alert alert-info py-2 small mb-0">Joining is open to let
            <strong>${escapeHtml(open?.name || h.window.ieee)}</strong> back on. Unknown devices are removed.</div>` : ''}
        ${section('Dropped off', lost, 'Every battery device has been heard on time.')}
        ${section('Weak parents', weak, 'No battery device talks through a switched or weakly linked router.')}
        ${section('Routers', routers, 'No routers.')}
        ${section('Recent rescues', h.rescues.map(rescueHtml), 'None since ZMM started.')}`;
}

export async function loadMeshHealth() {
    const host = document.getElementById('meshHealthBody');
    if (!host) return;
    try {
        const res = await fetch('/api/network/mesh-health');
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const html = meshHealthHtml(await res.json());
        // Never under a toggle in use: it would lose focus or a pending change.
        if (!host.querySelector('[data-mesh-switched]:focus, [data-mesh-switched]:disabled')) host.innerHTML = html;
    } catch (e) {
        host.innerHTML = `<div class="alert alert-danger mb-0">Mesh health could not be loaded: ${escapeHtml(e.message)}</div>`;
    }
}

function stop() {
    clearInterval(timer);
    timer = null;
}

/** Bind the sub-tab after mesh.js has drawn it: loads on show, refreshes while shown. */
export function initMeshHealthTab() {
    stop();   // the mesh view is redrawn on every show
    const btn = document.querySelector('button[data-bs-target="#meshHealth"]');
    btn?.addEventListener('shown.bs.tab', () => {
        stop();
        loadMeshHealth();
        timer = setInterval(whileVisible(loadMeshHealth), REFRESH_MS);
    });
    btn?.addEventListener('hidden.bs.tab', stop);
}

export async function setSwitched(input) {
    const ieee = input.dataset.meshSwitched, on = input.checked;
    input.disabled = true;
    try {
        const res = await fetch('/api/network/mesh-health/switched', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ieee, switched: on }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.success) throw new Error(data.error || data.detail || `HTTP ${res.status}`);
        for (const d of [state.deviceCache?.[ieee], (state.devices || []).find(x => x.ieee === ieee)]) {
            if (d) d.mesh = data.mesh;
        }
        input.disabled = false;
        input.blur();
        // Its children's flags changed with it.
        window.loadDevices?.();
        loadMeshHealth();
    } catch (e) {
        input.checked = !on;
        input.disabled = false;
        window.toast?.error(`Not saved: ${e.message}`);
    }
}

document.addEventListener('change', e => {
    if (e.target?.dataset?.meshSwitched) setSwitched(e.target);
});
