#!/bin/bash
# =============================================================================
# Zigbee Matter Manager — Container Build & Deploy Script
# =============================================================================

# =============================================================================
# OTA HOTFIX: Diff Check & Live Patching
# =============================================================================
if [[ "${BASH_SOURCE[0]:-$0}" != "${0}" ]] && [[ -n "${ZMM_DATA_DIR:-}" || -n "${DATA_DIR:-}" ]]; then
    _SAFE_DIR="${ZMM_DATA_DIR:-${DATA_DIR:-/opt/.zigbee-matter-manager}}/scripts"
    _SRC_DIR="$(dirname "${BASH_SOURCE[0]}")"
    _NEEDS_UPDATE=0

    if [[ -d "$_SAFE_DIR" && -d "$_SRC_DIR/scripts" ]]; then
        for _script in upgrade.sh run_container.sh install_watcher.sh; do
            if ! cmp -s "$_SRC_DIR/scripts/$_script" "$_SAFE_DIR/$_script" 2>/dev/null; then
                _NEEDS_UPDATE=1
                break
            fi
        done
        if [[ -f "$_SRC_DIR/build.sh" ]] && ! cmp -s "$_SRC_DIR/build.sh" "$_SAFE_DIR/build.sh" 2>/dev/null; then
            _NEEDS_UPDATE=1
        fi

        if [[ "$_NEEDS_UPDATE" -eq 1 ]]; then
            echo -e "\033[0;36m\033[1m[INFO]\033[0m  Scripts diff detected. Running install_watcher.sh to patch host orchestrator..."
            ZMM_DATA_DIR="${ZMM_DATA_DIR:-${DATA_DIR}}" ZMM_APP_DIR="$_SRC_DIR" bash "$_SRC_DIR/scripts/install_watcher.sh" >/dev/null 2>&1 || true
        fi
    fi
fi
# =============================================================================

set -euo pipefail

# ── Build host capability detection ──
detect_build_jobs() {
    local cores
    if command -v nproc >/dev/null 2>&1; then
        cores=$(nproc)
    elif [[ -r /proc/cpuinfo ]]; then
        cores=$(grep -c ^processor /proc/cpuinfo)
    else
        cores=2
    fi
    (( cores > 8 )) && cores=8
    echo "$cores"
}

# ── Colours ──────────────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
CYAN='\033[0;36m'; BOLD='\033[1m'; NC='\033[0m'

info()    { echo -e "${CYAN}${BOLD}[INFO]${NC}  $*"; }
ok()      { echo -e "${GREEN}${BOLD}[ OK ]${NC}  $*"; }
warn()    { echo -e "${YELLOW}${BOLD}[WARN]${NC}  $*"; }
error()   { echo -e "${RED}${BOLD}[ERR ]${NC}  $*" >&2; }
die()     { error "$*"; exit 1; }

# ── Progress reporting ──────────────────────────────────────────────────────
TOTAL_STEPS=11
CURRENT_STEP=0

step_announce() {
    CURRENT_STEP=$((CURRENT_STEP + 1))
    local desc="$1"
    echo
    echo -e "${BOLD}${CYAN}▸ Step ${CURRENT_STEP} of ${TOTAL_STEPS}: ${desc}${NC}"
}

_bar_str() {
    local v="$1" t="$2" w="$3" i filled bar=""
    (( t > 0 )) || t=1
    filled=$(( v * w / t ))
    (( filled > w )) && filled=w
    (( filled < 0 )) && filled=0
    for ((i=0; i<w; i++)); do (( i < filled )) && bar+="█" || bar+="░"; done
    printf '%s' "$bar"
}

_repaint() {
    local l1="$1" l2="$2" drawn=1
    (( _LINES_DRAWN > 1 )) && printf '\033[%dA' $(( _LINES_DRAWN - 1 )) >&2
    printf '\r%s\033[K' "$l1" >&2
    if [[ -n "$l2" ]]; then
        printf '\n%s\033[K' "$l2" >&2
        drawn=2
    fi
    (( _LINES_DRAWN > drawn )) && printf '\n\033[K\033[1A' >&2
    _LINES_DRAWN=$drawn
}

_end_block() {
    (( _LINES_DRAWN > 0 )) && { printf '\n' >&2; _LINES_DRAWN=0; }
}

_render() {
    local mpct=0; (( total > 0 )) && mpct=$(( current * 100 / total ))
    local cached_suffix=""; (( cached > 0 )) && cached_suffix=" ${cached} cached"
    local idle_str=""; (( sub_idle > 2 )) && idle_str=" (${sub_idle}s)"
    local l1 l2=""
    printf -v l1 "  [%s] %3d%% step %d/%d%s" \
        "$(_bar_str "$current" "$total" 22)" "$mpct" "$current" "$total" "$cached_suffix"
    if (( sub_active )); then
        if (( sub_percent >= 0 )); then
            printf -v l2 "   └ [%s] %3d%%%s %s" \
                "$(_bar_str "$sub_percent" 100 18)" "$sub_percent" "$idle_str" "$sub_text"
        else
            printf -v l2 "   └ %s%s %s" "${SPIN[$spin_idx]}" "$idle_str" "$sub_text"
        fi
    fi
    (( ${#l1} > TERM_W )) && l1="${l1:0:TERM_W}"
    (( ${#l2} > TERM_W )) && l2="${l2:0:$(( TERM_W - 1 ))}…"
    _repaint "$l1" "$l2"
}

build_progress_filter() {
    local log_file="$1"
    : > "$log_file"

    if [[ ! -t 2 ]]; then
        tee -a "$log_file"
        return
    fi

    local current=0 total=0 cached=0 last_op=""
    local sub_active=0 sub_percent=-1 sub_text="" sub_idle=0
    local spin_idx=0 _LINES_DRAWN=0 last_line_at=$SECONDS
    local -a SPIN=('|' '/' '-' '\')
    local TERM_W; TERM_W=$(tput cols 2>/dev/null || echo 80)
    (( TERM_W < 40 )) && TERM_W=80

    local line rc
    while true; do
        if IFS= read -r -t 1 line; then
            last_line_at=$SECONDS
            sub_idle=0
            printf '%s\n' "$line" >> "$log_file"
            line="${line##*$'\r'}"

            if [[ "$line" =~ ^STEP\ ([0-9]+)/([0-9]+):\ (.*)$ ]]; then
                current="${BASH_REMATCH[1]}"; total="${BASH_REMATCH[2]}"
                last_op="${BASH_REMATCH[3]}"
                last_op="${last_op#RUN }"; last_op="${last_op#COPY }"
                last_op="${last_op#FROM }"; last_op="${last_op#ENV }"
                sub_active=1; sub_percent=-1; sub_text="$last_op"
                _render
            elif [[ "$line" == *"Using cache"* ]]; then
                cached=$((cached + 1)); _render
            elif [[ "$line" == "Successfully tagged"* || "$line" == COMMIT* ]]; then
                current="$total"; sub_active=0; _render
            elif [[ "$line" =~ ^Error|^ERROR ]]; then
                _end_block; printf '%s\n' "$line" >&2
            # ── Sub-progress WITHIN the current step ──────────────────────────
            elif [[ "$line" =~ ^\[([0-9]+)/([0-9]+)\](.*)$ ]]; then
                local _n="${BASH_REMATCH[1]}" _m="${BASH_REMATCH[2]}"
                (( _m > 0 )) && sub_percent=$(( _n * 100 / _m ))
                sub_text="${BASH_REMATCH[3]# }"
                sub_active=1; spin_idx=$(( (spin_idx + 1) % ${#SPIN[@]} )); _render
            elif [[ "$line" =~ ^\[\ *([0-9]+)%\](.*)$ ]]; then
                sub_percent="${BASH_REMATCH[1]}"; sub_text="${BASH_REMATCH[2]# }"
                sub_active=1; spin_idx=$(( (spin_idx + 1) % ${#SPIN[@]} )); _render
            elif [[ "$line" =~ (Receiving objects|Resolving deltas|Compressing objects|Counting objects|Unpacking objects):\ *([0-9]+)% ]]; then
                sub_percent="${BASH_REMATCH[2]}"; sub_text="${BASH_REMATCH[1]}"
                sub_active=1; spin_idx=$(( (spin_idx + 1) % ${#SPIN[@]} )); _render
            elif [[ "$line" =~ Progress:\ *\[\ *([0-9]+)%\] ]]; then
                sub_percent="${BASH_REMATCH[1]}"; sub_text="installing packages"
                sub_active=1; spin_idx=$(( (spin_idx + 1) % ${#SPIN[@]} )); _render
            elif [[ -n "${line//[[:space:]]/}" ]]; then
                sub_text="$line"
                sub_active=1; spin_idx=$(( (spin_idx + 1) % ${#SPIN[@]} )); _render
            fi
        else
            rc=$?
            (( rc > 128 )) || break     # >128 = read timeout; else EOF → done
            if (( sub_active )); then
                sub_idle=$(( SECONDS - last_line_at ))
                spin_idx=$(( (spin_idx + 1) % ${#SPIN[@]} ))
                _render
            fi
        fi
    done

    _end_block
}

# ── Defaults ─────────────────────────────────────────────────────────────────
REPO_URL="https://github.com/oneofthemany/ZigBee-Matter-Manager.git"
REPO_BRANCH="main"
DATA_DIR="${ZMM_DATA_DIR:-/opt/.zigbee-matter-manager}"
APP_DIR="${ZMM_APP_DIR:-${DATA_DIR}/upgrade_build}"
CLONE_DIR="${ZMM_CLONE_DIR:-${APP_DIR}}"
IMAGE_NAME="zigbee-matter-manager"
CONTAINER_NAME="zigbee-matter-manager"
INTERNAL_PORT=8000
MATTER_INTERNAL_PORT=5580

POD_NAME="${ZMM_POD_NAME:-zmm}"
MANAGER_PORT="${ZMM_MANAGER_PORT:-8001}"
MANAGER_CONTAINER_NAME="${CONTAINER_NAME}-manager"   # sidecar; runs the app image as `python -m manager`

# =============================================================================
# PRE-FLIGHT: require root, then ensure the data directory exists
# =============================================================================
ensure_root() {
    [[ "$(id -u)" -eq 0 ]] && return 0
    local self="${BASH_SOURCE[0]:-$0}"
    if [[ -f "$self" ]] && command -v sudo &>/dev/null; then
        info "Not root — re-running under sudo (rootful podman is required for USB access)..."
        exec sudo -E bash "$self" "$@"
    fi
    error "This installer must run as root (rootful podman is required for USB access)."
    error "Re-run it as root, e.g.:"
    error "  curl -fsSL <installer-url> | sudo bash -s -- ${*}"
    exit 1
}

ensure_data_dir() {
    if [[ -d "$DATA_DIR" ]]; then
        ok "Data directory present: ${BOLD}${DATA_DIR}${NC}"
        return 0
    fi
    info "Creating data directory ${BOLD}${DATA_DIR}${NC} ..."
    mkdir -p "$DATA_DIR" || die "Failed to create ${DATA_DIR}"
    ok "Data directory ready: ${BOLD}${DATA_DIR}${NC}"
}

# =============================================================================
# RUNTIME DETECTION
# =============================================================================
detect_runtime() {
    if [[ -n "${RUNTIME:-}" ]]; then
        command -v "$RUNTIME" &>/dev/null || die "$RUNTIME not found in PATH."
        ok "Container runtime (forced): ${BOLD}$RUNTIME${NC}"
        return
    fi
    if command -v podman &>/dev/null; then
        RUNTIME="podman"
    elif command -v docker &>/dev/null; then
        RUNTIME="docker"
    else
        die "Neither podman nor docker found. Please install one and re-run."
    fi
    ok "Container runtime: ${BOLD}$RUNTIME${NC} ($(${RUNTIME} --version 2>/dev/null | head -1))"
    trap on_interrupt INT TERM
}

on_interrupt() {
    trap - INT TERM
    echo
    warn "Interrupted — stopping build processes..."
    local kids
    kids=$(pgrep -P $$ | tr '\n' ' ')
    if [[ -n "$kids" ]]; then
        kill -TERM $kids 2>/dev/null || true
        sleep 2
        kill -KILL $kids 2>/dev/null || true
    fi
    "$RUNTIME" ps -a --external --format '{{.ID}} {{.Names}}' 2>/dev/null \
        | awk '/working-container|buildah/ {print $1}' \
        | xargs -r "$RUNTIME" rm --force >/dev/null 2>&1 || true
    exit 130
}

# =============================================================================
# PORT HANDLING
# =============================================================================
port_in_use() {
    local port=$1
    if command -v ss &>/dev/null; then
        ss -tlnH "sport = :${port}" 2>/dev/null | grep -q .
    elif command -v netstat &>/dev/null; then
        netstat -tln 2>/dev/null | grep -qE ":${port}\s"
    else
        grep -qE "^\s*[0-9A-Fa-f]+:$(printf '%04X' "${port}")\s" \
            /proc/net/tcp /proc/net/tcp6 2>/dev/null
    fi
}

get_port_process() {
    local port=$1
    local proc=""

    if command -v lsof &>/dev/null; then
        proc=$(sudo lsof -i :"${port}" -sTCP:LISTEN 2>/dev/null | awk 'NR==2 {print $1" (PID: "$2")"}')
    fi

    if [[ -z "$proc" ]] && command -v ss &>/dev/null; then
        proc=$(sudo ss -lptn "sport = :${port}" 2>/dev/null | grep -o 'users:((".*"))' | sed 's/users:(("//; s/",pid=/ (PID: /; s/,.*//' | head -n 1)
    fi

    if [[ -n "$proc" ]]; then
        echo "$proc"
    else
        echo "an unknown process (run script with sudo to see details)"
    fi
}

find_free_port() {
    local port=$1
    while port_in_use "$port"; do
        ((port++))
        if [[ $port -gt 65535 ]]; then
            die "No free ports found."
        fi
    done
    echo "$port"
}

check_host_port() {
    local preferred=$1
    if port_in_use "$preferred"; then
        local blocker
        blocker=$(get_port_process "$preferred")
        warn "Port ${preferred} is currently blocked by: ${BOLD}${blocker}${NC}" >&2
        warn "Scanning for the next available port..." >&2
        local found
        found=$(find_free_port "$((preferred + 1))")
        warn "Using port ${BOLD}${found}${NC} instead." >&2
        echo "$found"
    else
        echo "$preferred"
    fi
}

# =============================================================================
# DEPENDENCY CHECKS
# =============================================================================
check_deps() {
    local missing=()
    for cmd in git curl; do
        command -v "$cmd" &>/dev/null || missing+=("$cmd")
    done
    if [[ ${#missing[@]} -gt 0 ]]; then
        die "Missing required tools: ${missing[*]}"
    fi
}

# =============================================================================
# CLONE / UPDATE REPO
# =============================================================================
fetch_repo() {
    if [[ -d "$CLONE_DIR/.git" ]]; then
        local current_ref
        current_ref=$(git -C "$CLONE_DIR" describe --tags --always --dirty 2>/dev/null || echo "unknown")
        ok "Repository already present at ${CLONE_DIR} (ref: ${current_ref}) — skipping fetch."
    elif [[ -d "$CLONE_DIR" ]] && [[ -n "$(ls -A "$CLONE_DIR" 2>/dev/null || true)" ]]; then
        warn "${CLONE_DIR} exists but is not a git checkout — proceeding with whatever is there."
    else
        info "Cloning ${REPO_URL} → ${CLONE_DIR} ..."
        mkdir -p "$(dirname "$CLONE_DIR")"
        git clone --branch "$REPO_BRANCH" "$REPO_URL" "$CLONE_DIR"
        ok "Repository cloned."
    fi
}

# =============================================================================
# USB COORDINATOR DETECTION
# =============================================================================
detect_usb_coordinator() {
    USB_DEVICE=""

    local -a found_devices=()
    local -a found_labels=()

    if [[ -d /dev/serial/by-id ]]; then
        for dev in /dev/serial/by-id/*; do
            [[ -e "$dev" ]] || continue
            local real_dev
            real_dev=$(readlink -f "$dev")
            local label
            label=$(basename "$dev")
            if echo "$label" | grep -qiE 'cp210|ezsp|zigbee|silabs|ember|ch340|ch341|cc253|cc265|conbee|raspbee|sonoff|tube|slzb|zzh|nabu|zbt|skyconnect'; then
                found_devices+=("$real_dev")
                found_labels+=("$label → $real_dev")
            fi
        done
    fi

    if [[ ${#found_devices[@]} -eq 0 ]]; then
        for dev in /dev/ttyACM0 /dev/ttyACM1 /dev/ttyUSB0 /dev/ttyUSB1; do
            if [[ -c "$dev" ]]; then
                found_devices+=("$dev")
                found_labels+=("$dev")
            fi
        done
    fi

    local count=${#found_devices[@]}

    if [[ $count -eq 0 ]]; then
        warn "No Zigbee USB coordinator detected."
        _prompt_manual_usb
        return
    fi

    if [[ $count -eq 1 ]]; then
        USB_DEVICE="${found_devices[0]}"
        ok "Zigbee coordinator detected: ${BOLD}${found_labels[0]}${NC}"
        return
    fi

    echo
    warn "Multiple potential Zigbee coordinators found:"
    echo
    for i in "${!found_devices[@]}"; do
        echo -e "  ${BOLD}$((i+1))${NC}) ${found_labels[$i]}"
    done
    echo -e "  ${BOLD}$((count+1))${NC}) Enter device path manually"
    echo -e "  ${BOLD}$((count+2))${NC}) Skip (no USB device)"
    echo

    local choice
    while true; do
        read -rp "  Select coordinator [1-$((count+2))]: " choice
        if [[ "$choice" =~ ^[0-9]+$ ]]; then
            if [[ $choice -ge 1 && $choice -le $count ]]; then
                USB_DEVICE="${found_devices[$((choice-1))]}"
                ok "Selected: ${found_labels[$((choice-1))]}"
                break
            elif [[ $choice -eq $((count+1)) ]]; then
                _prompt_manual_usb
                break
            elif [[ $choice -eq $((count+2)) ]]; then
                warn "No USB device selected."
                break
            fi
        fi
        warn "Invalid selection, try again."
    done
}

_prompt_manual_usb() {
    echo
    warn "Available serial devices:"
    local has_devs=false
    for dev in /dev/ttyUSB* /dev/ttyACM*; do
        if [[ -c "$dev" ]]; then
            echo "    $dev"
            has_devs=true
        fi
    done
    $has_devs || echo "    (none found)"
    echo
    read -rp "  Enter device path (blank to skip): " manual_dev
    if [[ -n "$manual_dev" ]]; then
        [[ -c "$manual_dev" ]] || die "Device ${manual_dev} does not exist."
        USB_DEVICE="$manual_dev"
        ok "Using: ${USB_DEVICE}"
    else
        warn "No USB device selected."
    fi
}

# =============================================================================
# CONTAINERFILE
# =============================================================================
write_containerfile() {
    : "${WITH_APPENDER:=false}"
    : "${WITH_EQ:=$WITH_APPENDER}"
    # An updater older than the crate sets nothing for it.
    : "${WITH_HUESYNC:=$WITH_APPENDER}"

    cat > "$CLONE_DIR/Containerfile" << 'DOCKERFILE_TOP'
# ─────────────────────────────────────────────────────────────────────────────
# Thread / MultiPAN toolchain. Nothing here uses Python, so it is built in its
# own stages on plain Debian bookworm (the same release as the app image) and
# copied in. A change to the Python base image or the lock then reuses the
# cached OTBR build instead of recompiling it.
#
# Every external source is pinned, so a rebuild — cache miss or fresh host —
# produces the same binaries. Bump deliberately:
#   SISDK_TAG    SiLabs simplicity_sdk release: cpcd / zigbeed / libcpc debs and
#                the MultiPAN platform-abstraction files OTBR is built against
#   OTBR_COMMIT  openthread/ot-br-posix commit (submodules follow the commit)
#   CPCD_TAG     SiLabs cpc-daemon source tag OTBR links its CPC bus against
# ─────────────────────────────────────────────────────────────────────────────
# Base images are pinned by digest: the layer cache keys on the base image ID,
# so a floating tag re-pulled after its local copy is lost brings a newer image
# and every stage rebuilds, OTBR included. A pinned re-pull is the same image.
# Bump deliberately, like the source pins below (docs/upgrades.md).
# The app image and the Rust wheel stages must share one Python: the wheels are
# compiled against its ABI.
ARG PYTHON_IMAGE=docker.io/library/python:3.12-slim-bookworm@sha256:34386ef0cb081344d7ec1c103ba398e6e9f64e9ab3a1509accc92a4e24a07258
ARG STAGE_IMAGE=docker.io/library/debian:bookworm-slim@sha256:7c7b2c966bc9ee8cedfeef67e0e279108992c77681fa595db4a9d65c06ccc587
ARG SISDK_TAG=v2025.6.3
ARG OTBR_COMMIT=5b5dffa775466e65c74913e36e561c70dbd405f6
ARG CPCD_TAG=v4.7.1

# ── Stage: SiLabs packages ──
FROM ${STAGE_IMAGE} AS silabs
ARG SISDK_TAG
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl unzip \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL "https://github.com/SiliconLabs/simplicity_sdk/releases/download/${SISDK_TAG}/debian-bookworm.zip" \
        -o /tmp/debian-bookworm.zip \
    && unzip -q /tmp/debian-bookworm.zip -d /tmp/silabs \
    && ARCH=$(dpkg --print-architecture) \
    && mkdir -p /debs \
    && cp /tmp/silabs/debian-bookworm/deb/libcpc3_*_${ARCH}.deb \
          /tmp/silabs/debian-bookworm/deb/libcpc-dev_*_${ARCH}.deb \
          /tmp/silabs/debian-bookworm/deb/cpcd_*_${ARCH}.deb \
          /tmp/silabs/debian-bookworm/deb/zigbeed_*_${ARCH}.deb /debs/ \
    && rm -rf /tmp/silabs /tmp/debian-bookworm.zip

# ── Stage: OpenThread Border Router with SiLabs CPC MultiPAN support ──
FROM ${STAGE_IMAGE} AS otbr
ARG SISDK_TAG
ARG OTBR_COMMIT
ARG CPCD_TAG

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential lsb-release sudo git ca-certificates cmake ninja-build g++ \
        libffi-dev libmbedtls-dev libssl-dev libdbus-1-dev libavahi-client-dev \
        libreadline-dev libboost-dev libboost-filesystem-dev libboost-system-dev \
        libnetfilter-queue-dev libsystemd-dev ipset iptables dbus avahi-daemon \
        curl wget unzip jq libglib2.0-0 libnl-3-200 libnl-route-3-200 \
        procps iproute2 net-tools pkg-config python3 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=silabs /debs/ /tmp/silabs-debs/
RUN apt-get update \
    && apt-get install -y --no-install-recommends /tmp/silabs-debs/*.deb \
    && rm -rf /tmp/silabs-debs /var/lib/apt/lists/*

RUN git clone --depth 1 --filter=blob:none --sparse --branch "${SISDK_TAG}" \
        https://github.com/SiliconLabs/simplicity_sdk.git /src/silabs_sdk \
    && cd /src/silabs_sdk \
    && git sparse-checkout set protocol/openthread/platform-abstraction/posix \
    && git clone --depth 1 --branch "${CPCD_TAG}" https://github.com/SiliconLabs/cpc-daemon.git /src/cpc-daemon \
    && sed -i 's/VERSION 4\.7\.1\b/VERSION 4.7.1.0/g' /src/cpc-daemon/CMakeLists.txt \
    && git init -q /src/otbr \
    && cd /src/otbr \
    && git remote add origin https://github.com/openthread/ot-br-posix \
    && git fetch -q --depth 1 origin "${OTBR_COMMIT}" \
    && git checkout -q FETCH_HEAD \
    && git submodule update --init --recursive --depth 1 \
    && cp /src/silabs_sdk/protocol/openthread/platform-abstraction/posix/openthread-core-silabs-posix-config.h \
          /src/otbr/third_party/openthread/repo/src/posix/platform/

# The container cannot write /proc/sys; OTBR's scripts sysctl through sudo, so
# those calls are swallowed and everything else passes through.
RUN printf '%s\n' '#!/bin/sh' \
        'if echo "$*" | grep -Eq "/proc/sys|sysctl"; then exit 0; fi' \
        'exec /usr/bin/sudo "$@"' > /usr/local/bin/sudo \
    && chmod +x /usr/local/bin/sudo

# bootstrap apt-installs OTBR's build and runtime dependencies; the package
# snapshots either side record which ones, so the app image installs exactly
# that set rather than a hand-kept copy of bootstrap's list.
RUN dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' | awk '$1=="ii"{print $2}' | LC_ALL=C sort > /tmp/pkgs-before \
    && cd /src/otbr && ./script/bootstrap \
    && rm -rf /var/lib/apt/lists/*

# setup builds and installs otbr-agent and writes its system config (/etc,
# /usr). Everything it creates or changes after this marker is captured below.
RUN touch /tmp/.otbr-marker && sleep 1 \
    && cd /src/otbr \
    && INFRA_IF_NAME=eth0 \
       OTBR_OPTIONS=" \
        -DOT_THREAD_VERSION=1.4 \
        -DOT_MULTIPAN_RCP=ON \
        -DCPCD_SOURCE_DIR=/src/cpc-daemon \
        -DOT_POSIX_RCP_VENDOR_BUS=ON \
        -DOT_POSIX_CONFIG_RCP_VENDOR_DEPS_PACKAGE=/src/silabs_sdk/protocol/openthread/platform-abstraction/posix/posix_vendor_rcp.cmake \
        -DOT_POSIX_CONFIG_RCP_VENDOR_INTERFACE=/src/silabs_sdk/protocol/openthread/platform-abstraction/posix/cpc_interface.cpp \
        -DOT_PLATFORM_CONFIG=openthread-core-silabs-posix-config.h" \
       ./script/setup \
    && (systemctl disable otbr-agent 2>/dev/null || true) \
    && rm -rf /var/lib/apt/lists/*

# Package the result: the packages bootstrap/setup added, and every file setup
# created or changed — except files belonging to those packages (the app image
# installs them properly through apt), scratch/package-manager state, and the
# network files the container runtime writes into every build container.
RUN set -e; mkdir -p /otbr-out/root \
    && dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' | awk '$1=="ii"{print $2}' | LC_ALL=C sort > /tmp/pkgs-after \
    && LC_ALL=C comm -13 /tmp/pkgs-before /tmp/pkgs-after > /otbr-out/packages.txt \
    && { [ -s /otbr-out/packages.txt ] && xargs -a /otbr-out/packages.txt dpkg-query -L 2>/dev/null || true; } \
        | LC_ALL=C sort -u > /tmp/owned \
    && find / -xdev \
        \( -path /proc -o -path /sys -o -path /dev -o -path /run -o -path /tmp -o -path /root \
           -o -path /src -o -path /otbr-out -o -path /var/lib/dpkg -o -path /var/lib/apt \
           -o -path /var/cache -o -path /var/log -o -path /usr/local/bin/sudo \
           -o -path /etc/hostname -o -path /etc/hosts -o -path /etc/resolv.conf \) -prune \
        -o \( -type f -o -type l -o \( -type d -empty \) \) -cnewer /tmp/.otbr-marker -print \
        | LC_ALL=C sort | LC_ALL=C comm -23 - /tmp/owned > /tmp/otbr-files \
    && tar -cf - --no-recursion -T /tmp/otbr-files | tar -xf - -C /otbr-out/root \
    && test -x /otbr-out/root/usr/sbin/otbr-agent \
    && echo "OTBR stage: $(wc -l < /tmp/otbr-files) files, $(wc -l < /otbr-out/packages.txt) packages"
DOCKERFILE_TOP

    # Rust wheels — each crate independently optional. Built in their own
    # stages so the toolchain never ships in the app image, a lock change does
    # not recompile them, and editing one crate does not rebuild the other.
    if [[ "$WITH_APPENDER" == true || "$WITH_EQ" == true || "$WITH_HUESYNC" == true ]]; then
        info "Including Rust toolchain stage (appender=${WITH_APPENDER}, eq=${WITH_EQ}, huesync=${WITH_HUESYNC})"
        cat >> "$CLONE_DIR/Containerfile" << 'DOCKERFILE_RUST_TOOLCHAIN'

# ── Stage: Rust toolchain (same Python as the app: wheels target its ABI) ──
FROM ${PYTHON_IMAGE} AS rust-toolchain
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_ROOT_USER_ACTION=ignore
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential pkg-config libssl-dev curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \
        | sh -s -- -y --default-toolchain stable --profile minimal \
    && pip install --no-cache-dir "maturin>=1.5,<2.0"
ENV PATH="/root/.cargo/bin:${PATH}"
DOCKERFILE_RUST_TOOLCHAIN
    fi

    if [[ "$WITH_APPENDER" == true ]]; then
        info "Including zmm_telemetry Rust appender in image build"
        cat >> "$CLONE_DIR/Containerfile" << 'DOCKERFILE_APPENDER_STAGE'

# ── Stage: zmm_telemetry wheel (fast DuckDB appender) ──
FROM rust-toolchain AS wheel-telemetry
COPY zmm_telemetry/ /src/zmm_telemetry/
RUN --mount=type=cache,target=/root/.cargo/registry \
    --mount=type=cache,target=/var/cache/cargo-target-telemetry \
    export CARGO_TARGET_DIR=/var/cache/cargo-target-telemetry \
 && cd /src/zmm_telemetry \
 && maturin build --release --out /wheels
DOCKERFILE_APPENDER_STAGE
    fi

    if [[ "$WITH_EQ" == true ]]; then
        info "Including zmm_eq Cast EQ DSP in image build"
        cat >> "$CLONE_DIR/Containerfile" << 'DOCKERFILE_EQ_STAGE'

# ── Stage: zmm_eq wheel (Cast EQ biquad DSP) ──
FROM rust-toolchain AS wheel-eq
COPY zmm_eq/ /src/zmm_eq/
RUN --mount=type=cache,target=/root/.cargo/registry \
    --mount=type=cache,target=/var/cache/cargo-target-eq \
    export CARGO_TARGET_DIR=/var/cache/cargo-target-eq \
 && cd /src/zmm_eq \
 && maturin build --release --out /wheels
DOCKERFILE_EQ_STAGE
    fi

    if [[ "$WITH_HUESYNC" == true ]]; then
        info "Including zmm_huesync Hue Sync controller in image build"
        cat >> "$CLONE_DIR/Containerfile" << 'DOCKERFILE_HUESYNC_STAGE'

# ── Stage: zmm_huesync wheel (Hue Sync controller) ──
# Uses the image's own OpenSSL, so the wheel is for this image alone (--compatibility linux).
FROM rust-toolchain AS wheel-huesync
COPY zmm_huesync/ /src/zmm_huesync/
RUN --mount=type=cache,target=/root/.cargo/registry \
    --mount=type=cache,target=/var/cache/cargo-target-huesync \
    export CARGO_TARGET_DIR=/var/cache/cargo-target-huesync \
 && cd /src/zmm_huesync \
 && maturin build --release --locked --compatibility linux --out /wheels
DOCKERFILE_HUESYNC_STAGE
    fi

    # Everything but the app, tagged and reused whole. Rarest change first
    # (docs/upgrades.md, "Build stages and their cache").
    cat >> "$CLONE_DIR/Containerfile" << 'DOCKERFILE_RUNTIME_BASE'

# ── Stage: runtime base ──
FROM ${PYTHON_IMAGE} AS runtime-base

ENV PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_ROOT_USER_ACTION=ignore

# OTBR's runtime .so, not its headers. Compiler and git stay for live-container
# pip installs and live-edit detection (docs/upgrades.md).
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential pkg-config libffi-dev libssl-dev git \
        lsb-release sudo ca-certificates \
        libmbedtls14 libmbedcrypto7 libmbedx509-1 \
        libdbus-1-3 libavahi-client3 libreadline8 \
        libboost-filesystem1.74.0 libboost-system1.74.0 \
        libnetfilter-queue1 libsystemd0 \
        ipset iptables dbus avahi-daemon logrotate \
        curl wget unzip jq libglib2.0-0 libnl-3-200 libnl-route-3-200 \
        socat ffmpeg procps strace iproute2 net-tools bluez \
        usbutils openssl libportaudio2 alsa-utils \
    && rm -rf /var/lib/apt/lists/*

# SiLabs debs plus the packages OTBR's bootstrap added, then OTBR's files over
# the top (its config edits to package-owned files such as rt_tables win).
COPY --from=silabs /debs/ /tmp/silabs-debs/
COPY --from=otbr /otbr-out/packages.txt /tmp/otbr-packages.txt
RUN apt-get update \
    && xargs -a /tmp/otbr-packages.txt apt-get install -y --no-install-recommends /tmp/silabs-debs/*.deb \
    && rm -rf /tmp/silabs-debs /tmp/otbr-packages.txt /var/lib/apt/lists/*
COPY --from=otbr /otbr-out/root/ /

# Fail the build here, not at runtime, if a copied binary lacks a shared library.
RUN set -e; for bin in otbr-agent ot-ctl cpcd zigbeed; do \
        path=$(command -v "$bin") || { echo "missing: $bin" >&2; exit 1; }; \
        if ldd "$path" | grep -q "not found"; then ldd "$path" >&2; exit 1; fi; \
    done; echo "Thread toolchain OK"

RUN ARCH=$(dpkg --print-architecture) \
    && curl -fsSL "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${ARCH}" \
         -o /usr/local/bin/cloudflared \
    && chmod +x /usr/local/bin/cloudflared \
    && /usr/local/bin/cloudflared --version

WORKDIR /app

COPY requirements.lock ./
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r requirements.lock

COPY requirements.txt ./
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -c requirements.lock -r requirements.txt
DOCKERFILE_RUNTIME_BASE

    # LAYER ORDER INVARIANT — nothing CONDITIONAL in runtime-base: toggling a
    # Rust crate must not invalidate the dependency install.
    cat >> "$CLONE_DIR/Containerfile" << 'DOCKERFILE_APP'

# ── App image ──
FROM runtime-base
DOCKERFILE_APP

    # Part 5 — prebuilt Rust wheels (each independently optional). Below the
    # lock install, so toggling a crate never invalidates the pip layer.
    if [[ "$WITH_APPENDER" == true ]]; then
        cat >> "$CLONE_DIR/Containerfile" << 'DOCKERFILE_APPENDER'

# ── zmm_telemetry (fast DuckDB appender), built in the wheel-telemetry stage ──
COPY --from=wheel-telemetry /wheels/ /tmp/wheels/
RUN pip install --no-cache-dir /tmp/wheels/zmm_telemetry-*.whl && rm -rf /tmp/wheels
DOCKERFILE_APPENDER
    fi

    if [[ "$WITH_EQ" == true ]]; then
        cat >> "$CLONE_DIR/Containerfile" << 'DOCKERFILE_EQ'

# ── zmm_eq (Cast EQ biquad DSP), built in the wheel-eq stage ──
COPY --from=wheel-eq /wheels/ /tmp/wheels/
RUN pip install --no-cache-dir /tmp/wheels/zmm_eq-*.whl && rm -rf /tmp/wheels
DOCKERFILE_EQ
    fi

    if [[ "$WITH_HUESYNC" == true ]]; then
        cat >> "$CLONE_DIR/Containerfile" << 'DOCKERFILE_HUESYNC'

# ── zmm_huesync (Hue Sync controller), built in the wheel-huesync stage ──
COPY --from=wheel-huesync /wheels/ /tmp/wheels/
RUN pip install --no-cache-dir /tmp/wheels/zmm_huesync-*.whl && rm -rf /tmp/wheels
DOCKERFILE_HUESYNC
    fi

    if [[ "$WITH_APPENDER" != true ]]; then
        info "Skipping zmm_telemetry Rust appender — Python executemany fallback will be used"
        cat >> "$CLONE_DIR/Containerfile" << 'DOCKERFILE_NOAPPENDER'

ENV ZMM_TELEMETRY_BACKEND=python
DOCKERFILE_NOAPPENDER
    fi

    # Part 6 — application source and final image config (always present)
    cat >> "$CLONE_DIR/Containerfile" << 'DOCKERFILE_BOTTOM'
COPY . .

COPY VERSION /app/VERSION

RUN cd /app \
 && find . -type f \
        -not -path './data/*' \
        -not -path './logs/*' \
        -not -path './config/*' \
        -not -path './.git/*' \
        -not -name '*.pyc' \
        -not -name '*.pyo' \
        -not -name '.release_manifest' \
        -print0 \
  | sort -z \
  | xargs -0 -r sha256sum \
  | sed 's|^\(\S*\)  \./|\1  |' \
  > /app/.release_manifest \
 && echo "release manifest: $(wc -l < /app/.release_manifest) files, $(du -h /app/.release_manifest | cut -f1)"

RUN mkdir -p /data /app/data/matter /app/data/backups /app/data/certs /app/logs /app/config /var/lib/thread \
        /usr/local/lib/python3.12/site-packages/credentials/development/paa-root-certs

ENV ZMM_BACKUP_DIR=/app/data/backups
ENV ZMM_APP_DIR=/app

EXPOSE 8000 5580

HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD curl -fsk https://localhost:${ZMM_PORT:-8000}/api/system/health || \
        curl -fs  http://localhost:${ZMM_PORT:-8000}/api/system/health  || exit 1

CMD ["python", "launcher.py"]
DOCKERFILE_BOTTOM
    ok "Containerfile written (appender=${WITH_APPENDER}, eq=${WITH_EQ}, huesync=${WITH_HUESYNC})."

    cat > "$CLONE_DIR/.dockerignore" << 'DOCKERIGNORE'
.git
.github
.gitignore
.gitattributes

docs/images
screenshots

.idea
.vscode
*.code-workspace

**/__pycache__
**/*.py[cod]
*.egg-info
.pytest_cache
.ruff_cache
.mypy_cache

zmm_telemetry/target
zmm_eq/target
zmm_huesync/target

*.log
*.tmp
*.swp
.DS_Store
scratchpad
DOCKERIGNORE
    ok ".dockerignore written (excludes .git, screenshots, caches; keeps docs/*.md)"
}

# =============================================================================
# BUILD IMAGE
# =============================================================================
# The pinned base images, read back from the Containerfile's ARG defaults so
# the pins live in one place (the upgrade watcher builds from that file alone).
containerfile_arg() {
    sed -nE "s/^ARG $1=(.+)$/\1/p" "$CLONE_DIR/Containerfile" | head -n1
}

image_present() {
    "$RUNTIME" image inspect "$1" >/dev/null 2>&1
}

base_image_present() {
    BASE_IMAGE=$(containerfile_arg PYTHON_IMAGE)
    STAGE_BASE_IMAGE=$(containerfile_arg STAGE_IMAGE)
    [[ -n "$BASE_IMAGE" && -n "$STAGE_BASE_IMAGE" ]] \
        && image_present "$BASE_IMAGE" && image_present "$STAGE_BASE_IMAGE"
}

# Build-stage images (Thread toolchain, Rust wheels) finish untagged, which the upgrade GC's
# dangling-image sweep would delete — and with them the cached OTBR compile.
# Tagging them (an instant cache hit) keeps them. When a pin changes, the
# superseded stage image loses its tag, goes dangling and is collected.
tag_stage_caches() {
    local containerfile="$1" stage
    # Every named stage, read from the file: a hardcoded list silently skips
    # any stage added later, which the dangling sweep then deletes.
    for stage in $(sed -nE 's/^FROM .* AS ([A-Za-z0-9_.-]+)$/\1/p' "$containerfile"); do
        "$RUNTIME" build --format docker --target "$stage" \
            --tag "${IMAGE_NAME}-stage-${stage}:cache" \
            --file "$containerfile" "$(dirname "$containerfile")" >/dev/null 2>&1 \
            || warn "Could not tag the ${stage} stage cache (next build may recompile it)"
    done
}

build_image() {
    local log_file="${ZMM_BUILD_LOG:-/tmp/zmm-build-$$.log}"
    local rc=0

    local -a pull_args=()
    if base_image_present; then
        ok "Base images ${BOLD}${BASE_IMAGE}${NC} and ${STAGE_BASE_IMAGE} already in local storage — reusing them (no pull)"
        [[ "$RUNTIME" == "podman" ]] && pull_args=(--pull=never)
    else
        info "Base image ${BASE_IMAGE} or ${STAGE_BASE_IMAGE} not in local storage — pulling what is missing once"
        [[ "$RUNTIME" == "podman" ]] && pull_args=(--pull=missing)
    fi

    info "Building image ${BOLD}${IMAGE_NAME}${NC} with ${BUILD_JOBS} parallel jobs ..."
    info "(progress shown below; full build output saved to ${log_file})"

    "$RUNTIME" build \
        "${pull_args[@]}" \
        --format docker \
        --build-arg BUILD_JOBS="${BUILD_JOBS}" \
        --tag "${IMAGE_NAME}:latest" \
        --file "$CLONE_DIR/Containerfile" \
        "$CLONE_DIR" 2>&1 | build_progress_filter "$log_file" || rc=$?

    if (( rc != 0 )); then
        echo
        error "Image build FAILED (exit $rc)."
        error "Last 30 lines of build output:"
        tail -n 30 "$log_file" | sed 's/^/    /' >&2
        error "Full log: $log_file"
        exit "$rc"
    fi

    ok "Image built: ${IMAGE_NAME}:latest"
    tag_stage_caches "$CLONE_DIR/Containerfile"
    info "Full build log: $log_file"
}

# =============================================================================
# PREPARE DATA DIRECTORIES
# =============================================================================
prepare_data_dirs() {
    local dirs=(
        "$DATA_DIR/config"
        "$DATA_DIR/data"
        "$DATA_DIR/data/certs"
        "$DATA_DIR/data/matter"
        "$DATA_DIR/logs"
    )
    for d in "${dirs[@]}"; do
        mkdir -p "$d"
    done

    if [[ ! -f "$DATA_DIR/config/config.yaml" ]] && [[ -f "$CLONE_DIR/config/config.yaml" ]]; then
        cp "$CLONE_DIR/config/config.yaml" "$DATA_DIR/config/config.yaml"
        ok "Default config.yaml seeded."
    fi

    if [[ -n "${USB_DEVICE:-}" && -f "$DATA_DIR/config/config.yaml" ]]; then
        sed -i "s|port:.*\/dev\/tty[A-Za-z]*[0-9]*|port: ${USB_DEVICE}|g" \
            "$DATA_DIR/config/config.yaml"
        ok "config.yaml updated with device: ${USB_DEVICE}"
    fi

    generate_ssl_cert

    ok "Data directories ready at ${DATA_DIR}"
}

generate_ssl_cert() {
    local cert="$DATA_DIR/data/certs/cert.pem"
    local key="$DATA_DIR/data/certs/key.pem"

    if [[ -f "$cert" && -f "$key" ]]; then
        ok "SSL cert already present at ${DATA_DIR}/data/certs — preserving it"
        return 0
    fi

    if ! command -v openssl >/dev/null 2>&1; then
        warn "openssl not found on the host — the app will self-generate a cert on first boot"
        return 0
    fi

    local host_name lan_ip san
    host_name="$(hostname 2>/dev/null || true)"
    host_name="${host_name:-zigbee-manager}"
    lan_ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
    san="subjectAltName=DNS:localhost,DNS:${host_name},IP:127.0.0.1"
    [[ -n "$lan_ip" ]] && san+=",IP:${lan_ip}"

    info "Generating self-signed SSL cert (CN=${host_name}, SAN: localhost, ${host_name}${lan_ip:+, ${lan_ip}}) ..."
    if openssl req -x509 -newkey rsa:2048 \
            -keyout "$key" -out "$cert" \
            -days 3650 -nodes \
            -subj "/CN=${host_name}" \
            -addext "$san" >/dev/null 2>&1; then
        chmod 600 "$key"
        ok "Self-signed cert written to ${DATA_DIR}/data/certs (valid 10 years)"
    else
        rm -f "$cert" "$key"
        warn "openssl cert generation failed — the app will self-generate a cert on first boot"
    fi
}

# =============================================================================
# HOST DBUS POLICY FOR OTBR
# =============================================================================
prepare_otbr_dbus_policy() {
    local policy_file="/etc/dbus-1/system.d/otbr-agent.conf"

    if [[ -f "$policy_file" ]] && grep -q "context=\"default\"" "$policy_file" 2>/dev/null; then
        ok "OTBR D-Bus policy already configured"
        return
    fi

    info "Installing D-Bus policy for Thread border router..."
    sudo tee "$policy_file" > /dev/null << 'DBUS_POLICY'
<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-BUS Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <policy context="default">
    <allow own_prefix="io.openthread.BorderRouter"/>
    <allow send_destination="io.openthread.BorderRouter.wpan0"/>
    <allow send_interface="io.openthread.BorderRouter"/>
    <allow send_interface="org.freedesktop.DBus.Properties"/>
    <allow send_interface="org.freedesktop.DBus.Introspectable"/>
  </policy>
</busconfig>
DBUS_POLICY
    sudo systemctl reload dbus 2>/dev/null || true
    ok "OTBR D-Bus policy installed"
}

# =============================================================================
# RUN CONTAINER
# =============================================================================
ensure_pod() {
    "$RUNTIME" pod exists "$POD_NAME" 2>/dev/null && return 0
    info "Creating pod '${POD_NAME}' on the host network (mDNS/Cast/Thread/Matter)..."
    "$RUNTIME" pod create --name "$POD_NAME" --network=host
}

run_container() {
    local host_port=$1
    local host_matter_port=$2
    local image_tag="${3:-${IMAGE_NAME}:latest}"

    if "$RUNTIME" inspect "$CONTAINER_NAME" &>/dev/null 2>&1; then
        warn "Removing existing '${CONTAINER_NAME}' container..."
        "$RUNTIME" rm -f "$CONTAINER_NAME"
    fi

    local run_args=(
        --detach
        --name "$CONTAINER_NAME"
        --security-opt label=disable
        --cap-add=NET_ADMIN
        --cap-add=NET_RAW
        --cap-add=SYS_ADMIN
        --device /dev/net/tun:/dev/net/tun
        --volume /dev/shm:/dev/shm
        --volume /run/dbus:/run/dbus
        --volume "${DATA_DIR}/config:/app/config"
        --volume "${DATA_DIR}/data:/app/data"
        --volume "${DATA_DIR}/data/certs:/app/data/certs"
        --volume "${DATA_DIR}/logs:/app/logs"
    )

    # ── Host timezone passthrough ──
    if [[ -e /etc/localtime ]]; then
        run_args+=(--volume /etc/localtime:/etc/localtime:ro)
        ok "Timezone: mounted host /etc/localtime into container"
    fi

    # ── Networking: host-net pod (podman) vs standalone slirp4netns (docker) ──
    if [[ "$RUNTIME" == "podman" ]]; then
        ensure_pod
        run_args+=(--pod "$POD_NAME")
        sysctl -w net.ipv6.conf.all.disable_ipv6=0 >/dev/null 2>&1 || true
        sysctl -w net.ipv6.conf.all.forwarding=1   >/dev/null 2>&1 || true
        sysctl -w net.ipv4.conf.all.forwarding=1   >/dev/null 2>&1 || true
        sudo tee /etc/sysctl.d/99-zmm-thread.conf >/dev/null 2>&1 <<'SYSCTL' || true
net.ipv6.conf.all.disable_ipv6 = 0
net.ipv6.conf.all.forwarding = 1
net.ipv4.conf.all.forwarding = 1
SYSCTL
        ok "Networking: pod '${POD_NAME}' on host net (forwarding sysctls applied to host)"
    else
        run_args+=(
            --network=slirp4netns
            --publish "${host_port}:${INTERNAL_PORT}"
            --publish "${host_matter_port}:${MATTER_INTERNAL_PORT}"
            --sysctl net.ipv6.conf.all.disable_ipv6=0
            --sysctl net.ipv6.conf.all.forwarding=1
            --sysctl net.ipv4.conf.all.forwarding=1
        )
        ok "Networking: host (ZMM: ${host_port}, Matter: ${host_matter_port})"
    fi

    # ── Bluetooth for Matter commissioning ──
    if [[ -e /dev/hci0 ]]; then
        run_args+=(--device /dev/hci0:/dev/hci0)
        ok "Bluetooth adapter available for Matter commissioning"
    fi

    # ── Serial coordinator passthrough (direct — root container has full access) ──
    local -a serial_devs=()
    local _d _seen
    _add_serial_dev() {
        local d; d=$(readlink -f "$1" 2>/dev/null) || return 0
        [[ -c "$d" ]] || return 0                 # real character device only
        for _seen in "${serial_devs[@]}"; do
            [[ "$_seen" == "$d" ]] && return 0     # dedup
        done
        serial_devs+=("$d")
    }
    [[ -n "${USB_DEVICE:-}" ]] && _add_serial_dev "$USB_DEVICE"
    for _d in /dev/ttyACM* /dev/ttyUSB*; do
        [[ -e "$_d" ]] && _add_serial_dev "$_d"
    done

    if (( ${#serial_devs[@]} > 0 )); then
        for _d in "${serial_devs[@]}"; do
            run_args+=(--device "${_d}:${_d}")
        done
        ok "Serial coordinator passthrough: ${serial_devs[*]}"
    else
        warn "No serial coordinator (/dev/ttyACM*, /dev/ttyUSB*) present at container start."
        warn "Plug the coordinator in, then recreate the container (re-run this installer,"
        warn "or '${RUNTIME} rm -f ${CONTAINER_NAME}' and re-run) so it gets passed through."
    fi

    if [[ -n "${USB_DEVICE:-}" && -e "$USB_DEVICE" ]]; then
        local real_dev; real_dev=$(readlink -f "$USB_DEVICE" 2>/dev/null || echo "$USB_DEVICE")
        [[ "$USB_DEVICE" != "$real_dev" ]] && run_args+=(--device "${USB_DEVICE}:${USB_DEVICE}")
    fi

    if [[ -d /dev/serial ]]; then
        run_args+=(--volume /dev/serial:/dev/serial:ro)
        ok "Mounted /dev/serial (stable by-id coordinator names)"
    fi

    # ── Speakers plugged in after start (docs/esp-serial.md) ──
    # The /dev bind shows nodes created later; the rule lets only ttyACM (major 166) open.
    run_args+=(--device-cgroup-rule 'c 166:* rmw' --volume /dev:/dev)
    ok "Hot-plug: ttyACM ports plugged in later reach the container"

    # ── USB bus access for USBDEVFS_RESET (MultiPAN CPC state cleanup) ──
    if [[ -d /dev/bus/usb ]]; then
        run_args+=(-v /dev/bus/usb:/dev/bus/usb)
        ok "Mounted /dev/bus/usb for USB device reset support"
    fi

    # ── ALSA audio devices for the speaker-sync chirp calibration ──
    if [[ -d /dev/snd ]]; then
        run_args+=(--device /dev/snd)
        ok "Mounted /dev/snd (mic capture + playback for speaker-sync chirp)"
    else
        info "No /dev/snd on host — speaker-sync chirp mic capture will be unavailable"
    fi

    # ── Container-runtime socket passthrough (for local AI / Ollama) ──
    local _rt_sock=""
    if [[ "$RUNTIME" == "podman" ]]; then
        _rt_sock="/run/podman/podman.sock"
        if [[ ! -S "$_rt_sock" ]] && command -v systemctl &>/dev/null; then
            info "Enabling podman API socket (for local AI / Ollama management)..."
            sudo systemctl enable --now podman.socket >/dev/null 2>&1 || true
        fi
    else
        _rt_sock="/var/run/docker.sock"
    fi
    if [[ -S "$_rt_sock" ]]; then
        run_args+=(--volume "${_rt_sock}:${_rt_sock}")
        run_args+=(--env "ZMM_CONTAINER_SOCK=${_rt_sock}")
        ok "Mounted ${RUNTIME} socket (${_rt_sock}) for local AI container management"
    else
        info "No ${RUNTIME} socket available — local AI (Ollama) install stays disabled"
        info "  (the rest of ZMM is unaffected)."
    fi

    info "Starting container '${CONTAINER_NAME}' from ${image_tag} ..."
    "$RUNTIME" run "${run_args[@]}" "$image_tag"
    ok "Container started."

    if [[ -n "${USB_DEVICE:-}" ]]; then
        sleep 2
        local real_dev
        real_dev=$(readlink -f "$USB_DEVICE")
        info "Verifying device access inside container..."
        if "$RUNTIME" exec "$CONTAINER_NAME" test -r "$real_dev" 2>/dev/null; then
            ok "Device ${real_dev} is readable inside container."
        else
            warn "Device ${real_dev} may not be accessible. Check logs:"
            warn "  ${RUNTIME} logs ${CONTAINER_NAME}"
        fi
    fi
}

# =============================================================================
# MANAGER SIDECAR (decoupled)
# =============================================================================
run_manager_container() {
    [[ "$RUNTIME" == "podman" ]] || { info "Manager sidecar needs podman — skipping."; return 0; }

    local app_image="${1:-${IMAGE_NAME}:latest}"

    local sock=""
    for s in "${ZMM_CONTAINER_SOCK:-}" /run/podman/podman.sock /var/run/podman/podman.sock; do
        [[ -n "$s" && -S "$s" ]] && { sock="$s"; break; }
    done

    if "$RUNTIME" inspect "$MANAGER_CONTAINER_NAME" &>/dev/null 2>&1; then
        "$RUNTIME" rm -f "$MANAGER_CONTAINER_NAME" >/dev/null 2>&1 || true
    fi

    info "Starting manager sidecar '${MANAGER_CONTAINER_NAME}' on :${MANAGER_PORT} (off-pod, own bridge)..."
    local margs=(
        --name "$MANAGER_CONTAINER_NAME"
        --security-opt label=disable
        --no-healthcheck
        --publish "${MANAGER_PORT}:${MANAGER_PORT}"
        --add-host "host.containers.internal:host-gateway"
        --volume "${DATA_DIR}:${DATA_DIR}"
        --env "ZMM_POD_NAME=${POD_NAME}"
        --env "ZMM_CONTAINER_NAME=${CONTAINER_NAME}"
        --env "ZMM_MANAGER_PORT=${MANAGER_PORT}"
        --env "ZMM_DATA_DIR=${DATA_DIR}"
        --env "ZMM_APP_HEALTH_URL=https://host.containers.internal:${INTERNAL_PORT}/api/system/health"
    )
    if [[ -n "$sock" ]]; then
        margs+=(--volume "${sock}:${sock}" --env "ZMM_CONTAINER_SOCK=${sock}")
        ok "Manager: mounted runtime socket ${sock}"
    else
        warn "Manager: no runtime socket found — container list will be unavailable"
    fi

    if command -v systemctl >/dev/null 2>&1; then
        "$RUNTIME" create "${margs[@]}" "$app_image" python -m manager
        install_manager_autostart
        if sudo systemctl restart "${MANAGER_CONTAINER_NAME}.service"; then
            ok "Manager sidecar running under ${MANAGER_CONTAINER_NAME}.service (off-pod, Restart=always)."
        else
            warn "systemctl start failed — starting manager container directly"
            "$RUNTIME" start "$MANAGER_CONTAINER_NAME"
        fi
    else
        "$RUNTIME" run --detach "${margs[@]}" "$app_image" python -m manager
        ok "Manager sidecar started off-pod (matches app scheme on :${MANAGER_PORT})."
        install_manager_autostart
    fi
}

install_manager_autostart() {
    command -v systemctl >/dev/null 2>&1 || return 0
    [[ "$RUNTIME" == "podman" ]] || return 0
    local runtime_bin; runtime_bin=$(command -v "$RUNTIME")
    local unit_file="/etc/systemd/system/${MANAGER_CONTAINER_NAME}.service"
    sudo tee "$unit_file" > /dev/null << UNIT
[Unit]
Description=ZMM Manager sidecar (${MANAGER_CONTAINER_NAME})
After=network-online.target ${CONTAINER_NAME}.service
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Restart=always
RestartSec=10
ExecStartPre=-${runtime_bin} stop -t 10 ${MANAGER_CONTAINER_NAME}
ExecStart=${runtime_bin} start -a ${MANAGER_CONTAINER_NAME}
ExecStop=${runtime_bin} stop -t 10 ${MANAGER_CONTAINER_NAME}
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
UNIT
    sudo systemctl daemon-reload >/dev/null 2>&1 || true
    sudo systemctl enable "${MANAGER_CONTAINER_NAME}.service" >/dev/null 2>&1 || true
    ok "Manager autostart unit installed: ${unit_file}"
}

# =============================================================================
# SYSTEMD AUTO-START
# =============================================================================
install_autostart() {
    if ! command -v systemctl &>/dev/null; then
        warn "systemd not found — skipping auto-start."
        return
    fi

    local runtime_bin
    runtime_bin=$(which "$RUNTIME")

    local device_pre=""
    if [[ -n "${USB_DEVICE:-}" ]]; then
        device_pre="ExecStartPre=/bin/bash -c 'for i in \$(seq 1 45); do [ -e \"${USB_DEVICE}\" ] && exit 0; sleep 1; done; echo \"device ${USB_DEVICE} absent after 45s; starting anyway\" >&2; exit 0'"
    fi

    local unit_file="/etc/systemd/system/${CONTAINER_NAME}.service"

    if [[ "$RUNTIME" == "podman" ]] && "$RUNTIME" pod exists "$POD_NAME" 2>/dev/null; then
        sudo tee "$unit_file" > /dev/null << UNIT
[Unit]
Description=Zigbee Matter Manager Pod (${POD_NAME})
After=network-online.target time-sync.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=oneshot
RemainAfterExit=yes
TimeoutStartSec=300
${device_pre}
ExecStart=${runtime_bin} pod start ${POD_NAME}
ExecStop=${runtime_bin} pod stop -t 15 ${POD_NAME}

[Install]
WantedBy=multi-user.target
UNIT
    else
        sudo tee "$unit_file" > /dev/null << UNIT
[Unit]
Description=Zigbee Matter Manager Container
After=network-online.target time-sync.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Restart=always
RestartSec=10
TimeoutStartSec=300
${device_pre}
ExecStart=${runtime_bin} start -a ${CONTAINER_NAME}
ExecStop=${runtime_bin} stop -t 15 ${CONTAINER_NAME}

[Install]
WantedBy=multi-user.target
UNIT
    fi

    sudo systemctl daemon-reload
    sudo systemctl enable "${CONTAINER_NAME}.service"
    ok "Systemd unit installed and enabled: ${unit_file}"
}

# =============================================================================
# USAGE
# =============================================================================
usage() {
    cat << EOF
${BOLD}Usage:${NC} $0 [OPTIONS]

${BOLD}Must run as root${NC} — rootful podman is required for the Zigbee USB
coordinator, OTBR and the host systemd units. When piping from curl, pipe into
${BOLD}sudo bash${NC} (NOT sudo curl — that only elevates curl, leaving bash
unprivileged so it can't create ${DATA_DIR}):

  curl -fsSL <installer-url> | sudo bash -s -- [OPTIONS]

Run from a local checkout as a normal user and it re-execs itself under sudo.

${BOLD}Options:${NC}
  --port   PORT      Preferred host port  (default: ${INTERNAL_PORT})
  --usb    DEVICE    Zigbee USB device    (default: auto-detect)
  --dir    PATH      App clone directory  (default: ${APP_DIR})
  --data   PATH      Persistent data dir  (default: ${DATA_DIR})
  --branch NAME      Git branch           (default: ${REPO_BRANCH})
  --runtime NAME     docker or podman     (default: auto-detect)
  --no-autostart     Skip systemd unit installation
  --rebuild          Force image rebuild
  --with-appender    Build the Rust zmm_telemetry appender into the image
                     (default: off — Python executemany fallback is used;
                     compiling bundled DuckDB adds ~5-15 min to the build)
  --no-appender      Explicitly skip the Rust appender (default)
  --with-eq          Build the Rust zmm_eq Cast EQ DSP into the image
                     (default: off — needed for the Media-tab equaliser;
                     small, fast compile, independent of --with-appender)
  --no-eq            Explicitly skip the Rust EQ DSP (default)
  --with-huesync     Build the Rust zmm_huesync controller into the image
                     (default: follows --with-appender; without it, Hue Sync
                     says it isn't in this build)
  --no-huesync       Leave the Hue Sync controller out
  --help             Show this message

${BOLD}Environment:${NC}
  ZMM_APP_DIR        Override app directory
  ZMM_DATA_DIR       Override data directory
EOF
    exit 0
}

# =============================================================================
# ARGUMENT PARSING
# =============================================================================
main() {
ensure_root "$@"
PREFERRED_PORT=$INTERNAL_PORT
INSTALL_AUTOSTART=true
FORCE_REBUILD=false
WITH_APPENDER=false   # Build the Rust zmm_telemetry wheel into the image.
WITH_EQ=false         # Build the Rust zmm_eq wheel into the image. Default
WITH_HUESYNC=         # Build the Rust zmm_huesync wheel; unset follows WITH_APPENDER

while [[ $# -gt 0 ]]; do
    case "$1" in
        --port)         PREFERRED_PORT="$2";    shift 2 ;;
        --usb)          USB_DEVICE="$2";        shift 2 ;;
        --dir)          APP_DIR="$2";           shift 2 ;;
        --data)         DATA_DIR="$2";          shift 2 ;;
        --branch)       REPO_BRANCH="$2";       shift 2 ;;
        --runtime)      RUNTIME="$2";           shift 2 ;;
        --no-autostart) INSTALL_AUTOSTART=false; shift ;;
        --rebuild)      FORCE_REBUILD=true;     shift ;;
        --with-appender)    WITH_APPENDER=true;  shift ;;
        --no-appender)      WITH_APPENDER=false; shift ;;
        --with-eq)          WITH_EQ=true;        shift ;;
        --no-eq)            WITH_EQ=false;       shift ;;
        --with-huesync)     WITH_HUESYNC=true;   shift ;;
        --no-huesync)       WITH_HUESYNC=false;  shift ;;
        --help|-h)      usage ;;
        *) die "Unknown argument: $1  (use --help)" ;;
    esac
done
: "${WITH_HUESYNC:=$WITH_APPENDER}"

# =============================================================================
# MAIN
# =============================================================================
echo
echo -e "${BOLD}=====================================================${NC}"
echo -e "${BOLD}   Zigbee Matter Manager — Container Build & Deploy  ${NC}"
echo -e "${BOLD}=====================================================${NC}"
echo
echo -e "${BOLD}This install will run 11 steps:${NC}"
echo "   1. Pre-flight checks"
echo "   2. Fetch repository"
echo "   3. USB coordinator detection"
echo "   4. Verify host ports are free"
echo -e "   5. Build container image  ${BOLD}(longest step — 2-25 min)${NC}"
echo "   6. Prepare data directories"
echo "   7. OTBR D-Bus policy"
echo "   8. Start container"
echo "   9. Install systemd auto-start unit"
echo "  10. Confirm app code location"
echo "  11. Install upgrade watcher"
echo

step_announce "Pre-flight checks"
check_deps
detect_runtime
ensure_data_dir

step_announce "Fetch repository"
fetch_repo

step_announce "USB coordinator detection"
if [[ -z "${USB_DEVICE:-}" ]]; then
    detect_usb_coordinator
else
    info "Using --usb override: ${USB_DEVICE}"
fi

step_announce "Verify host ports are free"
HOST_PORT=$(check_host_port "$PREFERRED_PORT")
HOST_MATTER_PORT=$(check_host_port "$MATTER_INTERNAL_PORT")

step_announce "Build container image"
write_containerfile

BUILD_JOBS=$(detect_build_jobs)
info "Detected ${BUILD_JOBS} build jobs for parallel compile"

if "$FORCE_REBUILD" || ! "$RUNTIME" image inspect "${IMAGE_NAME}:latest" &>/dev/null 2>&1; then
    build_image
else
    info "Image exists — skipping build (use --rebuild to force)."
fi

step_announce "Prepare data directories"
prepare_data_dirs

step_announce "OTBR D-Bus policy"
prepare_otbr_dbus_policy

step_announce "Start container"
run_container "$HOST_PORT" "$HOST_MATTER_PORT"
run_manager_container "${IMAGE_NAME}:latest"

step_announce "Install systemd auto-start unit"
if [[ "$INSTALL_AUTOSTART" == true ]]; then
    install_autostart
else
    info "Skipped (--no-autostart)"
fi

step_announce "Confirm app code location"
mkdir -p "${APP_DIR}/scripts" "${DATA_DIR}/data/upgrade" "${DATA_DIR}/data/state"

if [[ -f "${APP_DIR}/build.sh" ]]; then
    chmod +x "${APP_DIR}/build.sh" 2>/dev/null || true
    ok "build.sh present at ${APP_DIR}/build.sh"
else
    warn "build.sh missing at ${APP_DIR}/build.sh — upgrade flow may break"
fi

if compgen -G "${APP_DIR}/scripts/*.sh" >/dev/null 2>&1; then
    chmod +x "${APP_DIR}/scripts/"*.sh 2>/dev/null || true
    ok "Helper scripts present at ${APP_DIR}/scripts/"
else
    warn "No helper scripts found in ${APP_DIR}/scripts/"
    warn "Upgrade flow will not work until install_watcher.sh repopulates them."
fi

# ── Persist appender choice for upgrades ─────────────────────────────────────
APPENDER_MARKER="${DATA_DIR}/data/state/appender.enabled"
EQ_MARKER="${DATA_DIR}/data/state/eq.enabled"
HUESYNC_MARKER="${DATA_DIR}/data/state/huesync.enabled"
echo "$WITH_HUESYNC" > "$HUESYNC_MARKER"
ok "Hue Sync marker written: ${HUESYNC_MARKER} = ${WITH_HUESYNC}"
if [[ "$WITH_APPENDER" == true ]]; then
    echo "true"  > "$APPENDER_MARKER"
    ok "Appender marker written: ${APPENDER_MARKER} = true"
else
    echo "false" > "$APPENDER_MARKER"
    ok "Appender marker written: ${APPENDER_MARKER} = false"
fi
if [[ "$WITH_EQ" == true ]]; then
    echo "true"  > "$EQ_MARKER"
    ok "EQ marker written: ${EQ_MARKER} = true"
else
    echo "false" > "$EQ_MARKER"
    ok "EQ marker written: ${EQ_MARKER} = false"
fi

step_announce "Install upgrade watcher"
if [[ ! -f "${DATA_DIR}/data/upgrade/.watcher_installed" ]]; then
    if [[ -f "${APP_DIR}/scripts/upgrade.sh" && -f "${APP_DIR}/scripts/install_watcher.sh" ]]; then
        ZMM_DATA_DIR="$DATA_DIR" ZMM_APP_DIR="$APP_DIR" \
            bash "${APP_DIR}/scripts/install_watcher.sh" || \
            warn "Watcher install encountered issues — you can re-run it later from the Settings tab"
    else
        warn "scripts/upgrade.sh or install_watcher.sh missing in ${APP_DIR}/scripts/"
        warn "Upgrade feature will not be available until install_watcher.sh is re-run."
    fi
else
    ok "Upgrade watcher already installed"
fi

# =============================================================================
# SUMMARY
# =============================================================================
echo
echo -e "${BOLD}=====================================================${NC}"
echo -e "${GREEN}${BOLD}   Deployment Complete!${NC}"
echo -e "${BOLD}=====================================================${NC}"
echo
echo -e "  ${BOLD}Web Interface:${NC}  https://$(hostname -I 2>/dev/null | awk '{print $1}'):${HOST_PORT}"
echo -e "  ${BOLD}Matter Port:${NC}    ${HOST_MATTER_PORT}"
if [[ -n "${USB_DEVICE:-}" ]]; then
    echo -e "  ${BOLD}Zigbee USB:${NC}     ${USB_DEVICE}"
fi
echo -e "  ${BOLD}Config:${NC}         ${DATA_DIR}/config/config.yaml"
echo -e "  ${BOLD}Logs:${NC}           ${RUNTIME} logs -f ${CONTAINER_NAME}"
echo -e "  ${BOLD}Data:${NC}           ${DATA_DIR}/"
echo -e "  ${BOLD}Runtime:${NC}        ${RUNTIME}"
echo -e "  ${BOLD}Network:${NC}        host"
echo
echo -e "  ${BOLD}Commands:${NC}"
echo -e "    ${RUNTIME} logs -f ${CONTAINER_NAME}        # Follow logs"
echo -e "    ${RUNTIME} exec -it ${CONTAINER_NAME} bash  # Shell"
echo -e "    ${RUNTIME} stop ${CONTAINER_NAME}           # Stop"
echo -e "    ${RUNTIME} start ${CONTAINER_NAME}          # Start"
echo -e "    ${RUNTIME} rm -f ${CONTAINER_NAME}          # Remove"
echo
echo
echo -e "${RED}${BOLD}=====================================================${NC}"
echo -e "${RED}${BOLD}  !!! NOTICE !!! ${NC}"
echo -e "${RED}${BOLD}=====================================================${NC}"
echo
echo -e "Should you wish to rebuild the container please use the teardown script"
echo -e "  ${BOLD}Data:${NC}           ${DATA_DIR}/teardown.sh"
echo
}
# =============================================================================
# ENTRY POINT GUARD
# =============================================================================
if [[ "${BASH_SOURCE[0]:-$0}" == "${0}" ]]; then
    if [[ " $* " == *" --refresh-manager "* ]]; then
        detect_runtime || { error "No container runtime"; exit 1; }
        _base=$("$RUNTIME" inspect -f '{{.ImageName}}' "$CONTAINER_NAME" 2>/dev/null || echo "")
        if [[ -z "$_base" || "$_base" == "<nil>" ]]; then
            _cimg=$("$RUNTIME" inspect -f '{{.Image}}' "$CONTAINER_NAME" 2>/dev/null || echo "")
            _base=$("$RUNTIME" image inspect --format '{{index .RepoTags 0}}' "$_cimg" 2>/dev/null || echo "${IMAGE_NAME}:latest")
        fi
        run_manager_container "$_base"
        exit $?
    fi
    main "$@"
fi