// The shared humanizer in static/js/automation-sentence.js, extracted from the
// shipped file so this tests the real code text rather than a copy of it.
//
// It is the one voice the rules list and the rule editor both speak in, so a
// regression here shows up in two places at once.
const fs = require('fs');
const path = require('path');
const REPO = path.resolve(__dirname, '../../..');
const src = fs.readFileSync(path.join(REPO, 'static/js/automation-sentence.js'), 'utf8');
const humanize = fs.readFileSync(path.join(REPO, 'static/js/automation-humanize.js'), 'utf8');

// automation-humanize.js supplies DEVICE_ICON and deviceType; pull them in the
// same way so the phrasing is exercised against the real device typing.
// A utils.js import keeps the binding the file gives it (`escapeHtml as esc`),
// so a name the file uses but never binds still fails here as in a browser.
function strip(text) {
  return text.replace(/^import \{ (\w+) as (\w+) \} from '\.\/utils\.js';$/gm, 'const $2 = $1;')
             .replace(/^import .*$/gm, '')
             .replace(/^export /gm, '');
}

// esc is utils.js's escapeHtml; the rest of that file needs a browser.
const utils = fs.readFileSync(path.join(REPO, 'static/js/utils.js'), 'utf8');
const escStart = utils.indexOf('export function escapeHtml(value) {');
const escEnd = utils.indexOf('\n}', escStart);
if (escStart < 0 || escEnd < 0) { console.error('could not find escapeHtml in utils.js'); process.exit(2); }
const escapeHtmlSrc = strip(utils.slice(escStart, escEnd + 2));

// deviceType() reads the shared device list off state.js for capability hints,
// so it is stubbed with the same devices the humanizer is given.
const m = { exports: {} };
const STATE = { devices: [] };
new Function('module', 'state', escapeHtmlSrc + '\n' + strip(humanize) + '\n' + strip(src) +
  '\nmodule.exports = { createHumanizer, esc, deviceType };')(m, STATE);
const { createHumanizer, esc } = m.exports;

const fails = [];
function check(name, cond, extra) {
  console.log((cond ? '    ok   ' : '    FAIL ') + name +
              (cond ? '' : '  <- ' + JSON.stringify(extra)));
  if (!cond) fails.push(name);
  return !!cond;          // so `if (!check(...)) break;` works as it reads
}
function section(t) { console.log('\n  ' + t); }

const DEVICES = {
  '0xradar':  { ieee: '0xradar', friendly_name: 'Radar - Hallway',
                model: 'TS0601', state_keys: ['presence', 'illuminance_lux'] },
  '0xlight':  { ieee: '0xlight', friendly_name: 'Light - Hallway',
                model: 'Bulb', state_keys: ['state', 'brightness'] },
  '0xdoor':   { ieee: '0xdoor', friendly_name: 'Front Door',
                model: 'Contact', state_keys: ['contact'] },
  'group:3':  { ieee: 'group:3', friendly_name: '🔗 Downstairs', model: 'Light Group' },
  'user::sean': { ieee: 'user::sean', friendly_name: 'Sean', model: 'Presence User',
                  state_keys: ['presence', 'place'] },
};

STATE.devices = Object.values(DEVICES);

const H = createHumanizer({
  device: ieee => DEVICES[ieee],
  player: id => ({ p1: 'Kitchen Speaker' }[id]),
  place: id => ({ shops: 'The Shops' }[id]),
});

section('a door sensor is a door sensor, whatever its clusters claim');
// `light` is added to the capability list for anything advertising a level or
// colour cluster, which some contact sensors do — and that was showing door
// sensors as lights. What a device reports outranks what it claims.
const { deviceType } = m.exports;
STATE.devices = [
  { ieee: '0xdoor2', capability_list: ['light', 'level_control', 'ias_zone', 'battery'] },
  { ieee: '0xdoor3', capability_list: ['motion_sensor', 'ias_zone'] },
  { ieee: '0xreallight', capability_list: ['light', 'level_control', 'on_off'] },
  { ieee: '0xlock2', capability_list: ['light', 'on_off'] },
];
check('a contact reading beats a claimed light',
      deviceType('0xdoor2', { friendly_name: 'Back Door', model: 'TS0203',
                              state_keys: ['contact', 'battery', 'voltage'] }) === 'contact',
      deviceType('0xdoor2', { friendly_name: 'Back Door', model: 'TS0203',
                              state_keys: ['contact', 'battery'] }));
check('and beats a claimed motion sensor',
      deviceType('0xdoor3', { friendly_name: 'Front Door',
                              state_keys: ['contact', 'tamper', 'zone_status'] }) === 'contact');
check('is_open works too',
      deviceType('0xdoor2', { friendly_name: 'Window', state_keys: ['is_open'] }) === 'contact');
check('an endpoint-suffixed reading works',
      deviceType('0xdoor2', { friendly_name: 'Door', state_keys: ['contact_1'] }) === 'contact');
check('a lock reading still wins first',
      deviceType('0xlock2', { friendly_name: 'Door', state_keys: ['locked', 'contact'] }) === 'lock');
check('a real light is still a light',
      deviceType('0xreallight', { friendly_name: 'Hall Light',
                                  state_keys: ['state', 'brightness'] }) === 'light');
check('a device with no contact reading is unaffected',
      deviceType('0xreallight', { friendly_name: 'Lamp',
                                  state_keys: ['state'] }) === 'light');
STATE.devices = Object.values(DEVICES);

section('escaping');
check('angle brackets are escaped', esc('<b>x</b>') === '&lt;b&gt;x&lt;/b&gt;');
check('quotes are escaped', esc('a"b') === 'a&quot;b');
check('null becomes empty', esc(null) === '');

section('device names');
check('a known device reads by name',
      H.resolve('0xlight').name === 'Light - Hallway', H.resolve('0xlight'));
check('an unknown device falls back to its address',
      H.resolve('0xghost').name === '0xghost');
check('the group emoji is stripped',
      H.resolve('group:3').name === 'Downstairs', H.resolve('group:3'));
check('the time source has a name',
      H.resolve('__time__').name === 'Time / Alarm');

section('contact polarity reads correctly');
// The Zigbee convention is the confusing one: contact true means shut.
check('contact true is a close', H.attrVerb('contact', 'contact', 'eq', true) === 'closes');
check('contact false is an open', H.attrVerb('contact', 'contact', 'eq', false) === 'opens');
check('is_open true is an open', H.attrVerb('contact', 'is_open', 'eq', true) === 'opens');
check('is_closed true is a close', H.attrVerb('contact', 'is_closed', 'eq', true) === 'closes');

section('on/off and outlets');
check('state ON reads as on', H.attrVerb('light', 'state', 'eq', 'ON') === 'is on');
check('state OFF reads as off', H.attrVerb('light', 'state', 'eq', 'OFF') === 'is off');
check('outlet 1 is not annotated',
      H.attrVerb('switch', 'state_1', 'eq', 'ON') === 'is on');
check('outlet 2 is annotated',
      H.attrVerb('switch', 'state_2', 'eq', 'ON') === 'is on (outlet 2)');

section('numeric comparisons');
check('above', H.attrVerb('sensor', 'temperature', 'gt', 21) === 'is above 21');
check('below', H.attrVerb('sensor', 'illuminance_lux', 'lt', 11) === 'is below 11');
check('a list reads as a list',
      H.attrVerb('sensor', 'place', 'in', ['a', 'b']) === 'is one of a, b');

section('button actions');
check('double press', H.attrVerb('button', 'action', 'eq', 'double') === 'is double-pressed');
check('an unknown action is quoted',
      H.attrVerb('button', 'action', 'eq', 'wiggle').includes('wiggle'));

section('zones');
check('arriving', H.zoneVerb({ event: 'enter', place: 'home' }).startsWith('arrives at'));
check('leaving', H.zoneVerb({ event: 'leave', place: 'home' }).startsWith('leaves'));
check('a named place is resolved',
      H.zoneVerb({ event: 'enter', place: 'shops' }).includes('The Shops'));
check('several places read as one destination',
      H.zoneVerb({ event: 'enter', place: ['home', 'shops'] }).includes('Home or The Shops'));
check('any place', H.zoneVerb({ event: 'enter', place: 'any' }).includes('any place'));

section('commands');
check('on', H.cmdPhrase({ command: 'on', target_ieee: '0xlight' }).startsWith('Turn on'));
check('the device is named',
      H.cmdPhrase({ command: 'on', target_ieee: '0xlight' }).includes('Light - Hallway'));
for (const [target, value, shown] of [['0xlight', 40, ' to 40%'], ['0xlight', 127, ' to 100%'],
                                      ['group:3', 127, ' to 50%'], ['group:3', 254, ' to 100%']]) {
  const said = H.cmdPhrase({ command: 'brightness', target_ieee: target, value });
  check(`brightness ${value} for ${target} reads${shown}`, said.includes(shown), said);
}
check('outlet 2 is annotated',
      H.cmdPhrase({ command: 'on', target_ieee: '0xlight', endpoint_id: 2 }).includes('outlet 2'));
check('a group is not annotated with an outlet',
      !H.cmdPhrase({ command: 'on', target_ieee: 'group:3', endpoint_id: 2 }).includes('outlet'));

section('sequences');
const seq = H.renderSeq([
  { type: 'command', target_ieee: '0xlight', command: 'on' },
  { type: 'delay', seconds: 30 },
  { type: 'command', target_ieee: '0xlight', command: 'off' },
]);
check('every step appears', (seq.match(/ap-act/g) || []).length === 3, seq);
check('the delay reads in seconds', seq.includes('30s'));
check('an empty sequence says so', H.renderSeq([]).includes('nothing'));

section('an offer shows what happens on acceptance');
const offer = H.renderSeq([{
  type: 'offer', to_user: 'sean', message: 'Cool the house?',
  accept_steps: [{ type: 'command', target_ieee: '0xlight', command: 'on' }],
}]);
check('the question is shown', offer.includes('Cool the house?'));
check('the recipient is shown', offer.includes('sean'));
check('the nested action is shown', offer.includes('Light - Hallway'), offer);
check('and is nested, not inlined', offer.includes('ap-act-nested'));

section('a whole rule reads as one block');
const rule = {
  source_ieee: '0xradar',
  conditions: [
    { type: 'attribute', attribute: 'presence', operator: 'eq', value: true },
    { type: 'attribute', attribute: 'illuminance_lux', operator: 'lt', value: 11 },
  ],
  condition_logic: 'and',
  prerequisites: [{ ieee: '0xdoor', attribute: 'contact', operator: 'eq', value: false }],
  then_sequence: [{ type: 'command', target_ieee: '0xlight', command: 'on' }],
  else_sequence: [{ type: 'command', target_ieee: '0xlight', command: 'off' }],
};
const text = H.rulePhrase(rule);
check('it opens with When', text.includes('<strong>When</strong>'));
check('the trigger device is named', text.includes('Radar - Hallway'));
check('the second condition is joined with and', text.includes('and'), text);
check('the prerequisite is an only-if', text.includes('<strong>only if</strong>'));
check('the prerequisite names its own device', text.includes('Front Door'));
check('then is present', text.includes('<strong>then</strong>'));
check('otherwise is present', text.includes('<strong>otherwise</strong>'));

const orRule = { ...rule, condition_logic: 'or', prerequisites: [], else_sequence: [] };
const orText = H.rulePhrase(orRule);
check('or logic is honoured', orText.includes(' or '), orText);
check('no only-if when there are no prerequisites',
      !orText.includes('only if'));
check('no otherwise when there is no else branch',
      !orText.includes('otherwise'));

section('a zone rule reads as arriving, not as an attribute');
const zoneRule = {
  source_ieee: 'user::sean',
  conditions: [{ type: 'zone', event: 'enter', place: 'home' }],
  then_sequence: [{ type: 'command', target_ieee: '0xlight', command: 'on' }],
};
const zoneText = H.rulePhrase(zoneRule);
check('the person is named', zoneText.includes('Sean'));
check('and arrives', zoneText.includes('arrives at'), zoneText);

section('a rule with no conditions does not throw');
const bare = H.rulePhrase({ source_ieee: '0xradar', then_sequence: [] });
check('it renders something', bare.length > 0);
check('and says the source changes', bare.includes('changes'), bare);

section('a real saved rule: alarm trigger, place prerequisites, media steps');
// The Radio X Morning rule, as it is actually stored. This is the text the
// editor preview shows, so it has to read as prose rather than as fields.
DEVICES['__time__'] = { ieee: '__time__', friendly_name: 'Time / Alarm' };
DEVICES['user::charlie'] = { ieee: 'user::charlie', friendly_name: 'Charlie',
                             model: 'Presence User', state_keys: ['presence', 'place'] };
STATE.devices = Object.values(DEVICES);
const H2 = createHumanizer({
  device: ieee => DEVICES[ieee],
  player: id => ({ 'zone:1': 'the Home - Drone zone' }[id]),
  place: id => ({}[id]),
});
const radio = {
  source_ieee: '__time__',
  conditions: [{ type: 'time', at: '09:00', days: [0, 1, 2, 3, 4] }],
  condition_logic: 'and',
  prerequisites: [
    { ieee: 'user::sean', attribute: 'place', operator: 'eq', value: 'home' },
    { ieee: 'user::charlie', attribute: 'place', operator: 'eq', value: 'home' },
  ],
  then_sequence: [
    { type: 'media', player_id: 'zone:1', media_action: 'play_radio', label: 'Radio X' },
    { type: 'media', player_id: 'zone:1', media_action: 'volume', volume: 0.25 },
  ],
  else_sequence: [],
};
const rt = H2.rulePhrase(radio);
const plain = rt.replace(/<[^>]*>/g, '');
console.log('    →  ' + plain.replace(/\s+/g, ' ').trim());
check('the alarm time is named', plain.includes('09:00'), plain);
check('weekdays are collapsed, not listed', plain.includes('on weekdays'), plain);
check('both people are named as only-ifs',
      plain.includes('only if') && plain.includes('Sean') && plain.includes('Charlie'), plain);
check('the station is named', plain.includes('Radio X'), plain);
check('the volume reads as a percentage', plain.includes('25%'), plain);
check('the zone is named, not its id', !plain.includes('zone:1'), plain);
check('no otherwise branch is invented', !plain.includes('otherwise'), plain);

section('media steps');
check('announce', H.mediaStepText({ media_action: 'announce', player_id: 'p1', text: 'hello' })
      .includes('Kitchen Speaker'));
check('an unknown player falls back to its id',
      H.mediaStepText({ media_action: 'control', player_id: 'zz', control_action: 'pause' })
      .includes('zz'));

section('several trigger devices: a condition on another device names it');
const multi = {
  source_ieee: '0xradar',
  condition_logic: 'and',
  conditions: [
    { type: 'attribute', attribute: 'presence', operator: 'eq', value: true },
    { type: 'attribute', ieee: '0xdoor', attribute: 'contact', operator: 'eq', value: false },
  ],
  then_sequence: [{ type: 'command', target_ieee: '0xlight', command: 'on' }],
};
const mt = H.rulePhrase(multi).replace(/<[^>]*>/g, '');
console.log('    →  ' + mt.replace(/\s+/g, ' ').trim());
check('the source is named', mt.includes('Radar - Hallway'), mt);
check('the second device is named, not the source again', mt.includes('Front Door'), mt);
check('the devices join with and', mt.includes(' and '), mt);
const multiOr = H.rulePhrase({ ...multi, condition_logic: 'or' }).replace(/<[^>]*>/g, '');
check('or across devices reads as or', multiOr.includes(' or '), multiOr);

const timeFirst = H.triggerPhrase({
  source_ieee: '__time__',
  conditions: [{ type: 'attribute', ieee: '0xdoor', attribute: 'contact', operator: 'eq', value: false }],
});
check('a time rule led by a device condition names the device, not the clock',
      timeFirst.text.includes('Front Door') && !timeFirst.text.includes('Time / Alarm'), timeFirst.text);

const zp = H.condPhrase({ type: 'zone', ieee: 'user::charlie', event: 'leave', place: 'home' },
                        'user::sean');
check('a zone condition on another person names that person',
      zp.text.includes('Charlie') && !zp.text.includes('Sean'), zp.text);

section('a condition group reads in brackets, joined by its own logic');
const grouped = {
  source_ieee: '0xradar',
  condition_logic: 'and',
  conditions: [
    { type: 'group', condition_logic: 'or', conditions: [
      { type: 'attribute', ieee: '0xdoor', attribute: 'contact', operator: 'eq', value: false },
      { type: 'attribute', attribute: 'presence', operator: 'eq', value: true },
    ] },
    { type: 'time_window', time_from: '18:00', time_to: '23:00' },
  ],
  then_sequence: [{ type: 'command', target_ieee: '0xlight', command: 'on' }],
};
const gt = H.rulePhrase(grouped).replace(/<[^>]*>/g, '');
console.log('    →  ' + gt.replace(/\s+/g, ' ').trim());
check('the group is bracketed with its members joined by or',
      /\(Front Door .* or Radar - Hallway .*\)/.test(gt), gt);
check('the rule joins the group to the rest with and', gt.includes(') and '), gt);
const leadGroup = H.triggerPhrase({ ...grouped, conditions: [grouped.conditions[0]] });
check('a rule led by a group opens with the bracket', leadGroup.text.startsWith('('), leadGroup.text);

section('the run mode is said only when it is not the default');
const queuedText = H.rulePhrase({ ...multi, run_mode: 'queued' }).replace(/<[^>]*>/g, '');
check('a queued rule says the repeat waits its turn', queuedText.includes('waits its turn'), queuedText);
check('a restarting rule says nothing about it', !mt.includes('fires again'), mt);
check('an old rule with no run mode says nothing either',
      !H.rulePhrase({ ...multi, run_mode: undefined }).includes('fires again'));

section('change triggers and offline conditions');
const plainText = t => t.replace(/<[^>]*>/g, '');
const rise = plainText(H.condPhrase({ type: 'attribute', attribute: 'illuminance_lux',
  operator: 'rose_by', value: 200, within: 1800 }, '0xradar').text);
check('rises by names the attribute, amount and window',
      /light level rises by 200 within 30 min/i.test(rise), rise);
const becomes = plainText(H.condPhrase({ type: 'attribute', ieee: '0xradar', attribute: 'presence',
  operator: 'changed_to', value: true }, '0xradar').text);
check('changes to names the new value', /changes to/.test(becomes), becomes);
const anyChange = plainText(H.condPhrase({ type: 'attribute', attribute: 'brightness',
  operator: 'changed', value: null }, '0xlight').text);
check('changes alone reads as a change, not "is null"', /brightness changes$/.test(anyChange), anyChange);
const quiet = plainText(H.triggerPhrase({ source_ieee: '0xradar',
  conditions: [{ type: 'offline', minutes: 120 }] }).text);
check('offline for minutes names the device and the time',
      quiet.includes('Radar - Hallway') && quiet.includes('2 h'), quiet);
const hubOff = plainText(H.condPhrase({ type: 'offline', ieee: '0xdoor' }, '0xradar').text);
check("offline without minutes is the hub's call", hubOff.includes('Front Door goes offline'), hubOff);
const backOn = plainText(H.condPhrase({ type: 'offline', ieee: '0xdoor', minutes: 30, negate: true }, '0xradar').text);
check('NOT offline reads as having reported', backOn.includes('Front Door has reported within 30 min'), backOn);

section('repeat steps and live values read as words');
const until = plainText(H.renderSeq([{ type: 'repeat', mode: 'until', max_iterations: 10,
  inline_conditions: [{ ieee: '0xdoor', attribute: 'contact', operator: 'eq', value: true }],
  steps: [{ type: 'command', target_ieee: '0xlight', command: 'toggle' }] }]));
check('until names its condition and cap',
      /Repeat until Front Door .* \(at most 10 times\):/.test(until), until);
check('and shows what repeats', until.includes('Toggle'), until);
const times = plainText(H.renderSeq([{ type: 'repeat', mode: 'count', count: 3,
  steps: [{ type: 'delay', seconds: 1 }] }]));
check('a count reads as times', times.includes('Repeat 3 times:'), times);
const filled = plainText(H.renderSeq([{ type: 'request', to_user: 'sean',
  message: '{trigger} is {0xradar.illuminance_lux} lux at {time}, {not a token}' }]));
check('placeholders read as what fills them',
      filled.includes('‹the triggering device›') && filled.includes('‹Radar - Hallway light level›')
      && filled.includes('‹the time›'), filled);
check('braces that name nothing stay as written', filled.includes('{not a token}'), filled);

section('dates, webhooks, startup, snapshot and restore');
const xmasText = plainText(H.condPhrase({ type: 'date', from: '12-01', to: '01-06' }).text);
check('a yearly date range reads as days of the year',
      xmasText.includes('between 1 Dec and 6 Jan, every year'), xmasText);
const datedText = plainText(H.triggerPhrase({ source_ieee: '__time__',
  conditions: [{ type: 'date', from: '2026-09-01', to: '2026-09-30' }] }).text);
check('a range of particular dates keeps its years',
      datedText.includes('1 Sep 2026') && !datedText.includes('every year'), datedText);
const hookText = plainText(H.triggerPhrase({ source_ieee: '__time__',
  conditions: [{ type: 'webhook', hook: 'abcdef0123456789' }] }).text);
check('a webhook trigger says so, with the end of its id',
      hookText.includes('webhook') && hookText.includes('456789'), hookText);
const bootText = plainText(H.triggerPhrase({ source_ieee: '__time__', conditions: [{ type: 'startup' }] }).text);
check('a startup trigger reads plainly', bootText === 'the hub starts', bootText);
const snapText = plainText(H.renderSeq([{ type: 'snapshot', targets: ['0xlight'], name: 'before' },
                                        { type: 'restore', name: 'before' }]));
check('snapshot names what it remembers', snapText.includes('remember how Light - Hallway are, as “before”'), snapText);
check('restore names what it puts back', snapText.includes('put back what was remembered as “before”'), snapText);
const whoText = plainText(H.renderSeq([{ type: 'request', to_user: 'sean', message: 'from {webhook.who}' }]));
check('a webhook value reads as one', whoText.includes("‹the webhook's who›"), whoText);

console.log('\n' + (fails.length ? fails.length + ' failed' : 'all passed'));
process.exit(fails.length ? 1 : 0);
