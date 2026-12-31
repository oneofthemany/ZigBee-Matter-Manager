/**
 * Device Settings tab — layout driven by interview state.
 *
 *   INTERVIEWING — calm progress strip; the system is waiting for the device,
 *                  not the user, so there is no call to action.
 *   STALLED      — "Wake your device" with a live activity dot, one primary
 *                  button ("Retry now"), diagnostics collapsed below.
 *   FAILED       — "needs re-pairing", one primary button, diagnostics below.
 *   INTERVIEWED  — "Ready" banner plus the maintenance row. Most users only
 *                  ever see this.
 *   UNKNOWN      — fallback for missing data.
 *
 * Live updates arrive via the interview_status_update websocket event
 * (websocket.js calls applyInterviewStatusUpdate); device_activity pulses the
 * activity dot.
 */

import { state } from '../state.js';
import { addLogEntry } from '../logging.js';
import { getTimestamp } from '../utils.js';
import { isSleepy } from './form-guard.js';

const log = zmmLog('modal-device-settings');

// Action result panel — updated by Poll / Reconfigure / Re-Interview

/**
 * Show or update the action result panel for a device.
 * Finds the [data-settings-section="action-result"] node inside the
 * [data-settings-ieee] root and writes html into it.
 */
function _setActionResult(ieee, html) {
    const panel = _resultPanel(ieee);
    if (!panel) return;
    const summary = panel.querySelector('[data-op-summary]');
    (summary || panel).innerHTML = html;
}

function _resultPanel(ieee) {
    const root = document.querySelector(`[data-settings-ieee="${cssEscape(ieee)}"]`);
    return root ? root.querySelector('[data-settings-section="action-result"]') : null;
}

// Observed maintenance actions (docs/device-ops.md): a spinner while the
// device's own log lines stream in, then what each step actually answered.

/** A running action's panel: spinner summary over its live log. */
export function opLogHtml(label) {
    return `
        <div data-op-summary>${_actionSpinner(`${label}…`)}</div>
        <div data-op-extra></div>
        <details class="zmm-op-log" open>
            <summary class="text-muted">Live log <span data-op-count></span></summary>
            <ol data-op-lines aria-live="polite"></ol>
        </details>`;
}

function _startOp(ieee, label) {
    const panel = _resultPanel(ieee);
    if (!panel) return;
    panel.innerHTML = opLogHtml(label);
}

/** Called by websocket.js on device_op events. Apply streams to the Overview's panel. */
export function applyDeviceOp(evt) {
    if (!evt || evt.phase !== 'line' || !evt.line) return;
    const panel = evt.action === 'apply_settings'
        ? document.querySelector(`[data-apply-ieee="${cssEscape(evt.ieee)}"]`)
        : _resultPanel(evt.ieee);
    const list = panel && panel.querySelector('[data-op-lines]');
    if (!list) return;
    const { ts, level, message } = evt.line;
    const li = document.createElement('li');
    li.className = level || 'INFO';
    li.innerHTML = `<time>${new Date(ts * 1000).toLocaleTimeString()}</time>${_escape(message)}`;
    const atEnd = list.scrollTop + list.clientHeight >= list.scrollHeight - 8;
    list.appendChild(li);
    if (atEnd) list.scrollTop = list.scrollHeight;
    const count = panel.querySelector('[data-op-count]');
    if (count) count.textContent = `(${list.children.length})`;
}

const _VERDICT = {
    ok:        { cls: 'success',   icon: 'fa-check-circle' },
    partial:   { cls: 'warning',   icon: 'fa-exclamation-triangle' },
    failed:    { cls: 'danger',    icon: 'fa-times-circle' },
    unchecked: { cls: 'secondary', icon: 'fa-question-circle' },
    waiting:   { cls: 'info',      icon: 'fa-hourglass-half' },
};

export function renderOpReport(label, rep) { return _renderReport(label, rep); }

function _renderReport(label, rep) {
    const v = _VERDICT[rep.verdict] || _VERDICT.unchecked;
    const steps = rep.steps || [];
    const total = steps.length;
    const declined = rep.declined || 0;
    const headline = {
        ok:        declined
                       ? `${label}: done — ${declined} declined, but reporting on ${declined === 1 ? 'its' : 'their'} own`
                       : `${label}: all ${total} step${total === 1 ? '' : 's'} confirmed by the device`,
        partial:   `${label}: ${rep.failed} of ${total} not taken by the device`,
        failed:    `${label} did not work`,
        unchecked: `${label} ran, but nothing in it reported an answer`,
        waiting:   `${label}: waiting for the device to wake`,
    }[rep.verdict] || label;
    const advice = (rep.advice || []).map(a => `<li>${_escape(a.text)}</li>`).join('');
    const notable = steps.filter(st => st.outcome && st.outcome !== 'ok');
    return `
        <div class="alert alert-${v.cls} py-2 mb-0 small">
            <div class="d-flex align-items-start gap-2">
                <i class="fas ${v.icon} mt-1"></i>
                <div class="flex-grow-1" style="min-width:0">
                    <strong>${_escape(headline)}</strong>
                    ${rep.error ? `<div>${_escape(rep.error)}</div>` : ''}
                    ${advice ? `<ul class="mb-1 ps-3">${advice}</ul>` : ''}
                    ${notable.length ? `<ul class="zmm-op-checks">${notable.map(opStepRow).join('')}</ul>` : ''}
                    ${total ? `<details class="mt-1"><summary class="text-muted">All steps (${total}) · ${rep.seconds}s</summary>
                        <ul class="zmm-op-checks">${steps.map(opStepRow).join('')}</ul></details>` : ''}
                </div>
            </div>
        </div>`;
}

/** One step of an observed action, as a list row (shared with the join card). */
export function opStepRow(st) {
    const outcome = st.outcome || (st.ok ? 'ok' : 'failed');
    const icon = { ok: 'fa-check', declined: 'fa-info-circle', failed: 'fa-times' }[outcome];
    const why = outcome === 'ok' ? ''
        : outcome === 'declined'
            ? ` — declined (${_escape(st.reason || '')}), but it reports this on its own (${_escape(st.reports_anyway)})`
            : ` — ${_escape(st.reason || 'no answer')}`;
    return `<li><span class="${outcome}"><i class="fas ${icon}"></i></span><span>${_escape(st.what)}${why}</span></li>`;
}

function _actionSpinner(label) {
    return `
        <div class="d-flex align-items-center gap-2 text-muted small py-1">
            <div class="spinner-border spinner-border-sm" role="status"></div>
            ${_escape(label)}
        </div>
    `;
}

function _actionSuccess(label, detail) {
    return `
        <div class="alert alert-success py-2 mb-0 small d-flex align-items-start gap-2">
            <i class="fas fa-check-circle mt-1"></i>
            <div>
                <strong>${_escape(label)}</strong>
                ${detail ? `<div class="text-muted">${detail}</div>` : ''}
            </div>
        </div>
    `;
}

function _actionError(label, error) {
    return `
        <div class="alert alert-danger py-2 mb-0 small d-flex align-items-start gap-2">
            <i class="fas fa-times-circle mt-1"></i>
            <div>
                <strong>${_escape(label)} failed</strong>
                <div class="text-muted">${_escape(error || 'Unknown error')}</div>
            </div>
        </div>
    `;
}

// Sequence counter per ieee — incremented on each Poll click.
// applyPollResult only renders if the sequence matches, discarding
// responses from previous polls that arrive late.
const _pollSeq = new Map();

// Poll result — called from websocket.js on poll_result events

/**
 * Called by websocket.js when a poll_result event arrives.
 * Updates the action-result panel of the currently open Settings tab (if any).
 */
export function applyPollResult(payload) {
    if (!payload || !payload.ieee) return;
    const { ieee, success, message, attributes, seq } = payload;

    // Discard if a newer poll has already been fired for this device
    if (seq !== undefined && _pollSeq.get(ieee) !== seq) return;

    const root = document.querySelector(`[data-settings-ieee="${cssEscape(ieee)}"]`);
    if (!root) return;

    if (success) {
        let detail = '';
        // Use only the fresh attributes from the backend — never fall back to
        // the cache, which may still hold pre-poll values at this point.
        if (attributes && Object.keys(attributes).length > 0) {
            const SKIP = new Set(['last_seen', 'last_seen_ts', 'lqi', 'rssi', 'ieee', 'node_id']);
            const entries = Object.entries(attributes)
                .filter(([k]) => !SKIP.has(k) && !k.startsWith('_'))
                .sort(([a], [b]) => a.localeCompare(b));

            if (entries.length > 0) {
                const ts = new Date().toLocaleTimeString();
                const rows = entries.map(([k, v]) => `
                    <tr>
                        <th class="small text-muted text-nowrap" style="width:40%">${_humaniseKey(k)}</th>
                        <td class="small font-monospace">${_escape(JSON.stringify(v))}</td>
                    </tr>
                `).join('');
                detail = `
                    <details class="mt-2" open>
                        <summary class="small text-muted">Polled values <span class="fw-normal text-muted" style="font-size:0.75em">(as of ${ts})</span></summary>
                        <table class="table table-sm table-borderless mb-0 mt-1">
                            <tbody>${rows}</tbody>
                        </table>
                    </details>
                `;
            }
        }

        const extra = _resultPanel(ieee)?.querySelector('[data-op-extra]');
        if (extra) extra.innerHTML = detail;
        else _setActionResult(ieee, _actionSuccess('Poll complete', message) + detail);
    } else if (!_resultPanel(ieee)?.querySelector('[data-op-extra]')) {
        _setActionResult(ieee, _actionError('Poll', message));
    }
}

// Initial render — gives the modal something to show while we fetch real data

export function renderSettingsTab(device) {
    if (!device) return '';
    const isZigbee = !device.protocol || device.protocol === 'zigbee';
    if (!isZigbee) {
        return `
            <div class="alert alert-info">
                Settings actions are only available for Zigbee devices.
            </div>
        `;
    }
    return `
        <div data-settings-ieee="${device.ieee}">
            <div data-settings-section="action-result"></div>
            <div data-settings-section="main">
                <div class="text-center text-muted py-4">
                    <div class="spinner-border spinner-border-sm me-2" role="status"></div>
                    Loading interview status...
                </div>
            </div>
        </div>
    `;
}

// Tab activation — fetch initial status

export async function initSettingsTab(ieee) {
    if (!ieee) return;
    try {
        const res = await fetch(`/api/device/${encodeURIComponent(ieee)}/interview_status`);
        const data = await res.json();
        if (data.success && data.status) {
            applyInterviewStatusUpdate(data.status);
        } else {
            applyInterviewStatusUpdate({
                ieee,
                state: 'unknown',
                advice: data.error || 'Could not load interview status.',
                facts: {},
                missing: {},
                can_retry: false,
                can_repair: false,
            });
        }
    } catch (e) {
        log.error('initSettingsTab failed', e);
    }
}

// Live update entry point — called from websocket.js

// Most-recent snapshot per ieee, used by the live activity pulse so we
// know the current state when a device_activity event arrives.
const _lastSnapshot = new Map();

export function applyInterviewStatusUpdate(snap) {
    if (!snap || !snap.ieee) return;
    _lastSnapshot.set(snap.ieee, snap);

    const root = document.querySelector(`[data-settings-ieee="${cssEscape(snap.ieee)}"]`);
    if (!root) return;

    const main = root.querySelector('[data-settings-section="main"]');
    if (!main) return;

    main.innerHTML = _renderForState(snap);
    _bindActions(main, snap);
}

/**
 * Live activity pulse — called by websocket.js on device_activity events.
 * Only meaningful while the device is in a non-interviewed state, where
 * we're showing the activity dot in the wizard view.
 */
export function pulseDeviceActivity(ieee) {
    if (!ieee) return;
    const root = document.querySelector(`[data-settings-ieee="${cssEscape(ieee)}"]`);
    if (!root) return;
    const dot = root.querySelector('[data-activity-dot]');
    if (!dot) return;

    dot.classList.remove('text-muted');
    dot.classList.add('text-success');
    dot.querySelector('.activity-label').textContent = 'Device active just now';

    clearTimeout(dot._fadeTimer);
    dot._fadeTimer = setTimeout(() => {
        dot.classList.remove('text-success');
        dot.classList.add('text-muted');
        dot.querySelector('.activity-label').textContent = 'Waiting for device...';
    }, 4000);
}

// State-driven layouts

function _renderForState(snap) {
    switch (snap.state) {
        case 'interviewed':  return _layoutInterviewed(snap);
        case 'stalled':      return _layoutStalled(snap);
        case 'failed':       return _layoutFailed(snap);
        case 'interviewing': return _layoutInterviewing(snap);
        case 'unknown':
        default:             return _layoutUnknown(snap);
    }
}

// Layout: INTERVIEWED

function _layoutInterviewed(snap) {
    return `
        <div class="alert alert-success py-2 mb-3 d-flex align-items-center">
            <i class="fas fa-check-circle me-2 fs-5"></i>
            <div>
                <strong>Ready</strong>
                <div class="small">${_escape(snap.advice)}</div>
            </div>
        </div>
        ${setupLeftHtml(snap.setup_left)}

        <h6 class="text-primary border-bottom pb-1 mb-2">Maintenance</h6>
        ${_buttonRow(snap)}

        ${_collapsibleDetails(snap)}
    `;
}

/** Set-up a sleeping device has not answered: retrying by itself, or given up. */
export function setupLeftHtml(left) {
    if (!left) return '';
    const missing = (left.missing || []).map(m => `<li>${_escape(m)}</li>`).join('');
    const text = left.retrying
        ? `The device fell asleep during set-up. ZMM finishes it by itself when the device next wakes (${left.tries} of ${left.max_tries} retries used).`
        : `ZMM retried ${left.tries} times and the device did not answer everything. Wake it (press its button), then press Reconfigure while it is awake.`;
    return `
        <div class="alert alert-${left.retrying ? 'info' : 'warning'} py-2 mb-3 d-flex align-items-start" role="status">
            <i class="fas ${left.retrying ? 'fa-hourglass-half' : 'fa-exclamation-triangle'} me-2 mt-1"></i>
            <div style="min-width:0; overflow-wrap:anywhere">
                <strong>Set-up unfinished</strong>
                <div class="small">${text}</div>
                ${missing ? `<div class="small mt-1">Not answered yet:</div><ul class="small mb-0 ps-3">${missing}</ul>` : ''}
            </div>
        </div>`;
}

// Layout: STALLED — the important one

function _layoutStalled(snap) {
    const wakeInstruction = _wakeInstructionFor(snap);
    return `
        <div class="card border-warning mb-3">
            <div class="card-header bg-warning bg-opacity-25 d-flex align-items-center">
                <i class="fas fa-exclamation-triangle text-warning me-2 fs-5"></i>
                <strong>This device needs your help</strong>
            </div>
            <div class="card-body">
                <p class="mb-3">${_escape(snap.advice)}</p>

                <div class="bg-light p-3 rounded mb-3">
                    <div class="fw-bold mb-2">
                        <i class="fas fa-hand-pointer me-1"></i> Step 1: Wake the device
                    </div>
                    <div class="small mb-3">${wakeInstruction}</div>

                    <div data-activity-dot class="text-muted small d-flex align-items-center mb-3">
                        <i class="fas fa-circle me-2" style="font-size: 0.6rem;"></i>
                        <span class="activity-label">Waiting for device...</span>
                    </div>

                    <div class="fw-bold mb-2">
                        <i class="fas fa-redo me-1"></i> Step 2: Retry the interview
                    </div>
                    <div class="small text-muted mb-2">
                        Click below WHILE the device is awake (within a few seconds
                        of pressing its button or waking it).
                    </div>
                    <button type="button" class="btn btn-primary btn-lg w-100"
                            data-action="retry-interview">
                        <i class="fas fa-fingerprint me-1"></i> Retry Interview Now
                    </button>
                </div>

                <details class="small">
                    <summary class="text-muted">If retrying repeatedly doesn't work...</summary>
                    <div class="mt-2">
                        Some devices won't recover from a stalled interview without
                        being re-paired. After 3-5 failed retries with the device
                        clearly awake, the best path is to delete it and pair it
                        fresh:
                        <button type="button" class="btn btn-sm btn-outline-danger mt-2 d-block"
                                data-action="delete-repair">
                            <i class="fas fa-trash-restore me-1"></i> Delete &amp; Pair Again
                        </button>
                    </div>
                </details>
            </div>
        </div>

        ${_collapsibleDetails(snap)}
    `;
}

// Layout: FAILED

function _layoutFailed(snap) {
    return `
        <div class="card border-danger mb-3">
            <div class="card-header bg-danger bg-opacity-25 d-flex align-items-center">
                <i class="fas fa-times-circle text-danger me-2 fs-5"></i>
                <strong>Interview failed — this device needs re-pairing</strong>
            </div>
            <div class="card-body">
                <p class="mb-3">${_escape(snap.advice)}</p>

                <div class="bg-light p-3 rounded mb-3">
                    <div class="fw-bold mb-2">What to do next</div>
                    <ol class="small mb-3">
                        <li>Click "Delete &amp; Pair Again" below</li>
                        <li>Put the device into pairing mode (reset / button-press as per its manual)</li>
                        <li>Open Permit Join from the main menu</li>
                        <li>Wait for the device to appear</li>
                    </ol>
                    <button type="button" class="btn btn-danger btn-lg w-100"
                            data-action="delete-repair">
                        <i class="fas fa-trash-restore me-1"></i> Delete &amp; Pair Again
                    </button>
                </div>

                <details class="small">
                    <summary class="text-muted">Try one more time before deleting</summary>
                    <div class="mt-2">
                        If you'd like to attempt one more interview with the
                        device awake, you can:
                        <button type="button" class="btn btn-sm btn-outline-primary mt-2 d-block"
                                data-action="retry-interview">
                            <i class="fas fa-fingerprint me-1"></i> Retry Interview
                        </button>
                    </div>
                </details>
            </div>
        </div>

        ${_collapsibleDetails(snap)}
    `;
}

// Layout: INTERVIEWING

function _layoutInterviewing(snap) {
    const stepLine = snap.current_step
        ? `<div class="small text-muted">${_humaniseStep(snap.current_step)}...</div>`
        : '';
    const elapsed = snap.elapsed_s != null
        ? `<span class="badge bg-secondary ms-2">${_formatDuration(snap.elapsed_s)}</span>`
        : '';

    return `
        <div class="card border-info mb-3">
            <div class="card-body">
                <div class="d-flex align-items-center mb-2">
                    <div class="spinner-border spinner-border-sm text-info me-2" role="status"></div>
                    <strong>Interviewing</strong>
                    ${elapsed}
                </div>
                <p class="small mb-2">${_escape(snap.advice)}</p>
                ${stepLine}
            </div>
        </div>

        <div class="alert alert-light border small mb-3">
            <i class="fas fa-info-circle me-1"></i>
            The system is waiting for the device. No action needed yet.
            If this state persists, the page will switch to a guided
            recovery view automatically.
        </div>

        ${_collapsibleDetails(snap)}
    `;
}

// Layout: UNKNOWN

function _layoutUnknown(snap) {
    return `
        <div class="alert alert-secondary py-2 mb-3">
            ${_escape(snap.advice || 'Status unknown.')}
        </div>
        ${_collapsibleDetails(snap)}
    `;
}

// Common bits

function _buttonRow(snap) {
    const ieee = snap.ieee;
    const retryDisabled = snap.can_retry ? '' : 'disabled';
    const repairDisabled = snap.can_repair ? '' : 'disabled';
    return `
        <div class="btn-group btn-group-sm flex-wrap mb-3" role="group">
            <button type="button" class="btn btn-outline-secondary"
                    onclick="window._settingsPoll('${ieee}')">
                <i class="fas fa-sync"></i> Poll
            </button>
            <button type="button" class="btn btn-outline-info"
                    onclick="window._settingsReconfigure('${ieee}', undefined)"
                    title="Standard Bindings &amp; Reporting">
                <i class="fas fa-wrench"></i> Reconfigure
            </button>
            <button type="button" class="btn btn-outline-warning"
                    onclick="window._settingsReconfigure('${ieee}', true)">
                <i class="fas fa-bolt"></i> Aggressive LQI
            </button>
            <button type="button" class="btn btn-outline-secondary"
                    onclick="window._settingsReconfigure('${ieee}', false)">
                <i class="fas fa-undo"></i> Restore Baseline
            </button>
            <button type="button" class="btn btn-outline-primary"
                    data-action="retry-interview" ${retryDisabled}>
                <i class="fas fa-fingerprint"></i> Re-Interview
            </button>
            <button type="button" class="btn btn-outline-primary"
                    onclick="window._settingsProbe('${ieee}')"
                    title="Read-only: walk every endpoint, cluster and attribute, then listen for reports">
                <i class="fas fa-microscope"></i> Full Probe
            </button>
            <button type="button" class="btn btn-outline-danger"
                    data-action="delete-repair" ${repairDisabled}>
                <i class="fas fa-trash-restore"></i> Delete &amp; Re-pair
            </button>
        </div>
    `;
}

function _collapsibleDetails(snap) {
    return `
        <details class="mt-3">
            <summary class="text-muted small">Show technical details</summary>
            <div class="mt-2">
                ${_renderProgressIfAny(snap)}
                <h6 class="text-primary border-bottom pb-1 mb-2 mt-3">What we know</h6>
                ${_renderFacts(snap.facts || {})}
                <h6 class="text-primary border-bottom pb-1 mb-2 mt-3">What's missing</h6>
                ${_renderMissing(snap.missing || {})}
            </div>
        </details>
    `;
}

function _renderProgressIfAny(snap) {
    if (!snap.current_step) return '';
    return `
        <h6 class="text-primary border-bottom pb-1 mb-2 mt-3">Current step</h6>
        <div class="d-flex align-items-center small">
            <div class="spinner-border spinner-border-sm me-2" role="status"></div>
            ${_humaniseStep(snap.current_step)}
        </div>
    `;
}

function _renderFacts(facts) {
    const keys = Object.keys(facts);
    if (keys.length === 0) {
        return `
            <div class="text-muted small">
                Nothing known yet. Once the device replies to the Node Descriptor
                request, this will populate.
            </div>
        `;
    }
    const rows = keys.map(k => {
        const f = facts[k];
        const raw = f && f.raw != null ? f.raw : '';
        const name = f && f.name != null ? f.name : '';
        const showRaw = raw !== '' && String(raw) !== String(name);
        return `
            <tr>
                <th class="small text-muted" style="width: 40%;">${_humaniseKey(k)}</th>
                <td class="small">${_escape(name)}</td>
                <td class="small text-muted font-monospace">${showRaw ? _escape(String(raw)) : ''}</td>
            </tr>
        `;
    }).join('');
    return `
        <table class="table table-sm table-borderless mb-0">
            <tbody>${rows}</tbody>
        </table>
    `;
}

function _renderMissing(missing) {
    const keys = Object.keys(missing);
    if (keys.length === 0) {
        return `
            <div class="alert alert-success py-2 mb-0 small">
                <i class="fas fa-check"></i>
                Nothing missing — everything zigpy needs has been discovered.
            </div>
        `;
    }
    const items = keys.map(k => {
        const v = missing[k];
        if (k === 'incomplete_endpoints' && Array.isArray(v)) {
            const eps = v.map(ep => `
                <li>
                    EP${ep.endpoint_id}: ${ep.in_clusters} in / ${ep.out_clusters} out
                    (status: <code>${_escape(ep.status)}</code>)
                    — ${_escape(ep.issue || '')}
                </li>
            `).join('');
            return `
                <div class="mb-2 small">
                    <strong>Incomplete endpoints</strong>
                    <ul class="mb-0">${eps}</ul>
                </div>
            `;
        }
        return `
            <div class="mb-2 small">
                <strong>${_humaniseKey(k)}</strong>
                <div class="text-muted">${_escape(String(v))}</div>
            </div>
        `;
    }).join('');
    return `<div class="alert alert-warning py-2 mb-0">${items}</div>`;
}

// Action binding

function _bindActions(root, snap) {
    root.querySelectorAll('[data-action="retry-interview"]').forEach(btn => {
        btn.addEventListener('click', () => startRetryInterview(snap.ieee));
    });
    root.querySelectorAll('[data-action="delete-repair"]').forEach(btn => {
        btn.addEventListener('click', () => deleteAndRepair(snap.ieee));
    });
}

// Window-scoped handlers for poll / reconfigure — called from onclick attrs

window._settingsPoll = async function(ieee) {
    // Increment sequence so any in-flight response from a previous poll is ignored
    const seq = (_pollSeq.get(ieee) ?? 0) + 1;
    _pollSeq.set(ieee, seq);
    await _runOp(ieee, 'Poll', '/api/device/poll', { ieee, seq });
};

window._settingsReconfigure = async function(ieee, aggressive) {
    const labels = { undefined: 'Reconfigure', true: 'Aggressive LQI', false: 'Restore Baseline' };
    const label = labels[String(aggressive)] ?? 'Reconfigure';
    const body = { ieee };
    if (aggressive !== undefined) body.aggressive = aggressive;
    // A sleeping device answers nothing: ask for it to be woken first.
    const device = (state.devices || []).find(d => d.ieee === ieee);
    if (isSleepy(device) && window.zbmConfirm && !await window.zbmConfirm({
        title: 'Wake the device first',
        message: 'It is battery powered and asleep most of the time, so it may not answer.',
        detail: 'Press its button once (or trigger it), then start straight away.\n'
            + 'If it still sleeps through it, this runs by itself the next time it wakes.',
        confirmText: `It's awake, ${label.toLowerCase()}`,
    })) return;
    await _runOp(ieee, label, '/api/device/reconfigure', body);
};

async function _runOp(ieee, label, url, body) {
    _startOp(ieee, label);
    addLogEntry({ timestamp: getTimestamp(), level: 'INFO', message: `${label} sent.` });
    try {
        const res = await fetch(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        const data = await res.json();
        _setActionResult(ieee, data.verdict ? _renderReport(label, data) : _actionError(label, data.error));
    } catch (e) {
        _setActionResult(ieee, _actionError(label, e.message));
    }
}

// Full probe — read-only walk of every EP/cluster/attribute + listen window

window._settingsProbe = async function(ieee) {
    if (!await window.zbmConfirm({
        title: 'Full device probe',
        message: 'Walks every endpoint, cluster and attribute and logs the raw frames. Read-only.',
        detail:
            '• Takes a minute or two, then listens 60s for reports\n' +
            '• During the listen window, switch outlets / change the load\n' +
            '• Results stream to the log and are saved to data/probes/',
        confirmText: 'Start probe'
    })) return;
    try {
        const res = await fetch('/api/device/probe', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ieee, listen_s: 60 }),
        });
        const data = await res.json();
        addLogEntry({
            timestamp: getTimestamp(),
            level: data.success ? 'INFO' : 'WARNING',
            message: data.success ? data.message : `Probe: ${data.error}`,
        });
    } catch (e) {
        log.error('probe failed', e);
        window.toast.error('Probe failed: ' + e.message);
    }
};

// Re-Interview flow — confirmation + invocation

export async function startRetryInterview(ieee) {
    if (!await window.zbmConfirm({
        title: 'Re-interview device',
        message: 'Wake the device NOW and keep it awake for the next 60 seconds.',
        detail:
            '• Battery sensors: press the device button or open the cover\n' +
            '• TRVs: press a button or rotate the dial\n' +
            '• Relays/switches: usually already awake — just continue',
        confirmText: 'Device is awake'
    })) return;

    try {
        const res = await fetch('/api/device/retry_interview', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ieee, confirm_awake: true }),
        });
        const data = await res.json();
        addLogEntry({
            timestamp: getTimestamp(),
            level: data.success ? 'INFO' : 'WARNING',
            message: data.success
                ? `Re-Interview complete: ${data.steps_succeeded} succeeded, ${data.steps_failed} failed, `
                  + `${data.report?.diff?.length ?? 0} endpoint/cluster mismatch(es) — details in log`
                : `Re-Interview: ${data.error || 'one or more steps failed'}`,
        });
    } catch (e) {
        log.error('retry_interview failed', e);
        window.toast.error('Re-Interview failed: ' + e.message);
    }
}

// Delete-and-repair flow

export async function deleteAndRepair(ieee) {
    const ok = await window.zbmConfirm({
        title: 'Delete & re-pair device',
        message: 'This will permanently delete the device.',
        detail: 'After it is removed, you will need to put it back into pairing mode and re-pair it.',
        confirmText: 'Delete',
        variant: 'danger'
    });
    if (!ok) return;
    try {
        const res = await fetch('/api/device/remove', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ieee, force: false, ban: false }),
        });
        const data = await res.json();
        if (data.success) {
            addLogEntry({
                timestamp: getTimestamp(),
                level: 'INFO',
                message: 'Device removed. Open Permit Join when ready to re-pair.',
            });
            const closer = document.querySelector('#deviceModal [data-bs-dismiss="modal"]');
            if (closer) closer.click();
        } else {
            window.toast.error(`Error: ${data.error || 'unknown'}`);
        }
    } catch (e) {
        window.toast.error('Delete failed: ' + e.message);
    }
}


function _wakeInstructionFor(snap) {
    // Use the manufacturer name (if known) to give a more specific hint.
    // Falls back to a generic instruction.
    const mfr = snap.facts?.manufacturer_name?.name
        || snap.facts?.manufacturer_code?.name
        || '';
    const m = mfr.toLowerCase();

    if (m.includes('lumi') || m.includes('aqara') || m.includes('xiaomi')) {
        return `Press and hold the device's <strong>reset button</strong> for 5 seconds, ` +
               `or open and close the sensor (door/window/contact sensors). ` +
               `For Aqara TRVs, press the dial button.`;
    }
    if (m.includes('ikea')) {
        return `Press the device button briefly. For TRADFRI bulbs, toggle ` +
               `the wall switch. For remotes, press any button.`;
    }
    if (m.includes('hive')) {
        return `Press and hold the centre button on the SLT thermostat ` +
               `until the display lights up.`;
    }
    if (snap.is_battery === true) {
        return `Press the device's main button briefly to wake it. ` +
               `Battery devices sleep between transmissions.`;
    }
    if (snap.is_battery === false) {
        return `This appears to be a mains-powered device. ` +
               `Check it has power and is within range of the coordinator.`;
    }
    return `Press the device's main button to wake it. ` +
           `For battery devices this is usually a small button on the back or side.`;
}

function _humaniseKey(k) {
    return k.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
}

function _humaniseStep(step) {
    if (!step) return '';
    if (step === 'node_descriptor') return 'Requesting Node Descriptor';
    if (step === 'active_endpoints') return 'Requesting Active Endpoints';
    const m = step.match(/^simple_descriptor_ep_(\d+)$/);
    if (m) return `Requesting Simple Descriptor for EP${m[1]}`;
    return step;
}

function _formatDuration(seconds) {
    if (seconds == null) return '';
    if (seconds < 60) return `${seconds}s`;
    if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
    return `${Math.floor(seconds / 3600)}h ${Math.floor((seconds % 3600) / 60)}m`;
}

function _escape(s) {
    return String(s ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function cssEscape(s) {
    if (window.CSS && window.CSS.escape) return window.CSS.escape(s);
    return String(s).replace(/"/g, '\\"');
}