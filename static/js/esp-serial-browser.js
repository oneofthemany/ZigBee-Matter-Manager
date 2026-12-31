/* Restarting operations on a speaker plugged into this computer, over Web Serial
   with the vendored esptool-js. The server keeps the rules (acknowledgement,
   cooldown, backup before flash, confirm) and the backups, keyed by the chip's
   MAC as on the hub. Dependencies are passed in so node tests can fake them.
   docs/esp-serial.md "On this computer". */

export const ESPTOOL_URL = '/static/vendor/esptool-js/bundle.js';
export const BOOT_LISTEN_MS = 6000;
const BAUD = 921600;

export function normMac(text) {
    const s = String(text || '');
    const hex = s.replace(/[^0-9a-f]/gi, '');
    if (hex.length !== 12 || /[^0-9a-f:.\-\s]/i.test(s)) return null;
    return hex.toUpperCase().match(/../g).join(':');
}

export async function sha256Hex(bytes) {
    const d = await crypto.subtle.digest('SHA-256', bytes);
    return [...new Uint8Array(d)].map(b => b.toString(16).padStart(2, '0')).join('');
}

const sleep = ms => new Promise(r => setTimeout(r, ms));

// Checked here too: without a known MAC the server only hears of it after the connect has restarted the chip.
function needAck(ctx) {
    if (ctx.acknowledge !== true) throw new Error('This restarts the speaker. Tick "I understand the speaker will restart" first.');
}

/**
 * One esptool-js session: at most one counted restart. ctx: { esptool, port, api,
 * mac (known from an earlier session on this connection, or null), admitted
 * (the server already recorded this restart), override, listenMs, terminal }.
 * steps(loader, mac) runs only once the server has admitted the restart.
 * Always leaves by a hard reset, which boots the firmware, and reports that boot.
 */
export async function session(ctx, steps) {
    const { esptool, port, api, override = false } = ctx;
    needAck(ctx);
    let restart = {};
    if (ctx.mac && !ctx.admitted) {
        restart = await api('POST', '/api/esp-serial/browser/admit',
                            { mac: ctx.mac, acknowledge_restart: ctx.acknowledge === true, override_cooldown: override });
    }
    const transport = new esptool.Transport(port, false);
    const loader = new esptool.ESPLoader({ transport, baudrate: BAUD, romBaudrate: 115200, terminal: ctx.terminal });
    let mac = null, value, failure = null, connected = false;
    try {
        await loader.main('default_reset');
        connected = true;
        mac = normMac(await loader.chip.readMac(loader));
        if (!mac) throw new Error('The speaker did not report its MAC');
        if (ctx.mac && mac !== ctx.mac) {
            throw new Error(`This is ${mac}, not the speaker ${ctx.mac} that was checked. Nothing was written.`);
        }
        if (!ctx.mac) {
            restart = await api('POST', '/api/esp-serial/browser/admit',
                                { mac, acknowledge_restart: ctx.acknowledge === true, override_cooldown: override, connected: true });
            if (restart.cooldown_violated_s) {
                throw new Error(`ZMM restarted this speaker less than 2 minutes ago; connecting restarted it again. `
                    + `Nothing else was done. Wait ${restart.cooldown_violated_s} s before the next step.`);
            }
        }
        value = await steps(loader, mac);
    } catch (e) { failure = e; }
    let bootText = '', bootError = null;
    try {                                       // also after a failed connect: it may have left download mode on
        transport.flushInput();
        await loader.after('hard_reset');
        await sleep(ctx.listenMs ?? BOOT_LISTEN_MS);   // the port stays open, so the boot log lands in its buffer
        bootText = new TextDecoder().decode(transport.peek());
    } catch (e) { bootError = e.message; failure = failure || e; }
    try { await transport.disconnect(); } catch { /* already closed */ }
    if (mac && connected) {
        try { restart = { ...restart, ...await api('POST', '/api/esp-serial/browser/boot', { mac, log: bootText }) }; }
        catch (e) { bootError = bootError || e.message; }
    }
    restart = { ...restart, boot_log_error: bootError };
    if (failure) { failure.restart = restart; failure.mac = mac; throw failure; }
    return { mac, value, restart };
}

async function flashBytes(loader) {
    const detected = await loader.detectFlashSize();
    const size = detected ? loader.flashSizeBytes(detected) : 0;
    return size > 0 ? size : 0;
}

export async function info(ctx) {
    return session(ctx, async (loader, mac) => ({
        chip: { type: loader.chip.CHIP_NAME, description: await loader.chip.getChipDescription(loader), mac },
        flash: { detected_size: await loader.detectFlashSize() },
    }));
}

/** Read the whole flash (the stub MD5-checks it), then upload it with its digest. */
export async function backup(ctx, onProgress) {
    const out = await session(ctx, async loader => {
        const size = await flashBytes(loader);
        if (!size) throw new Error('esptool-js did not report the flash size');
        const data = await loader.readFlash(0, size, (_p, got, total) => onProgress?.(got, total));
        return { data, chip: loader.chip.CHIP_NAME };
    });
    const { data, chip } = out.value;
    const sha = await sha256Hex(data);
    const meta = await ctx.api('POST', `/api/esp-serial/browser/backups?mac=${encodeURIComponent(out.mac)}&chip=${encodeURIComponent(chip)}`,
                               null, data, { 'X-Content-SHA256': sha });
    return { ...meta, restart: out.restart };
}

/**
 * The server checks everything and records the restart before the port is touched;
 * the image is fetched and its digest checked first, so nothing half-arrived is written.
 */
export async function flash(ctx, { source, confirm, fetchBytes }, onProgress) {
    needAck(ctx);
    if (!ctx.mac) throw new Error('Read device info or take a backup first, so ZMM knows which speaker this is.');
    const [kind, id] = String(source || '').split(':');
    const url = kind === 'image' ? `/api/esp-serial/images/${encodeURIComponent(id)}/download`
        : kind === 'backup' ? `/api/esp-serial/backups/${encodeURIComponent(id)}/download` : null;
    if (!url) throw new Error('Choose an uploaded image or a backup');
    const lib = await ctx.api('GET', '/api/esp-serial/library');
    const meta = [...lib.images, ...lib.backups].find(m => m.kind === kind && m.id === id);
    if (!meta) throw new Error(`No ${kind} ${id}`);
    const data = await fetchBytes(url);
    if (data.length !== meta.bytes || await sha256Hex(data) !== meta.sha256) {
        throw new Error('The image arrived damaged; nothing was written. The speaker was not restarted.');
    }
    const check = await ctx.api('POST', '/api/esp-serial/browser/flash', {
        mac: ctx.mac, source, confirm, acknowledge_restart: ctx.acknowledge === true, override_cooldown: !!ctx.override });
    if (check.source.sha256 !== meta.sha256) throw new Error('The image changed on the server; try again.');
    const out = await session({ ...ctx, admitted: true }, async loader => {
        const size = await flashBytes(loader);
        if (size && data.length > size) throw new Error(`The image (${data.length} bytes) is larger than the flash (${size})`);
        await loader.writeFlash({
            fileArray: [{ data, address: 0 }], flashMode: 'keep', flashFreq: 'keep', flashSize: 'keep',
            eraseAll: false, compress: true, reportProgress: (_i, written, total) => onProgress?.(written, total),
        });
        return { verified: true, bytes: data.length };   // writeFlash throws when the chip's MD5 differs
    });
    return { ...out.value, source, restart: { ...check, ...out.restart } };
}
