/**
 * What a group shows: its members' readings combined, with undefined where no
 * member has reported. Shared by Frames and the Groups window; free of page
 * imports, so the standalone Frames page can use it.
 */

import { state } from './state.js';
import { expectedState, guessState, isOnAt, reading } from './device-readings.js';

/** Kelvin range offered for tunable white. */
export const CT_MIN_K = 2000;
export const CT_MAX_K = 6500;
export const CT_REST_K = 2700;

/**
 * The live device. deviceCache only holds what the device table has drawn, so
 * a filtered table leaves the rest to be found in state.devices.
 */
export function deviceOf(ieee) {
    if (!ieee) return null;
    const cached = state.deviceCache?.[ieee];
    if (cached) return cached;
    const dev = (state.devices || []).find(d => d.ieee === ieee);
    if (dev && state.deviceCache) state.deviceCache[ieee] = dev;
    return dev || null;
}

/** Colour temperature in kelvin; devices report its reciprocal, mireds. */
export function kelvinOf(device, ep) {
    const mireds = reading(device, 'color_temp', ep);
    if (!mireds) return undefined;
    return Math.min(CT_MAX_K, Math.max(CT_MIN_K, Math.round(1000000 / mireds)));
}

const known = (members, read) => (members || []).map(i => read(deviceOf(i))).filter(v => v !== undefined);

/** true if any member is on, false if one said off, else undefined. */
export function groupIsOn(members) {
    const values = known(members, d => isOnAt(d));
    return values.length ? values.includes(true) : undefined;
}

/** The members' mean `brightness` or `position`, 0-100. */
export function groupLevel(members, key) {
    const values = known(members, d => {
        const v = key === 'position' ? d?.state?.position : reading(d, key);
        return typeof v === 'number' ? Math.round(v) : undefined;
    });
    return values.length ? Math.round(values.reduce((a, b) => a + b, 0) / values.length) : undefined;
}

/** The first member's that reports one: an average of kelvin or hue means nothing. */
export const groupKelvin = members => known(members, d => kelvinOf(d))[0];

/** Likewise the first reported colour, as { h: 0-360, s: 0-100 }. */
export function groupColor(members) {
    return known(members, d => {
        const hue = reading(d, 'hue') ?? d?.state?.color_hue;
        if (hue === undefined) return undefined;
        const sat = reading(d, 'saturation') ?? d.state.color_saturation ?? 254;
        return { h: Math.round((hue / 254) * 360), s: Math.round((sat / 254) * 100) };
    })[0];
}

/**
 * Show every member on or off before any has answered.
 * @returns {(results?: {ieee: string, success: boolean}[]) => void} call with the
 *   reply: a member that refused goes back, and with no results they all do
 */
export function guessGroupPower(members, on) {
    const guesses = (members || []).map(ieee => {
        const dev = deviceOf(ieee);
        return [ieee, guessState(ieee, dev && expectedState(dev, on ? 'on' : 'off'))];
    });
    return results => {
        for (const [ieee, guess] of guesses) {
            if (results?.some(r => r.ieee === ieee && r.success)) guess.keep();
            else guess.undo();
        }
    };
}

/** Whether a group command reached nobody. */
export const allRefused = results => !!results?.length && !results.some(r => r.success);

export function hsToHex(h, s) {
    const sat = s / 100;
    const a = sat * 0.5;
    const f = n => {
        const k = (n + h / 30) % 12;
        const v = 0.5 - a * Math.max(Math.min(k - 3, 9 - k, 1), -1);
        return Math.round(255 * v).toString(16).padStart(2, '0');
    };
    return `#${f(0)}${f(8)}${f(4)}`;
}

export function hexToHS(hex) {
    const r = parseInt(hex.slice(1, 3), 16) / 255;
    const g = parseInt(hex.slice(3, 5), 16) / 255;
    const b = parseInt(hex.slice(5, 7), 16) / 255;
    const max = Math.max(r, g, b), min = Math.min(r, g, b), d = max - min;
    const s = max === 0 ? 0 : d / max;
    let h = 0;
    if (d !== 0) {
        if (max === r) h = (g - b) / d + (g < b ? 6 : 0);
        else if (max === g) h = (b - r) / d + 2;
        else h = (r - g) / d + 4;
        h /= 6;
    }
    return { h: Math.round(h * 360), s: Math.round(s * 100) };
}
