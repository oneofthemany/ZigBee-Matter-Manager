/**
 * Groups Management Module
 * Handles Zigbee group creation, management, and control
 */

import { state } from './state.js';
import { confirmDialog } from './dialogs.js';
import { escapeHtml, jsArg } from './utils.js';
import { show } from './device-readings.js';
import {
    CT_MAX_K, CT_MIN_K, CT_REST_K, allRefused, groupColor, groupIsOn, groupKelvin, groupLevel, guessGroupPower,
    hexToHS, hsToHex,
} from './group-readings.js';
import { dropSlider, holdSlider, onSliderSettled, sliderAttrs, sliderValue } from './slider-hold.js';
import { ensureChambers, getChambers, chamberName } from './chambers.js';

const log = zmmLog('groups');

// Groups state
const groupsState = {
    allGroups: [],
    selectedBaseDevice: null,
    compatibleDevices: [],
    selectedDevices: new Set(),
    currentGroup: null
};

/**
 * Initialize groups tab
 */
export async function initGroups() {
    log.log("Initialising groups management...");

    // Load existing groups
    await loadGroups();

    // Populate base device dropdown when tab is shown
    const groupsTab = document.querySelector('button[data-bs-target="#groups"]');
    if (groupsTab) {
        groupsTab.addEventListener('shown.bs.tab', () => {
            populateBaseDeviceDropdown();
        });
    }

    // Also populate immediately if devices already loaded
    if (state.devices && state.devices.length > 0) {
        populateBaseDeviceDropdown();
    }

    // Attach Create Button Listener
    const createBtn = document.getElementById('createGroupBtn');
    if (createBtn) {
        createBtn.onclick = createGroup;
    }

    log.log("Groups management initialised");
}

/**
 * Load all groups from API
 */
async function loadGroups() {
    try {
        const response = await fetch('/api/groups');
        const groups = await response.json();

        groupsState.allGroups = groups;
        renderGroupsList(groups);

        // Update count badge
        const countBadge = document.getElementById('groupCount');
        if (countBadge) {
            countBadge.textContent = groups.length;
        }

        log.log(`Loaded ${groups.length} groups`);

    } catch (error) {
        log.error("Failed to load groups:", error);
    }
}

/**
 * Populate base device dropdown
 */
function populateBaseDeviceDropdown() {
    const select = document.getElementById('baseDevice');
    if (!select) return;

    select.innerHTML = '<option value="">-- Choose a device --</option>';

    // Use imported state from state.js
    if (!state.devices || state.devices.length === 0) {
        log.log("No devices available for grouping yet");
        return;
    }

    const devices = state.devices.filter(d => d.type !== 'Coordinator');

    log.log(`Populating dropdown with ${devices.length} devices`);

    devices.forEach(device => {
        const option = document.createElement('option');
        option.value = device.ieee;
        option.textContent = `${device.friendly_name} (${device.manufacturer || '?'} ${device.model || '?'})`;
        select.appendChild(option);
    });
}

/**
 * Handle base device selection
 */
window.onBaseDeviceSelected = async function() {
    const select = document.getElementById('baseDevice');
    const ieee = select.value;

    if (!ieee) {
        hideBaseDeviceInfo();
        return;
    }

    // Find device in imported state
    const device = state.devices.find(d => d.ieee === ieee);
    if (!device) {
        log.error(`Device ${ieee} not found in state`);
        return;
    }

    groupsState.selectedBaseDevice = device;
    groupsState.selectedDevices.clear();
    groupsState.selectedDevices.add(ieee); // Add base device

    // Show device info
    showBaseDeviceInfo(device);

    // Load compatible devices
    await loadCompatibleDevices(ieee);
}

/**
 * Show base device information
 */
function showBaseDeviceInfo(device) {
    const infoDiv = document.getElementById('baseDeviceInfo');
    if (!infoDiv) return;

    infoDiv.classList.remove('d-none');

    const nameSpan = document.getElementById('baseDeviceName');
    if (nameSpan) nameSpan.textContent = device.friendly_name;

    // Determine device type from capabilities
    let deviceType = device.type || 'Unknown';
    const model = (device.model || '').toLowerCase();

    if (deviceType === 'Unknown') {
        if (model.includes('light') || model.includes('bulb') || model.includes('lamp') || model.includes('spot')) deviceType = 'Light';
        else if (model.includes('switch') || model.includes('plug') || model.includes('socket')) deviceType = 'Switch';
        else if (model.includes('cover') || model.includes('blind') || model.includes('curtain')) deviceType = 'Cover';
    }

    const typeSpan = document.getElementById('baseDeviceType');
    if (typeSpan) typeSpan.textContent = deviceType;

    // Show capabilities (mock for now - will come from backend)
    const capabilitiesDiv = document.getElementById('baseDeviceCapabilities');
    if (capabilitiesDiv) {
        // Just show hints based on type for now until we fetch real ones
        let capsHtml = '';
        if (deviceType === 'Light' || deviceType === 'Switch') {
            capsHtml += `<span class="capability-badge bg-success text-white"><i class="fas fa-power-off"></i> On/Off</span>`;
        }
        if (deviceType === 'Light' && (model.includes('dimmable') || model.includes('bulb'))) {
            capsHtml += `<span class="capability-badge bg-info text-white"><i class="fas fa-sun"></i> Brightness</span>`;
        }

        capabilitiesDiv.innerHTML = capsHtml || '<span class="text-muted">Loading...</span>';
    }
}

/**
 * Hide base device info
 */
function hideBaseDeviceInfo() {
    const sections = [
        'baseDeviceInfo',
        'compatibleDevicesSection',
        'commonCapabilitiesSection'
    ];

    sections.forEach(id => {
        const element = document.getElementById(id);
        if (element) element.classList.add('d-none');
    });

    const createBtn = document.getElementById('createGroupBtn');
    if (createBtn) createBtn.disabled = true;
}

/**
 * Load compatible devices
 */
async function loadCompatibleDevices(ieee) {
    try {
        const response = await fetch(`/api/devices/${ieee}/compatible`);
        const compatible = await response.json();

        groupsState.compatibleDevices = compatible;
        renderCompatibleDevices(compatible);

        // Show section
        const section = document.getElementById('compatibleDevicesSection');
        if (section) section.classList.remove('d-none');

    } catch (error) {
        log.error("Failed to load compatible devices:", error);
    }
}

/**
 * Render compatible devices list
 */
function renderCompatibleDevices(devices) {
    const container = document.getElementById('compatibleDevicesList');
    if (!container) return;

    if (devices.length === 0) {
        container.innerHTML = '<p class="text-muted text-center p-3">No compatible devices found</p>';
        return;
    }

    // Smart sort: devices with similar names to base device come first
    const baseDevice = groupsState.selectedBaseDevice;
    if (baseDevice && baseDevice.friendly_name) {
        const baseName = baseDevice.friendly_name.toLowerCase();
        const baseWords = baseName.split(/[\s_-]+/).filter(w => w.length > 2);

        devices.sort((a, b) => {
            const aName = (a.name || a.ieee).toLowerCase();
            const bName = (b.name || b.ieee).toLowerCase();

            // Calculate similarity scores
            let aScore = 0;
            let bScore = 0;

            baseWords.forEach(word => {
                if (aName.includes(word)) aScore++;
                if (bName.includes(word)) bScore++;
            });

            // Sort by score descending, then alphabetically
            if (bScore !== aScore) {
                return bScore - aScore;
            }
            return aName.localeCompare(bName);
        });
    }

    container.innerHTML = '';
    log.log(`Rendering ${devices.length} compatible devices`);

    devices.forEach(device => {
        const safeId = device.ieee.replace(/:/g, '_');

        const item = document.createElement('div');
        item.className = 'device-checkbox-item';
        item.innerHTML = `
            <div class="form-check">
                <input class="form-check-input" type="checkbox"
                       id="dev_${safeId}"
                       value="${device.ieee}"
                       onchange="onDeviceCheckChanged('${device.ieee}')">
                <label class="form-check-label" for="dev_${safeId}">
                    <strong>${escapeHtml(device.name || device.ieee)}</strong>
                    <div class="small text-muted">${escapeHtml(device.type || 'Unknown type')}</div>
                    ${renderCapabilityBadges(device.capabilities || [])}
                </label>
            </div>
        `;
        container.appendChild(item);
    });
}

/**
 * Render capability badges
 */
function renderCapabilityBadges(capabilities) {
    const badges = {
        'on_off': '<span class="capability-badge bg-success text-white"><i class="fas fa-power-off"></i> On/Off</span>',
        'brightness': '<span class="capability-badge bg-info text-white"><i class="fas fa-sun"></i> Brightness</span>',
        'color_temp': '<span class="capability-badge bg-warning text-dark"><i class="fas fa-thermometer-half"></i> Color Temp</span>',
        'color_xy': '<span class="capability-badge bg-primary text-white"><i class="fas fa-palette"></i> Color</span>',
        'position': '<span class="capability-badge bg-secondary text-white"><i class="fas fa-arrows-alt-v"></i> Position</span>',
    };

    return capabilities.map(cap => badges[cap] || '').join(' ');
}

/**
 * Handle device checkbox change
 */
window.onDeviceCheckChanged = function(ieee) {
    // Replace colons for valid HTML ID lookup
    const safeId = ieee.replace(/:/g, '_');
    const checkbox = document.getElementById(`dev_${safeId}`);

    if (!checkbox) {
        log.error(`Checkbox not found for IEEE: ${ieee} (ID: dev_${safeId})`);
        return;
    }

    if (checkbox.checked) {
        groupsState.selectedDevices.add(ieee);
        log.log(`Added device ${ieee} to selection`);
    } else {
        groupsState.selectedDevices.delete(ieee);
        log.log(`Removed device ${ieee} from selection`);
    }

    // Update button state and common capabilities
    updateGroupCreationState();
}

/**
 * Update group creation state
 */
function updateGroupCreationState() {
    const selectedCount = groupsState.selectedDevices.size;
    const btn = document.getElementById('createGroupBtn');

    if (!btn) return;

    // Need at least 2 devices
    if (selectedCount >= 2) {
        btn.disabled = false;
        showCommonCapabilities();
    } else {
        btn.disabled = true;
        const section = document.getElementById('commonCapabilitiesSection');
        if (section) section.classList.add('d-none');
    }
}

/**
 * Show common capabilities
 */
function showCommonCapabilities() {
    // Get capabilities for all selected devices
    const selectedIEEEs = Array.from(groupsState.selectedDevices);

    // For now, mock the common capabilities
    // In production, this would calculate intersection of all device capabilities
    const section = document.getElementById('commonCapabilitiesSection');
    const info = document.getElementById('commonCapabilitiesInfo');

    if (!section || !info) return;

    info.innerHTML = `
        <div class="mb-2">
            <strong>✅ On/Off Control:</strong> Turn all devices on/off together
        </div>
        <div class="mb-2">
            <strong>✅ Brightness Control:</strong> Adjust brightness for all devices
        </div>
        <div class="text-muted small">
            Selected ${selectedIEEEs.length} devices
        </div>
    `;

    section.classList.remove('d-none');
}

/**
 * Create group
 */
window.createGroup = async function() {
    const name = document.getElementById('groupName').value.trim();

    if (!name) {
        window.toast.warning('Please enter a group name');
        return;
    }

    if (groupsState.selectedDevices.size < 2) {
        window.toast.warning('Please select at least 2 devices');
        return;
    }

    const devices = Array.from(groupsState.selectedDevices);

    // Debug logging
    log.log(`Creating group "${name}" with devices:`, devices);

    try {
        const response = await fetch('/api/groups/create', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name, devices })
        });

        const result = await response.json();

        if (result.error) {
            window.toast.error(`Error: ${result.error}`);
            return;
        }

        if (result.success) {
            window.toast.success(`Group "${name}" created successfully!`);

            // Reset form
            resetGroupCreation();

            // Reload groups
            await loadGroups();
        }

    } catch (error) {
        log.error("Failed to create group:", error);
        window.toast.error('Failed to create group. Check console for details.');
    }
}

/**
 * Reset group creation form
 */
window.resetGroupCreation = function() {
    const nameInput = document.getElementById('groupName');
    const baseSelect = document.getElementById('baseDevice');

    if (nameInput) nameInput.value = '';
    if (baseSelect) baseSelect.value = '';

    groupsState.selectedBaseDevice = null;
    groupsState.selectedDevices.clear();
    hideBaseDeviceInfo();
}

/**
 * Render groups list
 */
function renderGroupsList(groups) {
    const container = document.getElementById('groupsList');
    if (!container) return;

    if (groups.length === 0) {
        container.innerHTML = `
            <div class="text-center text-muted p-4">
                No groups created yet. Create a group above to get started.
            </div>
        `;
        return;
    }

    container.innerHTML = '';

    groups.forEach(group => {

        const card = document.createElement('div');
        card.className = 'group-card card mb-2';
        card.innerHTML = `
            <div class="card-body">
                <div class="row align-items-center">
                    <div class="col-md-6">
                        <h6 class="mb-1">
                            <i class="fas fa-layer-group text-primary"></i> ${escapeHtml(group.name)}
                        </h6>
                        <small class="text-muted">
                            ${group.type || 'Unknown'} Group • ${group.members.length} devices
                        </small>
                    </div>
                    <div class="col-md-3">
                        ${renderCapabilityBadges(group.capabilities || [])}
                    </div>
                    <div class="col-md-3 text-end">
                        <button class="btn btn-sm btn-primary" onclick="openGroupControl(${group.id})">
                            <i class="fas fa-sliders-h"></i> Control
                        </button>
                        <button class="btn btn-sm btn-outline-danger ms-1" onclick="deleteGroup(${group.id}, ${jsArg(group.name)})" title="Delete Group" aria-label="Delete group ${escapeHtml(group.name)}">
                            <i class="fas fa-trash" aria-hidden="true"></i>
                        </button>
                    </div>
                </div>
                <div class="mt-2">
                    ${renderGroupMembers(group.devices || [])}
                </div>
            </div>
        `;
        container.appendChild(card);
    });
}

/**
 * Render group members
 */
function renderGroupMembers(devices) {
    return devices.map(dev => `
        <span class="member-device">
            <i class="fas fa-lightbulb"></i> ${escapeHtml(dev.name)}
        </span>
    `).join('');
}

/**
 * Quick Delete Group (No Modal)
 */
window.deleteGroup = async function(groupId, groupName) {
    if (!await confirmDialog({
        title: 'Delete group',
        message: `Are you sure you want to delete group "${groupName}"?`,
        detail: 'This will remove it from Home Assistant and Zigbee devices.',
        confirmText: 'Delete',
        variant: 'danger'
    })) {
        return;
    }

    try {
        const response = await fetch(`/api/groups/${groupId}`, {
            method: 'DELETE'
        });

        if (response.ok) {
            await loadGroups();
            window.toast.success(`Group "${groupName}" deleted`);
        } else {
            const data = await response.json();
            window.toast.error(data.error || "Failed to delete group");
        }
    } catch (error) {
        log.error("Failed to delete group:", error);
        window.toast.error('Error deleting group');
    }
}


/** Chamber `<option>`s for the group control modal's chamber select. */
function chamberOptionsHtml(currentId) {
    const chambers = getChambers();
    let opts = `<option value="" ${currentId ? '' : 'selected'}>— No chamber —</option>`;
    opts += chambers.map(c =>
        `<option value="${escapeHtml(c.id)}" ${c.id === currentId ? 'selected' : ''}>${escapeHtml(c.name)}</option>`
    ).join('');
    // A chamber id pointing nowhere (deleted since assignment) shouldn't be
    // silently dropped from the list — show it, flagged, so it can be fixed.
    if (currentId && !chambers.some(c => c.id === currentId)) {
        opts += `<option value="${escapeHtml(currentId)}" selected>${escapeHtml(currentId)} (unknown)</option>`;
    }
    return opts;
}

export async function assignGroupChamber(groupId, chamberId) {
    const select = document.getElementById('groupChamberSelect');
    if (select) select.disabled = true;
    try {
        const res = await fetch(`/api/groups/${groupId}/chamber`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ chamber: chamberId || null }),
        });
        const data = await res.json();
        if (data.error) throw new Error(data.error);

        // Keep the caches in step so Frames and this modal stay correct
        // without a full groups refetch.
        const group = groupsState.allGroups.find(g => g.id === groupId);
        const resolved = data.group?.chamber ?? (chamberId || null);
        if (group) group.chamber = resolved;
        if (groupsState.currentGroup?.id === groupId) groupsState.currentGroup.chamber = resolved;

        window.toast.success(resolved ? `Group moved to ${chamberName(resolved)}` : 'Chamber cleared');
    } catch (e) {
        window.toast.error('Could not set chamber: ' + e.message);
        // Put the control back where it was rather than leaving it showing a
        // chamber the group isn't actually in.
        if (select) select.value = groupsState.currentGroup?.chamber || '';
    } finally {
        if (select) select.disabled = false;
    }
}
window.assignGroupChamber = assignGroupChamber;

/**
 * Open group control modal
 */
window.openGroupControl = async function(groupId) {
    const group = groupsState.allGroups.find(g => g.id === groupId);
    if (!group) {
        log.error(`Group ${groupId} not found`);
        return;
    }

    groupsState.currentGroup = group;

    // The chamber picker renders synchronously from the cached registry, same
    // as the device modal's.
    await ensureChambers().catch(() => {});

    // Set title
    const titleElement = document.getElementById('groupControlTitle');
    if (titleElement) titleElement.textContent = group.name;

    // Show group info
    const infoDiv = document.getElementById('groupInfoDisplay');
    if (infoDiv) {
        infoDiv.innerHTML = `
            <div class="mb-2"><strong>Type:</strong> ${group.type}</div>
            <div class="mb-2"><strong>Devices:</strong> ${group.members.length}</div>
            <div class="mb-2"><strong>Capabilities:</strong> ${renderCapabilityBadges(group.capabilities || [])}</div>
            <div class="d-flex align-items-center gap-2">
                <strong>Chamber:</strong>
                <select id="groupChamberSelect" class="form-select form-select-sm" style="max-width: 200px;"
                        onchange="window.assignGroupChamber(${group.id}, this.value)">
                    ${chamberOptionsHtml(group.chamber)}
                </select>
                <span class="text-muted small">Assigning a chamber shows this group as a control tile in Frames</span>
            </div>
        `;
    }

    // Render control panel
    renderGroupControls(group);

    // Render members
    renderGroupMembersModal(group);

    // Show modal
    const modalElement = document.getElementById('groupControlModal');
    if (modalElement) {
        const modal = new bootstrap.Modal(modalElement);
        modal.show();
    }
}

const sliderKey = (groupId, kind) => `grp:${groupId}:${kind}`;
const membersOf = groupId => groupsState.allGroups.find(g => g.id === groupId)?.members || [];

/** The window's sliders, in the units and ranges of the device window's. */
const GROUP_SLIDERS = {
    bri: { label: 'Brightness', min: 0, max: 100, rest: 0, unit: '%', tolerance: 2,
        read: m => groupLevel(m, 'brightness'),
        command: v => ({ brightness: Math.round((v / 100) * 254) }) },
    ct: { label: 'Colour temperature', min: CT_MIN_K, max: CT_MAX_K, rest: CT_REST_K, unit: 'K', tolerance: 100,
        ends: ['Warm', 'Cool'], css: 'background: linear-gradient(to right, #ffae00, #ffead1, #fff, #d1eaff, #99ccff);',
        read: groupKelvin,
        command: v => ({ color_temp: Math.round(1000000 / v) }) },
    sat: { label: 'Saturation', min: 0, max: 100, rest: 100, unit: '%', tolerance: 2,
        read: m => groupColor(m)?.s },
    // Shown as 100 = open; a group command goes out as Zigbee's 100 = closed.
    pos: { label: 'Position', min: 0, max: 100, rest: 50, unit: '%', tolerance: 2, ends: ['Closed (0%)', 'Open (100%)'],
        read: m => groupLevel(m, 'position'),
        command: v => ({ position: 100 - v }) },
};

function groupSliderHtml(group, kind) {
    const c = GROUP_SLIDERS[kind];
    const key = sliderKey(group.id, kind);
    const shown = sliderValue(key, c.read(group.members));
    return `
        <div data-group-slider="${kind}">
            <label class="form-label small text-muted mb-0" for="groupSlider_${kind}">${c.label}:
                <span data-group-value>${show(shown, c.unit)}</span></label>
            <input type="range" class="form-range" id="groupSlider_${kind}" min="${c.min}" max="${c.max}"
                   value="${shown ?? c.rest}" ${sliderAttrs(key, c.tolerance)} ${c.css ? `style="${c.css}"` : ''}
                   oninput="this.parentElement.querySelector('[data-group-value]').textContent = this.value + '${c.unit}'"
                   onchange="window.groupSliderSend(${group.id}, '${kind}', this.value)">
            ${c.ends ? `<div class="d-flex justify-content-between small text-muted"><span>${c.ends[0]}</span><span>${c.ends[1]}</span></div>` : ''}
        </div>`;
}

window.groupSliderSend = (groupId, kind, value) => (kind === 'sat'
    ? window.sendGroupColor(groupId, null, value)
    : window.controlGroup(groupId, GROUP_SLIDERS[kind].command(Number(value))));

/**
 * Bring the open window up to date in place: a redraw would take a button away
 * under a finger and close the colour picker.
 */
function showGroupValues() {
    const group = groupsState.currentGroup;
    const panel = document.getElementById('groupControlPanel');
    if (!group || !panel) return;
    for (const row of panel.querySelectorAll('[data-group-slider]')) {
        const kind = row.dataset.groupSlider;
        const { read, rest, unit } = GROUP_SLIDERS[kind];
        const shown = sliderValue(sliderKey(group.id, kind), read(group.members));
        const input = row.querySelector('input');
        if (Number(input.value) !== (shown ?? rest)) input.value = shown ?? rest;
        row.querySelector('[data-group-value]').textContent = show(shown, unit);
    }
    const on = groupIsOn(group.members);
    // .active, not .btn-success: the theme draws that one as a quiet outline.
    panel.querySelector('[data-group-on]')?.classList.toggle('active', on === true);
    panel.querySelector('[data-group-off]')?.classList.toggle('active', on === false);
    const power = panel.querySelector('[data-group-power]');
    if (power) power.textContent = show(on === undefined ? undefined : on ? 'On' : 'Off');

    const picker = document.getElementById(`groupColorPicker_${group.id}`);
    const color = groupColor(group.members);
    if (picker && color && document.activeElement !== picker) {
        const h = sliderValue(sliderKey(group.id, 'hue'), color.h);
        picker.dataset.hue = h;     // a pale colour's hex no longer says its hue
        picker.value = hsToHex(h, sliderValue(sliderKey(group.id, 'sat'), color.s));
    }
}

onSliderSettled('grp:', showGroupValues);
window.addEventListener('zmm-device-updated', e => {
    if (groupsState.currentGroup?.members?.includes(e.detail?.ieee)) showGroupValues();
});

function renderGroupControls(group) {
    const panel = document.getElementById('groupControlPanel');
    if (!panel) return;

    const caps = group.capabilities || [];
    const card = body => `<div class="card mb-3"><div class="card-body p-2">${body}</div></div>`;
    let html = '';

    if (caps.includes('on_off')) {
        html += card(`
            <div class="form-label small fw-bold">Power: <span data-group-power></span></div>
            <div class="btn-group w-100">
                <button type="button" data-group-on class="btn btn-outline-success" onclick="controlGroup(${group.id}, {state: 'ON'})">ON</button>
                <button type="button" data-group-off class="btn btn-outline-danger" onclick="controlGroup(${group.id}, {state: 'OFF'})">OFF</button>
            </div>`);
    }

    if (caps.includes('brightness')) html += card(groupSliderHtml(group, 'bri'));

    const ct = caps.includes('color_temp'), color = caps.includes('color_xy');
    if (ct || color) {
        const both = ct && color;
        const mode = (id, value, text, checked) => `
            <input type="radio" class="btn-check" name="groupColorMode_${group.id}" id="${id}_${group.id}"
                   ${checked} onchange="showGroupColorMode(${group.id}, '${value}')">
            <label class="btn btn-outline-secondary btn-sm" for="${id}_${group.id}">${text}</label>`;
        html += card(`
            ${both ? `<div class="form-label small fw-bold">Color Mode</div>
            <div class="btn-group w-100 mb-2" role="group">
                ${mode('groupColorModeTemp', 'temp', 'Temperature', 'checked')}${mode('groupColorModeColor', 'color', 'Color', '')}
            </div>` : ''}
            ${ct ? `<div id="groupColorTempPanel_${group.id}">${groupSliderHtml(group, 'ct')}</div>` : ''}
            ${color ? `<div id="groupColorPickerPanel_${group.id}" ${both ? 'style="display:none"' : ''}>
                <div class="d-flex gap-2 align-items-center">
                    <input type="color" class="form-control form-control-color" id="groupColorPicker_${group.id}"
                           value="#ffffff" aria-label="Colour" onchange="sendGroupColor(${group.id}, this.value)">
                    <div class="flex-grow-1">${groupSliderHtml(group, 'sat')}</div>
                </div>
            </div>` : ''}`);
    }

    if (caps.includes('position')) {
        html += card(`
            <div class="form-label small fw-bold">Cover Control</div>
            <div class="btn-group w-100 mb-2">
                <button type="button" class="btn btn-outline-primary" onclick="controlGroup(${group.id}, {cover_state: 'OPEN'})"><i class="fas fa-arrow-up"></i> Open</button>
                <button type="button" class="btn btn-outline-secondary" onclick="controlGroup(${group.id}, {cover_state: 'STOP'})"><i class="fas fa-stop"></i> Stop</button>
                <button type="button" class="btn btn-outline-primary" onclick="controlGroup(${group.id}, {cover_state: 'CLOSE'})"><i class="fas fa-arrow-down"></i> Close</button>
            </div>
            ${groupSliderHtml(group, 'pos')}`);
    }

    panel.innerHTML = html || '<p class="text-muted">No controls available for this device type.</p>';
    showGroupValues();
}

/** Send a group command, showing its result first and taking it back if every device refuses. */
window.controlGroup = async function(groupId, command) {
    const settlePower = command.state ? guessGroupPower(membersOf(groupId), command.state === 'ON') : null;
    const cover = command.cover_state;
    if (cover === 'STOP') dropSlider(sliderKey(groupId, 'pos'));
    else if (cover) holdSlider(sliderKey(groupId, 'pos'), cover === 'OPEN' ? 100 : 0, 2);
    showGroupValues();
    const takeBack = () => {
        settlePower?.();
        dropSlider(sliderKey(groupId, ''));
        showGroupValues();
    };

    try {
        log.log(`🎮 Sending group ${groupId} command:`, command);

        const response = await fetch(`/api/groups/${groupId}/control`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(command)
        });

        if (!response.ok) {
            throw new Error(`HTTP ${response.status}: ${response.statusText}`);
        }

        const result = await response.json();

        if (result.error) {
            log.error(`❌ Group control error:`, result.error);
            window.toast.error(`Error: ${result.error}`);
            takeBack();
            return;
        }
        if (allRefused(result.results)) takeBack();
        else settlePower?.(result.results);
        showGroupValues();

        log.log(`✅ Group ${groupId} controlled:`, result);

        // Show success feedback
        if (result.results) {
            const successCount = result.results.filter(r => r.success).length;
            const totalCount = result.results.length;

            if (successCount === totalCount) {
                log.log(`✅ All ${totalCount} devices controlled successfully`);
            } else {
                log.warn(`⚠️ ${successCount}/${totalCount} devices controlled`);

                // Show which devices failed with detailed errors
                const failed = result.results.filter(r => r.error);
                if (failed.length > 0) {
                    log.error('❌ Failed devices:', failed);
                    failed.forEach(f => {
                        log.error(`  - Device ${f.ieee}: ${f.error}`);
                    });
                }

                // Only toast if ALL devices failed
                if (successCount === 0) {
                    window.toast.error(`All devices failed to respond. Check console for details.`);
                }
            }
        }

    } catch (error) {
        log.error("❌ Failed to control group:", error);
        window.toast.error(`Failed to control group: ${error.message}`);
        takeBack();
    }
}

/**
 * Render group members in modal
 */
function renderGroupMembersModal(group) {
    const container = document.getElementById('groupMembersList');
    if (!container) return;

    container.innerHTML = group.devices.map(dev => `
        <div class="d-flex justify-content-between align-items-center mb-2 p-2 border rounded">
            <div>
                <strong>${escapeHtml(dev.name)}</strong>
                <br><small class="text-muted">${escapeHtml(dev.model)}</small>
            </div>
            <button class="btn btn-sm btn-outline-danger"
                    onclick="removeDeviceFromGroup(${group.id}, '${dev.ieee}')">
                <i class="fas fa-times"></i> Remove
            </button>
        </div>
    `).join('');
}

/**
 * Remove device from group
 */
window.removeDeviceFromGroup = async function(groupId, ieee) {
    if (!await confirmDialog({
        title: 'Remove device',
        message: 'Remove this device from the group?',
        confirmText: 'Remove',
        variant: 'danger'
    })) return;

    try {
        const response = await fetch(`/api/groups/${groupId}/remove_device`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ieee })
        });

        const result = await response.json();

        if (result.error) {
            window.toast.error(`Error: ${result.error}`);
            return;
        }

        // Reload groups and reopen modal
        await loadGroups();
        openGroupControl(groupId);

    } catch (error) {
        log.error("Failed to remove device:", error);
        window.toast.error('Failed to remove device from group');
    }
}

/**
 * Delete current group (From Modal)
 */
window.deleteCurrentGroup = async function() {
    if (!groupsState.currentGroup) return;

    const group = groupsState.currentGroup;

    if (!await confirmDialog({
        title: 'Delete group',
        message: `Delete group "${group.name}"?`,
        detail: 'This cannot be undone.',
        confirmText: 'Delete',
        variant: 'danger'
    })) return;

    try {
        const response = await fetch(`/api/groups/${group.id}`, {
            method: 'DELETE'
        });

        const result = await response.json();

        if (result.error) {
            window.toast.error(`Error: ${result.error}`);
            return;
        }

        // Close modal
        const modalElement = document.getElementById('groupControlModal');
        if (modalElement) {
            const modalInstance = bootstrap.Modal.getInstance(modalElement);
            if (modalInstance) modalInstance.hide();
        }

        // Reload groups
        await loadGroups();

        window.toast.success(`Group "${group.name}" deleted`);

    } catch (error) {
        log.error("Failed to delete group:", error);
        window.toast.error('Failed to delete group');
    }
}

/**
 * Add device to group
 */
window.addDeviceToGroup = async function() {
    if (!groupsState.currentGroup) return;

    const select = document.getElementById('addDeviceSelect');
    if (!select) return;

    const ieee = select.value;

    if (!ieee) {
        window.toast.warning('Please select a device');
        return;
    }

    try {
        const response = await fetch(`/api/groups/${groupsState.currentGroup.id}/add_device`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ieee })
        });

        const result = await response.json();

        if (result.error) {
            window.toast.error(`Error: ${result.error}`);
            return;
        }

        // Reload and reopen
        await loadGroups();
        openGroupControl(groupsState.currentGroup.id);

    } catch (error) {
        log.error("Failed to add device:", error);
        window.toast.error('Failed to add device to group');
    }
}

window.showGroupColorMode = function(groupId, mode) {
    const tempPanel = document.getElementById(`groupColorTempPanel_${groupId}`);
    const colorPanel = document.getElementById(`groupColorPickerPanel_${groupId}`);
    if (mode === 'temp') {
        if (tempPanel) tempPanel.style.display = '';
        if (colorPanel) colorPanel.style.display = 'none';
    } else {
        if (tempPanel) tempPanel.style.display = 'none';
        if (colorPanel) colorPanel.style.display = '';
    }
};


/** Send a picked colour, or just a new saturation for the colour showing. */
window.sendGroupColor = function(groupId, hexColor, saturation) {
    const picker = document.getElementById(`groupColorPicker_${groupId}`);
    const { h, s } = hexColor ? hexToHS(hexColor)
        : { h: Number(picker.dataset.hue ?? hexToHS(picker.value).h), s: Number(saturation) };
    holdSlider(sliderKey(groupId, 'hue'), h, 2);
    if (hexColor) holdSlider(sliderKey(groupId, 'sat'), s, 2);
    return window.controlGroup(groupId, { hs_color: [h, s] });
};


// Export functions
export {
    loadGroups
};