// Sliders on Frames, Media, Blueair and LAN devices after a quick drag, and a
// blind after Open or Close: levels on the way never move them back. The shipped modules;
// holding one through redraws needs a real DOM (test_slider_hold.mjs, browser).
// Run: node tests/frontend/js/test_slider_screens.mjs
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

const timers = new Map();
let t = 0, seq = 0;
globalThis.setTimeout = (fn, ms = 0) => { timers.set(++seq, { at: t + ms, fn }); return seq; };
globalThis.clearTimeout = id => timers.delete(id);
globalThis.setInterval = () => 0;
function advance(ms) {
  t += ms;
  for (const [id, x] of [...timers].sort((a, b) => a[1].at - b[1].at)) if (x.at <= t && timers.delete(id)) x.fn();
}
const settle = () => new Promise(r => setImmediate(r));

globalThis.zmmLog = () => ({ log() {}, debug() {}, warn() {}, error() {}, info() {} });
globalThis.echarts = { graphic: { LinearGradient: function () {} }, registerTheme() {}, init() {} };
globalThis.window = globalThis;
globalThis.location = { origin: 'http://hub.test', protocol: 'http:', host: 'hub.test' };
const listeners = {};
globalThis.addEventListener = (type, fn) => { listeners[type] = fn; };
globalThis.removeEventListener = () => {};
globalThis.requestAnimationFrame = () => {};
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.sessionStorage = globalThis.localStorage;
globalThis.CSS = { escape: s => s };
const toasts = [];
globalThis.toast = { error: m => toasts.push(m), success() {}, warning() {}, info() {} };
globalThis.bootstrap = { Modal: { getOrCreateInstance: () => ({ show() {} }) }, Tab: function () {} };

const els = new Map();
function element(id) {
  if (!els.has(id)) {
    els.set(id, { id, innerHTML: '', textContent: '', dataset: {}, style: {}, classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
      contains: () => false, addEventListener() {}, setAttribute() {}, appendChild() {}, querySelector: () => null, querySelectorAll: () => [] });
  }
  return els.get(id);
}
const cellEls = { '.frame-cell[data-ieee="aa"]': element('cell'), '.frame-cell[data-group-id="7"]': element('group') };
const handlers = {};
const known = ['framesGrid', 'capModal', 'capModalBody', 'mediaPlayers', 'mediaTabs', 'mediaGroupPane'];
globalThis.document = {
  hidden: false, activeElement: null, body: element('body'),
  addEventListener(type, fn, capture) { if (capture === true) handlers[type] = fn; },
  getElementById: id => (known.includes(id) ? element(id) : null),
  querySelector: sel => (sel === '#capModalBody #bamRefresh' ? {} : null),
  querySelectorAll: sel => (cellEls[sel] ? [cellEls[sel]] : []),
  createElement: () => element(`new${++seq}`),
};

let reply = {}, posts = [], gets = [];
globalThis.fetch = async (url, opts) => {
  if (opts?.body) posts.push([url, JSON.parse(opts.body)]); else gets.push(url);
  const body = typeof reply === 'function' ? reply(url, opts) : reply;
  return { ok: true, status: 200, json: async () => structuredClone(body) };
};

const { state } = await load('state.js');
const frames = await load('frames.js');
const media = await load('media.js');
const blueair = await load('modal/blueair-modal.js');
const { openLanDeviceModal } = await load('modal/lan-device-modal.js');

/** { value, tolerance, label } of the slider with `key`, as last drawn into `id`. */
function drawn(id, key) {
  const html = element(id).innerHTML;
  const at = html.indexOf(`data-slider-key="${key}"`);
  if (at < 0) return null;
  const tag = html.slice(html.lastIndexOf('<input', at), html.indexOf('>', html.indexOf('data-slider-tolerance', at)));
  return { value: Number(tag.match(/ value="([^"]*)"/)[1]), tolerance: Number(tag.match(/tolerance="(\d+)"/)[1]) };
}
/** The gesture as the browser sends it, up to but not including the inline onchange. */
function drag(id, key, to) {
  const d = drawn(id, key);
  const el = { dataset: { sliderKey: key, sliderTolerance: String(d.tolerance) }, value: String(d.value), matches: () => true, isConnected: true };
  handlers.pointerdown({ target: el, pointerId: 1, button: 0 });
  el.value = String(to);
  handlers.pointerup({ type: 'pointerup', target: el, pointerId: 1 });
  handlers.change({ target: el });
}
const steady = (list, v) => list.every(x => x === v);

console.log('\n  Frames');
const cell = { ieee: 'aa', name: 'Lamp', kind: 'light', available: true, endpoints: [{ id: 1, features: ['toggle', 'brightness', 'color_temp', 'position'] }] };
const group = { is_group: true, group_id: 7, ieee: 'g7', name: 'All', kind: 'light', available: true, features: ['brightness'], members: ['aa'] };
const lamp = { ieee: 'aa', available: true, capabilities: [{ id: 1, inputs: [{ id: 6 }] }], state: { on_1: true, brightness_1: 30, color_temp_1: 370, position: 30 } };
state.deviceCache = { aa: lamp }; state.devices = [lamp];
reply = { success: true, split: 'chamber', groups: [{ key: 'l', label: 'L', cells: [cell, group] }] };
await frames.loadFrame();
const report = (id, key, data) => { state.deviceCache.aa.state = { ...state.deviceCache.aa.state, ...data }; frames.framesHandleDeviceUpdate('aa'); return drawn(id, key).value; };
frames.framesHandleDeviceUpdate('aa');
const BRI = 'frame:aa|bri|1';
check('the slider starts at the device\'s level', drawn('cell', BRI)?.value === 30, element('cell').innerHTML.slice(0, 400));
let answer; globalThis.sendCommand = () => new Promise(r => { answer = r; });
drag('cell', BRI, 80);
let sent = frames.frameCommand('aa', 'brightness', '80', 1);
let seen = [30, 41, 55, 68, 77].map(b => report('cell', BRI, { brightness_1: b, brightness: b }));
check('a quick drag: no level on the way moves it', steady(seen, 80), seen);
answer({ success: true }); await sent;
check('nor does the reply', drawn('cell', BRI).value === 80);
check('it lands where the device does, and follows it again', report('cell', BRI, { brightness_1: 79 }) === 79 && report('cell', BRI, { brightness_1: 20 }) === 20);
seen = [];
for (const v of [60, 25, 90]) { drag('cell', BRI, v); frames.frameCommand('aa', 'brightness', v, 1); seen.push(report('cell', BRI, { brightness_1: v - 15 }) === v); }
check('three quick drags: each shows the newest', seen.every(Boolean), seen);
advance(5000);
check('a device that stops short shows its real level after 5 s', drawn('cell', BRI).value === 75, drawn('cell', BRI));
drag('cell', BRI, 10); sent = frames.frameCommand('aa', 'brightness', '10', 1);
answer({ success: false }); await sent;
check('a refused command goes back at once', drawn('cell', BRI).value === 75, drawn('cell', BRI));
const CT = 'frame:aa|ct|1';
drag('cell', CT, 5000); report('cell', CT, { color_temp_1: 300 });
check('colour temperature arrives within 100 K', report('cell', CT, { color_temp_1: 203 }) === Math.round(1e6 / 203), drawn('cell', CT));
const POS = 'frame:aa|pos|1';
drag('cell', POS, 100); report('cell', POS, { position: 35 });
frames.frameCommand('aa', 'stop', null, 1);
check('Stop lets a blind\'s slider go', drawn('cell', POS).value === 35, drawn('cell', POS));
const GRP = 'frame:g7|bri';
report('group', GRP, { brightness_1: 30, brightness: 30 });
drag('group', GRP, 90);
reply = { success: true }; await frames.frameGroupCommand(7, 'brightness', 90);
seen = [40, 60, 80].map(b => report('group', GRP, { brightness_1: b }));
check('a group\'s slider holds too', steady(seen, 90), seen);
reply = { error: 'no' }; await frames.frameGroupCommand(7, 'brightness', 90);
check('and goes back when refused', drawn('group', GRP).value === 80, drawn('group', GRP));

console.log('\n  Media volume');
const player = (id, volume, st = 'idle') => ({ player_id: id, name: id, provider: 'cast', available: true, state: st, volume, group_members: [] });
media.initMedia();
const push = (...p) => window.handleMediaState({ players: p });
const VOL = 'media:vol:x:';
push(player('x', 0.3));
check('drawn from the speaker', drawn('mediaGroupPane', VOL)?.value === 30, element('mediaGroupPane').innerHTML.slice(0, 300));
drag('mediaGroupPane', VOL, 80); reply = { success: true };
sent = window.mediaSetVolume('x', '80');
seen = [0.3, 0.45, 0.6].map(v => { push(player('x', v)); return drawn('mediaGroupPane', VOL).value; });
check('a quick drag is not moved back', steady(seen, 80), seen);
await sent; advance(5000);
check('with no new poll in 5 s, it stays at the level the speaker accepted', drawn('mediaGroupPane', VOL).value === 80, drawn('mediaGroupPane', VOL));
drag('mediaGroupPane', VOL, 10); reply = { success: false, error: 'no' };
await window.mediaSetVolume('x', '10');
check('refused, it goes back', drawn('mediaGroupPane', VOL).value === 80, drawn('mediaGroupPane', VOL));
document.activeElement = { type: 'range', dataset: {} };
const before = element('mediaGroupPane').innerHTML; push(player('x', 0.5));
check('a seek or EQ slider in use still stops the redraw', element('mediaGroupPane').innerHTML === before);
document.activeElement = null;

console.log('\n  Blueair');
const air = (fan, more = {}) => ({ success: true, status: { id: 'b1', name: 'Air', model: 'M', power: true, fan_speed_pct: fan, brightness: 20, auto: true,
  capabilities: { power: true, fan_speed: true, brightness: true, auto: true }, ...more } });
reply = air(20); await blueair.openBlueairModal('b1'); await settle();
const FAN = 'ba:b1:fan';
check('drawn from the purifier', drawn('capModalBody', FAN)?.value === 20, element('capModalBody').innerHTML.slice(0, 300));
drag('capModalBody', FAN, 90); posts = []; reply = air(20);
window.blueairFan('90'); await settle();
check('the late cloud answer does not move it back', drawn('capModalBody', FAN).value === 90, drawn('capModalBody', FAN));
check('auto goes off with a manual speed', posts[0]?.[1].auto === false && posts[0][1].fan_speed_pct === 90, posts);
gets = []; reply = air(90); advance(5000); await settle();
check('after 5 s the purifier is asked again', gets.length === 1 && drawn('capModalBody', FAN).value === 90, gets);
drag('capModalBody', FAN, 10); reply = url => (url.endsWith('/control') ? { success: false, error: 'no' } : air(90));
window.blueairFan('10'); await settle(); await settle();
check('refused, it goes back', drawn('capModalBody', FAN).value === 90, drawn('capModalBody', FAN));

console.log('\n  LAN devices');
const esp = { ieee: 'esp:1', friendly_name: 'Strip', manufacturer: 'E', available: true, state: { on: true, level: 30, color_temp: 250 },
  controls: [{ command: 'brightness', label: 'Brightness', type: 'slider', min: 0, max: 100, endpoint_id: 1 },
    { command: 'color_temp', label: 'Colour temperature', type: 'slider', min: 2000, max: 6500, endpoint_id: 1 }] };
state.devices = [esp]; openLanDeviceModal('esp:1');
const LB = 'lan:esp:1:brightness:1';
check('colour temperature shows the real value, not the minimum', drawn('capModalBody', 'lan:esp:1:color_temp:1')?.value === 4000, drawn('capModalBody', 'lan:esp:1:color_temp:1'));
const lan = level => { esp.state = { ...esp.state, level }; listeners['zmm-device-updated']({ detail: { ieee: 'esp:1' } }); return drawn('capModalBody', LB).value; };
drag('capModalBody', LB, 80); reply = { success: true };
window.lanSliderSend({ dataset: { cmd: 'brightness', ep: '1' }, value: '80' });
seen = [30, 50, 70].map(lan);
check('a quick drag is not moved back', steady(seen, 80), seen);
check('and then follows the device', lan(80) === 80 && lan(15) === 15);
drag('capModalBody', LB, 60); reply = { success: false, error: 'no' };
window.lanSliderSend({ dataset: { cmd: 'brightness', ep: '1' }, value: '60' }); await settle(); await settle();
check('refused, it goes back', drawn('capModalBody', LB).value === 15, drawn('capModalBody', LB));

console.log('\n  Open, Close and Stop on a blind');
state.devices = [lamp];
lamp.capability_list = ['cover'];
const echo = pos => report('cell', POS, { position: pos });
globalThis.sendCommand = async () => ({ success: true });
advance(5000); echo(0);
sent = frames.frameCommand('aa', 'open', null, 1);
check('Frames: Open shows 100 at once', drawn('cell', POS).value === 100, drawn('cell', POS));
seen = [100, 0, 20, 45, 80].map(echo); await sent;
check('and stays there while the blind travels', steady(seen, 100), seen);
check('then follows the blind', echo(100) === 100 && echo(60) === 60, drawn('cell', POS));
frames.frameCommand('aa', 'close', null, 1); echo(0); echo(40);
check('Close holds 0', drawn('cell', POS).value === 0, drawn('cell', POS));
frames.frameCommand('aa', 'stop', null, 1);
check('Stop shows where it stopped', drawn('cell', POS).value === 40, drawn('cell', POS));
globalThis.sendCommand = async () => ({ success: false });
await frames.frameCommand('aa', 'open', null, 1);
check('refused, it shows the real position', drawn('cell', POS).value === 40, drawn('cell', POS));

group.features = ['open', 'close', 'position'];
reply = { success: true, split: 'chamber', groups: [{ key: 'l', label: 'L', cells: [cell, group] }] };
await frames.loadFrame();
const GPOS = 'frame:g7|pos';
reply = { success: true };
report('group', GPOS, { position: 0 }); sent = frames.frameGroupCommand(7, 'open');
seen = [0, 30, 70].map(p => report('group', GPOS, { position: p })); await sent;
check('a group of blinds holds too', steady(seen, 100), seen);
reply = { error: 'no' }; await frames.frameGroupCommand(7, 'close');
check('and goes back when refused', drawn('group', GPOS).value === 70, drawn('group', GPOS));

console.log('\n  A group\'s On and Off in Frames');
group.features = ['toggle'];
reply = { success: true, split: 'chamber', groups: [{ key: 'l', label: 'L', cells: [cell, group] }] };
await frames.loadFrame();
const pressed = () => /aria-pressed="true"/.test(element('group').innerHTML);
report('cell', POS, { on_1: true, on: true, state_1: 'ON', state: 'ON' });
const results = success => ({ success: true, results: [{ ieee: 'aa', success }] });
reply = results(true); sent = frames.frameGroupCommand(7, 'toggle', false);
check('Off shows before the reply', !pressed()); await sent;
check('and stays', !pressed());
reply = results(false); toasts.length = 0; await frames.frameGroupCommand(7, 'toggle', true);
check('refused by every light, it goes back and says so', !pressed() && toasts.length === 1, toasts);

const shutter = { ieee: 'esp:2', friendly_name: 'Shutter', manufacturer: 'E', available: true, state: { position: 10 },
  controls: [{ command: 'open', label: 'Open', type: 'button', endpoint_id: 1 }, { command: 'position', label: 'Position', type: 'slider', min: 0, max: 100, endpoint_id: 1 }] };
let click;
element('capModalBody').querySelectorAll = sel => (sel === '.lan-cmd' ? [{ dataset: { cmd: 'open', ep: '1' }, addEventListener: (_, fn) => { click = fn; } }] : []);
state.devices = [shutter]; openLanDeviceModal('esp:2');
const LP = 'lan:esp:2:position:1';
const lanPos = p => { shutter.state = { position: p }; listeners['zmm-device-updated']({ detail: { ieee: 'esp:2' } }); return drawn('capModalBody', LP).value; };
reply = { success: true }; sent = click();
seen = [10, 35, 70].map(lanPos); await sent;
check('a LAN blind holds too', steady(seen, 100), seen);

const badges = element('badges');
const row = { dataset: { ieee: 'aa' }, querySelector: sel => (sel === 'td.device-status-badges' ? badges : null) };
known.push('deviceTableBody'); element('deviceTableBody').querySelectorAll = () => [row];
globalThis.MutationObserver = class { observe() {} };
globalThis.state = state; state.devices = [lamp];
const plain = document.querySelector;
document.querySelector = sel => (sel === 'tr[data-ieee="aa"]' ? row : plain(sel));
(0, eval)(fs.readFileSync(path.join(REPO, 'static/js/device-status.js'), 'utf8'));
const actions = await load('actions.js');
const listed = data => { Object.assign(state.deviceCache.aa.state, data); row.dataset.enhanced = 'false'; globalThis._enhanceDeviceTable(); return badges.innerHTML.match(/title="Cover: ([^"]*)"/)?.[1]; };
listed({ position: 0, is_open: false, is_closed: true });
reply = { success: true }; sent = actions.sendCommand('aa', 'open');
seen = [100, 0, 20, 60].map(p => listed({ position: p, is_closed: p === 0 })); await sent;
check('the device list holds OPEN', steady(seen, 'OPEN'), seen);
await actions.sendCommand('aa', 'stop');
check('Stop shows the real position there', badges.innerHTML.includes('Cover: 60%'), badges.innerHTML);
await actions.sendCommand('aa', 'close'); listed({ position: 50 }); listed({ position: 40 }); advance(5000);
check('a blind that stops short shows its real position after 5 s', badges.innerHTML.includes('Cover: 40%'), badges.innerHTML);

console.log(fails.length ? `\n  ${fails.length} FAILED` : '\n  all passed');
process.exit(fails.length ? 1 : 0);
