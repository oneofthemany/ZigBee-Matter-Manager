// The state shown is what the device reported: a missing reading is a dash, a
// failed command is taken back without losing a newer report, one gang is not
// the device, and a key the hub dropped goes. The shipped page modules.
// Run: node tests/frontend/js/test_device_state.mjs
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');
const load = f => import(pathToFileURL(path.join(REPO, 'static/js', f)));
const fails = [];
function check(name, cond, extra) {
  console.log((cond ? '    ok   ' : '    FAIL ') + name + (cond ? '' : '  <- ' + JSON.stringify(extra)));
  if (!cond) fails.push(name);
}

globalThis.zmmLog = () => ({ log() {}, debug() {}, warn() {}, error() {}, info() {} });
globalThis.echarts = { graphic: { LinearGradient: function () {} }, registerTheme() {}, init() {} };
globalThis.bootstrap = { Modal: function () {}, Tab: function () {} };
globalThis.window = globalThis;
globalThis.addEventListener = () => {};
globalThis.requestAnimationFrame = () => {};
globalThis.dispatchEvent = () => true;
globalThis.toast = { error() {}, success() {}, warning() {}, info() {} };
const store = new Map();
globalThis.sessionStorage = { getItem: k => store.get(k) ?? null, setItem: (k, v) => store.set(k, v), removeItem: k => store.delete(k) };
globalThis.localStorage = globalThis.sessionStorage;
globalThis.document = {
  addEventListener() {}, querySelector: () => null, querySelectorAll: () => [], getElementById: () => null,
  createElement: () => ({ style: {}, classList: { add() {}, remove() {} }, set textContent(v) { this.innerHTML = String(v); }, appendChild() {} }),
};
let list = [], answer = null;
globalThis.fetch = async url => ({ ok: true, json: async () => (url === '/api/devices' ? structuredClone(list) : answer ? await answer : {}) });

const { state } = await load('state.js');
const { renderControlTab } = await load('modal/control.js');
const { renderOverviewTab } = await load('modal/overview.js');
const { sendCommand } = await load('actions.js');
const { cacheDevices, fetchAllDevices, handleDeviceUpdate, renderLastDevices, LAST_DEVICES_KEY } = await load('devices.js');
const { expectedState, isOnAt, primaryEndpoint } = await load('device-readings.js');
const { frameCommand } = await load('frames.js');

const ids = (...x) => x.map(id => ({ id }));
const device = (st, eps = [[1, [6, 0x0b04]]], more = {}) => ({
  ieee: 'aa', type: 'Router', manufacturer: 'X', model: 'Y', capability_list: ['switch'],
  capabilities: eps.map(([id, inputs, x]) => ({ id, inputs: ids(...inputs), outputs: [], ...x })), state: st, ...more });
const text = html => html.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ');
const badges = html => [...html.matchAll(/data-ep-badge="(\d+)"[^>]*>([^<]*)</g)].map(m => `${m[1]}:${m[2]}`).join(' ');

console.log('\n  a reading never received');
let html = renderControlTab(device({}));
check('on/off is a dash', badges(html) === '1:—', badges(html));
check('power, voltage and current are dashes', /Power: — .*Voltage: — .*Current: —/.test(text(html)) && !/\b0 [WVA]\b/.test(text(html)), text(html).slice(-200));
html = renderControlTab(device({ on_1: false, power_1: 0, voltage_1: 0, current_1: 0 }));
check('a real OFF and a real 0 are shown', badges(html) === '1:OFF' && /Power: 0 W .*Voltage: 0 V .*Current: 0 A/.test(text(html)), text(html).slice(-200));
html = renderControlTab(device({ on_1: true, power: 12 }));
check('a single endpoint shows the device total', text(html).includes('Power: 12 W'));
html = renderControlTab(device({ power: 12 }, [[1, [6, 0x0b04]], [2, [6, 0x0b04]]]));
check('the total is not passed off as one gang\'s', !text(html).includes('12 W'));
const lamp = st => device(st, [[1, [6, 8, 0x0300]]], { capability_list: ['light'] });
html = renderControlTab(lamp({ on_1: true }));
check('brightness and colour temperature are dashes', /Brightness: —/.test(html) && /Color Temp: —/.test(html) && !/undefined|NaN/.test(html));
html = renderControlTab(lamp({ on_1: true, brightness_1: 0, saturation: 0, hue: 0 }));
check('brightness 0 and saturation 0 are real', /Brightness: 0%/.test(html) && /value="0" id="satSlider/.test(html));
html = renderControlTab(device({}, [[1, [0x0102]]], { capability_list: ['cover'] }));
check('a cover\'s position is a dash', /Position: —/.test(html));
html = renderControlTab(device({}, [[1, [0x0201]]], { capability_list: ['thermostat'] }));
check('a thermostat\'s target and mode are unknown, not 20° and Off',
  !/20\.0/.test(html) && !/fa-power-off"><\/i> Off/.test(html) && /disabled selected>—/.test(html));
for (const [cap, no, yes, st, words] of [['contact_sensor', 'OPEN', 'CLOSED', { contact: true }, 'CLOSED'],
  ['motion_sensor', 'CLEAR', 'MOTION', { occupancy: false }, 'CLEAR'], ['ias_zone', 'OK', 'ALARM', { zone_status: 0 }, 'OK']]) {
  const has = (h, w) => new RegExp(`>${w}<`).test(h);
  html = renderControlTab(device({}, [[1, [0x0500]]], { capability_list: [cap] }));
  check(`${cap}: a dash until it reports`, has(html, '—') && !has(html, no) && !has(html, yes));
  html = renderControlTab(device(st, [[1, [0x0500]]], { capability_list: [cap] }));
  check(`${cap}: then its reading`, has(html, words));
}
html = renderOverviewTab(device({ state: 'OPEN' }, [[1, [0x0500]]]));
check('Overview does not call an open contact OFF', !/badge bg-secondary me-1">OFF/.test(html));

console.log('\n  endpoints');
check('a lamp on endpoint 11 is read from the overall state', isOnAt(device({ on: true }, [[11, [6]]]), 11) === true);
html = renderControlTab(device({ on: true, on_11: true, color_temp_11: 250 }, [[11, [6, 0x0300]]]));
check('and its colour temperature is its own', /Color Temp: 4000K/.test(html));
const gangs = st => device(st, [[1, [6]], [2, [6]]]);
check('gang 2 is unknown, not gang 1\'s state', isOnAt(gangs({ on: true }), 2) === undefined);
check('a thermostat\'s own power is not the device', primaryEndpoint(device({}, [[1, [6], { function: 'thermostat' }], [2, [6]]])) === 2);
check('switching gang 2 changes gang 2', JSON.stringify(expectedState(gangs({}), 'on', null, 2)) === '{"on_2":true,"state_2":"ON"}');
check('switching gang 1 changes the device too', expectedState(gangs({}), 'off', null, 1).on === false);
for (const v of [0, 50]) {
  const d = expectedState(lamp({}), 'brightness', v, 1);
  check(`brightness ${v} says nothing about on/off`, !('on' in d) && !('on_1' in d) && d.brightness_1 === v, d);
}
check('colour temperature is set where the slider reads it', expectedState(lamp({}), 'color_temp', 4000, 1).color_temp_1 === 250);
check('a toggle from unknown guesses nothing', expectedState(gangs({}), 'toggle', null, 1) === null);

console.log('\n  a command that fails');
const off = () => device({ on: false, state: 'OFF', on_1: false, state_1: 'OFF' });
const cached = () => state.deviceCache.aa.state;
async function command(during, reply = { success: false, error: 'x' }) {
  list = [off()]; state.devices = structuredClone(list); state.deviceCache = {}; cacheDevices(state.devices);
  let done; answer = new Promise(r => { done = r; });
  const sent = sendCommand('aa', 'on', null, 1);
  const shown = cached().on_1;
  await during?.();
  done(reply); await sent; answer = null;
  return shown;
}
const says = on => () => handleDeviceUpdate({ ieee: 'aa', data: { on, on_1: on, state: on ? 'ON' : 'OFF', state_1: on ? 'ON' : 'OFF' } });
check('is shown at once, then taken back', await command() === true && cached().on_1 === false && cached().on === false, cached());
await command(says(true));
check('a report that it did happen is kept', cached().on_1 === true && cached().on === true, cached());
await command(() => { list = [{ ...off(), state: { ...off().state, on: true, on_1: true, power_1: 5 } }]; return fetchAllDevices(); });
check('so is a refetch in between', cached().on_1 === true && cached().power_1 === 5, cached());
await command(() => handleDeviceUpdate({ ieee: 'aa', data: { power_1: 3 } }));
check('an unrelated report does not save the guess', cached().on_1 === false && cached().power_1 === 3, cached());
await command(null, { success: true });
check('one that works stays', cached().on_1 === true);

console.log('\n  a tap in Frames');
list = [off()]; state.devices = structuredClone(list); state.deviceCache = {}; cacheDevices(state.devices);
const seen = []; let release;
globalThis.sendCommand = (...a) => { seen.push(a[1]); return sendCommand(...a); };
answer = new Promise(r => { release = r; });
const tap = frameCommand('aa', 'toggle', null, 1);
check('shows the change, not the opposite', cached().on_1 === true && seen[0] === 'on', [cached(), seen]);
release({ success: false }); await tap; answer = null;
check('and goes back if refused', cached().on_1 === false, cached());

console.log('\n  a key the hub dropped');
list = [{ ...off(), state: { a: 1, b: 2 } }]; await fetchAllDevices();
list = [{ ...off(), state: { a: 1 } }]; await fetchAllDevices();
check('goes with the next fetch', !('b' in cached()), cached());
check('and from the copy a reload draws', !store.get(LAST_DEVICES_KEY).includes('"b"'));
state.devices = []; state.deviceCache = {}; renderLastDevices();
check('so a reload does not bring it back', cached().a === 1 && !('b' in cached()), cached());

console.log(fails.length ? `\n  ${fails.length} FAILED` : '\n  all passed');
process.exit(fails.length ? 1 : 0);
