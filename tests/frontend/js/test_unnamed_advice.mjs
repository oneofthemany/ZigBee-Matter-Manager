// The settings form: a values-only setting has no field to save, and the
// Unnamed tab does not invite experiments.
// Run: node tests/frontend/js/test_unnamed_advice.mjs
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
globalThis.document = {
  addEventListener() {}, querySelector: () => null, querySelectorAll: () => [], getElementById: () => null,
};
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };

const { renderOverviewTab } = await import(pathToFileURL(path.join(REPO, 'static/js/modal/overview.js')));
const html = renderOverviewTab({
  ieee: 'aa', model: 'TRVZB', manufacturer: 'SONOFF', type: 'EndDevice', named_raw_keys: [], state: {},
  capabilities: [{ id: 1, inputs: [{ id: 0xFC11 }], outputs: [] }],
  config_schema: [
    { name: 'temporary_mode', label: 'Temporary mode', type: 'select', entry: true, read_only: true, current_value: 0,
      options: [{ value: 0, label: 'Boost' }, { value: 1, label: 'Timer' }] },
    { name: 'temporary_mode_duration', label: 'Duration', type: 'number', entry: true, read_only: true, current_value: 0, unit: 'minutes' },
    { name: 'timer_target_temperature', label: 'Target', type: 'number', entry: true, read_only: true, current_value: null },
    { name: 'smart_temperature_control', label: 'Smart', type: 'select', entry: true, current_value: 0,
      options: [{ value: 0, label: 'Off' }, { value: 2, label: 'On' }] },
    { name: 'raw_1_fc11_6001', label: '0xFC11/0x6001', type: 'number', entry: true, group: 'unnamed', current_value: 1500 },
  ],
});
const shown = n => (html.match(new RegExp(`data-read-only="${n}">([^<]*)<`)) || [])[1];

check('a values-only choice shows its label', shown('temporary_mode') === 'Boost', shown('temporary_mode'));
check('a zero is shown, a value never read is a dash',
  shown('temporary_mode_duration') === '0' && shown('timer_target_temperature') === '—',
  [shown('temporary_mode_duration'), shown('timer_target_temperature')]);
check('none of them has a field to save', !/name="(temporary_mode|timer_target)/.test(html));
check('a settable one still has', /<select[^>]*name="smart_temperature_control"/.test(html));
const text = html.replace(/\s+/g, ' ');
check('the Unnamed tab says to leave them alone and why, and how to name one',
  text.includes('You can leave them alone') && text.includes('can upset the device') && text.includes('Edit its entry'));
check('and no longer says to change one and watch', !/change one, watch/.test(text));

console.log(fails.length ? `\n${fails.length} FAILED` : '\nall passed');
process.exit(fails.length ? 1 : 0);
