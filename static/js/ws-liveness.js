/**
 * Notices a websocket that died without closing (a phone asleep, a Wi-Fi
 * change): it still reads open, and nothing arrives until a reload. Asks the
 * hub for an answer and has the socket replaced when none comes. Free of
 * imports, so the Frames page can use it without the dashboard.
 */

const TICK_MS = 10000;
// Under a tick, so timer jitter never skips one: a dead socket goes within 2 ticks.
const ANSWER_MS = 8000;
// Back on the page someone is looking at it, so wait less.
const SHOWN_ANSWER_MS = 3000;

/**
 * @param {() => void} ping     send {type:'ping'} if the socket is open
 * @param {() => void} replace  drop the socket and connect again
 * @returns {{heard: () => void, connecting: () => void, tick: () => void, shown: () => void}}
 *   call heard() on every message, connecting() on every new socket
 */
export function socketLiveness(ping, replace, { now = Date.now, later = setTimeout } = {}) {
    let asked = null;
    const ask = () => { asked = now(); ping(); };
    const overdue = ms => asked !== null && now() - asked >= ms;
    const redo = () => { asked = null; replace(); };
    return {
        heard() { asked = null; },
        // A connection attempt can hang as well: it has as long as an answer does.
        connecting() { asked = now(); },
        tick() {
            if (overdue(ANSWER_MS)) redo();
            else if (asked === null) ask();
        },
        shown() {
            ask();
            later(() => { if (overdue(SHOWN_ANSWER_MS)) redo(); }, SHOWN_ANSWER_MS);
        },
    };
}

/** Drive it from the page: ticks while visible, asks at once when shown again. */
export function watchLiveness(live) {
    setInterval(() => { if (!document.hidden) live.tick(); }, TICK_MS);
    document.addEventListener('visibilitychange', () => { if (!document.hidden) live.shown(); });
}

/** Let go of a socket: its close event may be minutes away, and must not reconnect again. */
export function dropSocket(ws) {
    if (!ws) return;
    ws.onopen = ws.onmessage = ws.onclose = ws.onerror = null;
    try { ws.close(); } catch { /* already gone */ }
}
