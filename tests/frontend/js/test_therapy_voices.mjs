// The therapy app's per-mode voices and speed limits (form f-b9f2a5d5).
// frontend/therapy/src/voices.js is imported as written; App.jsx's profile
// tables are read from the source, since App.jsx itself needs React and JSX.
// Run: node tests/frontend/js/test_therapy_voices.mjs
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');
const { getModeVoice, getDefaultVoice, MODE_VOICES } =
  await import(pathToFileURL(path.join(REPO, 'frontend/therapy/src/voices.js')));

const fails = [];
function check(name, cond, extra) {
  console.log((cond ? '    ok   ' : '    FAIL ') + name + (cond ? '' : '  <- ' + JSON.stringify(extra)));
  if (!cond) fails.push(name);
}

const MODES = ['focus', 'relaxation', 'meditation', 'sleep', 'anxiety', 'breathwork', 'pain', 'emotional', 'energy', 'trauma'];
const CALMING = ['relaxation', 'meditation', 'anxiety', 'breathwork', 'pain', 'emotional', 'trauma'];

console.log('\n  voice per mode');
check('US female sleep is af_nicole', getModeVoice('sleep', 'en-US', 'female', '') === 'af_nicole');
check('US female calming modes are af_heart',
  CALMING.every(m => getModeVoice(m, 'en-US', 'female', '') === 'af_heart'),
  CALMING.map(m => getModeVoice(m, 'en-US', 'female', '')));
check('US female focus and energy are af_bella',
  ['focus', 'energy'].every(m => getModeVoice(m, 'en-US', 'female', '') === 'af_bella'));
check('US male: am_michael calming, am_puck bright',
  getModeVoice('sleep', 'en-US', 'male', '') === 'am_michael'
  && getModeVoice('trauma', 'en-US', 'male', '') === 'am_michael'
  && getModeVoice('energy', 'en-US', 'male', '') === 'am_puck');
check('UK female: bf_emma calming, bf_isabella bright',
  getModeVoice('sleep', 'en-GB', 'female', '') === 'bf_emma'
  && getModeVoice('focus', 'en-GB', 'female', '') === 'bf_isabella');
check('UK male: bm_george calming, bm_fable bright',
  getModeVoice('meditation', 'en-GB', 'male', '') === 'bm_george'
  && getModeVoice('energy', 'en-GB', 'male', '') === 'bm_fable');
check('every mode has a voice in each English table',
  Object.values(MODE_VOICES).every(t => MODES.every(m => typeof t[m] === 'string')));
check('switching mode switches the voice',
  getModeVoice('sleep', 'en-US', 'female', '') !== getModeVoice('focus', 'en-US', 'female', ''));
check('other languages keep their single voice in every mode',
  MODES.every(m => getModeVoice(m, 'es-ES', 'female', '') === getDefaultVoice('es-ES', 'female', '')));
check('an explicit pick wins in every mode',
  MODES.every(m => getModeVoice(m, 'en-US', 'female', 'bf_lily') === 'bf_lily'));
check('clearing the pick brings the per-mode voice back',
  getModeVoice('sleep', 'en-US', 'female', '') === 'af_nicole');
check('an unknown language falls back to the default voice',
  getModeVoice('sleep', 'xx-XX', 'female', '') === 'af_heart');

console.log('\n  speed: natural by default, slower only');
const src = fs.readFileSync(path.join(REPO, 'frontend/therapy/src/App.jsx'), 'utf8');
function table(name) {
  const m = src.match(new RegExp('const ' + name + ' = (\\{[\\s\\S]*?\\n\\});'));
  if (!m) return null;
  return Function('"use strict"; return (' + m[1] + ');')();
}
const DEF = table('VOICE_PROFILE_DEFAULTS');
const BND = table('VOICE_PROFILE_BOUNDS');
check('both tables read from App.jsx', DEF && BND);
check('every mode starts at 1.0x', MODES.every(m => DEF[m].speed === 1.0), MODES.map(m => DEF[m].speed));
check('no speed slider goes past 1.0x', MODES.every(m => BND[m].speed[1] === 1.0), MODES.map(m => BND[m].speed));
check('every speed slider can still slow the voice', MODES.every(m => BND[m].speed[0] < 1.0));
const OLD_MIN = { focus: 0.7, relaxation: 0.55, meditation: 0.5, sleep: 0.45, anxiety: 0.6, breathwork: 0.55, pain: 0.5, emotional: 0.55, energy: 0.8, trauma: 0.45 };
check('each slider keeps its old lowest speed', MODES.every(m => BND[m].speed[0] === OLD_MIN[m]));
const OLD_PITCH = { focus: 1.0, relaxation: 0.95, meditation: 0.9, sleep: 0.85, anxiety: 0.95, breathwork: 0.95, pain: 0.9, emotional: 0.95, energy: 1.05, trauma: 0.9 };
check('pitch defaults are unchanged', MODES.every(m => DEF[m].pitch === OLD_PITCH[m]));
check('defaults sit inside each slider', MODES.every(m =>
  ['speed', 'pitch', 'reverbMix'].every(k => DEF[m][k] >= BND[m][k][0] && DEF[m][k] <= BND[m][k][1])));
check('the speak and cast paths use the mode voice',
  (src.match(/getModeVoice\((currentMode|mode),/g) || []).length >= 2 && !/getDefaultVoice/.test(src));

console.log(`\n${fails.length ? fails.length + ' failed' : 'all passed'}`);
process.exit(fails.length ? 1 : 0);
