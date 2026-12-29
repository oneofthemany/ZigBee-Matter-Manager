// The Settings tab's note on a set-up a sleeping device has not finished.
// Run: node tests/frontend/js/test_setup_missing.mjs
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
globalThis.addEventListener = () => {};
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.sessionStorage = globalThis.localStorage;
globalThis.CSS = { escape: s => s };
const main = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} };
const root = { querySelector: s => (s.includes('"main"') ? main : null) };
globalThis.document = {
  addEventListener() {}, getElementById: () => null, querySelectorAll: () => [],
  querySelector: s => (s.includes('data-settings-ieee') ? root : null), createElement: () => ({}),
};

const { applyInterviewStatusUpdate } = await import(
  pathToFileURL(path.join(REPO, 'static/js/modal/device-settings.js')));
const drawn = left => {
  applyInterviewStatusUpdate({ ieee: 'aa', state: 'interviewed', advice: 'Ready.', facts: {}, missing: {}, setup_left: left });
  return main.innerHTML;
};

let html = drawn(null);
check('a finished set-up shows no note', html.includes('Ready') && !html.includes('Set-up unfinished'), html);

html = drawn({ missing: ['Bind Thermostat', 'Reporting <b>'], tries: 2, max_tries: 5, retrying: true });
check('while retrying: it says so, how far it is, and asks for nothing',
  /by itself/.test(html) && html.includes('2 of 5') && !/press Reconfigure/.test(html), html);
check('and lists what is missing, escaped', html.includes('Bind Thermostat') && html.includes('Reporting &lt;b&gt;'), html);

html = drawn({ missing: ['Bind Thermostat'], tries: 5, max_tries: 5, retrying: false });
check('after the last retry: it says what to do and what is missing',
  /press Reconfigure/.test(html) && html.includes('Bind Thermostat') && !/by itself/.test(html), html);

console.log(fails.length ? `\n${fails.length} FAILED` : '\nall passed');
process.exit(fails.length ? 1 : 0);
