/**
 * Range sliders that survive live updates: one under a pointer is never
 * replaced or moved, and a released one keeps its value until the device
 * arrives or stops getting closer. Keyed by string, because redraws replace
 * the elements. Free of imports, so the Frames page can use it.
 * See docs/structure.md, "Live sliders".
 */

const HOLD_MS = 5000;
const pointers = new Map();  // pointerId -> { el, from }
const waiting = new Map();   // key -> { target, tolerance, off, timer }
const settled = [];          // [key prefix, redraw]

const isRange = el => !!el?.matches?.('input[type="range"]');
const esc = s => String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

/** Attributes for the <input>. `tolerance`: how near a report counts as arrived. */
export const sliderAttrs = (key, tolerance = 1) =>
    `data-slider-key="${esc(key)}" data-slider-tolerance="${tolerance}"`;

/** `redraw(key)` runs when a slider whose key starts with `prefix` lets go with no update to redraw it. */
export function onSliderSettled(prefix, redraw) { settled.push([prefix, redraw]); }

function notify(key) {
    for (const [prefix, redraw] of settled) if (key.startsWith(prefix)) redraw(key);
}

function restartLimit(key, w) {
    clearTimeout(w.timer);
    w.timer = setTimeout(() => { waiting.delete(key); notify(key); }, HOLD_MS);
}

/** Keep showing `value` until the device gets there; for values set by a button too. */
export function holdSlider(key, value, tolerance = 1) {
    clearTimeout(waiting.get(key)?.timer);
    const w = { target: Number(value), tolerance, off: null, timer: null };
    waiting.set(key, w);
    restartLimit(key, w);
}

/** The command failed or was superseded: forget every value kept under `prefix`. The caller redraws. */
export function dropSlider(prefix) {
    for (const [key, w] of waiting) {
        if (key.startsWith(prefix)) { clearTimeout(w.timer); waiting.delete(key); }
    }
}

const heldIn = container =>
    [...pointers.values()].map(p => p.el).filter(el => el.isConnected && container.contains(el));

/** Whether a pointer is down on a slider inside `container`. */
export const sliderHeld = container => !!container && heldIn(container).length > 0;

/** What a slider and its label should show, given what the device last reported. Once per redraw. */
export function sliderValue(key, reported) {
    for (const { el } of pointers.values()) {
        if (el.isConnected && el.dataset.sliderKey === key) return Number(el.value);
    }
    const w = waiting.get(key);
    if (!w) return reported;
    const off = reported === undefined || reported === null ? Infinity : Math.abs(Number(reported) - w.target);
    if (off <= w.tolerance) {
        // Our own echo matches before the device has moved: only a match after a miss is arrival.
        if (w.off === null) return w.target;
        clearTimeout(w.timer);
        waiting.delete(key);
        return reported;
    }
    // Still approaching: a blind travels for longer than any fixed limit.
    if (w.off !== null && off < w.off) restartLimit(key, w);
    w.off = off;
    return w.target;
}

function pathTo(el, root) {
    const path = [];
    for (let n = el; n !== root; n = n.parentNode) path.unshift(n);
    return path;
}

function copyAttrs(to, from) {
    for (const { name } of [...to.attributes]) if (!from.hasAttribute(name)) to.removeAttribute(name);
    for (const { name, value } of [...from.attributes]) to.setAttribute(name, value);
}

/**
 * container.innerHTML = html, except that a slider in use stays the same element.
 * @returns {boolean} false when nothing was drawn, because the slider in use has no place in `html`
 */
export function renderAround(container, html) {
    const held = heldIn(container);
    const active = document.activeElement;
    const keep = held[0] || (active?.dataset?.sliderKey && container.contains(active) ? active : null);
    if (!keep) { container.innerHTML = html; return true; }
    if (held.length > 1) return false;

    const tpl = document.createElement('template');
    tpl.innerHTML = html;
    const twin = [...tpl.content.querySelectorAll('input[type="range"]')]
        .find(el => el.dataset.sliderKey && el.dataset.sliderKey === keep.dataset.sliderKey);
    const live = pathTo(keep, container);
    const next = twin ? pathTo(twin, tpl.content) : [];
    if (live.length !== next.length || live.some((n, i) => n.tagName !== next[i].tagName)) {
        if (held.length) return false;
        container.innerHTML = html;
        return true;
    }
    // Detaching a range ends its drag, so its ancestors stay and only their siblings change.
    live.forEach((node, i) => {
        const fresh = [...next[i].parentNode.childNodes];
        const at = fresh.indexOf(next[i]);
        for (const n of [...node.parentNode.childNodes]) if (n !== node) n.remove();
        node.before(...fresh.slice(0, at));
        node.after(...fresh.slice(at + 1));
        if (!held.length) copyAttrs(node, next[i]);
    });
    if (!held.length) keep.value = twin.value;
    return true;
}

const release = el => holdSlider(el.dataset.sliderKey, el.value, Number(el.dataset.sliderTolerance));

function onDown(e) {
    pointers.delete(e.pointerId);   // a pointerup lost outside the window must not hold forever
    if (!e.button && isRange(e.target) && !e.target.disabled) {
        pointers.set(e.pointerId, { el: e.target, from: e.target.value });
    }
}

function onEnd(e) {
    const p = pointers.get(e.pointerId);
    if (!p) return;
    pointers.delete(e.pointerId);
    const key = p.el.dataset.sliderKey;
    if (!key) return;
    // `change` comes after pointerup; a redraw between them would lose the value.
    if (e.type === 'pointerup') {
        if (p.el.value !== p.from) release(p.el);
        else notify(key);
        return;
    }
    // The swipe became a scroll, but the thumb has already jumped to the finger.
    p.el.value = p.from;
    p.el.dispatchEvent(new Event('input', { bubbles: true }));
    notify(key);
}

// Capture: an inline onchange redraws at once, so the value must be kept before it runs.
const on = (type, fn) => globalThis.document?.addEventListener?.(type, fn, true);
on('pointerdown', onDown);
on('pointerup', onEnd);
on('pointercancel', onEnd);
on('change', e => { if (isRange(e.target) && e.target.dataset.sliderKey) release(e.target); });
