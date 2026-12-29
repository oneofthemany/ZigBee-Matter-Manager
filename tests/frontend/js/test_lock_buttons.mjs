// Lock buttons without security:write: the state still shows, the buttons are
// disabled and the reason is on the page. The shipped control tab and Nuki window.
// Run: node tests/frontend/js/test_lock_buttons.mjs
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');
const load = f => import(pathToFileURL(path.join(REPO, 'static/js', f)));
const fails = [];
function check(name, cond, extra) {
  console.log((cond ? '    ok   ' : '    FAIL ') + name + (cond ? '' : '  <- ' + JSON.stringify(extra)));
  if (!cond) fails.push(name);
}

globalThis.zmmLog = () => ({ log() {}, debug() {}, warn() {}, error(...a) { console.log(...a); }, info() {} });
globalThis.window = globalThis;
globalThis.location = { origin: 'http://hub.test', protocol: 'http:', host: 'hub.test' };
globalThis.addEventListener = () => {};
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.sessionStorage = globalThis.localStorage;
globalThis.bootstrap = { Modal: { getOrCreateInstance: () => ({ show() {} }) } };
const els = new Map();
function element(id) {
  if (!els.has(id)) {
    els.set(id, { id, innerHTML: '', dataset: {}, style: {}, classList: { add() {}, remove() {}, toggle() {} },
      addEventListener() {}, setAttribute() {}, appendChild() {}, querySelector: () => null, querySelectorAll: () => [] });
  }
  return els.get(id);
}
const known = ['capModal', 'capModalBody', 'nukiModalShell', 'nukiCtlPane'];
globalThis.document = {
  hidden: false, body: element('body'), addEventListener() {}, querySelector: () => null, querySelectorAll: () => [],
  getElementById: id => (known.includes(id) ? element(id) : null), createElement: () => element('new'),
};
globalThis.fetch = async () => ({ ok: true, status: 200, json: async () => ({ success: true, age_sec: 0, locks: [
  { id: 'bridge:42', nuki_id: 42, name: 'Front', via: 'bridge', state_name: 'locked', available: true }] }) });

let scopes = [];
globalThis.zmmAuth = { whoami: () => ({}), hasScope: s => scopes.includes(s) };

const { renderControlTab } = await load('modal/control.js');
const { openNukiModal } = await load('modal/nuki-modal.js');
const { NO_LOCK_ACCESS } = await load('utils.js');

const tags = (html, re) => (html.match(/<button[^>]*>/g) || []).filter(t => re.test(t));
const off = t => /\sdisabled[\s>]/.test(t);
const lock = { ieee: 'matter_1', state: { locked: true }, capabilities: ['lock'] };

async function drawn() {
  await openNukiModal('bridge:42');
  return { 'control tab': [renderControlTab(lock), /sendCommand/, 3],
           'Nuki window': [element('nukiCtlPane').innerHTML, /nukiModalAction/, 4] };
}

scopes = ['device:write'];
for (const [name, [html, re, count]] of Object.entries(await drawn())) {
  const b = tags(html, re);
  check(`${name}, no permission: every lock button is disabled`, b.length === count && b.every(off), b);
  check(`${name}, no permission: the state still shows`, />locked</.test(html), html);
  check(`${name}, no permission: the reason is written out`, html.includes(NO_LOCK_ACCESS));
}
scopes = ['security:write'];
for (const [name, [html, re, count]] of Object.entries(await drawn())) {
  const b = tags(html, re);
  check(`${name}, with permission: every lock button works`, b.length === count && !b.some(off), b);
  check(`${name}, with permission: no notice`, !html.includes(NO_LOCK_ACCESS));
}

console.log(fails.length ? `\n${fails.length} failed` : '\nall passed');
process.exit(fails.length ? 1 : 0);
