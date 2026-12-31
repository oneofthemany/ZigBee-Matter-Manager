/**
 * What a device has reported, and nothing it hasn't: a reading never received
 * is undefined, and shows as UNKNOWN, never as OFF or 0. Also what a command is
 * expected to change. Free of page imports, so the Frames page can use it.
 */

import { state } from './state.js';

export const UNKNOWN = '—';
const OTHER_FUNCTIONS = ['thermostat', 'cover', 'lock'];

/** `value` with its unit, or the dash. */
export const show = (value, unit = '') => (value === undefined || value === null ? UNKNOWN : `${value}${unit}`);

/** The endpoint the bare keys (`on`, `brightness`) speak for; mirrors
 *  modules/endpoint_kind.py primary_onoff_endpoint. */
export function primaryEndpoint(device) {
    const caps = Array.isArray(device?.capabilities) ? device.capabilities : [];
    const ids = caps
        .filter(ep => (ep?.inputs || []).some(c => c.id === 0x0006) && !OTHER_FUNCTIONS.includes(ep.function))
        .map(ep => ep.id);
    return ids.length ? Math.min(...ids) : 1;
}

/** One endpoint's reading of `key`, or undefined. */
export function reading(device, key, ep = primaryEndpoint(device)) {
    const s = device?.state || {};
    return s[`${key}_${ep}`] ?? (ep === primaryEndpoint(device) ? s[key] : undefined) ?? undefined;
}

/** true, false, or undefined when the endpoint never said. */
export function isOnAt(device, ep) {
    for (const key of ['on', 'state']) {
        const v = reading(device, key, ep);
        if (v === true || v === 1 || v === 'ON') return true;
        if (v === false || v === 0 || v === 'OFF') return false;
    }
    return undefined;
}

/** A power reading. The bare key is the whole device's, so it is an endpoint's
 *  only when there is just one. */
export function meterReading(device, key, ep) {
    const s = device?.state || {};
    return s[`${key}_${ep}`] ?? (device?.capabilities?.length === 1 ? s[key] : undefined) ?? undefined;
}

/** What any of `keys` says: true if one is, false if one was reported, else undefined. */
export function anyTrue(device, keys) {
    const known = keys.map(k => device?.state?.[k]).filter(v => v !== undefined && v !== null);
    return known.length ? known.some(Boolean) : undefined;
}

/** Contact sensors: true closed, false open, undefined unknown. */
export function isClosed(device) {
    const { contact, is_open: open } = device?.state || {};
    if (typeof contact === 'boolean') return contact;
    return typeof open === 'boolean' ? !open : undefined;
}

/** The state keys a command should change, or null when that can't be told. */
export function expectedState(device, command, value, endpoint) {
    const primary = primaryEndpoint(device);
    const ep = endpoint || primary;
    const d = {};
    const set = (key, v) => {
        d[`${key}_${ep}`] = v;
        if (ep === primary) d[key] = v;
    };
    const n = Number(value);
    if (command === 'toggle') {
        const on = isOnAt(device, ep);
        return on === undefined ? null : expectedState(device, on ? 'off' : 'on', null, ep);
    }
    if (!['on', 'off', 'open', 'close'].includes(command) && (value === null || value === undefined)) return null;
    switch (command) {
        case 'on':
        case 'off':
            set('on', command === 'on');
            set('state', command === 'on' ? 'ON' : 'OFF');
            return d;
        case 'brightness':
        case 'level':
            // On/off is left alone: a level command doesn't switch a light on.
            if (device?.lan_kind) { set('level', n); return d; }      // its `brightness` is 0-254
            set('brightness', n <= 100 ? n : Math.round(n / 2.54));
            return d;
        case 'color_temp':
            set('color_temp', Math.round(1000000 / n));      // kelvin in, mireds stored
            return d;
        case 'hs_color':
            d.hue = Math.round((value[0] / 360) * 254);
            d.saturation = Math.round((value[1] / 100) * 254);
            return d;
        case 'temperature':
            for (const k of ['occupied_heating_setpoint', 'heating_setpoint', 'temperature_setpoint', 'target_temp']) d[k] = n;
            return d;
        case 'system_mode':
            d.system_mode = value;
            return d;
        case 'position':
            d.position = n;
            return d;
        case 'open':
        case 'close':
            d.position = command === 'open' ? 100 : 0;
            d.state = command === 'open' ? 'open' : 'closed';
            return d;
        default:
            // A choice is reported under the name it is set by.
            if (!device?.controls?.some(c => c.type === 'select' && c.command === command)) return null;
            d[command] = value;
            return d;
    }
}

const guesses = new Set();      // { ieee, before }

/** The device really said these: a failed command's undo must not take them back. */
export function noteReported(ieee, data) {
    for (const g of guesses) {
        if (g.ieee === ieee) for (const k of Object.keys(data || {})) delete g.before[k];
    }
}

/**
 * Show `delta` on a device before it has answered.
 * @returns {{keep: () => void, undo: () => void}} call one when the reply is in
 */
export function guessState(ieee, delta) {
    const dev = state.deviceCache[ieee];
    if (!dev || !delta) return { keep() {}, undo() {} };
    const guess = { ieee, before: {} };
    for (const k of Object.keys(delta)) guess.before[k] = dev.state?.[k];
    guesses.add(guess);
    dev.state = { ...dev.state, ...delta };
    return {
        keep() { guesses.delete(guess); },
        undo() {
            guesses.delete(guess);
            // Looked up again: a refetch replaces the device object.
            const now = state.deviceCache[ieee];
            if (!now) return;
            now.state = { ...now.state };
            for (const [k, v] of Object.entries(guess.before)) {
                if (v === undefined) delete now.state[k];
                else now.state[k] = v;
            }
        },
    };
}
