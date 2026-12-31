// A blind's icon in the device list's Status column and the control tab's
// heading. Every icon used must be in the Font Awesome file the app ships: one
// that isn't draws nothing.
// Run: node tests/frontend/js/test_cover_icon.mjs
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');
const read = f => fs.readFileSync(path.join(REPO, f), 'utf8');
const fails = [];
function check(name, cond, extra) {
  console.log((cond ? '    ok   ' : '    FAIL ') + name + (cond ? '' : '  <- ' + JSON.stringify(extra)));
  if (!cond) fails.push(name);
}

const cell = { innerHTML: '' };
const row = { dataset: { ieee: 'aa' }, querySelector: sel => (sel === 'td.device-status-badges' ? cell : null) };
const table = { querySelectorAll: () => [row] };
globalThis.zmmLog = () => ({ log() {}, debug() {}, warn() {}, error(...a) { console.log(...a); }, info() {} });
globalThis.window = globalThis;
globalThis.location = { origin: 'http://hub.test', protocol: 'http:', host: 'hub.test' };
globalThis.addEventListener = () => {};
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.MutationObserver = class { observe() {} };
globalThis.document = { hidden: false, readyState: 'complete', addEventListener() {}, querySelector: () => null,
  querySelectorAll: () => [], getElementById: id => (id === 'deviceTableBody' ? table : null) };
globalThis.state = { deviceCache: {} };
(0, eval)(read('static/js/device-status.js'));
const { renderControlTab } = await import(pathToFileURL(path.join(REPO, 'static/js/modal/control.js')));

function listed(reading) {
  globalThis.state.deviceCache.aa = { ieee: 'aa', capability_list: ['window_covering'], state: reading };
  row.dataset.enhanced = 'false';
  globalThis._enhanceDeviceTable();
  return cell.innerHTML;
}
const icon = html => html.match(/<i class="fas (fa-[\w-]+)"/)?.[1];
const text = html => html.replace(/<[^>]*>/g, '').replace(/\s+/g, ' ').trim();
const css = read('static/vendor/fontawesome/css/all.min.css');
const shipped = name => new RegExp(`\\.${name}(?=[:,{])`).test(css);

const SLATS = 'fa-align-justify';
for (const [name, reading, wantIcon, wantText] of [
  ['closed, as reported', { position: 0, is_closed: true }, SLATS, 'OnlineCLOSED 0%'],
  ['closed, by position alone', { position: 0 }, SLATS, 'OnlineCLOSED 0%'],
  ['closed, no position', { is_closed: true }, SLATS, 'OnlineCLOSED'],
  ['open', { position: 100, is_open: true }, 'fa-window-maximize', 'OnlineOPEN 100%'],
  ['partly open', { position: 40 }, 'fa-arrows-alt-v', 'Online40%'],
  ['closed with tilt', { position: 0, tilt_position: 30 }, SLATS, 'OnlineCLOSED 0% ↕30%'],
]) {
  const html = listed(reading);
  check(`${name}: ${wantIcon}`, icon(html) === wantIcon, icon(html));
  check(`${name}: the text`, text(html).replace('Online ', 'Online') === wantText, text(html));
  check(`${name}: the icon is shipped`, shipped(icon(html)), icon(html));
}

const tab = renderControlTab({ ieee: 'aa', capabilities: [{ id: 1, inputs: [{ id: 0x0102 }] }], state: { position: 0, is_closed: true } });
const heading = tab.match(/<i class="fas (fa-[\w-]+)"><\/i> Window Covering/)?.[1];
check('the control tab\'s heading has the same icon', heading === SLATS, heading);
check('and it is shipped', !!heading && shipped(heading), heading);
check('the look-up tells a missing icon apart', !shipped('fa-blinds'));

console.log(fails.length ? `\n${fails.length} failed` : '\nall passed');
process.exit(fails.length ? 1 : 0);
