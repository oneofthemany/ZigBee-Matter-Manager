// Which Kokoro voice speaks each therapy mode (form f-b9f2a5d5).
//
// Within the user's language and gender, each mode uses the voice best suited
// to it: a soft, near-whisper voice for sleep, a warm one for the calming
// modes, a brighter one for focus and energy. Languages with only one or two
// Kokoro voices keep their single voice in every mode. A voice the user picks
// explicitly wins in every mode; clearing it brings the per-mode voices back.

export const DEFAULT_VOICES = {
  "en-US-female": "af_heart",
  "en-US-male":   "am_michael",
  "en-GB-female": "bf_emma",
  "en-GB-male":   "bm_george",
  "es-ES-female": "ef_dora",
  "es-ES-male":   "em_alex",
  "fr-FR-female": "ff_siwis",
  "fr-FR-male":   "ff_siwis",
  "hi-IN-female": "hf_alpha",
  "hi-IN-male":   "hm_omega",
  "it-IT-female": "if_sara",
  "it-IT-male":   "im_nicola",
  "ja-JP-female": "jf_alpha",
  "ja-JP-male":   "jm_kumo",
  "pt-BR-female": "pf_dora",
  "pt-BR-male":   "pm_alex",
  "zh-CN-female": "zf_xiaobei",
  "zh-CN-male":   "zm_yunjian",
  "default":      "af_heart",
};

const CALMING = ["relaxation", "meditation", "anxiety", "breathwork", "pain", "emotional", "trauma"];
const BRIGHT = ["focus", "energy"];

function byMode(sleep, calming, bright) {
  const m = { sleep };
  for (const k of CALMING) m[k] = calming;
  for (const k of BRIGHT) m[k] = bright;
  return m;
}

// language-gender -> mode -> voice
export const MODE_VOICES = {
  "en-US-female": byMode("af_nicole", "af_heart", "af_bella"),
  "en-US-male":   byMode("am_michael", "am_michael", "am_puck"),
  "en-GB-female": byMode("bf_emma", "bf_emma", "bf_isabella"),
  "en-GB-male":   byMode("bm_george", "bm_george", "bm_fable"),
};

export function getDefaultVoice(region, gender, override) {
  if (override) return override;
  const key = `${region}-${gender}`;
  return DEFAULT_VOICES[key] || DEFAULT_VOICES[region.slice(0, 5) + `-${gender}`] || DEFAULT_VOICES.default;
}

export function getModeVoice(mode, region, gender, override) {
  if (override) return override;
  const perMode = MODE_VOICES[`${region}-${gender}`];
  return (perMode && perMode[mode]) || getDefaultVoice(region, gender, "");
}
