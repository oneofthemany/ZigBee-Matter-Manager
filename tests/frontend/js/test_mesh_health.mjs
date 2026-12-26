// static/js/mesh-health.js imported as shipped: the device modal's Mesh card, the
// mesh view's Mesh health tab, and the switched toggle (docs/mesh-health.md §3-6).
// Run: node tests/frontend/js/test_mesh_health.mjs
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');

const fails = [];
function check(name, cond, extra) {
  console.log((cond ? '    ok   ' : '    FAIL ') + name + (cond ? '' : '  <- ' + JSON.stringify(extra)));
  if (!cond) fails.push(name);
}

globalThis.zmmLog = () => ({ log() {}, debug() {}, warn() {}, error() {}, info() {} });
globalThis.window = globalThis;
let host = null;
globalThis.document = {
  addEventListener() {}, querySelector: () => null, querySelectorAll: () => [],
  getElementById: id => (id === 'meshHealthBody' ? host : null),
};
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
const errors = [];
globalThis.toast = { error: m => errors.push(m) };

const load = p => import(pathToFileURL(path.join(REPO, p)));
const { meshCardHtml, meshHealthHtml, setSwitched, loadMeshHealth } = await load('static/js/mesh-health.js');
const { state } = await load('static/js/state.js');
const { renderOverviewTab } = await load('static/js/modal/overview.js');

const R = 'bb:01', S = 'aa:01';
const weak = { ieee: R, name: 'Lamp <b>', lqi: 40, switched: true, silent: true, weak: true,
  reasons: ['switched', 'weak_link'], advice: ['Keep it powered', 'Move it closer'] };

console.log('\n  the device modal card');
const sensor = meshCardHtml({ ieee: S, mesh: { lost: true, parent: weak } });
check('names the parent, its LQI and every piece of advice',
  ['Lamp', 'LQI 40', 'Keep it powered', 'Move it closer', 'Not responding', 'Dropped off'].every(t => sensor.includes(t)), sensor);
check('a name is escaped', !sensor.includes('<b>') && sensor.includes('&lt;b&gt;'), sensor);
check('a sensor has no switched toggle', !sensor.includes('data-mesh-switched'));
const router = meshCardHtml({ ieee: R, mesh: { router: true, switched: true, silent: false, children: [{ ieee: S, name: 'Door' }] } });
check('a router has one, on, and lists what is below it',
  /data-mesh-switched="bb:01" checked/.test(router) && router.includes('Door'), router);
check('the toggle has no name, so Apply Settings never sends it', !/<input[^>]*\sname=/.test(router), router);
check('no card without anything to say',
  [undefined, null, { lost: false }, { lost: false, parent: null }].every(mesh => meshCardHtml({ ieee: S, mesh }) === ''));
const overview = renderOverviewTab({ ieee: R, type: 'Router', state: {}, mesh: { router: true, children: [] } });
check('the Overview shows it among the readings, which refresh while the form is in use',
  overview.includes('data-mesh-card') && overview.indexOf('data-ov-readings') < overview.indexOf('data-mesh-card')
  && overview.indexOf('data-mesh-card') < overview.indexOf('fa-sliders-h'));

console.log('\n  the Mesh health tab');
const health = { success: true, window: { ieee: S, until: 2, targets: [R] },
  lost: [{ ieee: S, name: 'Door', last_seen: 1 }], weak: [{ ieee: S, name: 'Door', parent: weak }],
  routers: [{ ieee: R, name: 'Lamp', silent: true, switched: false, children: [] }],
  rescues: [{ ieee: S, name: 'Door', start: 1, back: false, removed: ['x'], ended_by: null }] };
const html = meshHealthHtml(health);
check('shows lost, weak, routers, rescues and the open window',
  ['Dropped off', 'Weak parents', 'Routers', 'Recent rescues', 'Still lost', '1 unknown device(s) removed', 'Joining is open']
    .every(t => html.includes(t)), html);
check('no table, so it fits a phone', !html.includes('<table'));
check('an empty mesh reads as fine, not blank',
  meshHealthHtml({ success: true, window: null, lost: [], weak: [], routers: [], rescues: [] }).includes('heard on time'));
check('a hub with no network says why', meshHealthHtml({ success: false, error: 'not yet started' }).includes('not yet started'));

console.log('\n  the switched toggle');
let calls = [], reply = { ok: true, body: { success: true, mesh: { router: true, switched: true, children: [] } } };
globalThis.fetch = async (url, opt) => {
  calls.push([url, opt?.body && JSON.parse(opt.body)]);
  return { ok: reply.ok, status: reply.ok ? 200 : 403, json: async () => reply.body };
};
state.devices = [{ ieee: R, mesh: { switched: false } }];
state.deviceCache = { [R]: state.devices[0] };
const input = on => ({ dataset: { meshSwitched: R }, checked: on, disabled: false, blur() {} });
let el = input(true);
await setSwitched(el);
check('posts the mark', JSON.stringify(calls[0]) === JSON.stringify(['/api/network/mesh-health/switched', { ieee: R, switched: true }]), calls);
check('and the open modal keeps it over the next redraw', state.devices[0].mesh.switched === true && !el.disabled, state.devices[0]);
reply = { ok: false, body: { detail: 'Not allowed' } };
el = input(false);
await setSwitched(el);
check('a refusal puts it back and says why', el.checked === true && !el.disabled && errors[0]?.includes('Not allowed'), errors);

host = { innerHTML: 'in use', querySelector: () => ({}) };
reply = { ok: true, body: health };
await loadMeshHealth();
check('a refresh never replaces a toggle in use', host.innerHTML === 'in use');
host = { innerHTML: '', querySelector: () => null };
await loadMeshHealth();
check('otherwise it draws', host.innerHTML.includes('Dropped off'));

if (fails.length) { console.log(`\n${fails.length} failed`); process.exit(1); }
console.log('\nall passed');
