/**
 * Shelly / ESPHome / Hue Sync device modal. Controls come from the device's own `controls`
 * list (what its channels can do), readings from its state, so one layout
 * serves both. Reuses the #capModal shell. Backend: modules/lan_devices.py.
 */

import { state } from '../state.js';
import { escapeHtml } from '../utils.js';
import { ensureChambers, renderChamberPicker } from '../chambers.js';
import { dropSlider, holdSlider, onSliderSettled, renderAround, sliderAttrs, sliderValue } from '../slider-hold.js';

// Readings shown when present; a channel suffix (_1, _2) is shown as "· 1".
const READINGS = [
    ['power', 'Power', 'W'], ['energy', 'Energy', 'kWh'], ['voltage', 'Voltage', 'V'],
    ['current', 'Current', 'A'], ['temperature', 'Temperature', '°C'], ['humidity', 'Humidity', '%'],
    ['illuminance', 'Light', 'lx'], ['battery', 'Battery', '%'], ['co2', 'CO₂', 'ppm'],
    ['pm25', 'PM2.5', 'µg/m³'], ['device_temperature', 'Device temp', '°C'],
    ['occupancy', 'Motion', ''], ['contact', 'Contact', ''], ['water_leak', 'Leak', ''],
    ['cover_state', 'Cover', ''],
];

let openIeee = null;

function device() {
    return (state.devices || []).find(d => d.ieee === openIeee);
}

function fmt(key, v, unit) {
    if (key === 'contact') return v ? 'closed' : 'open';
    if (typeof v === 'boolean') return v ? 'yes' : 'no';
    if (typeof v === 'number') return `${Math.round(v * 100) / 100}${unit ? ' ' + unit : ''}`;
    return escapeHtml(v);
}

function readingsHtml(s) {
    const rows = [];
    for (const [key, label, unit] of READINGS) {
        for (const k of Object.keys(s).filter(k => k === key || new RegExp(`^${key}_\\d+$`).test(k)).sort()) {
            const ch = k === key ? '' : ` · ${k.slice(key.length + 1)}`;
            rows.push(`<div class="col-6 col-md-3"><div class="border rounded p-2 h-100">
                <div class="small text-muted">${label}${ch}</div>
                <div class="fw-semibold">${fmt(key, s[k], unit)}</div></div></div>`);
        }
    }
    return rows.length ? `<div class="row g-2 mb-3">${rows.join('')}</div>` : '';
}

function channelState(s, ep, multi) {
    const sfx = multi ? `_${ep}` : '';
    const mireds = s[`color_temp${sfx}`];
    return { on: s[`on${sfx}`], brightness: s[`level${sfx}`], position: s[`position${sfx}`],
             color_temp: mireds ? Math.round(1e6 / mireds) : undefined };
}

function selectHtml(d, c, ep, multi) {
    const now = d.state?.[c.command + (multi ? `_${ep}` : '')];
    const id = `lan_${c.command}_${ep}`;
    return `<div class="col-12 col-sm-6"><label class="form-label small mb-1" for="${id}">${escapeHtml(c.label)}</label>
        <select class="form-select form-select-sm lan-select" id="${id}" data-cmd="${escapeHtml(c.command)}" data-ep="${ep}">
            ${c.options.some(o => o.value === now) ? '' : '<option value="" selected disabled>—</option>'}
            ${c.options.map(o => `<option value="${escapeHtml(o.value)}" ${o.value === now ? 'selected' : ''}>${escapeHtml(o.label)}</option>`).join('')}
        </select></div>`;
}

function controlsHtml(d) {
    const controls = d.controls || [];
    if (!controls.length) return '<div class="text-muted small">This device reports readings only.</div>';
    const eps = [...new Set(controls.filter(c => c.endpoint_id).map(c => c.endpoint_id))];
    const multi = eps.length > 1;
    const groups = eps.map(ep => {
        const cs = controls.filter(c => c.endpoint_id === ep);
        const st = channelState(d.state || {}, ep, multi);
        // Controls are labelled "<channel name> On"; the name set on the device heads the group.
        const named = cs[0]?.label.replace(/ (On|Off|Toggle|Open|Close|Stop|Position|Brightness)$/, '');
        const heading = named && named !== cs[0].label ? named : `Channel ${ep}`;
        const title = multi || st.on !== undefined ? `<div class="small fw-semibold mb-1">${multi ? escapeHtml(heading) : 'Power'}
            ${st.on === undefined ? '' : `<span class="badge ${st.on ? 'bg-success' : 'bg-secondary'} ms-1">${st.on ? 'on' : 'off'}</span>`}</div>` : '';
        const buttons = cs.filter(c => !['slider', 'select'].includes(c.type)).map(c => `
            <button type="button" class="btn btn-sm ${c.command === 'on' ? 'btn-success' : c.command === 'off' ? 'btn-secondary' : 'btn-outline-primary'} lan-cmd"
                data-cmd="${escapeHtml(c.command)}" data-ep="${ep}">${escapeHtml(c.label.replace(/^.* (?=(On|Off|Toggle|Open|Close|Stop)$)/, ''))}</button>`).join('');
        const sliders = cs.filter(c => c.type === 'slider').map(c => {
            const key = `lan:${d.ieee}:${c.command}:${ep}`;
            const cur = sliderValue(key, st[c.command]);
            const kelvin = c.command === 'color_temp';
            const unit = kelvin ? 'K' : '%';
            const id = `lan_${c.command}_${ep}`;
            return `<label class="form-label small mb-0 mt-2" for="${id}">${escapeHtml(c.label)}
                    <span class="text-muted" id="${id}_v">${cur === undefined ? '—' : cur + unit}</span></label>
                <input type="range" class="form-range lan-slider" id="${id}" min="${c.min}" max="${c.max}"
                    value="${cur ?? c.min}" data-cmd="${escapeHtml(c.command)}" data-ep="${ep}" ${sliderAttrs(key, kelvin ? 100 : 2)}
                    oninput="document.getElementById('${id}_v').textContent = this.value + '${unit}'"
                    onchange="window.lanSliderSend(this)">`;
        }).join('');
        const selects = cs.filter(c => c.type === 'select').map(c => selectHtml(d, c, ep, multi)).join('');
        return `<div class="mb-3">${title}<div class="d-flex flex-wrap gap-2">${buttons}</div>
            ${selects ? `<div class="row g-2 mt-1">${selects}</div>` : ''}${sliders}</div>`;
    }).join('');
    const presses = controls.filter(c => c.command === 'press').map(c => `
        <button type="button" class="btn btn-sm btn-outline-secondary lan-cmd" data-cmd="press"
            data-value="${escapeHtml(c.value)}">${escapeHtml(c.label)}</button>`).join('');
    return groups + (presses ? `<div class="d-flex flex-wrap gap-2">${presses}</div>` : '');
}

function render() {
    const d = device();
    const body = document.getElementById('capModalBody');
    if (!d || !body) return;
    const title = document.querySelector('#capModal .modal-title');
    if (title) title.textContent = d.friendly_name;
    const online = d.available === false
        ? '<span class="badge bg-danger">offline</span>'
        : d.available ? '<span class="badge bg-success">online</span>' : '<span class="badge bg-secondary">connecting</span>';
    const drawn = renderAround(body, `
        <div class="d-flex flex-wrap align-items-center gap-2 mb-3">
            ${online}
            <span class="text-muted small">${escapeHtml(d.manufacturer)} ${escapeHtml(d.model || '')} · ${escapeHtml((d.ip_addresses || [])[0] || '')}</span>
        </div>
        ${d.available === false && d.error ? `<div class="small text-danger mb-3">${escapeHtml(d.error)}</div>` : ''}
        ${readingsHtml(d.state || {})}
        ${controlsHtml(d)}
        ${renderChamberPicker(d)}`);
    if (!drawn) return;     // the old buttons are still there, already wired
    body.querySelectorAll('.lan-cmd').forEach(b => b.addEventListener('click', async () => {
        b.disabled = true;
        await send(b.dataset.cmd, b.dataset.value ?? null, Number(b.dataset.ep) || null);
        b.disabled = false;
    }));
    body.querySelectorAll('.lan-select').forEach(s => s.addEventListener('change',
        () => send(s.dataset.cmd, s.value, Number(s.dataset.ep) || null)));
}

window.lanSliderSend = r => send(r.dataset.cmd, Number(r.value), Number(r.dataset.ep) || null);

onSliderSettled('lan:', key => { if (openIeee && key.startsWith(`lan:${openIeee}:`)) render(); });

async function send(command, value, endpoint) {
    const ieee = openIeee;
    if (['open', 'close', 'stop'].includes(command)) {
        const key = `lan:${ieee}:position:${endpoint}`;
        if (command === 'stop') dropSlider(key);
        else holdSlider(key, command === 'open' ? 100 : 0, 2);
        render();
    }
    const failed = message => {
        window.toast?.error(message);
        dropSlider(`lan:${ieee}:`);
        if (openIeee === ieee) render();
    };
    try {
        const r = await fetch('/api/device/command', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ieee, command, value, endpoint }),
        });
        const data = await r.json().catch(() => ({}));
        if (!r.ok || data.success === false) failed(data.error || data.detail || `Failed (${r.status})`);
    } catch (e) {
        failed(e.message);
    }
}

function onUpdate(ev) {
    if (ev.detail?.ieee === openIeee) render();
}

export function openLanDeviceModal(ieee) {
    const modalEl = document.getElementById('capModal');
    if (!modalEl) return;
    openIeee = ieee;
    render();
    ensureChambers().then(() => { if (openIeee === ieee) render(); });
    window.addEventListener('zmm-device-updated', onUpdate);
    modalEl.addEventListener('hidden.bs.modal', () => {
        window.removeEventListener('zmm-device-updated', onUpdate);
        openIeee = null;
    }, { once: true });
    bootstrap.Modal.getOrCreateInstance(modalEl).show();
}
