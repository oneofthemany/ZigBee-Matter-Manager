/**
 * WebSocket Connection Manager
 * Handles WebSocket connection and message routing
 */

import { state } from './state.js';
import { cacheDevices, fetchAllDevices, handleDeviceUpdate, removeDeviceRow, renderDeviceTable } from './devices.js';
import { addLogEntry, updateDebugStatus, handleLivePacket, checkDebugStatus } from './logging.js';
import { handlePacketFlow } from './packet-flow.js';
import { updatePairingUI, checkPairingStatus } from './actions.js';
import { handleMQTTMessage } from './mqtt-explorer.js';
import { handleOTAProgress } from './modal/ota.js';
import { hideTestRecoveryBanner } from './recovery-banner.js';
import { applyInterviewStatusUpdate } from './device-modal.js';
import { handleSignalUpdate } from './modal/signals.js';
import { applyPollResult, applyDeviceOp } from './modal/device-settings.js';
import { updateInterviewBadge } from './interview-status-badge.js';
import { onDeviceJoined, onInterviewStatusUpdate, onJoinProgress, onJoinOp } from './join-progress.js';

import { dropSocket, socketLiveness, watchLiveness } from './ws-liveness.js';

const log = zmmLog('websocket');

/**
 * Paint the navbar Zigbee connection indicator.
 *
 * Below 576px the text label is hidden and only the coloured dot remains, so
 * the title/aria-label have to be updated alongside it — otherwise the phone
 * layout shows an unexplained dot with no way to find out what it means.
 */
function setConnectionStatus(connected) {
    const el = document.getElementById('connection-status');
    if (!el) return;
    const label = connected ? 'Connected' : 'Disconnected';
    el.innerHTML = `<i class="fas fa-circle text-${connected ? 'success' : 'danger'}"></i>`
        + `<span class="d-none d-sm-inline"> ${label}</span>`;
    el.title = `Zigbee: ${label}`;
    el.setAttribute('aria-label', `Zigbee: ${label}`);
}

// Feeds the server computes only while asked (routes/websocket_routes.py
// WATCHABLE). Held here so a reconnect re-asks for what the page still shows.
const _watching = new Set();

function _sendWatch(topic, on) {
    if (state.socket && state.socket.readyState === WebSocket.OPEN) {
        state.socket.send(JSON.stringify({ type: 'watch', topic, on }));
    }
}

/** Ask for, or withdraw from, a costly feed such as `zone_spectrum`. */
export function wsWatch(topic, on) {
    if (on === _watching.has(topic)) return;
    if (on) _watching.add(topic); else _watching.delete(topic);
    _sendWatch(topic, on);
}

// Only while signed in, or mid first-run setup, where the wizard runs
// anonymously but needs the WS for live coordinator-scan progress (the server
// allows LAN clients while no admin user exists yet).
const _mayConnect = () => !!((window.zmmAuth && window.zmmAuth.whoami()) || window._setupWizardActive);

const _liveness = socketLiveness(
    () => {
        if (state.socket?.readyState === WebSocket.OPEN) state.socket.send('{"type":"ping"}');
    },
    () => {
        if (!_mayConnect()) return;
        log.warn('No answer from the hub: reconnecting');
        dropSocket(state.socket);
        state.socket = null;
        setConnectionStatus(false);
        initWS();
    });
let _livenessWatched = false;

/**
 * Initialize WebSocket connection
 */
export function initWS() {
    if (!_livenessWatched) {
        _livenessWatched = true;
        watchLiveness(_liveness);
    }
    _liveness.connecting();
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    state.socket = new WebSocket(`${protocol}//${window.location.host}/ws`);

    state.socket.onopen = () => {
        _liveness.heard();
        setConnectionStatus(true);
        for (const t of _watching) _sendWatch(t, true);

        // Skip the refresh fetches while anonymous (first-run setup wizard —
        // the WS itself is allowed, but /api/devices etc. would just 401).
        const authed = !window.zmmAuth || window.zmmAuth.whoami();
        if (!state.isRestarting && authed) {
            fetchAllDevices();
            checkDebugStatus();
            checkHAStatus();  // Check HA status on connect
            // Re-check pairing status on reconnect
            if(typeof checkPairingStatus === 'function') checkPairingStatus();
        }
    };

    state.socket.onclose = () => {
        setConnectionStatus(false);
        updateHAStatus("unknown");
        state.socket = null;  // ← clear so the auth-gated reconnect can fire

        // The page being shown again may have reconnected in the meantime.
        if (_mayConnect()) setTimeout(() => { if (!state.socket) initWS(); }, 3000);
    };

    state.socket.onmessage = (event) => {
        _liveness.heard();
        try {
            const msg = JSON.parse(event.data);
            if (msg.type === 'pong') return;

            if (state.isRestarting && msg.type === "log") {
                window.location.reload();
                return;
            }

            if (msg.type === 'zone_update' || msg.type === 'zone_state' || msg.type === 'zone_calibration') {
                // Dispatch a custom event that zones.js can listen to
                const customEvent = new CustomEvent('zone-update', { detail: msg });
                window.dispatchEvent(customEvent);
                return;
            }

        // Application alerts (backend-raised errors/warnings) — handled
            // by app-alerts.js; also surfaced immediately as a toast.
            if (msg.type === 'app_alert') {
                window.dispatchEvent(new CustomEvent('zmm-app-alert', { detail: msg.payload }));
                if (window.toast && msg.payload) {
                    const sev = msg.payload.severity === 'warning' ? 'warning' : 'error';
                    window.toast[sev](`${msg.payload.title}: ${msg.payload.message}`);
                }
                return;
            }

            // The zone spectrum arrives ~15x a second while this page watches
            // it (media.js _specWatch). It goes straight out as its own event and returns here:
            // routing a display feed through the main switch below would run
            // the whole dispatch — and anything else listening on it — at
            // frame rate for a decoration.
            if (msg.type === 'zone_spectrum') {
                window.dispatchEvent(
                    new CustomEvent('zmm-zone-spectrum', { detail: msg.payload }));
                return;
            }

            // Forward upgrade events to any listening modules
            if (msg.type === 'upgrade_available' || msg.type === 'upgrade_status') {
                window.dispatchEvent(new CustomEvent('zmm-ws-message', { detail: msg }));
                // Also surface the "available" notification as a toast
                if (msg.type === 'upgrade_available' && window.showToast) {
                    const cv = msg.payload?.current_version || '?';
                    const lv = msg.payload?.latest_version || '?';
                    window.showToast('info',
                        `Update available: v${cv} → v${lv}. Open Settings → Upgrade to install.`
                    );
                }
                return;  // don't pass to other handlers
            }

            switch (msg.type) {
                case "log":
                    addLogEntry(msg.payload || msg.data);
                    break;

                case "device_updated":
                    // core.py sends { type: 'device_updated', payload: { ieee: '...', data: {...} } }
                    handleDeviceUpdate(msg.payload);
                    break;

                case 'ota_progress':
                    handleOTAProgress(msg.data);
                    break;

                case 'presence_user_updated':
                    if (window.handlePresenceUpdate) window.handlePresenceUpdate(msg.payload);
                    break;

                // A worker set by a rule, the app or another browser. The
                // workers page doubles as the control panel for them, so a
                // stale switch position there would be worse than none.
                case 'worker_updated':
                    window.dispatchEvent(new CustomEvent('zmm-worker-updated',
                                                         { detail: msg.payload }));
                    break;

                case 'alarm_state':
                    window.dispatchEvent(new CustomEvent('zmm-alarm-state', { detail: msg.payload }));
                    break;

                // Sent only to the rule's owner; see notifications.js.
                case 'notification_rule_fired':
                    if (window.zbmHandleRuleFired) window.zbmHandleRuleFired(msg.payload);
                    break;

                // Messages are pushed rather than waited for: the recipient
                // sees them the moment they arrive, read receipts flow back.
                case 'message_created':
                case 'messages_read':
                    if (window.zmmHandleMessageEvent) {
                        window.zmmHandleMessageEvent(msg.type, msg.payload);
                    }
                    break;

                case "device_list":
                    state.devices = msg.data;
                    // Same reason as in fetchAllDevices: the cache is what
                    // Frames and the modal read, and it must not depend on
                    // which rows the table's filter lets through.
                    cacheDevices(msg.data);
                    renderDeviceTable();
                    if (window.updateMesh) window.updateMesh();
                    try { dismissKnownDevices(state.devices); } catch(e) {}
                    break;

                // Rows (Blueair, HomeKit) whose first refresh landed after the list loaded.
                case "devices_changed":
                    fetchAllDevices().catch(() => {});
                    break;

                case "device_joined":
                case "device_initialized":
                    fetchAllDevices().then(() => {
                        if (state.currentDeviceIeee) {
                            const dev = state.devices.find(d => d.ieee === state.currentDeviceIeee);
                            if (dev) {
                                try { refreshModalAfterInterview(dev); } catch(e) {}
                            }
                        }
                    });
                    if (msg.type === 'device_joined') {
                        try { onDeviceJoined(msg.payload || msg.data || {}); } catch(e) {}
                    }
                    break;

                case "interview_status_update": {
                    const snap = msg.payload || msg.data;
                    handleInterviewStatusUpdate(snap);
                    try { onInterviewStatusUpdate(snap); } catch(e) {}
                    // Settings tab updates itself via applyInterviewStatusUpdate (already wired).
                    // When interview completes, refresh the heavier tabs once.
                    if (snap?.state === 'interviewed' && state.currentDeviceIeee === snap.ieee) {
                        fetchAllDevices().then(() => {
                            const dev = state.devices.find(d => d.ieee === state.currentDeviceIeee);
                            if (dev) { try { refreshModalAfterInterview(dev); } catch(e) {} }
                        });
                    }
                    break;
                }

                case "join_progress":
                    try { onJoinProgress(msg.payload || msg.data); } catch(e) {}
                    break;

                case "signal_inspector_update":
                    try { handleSignalUpdate(msg.payload || msg.data); } catch(e) {}
                    break;

                case "device_op":
                    try { applyDeviceOp(msg.payload || msg.data); } catch(e) {}
                    try { onJoinOp(msg.payload || msg.data); } catch(e) {}
                    break;

                case "poll_result":
                    try {
                        applyPollResult(msg.payload || msg.data);
                    } catch (e) {
                        log.debug('applyPollResult failed', e);
                    }
                    break;

                case "device_offline": {
                    const offlineData = msg.payload || msg.data || {};
                    const offlineName = offlineData.name || offlineData.ieee || "Unknown device";
                    if (window.showToast) {
                        window.showToast('warning', `Device offline: ${offlineName}`, { duration: 8000 });
                    }
                    // Refresh device list so availability indicator updates
                    fetchAllDevices().catch(() => {});
                    break;
                }

                case "device_left":
                    // Handle both payload structures just in case
                    const leftIeee = msg.ieee || (msg.data ? msg.data.ieee : null) || (msg.payload ? msg.payload.ieee : null);
                    if(leftIeee) removeDeviceRow(leftIeee);
                    break;

                case "pairing_status":
                    // Handle updated payload structure { enabled: bool, remaining: int }
                    if (msg.payload.enabled) {
                        updatePairingUI(msg.payload.remaining);
                    } else {
                        // If disabled, force a check/reset.
                         if(typeof checkPairingStatus === 'function') checkPairingStatus();
                    }
                    break;

                 // handle system alerts
                case 'system_alert':
                    _showSystemToast(msg.payload);
                    break;
                case 'system_alert_clear':
                    _showSystemToast(msg.payload, true);
                    break;

                // handle debug status
                case "debug_status":
                    updateDebugStatus(msg.payload);
                    break;

                //handle debug packet
                case "debug_packet":
                case "packet":
                    handleLivePacket(msg.data || msg.payload);
                    break;

                // Live packet flow (rates, top talkers, anomalies, sparkline)
                case "packet_flow":
                    handlePacketFlow(msg.payload || msg.data);
                    break;

                case "matter_status":
                    // Bridge connected/disconnected — re-check so the navbar
                    // badge and pair button update without a page refresh
                    window.checkMatterStatus?.();
                    break;

                case "matter_button_event":
                    const mPayload = msg.payload || msg.data || {};
                    const eventLog = document.getElementById('matterEventLog');
                    const actionBadge = document.getElementById('matterLastAction');
                    const actionTime = document.getElementById('matterLastActionTime');
                    const actionEp = document.getElementById('matterLastEp');
                    if (eventLog) {
                        const time = new Date().toLocaleTimeString();
                        const line = `<div>[${time}] ${mPayload.action} (EP${mPayload.endpoint_id})</div>`;
                        if (eventLog.querySelector('.text-muted')) eventLog.innerHTML = '';
                        eventLog.insertAdjacentHTML('afterbegin', line);
                        while (eventLog.children.length > 50) eventLog.lastChild.remove();
                    }
                    if (actionBadge) actionBadge.textContent = mPayload.action;
                    if (actionTime) actionTime.textContent = new Date().toLocaleTimeString();
                    if (actionEp) actionEp.textContent = mPayload.endpoint_id;
                    break;

                // handle HA Status
                case "ha_status":
                    const statusData = msg.data || msg.payload;
                    updateHAStatus(statusData ? statusData.status : 'unknown');
                    break;

                case 'test_recovery':
                    if (msg.payload && msg.payload.status === 'auto_rollback') {
                        window.toast.warning('Test deployment timed out — changes have been rolled back.');
                        hideTestRecoveryBanner();
                        window.location.reload();
                    }
                    break;

                // handle media player state push
                case "media_state":
                    if (typeof window.handleMediaState === 'function') {
                        window.handleMediaState(msg.payload || msg.data);
                    }
                    break;

                // handle mqtt message
                case "mqtt_message":
                    if (msg.payload) {
                        handleMQTTMessage(msg.payload);
                    }
                    break;

                default:
                    // Pass unhandled message types to external handlers
                    // (setup wizard, plugins, etc.)
                    if (typeof window._onWsMessage === 'function') {
                        window._onWsMessage(msg);
                    }
                    break;
            }
        } catch (e) {
            log.error("WS Error:", e);
        }
    };
}

// Non-module hook for the setup wizard (a classic script that can't import
// this module): connect the WS if it isn't already. Idempotent.
window.zmmEnsureWS = () => { if (!state.socket) initWS(); };

// Set when the backend reports HA integration is disabled in config, so the
// generic "unknown" pushed on WebSocket drops doesn't re-show a hidden badge.
let _haDisabled = false;

/**
 * Update Home Assistant Status Badge
 * status: 'online', 'offline', 'unknown', 'disabled'
 */
function updateHAStatus(status) {
    const badge = document.getElementById('ha-status-badge');
    if (!badge) return;

    // Normalize status string
    const s = (status || 'unknown').toLowerCase();

    if (s === 'disabled') {
        _haDisabled = true;
        badge.style.display = 'none';
        return;
    }
    if (_haDisabled && s === 'unknown') return;

    _haDisabled = false;
    badge.style.display = '';

    if (s === 'online') {
        badge.className = 'badge rounded-pill bg-success';
        badge.innerHTML = '<i class="fas fa-home"></i><span class="d-none d-sm-inline"> HA: Online</span>';
    } else if (s === 'offline') {
        badge.className = 'badge rounded-pill bg-warning text-dark';
        badge.innerHTML = '<i class="fas fa-exclamation-triangle"></i><span class="d-none d-sm-inline"> HA: Offline</span>';
    } else {
        badge.className = 'badge rounded-pill bg-secondary';
        badge.innerHTML = '<i class="fas fa-question"></i><span class="d-none d-sm-inline"> HA: Unknown</span>';
    }

    // The label is hidden below 576px, leaving only the icon — carry the state
    // in the tooltip so it still means something on a phone.
    const haLabel = `Home Assistant: ${s.charAt(0).toUpperCase()}${s.slice(1)}`;
    badge.title = haLabel;
    badge.setAttribute('aria-label', haLabel);
}

/**
 * Check current Home Assistant status
 */
async function checkHAStatus() {
    try {
        const response = await fetch('/api/ha/status');
        if (response.ok) {
            const data = await response.json();
            updateHAStatus(data.status);
        }
    } catch (e) {
        log.error('Failed to check HA status:', e);
    }
}

/**
 * system toast
 */
function _showSystemToast(data, isRecovery) {
    if (!data) return;

    const severity = isRecovery ? 'success' : (data.severity || 'warning');
    const bgClass = severity === 'critical' ? 'bg-danger text-white'
                  : severity === 'success' ? 'bg-success text-white'
                  : 'bg-warning text-dark';
    const icon = severity === 'critical' ? 'exclamation-circle'
               : severity === 'success' ? 'check-circle'
               : 'exclamation-triangle';

    const autoHide = severity === 'critical' ? 30000 : isRecovery ? 5000 : 15000;
    const diag = data.diagnostics || {};
    const hasDiag = diag.cause || (diag.top_consumers && diag.top_consumers.length) || (diag.fixes && diag.fixes.length);
    const toastId = `sys-toast-${Date.now()}`;

    // Build diagnostic details HTML
    let detailsHtml = '';
    if (hasDiag && !isRecovery) {
        let inner = '';

        // Cause
        if (diag.cause) {
            inner += `<div class="mb-1"><strong>Cause:</strong> ${_escToast(diag.cause)}</div>`;
        }

        // Top consumers
        if (diag.top_consumers && diag.top_consumers.length) {
            inner += `<div class="mb-1"><strong>Top consumers:</strong></div><ul class="mb-1 ps-3" style="font-size:0.78rem">`;
            diag.top_consumers.forEach(c => {
                inner += `<li>${_escToast(c.name)}: <strong>${_escToast(c.value)}</strong></li>`;
            });
            inner += `</ul>`;
        }

        // Fix suggestions
        if (diag.fixes && diag.fixes.length) {
            inner += `<div class="mb-1"><strong>How to fix:</strong></div><ol class="mb-0 ps-3" style="font-size:0.78rem">`;
            diag.fixes.forEach(f => {
                // Detect commands (anything with a pipe, slash, or dash pattern)
                const formatted = f.replace(/`([^`]+)`/g, '<code>$1</code>')
                                   .replace(/((?:sudo |curl |echo |ps |top |podman |docker |journalctl )\S+[^<]*)/g, '<code>$1</code>');
                inner += `<li>${formatted}</li>`;
            });
            inner += `</ol>`;
        }

        detailsHtml = `
            <div id="${toastId}-details" style="display:none;border-top:1px solid rgba(0,0,0,0.1);padding-top:6px;margin-top:6px;font-size:0.8rem;max-height:300px;overflow-y:auto">
                ${inner}
            </div>
            <div class="mt-1">
                <a href="#" onclick="event.preventDefault();var d=document.getElementById('${toastId}-details');d.style.display=d.style.display==='none'?'block':'none';this.textContent=d.style.display==='none'?'Show details ▸':'Hide details ▾'" style="font-size:0.75rem;text-decoration:underline">Show details ▸</a>
            </div>`;
    }

    const toastHtml = `
        <div id="${toastId}" class="toast align-items-center border-0 shadow-sm" role="alert"
             data-bs-autohide="true" data-bs-delay="${autoHide}" style="min-width:340px;max-width:480px">
            <div class="${bgClass} rounded-top px-3 py-2 d-flex justify-content-between align-items-center">
                <strong style="font-size:0.85rem"><i class="fas fa-${icon} me-1"></i> System ${severity === 'success' ? 'Recovery' : 'Alert'}</strong>
                <button type="button" class="btn-close btn-close-white" data-bs-dismiss="toast" style="font-size:0.6rem"></button>
            </div>
            <div class="toast-body bg-white rounded-bottom px-3 py-2" style="font-size:0.82rem">
                <div>${_escToast(data.message || 'Unknown alert')}</div>
                ${detailsHtml}
            </div>
        </div>`;

    let container = document.getElementById('system-toast-container');
    if (!container) {
        container = document.createElement('div');
        container.id = 'system-toast-container';
        container.className = 'toast-container position-fixed top-0 end-0 p-3';
        container.style.zIndex = '1090';
        document.body.appendChild(container);
    }

    container.insertAdjacentHTML('beforeend', toastHtml);
    const toastEl = document.getElementById(toastId);
    const toast = new bootstrap.Toast(toastEl);
    toast.show();
    toastEl.addEventListener('hidden.bs.toast', () => toastEl.remove());
}

function _escToast(s) {
    if (!s) return '';
    const d = document.createElement('div');
    d.textContent = s;
    return d.innerHTML;
}


/**
 * Forward interview-status updates to the modal Settings tab (if open)
 * and the device list badge.
 */
function handleInterviewStatusUpdate(payload) {
    if (!payload || !payload.ieee) return;
    try {
        applyInterviewStatusUpdate(payload);
    } catch (e) {
        log.debug('applyInterviewStatusUpdate failed', e);
    }
    try {
        updateInterviewBadge(payload);
    } catch (e) {
        log.debug('updateInterviewBadge failed', e);
    }
}