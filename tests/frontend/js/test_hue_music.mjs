// The Music sub-tab of a Hue strip and its DJ page: what is sent for each press, and what is drawn.
// The shipped modules on a small stand-in page. Run: node tests/frontend/js/test_hue_music.mjs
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

const IEEE = '00:00:00:00:00:00:0b:01';
const on = {}, timers = [], sent = [], toasts = [];
const card = { innerHTML: '', typing: false, dataset: { stripMusic: IEEE }, matches: () => false, querySelector: () => (card.typing ? {} : null) };
globalThis.setTimeout = fn => timers.push(fn);
globalThis.clearTimeout = () => {};
globalThis.window = globalThis;
globalThis.toast = { error: m => toasts.push(m) };
globalThis.zmmLog = () => ({ log() {}, debug() {}, warn() {}, error() {}, info() {} });
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.document = { hidden: false, body: {}, addEventListener: (type, fn) => { (on[type] ??= []).push(fn); }, querySelector: s => (s.includes('data-strip-music') ? card : null), querySelectorAll: () => [], getElementById: () => null };

let cfg = { zone: 'z1', look: 'disco', preset: 'party', offset_ms: 0, pace: 'auto', beats: 4, patterns: ['swap', 'burst', 'chase'], shuffle: false };
const presets = [{ id: 'party', name: 'Party', colours: ['#ff0000', '#0000ff'], own: false }];
const shows = [];
const status = () => ({ zones: [{ id: 'z1', name: 'Den' }], presets, shows, show: null, max_offset_ms: 500, doing: 'following', finds_beat: true, bpm: 120, stride: 2, dj: null, paces: ['auto', 'glide', '4', '2', '1'], beat_choices: [1, 2, 4, 8, 16, 32, 0],
  pattern_names: ['swap', 'burst', 'chase', 'sweep'].map(id => ({ id, name: id })), ...cfg });
globalThis.fetch = async (url, { method = 'GET', body } = {}) => {
  const d = body ? JSON.parse(body) : null, at = url.split('/music')[1];
  if (method !== 'GET') sent.push([method, at, d]);
  if (at === '/sets') presets.push({ id: 'set-1', own: true, name: d.name, colours: d.colours });
  if (at === '/shows') shows.push({ id: 'show-1', name: d.name });
  if (at === '' && method === 'PUT') cfg = { ...cfg, ...d };
  return { ok: true, json: async () => ({ ...status(), ...(at === '/sets' ? { saved: 'set-1' } : at === '/shows' ? { saved: 'show-1', show: 'show-1' } : {}) }) };
};
async function press(dataset) {
  const b = { dataset, disabled: false, closest: s => (s === '[data-strip-music] button' ? b : s === '[data-strip-music]' ? card : null) };
  await Promise.all(on.click.map(fn => fn({ target: b })));
  await settle();
  return sent.at(-1);
}
const type = (dataset, value, event = 'input') => on[event].forEach(fn => fn({ target: { dataset, value, closest: s => (s === '[data-strip-music]' ? card : null) } }));

const { withMusicTab } = await load('hue-music.js');
const { beatsLeft, desk, outcome, waiting } = await load('hue-dj.js');

console.log('  the sub-tabs');
check('another light is left as it is', withMusicTab({ ieee: 'x', model: 'LCT015' }, 'LIGHT') === 'LIGHT');
const html = withMusicTab({ ieee: IEEE, model: 'LCX002' }, 'LIGHT');
check('a strip has Light, open, and Music', /data-strip-tab="light"/.test(html) && /data-strip-pane="music" hidden/.test(html) && /data-strip-pane="light" >LIGHT/.test(html), html.slice(0, 300));
on.click.forEach(fn => fn({ target: { closest: s => (s === '[data-strip-tab]' ? { dataset: { stripTab: 'music', ieee: IEEE }, closest: () => ({ parentElement: { querySelectorAll: () => [] } }) } : null) } }));
check('the one opened stays open when drawn again', /data-strip-pane="light" hidden/.test(withMusicTab({ ieee: IEEE, model: 'LCX002' }, 'LIGHT')));

console.log('  the show');
timers.shift()();
await settle();
check('the card is drawn', card.innerHTML.includes('120 BPM') && card.innerHTML.includes('a flash every 2 beats'));
check('beats', (await press({ musicBeats: '16' }))[2].beats === 16);
check('never', (await press({ musicBeats: '0' }))[2].beats === 0);
check('pace', (await press({ musicPace: 'glide' }))[2].pace === 'glide');
check('a pattern off', (await press({ musicPattern: 'burst' }))[2].patterns.join() === 'swap,chase');
check('and on, last', (await press({ musicPattern: 'sweep' }))[2].patterns.join() === 'swap,chase,sweep');
check('moved up', (await press({ musicMove: 'sweep', by: '-1' }))[2].patterns.join() === 'swap,sweep,chase');
check('shuffled', (await press({ musicShuffle: '' }))[2].shuffle === true);
await press({ musicPattern: 'swap' });
await press({ musicPattern: 'sweep' });
const before = sent.length;
await press({ musicPattern: 'chase' });
check('the last one stays', sent.length === before && toasts.length === 1, toasts);

console.log('  colours and shows of one\'s own');
await press({ draftSet: 'party' });
check('a copy starts from the set it copies', card.innerHTML.includes('value="My Party"') && card.innerHTML.includes('value="#ff0000"'));
type({ draftName: '' }, 'Blue <b>');
type({ draftColour: '0' }, '#00ff00', 'change');
card.typing = true;
const typed = card.innerHTML;
timers.pop()();
await settle();
check('not redrawn while a name is typed', card.innerHTML === typed);
card.typing = false;
await press({ draftSave: 'sets' });
const set = sent.find(s => s[1] === '/sets');
check('saved as typed', set[2].name === 'Blue <b>' && set[2].colours.join() === '#00ff00,#0000ff' && !set[2].id, set);
check('and played', sent.at(-1)[2].preset === 'set-1');
check('its name is text, not markup', card.innerHTML.includes('Blue &lt;b&gt;') && !card.innerHTML.includes('Blue <b>'));
await press({ draftShow: '' });
type({ draftName: '' }, 'Friday');
await press({ draftSave: 'shows' });
check('a show saved', sent.at(-1)[1] === '/shows' && sent.at(-1)[2].name === 'Friday', sent.at(-1));
check('and brought back in one press', (await press({ musicShow: 'show-1' }))[2].show === 'show-1');
const n = sent.length;
await press({ musicDelete: 'shows/show-1' });
check('deleting asks once more', sent.length === n);
await press({ musicDelete: 'shows/show-1' });
check('then deletes', sent.at(-1)[0] === 'DELETE' && sent.at(-1)[1] === '/shows/show-1');

console.log('  the DJ page');
const dj = { mode: 'cue', pattern: 'swap', preset: 'party', show: null, cued: { pattern: 'chase' }, hold: false, blackout: true, build: false, flash: null, brightness: 80 };
const page = desk({ ...status(), dj });
check('what waits is marked, what plays is pressed', /class="cued" data-dj-cue="pattern" data-id="chase" aria-pressed="false"/.test(page) && /data-id="swap" aria-pressed="true"/.test(page));
check('Hold is for Autopilot', /data-dj-flip="hold"[^>]*disabled/.test(page) && !/data-dj-flip="hold"[^>]*disabled/.test(desk({ ...status(), dj: { ...dj, mode: 'auto' } })));
check('blackout shows as on', /data-dj-flip="blackout" aria-pressed="true"/.test(page));
check('no beat: nothing to count or build', /data-dj-one disabled/.test(desk({ ...status(), bpm: null, dj })) && desk({ ...status(), bpm: null, dj }).includes('No beat yet'));
check('what waits is named, to start now or cancel', page.includes('Next up: chase') && page.includes('data-dj-do="go"') && page.includes('data-dj-do="cancel"'));
check('nothing waiting: no countdown to press', !desk({ ...status(), dj: { ...dj, cued: {} } }).includes('data-dj-do="go"'));
check('two cues together', waiting({ ...status(), dj: { ...dj, cued: { pattern: 'chase', preset: 'party' } } }) === 'chase and Party');
check('beats left', [0.1, 1, 2.9, 3.5, -0.5, 8].map(beatsLeft).join() === '4,3,2,1,1,4');

console.log('  what came of a press');
const idle = { ...status(), bar: 9.2, dj: { ...dj, cued: {} } }, cued = { ...idle, dj };
check('cued', outcome({ cue: { pattern: 'chase' } }, cued, idle) === 'chase is lined up');
check('taken back', outcome({ cue: { pattern: 'chase' } }, idle, cued) === 'chase cancelled');
check('started already', outcome({ cue: { pattern: 'chase' } }, idle, idle) === 'chase started');
check('start now', outcome({ go: true }, idle, cued) === 'chase started');
check('taps used', outcome({ tap: true, taps: [0] }, { ...idle, tapped: 'used', bpm: 104 }, idle) === 'The lights now follow your taps: 104 BPM');
check('taps matched', outcome({ tap: true, taps: [0] }, { ...idle, tapped: 'matched' }, idle).startsWith('Your taps match'));
const all = [{ next: true }, { cancel: true }, { one: true }, { mode: 'cue' }, { mode: 'auto' }, { hold: true }, { hold: false }, { blackout: true }, { blackout: false }, { build: true }, { build: false }, { flash: null }, { flash: 0.5 }, { brightness: 40 }].map(d => outcome(d, idle, idle));
check('every other press has its own answer', all.every(Boolean) && new Set(all).size === all.length, all);
check('nothing playing: it says so', desk({ ...status(), doing: 'waiting' }).includes('Waiting for music'));

console.log(fails.length ? `\n${fails.length} FAILED` : '\nALL PASSED');
process.exit(fails.length ? 1 : 0);
