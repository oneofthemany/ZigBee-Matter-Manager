// Devices show their real state without a reload: a connection that died without
// closing is replaced (ws-liveness.js, websocket.js), and a refetch reaches an
// open device modal (devices.js). The shipped modules, on a fake clock.
// Run: node tests/frontend/js/test_live_state.mjs
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');
const load = f => import(pathToFileURL(path.join(REPO, 'static/js', f)));

const fails = [];
function check(name, cond, extra) {
  console.log((cond ? '    ok   ' : '    FAIL ') + name + (cond ? '' : '  <- ' + JSON.stringify(extra)));
  if (!cond) fails.push(name);
}

// A clock the test moves: timers run in order, at their own time.
let t = 0, seq = 0;
const timers = new Map();
const realTimeout = globalThis.setTimeout;
const addTimer = (fn, ms = 0, every = 0) => { timers.set(++seq, { at: t + ms, fn, every }); return seq; };
function advance(ms) {
  const end = t + ms;
  for (;;) {
    const next = [...timers].filter(([, x]) => x.at <= end).sort((a, b) => a[1].at - b[1].at || a[0] - b[0])[0];
    if (!next) break;
    const [id, x] = next;
    t = x.at;
    if (x.every) x.at += x.every; else timers.delete(id);
    x.fn();
  }
  t = end;
}
const settle = () => new Promise(r => realTimeout(r, 5));
globalThis.setTimeout = (fn, ms) => addTimer(fn, ms);
globalThis.setInterval = (fn, ms) => addTimer(fn, ms, ms);
globalThis.clearTimeout = globalThis.clearInterval = id => timers.delete(id);
Date.now = () => t;

const errors = [];
globalThis.zmmLog = () => ({ log() {}, debug() {}, warn() {}, error(...a) { errors.push(a.map(String).join(' ')); }, info() {} });
globalThis.echarts = { graphic: { LinearGradient: function () {} }, registerTheme() {}, init() {} };
globalThis.bootstrap = { Modal: function () {}, Tab: function () {} };
globalThis.window = globalThis;
const winEvents = [];
globalThis.addEventListener = () => {};
globalThis.dispatchEvent = e => { winEvents.push(e); return true; };
globalThis.location = { protocol: 'http:', host: 'hub', hash: '', reload() {} };
globalThis.sessionStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.localStorage = globalThis.sessionStorage;

const docEvents = {};
let els = {};
let slider = null;
globalThis.document = {
  hidden: false,
  addEventListener(type, fn) { (docEvents[type] ??= []).push(fn); },
  querySelector: q => (q.includes('range') ? slider : null), querySelectorAll: () => [],
  getElementById: id => els[id] ?? null,
  createElement: () => ({ style: {}, classList: { add() {}, remove() {} }, set textContent(v) { this.innerHTML = String(v); }, appendChild() {} }),
};
const setHidden = h => { document.hidden = h; for (const f of docEvents.visibilitychange || []) f(); };

let payload = [], release = null;
globalThis.fetch = async url => {
  if (url === '/api/devices' && release) await release;
  return { ok: true, json: async () => structuredClone(url === '/api/devices' ? payload : {}) };
};

const { socketLiveness } = await load('ws-liveness.js');

console.log('\n  a dead connection');
{
  // Dying at every half second of two ticks.
  const waits = [];
  for (let died = 0; died <= 20000; died += 500) {
    timers.clear(); t = 0;
    let replaced = null;
    const live = socketLiveness(() => { if (t < died) addTimer(() => live.heard(), 50); },
      () => { replaced ??= t; });
    addTimer(() => live.tick(), 10000, 10000);
    advance(died + 60000);
    waits.push(replaced === null ? Infinity : replaced - died);
  }
  check('is replaced within 20 s, whenever it dies', Math.max(...waits) <= 20000 && Math.min(...waits) >= 0,
    [Math.min(...waits), Math.max(...waits)]);

  let replaced = 0;
  for (const slow of [0, 3000, 7000]) {
    timers.clear(); t = 0;
    const live = socketLiveness(() => addTimer(() => live.heard(), slow), () => replaced++);
    addTimer(() => live.tick(), 10000, 10000);
    advance(300000);
  }
  check('a live one that answers late is kept', replaced === 0, replaced);

  timers.clear(); t = 0;
  let at = null;
  const dead = socketLiveness(() => {}, () => { at ??= t; });
  dead.shown(); advance(5000);
  check('shown again: replaced after 3 s', at === 3000, at);

  timers.clear(); t = 0; at = null;
  const alive = socketLiveness(() => addTimer(() => alive.heard(), 200), () => { at ??= t; });
  alive.shown(); advance(5000);
  check('shown again: a live one is kept', at === null, at);
}

// The dashboard's own socket.
timers.clear(); t = 0;
const sockets = [];
let answering = true;
globalThis.WebSocket = class {
  static OPEN = 1; static CLOSED = 3;
  constructor() {
    this.readyState = 0; sockets.push(this);
    addTimer(() => { this.readyState = 1; this.onopen?.(); }, 100);
  }
  send(m) {
    if (JSON.parse(m).type === 'ping' && answering) addTimer(() => this.onmessage?.({ data: '{"type":"pong"}' }), 20);
  }
  close() { this.closed = true; }
};
let signedIn = true;
globalThis.zmmAuth = { whoami: () => signedIn, onChange() {} };
const { initWS } = await load('websocket.js');
const { state } = await load('state.js');
const { fetchAllDevices, handleDeviceUpdate } = await load('devices.js');

initWS(); advance(120000); await settle();
check('the dashboard keeps a socket that answers', sockets.length === 1, sockets.length);
answering = false; advance(20000);
check('and replaces one that stopped answering', sockets.length === 2 && sockets[0].closed && state.socket === sockets[1],
  sockets.length);
answering = true; advance(60000);
check('once, not again and again', sockets.length === 2, sockets.length);
sockets[1].readyState = 3; sockets[1].onclose(); advance(3500);
check('a socket that does close is still reconnected', sockets.length === 3 && state.socket === sockets[2], sockets.length);
answering = false; document.hidden = true; advance(120000);
check('a hidden page leaves it be', sockets.length === 3, sockets.length);
setHidden(false); advance(3000);
check('and checks as soon as it is shown', sockets.length === 4, sockets.length);
advance(200); signedIn = false; advance(120000);
check('signed out, it does not reconnect', sockets.length === 4, sockets.length);
timers.clear(); await settle();

console.log('\n  an open device modal');
const dev = on => ({ ieee: 'aa', type: 'Router', friendly_name: 'Lamp', manufacturer: 'X', model: 'Y',
  capabilities: [{ id: 1, inputs: [{ id: 6, name: 'on_off' }, { id: 8, name: 'level' }], outputs: [] }],
  state: { on, state: on ? 'ON' : 'OFF', brightness: 40 }, available: true });
let draws = [];
const control = { set innerHTML(v) { draws.push(v); }, get innerHTML() { return draws.at(-1) ?? ''; } };
let shown = true;
els = { 'tab-control': control, capModal: { classList: { contains: () => shown } } };
const refetch = async d => { payload = [d]; await fetchAllDevices(); };

state.currentDeviceIeee = 'aa';
await refetch(dev(false));
draws = []; winEvents.length = 0; errors.length = 0;
await refetch(dev(true));
check('is redrawn when a refetch finds a new state', draws.length === 1, [draws.length, errors]);
check('and so are the modals that listen for updates', winEvents.some(e => e.type === 'zmm-device-updated' && e.detail.ieee === 'aa'));
draws = [];
await refetch(dev(true));
check('nothing is redrawn when nothing changed', draws.length === 0, draws.length);
state.controlInteractionActive = true; slider = {};
await refetch(dev(false));
check('a slider being held is left alone', draws.length === 0, draws.length);
state.controlInteractionActive = false; slider = null;
shown = false;
await refetch(dev(true));
check('a closed modal is not drawn', draws.length === 0, draws.length);
shown = true;

let go; release = new Promise(r => { go = r; });
payload = [dev(false)];
const pending = fetchAllDevices();
handleDeviceUpdate({ ieee: 'aa', data: { on: true, state: 'ON' } });
go(); await pending; release = null;
check('an update that lands during a refetch is not undone by its older answer',
  state.deviceCache.aa.state.on === true && state.devices[0].state.state === 'ON', state.deviceCache.aa.state);
check('no errors were logged', errors.length === 0, errors);

console.log(fails.length ? `\n  ${fails.length} FAILED` : '\n  all passed');
process.exit(fails.length ? 1 : 0);
