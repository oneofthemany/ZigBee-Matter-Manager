/**
 * Device Modal Management
 * Orchestrates the device detail modal by importing tab renderers.
 */

import { state } from './state.js';
import { escapeHtml } from './utils.js';
import { renamePrompt } from './actions.js';
import { hasCluster } from './modal/config.js';
import { onSliderSettled, renderAround } from './slider-hold.js';
import { renderChamberPicker, ensureChambers } from './chambers.js';
import { renderOverviewTab, refreshOverview, saveConfig } from './modal/overview.js';
import { renderControlTab, refreshHeatingManaged } from './modal/control.js';
import { renderBindingTab } from './modal/binding.js';
import { renderCapsTab } from './modal/clusters.js';
import { renderAutomationTab, initAutomationTab } from './modal/automation.js';
import { renderProfileTab, initProfileTab, cleanupProfileInspector } from './modal/profile.js';
import { bindScheduleEvents } from './modal/schedule.js';
import { renderOTATab, handleOTAProgress } from './modal/ota.js';
import { renderHistoryTab, initHistoryTab } from './modal/history.js';
import { renderMatterClustersTab, initMatterClustersTab } from './modal/matter-clusters.js';
import { renderMatterEventsTab } from './modal/matter-events.js';
import { renderMatterEndpointsTab, initMatterEndpointsTab } from './modal/matter-endpoints.js';
import {
    renderSettingsTab,
    initSettingsTab,
    applyInterviewStatusUpdate,
    startRetryInterview,
    deleteAndRepair,
} from './modal/device-settings.js';

// Re-export these functions so main.js (and others) can still import them from here
export { renderOverviewTab, renderControlTab, renderBindingTab, renderCapsTab, renderAutomationTab, renderProfileTab, saveConfig, handleOTAProgress, renderSettingsTab, applyInterviewStatusUpdate };

const LAST_TAB_KEY = 'zbm-device-modal-tab';

const devTab = (id, label, active = false) =>
    `<li class="nav-item"><button class="nav-link${active ? ' active' : ''}" data-bs-toggle="tab" data-bs-target="#${id}">${label}</button></li>`;
const devMenuTab = (id, label) =>
    `<li><button class="dropdown-item" type="button" data-bs-toggle="tab" data-bs-target="#${id}">${label}</button></li>`;

export async function openDeviceModal(d) {
    // WiFi AC units get their own capability-aware modal
    if (d?.protocol === 'wifi' && d?.ac_unit_id) {
        const { openAcModal } = await import('./modal/ac-modal.js');
        return openAcModal(d.ac_unit_id);
    }
    // Blueair purifiers (cloud account) likewise
    if (d?.blueair_device_id) {
        const { openBlueairModal } = await import('./modal/blueair-modal.js');
        return openBlueairModal(d.blueair_device_id);
    }
    // HomeKit TVs (local HAP pairing)
    if (d?.homekit_device_id) {
        const { openHomekitModal } = await import('./modal/homekit-modal.js');
        return openHomekitModal(d.homekit_device_id);
    }
    // Shelly / ESPHome: controls from the device's own channel list
    if (d?.lan_kind) {
        const { openLanDeviceModal } = await import('./modal/lan-device-modal.js');
        return openLanDeviceModal(d.ieee);
    }
    // Cameras: the live view
    if (d?.camera_id) {
        const { openCameraFromDevice } = await import('./cameras-page.js');
        return openCameraFromDevice(d.camera_id);
    }
    // Nuki bridge locks likewise (matter-commissioned locks fall through
    // to the standard modal, whose Control tab has lock/unlock/unlatch)
    if (d?.nuki_lock_id) {
        const { openNukiModal } = await import('./modal/nuki-modal.js');
        return openNukiModal(d.nuki_lock_id);
    }
    // Refresh heating-controller managed set so the Control tab can disable
    // direct heating controls for managed devices. Non-blocking failure.
    await refreshHeatingManaged().catch(() => {});
    // The chamber picker renders synchronously from the cached registry.
    await ensureChambers().catch(() => {});
    const cachedDev = (d && d.ieee && state.deviceCache[d.ieee]) ? state.deviceCache[d.ieee] : d;
    const isZigbee = !cachedDev.protocol || cachedDev.protocol === 'zigbee';
    state.currentDeviceIeee = cachedDev.ieee;

    const modalBody = document.getElementById('capModalBody');
    if (!modalBody) return;

    let html = `
        <div class="mb-3 d-flex justify-content-between align-items-center">
            <div>
                <h5 class="d-flex align-items-center">
                    <span class="device-title">${escapeHtml(cachedDev.friendly_name)}</span>
                    <button type="button" class="btn btn-link btn-sm p-0 ms-2 text-muted device-rename-btn"
                            title="Rename" aria-label="Rename device">
                        <i class="fas fa-pen fa-xs" aria-hidden="true"></i>
                    </button>
                </h5>
                <div class="text-muted small font-monospace">${
                    cachedDev.protocol === 'matter'
                    ? (cachedDev.ip_addresses?.length
                        ? cachedDev.ip_addresses[0]
                        : `Node ${cachedDev.state?.node_id || '?'}`)
                        : cachedDev.ieee
                }</div>
                ${renderChamberPicker(cachedDev)}
            </div>
            <div>
                ${!isZigbee ? `<span class="badge bg-info me-1">${cachedDev.network_type === 'thread' ? 'Thread' : cachedDev.network_type === 'wifi' ? 'WiFi' : 'Matter'}</span>` : ''}
                <span class="badge bg-secondary">${escapeHtml(cachedDev.manufacturer)}</span>
                <span class="badge bg-secondary">${escapeHtml(cachedDev.model)}</span>
            </div>
        </div>

        <ul class="nav nav-tabs mb-3" id="devTabs">
            ${devTab('tab-overview', 'Overview', true)}
            ${devTab('tab-control', 'Control')}
            ${devTab('tab-history', 'History')}
            ${devTab('tab-automation', 'Automation')}
            ${devTab('tab-ota', 'OTA')}
            ${isZigbee ? devTab('tab-dev-settings', 'Settings') : ''}
            <!-- Fixed popper strategy so the phone rail's overflow-x doesn't clip the menu -->
            <li class="nav-item dropdown">
                <button class="nav-link dropdown-toggle" type="button" data-bs-toggle="dropdown" aria-expanded="false"
                        data-bs-popper-config='{"strategy":"fixed"}'>Advanced</button>
                <ul class="dropdown-menu dropdown-menu-end">
                    ${isZigbee
                        ? devMenuTab('tab-binding', 'Binding') + devMenuTab('tab-caps', 'Clusters')
                          + devMenuTab('tab-profile', 'Device definition')
                        : devMenuTab('tab-caps', 'Clusters') + devMenuTab('tab-endpoints', 'Endpoints')}
                </ul>
            </li>
        </ul>

        <div class="tab-content">
            <div class="tab-pane fade show active" id="tab-overview">
                ${renderOverviewTab(cachedDev)}
            </div>
            <div class="tab-pane fade" id="tab-control">
                ${!isZigbee ? renderMatterEventsTab(cachedDev) : ''}
                ${renderControlTab(cachedDev)}
            </div>
            <div class="tab-pane fade" id="tab-history">
                ${renderHistoryTab(cachedDev)}
            </div>
            <div class="tab-pane fade" id="tab-ota">
                ${renderOTATab(cachedDev)}
            </div>
            ${isZigbee ? `
            <div class="tab-pane fade" id="tab-binding">
                ${renderBindingTab(cachedDev)}
            </div>
            ` : ''}
            <div class="tab-pane fade" id="tab-caps">
                ${isZigbee ? renderCapsTab(cachedDev) : renderMatterClustersTab(cachedDev)}
            </div>
            ${!isZigbee ? `
            <div class="tab-pane fade" id="tab-endpoints">
                ${renderMatterEndpointsTab(cachedDev)}
            </div>
            ` : ''}
            <div class="tab-pane fade" id="tab-automation">
                ${renderAutomationTab(cachedDev)}
            </div>
            ${isZigbee ? `
            <div class="tab-pane fade" id="tab-profile">
                ${renderProfileTab(cachedDev)}
            </div>
            ` : ''}
            ${isZigbee ? `
            <div class="tab-pane fade" id="tab-dev-settings">
                ${renderSettingsTab(cachedDev)}
            </div>
            ` : ''}
        </div>
    `;

    modalBody.innerHTML = html;

    modalBody.querySelector('.device-rename-btn').addEventListener('click', () => {
        const ieee = cachedDev.ieee;
        renamePrompt(ieee, state.deviceCache[ieee]?.friendly_name ?? cachedDev.friendly_name);
    });

    if (!isZigbee) {
        const capsTab = modalBody.querySelector('[data-bs-target="#tab-caps"]');
        if (capsTab) {
            capsTab.addEventListener('shown.bs.tab', () => {
                initMatterClustersTab(cachedDev.state?.node_id);
            });
        }
    }

    if (!isZigbee) {
        const epTab = modalBody.querySelector('[data-bs-target="#tab-endpoints"]');
        if (epTab) {
            epTab.addEventListener('shown.bs.tab', () => {
                initMatterEndpointsTab(cachedDev.state?.node_id);
            });
        }
    }

    // Bind schedule calendar events for thermostat devices
    if (hasCluster(cachedDev, 0x0201)) {
        bindScheduleEvents(cachedDev.ieee);
    }

    // Hydrate automation tab when clicked (lazy load API data)
    const autoTab = modalBody.querySelector('[data-bs-target="#tab-automation"]');
    if (autoTab) {
        autoTab.addEventListener('shown.bs.tab', () => {
            initAutomationTab(cachedDev.ieee);
        });
    }

    // Hydrate settings tab when clicked, and on first show
    const settingsTab = modalBody.querySelector('[data-bs-target="#tab-dev-settings"]');
    if (settingsTab && cachedDev.ieee) {
        settingsTab.addEventListener('shown.bs.tab', () => {
            initSettingsTab(cachedDev.ieee);
        });
    }


    const histTab = modalBody.querySelector('[data-bs-target="#tab-history"]');
    if (histTab) {
        histTab.addEventListener('shown.bs.tab', () => {
            initHistoryTab(cachedDev.ieee);
        });
    }

    const modalEl = document.getElementById('capModal');
    if (modalEl) {
        // The Signal Inspector now lives inside the Profile tab; tear its
        // live stream down when the modal closes.
        modalEl.addEventListener('hidden.bs.modal', () => cleanupProfileInspector(), { once: true });
        new bootstrap.Modal(modalEl).show();
    }

    const profTab = modalBody.querySelector('[data-bs-target="#tab-profile"]');
    if (profTab) {
        profTab.addEventListener('shown.bs.tab', () => initProfileTab(cachedDev.ieee));
        // The Signal Inspector lives inside the Profile tab now — stop its live
        // stream when the user leaves the tab.
        profTab.addEventListener('hidden.bs.tab', () => cleanupProfileInspector());
    }

    // Reopen on the tab last used, when this device has it (Matter lacks Profile etc.).
    const devTabs = modalBody.querySelector('#devTabs');
    let lastTab = null;
    try { lastTab = localStorage.getItem(LAST_TAB_KEY); } catch (e) { /* storage unavailable */ }
    const lastBtn = lastTab && devTabs.querySelector(`[data-bs-target="#${CSS.escape(lastTab)}"]`);
    if (lastBtn) bootstrap.Tab.getOrCreateInstance(lastBtn).show();
    devTabs.addEventListener('shown.bs.tab', e => {
        try { localStorage.setItem(LAST_TAB_KEY, e.target.dataset.bsTarget.slice(1)); } catch (err) { /* ignore */ }
    });
}

const FIELD = 'select, textarea, input:not([type="range"], [type="checkbox"], [type="radio"])';
let behind = false;        // a tab sat out an update because of an edit
let pointerDown = false;

const changed = el => (el.options
    ? [...el.options].some(o => o.selected !== o.defaultSelected) && el.selectedIndex > 0
    : el.value !== el.defaultValue);

/** A redraw would lose what is being entered in `tab`. `form`: a changed field
 *  counts until it is sent, not only while it has focus. */
function beingEdited(tab, form = false) {
    const el = document.activeElement;
    const busy = (!!el?.matches?.(FIELD) && tab.contains(el))
        || (form && [...(tab.querySelectorAll?.(FIELD) || [])].some(changed));
    if (busy) behind = true;
    return busy;
}

function redrawOpen() {
    refreshModalState(state.deviceCache[state.currentDeviceIeee]);
}

function catchUp() {
    if (!behind) return;
    behind = false;
    redrawOpen();
}

onSliderSettled('dev:', key => {
    if (key.startsWith(`dev:${state.currentDeviceIeee}:`)) redrawOpen();
});

document.addEventListener('pointerdown', () => { pointerDown = true; }, true);
for (const type of ['pointerup', 'pointercancel']) {
    // After the click: a redraw before it would take the button away.
    document.addEventListener(type, () => { pointerDown = false; setTimeout(catchUp, 0); }, true);
}
document.addEventListener('focusout', e => {
    const tab = e.target.matches?.(FIELD) && e.target.closest('#capModalBody .tab-pane');
    if (tab && !pointerDown && !tab.contains(e.relatedTarget)) setTimeout(catchUp, 0);
});
// These send as they change, so the edit is over though the focus stays. An
// Aqara source only fills in the field beside it.
document.addEventListener('change', e => {
    if (e.target.matches?.('#tab-control select[onchange]:not([id^="aq-src-"]), #tab-control input[type="color"]')) e.target.blur();
});

export function refreshModalState(device) {
    if (!device) return;
    const isZigbee = !device.protocol || device.protocol === 'zigbee';

    // Header badges
    const modalBody = document.getElementById('capModalBody');
    if (modalBody) {
        const badges = modalBody.querySelectorAll(':scope > div:first-child .badge.bg-secondary');
        if (badges.length >= 2) {
            badges[badges.length - 2].textContent = device.manufacturer || 'Unknown';
            badges[badges.length - 1].textContent = device.model || 'Unknown';
        }
        const title = modalBody.querySelector(':scope > div:first-child .device-title');
        if (title && device.friendly_name) title.textContent = device.friendly_name;
    }

    // Overview — never over a settings form in use
    const overviewTab = document.getElementById('tab-overview');
    if (overviewTab) refreshOverview(overviewTab, device);

    // Control — around a slider in use, and never over a field being filled in
    const controlTab = document.getElementById('tab-control');
    if (controlTab && !beingEdited(controlTab)) {
        const drawn = renderAround(controlTab,
            (!isZigbee ? renderMatterEventsTab(device) : '') + renderControlTab(device));
        if (drawn && hasCluster(device, 0x0201)) bindScheduleEvents(device.ieee);
    }

    // Binding
    const bindingTab = document.getElementById('tab-binding');
    if (bindingTab && !beingEdited(bindingTab, true)) bindingTab.innerHTML = renderBindingTab(device);

    // Clusters
    const capsTab = document.getElementById('tab-caps');
    if (capsTab && !beingEdited(capsTab, true)) {
        capsTab.innerHTML = isZigbee ? renderCapsTab(device) : renderMatterClustersTab(device);
    }

    // OTA
    const otaTab = document.getElementById('tab-ota');
    if (otaTab && !beingEdited(otaTab)) otaTab.innerHTML = renderOTATab(device);

}

/**
 * Heavier refresh, called once when an interview completes.
 * Re-runs lazy-init for tabs whose data depends on the device's
 * post-interview shape (attributes, capabilities, definitions).
 */
export function refreshModalAfterInterview(device) {
    if (!device) return;
    const isZigbee = !device.protocol || device.protocol === 'zigbee';

    // Cheap pass first
    refreshModalState(device);

    // History — repopulate attribute dropdown against new telemetry
    const histTab = document.getElementById('tab-history');
    if (histTab && device.ieee) {
        histTab.innerHTML = renderHistoryTab(device);
        // Only re-init if the user is currently looking at it
        if (histTab.classList.contains('active')) {
            try { initHistoryTab(device.ieee); } catch(e) {}
        }
    }

    // Mappings — definitions/cluster set may have changed

    const profTab = document.getElementById('tab-profile');
    if (profTab) {
        profTab.innerHTML = renderProfileTab(device);
        if (profTab.classList.contains('active') && device.ieee) {
            try { initProfileTab(device.ieee); } catch(e) {}
        }
    }


    // Automation — available targets may have changed
    const autoTab = document.getElementById('tab-automation');
    if (autoTab) {
        autoTab.innerHTML = renderAutomationTab(device);
        if (autoTab.classList.contains('active') && device.ieee) {
            try { initAutomationTab(device.ieee); } catch(e) {}
        }
    }

    // Matter endpoints
    if (!isZigbee) {
        const epTab = document.getElementById('tab-endpoints');
        if (epTab) {
            epTab.innerHTML = renderMatterEndpointsTab(device);
            if (epTab.classList.contains('active') && device.state?.node_id) {
                try { initMatterEndpointsTab(device.state.node_id); } catch(e) {}
            }
        }
    }
}

export function getDeviceStateHtml(d) {
    if (!d.state) return '';
    const keys = Object.keys(d.state).filter(k =>
        !['last_seen', 'power_source', 'available', 'manufacturer', 'model'].includes(k) && !k.startsWith('dp_') && !k.includes('_raw')
    );
    return keys.map(k => `<span class="badge bg-light text-dark border m-1">${k}: ${d.state[k]}</span>`).join(" ");
}

// Global exposure
window.getDeviceStateHtml = getDeviceStateHtml;