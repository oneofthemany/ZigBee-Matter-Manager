// The sync box on its own window, on Frames and in Settings: choices by name,
// refusals put back, pairing with the button. The shipped modules on a small
// stand-in page. Run: node tests/frontend/js/test_huesync_screens.mjs
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');
const load = f => import(pathToFileURL(path.join(REPO, 'static/js', f)));
const fails = [];
function check(name, cond, extra) {
  console.log((cond ? '    ok   ' : '    FAIL ') + name + (cond ? '' : '  <- ' + JSON.stringify(extra)));
  if (!cond) fails.push(name);
}
const settle = async () => { for (let i = 0; i < 8; i++) await new Promise(r => setImmediate(r)); };

// Pairing waits a second between tries; here each wait is one turn, and moves the clock.
let now = 1e6;
Date.now = () => now;
globalThis.setTimeout = (fn, ms = 0) => { setImmediate(() => { now += ms; fn(); }); return 1; };
globalThis.clearTimeout = () => {};
globalThis.setInterval = () => 0;

globalThis.zmmLog = () => ({ log() {}, debug() {}, warn() {}, error() {}, info() {} });
globalThis.window = globalThis;
globalThis.location = { origin: 'http://hub.test', protocol: 'http:', host: 'hub.test' };
globalThis.addEventListener = () => {};
globalThis.removeEventListener = () => {};
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.sessionStorage = globalThis.localStorage;
globalThis.CSS = { escape: s => s };
const toasts = [];
globalThis.toast = { error: m => toasts.push(m), success() {}, warning() {}, info() {} };
globalThis.bootstrap = { Modal: { getOrCreateInstance: () => ({ show() {} }) } };

const els = new Map();
function element(id) {
  if (!els.has(id)) {
    const on = {}, classes = new Set();
    els.set(id, { id, on, innerHTML: '', textContent: '', value: '', checked: false, disabled: false, dataset: {}, style: {},
      classList: { add: c => classes.add(c), remove: c => classes.delete(c), contains: c => classes.has(c), toggle: (c, f) => (f ? classes.add(c) : classes.delete(c)) },
      contains: () => false, addEventListener(type, fn) { on[type] = fn; }, focus() {}, scrollIntoView() {},
      setAttribute() {}, querySelector: () => null, querySelectorAll: () => [] });
  }
  return els.get(id);
}
let absent = new Set();
globalThis.document = {
  hidden: false, activeElement: null, body: element('body'), addEventListener() {},
  getElementById: id => (absent.has(id) ? null : element(id)),
  querySelector: () => null, querySelectorAll: () => [], createElement: () => element('new'),
};
const cellEl = element('cell');
globalThis.document.querySelectorAll = sel => (sel === '.frame-cell[data-ieee="huesync::box"]' ? [cellEl] : []);

let reply = () => ({}), calls = [];
globalThis.fetch = async (url, opts) => {
  const body = opts?.body ? JSON.parse(opts.body) : null;
  calls.push([opts?.method || 'GET', url, body]);
  const r = await reply(opts?.method || 'GET', url, body);
  return { ok: !r?.detail, status: r?.detail ? 400 : 200, json: async () => structuredClone(r) };
};

const sel = (command, label, options) => ({ command, label, type: 'select', endpoint_id: 1, options: options.map(([value, l]) => ({ value, label: l })) });
const selects = [sel('light_sync', 'Light sync', [['ON', 'On'], ['OFF', 'Off']]), sel('mode', 'Mode', [['video', 'Video'], ['music', 'Music'], ['game', 'Game']]),
  sel('input', 'HDMI input', [['input1', 'Player'], ['input2', '<b>Console</b>']])];
const box = { ieee: 'huesync::box', lan_kind: 'huesync', friendly_name: 'TV', manufacturer: 'Philips Hue', protocol: 'wifi', available: true,
  capabilities: ['switch'], settings: {}, ip_addresses: ['10.0.0.9'],
  state: { on: true, state: 'ON', light_sync: 'OFF', mode: 'video', level: 40, brightness: 102, input: 'input2' },
  controls: [{ command: 'on', label: 'On', endpoint_id: 1 }, { command: 'toggle', label: 'Toggle', endpoint_id: 1 },
    { command: 'brightness', label: 'Brightness', type: 'slider', min: 0, max: 100, endpoint_id: 1 }, ...selects] };
/** What each drop-down shows: its selected option's value, by label. */
function chosen(html, label) {
  const part = html.slice(html.indexOf(`>${label}<`));
  return part.match(/<select[\s\S]*?<\/select>/)?.[0].match(/value="([^"]*)" selected/)?.[1];
}

const { state } = await load('state.js');
const { expectedState } = await load('device-readings.js');
const { isAssignable } = await load('chambers.js');
const frames = await load('frames.js');
const { openLanDeviceModal } = await load('modal/lan-device-modal.js');
const lan = await load('lan-devices-settings.js');
state.devices = [box]; state.deviceCache[box.ieee] = box;

console.log('\n  the box\'s window');
reply = (m, url) => (url === '/api/chambers' ? { success: true, chambers: [{ id: 'lounge', name: 'Lounge' }], levels: [] } : { success: true });
openLanDeviceModal(box.ieee); await settle();
const body = () => element('capModalBody').innerHTML;
check('each choice shows the real value', chosen(body(), 'Mode') === 'video' && chosen(body(), 'Light sync') === 'OFF' && chosen(body(), 'HDMI input') === 'input2', body());
check('inputs by name, and a name is only text', body().includes('>Player<') && body().includes('&lt;b&gt;Console'));
check('it says whether it is on', />Power\s*<span class="badge bg-success/.test(body()), body().slice(0, 900));
check('it can be put in a room', isAssignable(box) && body().includes('deviceChamberSelect') && body().includes('Lounge'));
delete box.state.mode; openLanDeviceModal(box.ieee);
check('a mode never reported shows as the dash', chosen(body(), 'Mode') === '' && body().includes('—'));
box.state.mode = 'video'; box.available = false; box.error = 'No answer from the box at 10.0.0.9'; openLanDeviceModal(box.ieee);
check('offline, it says why', body().includes('No answer from the box'));
box.available = true; delete box.error;

console.log('\n  Frames');
const cell = { ieee: box.ieee, name: 'TV', kind: 'switch', available: true, readouts: [], badges: [], features: ['toggle', 'brightness'],
  endpoints: [{ id: 1, type: 'switch', features: ['toggle', 'brightness'], selects }] };
reply = () => ({ success: true, split: 'chamber', groups: [{ key: 'l', label: 'L', cells: [cell] }] });
await frames.loadFrame();
frames.framesHandleDeviceUpdate(box.ieee);
const tile = () => cellEl.innerHTML;
check('the tile has the same choices', chosen(tile(), 'Mode') === 'video' && chosen(tile(), 'HDMI input') === 'input2', tile());
check('brightness is the percentage, not 0-254', /value="40"/.test(tile()) && !/value="102"/.test(tile()), tile());
let finish;
globalThis.sendCommand = (...a) => { calls.push(a); return new Promise(r => { finish = r; }); };
let sent = frames.frameCommand(box.ieee, 'mode', 'game', 1);
check('a choice shows at once', chosen(tile(), 'Mode') === 'game' && calls.at(-1).join() === 'huesync::box,mode,game,1', calls.at(-1));
finish({ success: false, error: 'Hue Sync PC is already streaming' }); await sent;
check('refused, the real one is back', chosen(tile(), 'Mode') === 'video');
check('a dimmed Wi-Fi light is expected at that level', expectedState(box, 'brightness', 70, 1).level === 70 && expectedState(box, 'brightness', 70, 1).brightness === undefined);
check('an unknown command expects nothing', expectedState(box, 'reboot', 'x', 1) === null);

console.log('\n  Settings');
const html = lan.lanSectionHtml('huesync');
check('it has a switch and starts hidden', html.includes('id="huesync_enabled"') && html.includes('id="huesync_body" class="d-none"'));
check('Shelly has neither', !lan.lanSectionHtml('shelly').includes('shelly_enabled') && lan.lanSectionHtml('shelly').includes('id="shelly_body" class=""'));
let config = { enabled: false, built: true, error: null };
let tries = 0, held = 3;
reply = (m, url, b) => {
  if (url === '/api/huesync/config') { if (m === 'PUT') config = { ...config, enabled: b.enabled }; return config; }
  if (m === 'POST') return ++tries < held ? { waiting: true, name: 'Sync Box' } : { id: 'box' };
  return { devices: [] };
};
lan.loadLanSection('huesync'); await settle();
const sw = element('huesync_enabled'), inner = element('huesync_body'), msg = element('huesync_msg'), save = element('huesync_save');
check('off: the rest is hidden, the switch usable', !sw.checked && !sw.disabled && inner.classList.contains('d-none'));
sw.checked = true; await sw.on.change(); await settle();
check('on: the rest appears', config.enabled && !inner.classList.contains('d-none'));
element('huesync_host').value = '10.0.0.9';
let said = [];
Object.defineProperty(msg, 'textContent', { set(v) { said.push(v); }, get: () => said.at(-1) });
await save.on.click({ currentTarget: save });
check('it asks for the button, then pairs', tries === 3 && said.some(s => /hold the button/i.test(s)) && /^Paired/.test(said.at(-1)), [tries, said]);
tries = 0; held = Infinity; await save.on.click({ currentTarget: save });
check('no button in a minute: it stops and says so', tries >= 55 && tries <= 61 && /within a minute/.test(said.at(-1)) && !save.disabled, [tries, said.at(-1)]);
held = 1; tries = 0; reply = m => (m === 'POST' ? { detail: 'Refused to connect: it isn\'t a Philips Hue sync box' } : config);
await save.on.click({ currentTarget: save });
check('the wrong device: the reason is shown', /isn't a Philips/.test(said.at(-1)));
config = { enabled: false, built: false, error: 'Hue Sync isn\'t in this build of ZMM' };
reply = () => config; lan.loadLanSection('huesync'); await settle();
check('not in this build: it says so, and the switch is locked', sw.disabled && element('huesync_state').textContent.includes('isn\'t in this build'));

const settings = fs.readFileSync(path.join(REPO, 'static/js/settings.js'), 'utf8');
check('removing the tab switches it off', /onRemove: \(\) => setLanEnabled\('huesync', false\)/.test(settings));

console.log(fails.length ? `\n${fails.length} FAILED` : '\nall passed');
process.exit(fails.length ? 1 : 0);
