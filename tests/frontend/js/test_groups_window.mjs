// static/js/groups.js imported as shipped: the group window's controls start from what the
// members report, hold what was chosen until the group arrives, and go back when refused.
// Run: node tests/frontend/js/test_groups_window.mjs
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
function advance(ms) {
  t += ms;
  for (const [id, x] of [...timers].sort((a, b) => a[1].at - b[1].at)) if (x.at <= t && timers.delete(id)) x.fn();
}

globalThis.zmmLog = () => ({ log() {}, debug() {}, warn() {}, error() {}, info() {} });
globalThis.window = globalThis;
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.bootstrap = { Modal: class { show() {} } };
const toasts = [];
globalThis.toast = { error: m => toasts.push(m), success() {}, warning() {}, info() {} };
const listeners = {};
globalThis.addEventListener = (type, fn) => { listeners[type] = fn; };

const attrs = tag => Object.fromEntries([...tag.matchAll(/([\w-]+)="([^"]*)"/g)].map(m => [m[1], m[2]]));
const fake = a => ({ ...a, classList: { toggle(c, on) { this[c] = on; } }, value: a.value, dataset: { sliderKey: a['data-slider-key'], sliderTolerance: a['data-slider-tolerance'] }, textContent: '',
  isConnected: true, disabled: false, matches: () => a.type === 'range' });
/** The panel, with just the elements the window looks for made from the HTML it was given. */
const panel = {
  set innerHTML(html) {
    this.html = html;
    this.rows = [...html.matchAll(/<div data-group-slider="(\w+)">([\s\S]*?<input[^>]*>)/g)].map(([, kind, body]) => {
      const parts = { input: fake(attrs(body.slice(body.lastIndexOf('<input')))), '[data-group-value]': fake({}) };
      return { dataset: { groupSlider: kind }, querySelector: s => parts[s] };
    });
    this.ranges = [...html.matchAll(/<input type="range"[^>]*>/g)].map(m => attrs(m[0]));
    this.parts = Object.fromEntries(['on', 'off', 'power'].filter(k => html.includes(`data-group-${k}`)).map(k => [`[data-group-${k}]`, fake({})]));
    this.picker = html.includes('type="color"') ? Object.assign(fake({ value: '#ffffff' }), { dataset: {} }) : null;
  },
  querySelectorAll(s) { return s === '[data-group-slider]' ? this.rows : []; },
  querySelector(s) { return this.parts[s] ?? null; },
};
const others = new Map();
const handlers = {};
globalThis.document = {
  activeElement: null, addEventListener(type, fn, capture) { if (capture === true) handlers[type] = fn; },
  querySelector: () => null, querySelectorAll: () => [],
  createElement: () => ({ set textContent(v) { this.innerHTML = v; } }),
  getElementById(id) {
    if (id === 'groupControlPanel') return panel;
    if (id.startsWith('groupColorPicker_')) return panel.picker;
    if (!['groupControlTitle', 'groupInfoDisplay', 'groupMembersList'].includes(id)) return null;
    if (!others.has(id)) others.set(id, { innerHTML: '', textContent: '' });
    return others.get(id);
  },
};

const light = (ieee, st) => ({ ieee, friendly_name: ieee, capabilities: [{ id: 1, inputs: [{ id: 6 }] }], state: st });
const a = light('aa', { on: true, brightness: 20, color_temp: 370, hue: 0, saturation: 254 });
const b = light('bb', { on: false, brightness: 40 });
const blind = light('cc', { position: 30 });
const silent = light('dd', {});
const groups = [
  { id: 7, name: 'All', type: 'light', members: ['aa', 'bb'], capabilities: ['on_off', 'brightness', 'color_temp', 'color_xy'] },
  { id: 8, name: 'Blinds', type: 'cover', members: ['cc'], capabilities: ['position'] },
  { id: 9, name: 'New', type: 'light', members: ['dd'], capabilities: ['on_off', 'brightness'] },
].map(g => ({ ...g, devices: g.members.map(ieee => ({ ieee, name: ieee, model: 'M' })) }));

let posts = [], reply;
const done = (...ok) => ({ success: true, results: ok.map(([ieee, success]) => ({ ieee, success })) });
globalThis.fetch = async (url, opts) => {
  if (opts?.body) { posts.push(JSON.parse(opts.body)); const r = await reply; return { ok: true, status: 200, json: async () => r }; }
  return { ok: true, status: 200, json: async () => (url.includes('/api/groups') ? groups : url.includes('chamber') ? { chambers: [] } : []) };
};

const { state } = await load('state.js');
state.devices = [a, b, blind, silent]; state.deviceCache = {};
const { loadGroups } = await load('groups.js');
await loadGroups();

const row = kind => panel.rows.find(r => r.dataset.groupSlider === kind);
const value = kind => Number(row(kind)?.querySelector('input').value);
const label = kind => row(kind)?.querySelector('[data-group-value]').textContent;
const power = () => panel.querySelector('[data-group-power]')?.textContent;
const report = (dev, data) => {
  state.deviceCache[dev.ieee].state = { ...state.deviceCache[dev.ieee].state, ...data };
  listeners['zmm-device-updated']?.({ detail: { ieee: dev.ieee } });
};
/** Drag and let go, as the browser sends it, then the inline onchange. */
function drag(id, kind, to) {
  const el = row(kind).querySelector('input');
  handlers.pointerdown({ target: el, pointerId: 1, button: 0 });
  el.value = String(to);
  handlers.pointerup({ type: 'pointerup', target: el, pointerId: 1 });
  handlers.change({ target: el });
  return window.groupSliderSend(id, kind, String(to));
}

console.log('\n  what the window starts from');
await window.openGroupControl(7);
check('no slider starts at a fixed number', !panel.ranges.some(r => ['127', '250'].includes(r.value)), panel.ranges.map(r => r.value));
if (!panel.rows.length) { console.log('\n  FAILED: the window shows no group values'); process.exit(1); }
check('brightness is the members\' mean', value('bri') === 30 && label('bri') === '30%', [value('bri'), label('bri')]);
check('colour temperature is in kelvin', value('ct') === 2703 && label('ct') === '2703K', [value('ct'), label('ct')]);
check('the picker shows the reported colour', panel.picker.value === '#ff0000', panel.picker.value);
check('one member on: the group is on', power() === 'On' && panel.parts['[data-group-on]'].classList.active === true, power());
report(b, { brightness: 60 });
check('a report moves it while the window is open', value('bri') === 40, value('bri'));

console.log('\n  sliders');
reply = Promise.resolve(done(['aa', true], ['bb', true])); posts = [];
let sent = drag(7, 'bri', 80);
const seen = [[a, 45], [b, 65], [a, 70]].map(([d, v]) => { report(d, { brightness: v }); return value('bri'); });
check('a released slider is not moved back on the way', seen.every(v => v === 80), seen);
await sent;
check('one command, on the radio\'s 0-254 scale', JSON.stringify(posts) === '[{"brightness":203}]', posts);
report(a, { brightness: 80 }); report(b, { brightness: 80 }); report(b, { brightness: 20 });
check('then it follows the group', value('bri') === 50, value('bri'));
reply = Promise.resolve(done(['aa', false], ['bb', false]));
await drag(7, 'bri', 10);
check('refused by all, it goes back', value('bri') === 50, value('bri'));
reply = Promise.resolve({ error: 'no' }); await drag(7, 'bri', 10);
check('so does an error', value('bri') === 50, value('bri'));
reply = Promise.resolve(done(['aa', true], ['bb', true]));
drag(7, 'bri', 100); report(a, { brightness: 90 }); report(b, { brightness: 50 }); advance(5000);
check('a group that stops short shows its real level after 5 s', value('bri') === 70, value('bri'));
posts = []; await drag(7, 'ct', 5000);
check('colour temperature is sent in mireds', posts[0]?.color_temp === 200, posts);
posts = []; await drag(7, 'sat', 40);
check('saturation keeps the hue', JSON.stringify(posts[0]?.hs_color) === '[0,40]', posts);

console.log('\n  on and off');
let answer; reply = new Promise(r => { answer = r; });
sent = window.controlGroup(7, { state: 'OFF' });
check('shown before the reply', power() === 'Off' && panel.parts['[data-group-off]'].classList.active === true, power());
answer(done(['aa', true], ['bb', true])); await sent;
check('and kept after it', power() === 'Off', power());
reply = Promise.resolve(done(['aa', false], ['bb', false])); await window.controlGroup(7, { state: 'ON' });
check('refused by all, it goes back', power() === 'Off', power());
reply = Promise.resolve(done(['aa', false], ['bb', true])); await window.controlGroup(7, { state: 'ON' });
check('only the member that refused goes back', state.deviceCache.aa.state.on === false && state.deviceCache.bb.state.on === true, [a.state.on, b.state.on]);

console.log('\n  blinds');
reply = Promise.resolve(done(['cc', true])); posts = [];
await window.openGroupControl(8);
check('starts at the real position', value('pos') === 30, value('pos'));
await drag(8, 'pos', 100);
check('100 opens: sent as Zigbee\'s 0', posts[0]?.position === 0, posts);
window.controlGroup(8, { cover_state: 'CLOSE' });
const way = [25, 12].map(p => { report(blind, { position: p }); return value('pos'); });
check('Close holds 0 on the way', way.every(v => v === 0), way);
await window.controlGroup(8, { cover_state: 'STOP' });
check('Stop shows where it stopped', value('pos') === 12, value('pos'));

console.log('\n  nothing reported yet');
await window.openGroupControl(9);
check('a dash, not a number', label('bri') === '—' && power() === '—', [label('bri'), power()]);

console.log(fails.length ? `\n  ${fails.length} FAILED` : '\n  all passed');
process.exit(fails.length ? 1 : 0);
