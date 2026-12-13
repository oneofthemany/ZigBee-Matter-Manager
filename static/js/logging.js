/**
 * Debug Logging & Packet Capture
 * Handles log display, filtering, and debug packet inspection
 */

import { state } from './state.js';
import { getTimestamp, escapeHtml } from './utils.js';
import { analysePacket, renderPacketAnalysis } from './packet-analysis.js';
import { initPacketFlow } from './packet-flow.js';
import { compareValues } from './table-utils.js';

const log = zmmLog('logging');

// Local utility: HTML-escape arbitrary values. Defined at the very top of
// the module so it's unambiguously in scope for every function below,
// avoiding any hoisting / TDZ surprises in bundled or transformed builds.
// Debug packets cache and sort state
let _debugPacketCache = [];
let _debugSortState = { col: 'time', dir: 'desc' };

// Inject the CSS for the wider debug modal and side-by-side packet detail
// view exactly once. We do this from JS so we don't have to touch index.html.
let _debugStylesInjected = false;
function ensureDebugStyles() {
    if (_debugStylesInjected) return;
    _debugStylesInjected = true;

    const css = `
        /* Packet detail styling for the Debug ▸ Packets sub-tab. */
        #debugPackets .packet-detail-cell {
            background-color: #212529 !important;
            color: #f8f9fa !important;
        }
        #debugPackets .packet-detail-grid {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 1rem;
            align-items: start;
        }
        @media (max-width: 991.98px) {
            #debugPackets .packet-detail-grid {
                grid-template-columns: 1fr;
            }
        }
        #debugPackets .packet-detail-grid .panel-title {
            font-weight: 600;
            color: #ffd966;
            margin-bottom: 0.5rem;
            display: block;
            font-size: 0.875rem;
            letter-spacing: 0.02em;
            text-transform: uppercase;
        }
        #debugPackets .packet-detail-grid pre.raw-json {
            background: #0d0d0d;
            color: #d4d4d4;
            padding: 0.5rem;
            border-radius: 4px;
            max-height: 600px;
            overflow: auto;
            font-size: 0.78rem;
            margin: 0;
        }
    `;
    const style = document.createElement('style');
    style.id = 'zmm-debug-packet-styles';
    style.textContent = css;
    document.head.appendChild(style);
}

/**
 * Build the side-by-side detail panel HTML used for both live and refreshed
 * packet rows. Decoded analysis on the left, raw JSON on the right.
 *
 * @param {Object} packet - the packet object
 * @param {boolean} isMatter - whether this is a Matter packet (different rendering)
 * @returns {string} HTML for the inner content of the expanded row's <td>
 */
function renderDetailPanel(packet, isMatter) {
    let decodedHtml = '';
    try {
        if (isMatter) {
            decodedHtml = `
                <div class="packet-analysis border-start border-3 border-info ps-3">
                    <div class="d-flex justify-content-between align-items-start mb-2 flex-wrap gap-1">
                        <div>
                            <strong>${escapeHtml(packet.cluster_name || 'Matter')}</strong>
                            <span class="text-muted ms-2 small">cluster ${escapeHtml(packet.cluster ?? packet.data?.cluster_id ?? '?')}</span>
                        </div>
                        <span class="badge bg-info">${escapeHtml(packet.event || packet.data?.command_name || 'event')}</span>
                    </div>
                    <div class="small">
                        <div><strong>Node ID:</strong> ${escapeHtml(packet.node_id ?? '?')}</div>
                        <div><strong>Endpoint:</strong> ${escapeHtml(packet.endpoint ?? packet.data?.endpoint_id ?? '?')}</div>
                        <div><strong>Direction:</strong> ${escapeHtml(packet.direction || 'RX')}</div>
                        <div><strong>Importance:</strong> ${escapeHtml(packet.importance || 'normal')}</div>
                        ${packet.summary ? `<div class="mt-1"><strong>Summary:</strong> ${escapeHtml(packet.summary)}</div>` : ''}
                    </div>
                </div>`;
        } else {
            decodedHtml = renderPacketAnalysis(packet);
        }
    } catch (e) {
        decodedHtml = `<div class="alert alert-warning">Packet analyser error: ${escapeHtml(e.message)}</div>`;
    }

    const rawData = isMatter ? (packet.data || packet) : packet.decoded;
    let rawJson;
    try {
        rawJson = JSON.stringify(rawData, null, 2);
    } catch (e) {
        rawJson = `(failed to stringify: ${e.message})`;
    }

    return `
        <div class="p-3 packet-detail-cell">
            <div class="packet-detail-grid">
                <div class="decoded-panel">
                    <span class="panel-title"><i class="fas fa-magnifying-glass me-1"></i>Human Readable</span>
                    ${decodedHtml}
                </div>
                <div class="raw-panel">
                    <span class="panel-title"><i class="fas fa-code me-1"></i>Raw Packet</span>
                    <pre class="raw-json">${escapeHtml(rawJson)}</pre>
                </div>
            </div>
        </div>
    `;
}

// Log history and tracing — the hub keeps every line (modules/logbook.py), so
// the view survives a reload and each line can be traced. docs/logbook.md.
let visibleLimit = 150;         // grows with "Load earlier"
let historyLoaded = false;
let historyExhausted = false;
let lastRendered = '';

export function stamp(ts) {
    const d = new Date(ts * 1000);
    const pad = (n, w = 2) => String(n).padStart(w, '0');
    const day = d.toDateString() === new Date().toDateString() ? '' : `${pad(d.getMonth() + 1)}-${pad(d.getDate())} `;
    return `${day}${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}.${pad(d.getMilliseconds(), 3)}`;
}

/** Fetch stored lines older than `before` (or the newest) and merge them in. */
export async function loadLogHistory(before = null) {
    try {
        const res = await fetch(`/api/logbook/events?limit=200${before ? `&before=${before}` : ''}`);
        if (!res.ok) return;                  // no system:read: live lines only
        const rows = (await res.json()).events || [];
        if (rows.length < 200) historyExhausted = true;
        const have = new Set(state.allLogs.map(l => l.event_id).filter(Boolean));
        const add = rows.filter(r => !have.has(r.id)).map(r => ({
            event_id: r.id, ts: r.ts, timestamp: stamp(r.ts), level: r.level || 'INFO',
            message: r.message || '', ieee: r.ieee, device_name: r.device_name,
            attribute: r.attribute, category: r.category,
        }));
        state.allLogs = state.allLogs.concat(add).sort((a, b) => (a.ts || Infinity) - (b.ts || Infinity));
        historyLoaded = true;
        renderLogs();
    } catch (e) { log.debug('log history unavailable', e); }
}

async function loadEarlier() {
    const oldest = state.allLogs.find(l => l.ts);
    visibleLimit += 200;
    await loadLogHistory(oldest ? oldest.ts : null);
    renderLogs();
}

const OUTCOMES = {
    NO_MATCH: 'conditions not met', PREREQ_FAIL: 'prerequisites not met', BLOCKED: 'in cooldown', DEFERRED: 'in cooldown, re-checked when it ends',
    SUSTAIN_WAIT: 'waiting for the condition to hold', DISABLED: 'rule disabled',
};

function conditionsHtml(detail) {
    const rows = [...(detail?.conditions || []), ...(detail?.prerequisites || [])];
    if (!rows.length) return '';
    return `<ul class="list-unstyled small mb-1 ms-3">${rows.map(x => {
        const ok = String(x.result).toUpperCase() === 'PASS';
        return `<li><i class="fas ${ok ? 'fa-check text-success' : 'fa-xmark text-danger'} me-1"></i>
            <code>${escapeHtml(x.attribute ?? x.type ?? '?')} ${escapeHtml(x.operator ?? '')} ${escapeHtml(x.threshold_raw ?? x.value ?? '')}</code>
            ${x.actual_raw !== undefined ? `<span class="text-muted">— was ${escapeHtml(x.actual_raw)}</span>` : ''}</li>`;
    }).join('')}</ul>`;
}

function ruleHtml(r) {
    const badge = r.fired ? '<span class="badge bg-success">fired</span>'
        : `<span class="badge bg-secondary">${escapeHtml(OUTCOMES[r.outcome] || r.outcome || 'not fired')}</span>`;
    const why = r.entries.find(e => e.detail && (r.fired ? e.result.endsWith('_FIRING') : true));
    const steps = r.entries.filter(e => e.phase === 'step' || e.phase === 'sequence');
    return `<div class="border rounded p-2 mb-2">
        <div><strong>${escapeHtml(r.rule_name || r.rule_id)}</strong> ${badge}</div>
        ${conditionsHtml(why?.detail)}
        ${steps.length ? `<ul class="list-unstyled small mb-0 ms-3">${steps.map(e =>
            `<li class="${e.level === 'ERROR' ? 'text-danger' : ''}">${escapeHtml(e.message)}</li>`).join('')}</ul>` : ''}
    </div>`;
}

function causeHtml(cause) {
    if (!cause) return '<span class="text-muted">Reported by the device itself — no rule or person commanded it just before.</span>';
    if (cause.kind === 'user') return `<i class="fas fa-user me-1"></i>Commanded by <strong>${escapeHtml(cause.user)}</strong> from ZMM.`;
    const ch = cause.chain || {};
    const changed = Object.entries(ch.changed || {}).map(([k, v]) => `${k}=${v}`).join(', ');
    return `<i class="fas fa-gears me-1"></i>Rule <strong>${escapeHtml((cause.rules || []).join(', ') || '?')}</strong>,
        which fired because <strong>${escapeHtml(ch.trigger_name || 'a schedule')}</strong>
        ${changed ? `reported <code>${escapeHtml(changed)}</code>` : 'ran'}.`;
}

function traceHtml(t) {
    const ev = t.event, ch = t.chain;
    const section = (title, body) => `<h6 class="mt-3 mb-1">${title}</h6>${body}`;
    let html = `<div class="font-monospace small p-2 bg-dark text-light rounded text-break">${escapeHtml(ev.message)}</div>
        <div class="small text-muted mt-1">${escapeHtml(new Date(ev.ts * 1000).toLocaleString())}</div>`;
    html += section('Why it happened', `<div class="small">${causeHtml(t.cause)}</div>`);
    if (!ch) {
        html += section('What it triggered', '<div class="small text-muted">No rule looked at this — none is set to trigger on it.</div>');
        return html;
    }
    html += section('Rules that looked at it', ch.rules.length ? ch.rules.map(ruleHtml).join('')
        : '<div class="small text-muted">None.</div>');
    if ((ch.notes || []).some(n => n.level === 'WARNING' || n.level === 'ERROR')) {
        html += ch.notes.filter(n => n.level !== 'DEBUG').map(n =>
            `<div class="small text-warning-emphasis">${escapeHtml(n.message)}</div>`).join('');
    }
    if ((ch.effects || []).length) {
        html += section('What changed as a result', `<ul class="list-unstyled small mb-0">${ch.effects.map(e =>
            `<li class="font-monospace">${escapeHtml(e.message)}</li>`).join('')}</ul>`);
    }
    const then = (ch.then || []).filter(k => k.rules.length);
    if (then.length) {
        html += section('…which set off', then.map(k => `<div class="small mb-1">
            <strong>${escapeHtml(k.trigger_name || '')}</strong>: ${k.rules.map(r =>
                `${escapeHtml(r.rule_name || r.rule_id)} ${r.fired ? '<span class="badge bg-success">fired</span>'
                    : `<span class="badge bg-secondary">${escapeHtml(OUTCOMES[r.outcome] || r.outcome || 'not fired')}</span>`}`).join(', ')}
            </div>`).join(''));
    }
    return html;
}

/** Open the trace of one stored log line; also used by the device modal's History tab. */
export async function openTrace(eventId) {
    document.getElementById('logTraceModal')?.remove();
    // Opened over another modal (the device modal): stack above it and its backdrop.
    const stacked = !!document.querySelector('.modal.show');
    document.body.insertAdjacentHTML('beforeend', `
        <div class="modal fade" id="logTraceModal" tabindex="-1" aria-labelledby="logTraceTitle">
          <div class="modal-dialog modal-lg modal-dialog-scrollable"><div class="modal-content">
            <div class="modal-header py-2"><h6 class="modal-title" id="logTraceTitle">
                <i class="fas fa-diagram-project me-1"></i> Trace</h6>
              <button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Close"></button></div>
            <div class="modal-body" id="logTraceBody"><div class="text-muted small">Loading…</div></div>
          </div></div></div>`);
    const el = document.getElementById('logTraceModal');
    el.addEventListener('hidden.bs.modal', () => {
        el.remove();
        // Bootstrap drops modal-open on any hide; the modal underneath still needs it to scroll.
        if (document.querySelector('.modal.show')) document.body.classList.add('modal-open');
    });
    if (stacked) {
        el.style.zIndex = '1070';
        el.addEventListener('shown.bs.modal', () => {
            const backdrops = document.querySelectorAll('.modal-backdrop');
            const last = backdrops[backdrops.length - 1];
            if (last) last.style.zIndex = '1065';
        }, { once: true });
    }
    bootstrap.Modal.getOrCreateInstance(el).show();
    const body = document.getElementById('logTraceBody');
    try {
        const res = await fetch(`/api/logbook/trace/${encodeURIComponent(eventId)}`);
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `HTTP ${res.status}`);
        body.innerHTML = traceHtml(data);
    } catch (e) {
        body.innerHTML = `<div class="text-danger small">${escapeHtml(e.message)}</div>`;
    }
}

/**
 * Add log entry to the log buffer
 */
export function addLogEntry(log) {
    if (!log.timestamp) {
        log.timestamp = log.ts ? stamp(log.ts) : getTimestamp();
    }

    // Keep buffer size reasonable
    state.allLogs.push(log);
    if (state.allLogs.length > 2000 + visibleLimit) state.allLogs.shift();

    // Use requestAnimationFrame for smoother UI updates during packet bursts
    requestAnimationFrame(renderLogs);
}

/**
 * Render visible logs based on current filters
 */
export function renderLogs() {
    const container = document.getElementById('logs');
    if (!container) return;

    // 1. Get Filter Values
    const levelFilter = document.getElementById('logLevelFilter').value;
    const ieeeFilter = (document.getElementById('logIeeeFilter')?.value || '').toLowerCase();
    const attrFilter = (document.getElementById('logAttrFilter')?.value || '').toLowerCase();
    const keywordFilter = document.getElementById('logKeywordFilter')?.value || '';

    // Parse Keyword Filter (Support for exclusion via '!')
    const excludeMode = keywordFilter.startsWith('!');
    const keyword = excludeMode ? keywordFilter.substring(1).toLowerCase() : keywordFilter.toLowerCase();

    // 2. Filter Logs
    const visibleLogs = state.allLogs.filter(l => {
        // A. Level Filter
        if (levelFilter !== 'ALL' && l.level !== levelFilter) return false;

        // B. Verbosity Filter (Hardcoded spam reduction)
        if (!state.verboseLogging) {
            const spamPatterns = [
                // Keep these since they are common INFO/DEBUG logs
                "pending publish calls", "MQTT command:", "Sending command:",
                "Polled state =", "Polling 0x", "Polled ", "CRC error",
                "Updating state with applied settings",
                // ADDITION: Suppress basic cluster command logs from base handler if only INFO
                "cluster_command callback!"
            ];
            if (spamPatterns.some(p => l.message.includes(p)) && l.level !== 'DEBUG') return false;
        }

        // C. IEEE / Name Filter
        if (ieeeFilter) {
            const inIeee = l.ieee && l.ieee.toLowerCase().includes(ieeeFilter);
            const inName = l.device_name && l.device_name.toLowerCase().includes(ieeeFilter);
            const inMsg = l.message.toLowerCase().includes(ieeeFilter);
            if (!inIeee && !inName && !inMsg) return false;
        }

        // D. Attribute Filter
        if (attrFilter) {
            if (l.attribute && l.attribute.toLowerCase().includes(attrFilter)) return true;
            if (l.message.toLowerCase().includes(attrFilter)) return true;
            return false;
        }

        // E. Keyword / Exclude Filter
        if (keyword) {
            const msgLower = l.message.toLowerCase();
            const matches = msgLower.includes(keyword);
            if (excludeMode && matches) return false;
            if (!excludeMode && !matches) return false;
        }

        return true;
    }).slice(-visibleLimit);

    // 3. Render HTML
    const html = visibleLogs.map(l => {
        let color = '#ccc';
        if (l.level === 'INFO') color = '#4CAF50';
        else if (l.level === 'WARNING') color = '#FFC107';
        else if (l.level === 'ERROR') color = '#F44336';
        else if (l.level === 'DEBUG') color = '#2196F3';

        // Messages carry device names and reported values: escape, then
        // highlight the search as a literal, not a regex.
        let content = escapeHtml(l.message);
        if (keyword && !excludeMode) {
            const safe = escapeHtml(keyword).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
            content = content.replace(new RegExp(`(${safe})`, 'gi'), '<span class="bg-warning text-dark px-1">$1</span>');
        }

        // A stored line can be traced: what caused it, what it triggered.
        const trace = l.event_id ? ` data-eid="${escapeHtml(l.event_id)}" role="button" tabindex="0" ` +
            `title="Trace this event" style="cursor:pointer"` : '';
        return `<div class="border-bottom border-secondary log-entry py-1"${trace}>` +
               `<span class="small me-2" style="color: #b0b0b0; opacity: 0.8;">[${l.timestamp}]</span>` +
               `<span style="color:${color}" class="fw-bold me-2">[${l.level}]</span>` +
               `<span>${content}</span>` +
               `</div>`;
    }).join('');

    const earlier = historyLoaded && !historyExhausted
        ? '<div class="text-center py-1"><button type="button" class="btn btn-sm btn-outline-light" id="logLoadEarlier">Load earlier</button></div>'
        : '';
    if (!container.dataset.traceWired) {
        container.dataset.traceWired = '1';
        const go = ev => {
            if (ev.target.closest('#logLoadEarlier')) { loadEarlier(); return; }
            const row = ev.target.closest('[data-eid]');
            // Selecting text to copy isn't a click on the line.
            if (row && !String(window.getSelection()).length) openTrace(row.dataset.eid);
        };
        container.addEventListener('click', go);
        container.addEventListener('keydown', ev => { if (ev.key === 'Enter') go(ev); });
    }
    const full = earlier + html;
    if (lastRendered !== full) {
        lastRendered = full;
        container.innerHTML = full;
        if (container.scrollHeight - container.scrollTop - container.clientHeight < 200) {
            container.scrollTop = container.scrollHeight;
        }
    }
}

export function filterLogs() { renderLogs(); }
export function toggleVerboseLogging() {
    state.verboseLogging = !state.verboseLogging;
    const btn = document.getElementById('verboseLogBtn');
    if (btn) {
        if (state.verboseLogging) {
            btn.classList.replace('btn-outline-secondary', 'btn-warning');
            btn.innerHTML = '<i class="fas fa-eye"></i> Verbose';
        } else {
            btn.classList.replace('btn-warning', 'btn-outline-secondary');
            btn.innerHTML = '<i class="fas fa-eye-slash"></i> Standard';
        }
    }
    renderLogs();
}
export function clearLogs() { state.allLogs = []; renderLogs(); }

export async function checkDebugStatus() {
    try {
        const res = await fetch('/api/debug/status');
        const data = await res.json();
        updateDebugStatus(data);
    } catch (e) { log.error(e); }
}

export function updateDebugStatus(data) {
    state.debugEnabled = data.enabled || false;
    const badge = document.getElementById('debugStatusBadge');
    const enableBtn = document.getElementById('debugEnableBtn');
    const disableBtn = document.getElementById('debugDisableBtn');
    if (state.debugEnabled) {
        if (badge) badge.innerHTML = '<span class="badge bg-success">Active</span>';
        if (enableBtn) enableBtn.classList.add('d-none');
        if (disableBtn) disableBtn.classList.remove('d-none');
    } else {
        if (badge) badge.innerHTML = '<span class="badge bg-secondary">Disabled</span>';
        if (enableBtn) enableBtn.classList.remove('d-none');
        if (disableBtn) disableBtn.classList.add('d-none');
    }
}

export async function toggleDebug(enable) {
    const endpoint = enable ? '/api/debug/enable' : '/api/debug/disable';
    await fetch(endpoint, { method: 'POST' });
    checkDebugStatus();
}

/**
 * Handle Live Packet Stream (WebSocket)
 * Adds the packet to the table immediately without full refresh
 */
export function handleLivePacket(p) {
    const tbody = document.querySelector('#debugPacketsContent tbody');
    if (!tbody) return;

    // Apply client-side filtering for live packets to match current filter state
    const importanceFilter = document.getElementById('packetImportanceFilter')?.value || '';
    const directionFilter  = document.getElementById('packetDirectionFilter')?.value || '';
    const ieeeFilter = document.getElementById('packetIeeeFilter')?.value?.trim().toLowerCase() || '';
    const clusterFilter = document.getElementById('packetClusterFilter')?.value?.trim() || '';

    // Check importance filter (Critical/High = IAS Zone, Occupancy clusters)
    if (importanceFilter) {
        const importantClusters = [0x0500, 0x0406]; // IAS Zone, Occupancy
        if ((importanceFilter === 'critical' || importanceFilter === 'high') &&
            !importantClusters.includes(p.cluster)) {
            return; // Skip this packet
        }
    }

    // Direction filter
    if (directionFilter && p.direction !== directionFilter) {
        return;
    }

    // Check IEEE filter (partial match, case-insensitive)
    if (ieeeFilter && !p.ieee?.toLowerCase().includes(ieeeFilter)) {
        return; // Skip this packet
    }

    // Check cluster filter (supports hex 0x0406 or decimal 1030)
    if (clusterFilter) {
        const clusterInt = clusterFilter.startsWith('0x')
            ? parseInt(clusterFilter, 16)
            : parseInt(clusterFilter, 10);

        if (!isNaN(clusterInt) && p.cluster !== clusterInt) {
            return; // Skip this packet
        }
    }

    // Packet passes filters, add it to the table
    const ieeeShort = p.ieee ? p.ieee.substring(p.ieee.length - 8) : 'N/A';
    const device = state.deviceCache[p.ieee] || {};
    const devName = device.friendly_name || p.friendly_name || device.name || 'Unknown';
    const devModel = device.model || device.model_id || '-';
    const isMatter = p.protocol === 'matter';
    const isTx = p.direction === 'TX';

    // Protocol badge
    const protoBadge = isMatter
        ? '<span class="badge bg-info me-1" style="font-size:9px">Matter</span>'
        : '<span class="badge bg-success me-1" style="font-size:9px">Zigbee</span>';

    // Direction badge — shown for both Zigbee and Matter, RX and TX
    const dirBadge = isTx
        ? '<span class="badge bg-warning me-1" style="font-size:9px">TX</span>'
        : '<span class="badge bg-secondary me-1" style="font-size:9px">RX</span>';

    // Generate a unique ID for this packet row
    const rowId = `live-packet-${Date.now()}-${Math.floor(Math.random() * 1000)}`;

    let analysis;
    try {
        if (isTx && !isMatter) {
            // Synthetic TX command entry — analysePacket would mis-label this
            // as 'Basic / Unknown' because cluster is a sentinel.
            analysis = {
                cluster_name: p.cluster_name || 'TX Command',
                command: p.decoded?.command_name || 'Unknown',
                summary: (p.decoded?.value !== undefined && p.decoded?.value !== null)
                    ? `value=${p.decoded.value}` : ''
            };
        } else if (isMatter) {
            // Matter packets use a simplified analysis
            analysis = {
                cluster_name: p.cluster_name || `Cluster ${p.cluster || '?'}`,
                command: p.event || p.data?.command_name || 'event',
                summary: p.summary || ''
            };
        } else {
            analysis = analysePacket(p);
        }
    } catch (e) {
        log.warn('Packet analyser not available:', e);
        analysis = {
            cluster_name: p.cluster_name || `0x${(p.cluster_id || 0).toString(16).padStart(4, '0')}`,
            command: p.decoded?.command_name || p.decoded?.command_id_hex || 'Unknown',
            summary: ''
        };
    }

    let rowClass = '';
    if (isMatter) rowClass = 'table-primary';
    else if (p.cluster === 0xEF00) rowClass = 'table-warning';
    else if (p.cluster === 0x0406) rowClass = 'table-info';

    // 1. The Summary Row
    const summaryHtml = `
        <tr class="${rowClass}" style="cursor: pointer; animation: highlight 1s" onclick="togglePacketDetails('${rowId}')">
            <td class="small">${p.timestamp_str || new Date(p.timestamp * 1000).toLocaleTimeString()}</td>
            <td class="small fw-bold text-truncate" style="max-width: 150px;" title="${devName}">${protoBadge}${dirBadge}${devName}</td>
            <td class="small text-muted text-truncate" style="max-width: 100px;" title="${devModel}">${devModel}</td>
            <td class="small text-muted" title="${p.ieee}">${ieeeShort}</td>
            <td>${analysis.cluster_name}</td>
            <td class="small">${analysis.command}</td>
            <td class="small">${analysis.summary || '-'}</td>
            <td class="text-center">
                <i class="fas fa-chevron-down" id="icon-${rowId}"></i>
            </td>
        </tr>
    `;

    // 2. The Detailed Row (Hidden by default) — side-by-side decoded / raw
    const detailsHtml = `<tr id="${rowId}" style="display: none;">
        <td colspan="8" class="bg-dark text-light p-0">
            ${renderDetailPanel(p, isMatter)}
        </td>
    </tr>`;

    // Insert both rows
    tbody.insertAdjacentHTML('afterbegin', detailsHtml); // Detail row first (so it ends up below summary when prepending)
    tbody.insertAdjacentHTML('afterbegin', summaryHtml); // Summary row on top

    // Cap live rows to 2× the user-chosen limit (each packet = summary + detail row).
    // Fallback to 200 if the selector isn't present.
    const limitVal = parseInt(document.getElementById('packetLimitFilter')?.value || '100', 10);
    const maxRows = (isNaN(limitVal) ? 100 : limitVal) * 2;
    while (tbody.rows.length > maxRows) {
        tbody.lastElementChild.remove();
        tbody.lastElementChild.remove();
    }
}

/**
 * Populate the IEEE filter dropdown from state.devices.
 * Each option's value is the full lower-case IEEE; the visible label is the
 * device's friendly_name plus the last 4 hex chars of the IEEE for
 * disambiguation when names collide.
 *
 * Preserves the currently-selected IEEE across re-populations so that, for
 * example, a `device_list` WS update arriving while the modal is open does
 * not silently drop the user's filter selection.
 */
export function populateIeeeFilterDropdown() {
    const sel = document.getElementById('packetIeeeFilter');
    if (!sel) return;

    const previousValue = sel.value || '';
    const devices = (state.devices || []).slice();

    // Sort by friendly_name (case-insensitive), falling back to IEEE
    devices.sort((a, b) => {
        const an = (a.friendly_name || a.ieee || '').toLowerCase();
        const bn = (b.friendly_name || b.ieee || '').toLowerCase();
        return an.localeCompare(bn);
    });

    // Rebuild options
    sel.innerHTML = '<option value="">All Devices</option>';
    for (const d of devices) {
        if (!d.ieee) continue;
        const ieee = String(d.ieee).toLowerCase();
        const tail = ieee.replace(/:/g, '').slice(-4).toUpperCase();
        const name = d.friendly_name || ieee;

        const opt = document.createElement('option');
        opt.value = ieee;
        opt.textContent = `${name} (${tail})`;
        sel.appendChild(opt);
    }

    // Restore previous selection if it's still in the list
    if (previousValue) {
        const found = Array.from(sel.options).some(o => o.value === previousValue);
        if (found) sel.value = previousValue;
    }
}

// Expose for callers outside the module (e.g. device_list WS handler) so the
// dropdown can be refreshed when the device list changes while the modal is
// already open.
window.populateIeeeFilterDropdown = populateIeeeFilterDropdown;

// Initialise the Debug ▸ Packets sub-tab. Formerly opened a modal; the packet
// UI now lives inline in the sub-tab, so this just populates + refreshes it.
export async function viewDebugPackets() {
    ensureDebugStyles();
    populateIeeeFilterDropdown();

    // Wire change handler exactly once so changing the device dropdown
    // immediately re-runs the query, matching the more-natural behaviour
    // expected of a select control.
    const sel = document.getElementById('packetIeeeFilter');
    if (sel && !sel.dataset.changeWired) {
        sel.addEventListener('change', () => { refreshDebugPackets(); });
        sel.dataset.changeWired = '1';
    }

    // Kick off the packet-flow panel — pulls a one-shot snapshot so the
    // live-flow bar is populated immediately, then live updates take over
    // via the `packet_flow` WS message handler.
    try { initPacketFlow(); } catch (e) { log.debug('initPacketFlow failed', e); }
    // Ensure refresh is called to fetch the full data history
    await refreshDebugPackets();
}

export async function refreshDebugPackets() {
    ensureDebugStyles();
    const content = document.getElementById('debugPacketsContent');
    content.innerHTML = '<div class="text-center p-4"><i class="fas fa-spinner fa-spin"></i> Loading...</div>';

    try {
        const importanceFilter = document.getElementById('packetImportanceFilter')?.value || '';
        const directionFilter  = document.getElementById('packetDirectionFilter')?.value || '';
        const ieeeFilter       = document.getElementById('packetIeeeFilter')?.value?.trim() || '';
        const clusterFilter    = document.getElementById('packetClusterFilter')?.value?.trim() || '';
        const limitValue       = document.getElementById('packetLimitFilter')?.value || '100';

        const params = new URLSearchParams({ limit: limitValue });

        if (importanceFilter) params.append('importance', importanceFilter);
        if (directionFilter)  params.append('direction', directionFilter);
        if (ieeeFilter)       params.append('ieee', ieeeFilter);
        if (clusterFilter) {
            const clusterInt = clusterFilter.startsWith('0x')
                ? parseInt(clusterFilter, 16)
                : parseInt(clusterFilter, 10);
            if (!isNaN(clusterInt)) params.append('cluster', clusterInt.toString());
        }

        const res  = await fetch(`/api/debug/packets?${params.toString()}`);
        const data = await res.json();

        if (data.success) {
            _debugPacketCache = data.packets;
            renderDebugPacketTable();
        }
    } catch (e) {
        log.error('Full error details:', e);
        document.getElementById('debugPacketsContent').innerHTML =
            `<div class="alert alert-danger m-3">Error loading packets: ${e.message}<br><small>Check console for details</small></div>`;
    }
}

export async function exportDebugPackets() {
    const importanceFilter = document.getElementById('packetImportanceFilter')?.value || '';
    const directionFilter  = document.getElementById('packetDirectionFilter')?.value || '';
    const ieeeFilter       = document.getElementById('packetIeeeFilter')?.value?.trim() || '';
    const clusterFilter    = document.getElementById('packetClusterFilter')?.value?.trim() || '';

    // Build query — fetch all matching packets (high limit) respecting current filters
    const params = new URLSearchParams({ limit: '10000' });
    if (importanceFilter) params.append('importance', importanceFilter);
    if (directionFilter)  params.append('direction', directionFilter);
    if (ieeeFilter)       params.append('ieee', ieeeFilter);
    if (clusterFilter) {
        const clusterInt = clusterFilter.startsWith('0x')
            ? parseInt(clusterFilter, 16)
            : parseInt(clusterFilter, 10);
        if (!isNaN(clusterInt)) params.append('cluster', clusterInt.toString());
    }

    try {
        const res  = await fetch(`/api/debug/packets?${params.toString()}`);
        const data = await res.json();

        if (!data.success) {
            window.toast.error('Failed to fetch packets: ' + (data.error || 'unknown error'));
            return;
        }

        const packets = data.packets || [];
        if (packets.length === 0) {
            window.toast.warning('No packets to export.');
            return;
        }

        // Enrich each packet with device info + analysis
        const enriched = packets.map(p => {
            const device   = state.deviceCache[p.ieee] || {};
            const isMatter = p.protocol === 'matter';
            let analysis;
            try {
                if (isMatter) {
                    analysis = {
                        cluster_name: p.cluster_name || `Cluster ${p.cluster || '?'}`,
                        command:      p.event || p.data?.command_name || 'event',
                        summary:      p.summary || ''
                    };
                } else {
                    analysis = analysePacket(p);
                }
            } catch {
                analysis = {
                    cluster_name: p.cluster_name || `0x${(p.cluster || 0).toString(16).padStart(4, '0')}`,
                    command:      p.decoded?.command_name || p.decoded?.command_id_hex || 'Unknown',
                    summary:      ''
                };
            }

            return {
                time:     p.timestamp ? new Date(p.timestamp * 1000).toISOString() : null,
                time_raw: p.timestamp,
                device:   device.friendly_name || p.friendly_name || device.name || 'Unknown',
                type:     device.model || device.model_id || null,
                ieee:     p.ieee || null,
                protocol: p.protocol || 'zigbee',
                endpoint: p.endpoint || null,
                cluster:  p.cluster !== undefined ? `0x${p.cluster.toString(16).padStart(4, '0')}` : null,
                cluster_name: analysis.cluster_name,
                command:  analysis.command,
                summary:  analysis.summary,
                importance: p.importance || null,
                attribute_reports: analysis.attribute_reports || [],
                raw:      p.decoded || p.data || p,
            };
        });

        const filterInfo = [];
        if (importanceFilter) filterInfo.push(`importance=${importanceFilter}`);
        if (directionFilter)  filterInfo.push(`direction=${directionFilter}`);
        if (ieeeFilter)       filterInfo.push(`ieee=${ieeeFilter}`);
        if (clusterFilter)    filterInfo.push(`cluster=${clusterFilter}`);

        const payload = {
            exported_at: new Date().toISOString(),
            filters:     filterInfo.length ? filterInfo.join(', ') : 'none',
            count:       enriched.length,
            packets:     enriched
        };

        // Build filename with filter hints
        const ts = new Date().toISOString().replace(/[:.]/g, '-').split('T')[0];
        const parts = ['packets', ts];
        if (ieeeFilter)       parts.push(ieeeFilter.replace(/:/g, ''));
        if (clusterFilter)    parts.push(clusterFilter.replace(/^0x/i, 'c'));
        if (directionFilter)  parts.push(directionFilter.toLowerCase());
        if (importanceFilter) parts.push(importanceFilter);
        const filename = parts.join('_') + '.json';

        // Trigger download
        const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
        const url  = URL.createObjectURL(blob);
        const a    = document.createElement('a');
        a.href     = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        setTimeout(() => {
            document.body.removeChild(a);
            URL.revokeObjectURL(url);
        }, 100);

    } catch (e) {
        log.error('Export error:', e);
        window.toast.error('Export failed: ' + e.message);
    }
}

function renderDebugPacketTable() {
    const content = document.getElementById('debugPacketsContent');
    if (!content) return;

    // Pre-compute sortable values for each packet
    const rows = _debugPacketCache.map((p, idx) => {
        const ieeeShort = p.ieee ? p.ieee.substring(p.ieee.length - 8) : 'N/A';
        const device    = state.deviceCache[p.ieee] || {};
        const devName   = device.friendly_name || p.friendly_name || device.name || 'Unknown';
        const devModel  = device.model || device.model_id || '-';
        const isMatter  = p.protocol === 'matter';
        const isTx      = p.direction === 'TX';
        let analysis;
        try {
            if (isTx && !isMatter) {
                // Synthetic TX entry — bypass analysePacket which would
                // resolve the sentinel cluster to 'Basic / Unknown'.
                analysis = {
                    cluster_name: p.cluster_name || 'TX Command',
                    command:      p.decoded?.command_name || 'Unknown',
                    summary:      (p.decoded?.value !== undefined && p.decoded?.value !== null)
                        ? `value=${p.decoded.value}` : ''
                };
            } else if (isMatter) {
                analysis = {
                    cluster_name: p.cluster_name || `Cluster ${p.cluster || '?'}`,
                    command:      p.event || p.data?.command_name || 'event',
                    summary:      p.summary || ''
                };
            } else {
                analysis = analysePacket(p);
            }
        } catch (e) {
            analysis = {
                cluster_name: p.cluster_name || `0x${(p.cluster || 0).toString(16).padStart(4, '0')}`,
                command:      p.decoded?.command_name || p.decoded?.command_id_hex || 'Unknown',
                summary:      ''
            };
        }
        return { p, idx, ieeeShort, devName, devModel, analysis, isMatter };
    });

    // Sort (comparison delegated to the shared compareValues for consistency)
    const { col, dir } = _debugSortState;
    const COL_TYPE = {
        time: 'number', device: 'string', type: 'string', ieee: 'string',
        cluster: 'number', cmd: 'string', summary: 'string',
    };
    const colValue = (r) => {
        switch (col) {
            case 'device':  return r.devName;
            case 'type':    return r.devModel;
            case 'ieee':    return r.p.ieee || '';
            case 'cluster': return r.p.cluster || 0;
            case 'cmd':     return r.analysis.command;
            case 'summary': return r.analysis.summary || '';
            case 'time':
            default:        return r.p.timestamp || 0;
        }
    };
    const sign = dir === 'asc' ? 1 : -1;
    rows.sort((a, b) => sign * compareValues(colValue(a), colValue(b), COL_TYPE[col] || 'string'));

    // Build sortable header
    const COLS = [
        { key: 'time',    label: 'Time',    width: '10%' },
        { key: 'device',  label: 'Device',  width: '15%' },
        { key: 'type',    label: 'Type',    width: '10%' },
        { key: 'ieee',    label: 'IEEE',    width: '10%' },
        { key: 'cluster', label: 'Cluster', width: '15%' },
        { key: 'cmd',     label: 'Cmd',     width: '15%' },
        { key: 'summary', label: 'Summary', width: '20%' },
    ];

    const headerCells = COLS.map(({ key, label, width }) => {
        const active = _debugSortState.col === key;
        const icon   = active
            ? (_debugSortState.dir === 'asc' ? 'fa-sort-up' : 'fa-sort-down')
            : 'fa-sort';
        return `<th width="${width}" class="debug-sort-hdr" data-col="${key}" style="cursor:pointer;user-select:none;">` +
               `${label} <i class="fas ${icon} ${active ? 'text-primary' : 'text-muted'} small"></i></th>`;
    }).join('');

    let html = `<table class="table table-sm table-hover">
        <thead><tr>${headerCells}<th width="20%">Summary</th><th width="5%"></th></tr></thead>
        <tbody>`;

    if (rows.length === 0) {
        html += '<tr><td colspan="8" class="text-center text-muted py-3">No packets match the current filters</td></tr>';
    } else {
        rows.forEach(({ p, idx, ieeeShort, devName, devModel, analysis, isMatter }) => {
            try {
                const rowId = `packet-${idx}`;
                const protoBadge = isMatter
                    ? '<span class="badge bg-info me-1" style="font-size:9px">Matter</span>'
                    : '<span class="badge bg-success me-1" style="font-size:9px">Zigbee</span>';
                const dirBadge = p.direction === 'TX'
                    ? '<span class="badge bg-warning me-1" style="font-size:9px">TX</span>'
                    : '<span class="badge bg-secondary me-1" style="font-size:9px">RX</span>';

                let rowClass = '';
                if (isMatter) rowClass = 'table-primary';
                else if (p.cluster === 0xEF00) rowClass = 'table-warning';
                else if (p.cluster === 0x0406) rowClass = 'table-info';

                html += `<tr class="${rowClass}" style="cursor:pointer;" onclick="togglePacketDetails('${rowId}')">
                    <td class="small">${p.timestamp_str || (p.timestamp ? new Date(p.timestamp * 1000).toLocaleTimeString() : '-')}</td>
                    <td class="small fw-bold text-truncate" style="max-width:150px;" title="${devName}">${protoBadge}${dirBadge}${devName}</td>
                    <td class="small text-muted text-truncate" style="max-width:100px;" title="${devModel}">${devModel}</td>
                    <td class="small text-muted" title="${p.ieee || 'N/A'}">${ieeeShort}</td>
                    <td>${analysis.cluster_name}</td>
                    <td class="small">${analysis.command}</td>
                    <td class="small">${analysis.summary || '-'}</td>
                    <td class="text-center"><i class="fas fa-chevron-down" id="icon-${rowId}"></i></td>
                </tr>`;

                html += `<tr id="${rowId}" style="display:none;">
                    <td colspan="8" class="bg-dark text-light p-0">
                        ${renderDetailPanel(p, isMatter)}
                    </td>
                </tr>`;

            } catch (rowError) {
                log.error('Error rendering packet row:', rowError);
                html += `<tr><td colspan="8" class="text-danger small">Error rendering packet ${idx}: ${rowError.message}</td></tr>`;
            }
        });
    }

    html += '</tbody></table>';
    content.innerHTML = html;

    // Attach sort click handlers
    content.querySelectorAll('.debug-sort-hdr').forEach(th => {
        th.addEventListener('click', () => {
            const col = th.dataset.col;
            if (_debugSortState.col === col) {
                _debugSortState.dir = _debugSortState.dir === 'asc' ? 'desc' : 'asc';
            } else {
                _debugSortState.col = col;
                _debugSortState.dir = col === 'time' ? 'desc' : 'asc';
            }
            renderDebugPacketTable();
        });
    });
}

/**
 * Download Combined Debug Log
 */
export async function downloadDebugLog() {
    try {
        const resp = await fetch('/api/debug/log_file?lines=5000');
        const rawText = await resp.text();
        const appLogs = state.allLogs;
        const appLogsJson = JSON.stringify(appLogs, null, 4);

        const htmlContent = `
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>Zigbee Debug Report - ${new Date().toISOString()}</title>
    <style>
        body { font-family: monospace; background: #1e1e1e; color: #d4d4d4; margin: 0; padding: 20px; }
        h2 { color: #4ec9b0; border-bottom: 1px solid #333; padding-bottom: 10px; margin-top: 30px; }
        .container { display: flex; flex-direction: column; gap: 20px; }
        .section { background: #252526; padding: 15px; border-radius: 5px; border: 1px solid #333; }
        textarea { width: 100%; height: 400px; background: #1e1e1e; color: #ce9178; border: none; font-family: monospace; padding: 10px; box-sizing: border-box; resize: vertical; }
        pre { white-space: pre-wrap; word-wrap: break-word; color: #9cdcfe; margin: 0; }
        .btn { padding: 8px 16px; background: #0e639c; color: white; border: none; cursor: pointer; border-radius: 3px; font-family: sans-serif; text-decoration: none; display: inline-block; margin-bottom: 10px;}
        .btn:hover { background: #1177bb; }
    </style>
</head>
<body>
    <h1>Zigbee Debug Report</h1>
    <p>Generated: ${new Date().toLocaleString()}</p>

    <div class="container">
        <!-- SECTION 1: APPLICATION LOGS (JSON) -->
        <div class="section">
            <h2>1. Application Logs (Rich JSON Data)</h2>
            <p>Contains attribute updates, connection events, and parsed data.</p>
            <textarea readonly>${appLogsJson}</textarea>
        </div>

        <!-- SECTION 2: RAW SERVER LOGS -->
        <div class="section">
            <h2>2. Raw Zigbee Debug Log (Server)</h2>
            <p>Contains raw packet hex dumps, RX/TX frames, and stack traces.</p>
            <pre>${rawText.replace(/</g, '&lt;').replace(/>/g, '&gt;')}</pre>
        </div>
    </div>
</body>
</html>`;

        const blob = new Blob([htmlContent], { type: 'text/html' });
        const url = URL.createObjectURL(blob);
        window.open(url, '_blank');

    } catch (e) {
        log.error("Failed to generate debug report:", e);
        window.toast.error("Failed to generate report. Opening raw log instead.");
        window.open('/api/debug/log_file?lines=5000', '_blank');
    }
}

/**
 * Clear all debug packet filters and refresh the packet view
 */
export function clearDebugFilters() {
    document.getElementById('packetImportanceFilter').value = '';
    const dirEl = document.getElementById('packetDirectionFilter');
    if (dirEl) dirEl.value = '';
    document.getElementById('packetIeeeFilter').value = '';
    document.getElementById('packetClusterFilter').value = '';
    const limitEl = document.getElementById('packetLimitFilter');
    if (limitEl) limitEl.value = '100';
    refreshDebugPackets();
}

// BROWSER CONSOLE LOGGING (zmmLog namespace toggles)

/**
 * Modal for choosing which zmmLog namespaces may write to the browser
 * dev console. Selection persists in localStorage ('zmm.debug').
 * Errors always print regardless of these switches.
 */
export function showConsoleLogSettings() {
    let modal = document.getElementById('consoleLogModal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'consoleLogModal';
        modal.className = 'modal fade';
        modal.tabIndex = -1;
        modal.setAttribute('aria-hidden', 'true');
        modal.innerHTML = `
          <div class="modal-dialog modal-dialog-scrollable">
            <div class="modal-content">
              <div class="modal-header py-2">
                <h5 class="modal-title"><i class="fas fa-terminal me-1"></i> Browser Console Logging</h5>
                <button type="button" class="btn-close" data-bs-dismiss="modal"></button>
              </div>
              <div class="modal-body">
                <p class="small text-muted mb-2">
                  Enabled modules may write debug output to the browser dev console.
                  Errors are always shown. Selection is saved in this browser.
                </p>
                <div class="mb-2">
                  <button type="button" class="btn btn-outline-secondary btn-sm" id="consoleNsEnableAll">Enable all</button>
                  <button type="button" class="btn btn-outline-secondary btn-sm" id="consoleNsDisableAll">Disable all</button>
                </div>
                <div id="consoleNsList" style="columns: 2 11rem;"></div>
              </div>
            </div>
          </div>`;
        document.body.appendChild(modal);
        modal.querySelector('#consoleNsEnableAll').addEventListener('click', () => {
            zmmLog.enable('*');
            renderConsoleNsList();
        });
        modal.querySelector('#consoleNsDisableAll').addEventListener('click', () => {
            zmmLog.disable('*');
            renderConsoleNsList();
        });
    }
    renderConsoleNsList();
    bootstrap.Modal.getOrCreateInstance(modal).show();
}

function renderConsoleNsList() {
    const list = document.getElementById('consoleNsList');
    if (!list) return;
    list.innerHTML = zmmLog.namespaces().map(ns => `
        <div class="form-check form-switch">
            <input class="form-check-input" type="checkbox" id="consoleNs-${ns}"
                   data-ns="${ns}" ${zmmLog.isEnabled(ns) ? 'checked' : ''}>
            <label class="form-check-label small" for="consoleNs-${ns}"><code>${ns}</code></label>
        </div>`).join('');
    list.querySelectorAll('input[data-ns]').forEach(inp => {
        inp.addEventListener('change', () => {
            if (inp.checked) zmmLog.enable(inp.dataset.ns);
            else zmmLog.disable(inp.dataset.ns);
        });
    });
}

/**
 * Toggle packet details visibility
 */
window.togglePacketDetails = function(id) {
    const row = document.getElementById(id);
    const icon = document.getElementById(`icon-${id}`);

    if (row.style.display === 'none') {
        row.style.display = '';
        icon.classList.remove('fa-chevron-down');
        icon.classList.add('fa-chevron-up');
    } else {
        row.style.display = 'none';
        icon.classList.remove('fa-chevron-up');
        icon.classList.add('fa-chevron-down');
    }
};
// Stored lines load once someone is signed in (the endpoint needs system:read),
// so a reload doesn't start from an empty log.
window.zmmAuth?.onChange(p => { if (p && !historyLoaded) loadLogHistory(); });
if (window.zmmAuth?.whoami?.() && !historyLoaded) loadLogHistory();
