/**
 * settings.js
 * Rich Settings Panel - Config / Security / Spectrum tabs
 * Replaces the raw YAML textarea with a structured form UI.
 */

const log = zmmLog('settings');


 import { createChart } from './chart-utils.js';
 import { confirmDialog } from './dialogs.js';
 import { jsArg } from './utils.js';
 import { lanSectionHtml, loadLanSection, setLanEnabled } from './lan-devices-settings.js';
import { espSerialSectionHtml, loadEspSerialSection } from './esp-serial-settings.js';
 import { initBackupSchedule } from './backup-schedule.js';
 import { blockIfRestartForbidden, restartBlockedText, applyRestartGuard,
          startRestartGuardWatch, stopRestartGuardWatch } from './restart-guard.js';


let _spectrumChart = null;   // ECharts: live channel-energy bar chart
let _historyChart = null;    // ECharts: live spectrum box-plot
let _spectrumData = {};
let _currentConfig = {};


export function initSettings() {
    const tab = document.querySelector('[data-bs-target="#settings"]');
    if (tab) {
        tab.addEventListener('shown.bs.tab', () => {
            loadSettingsPanel();
            // Only poll the restart guard while Settings is actually visible —
            // it is the only tab with restart controls.
            startRestartGuardWatch();
        });
        tab.addEventListener('hidden.bs.tab', () => stopRestartGuardWatch());
    }
}

export async function loadSettingsPanel() {
    await loadStructuredConfig();
    renderBackupRestoreSection();
}

// STRUCTURED CONFIG LOAD / SAVE

async function loadStructuredConfig() {
    try {
        const res = await fetch('/api/config/structured');
        const data = await res.json();
        if (!data.success) {
            showSettingsAlert('danger', 'Failed to load config: ' + data.error);
            return;
        }
        _currentConfig = data.config;
        renderConfigTab(data.config);
        renderKeysTab(data.config);
        renderApisTab(data.config);
    } catch (e) {
        showSettingsAlert('danger', 'Error loading config: ' + e.message);
    }
}


async function saveStructuredConfig(silent = false) {
    const config = collectFormValues();
    try {
        const res = await fetch('/api/config/structured', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ config })
        });
        const data = await res.json();
        if (data.success) {
            if (!silent) showSettingsAlert('success', 'Configuration saved. Restart the service to apply.');
            return true;
        }
        showSettingsAlert('danger', 'Save failed: ' + data.error);
        return false;
    } catch (e) {
        showSettingsAlert('danger', 'Error saving: ' + e.message);
        return false;
    }
}

// CONFIG TAB RENDER

function renderConfigTab(config) {
    const z = config.zigbee || {};
    const m = config.mqtt || {};
    const w = config.web || {};
    const l = config.logging || {};
    const o = config.ota || {};
    const ha = config.homeassistant || {};

    const el = document.getElementById('configFormBody');
    if (!el) return;

    // Internal tabs — one pane per section instead of one long scroll.
    // All panes stay in the DOM, so Save (collectFormValues) sees every field.
    el.innerHTML = `
    <ul class="nav nav-tabs mb-3 zmm-icon-rail" role="tablist">
      <li class="nav-item d-md-none rail-toggle-item">
        <button class="nav-link rail-toggle" type="button" title="Toggle tab labels" aria-label="Toggle tab labels"
                onclick="this.closest('ul').classList.toggle('labels-expanded')">
          <i class="fas fa-text-width"></i>
        </button>
      </li>
      <li class="nav-item">
        <button class="nav-link active" data-bs-toggle="tab" data-bs-target="#cfgPaneZigbee" type="button">
          <i class="fas fa-broadcast-tower me-1"></i> <span class="tab-label">Zigbee Radio</span>
        </button>
      </li>
      <li class="nav-item">
        <button class="nav-link" data-bs-toggle="tab" data-bs-target="#cfgPaneMqtt" type="button">
          <i class="fas fa-network-wired me-1"></i> <span class="tab-label">MQTT</span>
        </button>
      </li>
      <li class="nav-item">
        <button class="nav-link" data-bs-toggle="tab" data-bs-target="#cfgPaneHa" type="button">
          <i class="fas fa-home me-1"></i> <span class="tab-label">Home Assistant</span>
        </button>
      </li>
      <li class="nav-item">
        <button class="nav-link" data-bs-toggle="tab" data-bs-target="#cfgPaneWeb" type="button">
          <i class="fas fa-globe me-1"></i> <span class="tab-label">Web</span>
        </button>
      </li>
      <li class="nav-item">
        <button class="nav-link" data-bs-toggle="tab" data-bs-target="#cfgPaneOta" type="button">
          <i class="fas fa-cloud-arrow-down me-1"></i> <span class="tab-label">OTA</span>
        </button>
      </li>
      <li class="nav-item">
        <button class="nav-link" data-bs-toggle="tab" data-bs-target="#cfgPaneBackup" type="button">
          <i class="fas fa-database me-1"></i> <span class="tab-label">Backup</span>
        </button>
      </li>
    </ul>
    <div class="tab-content">

    <!-- ZIGBEE PANE -->
    <div class="tab-pane fade show active" id="cfgPaneZigbee">
    <div class="row g-3 mb-4">
      <div class="col-md-5">
        <label class="form-label small fw-semibold">Serial Port</label>
        <input type="text" class="form-control" id="cfg_port" value="${z.port || ''}" placeholder="/dev/ttyACM0">
        <div class="form-text">Serial path or socket URI (e.g. <code>socket://127.0.0.1:9999</code> for MultiPAN)</div>
      </div>
      <div class="col-md-3">
        <label class="form-label small fw-semibold">Radio Type</label>
        <select class="form-select" id="cfg_radio_type">
          ${['auto','ezsp','znp','deconz'].map(t =>
            `<option value="${t}" ${z.radio_type === t ? 'selected' : ''}>${t}</option>`
          ).join('')}
        </select>
      </div>
      <div class="col-md-2">
        <label class="form-label small fw-semibold">Channel</label>
        <select class="form-select" id="cfg_channel">
          ${Array.from({length: 16}, (_, i) => i + 11).map(ch =>
            `<option value="${ch}" ${z.channel == ch ? 'selected' : ''}>${ch}</option>`
          ).join('')}
        </select>
      </div>
      <div class="col-md-2">
        <label class="form-label small fw-semibold">Topology Scan (s)</label>
        <input type="number" class="form-control" id="cfg_topology_scan_interval"
               value="${z.topology_scan_interval || 120}" min="0">
      </div>
    </div>
    </div>

    <!-- MQTT PANE -->
    <div class="tab-pane fade" id="cfgPaneMqtt">
    <div class="d-flex align-items-center justify-content-between mb-2">
      <span class="fw-semibold"><i class="fas fa-network-wired me-1"></i> MQTT Broker</span>
      <div class="form-check form-switch mb-0">
        <input class="form-check-input" type="checkbox" id="cfg_mqtt_enabled"
               ${m.enabled !== false ? 'checked' : ''}>
        <label class="form-check-label small text-muted" for="cfg_mqtt_enabled">Enable</label>
      </div>
    </div>
    <p class="text-muted small mb-2">
      Publishes device state and accepts commands over MQTT. Disabling also turns off
      everything carried over MQTT — Home Assistant discovery, presence and zone
      publishing. Requires a service restart to apply.
    </p>
    <div class="row g-3 mb-4">
      <div class="col-md-4">
        <label class="form-label small fw-semibold">Broker Host</label>
        <input type="text" class="form-control" id="cfg_mqtt_host" value="${m.broker_host || ''}">
      </div>
      <div class="col-md-2">
        <label class="form-label small fw-semibold">Port</label>
        <input type="number" class="form-control" id="cfg_mqtt_port" value="${m.broker_port || 1883}">
      </div>
      <div class="col-md-3">
        <label class="form-label small fw-semibold">Username</label>
        <input type="text" class="form-control" id="cfg_mqtt_username" value="${m.username || ''}">
      </div>
      <div class="col-md-3">
        <label class="form-label small fw-semibold">Password</label>
        <input type="password" class="form-control" id="cfg_mqtt_password" value="${m.password || ''}"
               placeholder="(unchanged)">
      </div>
      <div class="col-md-4">
        <label class="form-label small fw-semibold">Base Topic</label>
        <input type="text" class="form-control" id="cfg_mqtt_base_topic" value="${m.base_topic || 'zigbee_manager'}">
      </div>
    </div>
    </div>

    <!-- HOME ASSISTANT PANE -->
    <div class="tab-pane fade" id="cfgPaneHa">
    <div class="d-flex align-items-center justify-content-between mb-2">
      <span class="fw-semibold"><i class="fas fa-home me-1"></i> Home Assistant</span>
      <div class="form-check form-switch mb-0">
        <input class="form-check-input" type="checkbox" id="cfg_ha_enabled"
               ${ha.enabled !== false ? 'checked' : ''}>
        <label class="form-check-label small text-muted" for="cfg_ha_enabled">Enable</label>
      </div>
    </div>
    <p class="text-muted small mb-2">
      Exposes devices, groups, zones and presence to Home Assistant via MQTT
      discovery (<code>homeassistant/…</code> topics) and listens for HA commands
      and its birth message. Needs MQTT enabled to do anything. When disabled,
      nothing is published to or read from the <code>homeassistant/</code> topics —
      plain state publishing on the base topic keeps working.
      Requires a service restart to apply.
    </p>
    ${m.enabled === false ? `
    <div class="alert alert-warning py-2 small mb-0">
      <i class="fas fa-exclamation-triangle me-1"></i>
      MQTT is currently disabled — Home Assistant integration is inactive
      regardless of this switch.
    </div>` : ''}
    </div>

    <!-- WEB PANE -->
    <div class="tab-pane fade" id="cfgPaneWeb">
    <div class="row g-3 mb-4">
      <div class="col-md-3">
        <label class="form-label small fw-semibold">Host</label>
        <input type="text" class="form-control" id="cfg_web_host" value="${w.host || '0.0.0.0'}">
      </div>
      <div class="col-md-2">
        <label class="form-label small fw-semibold">Port</label>
        <input type="number" class="form-control" id="cfg_web_port" value="${w.port || 8000}">
      </div>
      <div class="col-md-3">
        <label class="form-label small fw-semibold">Log Level</label>
        <select class="form-select" id="cfg_log_level">
          ${['DEBUG','INFO','WARNING','ERROR'].map(lv =>
            `<option value="${lv}" ${l.level === lv ? 'selected' : ''}>${lv}</option>`
          ).join('')}
        </select>
      </div>
    </div>
    </div>

    <!-- OTA PANE -->
    <div class="tab-pane fade" id="cfgPaneOta">
    <p class="text-muted small mb-2">
      Extra firmware providers consulted by zigpy when checking for updates.
      The built-in defaults (IKEA, LEDVANCE, Sonoff, Inovelli, etc.) are always
      active unless explicitly disabled. The local <code>./data/ota_firmware</code>
      directory is auto-attached at runtime — don't add it here.
    </p>
    <div class="row g-3 mb-3">
      <div class="col-md-3">
        <label class="form-label small fw-semibold">OTA Enabled</label>
        <div class="form-check form-switch mt-1">
          <input class="form-check-input" type="checkbox" id="cfg_ota_enabled"
                 ${o.enabled !== false ? 'checked' : ''}>
        </div>
      </div>
      <div class="col-md-9">
        <label class="form-label small fw-semibold">Disable Default Providers</label>
        <input type="text" class="form-control" id="cfg_ota_disable_defaults"
               value="${(o.disable_default_providers || []).join(', ')}"
               placeholder="comma-separated, e.g. ledvance, inovelli">
        <div class="form-text">Names of zigpy's built-in providers to suppress. Leave blank for none.</div>
      </div>
    </div>

    <div class="card border-secondary-subtle mb-2">
      <div class="card-header py-2 d-flex justify-content-between align-items-center bg-light">
        <span class="small fw-semibold">
          <i class="fas fa-list me-1"></i> Extra Providers
        </span>
        <button type="button" class="btn btn-outline-primary btn-sm" onclick="addOtaProviderRow()">
          <i class="fas fa-plus me-1"></i> Add Provider
        </button>
      </div>
      <div class="card-body p-2" id="otaProvidersBody">
        <!-- rows injected by renderOtaProviderRows() -->
      </div>
    </div>
    <div class="form-text mb-4">
      Common <code>type</code> values: <code>z2m</code> (Zigbee2MQTT remote index),
      <code>zigpy</code> (legacy provider name), <code>advanced</code>
      (local directory — point <code>path</code> at it), <code>salus</code>,
      <code>thirdreality</code>, <code>sonoff</code>. Each entry is passed
      verbatim to zigpy.
    </div>
    </div>

    <!-- BACKUP PANE (filled by renderBackupRestoreSection) -->
    <div class="tab-pane fade" id="cfgPaneBackup">
      <div id="backupRestoreBody"></div>
    </div>

    </div>
    `;

    // Now that the OTA section markup is in the DOM, populate the rows.
    renderOtaProviderRows(o.extra_providers || []);
}

// OTA PROVIDER ROWS

// Known zigpy provider types. Free-text input is still allowed so future
// types in newer zigpy versions don't require a UI release.
const OTA_PROVIDER_TYPES = [
    'z2m',
    'zigpy',
    'advanced',
    'salus',
    'sonoff',
    'thirdreality',
    'inovelli',
    'ikea',
    'ledvance',
];

function renderOtaProviderRows(providers) {
    const body = document.getElementById('otaProvidersBody');
    if (!body) return;
    ensureOtaTypeDatalist();
    if (!providers || providers.length === 0) {
        body.innerHTML = `<div class="text-muted small fst-italic px-2 py-1">
            No extra providers configured. Click "Add Provider" to add one.
        </div>`;
        return;
    }
    body.innerHTML = providers.map((p, idx) => otaProviderRowHtml(p, idx)).join('');
}

function otaProviderRowHtml(p, idx) {
    const type = (p && p.type) || '';
    // Known top-level fields we render with dedicated inputs
    const known = new Set(['type', 'url', 'path']);
    const url = (p && p.url) || '';
    const path = (p && p.path) || '';
    // Anything else (warning, manuf_id, etc.) goes into the JSON extras box
    const extras = {};
    if (p && typeof p === 'object') {
        for (const [k, v] of Object.entries(p)) {
            if (!known.has(k)) extras[k] = v;
        }
    }
    const extrasJson = Object.keys(extras).length > 0
        ? JSON.stringify(extras, null, 0)
        : '';

    // Type input uses a datalist (#otaProviderTypeList) for autocomplete
    // while still allowing free text for forward-compat with new zigpy types.

    return `
    <div class="row g-2 align-items-start ota-provider-row mb-2 pb-2 border-bottom"
         data-ota-idx="${idx}">
      <div class="col-md-2">
        <label class="form-label x-small mb-0 fw-semibold">Type</label>
        <input type="text" class="form-control form-control-sm ota-prov-type"
               list="otaProviderTypeList"
               value="${escapeAttr(type)}"
               placeholder="z2m">
      </div>
      <div class="col-md-4">
        <label class="form-label x-small mb-0 fw-semibold">URL</label>
        <input type="text" class="form-control form-control-sm ota-prov-url"
               value="${escapeAttr(url)}"
               placeholder="(optional, for index-based providers)">
      </div>
      <div class="col-md-3">
        <label class="form-label x-small mb-0 fw-semibold">Path</label>
        <input type="text" class="form-control form-control-sm ota-prov-path"
               value="${escapeAttr(path)}"
               placeholder="(optional, for advanced provider)">
      </div>
      <div class="col-md-2">
        <label class="form-label x-small mb-0 fw-semibold">Extra (JSON)</label>
        <input type="text" class="form-control form-control-sm font-monospace ota-prov-extras"
               value="${escapeAttr(extrasJson)}"
               placeholder='{"manuf_id":4476}'>
      </div>
      <div class="col-md-1 d-flex align-items-end">
        <button type="button"
                class="btn btn-outline-danger btn-sm w-100"
                onclick="removeOtaProviderRow(${idx})"
                title="Remove this provider">
          <i class="fas fa-trash"></i>
        </button>
      </div>
    </div>
    `;
}

function escapeAttr(s) {
    return String(s ?? '')
        .replace(/&/g, '&amp;')
        .replace(/"/g, '&quot;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;');
}

window.addOtaProviderRow = function() {
    const current = collectOtaProviderRows();
    current.push({ type: '' });
    renderOtaProviderRows(current);
    // Datalist injected on first call
    ensureOtaTypeDatalist();
};

window.removeOtaProviderRow = function(idx) {
    const current = collectOtaProviderRows();
    current.splice(idx, 1);
    renderOtaProviderRows(current);
};

function ensureOtaTypeDatalist() {
    if (document.getElementById('otaProviderTypeList')) return;
    const dl = document.createElement('datalist');
    dl.id = 'otaProviderTypeList';
    dl.innerHTML = OTA_PROVIDER_TYPES.map(t => `<option value="${t}">`).join('');
    document.body.appendChild(dl);
}

function collectOtaProviderRows() {
    const rows = document.querySelectorAll('#otaProvidersBody .ota-provider-row');
    const out = [];
    rows.forEach(row => {
        const type = row.querySelector('.ota-prov-type')?.value?.trim() || '';
        const url = row.querySelector('.ota-prov-url')?.value?.trim() || '';
        const path = row.querySelector('.ota-prov-path')?.value?.trim() || '';
        const extrasRaw = row.querySelector('.ota-prov-extras')?.value?.trim() || '';

        // Skip wholly-empty rows so a stray click on Add doesn't pollute the YAML
        if (!type && !url && !path && !extrasRaw) return;

        const entry = {};
        if (type) entry.type = type;
        if (url) entry.url = url;
        if (path) entry.path = path;

        if (extrasRaw) {
            try {
                const parsed = JSON.parse(extrasRaw);
                if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
                    Object.assign(entry, parsed);
                }
            } catch (e) {
                // Surface the parse error inline rather than silently dropping
                log.warn('OTA provider extras JSON parse failed:', extrasRaw, e);
                row.querySelector('.ota-prov-extras')?.classList.add('is-invalid');
            }
        }
        out.push(entry);
    });
    return out;
}

// KEY AND ID (Settings → Network): the Zigbee PAN IDs and network key

function renderKeysTab(config) {
    const z = config.zigbee || {};
    const el = document.getElementById('securityFormBody');
    if (!el) return;

    el.innerHTML = `
    <div class="alert alert-warning small mb-4">
      <i class="fas fa-exclamation-triangle me-1"></i>
      <strong>Warning:</strong> Changing PAN ID or Network Key will disconnect all paired devices.
      They will need to be re-paired.
    </div>

    <!-- PAN ID -->
    <div class="mb-4">
      <label class="form-label fw-semibold">PAN ID (16-bit hex)</label>
      <div class="input-group">
        <span class="input-group-text text-muted">0x</span>
        <input type="text" class="form-control font-monospace" id="cfg_pan_id"
               value="${z.pan_id || ''}" maxlength="4" placeholder="A1B2"
               pattern="[0-9A-Fa-f]{4}">
        <button class="btn btn-outline-secondary btn-sm" onclick="regenCredential('pan_id')"
                title="Generate random PAN ID">
          <i class="fas fa-sync-alt"></i> Regenerate
        </button>
      </div>
      <div class="form-text">4-character hex. Must be unique on your 2.4GHz network.</div>
    </div>

    <!-- EXTENDED PAN ID -->
    <div class="mb-4">
      <label class="form-label fw-semibold">Extended PAN ID (64-bit)</label>
      <div class="input-group">
        <input type="text" class="form-control font-monospace" id="cfg_extended_pan_id"
               value="${z.extended_pan_id_hex || ''}" maxlength="16" placeholder="16 hex characters">
        <button class="btn btn-outline-secondary btn-sm" onclick="regenCredential('extended_pan_id')"
                title="Generate random Extended PAN ID">
          <i class="fas fa-sync-alt"></i> Regenerate
        </button>
      </div>
      <div class="form-text">16-character hex (8 bytes). Stored as byte array in config.</div>
    </div>

    <!-- NETWORK KEY -->
    <div class="mb-4">
      <label class="form-label fw-semibold">Network Key (128-bit)</label>
      <div class="input-group">
        <input type="password" class="form-control font-monospace" id="cfg_network_key"
               value="${z.network_key_hex || ''}" maxlength="32"
               placeholder="32 hex characters (leave blank to keep current)">
        <button class="btn btn-outline-secondary btn-sm"
                onclick="document.getElementById('cfg_network_key').type === 'password'
                  ? (document.getElementById('cfg_network_key').type='text', this.innerHTML='<i class=\\'fas fa-eye-slash\\'></i>')
                  : (document.getElementById('cfg_network_key').type='password', this.innerHTML='<i class=\\'fas fa-eye\\'></i>')"
                title="Toggle visibility">
          <i class="fas fa-eye"></i>
        </button>
        <button class="btn btn-outline-danger btn-sm" onclick="regenCredential('network_key')"
                title="Generate new random network key">
          <i class="fas fa-sync-alt"></i> Regenerate
        </button>
      </div>
      <div class="form-text">32-character hex (16 bytes). Changing this requires re-pairing ALL devices.</div>
    </div>

    <div id="regenResult" class="mt-2"></div>
    `;
}


// EXTERNAL APIs TAB
//
// Each supported API is one registry entry; the user picks which ones get a
// sub-tab and the choice persists as ui.enabled_apis in config.yaml.
//
//   collect()      config slice this pane saves. Save only collects panes that
//                  are in the DOM — collectFormValues' fallbacks would otherwise
//                  send enabled:false for every hidden integration.
//   disablePatch   config slice written when the tab is removed, or null when
//                  the API has nothing in config.yaml to switch off (AC units
//                  and Fuel credentials live behind their own endpoints).
//   onRemove       async switch-off for APIs that save through their own
//                  endpoint instead of the structured config (Blueair).
//   isConfigured   picks the default tabs before ui.enabled_apis exists;
//                  null = state not in config, so the tab is shown.
//   mediaEngine    runs inside MediaService, which only starts with media.enabled.

const API_PROVIDERS = [
    {
        id: 'weather', label: 'Weather', icon: 'fa-cloud-sun',
        render: c => renderWeatherSection(c),
        onShow: () => loadWeatherStatus(),
        collect: () => ({
            weather: {
                enabled: document.getElementById('cfg_weather_enabled')?.checked ?? false,
                latitude: parseFloat(document.getElementById('cfg_weather_lat')?.value) || null,
                longitude: parseFloat(document.getElementById('cfg_weather_lon')?.value) || null,
                poll_interval_minutes: Number(document.getElementById('cfg_weather_interval')?.value) || 30,
                mqtt_publish: document.getElementById('cfg_weather_mqtt')?.checked ?? false,
            },
        }),
        disablePatch: { weather: { enabled: false } },
        isConfigured: c => !!c.weather?.enabled,
    },
    {
        id: 'casting', label: 'Casting', icon: 'fa-volume-up', mediaEngine: true,
        render: c => renderCastingSection(c),
        collect: () => ({
            media: {
                enabled: document.getElementById('cfg_media_enabled')?.checked ?? false,
                poll_interval_seconds: Number(document.getElementById('cfg_media_poll')?.value) || 10,
                adopt_sessions: document.getElementById('cfg_media_adopt')?.checked ?? true,
                cast: {
                    enabled: document.getElementById('cfg_media_cast_enabled')?.checked ?? true,
                    app_id: document.getElementById('cfg_media_cast_appid')?.value?.trim() || 'CC1AD845',
                    lyrics_app_id: document.getElementById('cfg_media_cast_lyrics_appid')?.value?.trim() || '',
                },
                tts: {
                    base_url: document.getElementById('cfg_media_tts_base')?.value?.trim()
                        || 'https://translate.google.com/translate_tts',
                    lang: document.getElementById('cfg_media_tts_lang')?.value?.trim() || 'en',
                },
            },
        }),
        disablePatch: { media: { cast: { enabled: false } } },
        isConfigured: c => !!c.media?.enabled && c.media.cast?.enabled !== false,
    },
    {
        id: 'wiim', label: 'WiiM', icon: 'fa-compact-disc', mediaEngine: true,
        render: c => renderWiimSection(c),
        onShow: () => loadWiimPlayers(),
        collect: () => ({
            media: {
                wiim: {
                    enabled: document.getElementById('cfg_media_wiim_enabled')?.checked ?? false,
                    discovery: document.getElementById('cfg_media_wiim_discovery')?.checked ?? true,
                    devices: (document.getElementById('cfg_media_wiim_devices')?.value || '')
                        .split('\n').map(s => s.trim()).filter(Boolean),
                },
            },
        }),
        disablePatch: { media: { wiim: { enabled: false } } },
        isConfigured: c => !!c.media?.enabled && c.media.wiim?.enabled !== false,
    },
    {
        id: 'sonos', label: 'Sonos', icon: 'fa-house-signal', mediaEngine: true,
        render: c => renderSonosSection(c),
        onShow: () => loadSonosPlayers(),
        collect: () => ({
            media: {
                sonos: {
                    enabled: document.getElementById('cfg_media_sonos_enabled')?.checked ?? false,
                    discovery: document.getElementById('cfg_media_sonos_discovery')?.checked ?? true,
                    devices: (document.getElementById('cfg_media_sonos_devices')?.value || '')
                        .split('\n').map(s => s.trim()).filter(Boolean),
                },
            },
        }),
        disablePatch: { media: { sonos: { enabled: false } } },
        isConfigured: c => !!c.media?.enabled && !!c.media.sonos?.enabled,
    },
    {
        id: 'airplay', label: 'AirPlay', icon: 'fa-apple', iconStyle: 'fab', mediaEngine: true,
        render: c => renderAirPlaySection(c),
        onShow: () => loadAirPlayDevices(),
        collect: () => ({
            media: {
                airplay: {
                    enabled: document.getElementById('cfg_media_airplay_enabled')?.checked ?? false,
                    discovery: document.getElementById('cfg_media_airplay_discovery')?.checked ?? true,
                    devices: (document.getElementById('cfg_media_airplay_devices')?.value || '')
                        .split('\n').map(s => s.trim()).filter(Boolean),
                },
            },
        }),
        disablePatch: { media: { airplay: { enabled: false } } },
        isConfigured: c => !!c.media?.enabled && !!c.media.airplay?.enabled,
    },
    {
        id: 'radio', label: 'Radio Browser', icon: 'fa-broadcast-tower', mediaEngine: true,
        render: c => renderRadioBrowserSection(c),
        collect: () => ({
            media: {
                radio_browser: {
                    enabled: document.getElementById('cfg_media_rb_enabled')?.checked ?? true,
                },
            },
        }),
        disablePatch: { media: { radio_browser: { enabled: false } } },
        isConfigured: c => !!c.media?.enabled && c.media.radio_browser?.enabled !== false,
    },
    {
        id: 'tidal', label: 'Tidal', icon: 'fa-music', mediaEngine: true,
        render: c => renderTidalSection(c),
        onShow: () => { loadTidalStatus(); loadTidalAccounts(); },
        collect: () => ({
            media: {
                tidal: {
                    enabled: document.getElementById('cfg_media_tidal_enabled')?.checked ?? false,
                    quality: document.getElementById('cfg_media_tidal_quality')?.value || 'high',
                    manifest_base_url: document.getElementById('cfg_media_tidal_manifest')?.value?.trim() || '',
                },
            },
        }),
        disablePatch: { media: { tidal: { enabled: false } } },
        isConfigured: c => !!c.media?.tidal?.enabled,
    },
    {
        id: 'ac', label: 'Air Con', icon: 'fa-snowflake',
        render: () => renderAcSection(),
        onShow: () => window.loadAcUnits(),
        collect: () => ({}),
        disablePatch: null,
        isConfigured: () => null,
    },
    {
        id: 'energy', label: 'Energy', icon: 'fa-plug',
        render: c => renderOctopusSection(c),
        onShow: () => loadOctopusStatus(),
        collect: () => {
            const get = id => document.getElementById(id)?.value?.trim() ?? null;
            const getNum = id => { const v = get(id); return v !== null ? Number(v) : null; };
            return {
                octopus: {
                    enabled: document.getElementById('cfg_octopus_enabled')?.checked ?? false,
                    // Blank = keep the stored key (backend skips falsy)
                    api_key: get('cfg_octopus_api_key') || '',
                    account_number: get('cfg_octopus_account') ?? '',
                    gas_unit: get('cfg_octopus_gas_unit') || 'auto',
                    gas_calorific_value: getNum('cfg_octopus_cv') || 39.5,
                    consumption_poll_minutes: getNum('cfg_octopus_cons_poll') || 30,
                    backfill_days: getNum('cfg_octopus_backfill') || 90,
                    home_mini: document.getElementById('cfg_octopus_home_mini')?.checked ?? false,
                    telemetry_poll_minutes: getNum('cfg_octopus_tele_poll') || 5,
                    retention_days: getNum('cfg_octopus_retention') || 400,
                },
            };
        },
        disablePatch: { octopus: { enabled: false } },
        isConfigured: c => !!c.octopus?.enabled,
    },
    {
        id: 'blueair', label: 'Blueair', icon: 'fa-wind',
        render: () => renderBlueairSection(),
        onShow: () => loadBlueairConfig(),
        // Saves through its own button: the password must never ride along
        // with the main Save, and changes apply without a restart.
        collect: () => ({}),
        disablePatch: null,
        onRemove: () => _blueairPost('/api/blueair/config', { enabled: false }),
        isConfigured: c => !!c.blueair?.enabled,
    },
    {
        id: 'homekit', label: 'HomeKit', icon: 'fa-tv',
        render: () => renderHomekitSection(),
        onShow: () => loadHomekitConfig(),
        // Own endpoints: pairing keys never ride along with the main Save.
        collect: () => ({}),
        disablePatch: null,
        onRemove: () => _blueairPost('/api/homekit/config', { enabled: false }),
        isConfigured: c => !!c.homekit?.enabled,
    },
    {
        id: 'shelly', label: 'Shelly', icon: 'fa-plug-circle-bolt',
        render: () => lanSectionHtml('shelly'),
        onShow: () => loadLanSection('shelly'),
        // Own endpoints: device passwords never ride along with the main Save.
        collect: () => ({}),
        disablePatch: null,
        isConfigured: () => null,
    },
    {
        id: 'esphome', label: 'ESPHome', icon: 'fa-microchip',
        render: () => lanSectionHtml('esphome'),
        onShow: () => loadLanSection('esphome'),
        collect: () => ({}),
        disablePatch: null,
        isConfigured: () => null,
    },
    {
        id: 'huesync', label: 'Hue Sync', icon: 'fa-display',
        render: () => lanSectionHtml('huesync'),
        onShow: () => loadLanSection('huesync'),
        collect: () => ({}),
        disablePatch: null,
        onRemove: () => setLanEnabled('huesync', false),
        isConfigured: () => false,
    },
    {
        // Own endpoints, nothing in config.yaml; shown only once picked under Add API.
        id: 'speakers', label: 'Speakers', icon: 'fa-microphone-lines',
        render: () => espSerialSectionHtml(),
        onShow: () => loadEspSerialSection(),
        collect: () => ({}),
        disablePatch: null,
        isConfigured: () => false,
    },
    {
        id: 'fuel', label: 'Fuel', icon: 'fa-gas-pump',
        render: () => renderFuelRegionSection() + renderFuelFinderSection(),
        onShow: () => { loadFuelRegion(); loadFuelFinderConfig(); },
        collect: () => ({}),
        disablePatch: null,
        isConfigured: () => null,
    },
    {
        id: 'security', label: 'Security', icon: 'fa-shield-alt',
        render: c => renderSecuritySection(c),
        onShow: () => SECURITY_PROVIDERS.forEach(p => p.onShow?.()),
        collect: () => {
            const get = id => document.getElementById(id)?.value?.trim() ?? null;
            return {
                security: {
                    nuki: {
                        enabled: document.getElementById('cfg_nuki_enabled')?.checked ?? false,
                        bridge: {
                            enabled: document.getElementById('cfg_nuki_bridge_enabled')?.checked ?? true,
                            host: get('cfg_nuki_bridge_host') ?? '',
                            port: Number(get('cfg_nuki_bridge_port')) || 8080,
                            // Blank = keep the stored token (backend skips falsy)
                            token: get('cfg_nuki_bridge_token') || '',
                            hashed_token: document.getElementById('cfg_nuki_bridge_hashed')?.checked ?? true,
                        },
                        matter: {
                            enabled: document.getElementById('cfg_nuki_matter_enabled')?.checked ?? true,
                        },
                    },
                    yale: {
                        enabled: document.getElementById('cfg_yale_enabled')?.checked ?? false,
                        matter: {
                            enabled: document.getElementById('cfg_yale_matter_enabled')?.checked ?? true,
                        },
                    },
                },
            };
        },
        disablePatch: { security: { nuki: { enabled: false }, yale: { enabled: false } } },
        isConfigured: c => !!(c.security?.nuki?.enabled || c.security?.yale?.enabled),
    },
];

let _enabledApis = [];

function _apiProvider(id) {
    return API_PROVIDERS.find(p => p.id === id);
}

function _deepMerge(target, src) {
    for (const [k, v] of Object.entries(src || {})) {
        if (v && typeof v === 'object' && !Array.isArray(v)) {
            if (!target[k] || typeof target[k] !== 'object') target[k] = {};
            _deepMerge(target[k], v);
        } else {
            target[k] = v;
        }
    }
    return target;
}

function _initialEnabledApis(config) {
    const saved = config.ui?.enabled_apis;
    if (Array.isArray(saved)) {
        const ids = saved.filter(id => _apiProvider(id));
        // WiiM used to be a block inside Casting. A list saved then has no
        // 'wiim', so an enabled WiiM would lose its settings along with the
        // move — give it its own tab, beside Casting, until removed.
        if (ids.includes('casting') && !ids.includes('wiim')
                && _apiProvider('wiim').isConfigured(config))
            ids.splice(ids.indexOf('casting') + 1, 0, 'wiim');
        return ids;
    }
    return API_PROVIDERS.filter(p => p.isConfigured(config) !== false).map(p => p.id);
}

// Each tab carries a ⋮ menu rather than a bare ×: removing an integration
// switches it off, which is too much for a glyph that sits a few pixels from
// the tab you meant to click. The menu is fixed-positioned so the rail's
// horizontal scroll on mobile does not clip it.
function _apiTabHtml(p, active) {
    const id = w_escape(p.id), label = w_escape(p.label);
    return `
      <li class="nav-item d-flex align-items-center zmm-api-tab" data-api-tab="${id}">
        <button class="nav-link ${active ? 'active' : ''}" data-bs-toggle="tab"
                data-bs-target="#apiPane_${id}" type="button">
          <i class="${p.iconStyle || 'fas'} ${w_escape(p.icon)} me-1"></i> <span class="tab-label">${label}</span>
        </button>
        <div class="dropdown zmm-api-tab-menu">
          <button type="button" class="btn btn-link btn-sm text-muted px-1 py-0"
                  data-bs-toggle="dropdown" data-bs-popper-config='{"strategy":"fixed"}'
                  aria-expanded="false" title="${label} options" aria-label="${label} options">
            <i class="fas fa-ellipsis-vertical"></i>
          </button>
          <ul class="dropdown-menu dropdown-menu-end">
            <li><h6 class="dropdown-header">${label}</h6></li>
            <li><button type="button" class="dropdown-item text-danger"
                        onclick="window.apiRemove('${id}')">
              <i class="fas fa-trash-alt me-2"></i>Remove ${label}</button></li>
          </ul>
        </div>
      </li>`;
}

function _apiPaneHtml(p, config, active) {
    return `<div class="tab-pane fade ${active ? 'show active' : ''}" id="apiPane_${w_escape(p.id)}">${p.render(config)}</div>`;
}

// Loaders run the first time a pane is shown, not for every API up front.
function _wireApiTab(li) {
    const p = _apiProvider(li.dataset.apiTab);
    const btn = li.querySelector('[data-bs-toggle="tab"]');
    if (!p?.onShow || !btn) return;
    let loaded = false;
    btn.addEventListener('shown.bs.tab', () => {
        if (loaded) return;
        loaded = true;
        p.onShow();
    });
    if (btn.classList.contains('active')) { loaded = true; p.onShow(); }
}

function _renderApiAddMenu() {
    const menu = document.getElementById('apiAddMenu');
    const btn = document.getElementById('apiAddBtn');
    if (!menu || !btn) return;
    const available = API_PROVIDERS.filter(p => !_enabledApis.includes(p.id));
    btn.disabled = !available.length;
    menu.innerHTML = available.map(p => `
      <li><button class="dropdown-item" type="button" onclick="window.apiAdd('${w_escape(p.id)}')">
        <i class="${p.iconStyle || 'fas'} ${w_escape(p.icon)} fa-fw me-2"></i>${w_escape(p.label)}
      </button></li>`).join('');
}

function _renderApiEmptyState() {
    const empty = document.getElementById('apiEmptyState');
    if (empty) empty.hidden = _enabledApis.length > 0;
}

function renderApisTab(config) {
    const el = document.getElementById('apisFormBody');
    if (!el) return;

    _enabledApis = _initialEnabledApis(config);
    const selected = _enabledApis.map(_apiProvider);

    // The Add menu sits outside the rail: on mobile the rail scrolls
    // horizontally, which would clip an open dropdown.
    el.innerHTML = `
    <div class="d-flex align-items-start gap-2 mb-3">
      <ul class="nav nav-tabs zmm-icon-rail flex-grow-1" style="min-width:0" role="tablist" id="apiTabRail">
        <li class="nav-item d-md-none rail-toggle-item">
          <button class="nav-link rail-toggle" type="button" title="Toggle tab labels" aria-label="Toggle tab labels"
                  onclick="this.closest('ul').classList.toggle('labels-expanded')">
            <i class="fas fa-text-width"></i>
          </button>
        </li>
        ${selected.map((p, i) => _apiTabHtml(p, i === 0)).join('')}
      </ul>
      <div class="dropdown flex-shrink-0">
        <button class="btn btn-outline-primary btn-sm dropdown-toggle" type="button" id="apiAddBtn"
                data-bs-toggle="dropdown" aria-expanded="false">
          <i class="fas fa-plus me-1"></i><span class="d-none d-sm-inline">Add API</span>
        </button>
        <ul class="dropdown-menu dropdown-menu-end" id="apiAddMenu"></ul>
      </div>
    </div>
    <div id="apiEmptyState" class="text-muted small text-center py-4" ${selected.length ? 'hidden' : ''}>
      No APIs added yet. Use <strong>Add API</strong> to set one up.
    </div>
    <div class="tab-content" id="apiTabContent">
      ${selected.map((p, i) => _apiPaneHtml(p, config, i === 0)).join('')}
    </div>
    `;

    el.querySelectorAll('[data-api-tab]').forEach(_wireApiTab);
    _renderApiAddMenu();
}

// Selection changes save straight away (partial payload — the backend merges
// key by key), so they don't wait on the Save button or disturb unsaved edits
// in other panes.
async function _persistApiSelection(extraPatch) {
    const body = _deepMerge({ ui: { enabled_apis: [..._enabledApis] } }, extraPatch || {});
    const res = await fetch('/api/config/structured', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ config: body }),
    });
    const data = await res.json();
    if (!data.success) throw new Error(data.error || 'save failed');
    _deepMerge(_currentConfig, body);
}

window.apiAdd = async function (id) {
    const p = _apiProvider(id);
    const rail = document.getElementById('apiTabRail');
    const content = document.getElementById('apiTabContent');
    if (!p || !rail || !content || _enabledApis.includes(id)) return;

    _enabledApis.push(id);
    try {
        await _persistApiSelection();
    } catch (e) {
        _enabledApis = _enabledApis.filter(x => x !== id);
        showSettingsAlert('danger', `Could not add ${p.label}: ${e.message}`);
        return;
    }

    rail.insertAdjacentHTML('beforeend', _apiTabHtml(p, false));
    content.insertAdjacentHTML('beforeend', _apiPaneHtml(p, _currentConfig, false));
    const li = rail.querySelector(`[data-api-tab="${CSS.escape(id)}"]`);
    _wireApiTab(li);
    _renderApiAddMenu();
    _renderApiEmptyState();
    bootstrap.Tab.getOrCreateInstance(li.querySelector('[data-bs-toggle="tab"]')).show();
};

window.apiRemove = async function (id) {
    const p = _apiProvider(id);
    if (!p) return;

    const remaining = _enabledApis.filter(x => x !== id);
    let patch = p.disablePatch ? structuredClone(p.disablePatch) : null;
    // The media engine stays on while another media API still needs it.
    if (p.mediaEngine && !remaining.some(x => _apiProvider(x)?.mediaEngine)) {
        patch = _deepMerge(patch || {}, { media: { enabled: false } });
    }

    const message = patch || p.onRemove
        ? `Remove ${p.label}? The integration is switched off and its tab removed. ` +
          `Saved credentials are kept, so adding it back restores them.` +
          (p.onRemove ? '' : ' Takes effect after a service restart.')
        : `Remove the ${p.label} tab? Anything already set up there keeps working; ` +
          `add the tab back to manage it.`;
    const ok = await confirmDialog({
        title: `Remove ${p.label}`, message, confirmText: 'Remove', variant: 'danger',
    });
    if (!ok) return;

    const previous = _enabledApis;
    _enabledApis = remaining;
    try {
        if (p.onRemove) await p.onRemove();
        await _persistApiSelection(patch);
    } catch (e) {
        _enabledApis = previous;
        showSettingsAlert('danger', `Could not remove ${p.label}: ${e.message}`);
        return;
    }

    const li = document.querySelector(`#apiTabRail [data-api-tab="${CSS.escape(id)}"]`);
    const pane = document.getElementById(`apiPane_${id}`);
    const wasActive = li?.querySelector('.nav-link')?.classList.contains('active');
    li?.remove();
    pane?.remove();
    if (wasActive) {
        const first = document.querySelector('#apiTabRail [data-api-tab] [data-bs-toggle="tab"]');
        if (first) bootstrap.Tab.getOrCreateInstance(first).show();
    }
    _renderApiAddMenu();
    _renderApiEmptyState();
    showSettingsAlert('success', `${p.label} removed.`);
};

function collectApiValues() {
    // No rail means the APIs tab never rendered: send nothing rather than an
    // empty selection that would wipe the saved one.
    if (!document.getElementById('apiTabRail')) return {};
    const out = { ui: { enabled_apis: [..._enabledApis] } };
    const present = API_PROVIDERS.filter(p => document.getElementById(`apiPane_${p.id}`));
    present.forEach(p => _deepMerge(out, p.collect()));

    // Without the Casting pane nothing sends media.enabled, but Tidal, Radio
    // Browser and the speaker ecosystems still need the media engine running.
    const m = out.media;
    if (m && !('enabled' in m) && (m.tidal?.enabled || m.radio_browser?.enabled
                                   || m.sonos?.enabled || m.airplay?.enabled
                                   || m.wiim?.enabled)) {
        m.enabled = true;
    }
    return out;
}

// WEATHER SECTION

function renderWeatherSection(config) {
    const w = config.weather || {};
    return `
    <p class="text-muted small mb-3">
      Free weather API — no account or API key required.
      Provides outdoor temperature, humidity, wind and forecast for heating automation.
      <a href="https://open-meteo.com" target="_blank" rel="noopener" class="ms-1">open-meteo.com <i class="fas fa-external-link-alt fa-xs"></i></a>
    </p>
    <div class="row g-3 mb-4">
      <div class="col-md-2">
        <label class="form-label small fw-semibold">Enabled</label>
        <div class="form-check form-switch mt-1">
          <input class="form-check-input" type="checkbox" id="cfg_weather_enabled"
                 ${w.enabled ? 'checked' : ''}>
        </div>
      </div>
      <div class="col-md-3">
        <label class="form-label small fw-semibold" for="cfg_weather_lat">Home latitude</label>
        <input type="number" step="any" class="form-control" id="cfg_weather_lat"
               value="${w.latitude ?? ''}" placeholder="51.5074">
      </div>
      <div class="col-md-3">
        <label class="form-label small fw-semibold" for="cfg_weather_lon">Home longitude</label>
        <input type="number" step="any" class="form-control" id="cfg_weather_lon"
               value="${w.longitude ?? ''}" placeholder="-0.1278">
      </div>
      <div class="col-12 form-text small mt-0">The home's one position — the weather, sun and daylight,
        the floor plan's map, presence and journeys all use it. Lining up the floor plan's map can set it
        exactly.</div>
      <div class="col-md-2">
        <label class="form-label small fw-semibold">Poll Interval (min)</label>
        <input type="number" class="form-control" id="cfg_weather_interval"
               value="${w.poll_interval_minutes ?? 30}" min="5">
      </div>
      <div class="col-md-2">
        <label class="form-label small fw-semibold">MQTT Publish</label>
        <div class="form-check form-switch mt-1">
          <input class="form-check-input" type="checkbox" id="cfg_weather_mqtt"
                 ${w.mqtt_publish ? 'checked' : ''}>
          <label class="form-check-label small text-muted">HA sensors</label>
        </div>
      </div>
    </div>

    <div id="weatherStatusRow" class="mb-2"></div>
    <button class="btn btn-outline-secondary btn-sm" onclick="window.refreshWeatherNow()">
      <i class="fas fa-sync-alt me-1"></i> Fetch Now
    </button>
    `;
}

// OCTOPUS ENERGY SECTION — lives in the External APIs tab

function renderOctopusSection(config) {
    const o = config.octopus || {};
    return `
    <p class="text-muted small mb-3">
      Octopus Energy smart-meter integration — half-hourly electricity &amp; gas consumption,
      live tariff rates (including Agile), and real running costs in the Energy tab and heating dashboard.
      Your API key is under Account → API access on
      <a href="https://octopus.energy/dashboard/" target="_blank" rel="noopener" class="ms-1">octopus.energy <i class="fas fa-external-link-alt fa-xs"></i></a>.
      Changes take effect after a service restart.
    </p>
    <div class="row g-3 mb-3">
      <div class="col-md-2">
        <label class="form-label small fw-semibold">Enabled</label>
        <div class="form-check form-switch mt-1">
          <input class="form-check-input" type="checkbox" id="cfg_octopus_enabled"
                 ${o.enabled ? 'checked' : ''}>
        </div>
      </div>
      <div class="col-md-5">
        <label class="form-label small fw-semibold">API Key</label>
        <input type="password" class="form-control" id="cfg_octopus_api_key" autocomplete="off"
               placeholder="${o.api_key_set ? 'Saved — leave blank to keep current' : 'sk_live_…'}">
      </div>
      <div class="col-md-5">
        <label class="form-label small fw-semibold">Account Number</label>
        <input type="text" class="form-control" id="cfg_octopus_account"
               value="${w_escape(o.account_number || '')}" placeholder="A-XXXXXXXX">
        <small class="text-muted">Top of any Octopus bill or dashboard page. Meters are auto-discovered.</small>
      </div>
    </div>
    <div class="row g-3 mb-3">
      <div class="col-md-3">
        <label class="form-label small fw-semibold">Gas Meter Units</label>
        <select class="form-select" id="cfg_octopus_gas_unit">
          <option value="auto" ${(o.gas_unit ?? 'auto') === 'auto' ? 'selected' : ''}>Auto (assume m³ / SMETS2)</option>
          <option value="m3" ${o.gas_unit === 'm3' ? 'selected' : ''}>m³ (SMETS2)</option>
          <option value="kwh" ${o.gas_unit === 'kwh' ? 'selected' : ''}>kWh (SMETS1)</option>
        </select>
        <small class="text-muted">If gas figures look ~11× out, switch this.</small>
      </div>
      <div class="col-md-3">
        <label class="form-label small fw-semibold">Calorific Value (MJ/m³)</label>
        <input type="number" step="0.1" class="form-control" id="cfg_octopus_cv"
               value="${o.gas_calorific_value ?? 39.5}" min="37" max="43">
        <small class="text-muted">Printed on your gas bill; ~39.5 is typical.</small>
      </div>
      <div class="col-md-3">
        <label class="form-label small fw-semibold">Consumption Poll (min)</label>
        <input type="number" class="form-control" id="cfg_octopus_cons_poll"
               value="${o.consumption_poll_minutes ?? 30}" min="5">
      </div>
      <div class="col-md-3">
        <label class="form-label small fw-semibold">Backfill (days)</label>
        <input type="number" class="form-control" id="cfg_octopus_backfill"
               value="${o.backfill_days ?? 90}" min="1" max="730">
        <small class="text-muted">History fetched on first run.</small>
      </div>
    </div>
    <div class="row g-3 mb-3">
      <div class="col-md-3">
        <label class="form-label small fw-semibold">Home Mini live demand</label>
        <div class="form-check form-switch mt-1">
          <input class="form-check-input" type="checkbox" id="cfg_octopus_home_mini"
                 ${o.home_mini ? 'checked' : ''}>
          <label class="form-check-label small text-muted">Near-real-time watts</label>
        </div>
        <small class="text-muted">Needs an Octopus Home Mini paired to your meter.</small>
      </div>
      <div class="col-md-3">
        <label class="form-label small fw-semibold">Live sample every (min)</label>
        <input type="number" class="form-control" id="cfg_octopus_tele_poll"
               value="${o.telemetry_poll_minutes ?? 5}" min="1" max="30">
      </div>
      <div class="col-md-3">
        <label class="form-label small fw-semibold">Keep local history (days)</label>
        <input type="number" class="form-control" id="cfg_octopus_retention"
               value="${o.retention_days ?? 400}" min="7" max="3650">
        <small class="text-muted">Older data is pruned from data/octopus.duckdb daily.</small>
      </div>
    </div>

    <div id="octopusStatusRow" class="mb-2"></div>
    <button class="btn btn-outline-primary btn-sm" onclick="window.testOctopusConnection()">
      <i class="fas fa-plug me-1"></i> Test Connection
    </button>
    <div id="octopusTestResult" class="mt-2"></div>
    `;
}

// FUEL FINDER SECTION — lives in the External APIs tab
//
// Rendered empty and filled by loadFuelFinderConfig(), unlike its neighbours
// which read from the config blob: these credentials are deliberately NOT in
// config.yaml (that file is in git), so they arrive from their own endpoint.
//
// The secret is write-only throughout. It is never sent to the browser, and a
// blank field means "keep what is stored" rather than "clear it" — the same
// contract as the Octopus key above.

function renderFuelRegionSection() {
    return `
    <h6 class="fw-semibold mb-2">Region</h6>
    <p class="text-muted small mb-3">
      Fuel prices come from a different source in every country, in that country's
      currency and grade names. Pick where this hub is; the Drive tab and the
      Android Auto screen follow.
    </p>
    <div id="fuelRegionStatus" class="mb-3"></div>
    <div class="row g-3 mb-3">
      <div class="col-md-5">
        <label class="form-label small fw-semibold">Country</label>
        <select class="form-select" id="cfg_fuel_region"></select>
        <small class="text-muted" id="cfg_fuel_region_note"></small>
      </div>
      <div class="col-md-3">
        <label class="form-label small fw-semibold">State / province</label>
        <input type="text" class="form-control" id="cfg_fuel_subdivision"
               maxlength="3" autocomplete="off" placeholder="e.g. NSW">
        <small class="text-muted">Only where prices are published per state.</small>
      </div>
    </div>
    <button class="btn btn-primary btn-sm" onclick="window.saveFuelRegion()">
      <i class="fas fa-save me-1"></i> Save region
    </button>
    <div id="fuelRegionResult" class="mt-2"></div>
    <hr class="my-4">
    `;
}

async function loadFuelRegion() {
    const status = document.getElementById('fuelRegionStatus');
    try {
        const res = await fetch('/api/fuel/regions', { credentials: 'same-origin' });
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const c = await res.json();

        const sel = document.getElementById('cfg_fuel_region');
        const cfg = c.configured || {};
        // The option value is the full region key, so a country published per
        // state ("AU-NSW") stays distinguishable from its neighbours in the
        // list. It is split back into country and subdivision on save.
        const configuredKey = cfg.subdivision
            ? `${cfg.country}-${cfg.subdivision}` : (cfg.country || '');
        if (sel) {
            // A blank option is offered so "not set" stays expressible: it is
            // what makes the detected suggestion meaningful rather than
            // something already overridden.
            sel.innerHTML = '<option value="">— not set —</option>' +
                (c.regions || []).map(r =>
                    `<option value="${w_escape(r.region)}"` +
                    (r.region === configuredKey ? ' selected' : '') +
                    `>${w_escape(r.label)}</option>`).join('');
        }
        const sub = document.getElementById('cfg_fuel_subdivision');
        if (sub) sub.value = cfg.subdivision || '';

        const note = document.getElementById('cfg_fuel_region_note');
        const active = (c.regions || []).find(r => r.region === c.active);
        if (note) note.textContent = active ? (active.note || '') : '';

        if (status) {
            let html = '<div class="alert alert-info py-2 mb-0 small">Serving prices for ' +
                '<strong>' + w_escape(active ? active.label : c.active) + '</strong>.';
            // Detection is only ever a suggestion: changing country changes the
            // currency prices are quoted in, so it takes a deliberate save.
            // Compared against the configured *country*, not the region key —
            // reverse geocoding answers "AU", never "AU-NSW".
            if (c.detected && c.detected !== cfg.country) {
                const label = (c.regions || []).find(r => r.country === c.detected);
                html += ' This hub\'s coordinates look like <strong>' +
                    w_escape(label ? label.label : c.detected) + '</strong>' +
                    (cfg.country ? '' : ' — pick it above to use that feed') + '.';
            }
            status.innerHTML = html + '</div>';
        }
    } catch (e) {
        if (status) status.innerHTML = '<div class="text-danger small">Could not load: ' +
            w_escape(String(e)) + '</div>';
    }
}

window.saveFuelRegion = async function () {
    const out = document.getElementById('fuelRegionResult');
    const el = id => document.getElementById(id);
    // "AU-NSW" carries its own subdivision; the free-text box is for a country
    // registered without one, and must not override a key that already has it.
    const key = (el('cfg_fuel_region') || {}).value || '';
    const [country, keySub] = key.split('-');
    const body = {
        country: country || '',
        subdivision: keySub || ((el('cfg_fuel_subdivision') || {}).value || '').trim(),
    };
    try {
        const res = await fetch('/api/fuel/region', {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
        out.innerHTML = '<div class="text-success small">Saved — now serving ' +
            w_escape(data.active) + '.</div>';
        loadFuelRegion();
    } catch (e) {
        out.innerHTML = '<div class="text-danger small">' + w_escape(String(e)) + '</div>';
    }
};

function renderFuelFinderSection() {
    return `
    <h6 class="fw-semibold mb-2">United Kingdom — Fuel Finder</h6>
    <p class="text-muted small mb-3">
      Only used when the region above is the United Kingdom.
      Fuel Finder is the UK government's statutory fuel price service — forecourts must
      publish price changes within 30 minutes by law. Used for cheapest-fuel lookups in the
      Drive tab and on the Android Auto screen, falling back to the retailer open-data feeds
      if it is unavailable.
      Create an application (Information Recipients) with a GOV.UK One Login at
      <a href="https://www.developer.fuel-finder.service.gov.uk" target="_blank" rel="noopener" class="ms-1">developer.fuel-finder.service.gov.uk <i class="fas fa-external-link-alt fa-xs"></i></a>
      to get your own credentials.
    </p>
    <div id="fuelFinderSource" class="mb-3"></div>
    <div class="row g-3 mb-3">
      <div class="col-md-2">
        <label class="form-label small fw-semibold">Enabled</label>
        <div class="form-check form-switch mt-1">
          <input class="form-check-input" type="checkbox" id="cfg_ff_enabled">
        </div>
      </div>
      <div class="col-md-5">
        <label class="form-label small fw-semibold">Client ID</label>
        <input type="text" class="form-control" id="cfg_ff_client_id" autocomplete="off">
      </div>
      <div class="col-md-5">
        <label class="form-label small fw-semibold">Client Secret</label>
        <input type="password" class="form-control" id="cfg_ff_client_secret" autocomplete="off">
        <small class="text-muted" id="cfg_ff_secret_hint"></small>
      </div>
      <div class="col-md-6">
        <label class="form-label small fw-semibold">Token URL <span class="text-muted fw-normal">(optional)</span></label>
        <input type="text" class="form-control" id="cfg_ff_token_url"
               placeholder="Leave blank — derived from Base URL">
        <small class="text-muted">Blank uses <code>&lt;Base URL&gt;/api/v1/oauth/generate_access_token</code>,
        the endpoint in the published spec. Only set this if your deployment fronts the API elsewhere.</small>
      </div>
      <div class="col-md-6">
        <label class="form-label small fw-semibold">Base URL</label>
        <input type="text" class="form-control" id="cfg_ff_base_url"
               placeholder="https://api.fuelfinder.service.gov.uk">
      </div>
    </div>
    <button class="btn btn-primary btn-sm me-1" onclick="window.saveFuelFinderConfig()">
      <i class="fas fa-save me-1"></i> Save
    </button>
    <button class="btn btn-outline-primary btn-sm" onclick="window.testFuelFinder()">
      <i class="fas fa-plug me-1"></i> Test Connection
    </button>
    <div id="fuelFinderTestResult" class="mt-2"></div>
    `;
}

async function loadFuelFinderConfig() {
    const src = document.getElementById('fuelFinderSource');
    try {
        const res = await fetch('/api/fuel/finder/config', { credentials: 'same-origin' });
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const c = await res.json();

        const el = id => document.getElementById(id);
        if (el('cfg_ff_enabled')) el('cfg_ff_enabled').checked = !!c.enabled;
        if (el('cfg_ff_token_url')) el('cfg_ff_token_url').value = c.token_url || '';
        if (el('cfg_ff_base_url')) el('cfg_ff_base_url').value = c.base_url || '';
        if (el('cfg_ff_client_id')) el('cfg_ff_client_id').value = c.client_id || '';
        if (el('cfg_ff_secret_hint')) {
            el('cfg_ff_secret_hint').textContent = c.secret_set
                ? 'Saved — leave blank to keep the current secret.'
                : 'Not set.';
        }

        // Environment variables win over anything saved here, so the fields are
        // locked rather than left to write a file that would be ignored.
        if (!c.editable) {
            ['cfg_ff_client_id', 'cfg_ff_client_secret'].forEach(id => {
                if (el(id)) el(id).disabled = true;
            });
        }

        if (src) {
            if (c.source === 'environment') {
                src.innerHTML = '<div class="alert alert-info py-2 mb-0 small">' +
                    'Credentials are supplied by the environment ' +
                    '(<code>ZMM_FUEL_FINDER_CLIENT_ID</code> / <code>_SECRET</code>) ' +
                    'and cannot be edited here.</div>';
            } else if (c.configured) {
                src.innerHTML = '<div class="alert alert-success py-2 mb-0 small">' +
                    'Credentials stored in <code>' + w_escape(c.secrets_file) +
                    '</code> (git-ignored, chmod 600).</div>';
            } else {
                src.innerHTML = '<div class="alert alert-warning py-2 mb-0 small">' +
                    'No credentials set — cheapest-fuel lookups fall back to the ' +
                    'retailer open-data feeds.</div>';
            }
        }
    } catch (e) {
        if (src) src.innerHTML = '<div class="text-danger small">Could not load: ' +
            w_escape(String(e)) + '</div>';
    }
}

window.saveFuelFinderConfig = async function () {
    const out = document.getElementById('fuelFinderTestResult');
    const val = id => (document.getElementById(id)?.value || '').trim();
    const body = {
        enabled: !!document.getElementById('cfg_ff_enabled')?.checked,
        token_url: val('cfg_ff_token_url'),
        base_url: val('cfg_ff_base_url'),
    };
    // Only send credentials when both are present: a blank secret means "keep
    // the stored one", and sending a client_id without it would half-write.
    const id = val('cfg_ff_client_id'), secret = val('cfg_ff_client_secret');
    if (id && secret) { body.client_id = id; body.client_secret = secret; }

    try {
        const res = await fetch('/api/fuel/finder/config', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify(body),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
        if (out) out.innerHTML = '<div class="text-success small">Saved.</div>';
        const sec = document.getElementById('cfg_ff_client_secret');
        if (sec) sec.value = '';          // never leave a secret sitting in the DOM
        loadFuelFinderConfig();
    } catch (e) {
        if (out) out.innerHTML = '<div class="text-danger small">' +
            w_escape(String(e.message || e)) + '</div>';
    }
};

window.testFuelFinder = async function () {
    const out = document.getElementById('fuelFinderTestResult');
    if (out) out.innerHTML = '<span class="text-muted small">Testing…</span>';
    try {
        const res = await fetch('/api/fuel/finder/test', {
            method: 'POST', credentials: 'same-origin',
        });
        const data = await res.json().catch(() => ({}));
        if (data.success) {
            out.innerHTML = '<div class="text-success small">' +
                'Authenticated — token valid for ' + (data.expires_in_s || 0) + 's.</div>';
        } else {
            out.innerHTML = '<div class="text-danger small">' +
                w_escape(data.error || data.detail || 'Authentication failed') + '</div>';
        }
    } catch (e) {
        if (out) out.innerHTML = '<div class="text-danger small">' +
            w_escape(String(e.message || e)) + '</div>';
    }
};

// CASTING SECTION (Cast / WiiM / TTS) — lives in the External APIs tab

function renderCastingSection(config) {
    const m = config.media || {};
    const cast = m.cast || {};
    const tts = m.tts || {};
    return `
    <p class="text-muted small mb-3">
      The media engine, and Google Cast (Nest/Home) speakers. Self-contained — no Home Assistant
      required. WiiM, Sonos and AirPlay have their own tabs. Changes take effect after a service restart.
    </p>
    <div class="row g-3 mb-3">
      <div class="col-md-2">
        <label class="form-label small fw-semibold" title="Also runs Tidal and Radio Browser">Media engine</label>
        <div class="form-check form-switch mt-1">
          <input class="form-check-input" type="checkbox" id="cfg_media_enabled" ${m.enabled ? 'checked' : ''}>
        </div>
      </div>
      <div class="col-md-3">
        <label class="form-label small fw-semibold">Poll Interval (s)</label>
        <input type="number" class="form-control" id="cfg_media_poll" value="${m.poll_interval_seconds ?? 10}" min="3">
      </div>
      <div class="col-md-5">
        <label class="form-label small fw-semibold">Adopt casting sessions</label>
        <div class="form-check form-switch mt-1">
          <input class="form-check-input" type="checkbox" id="cfg_media_adopt" ${m.adopt_sessions !== false ? 'checked' : ''}>
          <label class="form-check-label small text-muted">Keep controlling devices after a reboot/upgrade</label>
        </div>
      </div>
    </div>

    <div class="row g-3 mb-3">
      <div class="col-md-3">
        <label class="form-label small fw-semibold">Google Cast</label>
        <div class="form-check form-switch mt-1">
          <input class="form-check-input" type="checkbox" id="cfg_media_cast_enabled" ${cast.enabled !== false ? 'checked' : ''}>
          <label class="form-check-label small text-muted">Enable discovery</label>
        </div>
      </div>
      <div class="col-md-4">
        <label class="form-label small fw-semibold">Cast App ID</label>
        <input type="text" class="form-control" id="cfg_media_cast_appid"
               value="${w_escape(cast.app_id || 'CC1AD845')}" placeholder="CC1AD845">
        <small class="text-muted">Default media receiver. Swap for a custom Web Receiver later.</small>
      </div>
      <div class="col-md-5">
        <label class="form-label small fw-semibold">Lyrics Receiver App ID</label>
        <input type="text" class="form-control" id="cfg_media_cast_lyrics_appid"
               value="${w_escape(cast.lyrics_app_id || '')}" placeholder="e.g. ABCD1234 (blank = off)">
        <small class="text-muted">Custom Cast receiver for album art + synced lyrics on screened
          devices (Nest Hub). Host <code>static/cast/receiver.html</code> on HTTPS, register it at
          cast.google.com/publish (one-time $5), put the App ID here. Karaoke on/off is a live
          toggle in the Media tab.
          <br><strong>No registration?</strong> Use the <em>Lyrics</em> button in the Media tab — it opens a
          full-screen page you Chrome-Cast-tab to the Hub for free (leave this blank).</small>
      </div>
    </div>

    <hr class="my-3">
    <div class="fw-semibold mb-2"><i class="fas fa-bullhorn me-1"></i> Announcements (TTS)</div>
    <p class="text-muted small mb-2">Text-to-speech for automation announcements. Default is the
      keyless Google Translate endpoint, which returns a plain MP3 that Cast/WiiM play directly.</p>
    <div class="row g-3 mb-3">
      <div class="col-md-7">
        <label class="form-label small fw-semibold">TTS Base URL</label>
        <input type="text" class="form-control" id="cfg_media_tts_base"
               value="${w_escape(tts.base_url || 'https://translate.google.com/translate_tts')}"
               placeholder="https://translate.google.com/translate_tts">
      </div>
      <div class="col-md-3">
        <label class="form-label small fw-semibold">Language</label>
        <input type="text" class="form-control" id="cfg_media_tts_lang"
               value="${w_escape(tts.lang || 'en')}" placeholder="en">
      </div>
    </div>
    `;
}

// BLUEAIR SECTION — lives in the External APIs tab
//
// Like Fuel Finder, rendered empty and filled from its own endpoint: the
// account password lives in config/secrets.yaml, never in config.yaml, and is
// write-only — a blank password field means "keep the stored one".

async function _blueairPost(url, body) {
    const res = await fetch(url, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin', body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
    return data;
}

function renderBlueairSection() {
    return `
    <div class="d-flex align-items-center justify-content-between mb-2">
      <span class="fw-semibold"><i class="fas fa-wind me-1"></i> Blueair</span>
      <div class="form-check form-switch mb-0">
        <input class="form-check-input" type="checkbox" id="cfg_blueair_enabled">
        <label class="form-check-label small text-muted">Enable</label>
      </div>
    </div>
    <div class="alert alert-warning small py-2">
      <i class="fas fa-cloud me-1"></i>
      Blueair has no local control: purifiers are reached through <strong>Blueair's cloud</strong>
      (hosted on AWS) using your Blueair app account, and the purifier itself stays connected to it.
    </div>
    <div id="blueairStatus" class="mb-3"></div>
    <div class="row g-3 mb-3">
      <div class="col-md-3">
        <label class="form-label small fw-semibold">Region</label>
        <select class="form-select" id="cfg_blueair_region">
          <option value="eu">Europe</option>
          <option value="us">North America</option>
          <option value="au">Australia</option>
          <option value="cn">China</option>
        </select>
        <small class="text-muted">Where the account was created.</small>
      </div>
      <div class="col-md-4">
        <label class="form-label small fw-semibold">Account email</label>
        <input type="email" class="form-control" id="cfg_blueair_username" autocomplete="off">
      </div>
      <div class="col-md-3">
        <label class="form-label small fw-semibold">Password</label>
        <input type="password" class="form-control" id="cfg_blueair_password" autocomplete="new-password">
        <small class="text-muted">Google/Apple sign-in? Set a password via Forgot password in the Blueair app.</small>
      </div>
      <div class="col-md-2">
        <label class="form-label small fw-semibold">Poll (s)</label>
        <input type="number" class="form-control" id="cfg_blueair_poll" min="60" step="30">
      </div>
    </div>
    <div class="d-flex gap-2 mb-2">
      <button class="btn btn-primary btn-sm" onclick="window.saveBlueairConfig()">
        <i class="fas fa-save me-1"></i> Save account</button>
      <button class="btn btn-outline-secondary btn-sm" onclick="window.testBlueair()">
        <i class="fas fa-plug me-1"></i> Test login</button>
    </div>
    <div id="blueairResult" class="mb-3"></div>
    <div class="fw-semibold small mb-1">Devices</div>
    <div id="blueairDevices" class="small text-muted"></div>
    `;
}

async function loadBlueairConfig() {
    const status = document.getElementById('blueairStatus');
    try {
        const res = await fetch('/api/blueair/config', { credentials: 'same-origin' });
        const cfg = await res.json();
        if (!res.ok) throw new Error(cfg.detail || ('HTTP ' + res.status));
        const set = (id, fn) => { const el = document.getElementById(id); if (el) fn(el); };
        set('cfg_blueair_enabled', el => { el.checked = !!cfg.enabled; });
        set('cfg_blueair_region', el => { el.value = cfg.region || 'eu'; });
        set('cfg_blueair_username', el => {
            el.value = cfg.username || '';
            el.disabled = cfg.source === 'environment';
        });
        set('cfg_blueair_password', el => {
            el.value = '';
            el.placeholder = cfg.configured ? 'Saved — leave blank to keep' : '';
            el.disabled = cfg.source === 'environment';
        });
        set('cfg_blueair_poll', el => { el.value = cfg.poll_interval_seconds || 120; });
        if (status) {
            status.innerHTML = cfg.source === 'environment'
                ? '<div class="text-muted small">Account comes from ZMM_BLUEAIR_USERNAME / ZMM_BLUEAIR_PASSWORD.</div>'
                : cfg.configured ? ''
                : '<div class="text-muted small">No account saved yet.</div>';
            if (cfg.last_error) {
                status.innerHTML += `<div class="text-danger small">Last error: ${w_escape(cfg.last_error)}</div>`;
            }
        }
        if (cfg.enabled && cfg.configured) loadBlueairDevices();
    } catch (e) {
        if (status) status.innerHTML = `<div class="text-danger small">Could not load: ${w_escape(e.message)}</div>`;
    }
}

async function loadBlueairDevices() {
    const el = document.getElementById('blueairDevices');
    if (!el) return;
    el.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i> Loading…';
    try {
        const res = await fetch('/api/blueair/devices').then(r => r.json());
        if (!res.success) throw new Error(res.error || 'failed');
        const devices = res.devices || [];
        if (!devices.length) {
            el.textContent = 'No devices on this account.';
            return;
        }
        el.innerHTML = `<ul class="list-unstyled mb-0">${devices.map(d => `
          <li class="py-1">
            <span class="badge ${d.stale ? 'bg-warning text-dark' : 'bg-success'} me-1">${d.stale ? 'last known' : 'online'}</span>
            <span class="text-body">${w_escape(d.name)}</span>
            <span class="text-muted">· ${w_escape(d.model)}</span>
            ${d.pm2_5 != null ? `<span class="ms-1">· PM2.5 ${w_escape(d.pm2_5)}</span>` : ''}
            ${d.filter_usage_pct != null ? `<span class="ms-1">· filter ${w_escape(d.filter_usage_pct)}%</span>` : ''}
          </li>`).join('')}</ul>
          <div class="fst-italic mt-1">Control them from the Devices tab — Manage button.</div>`;
    } catch (e) {
        el.innerHTML = `<span class="text-danger">${w_escape(e.message)}</span>`;
    }
}

function _blueairForm() {
    const val = id => (document.getElementById(id)?.value || '').trim();
    return {
        enabled: !!document.getElementById('cfg_blueair_enabled')?.checked,
        region: val('cfg_blueair_region'),
        username: val('cfg_blueair_username'),
        password: val('cfg_blueair_password'),
        poll_interval_seconds: Number(val('cfg_blueair_poll')) || 120,
    };
}

window.saveBlueairConfig = async function () {
    const out = document.getElementById('blueairResult');
    try {
        await _blueairPost('/api/blueair/config', _blueairForm());
        const pw = document.getElementById('cfg_blueair_password');
        if (pw) pw.value = '';          // never leave a secret sitting in the DOM
        if (out) out.innerHTML = '<div class="text-success small">Saved.</div>';
        loadBlueairConfig();
    } catch (e) {
        if (out) out.innerHTML = `<div class="text-danger small">${w_escape(e.message)}</div>`;
    }
};

window.testBlueair = async function () {
    const out = document.getElementById('blueairResult');
    if (out) out.innerHTML = '<span class="text-muted small"><i class="fas fa-spinner fa-spin me-1"></i> Logging in…</span>';
    const { username, password, region } = _blueairForm();
    try {
        const res = await _blueairPost('/api/blueair/test', { username, password, region });
        if (!out) return;
        if (!res.success) {
            out.innerHTML = `<div class="alert alert-danger py-2 small mb-0">${w_escape(res.error || 'Login failed')}</div>`;
            return;
        }
        const names = (res.devices || []).map(d => w_escape(d.name)).join(', ') || 'no devices';
        out.innerHTML = `<div class="alert alert-success py-2 small mb-0">
            <i class="fas fa-check-circle me-1"></i> Logged in — ${names}. Save to use this account.</div>`;
    } catch (e) {
        if (out) out.innerHTML = `<div class="text-danger small">${w_escape(e.message)}</div>`;
    }
};

// HOMEKIT SECTION — lives in the External APIs tab
//
// This hub pairs as a HomeKit controller with accessories on the LAN (TVs).
// Pairing is two calls: start makes the TV show its code, finish sends it.

function renderHomekitSection() {
    return `
    <div class="d-flex align-items-center justify-content-between mb-2">
      <span class="fw-semibold"><i class="fas fa-tv me-1"></i> HomeKit</span>
      <div class="form-check form-switch mb-0">
        <input class="form-check-input" type="checkbox" id="cfg_homekit_enabled"
               onchange="window.saveHomekitEnabled(this.checked)">
        <label class="form-check-label small text-muted">Enable</label>
      </div>
    </div>
    <p class="text-muted small mb-3">
      Controls HomeKit TVs (e.g. Sky Glass) directly over your network — no Apple account involved.
      A TV pairs with one home: if it's in the Apple Home app, remove it there first.
    </p>
    <div id="homekitStatus" class="mb-2"></div>
    <div class="fw-semibold small mb-1">Paired</div>
    <div id="homekitPaired" class="small text-muted mb-3"></div>
    <div class="d-flex gap-2 mb-2">
      <button class="btn btn-outline-secondary btn-sm" onclick="window.scanHomekit()">
        <i class="fas fa-search me-1"></i> Scan network</button>
    </div>
    <div id="homekitFound" class="small"></div>
    `;
}

async function loadHomekitConfig() {
    const status = document.getElementById('homekitStatus');
    try {
        const res = await fetch('/api/homekit/config', { credentials: 'same-origin' });
        const cfg = await res.json();
        if (!res.ok) throw new Error(cfg.detail || ('HTTP ' + res.status));
        const en = document.getElementById('cfg_homekit_enabled');
        if (en) en.checked = !!cfg.enabled;
        if (status) status.innerHTML = cfg.last_error
            ? `<div class="text-danger small">Last error: ${w_escape(cfg.last_error)}</div>` : '';
        if (cfg.enabled) loadHomekitPaired();
        else {
            const el = document.getElementById('homekitPaired');
            if (el) el.textContent = 'Enable to see paired TVs.';
        }
    } catch (e) {
        if (status) status.innerHTML = `<div class="text-danger small">Could not load: ${w_escape(e.message)}</div>`;
    }
}

async function loadHomekitPaired() {
    const el = document.getElementById('homekitPaired');
    if (!el) return;
    el.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i> Loading…';
    try {
        const res = await fetch('/api/homekit/devices').then(r => r.json());
        if (!res.success) throw new Error(res.error || 'failed');
        const devices = res.devices || [];
        if (!devices.length) { el.textContent = 'Nothing paired yet — scan to find your TV.'; return; }
        el.innerHTML = `<ul class="list-unstyled mb-0">${devices.map(d => `
          <li class="py-1 d-flex flex-wrap align-items-center gap-1">
            <span class="badge ${d.online === false ? 'bg-warning text-dark' : 'bg-success'}">${d.online === false ? 'unreachable' : 'online'}</span>
            <span class="text-body">${w_escape(d.name)}</span>
            ${d.model ? `<span class="text-muted">· ${w_escape(d.model)}</span>` : ''}
            <button class="btn btn-link btn-sm text-danger p-0 ms-auto" data-hk-unpair="${w_escape(d.id)}">Unpair</button>
          </li>`).join('')}</ul>
          <div class="fst-italic mt-1">Control them from the Devices tab — Manage button.</div>`;
        el.querySelectorAll('[data-hk-unpair]').forEach(b =>
            b.addEventListener('click', () => window.unpairHomekit(b.dataset.hkUnpair)));
    } catch (e) {
        el.innerHTML = `<span class="text-danger">${w_escape(e.message)}</span>`;
    }
}

window.saveHomekitEnabled = async function (enabled) {
    try {
        await _blueairPost('/api/homekit/config', { enabled });
        loadHomekitConfig();
    } catch (e) {
        window.toast?.error?.(`HomeKit: ${e.message}`);
    }
};

window.scanHomekit = async function () {
    const out = document.getElementById('homekitFound');
    if (!out) return;
    out.innerHTML = '<span class="text-muted"><i class="fas fa-spinner fa-spin me-1"></i> Listening for HomeKit accessories…</span>';
    try {
        const res = await fetch('/api/homekit/discover', { credentials: 'same-origin' }).then(r => r.json());
        if (!res.success) throw new Error(res.error || 'scan failed');
        const tvs = (res.accessories || []).filter(a => a.television);
        if (!tvs.length) {
            out.innerHTML = '<span class="text-muted">No HomeKit TVs found. Check the TV is on and on the same network as this hub.</span>';
            return;
        }
        out.innerHTML = tvs.map(a => `
          <div class="border rounded p-2 mb-2" data-hk-row="${w_escape(a.id)}">
            <div class="d-flex flex-wrap align-items-center gap-1">
              <i class="fas fa-tv text-info"></i>
              <span class="text-body fw-semibold">${w_escape(a.name)}</span>
              <span class="text-muted">· ${w_escape(a.model)} · ${w_escape(a.address)}</span>
              <span class="ms-auto">${a.paired_here
                ? '<span class="badge bg-success">Paired here</span>'
                : a.available
                  ? `<button class="btn btn-primary btn-sm" data-hk-pair="${w_escape(a.id)}">Pair</button>`
                  : '<span class="badge bg-secondary" title="Remove it from Apple Home (or reset its HomeKit pairing) first">Paired elsewhere</span>'}</span>
            </div>
            <div class="hk-pin mt-2" hidden>
              <label class="form-label small mb-1">Enter the 8-digit code shown on the TV</label>
              <div class="d-flex flex-wrap gap-2">
                <input type="text" class="form-control form-control-sm" style="max-width:10rem"
                       inputmode="numeric" autocomplete="one-time-code" placeholder="123-45-678">
                <button class="btn btn-success btn-sm" data-hk-finish="${w_escape(a.id)}">Confirm</button>
              </div>
            </div>
            <div class="hk-msg small mt-1"></div>
          </div>`).join('');
        out.querySelectorAll('[data-hk-pair]').forEach(b =>
            b.addEventListener('click', () => _homekitStartPair(b.dataset.hkPair)));
        out.querySelectorAll('[data-hk-finish]').forEach(b =>
            b.addEventListener('click', () => _homekitFinishPair(b.dataset.hkFinish)));
    } catch (e) {
        out.innerHTML = `<span class="text-danger">${w_escape(e.message)}</span>`;
    }
};

function _homekitRow(id) {
    return document.querySelector(`[data-hk-row="${CSS.escape(id)}"]`);
}

async function _homekitStartPair(id) {
    const row = _homekitRow(id);
    const msg = row?.querySelector('.hk-msg');
    if (msg) msg.innerHTML = '<span class="text-muted"><i class="fas fa-spinner fa-spin me-1"></i> Asking the TV for a code…</span>';
    try {
        const res = await _blueairPost('/api/homekit/pair/start', { id });
        if (!res.success) throw new Error(res.error || 'pairing failed');
        const pin = row?.querySelector('.hk-pin');
        if (pin) { pin.hidden = false; pin.querySelector('input')?.focus(); }
        if (msg) msg.innerHTML = '<span class="text-muted">The code should now be on the TV screen.</span>';
    } catch (e) {
        if (msg) msg.innerHTML = `<span class="text-danger">${w_escape(e.message)}</span>`;
    }
}

async function _homekitFinishPair(id) {
    const row = _homekitRow(id);
    const msg = row?.querySelector('.hk-msg');
    const pin = (row?.querySelector('.hk-pin input')?.value || '').trim();
    if (msg) msg.innerHTML = '<span class="text-muted"><i class="fas fa-spinner fa-spin me-1"></i> Pairing…</span>';
    try {
        const res = await _blueairPost('/api/homekit/pair/finish', { id, pin });
        if (!res.success) throw new Error(res.error || 'pairing failed');
        if (msg) msg.innerHTML = `<span class="text-success"><i class="fas fa-check-circle me-1"></i> Paired with ${w_escape(res.status?.name || id)}.</span>`;
        row?.querySelector('.hk-pin')?.setAttribute('hidden', '');
        loadHomekitPaired();
    } catch (e) {
        if (msg) msg.innerHTML = `<span class="text-danger">${w_escape(e.message)}</span>`;
    }
}

window.unpairHomekit = async function (id) {
    if (!await confirmDialog({
        title: 'Unpair TV',
        message: 'Unpair this TV from the hub?',
        detail: 'It can be paired again afterwards with the code it shows on screen.',
        confirmText: 'Unpair',
        variant: 'danger',
    })) return;
    try {
        const res = await fetch(`/api/homekit/devices/${encodeURIComponent(id)}`, {
            method: 'DELETE', credentials: 'same-origin',
        }).then(r => r.json());
        if (!res.success) throw new Error(res.error || 'unpair failed');
        if (!res.accessory_confirmed) {
            window.toast?.warning?.('HomeKit: forgotten here, but the TV did not confirm — reset its HomeKit pairing before pairing again.');
        }
        loadHomekitPaired();
    } catch (e) {
        window.toast?.error?.(`HomeKit: ${e.message}`);
    }
};

// AIRPLAY SECTION — lives in the External APIs tab

function renderAirPlaySection(config) {
    const a = (config.media || {}).airplay || {};
    const devices = (a.devices || []).join('\n');
    return `
    <div class="d-flex align-items-center justify-content-between mb-2">
      <span class="fw-semibold"><i class="fab fa-apple me-1"></i> AirPlay</span>
      <div class="form-check form-switch mb-0">
        <input class="form-check-input" type="checkbox" id="cfg_media_airplay_enabled" ${a.enabled ? 'checked' : ''}>
        <label class="form-check-label small text-muted">Enable</label>
      </div>
    </div>
    <p class="text-muted small mb-3">
      Plays to HomePods, Apple TVs and AirPlay speakers on your network — no Apple account involved.
      This hub decodes and sends the audio itself, so each AirPlay stream uses some CPU here.
      One speaker per stream (no AirPlay multi-room yet). Changes take effect after a service restart.
    </p>
    <div class="row g-3 mb-3">
      <div class="col-md-3">
        <label class="form-label small fw-semibold">Auto-discovery</label>
        <div class="form-check form-switch mt-1">
          <input class="form-check-input" type="checkbox" id="cfg_media_airplay_discovery" ${a.discovery !== false ? 'checked' : ''}>
          <label class="form-check-label small text-muted">Find receivers on the LAN</label>
        </div>
      </div>
      <div class="col-md-9">
        <label class="form-label small fw-semibold">Receiver IPs (optional)</label>
        <textarea class="form-control" id="cfg_media_airplay_devices" rows="3"
                  placeholder="One IP per line, e.g.&#10;192.168.1.70">${w_escape(devices)}</textarea>
        <small class="text-muted">Only needed when discovery can't see them (VLANs, blocked multicast).</small>
      </div>
    </div>
    <div class="fw-semibold small mb-1">Receivers found</div>
    <div id="airplayDevicesList" class="small text-muted"></div>
    `;
}

async function loadAirPlayDevices() {
    const el = document.getElementById('airplayDevicesList');
    if (!el) return;
    el.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i> Loading…';
    try {
        const res = await fetch('/api/media/airplay/devices', { credentials: 'same-origin' }).then(r => r.json());
        if (!res.success) {
            el.textContent = (res.error || res.detail || 'Unavailable') + ' — enable AirPlay, save and restart.';
            return;
        }
        const devices = res.devices || [];
        if (!devices.length) {
            el.textContent = 'None found yet. After enabling, save and restart; receivers appear within a few seconds.';
            return;
        }
        el.innerHTML = `<ul class="list-unstyled mb-0">${devices.map(d => `
          <li class="py-1 d-flex align-items-center gap-2">
            ${d.pairing_required
                ? '<span class="badge bg-warning text-dark">needs pairing</span>'
                : '<span class="badge bg-success">ready</span>'}
            <span class="text-body">${w_escape(d.name)}</span>
            ${d.pairing_required ? `<button class="btn btn-sm btn-outline-primary py-0 ms-auto"
                onclick="window.airplayPair(${jsArg(d.player_id)}, ${jsArg(d.name)})">
                <i class="fas fa-link me-1"></i>Pair</button>` : ''}
          </li>`).join('')}</ul>`;
    } catch (e) {
        el.textContent = 'Could not load receivers: ' + e.message;
    }
}

window.airplayPair = async function (playerId, name) {
    const post = (path, body) => fetch(`/api/media/airplay/${encodeURIComponent(playerId)}/pair/${path}`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin', body: JSON.stringify(body || {}),
    }).then(r => r.json());
    try {
        const begin = await post('begin');
        if (!begin.success) throw new Error(begin.error || begin.detail || 'Could not start pairing');
        const pin = await window.zbmPrompt({
            title: `Pair ${name}`,
            label: begin.device_provides_pin
                ? `Enter the PIN shown on ${name}:`
                : `Enter the PIN or password for ${name}:`,
            confirmText: 'Pair',
        });
        if (pin === null) return;
        const done = await post('finish', { pin });
        if (!done.success) throw new Error(done.error || done.detail || 'Pairing failed');
        window.toast?.success?.('AirPlay', `${name} paired`);
    } catch (e) {
        window.toast?.error?.('AirPlay pairing failed', e.message);
    }
    loadAirPlayDevices();
};

// WIIM SECTION — lives in the External APIs tab

function renderWiimSection(config) {
    const w = (config.media || {}).wiim || {};
    const devices = (w.devices || []).join('\n');
    return `
    <div class="d-flex align-items-center justify-content-between mb-2">
      <span class="fw-semibold"><i class="fas fa-compact-disc me-1"></i> WiiM</span>
      <div class="form-check form-switch mb-0">
        <input class="form-check-input" type="checkbox" id="cfg_media_wiim_enabled" ${w.enabled !== false ? 'checked' : ''}>
        <label class="form-check-label small text-muted">Enable</label>
      </div>
    </div>
    <p class="text-muted small mb-3">
      Controls WiiM (and other LinkPlay) speakers directly over their own API — playback, volume,
      EQ and native multiroom, plus a device panel in the Media tab for inputs, presets, output and
      sleep timer. OpenZone reads their input either way, so a WiiM switched to HDMI-ARC is never
      cast over. Changes take effect after a service restart.
    </p>
    <div class="row g-3 mb-3">
      <div class="col-md-3">
        <label class="form-label small fw-semibold">Auto-discovery</label>
        <div class="form-check form-switch mt-1">
          <input class="form-check-input" type="checkbox" id="cfg_media_wiim_discovery" ${w.discovery !== false ? 'checked' : ''}>
          <label class="form-check-label small text-muted">Find WiiMs among Cast speakers</label>
        </div>
      </div>
      <div class="col-md-9">
        <label class="form-label small fw-semibold">Speaker IPs (optional)</label>
        <textarea class="form-control" id="cfg_media_wiim_devices" rows="3"
                  placeholder="One IP per line, e.g.&#10;192.168.1.50">${w_escape(devices)}</textarea>
        <small class="text-muted">Only needed for a WiiM with Google Cast turned off, or on another subnet.</small>
      </div>
    </div>
    <div class="fw-semibold small mb-1">Speakers found</div>
    <div id="wiimPlayersList" class="small text-muted"></div>
    `;
}

async function loadWiimPlayers() {
    const el = document.getElementById('wiimPlayersList');
    if (!el) return;
    el.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i> Loading…';
    try {
        const res = await fetch('/api/media/players').then(r => r.json());
        if (!res.success) {
            el.textContent = 'The media engine isn’t running — enable it under Casting, save and restart.';
            return;
        }
        const wiims = (res.players || []).filter(p => p.provider === 'wiim');
        if (!wiims.length) {
            el.textContent = 'None yet. After enabling, save and restart; WiiMs appear within a minute of the Cast speakers.';
            return;
        }
        el.innerHTML = `<ul class="list-unstyled mb-0">${wiims.map(p => `
          <li class="py-1" data-wiim="${w_escape(p.player_id)}">
            <span class="badge ${p.available ? 'bg-success' : 'bg-secondary'} me-1">${p.available ? 'online' : 'offline'}</span>
            <span class="text-body">${w_escape(p.name)}</span>
            <span class="text-muted ms-1">${w_escape(p.player_id.split(':')[1] || '')}</span>
            <span class="text-muted ms-1 wiim-detail"></span>
          </li>`).join('')}</ul>`;
        // Model and current input come from each box's own panel — a few ms each.
        for (const p of wiims.filter(p => p.available)) {
            fetch('/api/media/device?player_id=' + encodeURIComponent(p.player_id))
                .then(r => r.json()).then(d => {
                    const li = el.querySelector(`[data-wiim="${CSS.escape(p.player_id)}"] .wiim-detail`);
                    const pn = d && d.panel;
                    if (!li || !pn) return;
                    const inp = pn.input || {};
                    const label = (inp.options || []).find(o => o.id === inp.current)?.label || inp.owner || '';
                    li.textContent = [pn.device?.model, label && 'on ' + label].filter(Boolean).join(' · ');
                }).catch(() => {});
        }
    } catch (e) {
        el.textContent = 'Could not load speakers: ' + e.message;
    }
}

// SONOS SECTION — lives in the External APIs tab

function renderSonosSection(config) {
    const s = (config.media || {}).sonos || {};
    const devices = (s.devices || []).join('\n');
    return `
    <div class="d-flex align-items-center justify-content-between mb-2">
      <span class="fw-semibold"><i class="fas fa-house-signal me-1"></i> Sonos</span>
      <div class="form-check form-switch mb-0">
        <input class="form-check-input" type="checkbox" id="cfg_media_sonos_enabled" ${s.enabled ? 'checked' : ''}>
        <label class="form-check-label small text-muted">Enable</label>
      </div>
    </div>
    <p class="text-muted small mb-3">
      Controls Sonos speakers directly on your network — no Sonos account needed. Groups made in the
      Sonos app show up here, and you can build new ones from the Media tab. Radio, Tidal and
      announcements play on them like any other speaker. Changes take effect after a service restart.
    </p>
    <div class="row g-3 mb-3">
      <div class="col-md-3">
        <label class="form-label small fw-semibold">Auto-discovery</label>
        <div class="form-check form-switch mt-1">
          <input class="form-check-input" type="checkbox" id="cfg_media_sonos_discovery" ${s.discovery !== false ? 'checked' : ''}>
          <label class="form-check-label small text-muted">Find speakers on the LAN</label>
        </div>
      </div>
      <div class="col-md-9">
        <label class="form-label small fw-semibold">Speaker IPs (optional)</label>
        <textarea class="form-control" id="cfg_media_sonos_devices" rows="3"
                  placeholder="One IP per line, e.g.&#10;192.168.1.60">${w_escape(devices)}</textarea>
        <small class="text-muted">Only needed when discovery can't see them (VLANs, blocked multicast).</small>
      </div>
    </div>
    <div class="fw-semibold small mb-1">Speakers found</div>
    <div id="sonosPlayersList" class="small text-muted"></div>
    `;
}

async function loadSonosPlayers() {
    const el = document.getElementById('sonosPlayersList');
    if (!el) return;
    el.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i> Loading…';
    try {
        const res = await fetch('/api/media/players').then(r => r.json());
        if (!res.success) {
            el.textContent = 'The media engine isn’t running — enable Sonos, save and restart.';
            return;
        }
        const sonos = (res.players || []).filter(p => p.provider === 'sonos');
        if (!sonos.length) {
            el.textContent = 'None yet. After enabling, save and restart; speakers appear within a few seconds.';
            return;
        }
        el.innerHTML = `<ul class="list-unstyled mb-0">${sonos.map(p => `
          <li class="py-1">
            <span class="badge ${p.available ? 'bg-success' : 'bg-secondary'} me-1">${p.available ? 'online' : 'offline'}</span>
            <span class="text-body">${w_escape(p.name)}</span>
            ${p.is_group ? `<span class="badge bg-info text-dark ms-1">group · ${p.group_members.length + 1}</span>` : ''}
          </li>`).join('')}</ul>`;
    } catch (e) {
        el.textContent = 'Could not load speakers: ' + e.message;
    }
}

// RADIO BROWSER SECTION — lives in the External APIs tab

function renderRadioBrowserSection(config) {
    const rb = (config.media || {}).radio_browser || {};
    return `
    <div class="d-flex align-items-center justify-content-between mb-2">
      <span class="fw-semibold"><i class="fas fa-broadcast-tower me-1"></i> Radio Browser</span>
      <div class="form-check form-switch mb-0">
        <input class="form-check-input" type="checkbox" id="cfg_media_rb_enabled" ${rb.enabled !== false ? 'checked' : ''}>
        <label class="form-check-label small text-muted">Enable</label>
      </div>
    </div>
    <p class="text-muted small mb-0">
      Free internet-radio station directory
      (<a href="https://www.radio-browser.info" target="_blank" rel="noopener">radio-browser.info
      <i class="fas fa-external-link-alt fa-xs"></i></a>) — no account needed. Stations play on any
      player the media engine knows about. Changes take effect after a service restart.
    </p>
    `;
}

// AIR CON SECTION (Gree / Midea local LAN) — lives in the External APIs tab
// Unlike the other panes, AC units are managed live through /api/ac/* and
// persist immediately — no Save / restart cycle.

function _acEsc(s) {
    return String(s ?? '').replace(/[&<>"']/g, c =>
        ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function renderAcSection() {
    return `
    <p class="text-muted small mb-3">
      Local-LAN air conditioning — <strong>Gree</strong> protocol (EcoAir) and
      <strong>Midea</strong> protocol (Comfee). Units are controlled directly on your
      network; changes apply immediately, no restart needed. Midea units need a one-time
      <em>Bind</em> to fetch their token/key (uses the library's anonymous preset
      account — after that everything stays local).
    </p>
    <div class="d-flex gap-2 mb-3">
      <button class="btn btn-primary btn-sm" id="acDiscoverBtn" onclick="window.acDiscover()">
        <i class="fas fa-search me-1"></i> Discover on LAN
      </button>
      <button class="btn btn-outline-secondary btn-sm" onclick="window.loadAcUnits()">
        <i class="fas fa-sync-alt me-1"></i> Refresh
      </button>
    </div>
    <div id="acDiscoverResults" class="mb-3"></div>
    <div id="acUnitsList">
      <div class="text-muted small"><i class="fas fa-spinner fa-spin me-1"></i> Loading units…</div>
    </div>
    `;
}

window.loadAcUnits = async function () {
    const el = document.getElementById('acUnitsList');
    if (!el) return;
    try {
        const res = await fetch('/api/ac/units').then(r => r.json());
        if (!res.success) throw new Error(res.error || 'failed');
        const units = res.units || [];
        if (!units.length) {
            el.innerHTML = `<div class="text-muted small fst-italic">
                No AC units configured yet — run <strong>Discover on LAN</strong> above.</div>`;
            return;
        }
        const rows = units.map(u => {
            const online = u.online;
            const status = online
                ? `<span class="badge bg-success">online</span>
                   <span class="ms-1 small">${u.power ? '⏻ on' : '⏻ off'}${u.mode ? ' · ' + _acEsc(u.mode) : ''}
                   ${u.current_c != null ? ' · ' + Number(u.current_c).toFixed(1) + '°C' : ''}
                   ${u.target_c != null ? ' → ' + Number(u.target_c).toFixed(1) + '°C' : ''}</span>`
                : `<span class="badge bg-secondary" title="${_acEsc(u.error || '')}">offline</span>
                   <span class="ms-1 small text-muted">${_acEsc((u.error || '').slice(0, 60))}</span>`;
            return `
              <tr>
                <td class="fw-semibold">${_acEsc(u.name || u.id)}
                    <div class="small text-muted">${_acEsc(u.brand)}${u.room_id ? ' · room: ' + _acEsc(u.room_id) : ''}</div></td>
                <td>${status}</td>
                <td class="text-nowrap text-end">
                  ${online ? `<button class="btn btn-sm btn-link text-warning py-0" title="Re-bind"
                        onclick="window.acBind('${_acEsc(u.id)}')"><i class="fas fa-key"></i></button>`
                    : `<button class="btn btn-sm btn-outline-warning py-0"
                        onclick="window.acBind('${_acEsc(u.id)}')" title="Fetch key/token and reconnect">
                        <i class="fas fa-key me-1"></i>Bind</button>`}
                  <button class="btn btn-sm btn-link text-danger py-0" title="Remove"
                        onclick="window.acDelete('${_acEsc(u.id)}')"><i class="fas fa-trash"></i></button>
                </td>
              </tr>`;
        }).join('');
        el.innerHTML = `
          <table class="table table-sm align-middle mb-0">
            <thead><tr class="small text-muted">
              <th>Unit</th><th>Status</th><th class="text-end"></th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
          <div class="small text-muted mt-2 fst-italic">
            Control units from the Devices tab — Manage button.</div>`;
    } catch (e) {
        el.innerHTML = `<div class="text-danger small">Failed to load AC units: ${_acEsc(e.message)}</div>`;
    }
};

window.acDiscover = async function () {
    const btn = document.getElementById('acDiscoverBtn');
    const out = document.getElementById('acDiscoverResults');
    if (btn) { btn.disabled = true; btn.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i> Scanning…'; }
    try {
        const res = await fetch('/api/ac/discover', { method: 'POST' }).then(r => r.json());
        if (!res.success) throw new Error(res.error || 'discovery failed');
        const f = res.found || {};
        const cands = [...(f.gree || []), ...(f.midea || [])];
        const errs = [...(f.gree_error || []).map(e => 'Gree: ' + e),
                      ...(f.midea_error || []).map(e => 'Midea: ' + e)];
        if (!cands.length) {
            out.innerHTML = `<div class="alert alert-warning py-2 small mb-0">
                No units answered the scan. Check they're powered on and on this network.
                ${errs.length ? '<br>' + _acEsc(errs.join(' · ')) : ''}</div>`;
            return;
        }
        out.innerHTML = `
          <div class="border rounded p-2">
            <div class="small fw-semibold mb-1">Found on the network:</div>
            ${cands.map((c, i) => `
              <div class="d-flex align-items-center gap-2 py-1 small">
                <span class="badge bg-${c.brand === 'gree' ? 'info' : 'primary'}">${_acEsc(c.brand)}</span>
                <span class="font-monospace">${_acEsc(c.host)}</span>
                <span class="text-muted">${_acEsc(c.name || c.model || c.sn || '')}</span>
                ${c.already_configured
                    ? '<span class="badge bg-secondary">configured</span>'
                    : `<button class="btn btn-sm btn-outline-success py-0 ms-auto"
                         onclick='window.acAddCandidate(${JSON.stringify(JSON.stringify(c))})'>
                         <i class="fas fa-plus me-1"></i>Add</button>`}
              </div>`).join('')}
          </div>`;
    } catch (e) {
        out.innerHTML = `<div class="text-danger small">${_acEsc(e.message)}</div>`;
    } finally {
        if (btn) { btn.disabled = false; btn.innerHTML = '<i class="fas fa-search me-1"></i> Discover on LAN'; }
    }
};

window.acAddCandidate = async function (candJson) {
    try {
        const c = JSON.parse(candJson);
        const suggested = c.name || (c.brand === 'gree' ? 'EcoAir' : 'Comfee');
        const name = window.zbmPrompt
            ? await window.zbmPrompt({ title: 'Add AC unit', label: 'Name for this unit:',
                                       value: suggested, confirmText: 'Add' })
            : prompt('Name for this unit:', suggested);
        if (name === null) return;
        const body = {
            name: name || c.brand, brand: c.brand, host: c.host, port: c.port,
            mac: c.mac, device_id: c.device_id, protocol: c.protocol,
            model: c.model,
        };
        const res = await fetch('/api/ac/units', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        }).then(r => r.json());
        if (!res.success) throw new Error(res.error || 'add failed');
        window.toast?.success?.('AC added', `${name} saved${c.brand === 'midea' ? ' — now click Bind to fetch its key' : ''}`);
        document.getElementById('acDiscoverResults').innerHTML = '';
        await window.loadAcUnits();
        if (c.brand === 'midea' && res.unit?.id) await window.acBind(res.unit.id);
    } catch (e) {
        window.toast?.error?.('Add failed', e.message);
    }
};

window.acBind = async function (unitId) {
    try {
        window.toast?.info?.('Binding…', 'Fetching device key — a few seconds.');
        const res = await fetch(`/api/ac/units/${encodeURIComponent(unitId)}/bind`,
            { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' })
            .then(r => r.json());
        if (!res.success) throw new Error(res.error || 'bind failed');
        window.toast?.success?.('Bound', 'Unit is ready.');
    } catch (e) {
        window.toast?.error?.('Bind failed', e.message);
    }
    await window.loadAcUnits();
};

window.acDelete = async function (unitId) {
    const ok = window.zbmConfirm
        ? await window.zbmConfirm({ title: 'Remove AC unit',
                                    message: `Remove AC unit "${unitId}"?`,
                                    confirmText: 'Remove', variant: 'danger' })
        : confirm(`Remove AC unit "${unitId}"?`);
    if (!ok) return;
    try {
        const res = await fetch(`/api/ac/units/${encodeURIComponent(unitId)}`,
            { method: 'DELETE' }).then(r => r.json());
        if (!res.success) throw new Error(res.error || 'delete failed');
    } catch (e) {
        window.toast?.error?.('Remove failed', e.message);
    }
    await window.loadAcUnits();
};

// SECURITY SECTION (smart locks) — lives in the External APIs tab
// Providers are registry-driven: to add one (e.g. Yale) append an entry
// here with its own render function — the sub-tabs build themselves.
// Config fields save through the normal Save button (collectFormValues);
// locks are read/controlled live through /api/security/*.

const SECURITY_PROVIDERS = [
    {
        id: 'nuki',
        label: 'Nuki',
        icon: 'fa-lock',
        render: (config) => renderNukiSection(config),
        onShow: () => { loadNukiStatus(); window.loadNukiLocks(); },
    },
    {
        id: 'yale',
        label: 'Yale',
        icon: 'fa-key',
        render: (config) => renderYaleSection(config),
        onShow: () => { loadYaleStatus(); window.loadYaleLocks(); },
    },
];

// fetch → JSON with a readable failure when the server answers non-JSON
// (e.g. a 500 error page), instead of "Unexpected token ... is not valid JSON".
async function _secFetch(url, opts) {
    const r = await fetch(url, opts);
    try {
        return await r.json();
    } catch {
        throw new Error(`HTTP ${r.status} ${r.statusText || ''} from ${url}`.trim());
    }
}

function renderSecuritySection(config) {
    const tabs = SECURITY_PROVIDERS.map((p, i) => `
      <li class="nav-item">
        <button class="nav-link ${i === 0 ? 'active' : ''}" data-bs-toggle="tab"
                data-bs-target="#secPane_${_acEsc(p.id)}" type="button">
          <i class="fas ${_acEsc(p.icon)} me-1"></i> ${_acEsc(p.label)}
        </button>
      </li>`).join('');
    const panes = SECURITY_PROVIDERS.map((p, i) => `
      <div class="tab-pane fade ${i === 0 ? 'show active' : ''}" id="secPane_${_acEsc(p.id)}">
        ${p.render(config)}
      </div>`).join('');
    return `
    <ul class="nav nav-pills mb-3" role="tablist">${tabs}</ul>
    <div class="tab-content">${panes}</div>
    `;
}

// Nuki

function renderNukiSection(config) {
    const nuki = (config.security || {}).nuki || {};
    const bridge = nuki.bridge || {};
    const matter = nuki.matter || {};
    return `
    <div class="d-flex align-items-center justify-content-between mb-2">
      <span class="fw-semibold"><i class="fas fa-lock me-1"></i> Nuki Smart Lock</span>
      <div class="form-check form-switch mb-0">
        <input class="form-check-input" type="checkbox" id="cfg_nuki_enabled" ${nuki.enabled ? 'checked' : ''}>
        <label class="form-check-label small text-muted">Enable</label>
      </div>
    </div>
    <p class="text-muted small mb-3">
      Two ways in: locks paired to a <strong>Nuki Bridge</strong> are controlled over its
      local HTTP API; bridge-less locks (Smart Lock 3.0 Pro / 4th gen) are commissioned as
      <strong>Matter</strong> devices via the Matter tab and picked up here automatically.
      Config changes need Save. Locks are controlled from the Devices tab (Manage).
    </p>

    <div class="row g-3 mb-3">
      <div class="col-lg-7">
        <div class="card h-100">
          <div class="card-header py-2 d-flex justify-content-between align-items-center">
            <span class="small fw-bold"><i class="fas fa-tower-broadcast me-1"></i> Bridge (local HTTP API)</span>
            <div class="form-check form-switch mb-0">
              <input class="form-check-input" type="checkbox" id="cfg_nuki_bridge_enabled"
                     ${bridge.enabled !== false ? 'checked' : ''}>
            </div>
          </div>
          <div class="card-body">
            <div class="row g-2 mb-2">
              <div class="col-md-6">
                <label class="form-label small fw-semibold">Bridge IP</label>
                <input type="text" class="form-control form-control-sm" id="cfg_nuki_bridge_host"
                       value="${_acEsc(bridge.host || '')}" placeholder="192.168.1.50">
              </div>
              <div class="col-md-2">
                <label class="form-label small fw-semibold">Port</label>
                <input type="number" class="form-control form-control-sm" id="cfg_nuki_bridge_port"
                       value="${bridge.port ?? 8080}">
              </div>
              <div class="col-md-4">
                <label class="form-label small fw-semibold">API Token</label>
                <input type="password" class="form-control form-control-sm" id="cfg_nuki_bridge_token"
                       value="" placeholder="${bridge.token ? '•••••• (saved — blank keeps it)' : 'token'}"
                       autocomplete="new-password">
              </div>
            </div>
            <div class="form-check form-switch mb-2">
              <input class="form-check-input" type="checkbox" id="cfg_nuki_bridge_hashed"
                     ${bridge.hashed_token !== false ? 'checked' : ''}>
              <label class="form-check-label small text-muted">
                Hashed token (recommended — plain sends the token unencrypted on the LAN)</label>
            </div>
            <div class="d-flex gap-2 flex-wrap">
              <button class="btn btn-primary btn-sm" id="nukiDiscoverBtn" onclick="window.nukiDiscoverBridges()">
                <i class="fas fa-search me-1"></i> Discover Bridges
              </button>
              <button class="btn btn-outline-primary btn-sm" onclick="window.nukiBridgeAuth()"
                      title="Press the button on the bridge, then click within 30 seconds">
                <i class="fas fa-key me-1"></i> Get Token
              </button>
              <button class="btn btn-outline-secondary btn-sm" onclick="window.nukiTestBridge()">
                <i class="fas fa-stethoscope me-1"></i> Test
              </button>
            </div>
            <div id="nukiBridgeResults" class="small mt-2"></div>
          </div>
        </div>
      </div>
      <div class="col-lg-5">
        <div class="card h-100">
          <div class="card-header py-2 d-flex justify-content-between align-items-center">
            <span class="small fw-bold"><i class="fas fa-atom me-1"></i> Matter (no bridge)</span>
            <div class="form-check form-switch mb-0">
              <input class="form-check-input" type="checkbox" id="cfg_nuki_matter_enabled"
                     ${matter.enabled !== false ? 'checked' : ''}>
            </div>
          </div>
          <div class="card-body small text-muted">
            Enable Matter in the Nuki app (Features &amp; Configuration → Matter), then commission
            the lock from this app's <strong>Matter</strong> tab with the pairing code.
            Commissioned locks appear in the list below with a
            <span class="badge bg-info">matter</span> badge — no credentials needed here.
            <div id="nukiMatterStatus" class="mt-2"></div>
          </div>
        </div>
      </div>
    </div>

    <div class="d-flex align-items-center justify-content-between mb-2">
      <span class="fw-semibold small"><i class="fas fa-list me-1"></i> Locks</span>
      <button class="btn btn-outline-secondary btn-sm" onclick="window.loadNukiLocks()">
        <i class="fas fa-sync-alt me-1"></i> Refresh
      </button>
    </div>
    <div id="nukiLocksList">
      <div class="text-muted small"><i class="fas fa-spinner fa-spin me-1"></i> Loading locks…</div>
    </div>
    `;
}

async function loadNukiStatus() {
    const el = document.getElementById('nukiMatterStatus');
    if (!el) return;
    try {
        const res = await _secFetch('/api/security/nuki/status');
        const m = res.matter;
        if (!m) { el.innerHTML = ''; return; }
        el.innerHTML = m.ok
            ? `<span class="badge bg-success">Matter server connected</span>
               <span class="ms-1">${m.locks} lock${m.locks === 1 ? '' : 's'} found</span>`
            : `<span class="badge bg-secondary">Matter server not running</span>`;
    } catch { el.innerHTML = ''; }
}

// Shared lock table — one renderer for every security provider. Providers
// differ only in endpoint, empty-state hint and provider label.
async function loadSecurityLocks(provider, listElId, emptyHint) {
    const el = document.getElementById(listElId);
    if (!el) return;
    try {
        const res = await _secFetch(`/api/security/${provider}/locks`);
        if (!res.success) throw new Error(res.error || 'failed');
        if (res.enabled === false) {
            el.innerHTML = `<div class="text-muted small fst-italic">
                ${_acEsc(provider === 'nuki' ? 'Nuki' : 'Yale')} is disabled — switch it on above and Save.</div>`;
            return;
        }
        const locks = res.locks || [];
        const errs = (res.errors || []).map(e =>
            `<div class="text-warning small mb-1"><i class="fas fa-triangle-exclamation me-1"></i>${_acEsc(e)}</div>`).join('');
        if (!locks.length) {
            el.innerHTML = errs + `<div class="text-muted small fst-italic">${emptyHint}</div>`;
            return;
        }
        const stateBadge = (l) => {
            const s = (l.state_name || 'unknown').toLowerCase();
            const cls = s === 'locked' ? 'bg-success'
                : s.includes('unlock') || s.includes('unlatch') ? 'bg-warning text-dark'
                : s === 'motor blocked' ? 'bg-danger' : 'bg-secondary';
            return `<span class="badge ${cls}">${_acEsc(l.state_name || 'unknown')}</span>`;
        };
        const rows = locks.map(l => `
          <tr>
            <td class="fw-semibold">${_acEsc(l.name)}
              <div class="small text-muted">
                ${_acEsc(l.device_type_name || l.model || '')}
                ${l.firmware ? ' · fw ' + _acEsc(l.firmware) : ''}
              </div>
            </td>
            <td><span class="badge ${l.via === 'bridge' ? 'bg-primary' : 'bg-info'}">${_acEsc(l.via)}</span></td>
            <td>${stateBadge(l)}
                ${l.battery_critical ? '<span class="badge bg-danger ms-1">battery!</span>' : ''}
                ${l.battery != null ? `<span class="small text-muted ms-1">🔋 ${l.battery}%</span>` : ''}
                ${l.door_state ? `<span class="small text-muted ms-1">door: ${_acEsc(l.door_state)}</span>` : ''}
            </td>
          </tr>`).join('');
        el.innerHTML = errs + `
          <table class="table table-sm align-middle mb-0">
            <thead><tr class="small text-muted">
              <th>Lock</th><th>Via</th><th>Status</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
          <div class="small text-muted mt-2 fst-italic">
            Control locks from the Devices tab — Manage button.</div>`;
    } catch (e) {
        el.innerHTML = `<div class="text-danger small">Failed to load locks: ${_acEsc(e.message)}</div>`;
    }
}

window.loadNukiLocks = () => loadSecurityLocks('nuki', 'nukiLocksList',
    'No locks found yet — configure the bridge above, or commission a Matter lock from the Matter tab.');
window.loadYaleLocks = () => loadSecurityLocks('yale', 'yaleLocksList',
    'No Yale locks found yet — commission the lock from the Matter tab and it appears here.');

window.nukiDiscoverBridges = async function () {
    const btn = document.getElementById('nukiDiscoverBtn');
    const out = document.getElementById('nukiBridgeResults');
    if (btn) { btn.disabled = true; btn.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i> Searching…'; }
    try {
        const res = await _secFetch('/api/security/nuki/bridge/discover', { method: 'POST' });
        if (!res.success) throw new Error(res.error || 'discovery failed');
        const bridges = res.bridges || [];
        if (!bridges.length) {
            out.innerHTML = `<div class="alert alert-warning py-2 small mb-0">
                No bridges reported for this network — the bridge must be online
                and have phoned home to the Nuki cloud recently.</div>`;
            return;
        }
        out.innerHTML = bridges.map(b => `
          <div class="d-flex align-items-center gap-2 py-1">
            <span class="badge bg-primary">bridge</span>
            <span class="font-monospace">${_acEsc(b.ip)}:${_acEsc(b.port)}</span>
            <span class="text-muted">id ${_acEsc(b.bridgeId)}</span>
            <button class="btn btn-sm btn-outline-success py-0 ms-auto"
                    onclick="document.getElementById('cfg_nuki_bridge_host').value='${_acEsc(b.ip)}';
                             document.getElementById('cfg_nuki_bridge_port').value='${_acEsc(b.port)}';">
              Use</button>
          </div>`).join('');
    } catch (e) {
        out.innerHTML = `<div class="text-danger">${_acEsc(e.message)}</div>`;
    } finally {
        if (btn) { btn.disabled = false; btn.innerHTML = '<i class="fas fa-search me-1"></i> Discover Bridges'; }
    }
};

window.nukiBridgeAuth = async function () {
    const out = document.getElementById('nukiBridgeResults');
    out.innerHTML = `<div class="text-muted"><i class="fas fa-spinner fa-spin me-1"></i>
        Waiting for the bridge — press its button if you haven't…</div>`;
    try {
        const res = await _secFetch('/api/security/nuki/bridge/auth', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                host: document.getElementById('cfg_nuki_bridge_host')?.value?.trim(),
                port: Number(document.getElementById('cfg_nuki_bridge_port')?.value) || 8080,
            }),
        });
        if (!res.success) throw new Error(res.error || 'auth failed');
        document.getElementById('cfg_nuki_bridge_token').value = res.token;
        out.innerHTML = `<div class="text-success"><i class="fas fa-check me-1"></i>
            Token received — click Save to store it.</div>`;
    } catch (e) {
        out.innerHTML = `<div class="text-danger">${_acEsc(e.message)}</div>`;
    }
};

window.nukiTestBridge = async function () {
    const out = document.getElementById('nukiBridgeResults');
    out.innerHTML = `<div class="text-muted"><i class="fas fa-spinner fa-spin me-1"></i> Testing…</div>`;
    try {
        const res = await _secFetch('/api/security/nuki/status');
        const b = res.bridge;
        if (!b) { out.innerHTML = `<div class="text-muted">Bridge channel disabled.</div>`; return; }
        out.innerHTML = b.ok
            ? `<div class="text-success"><i class="fas fa-check me-1"></i>
                 Bridge OK — firmware ${_acEsc(b.firmware || '?')}${b.server_connected ? ', cloud-connected' : ''}.
                 <span class="text-muted">Uses the saved token — Save first after changes.</span></div>`
            : `<div class="text-danger"><i class="fas fa-xmark me-1"></i> ${_acEsc(b.error || 'unreachable')}</div>`;
    } catch (e) {
        out.innerHTML = `<div class="text-danger">${_acEsc(e.message)}</div>`;
    }
};

// Yale
// Matter-only by design: the Yale/August cloud API (yalexs) now requires
// an official partner key (August) or OAuth brokered through Home
// Assistant (Yale Home) — neither is available to a standalone app, so
// there are no cloud credentials to configure here.

function renderYaleSection(config) {
    const yale = (config.security || {}).yale || {};
    const matter = yale.matter || {};
    return `
    <div class="d-flex align-items-center justify-content-between mb-2">
      <span class="fw-semibold"><i class="fas fa-key me-1"></i> Yale Smart Lock</span>
      <div class="form-check form-switch mb-0">
        <input class="form-check-input" type="checkbox" id="cfg_yale_enabled" ${yale.enabled ? 'checked' : ''}>
        <label class="form-check-label small text-muted">Enable</label>
      </div>
    </div>
    <p class="text-muted small mb-3">
      Local control over <strong>Matter</strong> — works with Matter-capable Yale locks
      (Assure Lock 2, Linus L2, or older models with the Yale Matter module).
      No Yale account or cloud credentials needed.
    </p>

    <div class="row g-3 mb-3">
      <div class="col-lg-7">
        <div class="card h-100">
          <div class="card-header py-2 d-flex justify-content-between align-items-center">
            <span class="small fw-bold"><i class="fas fa-atom me-1"></i> Matter</span>
            <div class="form-check form-switch mb-0">
              <input class="form-check-input" type="checkbox" id="cfg_yale_matter_enabled"
                     ${matter.enabled !== false ? 'checked' : ''}>
            </div>
          </div>
          <div class="card-body small text-muted">
            Put the lock in pairing mode (see the Yale app or manual for the Matter
            pairing code), then commission it from this app's <strong>Matter</strong> tab.
            Commissioned Yale locks appear in the list below and in the main device
            list, with automations support.
            <div id="yaleMatterStatus" class="mt-2"></div>
          </div>
        </div>
      </div>
      <div class="col-lg-5">
        <div class="card h-100">
          <div class="card-header py-2">
            <span class="small fw-bold text-muted"><i class="fas fa-cloud me-1"></i> Cloud API
              <span class="badge bg-secondary ms-1">unavailable</span></span>
          </div>
          <div class="card-body small text-muted">
            The Yale/August cloud API (yalexs) no longer accepts community API keys:
            August requires an official partner key and Yale Home only authenticates
            via Home Assistant's OAuth. If a partner key is ever issued, a cloud
            channel can be added here alongside Matter.
          </div>
        </div>
      </div>
    </div>

    <div class="d-flex align-items-center justify-content-between mb-2">
      <span class="fw-semibold small"><i class="fas fa-list me-1"></i> Locks</span>
      <button class="btn btn-outline-secondary btn-sm" onclick="window.loadYaleLocks()">
        <i class="fas fa-sync-alt me-1"></i> Refresh
      </button>
    </div>
    <div id="yaleLocksList">
      <div class="text-muted small"><i class="fas fa-spinner fa-spin me-1"></i> Loading locks…</div>
    </div>
    `;
}

async function loadYaleStatus() {
    const el = document.getElementById('yaleMatterStatus');
    if (!el) return;
    try {
        const res = await _secFetch('/api/security/yale/status');
        const m = res.matter;
        if (!m) { el.innerHTML = ''; return; }
        el.innerHTML = m.ok
            ? `<span class="badge bg-success">Matter server connected</span>
               <span class="ms-1">${m.locks} Yale lock${m.locks === 1 ? '' : 's'} found</span>`
            : `<span class="badge bg-secondary">Matter server not running</span>`;
    } catch { el.innerHTML = ''; }
}

function renderTidalSection(config) {
    const tidal = (config.media || {}).tidal || {};
    return `
    <div class="d-flex align-items-center justify-content-between mb-2">
      <span class="fw-semibold"><i class="fas fa-music me-1"></i> Tidal</span>
      <div class="form-check form-switch mb-0">
        <input class="form-check-input" type="checkbox" id="cfg_media_tidal_enabled" ${tidal.enabled ? 'checked' : ''}>
        <label class="form-check-label small text-muted">Enable</label>
      </div>
    </div>
    <p class="text-muted small mb-2">
      Stream your Tidal HiFi library. Uses an unofficial client — personal use only.
      Enable, save &amp; restart, then log in.
    </p>
    <div class="row g-3 mb-3">
      <div class="col-md-4">
        <label class="form-label small fw-semibold">Quality</label>
        <select class="form-select" id="cfg_media_tidal_quality">
          <option value="high" ${(tidal.quality || 'high') === 'high' ? 'selected' : ''}>High (320k AAC — Cast + WiiM)</option>
          <option value="lossless" ${tidal.quality === 'lossless' ? 'selected' : ''}>Lossless (FLAC/DASH — Cast + OpenZone)</option>
        </select>
        <small class="text-muted">Zones decode here, so they go lossless with nothing else set.
          Cast needs the Manifest URL; WiiM auto-falls back to AAC.</small>
      </div>
      <div class="col-md-8">
        <label class="form-label small fw-semibold">Manifest Base URL</label>
        <input type="text" class="form-control" id="cfg_media_tidal_manifest"
               value="${w_escape(tidal.manifest_base_url || '')}" placeholder="https://192.168.1.1:8000">
        <small class="text-muted">Public URL of THIS app, reachable by Cast on the LAN (needs valid
          TLS or http). Required for lossless on Cast, which fetches the DASH manifest
          itself — not needed for zones.</small>
      </div>
    </div>
    <div class="form-text mb-2">Each ZMM user links their own Tidal account —
      what you log in with here is yours alone.</div>
    <div id="tidalStatusRow" class="mb-2"></div>
    <div id="tidalAccountsRow" class="mb-2"></div>
    <div class="d-flex gap-2">
      <button type="button" class="btn btn-outline-primary btn-sm" onclick="window.tidalLogin()">
        <i class="fas fa-right-to-bracket me-1"></i> Log in to Tidal
      </button>
      <button type="button" class="btn btn-outline-danger btn-sm" onclick="window.tidalLogout()">
        <i class="fas fa-right-from-bracket me-1"></i> Log out
      </button>
    </div>
    <div id="tidalLoginLink" class="mt-2"></div>
    `;
}

// Small HTML-attribute escaper (settings.js has no shared esc helper).
function w_escape(s) {
    return String(s ?? '').replace(/[&<>"']/g, c => (
        { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
    ));
}

// Tidal login (lives in the Tidal settings section)
window.tidalLogin = async function () {
    const link = document.getElementById('tidalLoginLink');
    if (link) link.innerHTML = '<span class="small text-muted"><i class="fas fa-spinner fa-spin"></i> Requesting link…</span>';
    try {
        const res = await fetch('/api/media/tidal/login', { method: 'POST' });
        const data = await res.json();
        if (!data.success) {
            if (link) link.innerHTML = `<div class="alert alert-warning small py-2 mb-0">${w_escape(data.error || 'Login failed')}</div>`;
            return;
        }
        const url = data.link;
        if (link) link.innerHTML = `
          <div class="alert alert-info small py-2 mb-0">
            Open this link and authorise, then come back:
            <a href="${w_escape(url)}" target="_blank" rel="noopener" class="d-block mt-1">${w_escape(url)}</a>
          </div>`;
        pollTidalStatus(40);
    } catch (e) {
        if (link) link.innerHTML = `<div class="alert alert-danger small py-2 mb-0">${w_escape(e.message)}</div>`;
    }
};

window.tidalLogout = async function () {
    await fetch('/api/media/tidal/logout', { method: 'POST' });
    document.getElementById('tidalLoginLink').innerHTML = '';
    loadTidalStatus();
    loadTidalAccounts();
};

async function pollTidalStatus(tries) {
    for (let i = 0; i < tries; i++) {
        await new Promise(r => setTimeout(r, 3000));
        const state = await loadTidalStatus();
        if (state === 'logged_in') {
            document.getElementById('tidalLoginLink').innerHTML =
                '<div class="alert alert-success small py-2 mb-0">Logged in to Tidal.</div>';
            loadTidalAccounts();
            return;
        }
    }
}

async function loadTidalStatus() {
    const row = document.getElementById('tidalStatusRow');
    try {
        const res = await fetch('/api/media/tidal/status');
        const data = await res.json();
        const st = data.status || { state: 'unavailable' };
        const badge = {
            logged_in: `<span class="badge bg-success">Logged in${st.user ? ' · ' + w_escape(st.user) : ''}</span>`,
            logged_out: '<span class="badge bg-secondary">Not linked</span>',
            pending: '<span class="badge bg-warning text-dark">Login pending…</span>',
            unavailable: '<span class="badge bg-light text-muted">Unavailable (enable + restart)</span>',
        }[st.state] || '<span class="badge bg-light text-muted">Unknown</span>';
        // Per-ZMM-user: this is the signed-in user's own Tidal, not the hub's.
        if (row) row.innerHTML = `Your Tidal: ${badge}`;
        return st.state;
    } catch (e) {
        if (row) row.innerHTML = '<span class="text-muted small">Status unavailable</span>';
        return 'unavailable';
    }
}

// Admin-only: who in the household has linked a Tidal account. Read-only, and
// deliberately just names — an admin can see who is set up without being able
// to act as them. The "unassigned" row is the login adopted from before Tidal
// was per-user, which nobody has claimed yet.
async function loadTidalAccounts() {
    const row = document.getElementById('tidalAccountsRow');
    if (!row) return;
    if (!window.zmmAuth?.hasScope?.('admin')) { row.innerHTML = ''; return; }
    try {
        const res = await fetch('/api/media/tidal/accounts');
        const data = await res.json();
        if (!data.success) { row.innerHTML = ''; return; }
        const rows = data.accounts || [];
        if (!rows.length) {
            row.innerHTML = '<div class="form-text">No ZMM user has linked '
                + 'Tidal yet.</div>';
            return;
        }
        const badges = rows.map(a => {
            const claimed = a.username !== data.unassigned;
            const name = claimed ? w_escape(a.username) : 'unclaimed login';
            const cls = claimed ? (a.linked ? 'bg-success' : 'bg-secondary')
                                : 'bg-warning text-dark';
            return `<span class="badge ${cls} me-1">${name}</span>`;
        }).join('');
        const note = data.unassigned
            ? '<div class="form-text text-warning">A Tidal login was carried '
              + 'over from before accounts were per-user. Set '
              + '<code>media.tidal.owner</code> to say whose it is.</div>'
            : '';
        row.innerHTML = `<div class="form-text mb-1">Linked accounts:</div>`
            + badges + note;
    } catch (e) {
        row.innerHTML = '';
    }
}

async function loadWeatherStatus() {
    const el = document.getElementById('weatherStatusRow');
    if (!el) return;
    try {
        const res = await fetch('/api/weather/current');
        const data = await res.json();
        if (data.success) {
            const d = data.data;
            el.innerHTML = `
              <div class="alert alert-info py-2 small mb-2">
                <i class="fas fa-thermometer-half me-1"></i>
                <strong>${d.temperature_2m}°C</strong> &nbsp;·&nbsp;
                ${d.weather_description} &nbsp;·&nbsp;
                Humidity ${d.relative_humidity_2m}% &nbsp;·&nbsp;
                Wind ${d.wind_speed_10m} mph &nbsp;·&nbsp;
                Feels like ${d.apparent_temperature}°C
              </div>`;
        } else {
            el.innerHTML = `<div class="text-muted small">${data.error}</div>`;
        }
    } catch (_) {
        el.innerHTML = `<div class="text-muted small">Weather status unavailable</div>`;
    }
}

async function loadOctopusStatus() {
    const el = document.getElementById('octopusStatusRow');
    if (!el) return;
    try {
        const res = await fetch('/api/octopus/status');
        const data = await res.json();
        if (!data.success) {
            el.innerHTML = `<div class="text-muted small">${w_escape(data.error || 'Status unavailable')}</div>`;
            return;
        }
        const st = data.status || {};
        if (!st.enabled) {
            el.innerHTML = '<div class="text-muted small">Integration disabled.</div>';
            return;
        }
        const errs = Object.entries(st.errors || {});
        const meterBits = Object.entries(st.meters || {}).map(([fuel, m]) =>
            `${fuel === 'electricity' ? '⚡' : '🔥'} ${w_escape(m.tariff_code || '?')}`);
        const latest = Object.entries(st.latest_data || {}).map(([fuel, ts]) =>
            `${fuel}: ${new Date(ts).toLocaleString()}`);
        el.innerHTML = `
          <div class="alert ${errs.length ? 'alert-warning' : 'alert-info'} py-2 small mb-2">
            <i class="fas fa-bolt me-1"></i>
            ${st.running ? 'Polling' : 'Not running (restart required?)'}
            ${meterBits.length ? ' &nbsp;·&nbsp; ' + meterBits.join(' &nbsp; ') : ''}
            ${st.meters?.gas ? ` &nbsp;·&nbsp; gas unit: <strong>${w_escape(st.gas_unit_effective || st.gas_unit)}</strong>` : ''}
            ${latest.length ? `<br><span class="text-muted">Latest smart-meter data — ${w_escape(latest.join(' · '))}</span>` : ''}
            ${errs.map(([k, v]) => `<br><span class="text-danger">${w_escape(k)}: ${w_escape(v)}</span>`).join('')}
          </div>`;
    } catch (_) {
        el.innerHTML = '<div class="text-muted small">Octopus status unavailable</div>';
    }
}

window.testOctopusConnection = async function() {
    const el = document.getElementById('octopusTestResult');
    if (el) el.innerHTML = '<span class="text-muted small"><i class="fas fa-spinner fa-spin me-1"></i> Testing…</span>';
    try {
        const res = await fetch('/api/octopus/test', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                // Blank api_key = test with the stored key
                api_key: document.getElementById('cfg_octopus_api_key')?.value?.trim() || '',
                account_number: document.getElementById('cfg_octopus_account')?.value?.trim() || '',
            }),
        });
        const data = await res.json();
        if (!el) return;
        if (!data.success) {
            el.innerHTML = `<div class="alert alert-danger py-2 small mb-0">${w_escape(data.error || 'Test failed')}</div>`;
            return;
        }
        const rows = Object.entries(data.meters || {}).map(([fuel, m]) => `
            <tr>
              <td class="text-capitalize">${w_escape(fuel)}</td>
              <td><code>${w_escape(m.mpan || m.mprn || '')}</code></td>
              <td><code>${w_escape(m.serial || '')}</code></td>
              <td><code>${w_escape(m.tariff_code || 'no active tariff')}</code>${m.is_agile ? ' <span class="badge bg-success">Agile</span>' : ''}</td>
            </tr>`).join('');
        el.innerHTML = `
          <div class="alert alert-success py-2 small mb-0">
            <i class="fas fa-check-circle me-1"></i> Connected to <strong>${w_escape(data.account_number)}</strong>
            <div class="table-responsive mt-1">
              <table class="table table-sm small mb-0">
                <thead><tr><th>Fuel</th><th>MPAN/MPRN</th><th>Serial</th><th>Tariff</th></tr></thead>
                <tbody>${rows}</tbody>
              </table>
            </div>
          </div>`;
    } catch (e) {
        if (el) el.innerHTML = `<div class="alert alert-danger py-2 small mb-0">Error: ${w_escape(e.message)}</div>`;
    }
};

window.refreshWeatherNow = async function() {
    const el = document.getElementById('weatherStatusRow');
    if (el) el.innerHTML = '<span class="text-muted small"><i class="fas fa-spinner fa-spin me-1"></i> Fetching…</span>';
    try {
        await fetch('/api/weather/refresh', { method: 'POST' });
        await loadWeatherStatus();
    } catch (e) {
        if (el) el.innerHTML = `<span class="text-danger small">Error: ${e.message}</span>`;
    }
};

// CREDENTIAL REGENERATION

window.regenCredential = async function(type) {
    const labels = {
        pan_id: 'PAN ID',
        extended_pan_id: 'Extended PAN ID',
        network_key: 'Network Key'
    };
    const warn = type === 'network_key'
        ? '\n\nWARNING: All devices will need to be re-paired!'
        : '';

    if (!await confirmDialog({
        title: 'Regenerate credentials',
        message: `Regenerate ${labels[type]}?`,
        detail: warn.trim() || undefined,
        confirmText: 'Regenerate',
        variant: 'danger'
    })) return;

    try {
        const res = await fetch('/api/zigbee/credentials/regenerate', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ [type]: true })
        });
        const data = await res.json();
        if (data.success) {
            const r = data.regenerated;
            if (type === 'pan_id' && r.pan_id) {
                document.getElementById('cfg_pan_id').value = r.pan_id;
            }
            if (type === 'extended_pan_id' && r.extended_pan_id_hex) {
                document.getElementById('cfg_extended_pan_id').value = r.extended_pan_id_hex;
            }
            if (type === 'network_key' && r.network_key_hex) {
                document.getElementById('cfg_network_key').value = r.network_key_hex;
                document.getElementById('cfg_network_key').type = 'text';
            }
            document.getElementById('regenResult').innerHTML =
                `<div class="alert alert-success small">${labels[type]} regenerated and saved. Restart to apply.</div>`;
        } else {
            document.getElementById('regenResult').innerHTML =
                `<div class="alert alert-danger small">Error: ${data.error}</div>`;
        }
    } catch (e) {
        document.getElementById('regenResult').innerHTML =
            `<div class="alert alert-danger small">Request failed: ${e.message}</div>`;
    }
};

// SPECTRUM ANALYSIS

export async function runSpectrumScan() {
    const btn = document.getElementById('spectrumScanBtn');
    const statusEl = document.getElementById('spectrumStatus');
    const autoBtn = document.getElementById('autoChannelBtn');

    if (btn) { btn.disabled = true; btn.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i> Scanning...'; }
    if (statusEl) statusEl.textContent = 'Running energy scan across channels 11-26...';
    if (autoBtn) autoBtn.disabled = true;

    try {
        const res = await fetch('/api/zigbee/spectrum');
        const data = await res.json();

        if (!data.success) {
            if (statusEl) statusEl.textContent = 'Scan failed: ' + data.error;
            return;
        }

        _spectrumData = data.spectrum;
        renderSpectrumChart(data);

        if (statusEl) {
            statusEl.textContent =
                `Scan complete. Best channel: ${data.best_channel}` +
                (data.current_channel ? ` (current: ${data.current_channel})` : '');
        }

        if (autoBtn) autoBtn.disabled = false;

    } catch (e) {
        if (statusEl) statusEl.textContent = 'Error: ' + e.message;
    } finally {
        if (btn) { btn.disabled = false; btn.innerHTML = '<i class="fas fa-satellite-dish me-1"></i> Scan Spectrum'; }
    }
}

function renderSpectrumChart(data) {
    const container = document.getElementById('spectrumChart');
    if (!container) return;

    const channels = Object.keys(data.spectrum).map(Number).sort((a,b) => a-b);
    const energies = channels.map(ch => data.spectrum[ch]);
    const best = data.best_channel;
    const current = data.current_channel;

    // Bar colour: best=blue, current=purple, else green/amber/red by energy.
    const barColor = (ch) => {
        if (ch === best) return '#0d6efd';
        if (ch === current) return '#6f42c1';
        const e = data.spectrum[ch];
        if (e < 80) return '#198754';
        if (e < 150) return '#ffc107';
        return '#dc3545';
    };

    // Wi-Fi overlap annotations (typical) — shown above each bar.
    const wifiOverlap = {
        11: '1,2',          12: '1,2,3',        13: '1,2,3,4',      14: '1,2,3,4,5',
        15: '2,3,4,5,6',    16: '3,4,5,6,7',    17: '4,5,6,7,8',    18: '5,6,7,8,9',
        19: '6,7,8,9,10',   20: '7,8,9,10,11',  21: '8,9,10,11,12', 22: '9,10,11,12,13',
        23: '10,11,12,13',  24: '11,12,13,14',  25: '12,13,14',     26: '13,14'
    };

    if (_spectrumChart) { _spectrumChart.dispose(); _spectrumChart = null; }
    container.innerHTML = `
      <div id="spectrumChartCanvas" style="height:260px"></div>
      <div class="mt-2 d-flex gap-3 flex-wrap small">
        <span><span style="display:inline-block;width:12px;height:12px;background:#198754;border-radius:2px;"></span> Low interference</span>
        <span><span style="display:inline-block;width:12px;height:12px;background:#ffc107;border-radius:2px;"></span> Medium</span>
        <span><span style="display:inline-block;width:12px;height:12px;background:#dc3545;border-radius:2px;"></span> High interference</span>
        <span><span style="display:inline-block;width:12px;height:12px;background:#0d6efd;border-radius:2px;"></span> Best ★</span>
        ${current ? `<span><span style="display:inline-block;width:12px;height:12px;background:#6f42c1;border-radius:2px;"></span> Current ●</span>` : ''}
      </div>`;
    _spectrumChart = createChart(document.getElementById('spectrumChartCanvas'));

    _spectrumChart.setOption({
        grid: { top: 28, right: 16, bottom: 40, left: 44 },
        tooltip: {
            trigger: 'axis',
            formatter: (params) => {
                const p = params[0];
                const ch = channels[p.dataIndex];
                const tag = ch === best ? ' ★ best' : ch === current ? ' ● current' : '';
                const wifi = wifiOverlap[ch] ? `<br/>WiFi overlap: ${wifiOverlap[ch]}` : '';
                return `<strong>Channel ${ch}${tag}</strong><br/>Energy: ${p.value}${wifi}`;
            },
        },
        xAxis: {
            type: 'category',
            data: channels.map(String),
            name: 'ZigBee Channel',
            nameLocation: 'middle',
            nameGap: 26,
            axisTick: { alignWithLabel: true },
            axisLabel: {
                formatter: (v) => {
                    const ch = Number(v);
                    return ch === best ? `${ch}★` : ch === current ? `${ch}●` : `${ch}`;
                },
            },
        },
        yAxis: { type: 'value', min: 0, max: 255, name: 'Energy', splitNumber: 4 },
        series: [{
            type: 'bar',
            barWidth: '70%',
            data: channels.map((ch, i) => ({
                value: energies[i],
                itemStyle: { color: barColor(ch), borderRadius: [2, 2, 0, 0] },
            })),
            label: {
                show: true,
                position: 'top',
                fontSize: 8,
                color: '#888',
                formatter: (p) => wifiOverlap[channels[p.dataIndex]] || '',
            },
        }],
    });
}

window.autoSelectChannel = async function() {
    if (!await confirmDialog({
        title: 'Auto-select channel',
        message: 'Run spectrum scan and automatically set the best channel in config?',
        detail: 'A service restart will be required to apply.',
        confirmText: 'Scan & select'
    })) return;

    const btn = document.getElementById('autoChannelBtn');
    if (btn) { btn.disabled = true; btn.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i> Selecting...'; }

    try {
        const res = await fetch('/api/zigbee/channel/auto', { method: 'POST' });
        const data = await res.json();
        const statusEl = document.getElementById('spectrumStatus');

        if (data.success) {
            // Update the channel dropdown in config tab
            const sel = document.getElementById('cfg_channel');
            if (sel) sel.value = data.selected_channel;

            if (statusEl) statusEl.innerHTML =
                `<span class="text-success fw-semibold"><i class="fas fa-check me-1"></i>Channel ${data.selected_channel} selected and saved. ${data.message}</span>`;

            // Re-render chart with new data
            if (data.spectrum) {
                renderSpectrumChart({ spectrum: data.spectrum, best_channel: data.selected_channel });
            }
        } else {
            if (statusEl) statusEl.innerHTML = `<span class="text-danger">Error: ${data.error}</span>`;
        }
    } catch (e) {
        document.getElementById('spectrumStatus').textContent = 'Request failed: ' + e.message;
    } finally {
        if (btn) { btn.disabled = false; btn.innerHTML = '<i class="fas fa-magic me-1"></i> Auto Select Best Channel'; }
    }
};


// HISTORY CHART

export async function loadSpectrumHistory() {
    const hours = parseInt(document.getElementById('historyHours')?.value || 24);
    const container = document.getElementById('spectrumHistory');
    const meta = document.getElementById('spectrumHistoryMeta');
    if (!container) return;

    // Any content swap orphans the canvas — drop the live chart first.
    if (_historyChart) { _historyChart.dispose(); _historyChart = null; }
    container.innerHTML = '<div class="text-center text-muted py-3 small"><i class="fas fa-spinner fa-spin"></i> Loading...</div>';

    try {
        const [histRes, statsRes] = await Promise.all([
            fetch(`/api/zigbee/spectrum/history?hours=${hours}`).then(r => r.json()),
            fetch(`/api/zigbee/spectrum/stats?hours=${hours}`).then(r => r.json())
        ]);

        if (!histRes.success || !histRes.records.length) {
            container.innerHTML = '<div class="text-center text-muted py-4 small">No history yet — background scans run hourly.</div>';
            return;
        }

        if (statsRes.success && statsRes.stats) {
            renderHistoryChart(statsRes.stats, hours, container);
        } else {
            // Fallback: compute stats client-side from raw records
            const stats = computeStatsFromRecords(histRes.records);
            renderHistoryChart(stats, hours, container);
        }

        if (meta) {
            const count = histRes.records.length / 16;
            meta.textContent = `${Math.round(count)} scans over the last ${hours}h`;
        }

    } catch (e) {
        container.innerHTML = `<div class="text-center text-danger py-3 small">Error: ${e.message}</div>`;
    }
}

function computeStatsFromRecords(records) {
    const byChannel = {};
    for (const r of records) {
        if (!byChannel[r.channel]) byChannel[r.channel] = [];
        byChannel[r.channel].push(r.energy);
    }
    const stats = {};
    for (const [ch, vals] of Object.entries(byChannel)) {
        vals.sort((a, b) => a - b);
        const n = vals.length;
        const mean = vals.reduce((a, b) => a + b, 0) / n;
        const variance = vals.reduce((a, b) => a + (b - mean) ** 2, 0) / n;
        stats[ch] = {
            min: vals[0], max: vals[n - 1],
            mean: Math.round(mean * 10) / 10,
            stddev: Math.round(Math.sqrt(variance) * 10) / 10,
            median: vals[Math.floor(n / 2)],
            p25: vals[Math.max(0, Math.floor(n * 0.25) - 1)],
            p75: vals[Math.min(n - 1, Math.floor(n * 0.75))],
            count: n
        };
    }
    return stats;
}

function renderHistoryChart(stats, hours, container) {
    const channels = Object.keys(stats).map(Number).sort((a, b) => a - b);
    if (!channels.length) return;

    // Find best/worst by mean
    let bestCh = channels[0], worstCh = channels[0];
    for (const ch of channels) {
        if (stats[ch].mean < stats[bestCh].mean) bestCh = ch;
        if (stats[ch].mean > stats[worstCh].mean) worstCh = ch;
    }

    // WiFi ↔ Zigbee overlap mapping (all 14 channels, 22MHz bandwidth each)
    const zbToWifi = {
        11: [1,2],       12: [1,2,3],     13: [1,2,3,4],   14: [1,2,3,4,5],
        15: [2,3,4,5,6], 16: [3,4,5,6,7], 17: [4,5,6,7,8], 18: [5,6,7,8,9],
        19: [6,7,8,9,10],20: [7,8,9,10,11],21: [8,9,10,11,12],22: [9,10,11,12,13],
        23: [10,11,12,13],24: [11,12,13,14],25: [12,13,14],  26: [13,14]
    };
    const commonWifi = new Set([1, 6, 11]); // Non-overlapping config
    const maxOverlap = 5;

    // Per-channel colour by mean energy (best channel always blue).
    const strokeFor = (ch) => {
        const m = stats[ch].mean;
        if (ch === bestCh) return '#0d6efd';
        if (m < 80) return '#198754';
        if (m < 150) return '#e0a800';
        return '#dc3545';
    };
    const fillFor = (ch) => {
        const m = stats[ch].mean;
        if (ch === bestCh) return 'rgba(13,110,253,0.15)';
        if (m < 80) return 'rgba(25,135,84,0.12)';
        if (m < 150) return 'rgba(255,193,7,0.12)';
        return 'rgba(220,53,69,0.12)';
    };

    const summary = `
      <div class="d-flex gap-3 mt-2 flex-wrap small align-items-center">
        <span class="d-flex align-items-center gap-1">
          <svg width="14" height="14"><rect x="1" y="2" width="12" height="10" fill="rgba(25,135,84,0.15)" stroke="#198754" stroke-width="1.5" rx="2"/></svg>
          IQR (P25–P75)
        </span>
        <span class="d-flex align-items-center gap-1">
          <svg width="14" height="14"><line x1="1" y1="7" x2="13" y2="7" stroke="#666" stroke-width="2" stroke-dasharray="3,2"/></svg>
          Median
        </span>
        <span class="d-flex align-items-center gap-1">
          <svg width="14" height="14"><polygon points="7,2 11,7 7,12 3,7" fill="#666"/></svg>
          Mean
        </span>
        <span class="d-flex align-items-center gap-1">
          <svg width="14" height="14"><line x1="7" y1="1" x2="7" y2="13" stroke="rgba(0,0,0,0.2)" stroke-width="1"/><line x1="4" y1="1" x2="10" y2="1" stroke="rgba(0,0,0,0.2)" stroke-width="1.5"/><line x1="4" y1="13" x2="10" y2="13" stroke="rgba(0,0,0,0.2)" stroke-width="1.5"/></svg>
          Min–Max
        </span>
        <span class="d-flex align-items-center gap-1">
          <svg width="14" height="14"><rect x="1" y="2" width="12" height="10" fill="rgba(220,53,69,0.08)" rx="1"/></svg>
          WiFi density
        </span>
      </div>
      <div class="d-flex gap-3 mt-1 flex-wrap small">
        <span class="text-primary"><i class="fas fa-trophy me-1"></i>Best: ch ${bestCh} (μ=${stats[bestCh].mean}, σ=${stats[bestCh].stddev})</span>
        <span class="text-danger"><i class="fas fa-exclamation-triangle me-1"></i>Noisiest: ch ${worstCh} (μ=${stats[worstCh].mean}, σ=${stats[worstCh].stddev})</span>
        <span class="text-muted">${stats[channels[0]].count} samples/ch over ${hours}h</span>
      </div>
      <div class="mt-1 small text-muted">
        <strong>WiFi row:</strong> Numbers = overlapping WiFi channels. <strong>*</strong> = common non-overlapping config (1, 6, 11).
        Background tint = WiFi density (more overlap = darker).
      </div>`;

    if (_historyChart) { _historyChart.dispose(); _historyChart = null; }
    container.innerHTML = `<div id="spectrumHistoryCanvas" style="height:320px"></div>${summary}`;
    _historyChart = createChart(document.getElementById('spectrumHistoryCanvas'));

    _historyChart.setOption({
        grid: { top: 16, right: 16, bottom: 78, left: 46 },
        tooltip: {
            trigger: 'item',
            formatter: (p) => {
                const s = stats[channels[p.dataIndex]];
                if (!s) return '';
                return `<strong>Channel ${channels[p.dataIndex]}</strong><br/>`
                    + `Mean: <b>${s.mean}</b> · Median: ${s.median}<br/>`
                    + `Std Dev: ${s.stddev}<br/>`
                    + `Min: ${s.min} · Max: ${s.max}<br/>`
                    + `P25: ${s.p25} · P75: ${s.p75}<br/>`
                    + `<span style="opacity:.7">${s.count} samples</span>`;
            },
        },
        xAxis: {
            type: 'category',
            data: channels.map(String),
            axisTick: { alignWithLabel: true },
            axisLabel: {
                interval: 0,
                lineHeight: 11,
                formatter: (v) => {
                    const ch = Number(v);
                    const s = stats[ch];
                    const star = ch === bestCh ? '★' : '';
                    const wifi = (zbToWifi[ch] || []).map(w => commonWifi.has(w) ? w + '*' : w).join(',');
                    return `{ch|${ch}${star}}\n{mu|μ${s.mean}}\n{sig|σ${s.stddev}}\n{wifi|${wifi}}`;
                },
                rich: {
                    ch:   { fontSize: 10, fontWeight: 'bold', color: '#666' },
                    mu:   { fontSize: 8, color: '#999' },
                    sig:  { fontSize: 7, color: '#aaa' },
                    wifi: { fontSize: 6.5, color: '#bbb' },
                },
            },
        },
        yAxis: { type: 'value', min: 0, max: 255, name: 'Energy (0–255)', nameTextStyle: { fontSize: 9 } },
        series: [
            // WiFi-density column background.
            {
                type: 'bar',
                barWidth: '100%',
                silent: true,
                z: 0,
                tooltip: { show: false },
                data: channels.map(ch => {
                    const intensity = (zbToWifi[ch] || []).length / maxOverlap;
                    const alpha = (0.03 + intensity * 0.06).toFixed(3);
                    return { value: 255, itemStyle: { color: `rgba(220,53,69,${alpha})` } };
                }),
            },
            // Box plot: [min, Q1(p25), median, Q3(p75), max].
            {
                type: 'boxplot',
                z: 2,
                boxWidth: ['25%', '55%'],
                data: channels.map(ch => {
                    const s = stats[ch];
                    return {
                        value: [s.min, s.p25, s.median, s.p75, s.max],
                        itemStyle: { color: fillFor(ch), borderColor: strokeFor(ch), borderWidth: 1.5 },
                    };
                }),
            },
            // Mean marker (diamond) on top.
            {
                type: 'scatter',
                z: 3,
                symbol: 'diamond',
                symbolSize: 9,
                tooltip: { show: false },
                data: channels.map(ch => ({
                    value: stats[ch].mean,
                    itemStyle: { color: strokeFor(ch) },
                })),
            },
        ],
    });
}


// FORM VALUE COLLECTION

function collectFormValues() {
    const get = id => document.getElementById(id)?.value?.trim() ?? null;
    const getNum = id => { const v = get(id); return v !== null ? Number(v) : null; };

    // Parse the comma-separated "Disable Default Providers" input
    const disableDefaultsRaw = get('cfg_ota_disable_defaults') || '';
    const disableDefaults = disableDefaultsRaw
        .split(',')
        .map(s => s.trim())
        .filter(Boolean);

    return {
        zigbee: {
            port: get('cfg_port'),
            radio_type: get('cfg_radio_type'),
            channel: getNum('cfg_channel'),
            topology_scan_interval: getNum('cfg_topology_scan_interval'),
            pan_id: get('cfg_pan_id'),
            extended_pan_id_hex: get('cfg_extended_pan_id'),
            network_key_hex: get('cfg_network_key') || null,  // null = don't overwrite
        },
        mqtt: {
            enabled: document.getElementById('cfg_mqtt_enabled')?.checked ?? true,
            broker_host: get('cfg_mqtt_host'),
            broker_port: getNum('cfg_mqtt_port'),
            username: get('cfg_mqtt_username'),
            password: get('cfg_mqtt_password') || undefined,
            base_topic: get('cfg_mqtt_base_topic'),
        },
        homeassistant: {
            enabled: document.getElementById('cfg_ha_enabled')?.checked ?? true,
        },
        web: {
            host: get('cfg_web_host'),
            port: getNum('cfg_web_port'),
        },
        logging: {
            level: get('cfg_log_level'),
        },
        ota: {
            enabled: document.getElementById('cfg_ota_enabled')?.checked ?? true,
            extra_providers: collectOtaProviderRows(),
            disable_default_providers: disableDefaults,
        },
        // External APIs: only the panes the user has added (see API_PROVIDERS)
        ...collectApiValues(),
    };
}

// BACKUP & RESTORE

let _pendingRestoreFile = null;

function renderBackupRestoreSection() {
    let el = document.getElementById('backupRestoreBody');
    if (!el) {
        const configTab = document.getElementById('settingsConfig');
        if (!configTab) return;
        const wrapper = document.createElement('div');
        wrapper.id = 'backupRestoreBody';
        wrapper.className = 'mt-3';
        configTab.appendChild(wrapper);
        el = wrapper;
    }

    el.innerHTML = `
    <h6 class="text-uppercase text-muted fw-bold mb-3 mt-2 small">
      <i class="fas fa-database me-1"></i> Network Backup
    </h6>
    <p class="text-muted small mb-3">
      Download a full backup: config and integration logins, paired devices (zigbee.db),
      names, automations, groups, zones, alarm, cameras, notification setup and more.
      Use this to migrate to a new container or recover from failure.
    </p>

    <div class="row g-3 mb-4">

      <!-- CREATE -->
      <div class="col-md-6">
        <div class="card border-primary h-100">
          <div class="card-body text-center py-4">
            <i class="fas fa-download fa-2x text-primary mb-2"></i>
            <h6 class="fw-semibold">Create Backup</h6>
            <p class="text-muted small mb-3">Download a .zip containing the full network state</p>
            <button class="btn btn-primary" onclick="window.createNetworkBackup()" id="btnCreateBackup">
              <i class="fas fa-file-archive me-1"></i> Download Backup
            </button>
            <div id="backupStatus" class="small mt-2"></div>
          </div>
        </div>
      </div>

      <!-- RESTORE -->
      <div class="col-md-6">
        <div class="card border-warning h-100">
          <div class="card-body text-center py-4">
            <i class="fas fa-upload fa-2x text-warning mb-2"></i>
            <h6 class="fw-semibold">Restore Backup</h6>
            <p class="text-muted small mb-3">Upload a backup .zip, or an encrypted .zip.enc from a scheduled backup</p>
            <input type="file" id="restoreFileInput" accept=".zip,.enc" class="d-none"
                   onchange="window.handleRestoreFile(this)">
            <button class="btn btn-outline-warning"
                    onclick="document.getElementById('restoreFileInput').click()">
              <i class="fas fa-file-upload me-1"></i> Select Backup File
            </button>
            <div id="restoreStatus" class="small mt-2"></div>
          </div>
        </div>
      </div>
    </div>

    <!-- Confirm panel -->
    <div id="restoreConfirmPanel" class="d-none mb-3">
      <div class="alert alert-danger mb-0">
        <i class="fas fa-exclamation-triangle me-1"></i>
        <strong>Warning:</strong> Restoring will overwrite your current configuration,
        device database, automations, groups, and all settings.
        The service must be restarted afterwards.
        <div class="mt-2">
          <span id="restoreFileName" class="fw-semibold"></span>
          <span id="restoreFileSize" class="text-muted ms-2"></span>
        </div>
        <div class="mt-2" id="restorePassphraseRow">
          <label class="form-label small mb-1" for="restorePassphrase">Passphrase <span class="fw-normal">(encrypted backups only)</span></label>
          <input type="password" class="form-control form-control-sm" id="restorePassphrase"
                 autocomplete="off" style="max-width: 22rem">
        </div>
        <div class="mt-3 d-flex gap-2">
          <button class="btn btn-danger btn-sm" onclick="window.confirmRestore()">
            <i class="fas fa-check me-1"></i> Confirm Restore
          </button>
          <button class="btn btn-outline-secondary btn-sm" onclick="window.cancelRestore()">
            Cancel
          </button>
        </div>
      </div>
    </div>
    `;

    loadBackupInfo();

    // Scheduled backups (admin) sit under the manual ones.
    let sched = document.getElementById('backupScheduleHost');
    if (!sched) {
        sched = document.createElement('div');
        sched.id = 'backupScheduleHost';
        el.after(sched);
    }
    initBackupSchedule(sched);
}

async function loadBackupInfo() {
    try {
        const res = await fetch('/api/backup/info');
        const data = await res.json();
        if (data.success) {
            const el = document.getElementById('backupStatus');
            if (el) {
                const count = data.files.filter(f => f.exists).length;
                el.innerHTML = `<span class="text-muted">${count} files · ${data.total_size_mb} MB</span>`;
            }
        }
    } catch (_) { /* silent */ }
}

async function createNetworkBackup() {
    const btn = document.getElementById('btnCreateBackup');
    const status = document.getElementById('backupStatus');

    btn.disabled = true;
    btn.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i> Creating...';

    try {
        const res = await fetch('/api/backup/create');
        if (!res.ok) throw new Error(`HTTP ${res.status}`);

        const blob = await res.blob();
        const disposition = res.headers.get('Content-Disposition') || '';
        const match = disposition.match(/filename="?([^"]+)"?/);
        const filename = match ? match[1] : `zmm_backup_${Date.now()}.zip`;

        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(url);

        status.innerHTML = `<span class="text-success"><i class="fas fa-check me-1"></i>${filename}</span>`;
    } catch (e) {
        status.innerHTML = `<span class="text-danger">Backup failed: ${e.message}</span>`;
    } finally {
        btn.disabled = false;
        btn.innerHTML = '<i class="fas fa-file-archive me-1"></i> Download Backup';
    }
}

function handleRestoreFile(input) {
    const file = input.files[0];
    if (!file) return;

    _pendingRestoreFile = file;
    document.getElementById('restoreFileName').textContent = file.name;
    document.getElementById('restoreFileSize').textContent =
        `(${(file.size / (1024 * 1024)).toFixed(2)} MB)`;
    document.getElementById('restoreConfirmPanel').classList.remove('d-none');
}

async function confirmRestore() {
    if (!_pendingRestoreFile) {
        showSettingsAlert('danger', 'Select a backup file first.');
        return;
    }

    const formData = new FormData();
    formData.append('file', _pendingRestoreFile);
    const passphrase = document.getElementById('restorePassphrase')?.value;
    if (passphrase) formData.append('passphrase', passphrase);

    const status = document.getElementById('restoreStatus');
    if (status) status.innerHTML = '<span class="text-muted"><i class="fas fa-spinner fa-spin me-1"></i> Restoring…</span>';

    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 30000);

    try {
        const resp = await fetch('/api/backup/restore', {
            method: 'POST',
            body: formData,
            signal: controller.signal,
        });
        clearTimeout(timer);

        const result = await resp.json();
        if (result.success) {
            showSettingsAlert('success', `Restored ${result.restored_count} files. Waiting for restart…`);
            if (status) status.innerHTML = '';
            pollForRestart(window.location.origin);
        } else {
            showSettingsAlert('danger', `Restore failed: ${result.error}`);
            if (status) status.innerHTML = '';
            if (result.needs_passphrase) document.getElementById('restorePassphrase')?.focus();
        }

    } catch (e) {
        clearTimeout(timer);
        if (e.name === 'AbortError' || e.message.toLowerCase().includes('network')) {
            showSettingsAlert('warning', 'Connection lost — restore likely succeeded. Waiting for server…');
            if (status) status.innerHTML = '';
            pollForRestart(window.location.origin);
        } else {
            showSettingsAlert('danger', `Restore failed: ${e.message}`);
            if (status) status.innerHTML = '';
        }
    }
}

function pollForRestart(baseUrl, attempts = 20) {
    let tries = 0;
    const iv = setInterval(async () => {
        try {
            const r = await fetch(`${baseUrl}/api/system/health`);
            if (r.ok) {
                clearInterval(iv);
                window.location.href = baseUrl;
            }
        } catch (_) {}
        if (++tries >= attempts) {
            clearInterval(iv);
            showSettingsAlert('danger', 'Server did not come back. Check the address manually.');
        }
    }, 2000);
}

function cancelRestore() {
    _pendingRestoreFile = null;
    document.getElementById('restoreConfirmPanel').classList.add('d-none');
    document.getElementById('restoreFileInput').value = '';
    document.getElementById('restoreStatus').innerHTML = '';
}

// EXPORT GLOBALS FOR HTML INLINE ONCLICK

export async function saveSettingsConfig() {
    await saveStructuredConfig();
}

export async function saveSettingsConfigAndRestart() {
    // Check before saving: if the restart can't happen the user should choose
    // whether to save now and restart later, rather than find out afterwards.
    const blocked = await blockIfRestartForbidden();
    if (blocked) {
        showSettingsAlert('warning', restartBlockedText(blocked) +
            ' Use Save on its own to keep your changes — they apply at the next restart.');
        return;
    }

    const ok = await saveStructuredConfig(true);
    if (!ok) return;
    showSettingsAlert('warning', 'Configuration saved — restarting the service. This page will reconnect shortly…');
    try {
        const res = await fetch('/api/system/restart', { method: 'POST' });
        if (res && res.status === 409) {
            // A swap began between the pre-check and the click.
            const body = await res.json().catch(() => ({}));
            showSettingsAlert('warning', 'Configuration saved, but the restart was refused: ' +
                restartBlockedText(body.reason));
            applyRestartGuard({ allowed: false, reason: body.reason });
            return;
        }
    } catch (e) {
        // The connection drops as the process restarts — that's expected.
    }
    // Give the process time to come back, then reload.
    setTimeout(() => window.location.reload(), 8000);
}

window.runSpectrumScan = runSpectrumScan;
window.saveSettingsConfig = saveSettingsConfig;
window.saveSettingsConfigAndRestart = saveSettingsConfigAndRestart;
window.loadSpectrumHistory = loadSpectrumHistory;
window.createNetworkBackup = createNetworkBackup;
window.handleRestoreFile = handleRestoreFile;
window.confirmRestore = confirmRestore;
window.cancelRestore = cancelRestore;


function showSettingsAlert(type, msg) {
    const el = document.getElementById('settingsAlert');
    if (!el) return;
    el.className = `alert alert-${type} small`;
    el.textContent = msg;
    el.style.display = 'block';
    setTimeout(() => { el.style.display = 'none'; }, 6000);
}