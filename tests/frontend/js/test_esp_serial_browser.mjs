// static/js/esp-serial-browser.js as shipped, with esptool-js, the port and the
// API faked: the server is asked before any reset it can be asked about, a
// session always resets out and reports the boot, flashing checks everything
// first, and backups upload with their digest.
// Run: node tests/frontend/js/test_esp_serial_browser.mjs
import crypto from 'node:crypto';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');
const W = await import(pathToFileURL(path.join(REPO, 'static/js/esp-serial-browser.js')));

const fails = [];
function check(name, cond, extra) {
  console.log((cond ? '    ok   ' : '    FAIL ') + name + (cond ? '' : '  <- ' + JSON.stringify(extra)));
  if (!cond) fails.push(name);
}
const MAC = 'A0:85:E3:E8:8A:58';
const BOOT = 'rst:0x15 (USB_UART_CHIP_RESET),boot:0x8 (SPI_FAST_FLASH_BOOT)\r\n[C][safe_mode:084]: Unsuccessful boot attempts: 1\r\n';
const hex = b => crypto.createHash('sha256').update(b).digest('hex');

// One fake world: every call lands in `log` in order.
function world({ chipMac = 'a0:85:e3:e8:8a:58', admit = {}, failStep = false, size = '1MB' } = {}) {
  const log = [];
  let buffer = new Uint8Array(0);
  class Transport {
    constructor(port) { log.push('transport'); this.port = port; }
    flushInput() { buffer = new Uint8Array(0); }
    peek() { return buffer; }
    async disconnect() { log.push('disconnect'); }
  }
  class ESPLoader {
    constructor() {
      this.chip = { CHIP_NAME: 'ESP32-S3', readMac: async () => chipMac, getChipDescription: async () => 'ESP32-S3 (QFN56)' };
    }
    async main(mode) { log.push(`connect:${mode}`); }
    async detectFlashSize() { return size; }
    flashSizeBytes(s) { return parseInt(s) * 1024 * 1024; }
    async readFlash(addr, n) { log.push(`read:${addr}:${n}`); if (failStep) throw new Error('chip stopped'); return new Uint8Array(n).fill(0xff); }
    async writeFlash(o) { log.push(`write:${o.fileArray[0].address}:${o.fileArray[0].data.length}`); }
    async after(mode) { log.push(`after:${mode}`); buffer = new TextEncoder().encode(BOOT); }
  }
  const api = async (method, url, body, raw, headers) => {
    log.push(`${method} ${url}`);
    api.calls.push({ method, url, body, raw, headers });
    if (url.endsWith('/browser/admit')) {
      if (body.acknowledge_restart !== true) throw new Error('400 acknowledge');
      if (admit.refuse) throw new Error('429 wait');
      return { mac: body.mac, cooldown_violated_s: body.connected ? (admit.violated || 0) : 0 };
    }
    if (url.endsWith('/browser/boot')) return { boot_attempts: /attempts: (\d+)/.exec(body.log)?.[1] * 1, booted_from_flash: body.log.includes('SPI_FAST_FLASH_BOOT') };
    if (url.startsWith('/api/esp-serial/browser/backups')) return { id: 'b1', mac: MAC, sha256: headers['X-Content-SHA256'], bytes: raw.length };
    if (url === '/api/esp-serial/library') return api.library;
    if (url.endsWith('/browser/flash')) {
      if (api.flashRefuse) throw new Error(api.flashRefuse);
      return { mac: body.mac, source: { ref: body.source, ...api.library.images[0] } };
    }
    throw new Error(`unexpected ${url}`);
  };
  api.calls = [];
  const ctx = { esptool: { Transport, ESPLoader }, port: {}, api, acknowledge: true, listenMs: 0 };
  return { log, api, ctx };
}

console.log('\n  acknowledgement and the cooldown');
{
  const { log, ctx } = world();
  try { await W.info({ ...ctx, acknowledge: false }); check('no acknowledgement: refused', false); }
  catch (e) { check('no acknowledgement: refused before the port or server is touched', /restarts the speaker/.test(e.message) && log.length === 0, log); }
}
{
  const { log, ctx } = world({ admit: { refuse: true } });
  try { await W.info({ ...ctx, mac: MAC }); check('known MAC inside the cooldown: refused', false); }
  catch (e) { check('known MAC: the server is asked first, and a refusal never opens the port', log.join() === 'POST /api/esp-serial/browser/admit', log); }
}
{
  const { log, ctx } = world();
  const r = await W.info({ ...ctx, mac: MAC });
  check('known MAC: admitted before connecting', log.indexOf('POST /api/esp-serial/browser/admit') < log.indexOf('connect:default_reset'), log);
  check('it leaves by a hard reset and reports the boot it heard',
        log.includes('after:hard_reset') && r.restart.boot_attempts === 1 && r.restart.booted_from_flash === true, r.restart);
  check('device info comes back', r.value.chip.mac === MAC && r.value.flash.detected_size === '1MB', r.value);
}
{
  const { log, api, ctx } = world({ admit: { violated: 70 } });
  try { await W.backup(ctx); check('unknown MAC inside the cooldown: stopped', false); }
  catch (e) {
    const admit = api.calls.find(c => c.url.endsWith('/admit'));
    check('unknown MAC: recorded right after connecting, with the MAC read from the chip',
          admit && admit.body.connected === true && admit.body.mac === MAC && log.indexOf('connect:default_reset') < log.indexOf('POST /api/esp-serial/browser/admit'), log);
    check('a cooldown found then runs no steps but still resets out',
          !log.some(l => l.startsWith('read:')) && log.includes('after:hard_reset') && /Wait 70 s/.test(e.message), log);
    check('the error carries the MAC so the panel knows the speaker now', e.mac === MAC);
  }
}
{
  const { log, ctx } = world({ failStep: true });
  try { await W.backup({ ...ctx, mac: MAC }); check('a failing step is reported', false); }
  catch (e) { check('a failing step still resets out and reports the boot',
                    /chip stopped/.test(e.message) && log.includes('after:hard_reset') && log.includes('POST /api/esp-serial/browser/boot'), log); }
}

console.log('\n  backup');
{
  const { api, ctx } = world();
  const r = await W.backup({ ...ctx, mac: MAC });
  const up = api.calls.find(c => c.url.startsWith('/api/esp-serial/browser/backups'));
  check('the whole flash is uploaded, keyed by MAC, with its SHA-256',
        up && up.raw.length === 1024 * 1024 && up.url.includes(encodeURIComponent(MAC)) && up.headers['X-Content-SHA256'] === hex(up.raw), up && up.url);
  check('and the upload happens after the speaker is back', api.calls.indexOf(up) > api.calls.findIndex(c => c.url.endsWith('/boot')));
  check('the backup result carries the restart report', r.id === 'b1' && r.restart.booted_from_flash === true, r);
}

console.log('\n  flash');
const image = new Uint8Array(4096); image[0] = 0xe9;
const lib = { images: [{ kind: 'image', id: 'i1', bytes: image.length, sha256: hex(image) }], backups: [] };
{
  const { log, ctx } = world();
  try { await W.flash(ctx, { source: 'image:i1', confirm: 'Kitchen speaker', fetchBytes: async () => image }); check('unknown speaker: refused', false); }
  catch (e) { check('flashing needs the speaker known first; nothing is touched', /Read device info or take a backup/.test(e.message) && log.length === 0, log); }
}
{
  const { log, api, ctx } = world();
  api.library = lib;
  api.flashRefuse = '400 Back up this speaker first';
  try { await W.flash({ ...ctx, mac: MAC }, { source: 'image:i1', confirm: 'x', fetchBytes: async () => image }); check('server refusal stops it', false); }
  catch (e) { check('the server\'s refusal (no backup, wrong name, cooldown) comes before any reset', /Back up/.test(e.message) && !log.includes('transport'), log); }
}
{
  const { log, api, ctx } = world();
  api.library = lib;
  const bad = image.slice(); bad[10] = 1;
  try { await W.flash({ ...ctx, mac: MAC }, { source: 'image:i1', confirm: 'Kitchen speaker', fetchBytes: async () => bad }); check('damaged image refused', false); }
  catch (e) { check('a damaged download is refused before the server records a restart',
                    /damaged/.test(e.message) && !log.includes('POST /api/esp-serial/browser/flash') && !log.includes('transport'), log); }
}
{
  const { log, api, ctx } = world({ chipMac: '11:22:33:44:55:66' });
  api.library = lib;
  try { await W.flash({ ...ctx, mac: MAC }, { source: 'image:i1', confirm: 'Kitchen speaker', fetchBytes: async () => image }); check('other chip refused', false); }
  catch (e) { check('a different chip on the port gets nothing written, and is reset out',
                    /not the speaker/.test(e.message) && !log.some(l => l.startsWith('write:')) && log.includes('after:hard_reset'), log); }
}
{
  const { log, api, ctx } = world();
  api.library = lib;
  const r = await W.flash({ ...ctx, mac: MAC }, { source: 'image:i1', confirm: 'Kitchen speaker', fetchBytes: async () => image });
  const check1 = api.calls.find(c => c.url.endsWith('/browser/flash'));
  check('the check carries the typed confirm and the acknowledgement',
        check1.body.confirm === 'Kitchen speaker' && check1.body.acknowledge_restart === true && check1.body.mac === MAC, check1.body);
  check('the server is not asked twice for the one restart', api.calls.filter(c => c.url.endsWith('/admit')).length === 0);
  check('the image is written at offset 0 after the check, then the chip is reset out',
        log.indexOf('POST /api/esp-serial/browser/flash') < log.indexOf('connect:default_reset')
        && log.includes(`write:0:${image.length}`) && log.indexOf(`write:0:${image.length}`) < log.indexOf('after:hard_reset') && r.verified, log);
}

console.log('\n  MAC spelling');
check('MACs normalise as on the server', W.normMac('a0-85-e3-e8-8a-58') === MAC && W.normMac('a085e3e88a58') === MAC
      && W.normMac('0001') === null && W.normMac('zz:85:e3:e8:8a:58:ab') === null);

console.log(fails.length ? `\n${fails.length} failed` : '\nall passed');
process.exit(fails.length ? 1 : 0);
