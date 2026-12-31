/**
 * Frames page bootstrap — the standalone mobile front end (/frames).
 *
 * Deliberately does NOT reuse the dashboard's plumbing: importing websocket.js
 * or actions.js would pull the entire admin dashboard onto a phone. Provides
 * only what frames.js needs — the device cache, a minimal device_updated
 * websocket, and window.sendCommand. See docs/structure.md.
 */

import { state } from './state.js';
import {
    initFrames, loadFrame, loadSavedFrames, framesHandleDeviceUpdate, setFrameTab,
    renderFrame, showLastFrame,
    openFrameBuilder, saveFrame, deleteCurrentFrame, frameCommand, frameSetpoint,
    frameColor, frameSliderInput, frameGroupCommand, frameGroupColor,
    frameSetHidden, frameSetGroupMembersHidden, frameToggleVisibilityEdit,
    frameToggleChamber, frameToggleKind, frameToggleDevice, frameMoveDevice,
    frameAddTab, frameRenameTab, frameRemoveTab, frameMoveTab, frameToggleTabGroup,
} from './frames.js';
import { dropSocket, socketLiveness, watchLiveness } from './ws-liveness.js';
import { noteReported } from './device-readings.js';

// frames.js renders inline onclick= handlers, so its callbacks must be globals
// here exactly as main.js does for the dashboard.
Object.assign(window, {
    setFrameTab, openFrameBuilder, saveFrame, deleteCurrentFrame,
    frameCommand, frameSetpoint, frameColor, frameSliderInput,
    frameGroupCommand, frameGroupColor,
    frameSetHidden, frameSetGroupMembersHidden, frameToggleVisibilityEdit,
    frameToggleChamber, frameToggleKind, frameToggleDevice, frameMoveDevice,
    frameAddTab, frameRenameTab, frameRemoveTab, frameMoveTab, frameToggleTabGroup,
});

const log = zmmLog('frames-page');

let socket = null;
let reconnectDelay = 1000;
let reconnectTimer = null;
let hadSocket = false;
let hiddenAt = 0;
// A full device load stalls the hub, so a brief app switch doesn't earn one.
const RESYNC_AFTER_HIDDEN_MS = 60000;

// devices

/** localStorage key of the last /api/devices payload; auth.js clears it on logout. */
const LAST_DEVICES_KEY = 'zmm.frames.lastDevices';

function adoptDevices(devices) {
    state.devices = devices;
    state.deviceCache = Object.fromEntries(devices.map(d => [d.ieee, d]));
    for (const d of devices) noteReported(d.ieee, d.state);
}

async function loadDevices() {
    const res = await fetch('/api/devices');
    const devices = await res.json();
    if (!Array.isArray(devices)) throw new Error('unexpected /api/devices response');
    adoptDevices(devices);
    try { localStorage.setItem(LAST_DEVICES_KEY, JSON.stringify(devices)); } catch (e) { /* quota / blocked */ }
    return devices;
}

/**
 * Draw the last devices and frame this browser saw, before the hub answers.
 * localStorage, not sessionStorage: launching the app starts a new session,
 * and launch is when it's slow. Tiles take no taps while stale (frames-page.css):
 * a toggle decided on old state goes the wrong way.
 */
function showLast() {
    try {
        const devices = JSON.parse(localStorage.getItem(LAST_DEVICES_KEY) || 'null');
        if (Array.isArray(devices)) adoptDevices(devices);
    } catch (e) { /* unusable; the live load replaces it */ }
    if (showLastFrame()) document.body.classList.add('frames-stale');
}

// commands

/**
 * Minimal sendCommand, matching actions.js's contract:
 *   sendCommand(ieee, command, value?, endpoint?)
 *
 * Transport only. frames.js applies the optimistic update before the call and
 * rolls it back on the failure this reports, so a tap shows its result now
 * rather than after the radio round-trip.
 */
window.sendCommand = async function sendCommand(ieee, command, value = null, endpoint = null) {
    const body = { ieee, command, value };
    if (endpoint) body.endpoint = endpoint;

    try {
        const res = await fetch('/api/device/command', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        const data = await res.json();
        if (!data.success) throw new Error(data.error || 'command failed');
        return data;
    } catch (e) {
        window.toast.error('Command failed: ' + e.message);
        return { success: false, error: e.message };
    }
};

// live updates

function setConnected(ok) {
    const el = document.getElementById('framesConnection');
    if (!el) return;
    el.className = ok ? 'frames-conn is-up' : 'frames-conn is-down';
    el.title = ok ? 'Live' : 'Reconnecting…';
}

const liveness = socketLiveness(
    () => { if (socket?.readyState === WebSocket.OPEN) socket.send('{"type":"ping"}'); },
    () => {
        clearTimeout(reconnectTimer);
        dropSocket(socket);
        setConnected(false);
        initWS();
    });

/**
 * A websocket that only cares about device state.
 *
 * The server sends { type, payload } — see routes/websocket_routes.py. Every
 * message type other than device_updated is ignored here on purpose; this page
 * has no logs, no packet flow, no pairing UI.
 */
function initWS() {
    liveness.connecting();
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    socket = new WebSocket(`${protocol}//${window.location.host}/ws`);

    socket.onopen = () => {
        liveness.heard();
        reconnectDelay = 1000;
        setConnected(true);
        // Updates sent while the socket was down are never replayed.
        if (hadSocket) resync();
        hadSocket = true;
    };

    socket.onmessage = ev => {
        liveness.heard();
        let msg;
        try { msg = JSON.parse(ev.data); } catch { return; }

        if (msg.type === 'device_updated' && msg.payload?.ieee) {
            const { ieee, data } = msg.payload;
            const dev = state.deviceCache[ieee];
            if (!dev) return;
            dev.state = { ...dev.state, ...data };
            noteReported(ieee, data);
            if (data.available !== undefined) dev.available = data.available;
            if (data.last_seen) dev.last_seen_ts = data.last_seen;
            framesHandleDeviceUpdate(ieee);
        } else if (msg.type === 'device_list' && Array.isArray(msg.data)) {
            adoptDevices(msg.data);
            loadFrame();
        }
    };

    socket.onclose = () => {
        setConnected(false);
        // Back off to 30s: a phone in a pocket shouldn't hammer the hub.
        reconnectTimer = setTimeout(initWS, reconnectDelay);
        reconnectDelay = Math.min(reconnectDelay * 2, 30000);
    };

    socket.onerror = () => setConnected(false);
}

/** Replace the device cache with the hub's current state and redraw. */
async function resync() {
    try {
        await loadDevices();
        renderFrame();
    } catch (e) {
        log.warn('resync failed:', e?.message);
    }
}

/**
 * A phone resuming the page may hold a socket that died while asleep, and may
 * be inside a 30s backoff: reconnect now. A long sleep can drop updates on a
 * socket that still reads open, so that resyncs too.
 */
function onVisible() {
    if (document.visibilityState !== 'visible') {
        hiddenAt = Date.now();
        return;
    }
    const away = hiddenAt ? Date.now() - hiddenAt : 0;
    hiddenAt = 0;
    if (!socket || socket.readyState === WebSocket.CLOSED || socket.readyState === WebSocket.CLOSING) {
        clearTimeout(reconnectTimer);
        reconnectDelay = 1000;
        initWS();
    } else if (away > RESYNC_AFTER_HIDDEN_MS) {
        resync();
    }
}


async function start() {
    initFrames();
    showLast();
    // In parallel: each is a round trip, and the frame doesn't need the devices
    // to arrive first — the cells read them when drawn.
    const [devices, , drawn] = await Promise.allSettled([loadDevices(), loadSavedFrames(), loadFrame()]);
    document.body.classList.remove('frames-stale');
    if (devices.status === 'rejected') {
        log.error('failed to load devices:', devices.reason?.message);
        const grid = document.getElementById('framesGrid');
        if (grid) {
            grid.innerHTML = `<div class="frame-empty">
                <i class="fas fa-triangle-exclamation fa-2x mb-2"></i>
                <div>Could not reach the hive.</div>
            </div>`;
        }
        return;
    }
    // The frame may have landed before the devices did.
    if (drawn.value) renderFrame();
    initWS();
    document.addEventListener('visibilitychange', onVisible);
    watchLiveness(liveness);
    // Header presence badge — same gating as the manager (main.js).
    if (window.initPresenceBadge) window.initPresenceBadge();
}

document.addEventListener('DOMContentLoaded', () => {
    // Same auth gate as the dashboard: zmmAuth.onChange fires immediately if a
    // principal already exists, and again after login.
    if (window.zmmAuth) {
        let started = false;
        window.zmmAuth.onChange(principal => {
            if (principal && !started) {
                started = true;
                start();
            }
        });
    } else {
        start();
    }
});
