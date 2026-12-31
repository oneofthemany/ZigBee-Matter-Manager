// Sliders under live updates (static/js/slider-hold.js): a held one is left
// alone, a released one waits for the device. The shipped module, on a small
// DOM and a clock the test moves. A real drag needs a browser.
// Run: node tests/frontend/js/test_slider_hold.mjs
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');
const fails = [];
function check(name, cond, extra) {
  console.log((cond ? '    ok   ' : '    FAIL ') + name + (cond ? '' : '  <- ' + JSON.stringify(extra)));
  if (!cond) fails.push(name);
}

let t = 0, seq = 0;
const timers = new Map();
globalThis.setTimeout = (fn, ms) => { timers.set(++seq, { at: t + ms, fn }); return seq; };
globalThis.clearTimeout = id => timers.delete(id);
function advance(ms) {
  const end = t + ms;
  for (;;) {
    const next = [...timers].filter(([, x]) => x.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
    if (!next) break;
    timers.delete(next[0]); t = next[1].at; next[1].fn();
  }
  t = end;
}

class Node {
  constructor(tag, attrs = {}, ...kids) {
    this.tagName = tag; this.attrs = { ...attrs }; this.childNodes = []; this.parentNode = null; this.value = attrs.value;
    this.insert(0, kids);
  }
  get dataset() { return { sliderKey: this.attrs['data-slider-key'], sliderTolerance: this.attrs['data-slider-tolerance'] }; }
  get attributes() { return Object.entries(this.attrs).map(([name, value]) => ({ name, value })); }
  hasAttribute(n) { return n in this.attrs; }
  setAttribute(n, v) { this.attrs[n] = v; }
  removeAttribute(n) { delete this.attrs[n]; }
  matches() { return this.tagName === 'INPUT'; }
  dispatchEvent(e) { (this.events ||= []).push(`${e.type}:${this.value}`); }
  insert(at, kids) { for (const k of kids) { k.remove(); k.parentNode = this; } this.childNodes.splice(at, 0, ...kids); }
  remove() { const p = this.parentNode; if (p) { p.childNodes.splice(p.childNodes.indexOf(this), 1); this.parentNode = null; } }
  before(...k) { this.parentNode.insert(this.parentNode.childNodes.indexOf(this), k); }
  after(...k) { this.parentNode.insert(this.parentNode.childNodes.indexOf(this) + 1, k); }
  all() { return this.childNodes.flatMap(c => [c, ...c.all()]); }
  contains(n) { return n === this || this.all().includes(n); }
  get isConnected() { return root.contains(this); }
  querySelectorAll() { return this.all().filter(n => n.tagName === 'INPUT'); }
  set innerHTML(html) { this.childNodes.forEach(c => { c.parentNode = null; }); this.childNodes = []; this.insert(0, html()); }
}
const root = new Node('BODY');
const handlers = {};
globalThis.document = {
  activeElement: null,
  addEventListener(type, fn, capture) { handlers[type] = { fn, capture }; },
  createElement: () => { const content = new Node('#fragment'); return { content, set innerHTML(h) { content.innerHTML = h; } }; },
};
const fire = (type, target, extra = {}) => handlers[type].fn({ type, target, pointerId: 1, button: 0, ...extra });

const { sliderAttrs, sliderValue, holdSlider, dropSlider, renderAround, sliderHeld, onSliderSettled } =
  await import(pathToFileURL(path.join(REPO, 'static/js/slider-hold.js')));

let settles = [];
onSliderSettled('dev:', key => settles.push(key));
const range = (key, value, more = {}) =>
  new Node('INPUT', { 'data-slider-key': key, 'data-slider-tolerance': '2', value: String(value), ...more });
const box = new Node('DIV');
root.insert(0, [box]);
const page = (value, badge = 'a', more = {}) => () =>
  [new Node('SPAN', { badge }), new Node('DIV', { row: badge }, new Node('LABEL', { badge }), range('dev:aa:bri:1', value, more)), new Node('P', { badge })];
const slider = () => box.querySelectorAll()[0];
const K = 'dev:aa:bri:1';
const reset = () => { dropSlider(''); settles = []; document.activeElement = null; renderAround(box, page(30)); };
const redraw = reported => { const v = sliderValue(K, reported); renderAround(box, page(v, `r${reported}`)); return v; };

console.log('\n  held');
for (const pointerType of ['mouse', 'touch', 'pen']) {
  reset();
  const el = slider(), row = el.parentNode;
  fire('pointerdown', el, { pointerType });
  el.value = '80';
  let steady = sliderHeld(box);
  for (const r of [10, 50, 90]) { advance(4000); steady &&= redraw(r) === 80 && slider() === el && el.parentNode === row && el.value === '80'; }
  check(`${pointerType}: 12 s of updates neither move nor replace it`, steady);
  check(`${pointerType}: everything around it is still redrawn`,
    box.childNodes[0].attrs.badge === 'r90' && row.childNodes[0].attrs.badge === 'r90' && box.childNodes[2].attrs.badge === 'r90');
  fire('pointercancel', el);
  check(`${pointerType}: a swipe that became a scroll puts it back`, el.value === '30' && el.events.join() === 'input:30', [el.value, el.events]);
  check(`${pointerType}: a cancelled gesture goes back to the device`, redraw(30) === 30 && settles.length === 1 && !sliderHeld(box), settles);
}
reset();
fire('pointerdown', slider());
check('a page with no place for it is not drawn', renderAround(box, () => [new Node('P')]) === false && !!slider());
fire('pointerdown', slider(), { pointerId: 2 });
check('nor is one with two held', renderAround(box, page(1)) === false);
fire('pointercancel', slider()); fire('pointercancel', slider(), { pointerId: 2 });

console.log('\n  released');
const drag = v => { const el = slider(); fire('pointerdown', el); el.value = String(v); fire('pointerup', el); fire('change', el); };
reset(); drag(80);
check('keeps the value through our own echo and the way there', [80, 30, 55, 79].map(redraw).join() === '80,80,80,79');
check('then follows the device', redraw(40) === 40);
reset(); drag(80); advance(4999);
check('no report: kept for 5 s', redraw(30) === 80 && settles.length === 0);
advance(1);
check('then the real value, redrawn once', redraw(30) === 30 && settles.length === 1, settles);
reset(); drag(80); redraw(30); advance(3000); redraw(50); advance(4000);
check('the 5 s restart while it gets closer', redraw(50) === 80);
advance(1000);
check('and run out once it stops', redraw(50) === 50);
reset(); drag(100); redraw(0);
let smooth = true;
for (let p = 5; p < 98; p += 5) { advance(4000); smooth &&= redraw(p) === 100; }
check('a blind taking over a minute never snaps back', smooth);
check('and lands', redraw(100) === 100 && redraw(60) === 60);
reset(); drag(80); redraw(30); advance(3000); redraw(20); advance(2000);
check('moving away does not extend it', redraw(20) === 20);
reset(); drag(80); redraw(30);
check('3 off is not arrival, 2 off is', redraw(77) === 80 && redraw(78) === 78);
reset(); drag(80);
check('a reading never received waits too', redraw(undefined) === 80);
advance(5000);
check('and stays unknown after', sliderValue(K, undefined) === undefined);

console.log('\n  keyboard, buttons, failures');
reset();
const el = slider(); document.activeElement = el;
el.value = '31'; fire('change', el);
check('an arrow key keeps its value', redraw(20) === 31);
check('and the focused slider stays the same element, with fresh limits',
  renderAround(box, page(33, 'z', { max: '9' })) && slider() === el && el.value === '33' && el.attrs.max === '9');
advance(3000); el.value = '32'; fire('change', el); advance(4000);
check('the next press restarts the wait', redraw(20) === 32);
reset(); holdSlider(K, 60, 2);
check('a value set by a button is kept too', redraw(30) === 60);
holdSlider('dev:aa:bri:2', 10); holdSlider('dev:bb:bri:1', 20);
dropSlider('dev:aa:');
check('a failed command drops that device only', redraw(30) === 30 && sliderValue('dev:aa:bri:2', 5) === 5 && sliderValue('dev:bb:bri:1', 5) === 20);
check('values are kept before an inline handler can redraw', handlers.change.capture === true && handlers.pointerup.capture === true);
check('attributes are escaped', sliderAttrs('a"b', 2) === 'data-slider-key="a&quot;b" data-slider-tolerance="2"');

console.log(fails.length ? `\n  ${fails.length} FAILED` : '\n  all passed');
process.exit(fails.length ? 1 : 0);
