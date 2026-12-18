#!/bin/bash
# prep_offline_bundle.sh
# Offline Package Preparation Tool (Runs on macOS / Linux)
# Last updated: 2026-09-01

set -e

echo "=================================================================="
echo "          RankEZ Onebox Offline Bundle Generator                  "
echo "=================================================================="
echo ""

# 0.2 Load .env File & Check Credentials
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Work from the repository root so bundle output does not depend on the caller's CWD.
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT" || exit 1

# Shared path/env resolution (mirrors scripts/rankez_common.py).
# shellcheck source=/dev/null
source "$SCRIPT_DIR/lib/common.sh"

# Release manifest query helper (see scripts/lib/manifest.py). Falls back to the
# legacy date-based guess when the manifest is absent or the lookup fails.
MANIFEST_PY="$SCRIPT_DIR/lib/manifest.py"

if ! rankez_load_env; then
    echo "Note: no .env found (checked workspace, CWD). Zendesk creds must be in env." >&2
fi

# Allow --help before credential checks.
case " $* " in
    *" -h "*|*" --help "*) 
        echo "Usage: $0 [--os rhel9|rhel10|ubuntu22|ubuntu24] [--version X.Y.Z|latest] [--with-cp]"
        echo "             [--packages-only] [--yes] [--workspace DIR] [--output-dir DIR]"
        echo "             [--arch x86_64|aarch64] [--onebox-dir DIR]"
        echo "       $0 --verify BUNDLE_DIR"
        echo "             Re-hash tarballs and check bundle.json / SHA256SUMS (no creds needed)."
        exit 0 ;;
esac

# --verify <bundle-dir> mode: metadata integrity check only, no credentials.
_args=("$@")
VERIFY_MODE=false
VERIFY_DIR=""
_i=0
while [ $_i -lt ${#_args[@]} ]; do
    case "${_args[$_i]}" in
        --verify)    VERIFY_MODE=true; VERIFY_DIR="${_args[$((_i + 1))]:-}" ;;
        --verify=*)  VERIFY_MODE=true; VERIFY_DIR="${_args[$_i]#--verify=}" ;;
    esac
    _i=$((_i + 1))
done
if [ "$VERIFY_MODE" = true ]; then
    if [ -z "$VERIFY_DIR" ]; then
        echo "Error: --verify requires a bundle directory argument." >&2
        exit 1
    fi
    if [ ! -f "${VERIFY_DIR}/bundle.json" ]; then
        echo "Error: no bundle.json found in '${VERIFY_DIR}' (not a generated bundle?)." >&2
        exit 1
    fi
    exec python3 "$SCRIPT_DIR/lib/bundle.py" verify "$VERIFY_DIR"
fi

if [ -z "$ZENDESK_EMAIL" ] || [ -z "$ZENDESK_PASSWORD" ]; then
    echo "Error: Missing Zendesk credentials." >&2
    echo "Please define ZENDESK_EMAIL and ZENDESK_PASSWORD in a .env file or set them as environment variables." >&2
    exit 1
fi

DOWNLOAD_BASE_URL="https://download.rankez.co/product/pam"

# --- Parse flags -------------------------------------------------------------
TARGET_OS=""
PAM_VERSION=""
INSTALL_CP=false
PACKAGES_ONLY=false
YES=false
WORKSPACE=""
OUTPUT_DIR=""
ARCH="x86_64"
ONEBOX_DIR="$REPO_ROOT/../onebox"
while [ $# -gt 0 ]; do
    case "$1" in
        --os) TARGET_OS="$2"; shift 2 ;;
        --version) PAM_VERSION="$2"; shift 2 ;;
        --with-cp) INSTALL_CP=true; shift ;;
        --packages-only) PACKAGES_ONLY=true; shift ;;
        --yes|-y) YES=true; shift ;;
        --latest) PAM_VERSION="latest"; shift ;;
        --workspace) WORKSPACE="$2"; shift 2 ;;
        --output-dir) OUTPUT_DIR="$2"; shift 2 ;;
        --arch) ARCH="$2"; shift 2 ;;
        --onebox-dir) ONEBOX_DIR="$2"; shift 2 ;;
        -h|--help)
            echo "Usage: $0 [--os rhel9|rhel10|ubuntu22|ubuntu24] [--version X.Y.Z|latest] [--with-cp]"
            echo "             [--packages-only] [--yes] [--workspace DIR] [--output-dir DIR]"
            echo "             [--arch x86_64|aarch64] [--onebox-dir DIR]"
            echo "       $0 --verify BUNDLE_DIR"
            echo "             Re-hash tarballs and check bundle.json / SHA256SUMS (no creds needed)."
            exit 0 ;;
        *) echo "Unknown option: $1"; exit 1 ;;
    esac
done

case "$ARCH" in
    x86_64|aarch64) ;;
    *) echo "Error: invalid --arch '$ARCH' (expected x86_64|aarch64). Exiting." >&2; exit 1 ;;
esac
# Docker/Apt architecture name for the selected target arch.
case "$ARCH" in
    x86_64) DEB_ARCH="amd64" ;;
    aarch64) DEB_ARCH="arm64" ;;
esac

if [ -n "$WORKSPACE" ]; then
    export RANKEZ_UPGRADE_HOME="$WORKSPACE"
fi
WS="$(rankez_workspace_ensure)"

# 1. Select Target OS (also derives the Docker image + distro params used to
#    fetch OS-specific Docker/system packages).
if [ -z "$TARGET_OS" ]; then
    echo "Select Target Operating System (Manual Download Required for OS not listed):"
    echo "  1) Ubuntu 22.04"
    echo "  2) Ubuntu 24.04"
    echo "  3) RHEL 9 / Oracle Linux 9 / Rocky 9"
    echo "  4) RHEL 10 / Oracle Linux 10"
    read -p "Enter choice [1-4]: " OS_CHOICE

    case "$OS_CHOICE" in
        1) TARGET_OS="ubuntu22" ;;
        2) TARGET_OS="ubuntu24" ;;
        3) TARGET_OS="rhel9" ;;
        4) TARGET_OS="rhel10" ;;
        *) echo "Invalid choice. Exiting."; exit 1 ;;
    esac
fi

# Map the target OS to a Docker base image plus distro-specific parameters.
# Docker publishes per-release packages for each distro, so the base image and
# codename/releasever must match the target exactly.
case "$TARGET_OS" in
    ubuntu22) OS_FAMILY="ubuntu"; DOCKER_IMG="ubuntu:22.04";  CODENAME="jammy" ;;
    ubuntu24) OS_FAMILY="ubuntu"; DOCKER_IMG="ubuntu:24.04";  CODENAME="noble" ;;
    rhel9)    OS_FAMILY="rhel";   DOCKER_IMG="oraclelinux:9";  RELEASEVER="9" ;;
    rhel10)   OS_FAMILY="rhel";   DOCKER_IMG="oraclelinux:10"; RELEASEVER="10" ;;
    *) echo "Invalid --os value: $TARGET_OS (expected rhel9|rhel10|ubuntu22|ubuntu24). Exiting." >&2; exit 1 ;;
esac

# 2. Input PAM Version (resolved against the release manifest)
CURRENT_YEAR=$(date +%Y)
CURRENT_MONTH=$((10#$(date +%m)))
CALC_MAJOR=$((CURRENT_YEAR - 2021))
FALLBACK_VERSION="${CALC_MAJOR}.${CURRENT_MONTH}.0"
MANIFEST_LATEST="$(python3 "$MANIFEST_PY" latest 2>/dev/null || true)"

if [ -z "$PAM_VERSION" ]; then
    DEFAULT_VERSION="${MANIFEST_LATEST:-$FALLBACK_VERSION}"
    read -p "Enter PAM Version to bundle [$DEFAULT_VERSION]: " USER_VERSION
    PAM_VERSION=${USER_VERSION:-$DEFAULT_VERSION}
elif [ "$PAM_VERSION" = "latest" ]; then
    PAM_VERSION="${MANIFEST_LATEST:-$FALLBACK_VERSION}"
    echo "[+] --latest resolved to $PAM_VERSION"
fi

# 3. Include Credential Provider (CP)?
if [ "$INSTALL_CP" = false ] && [ "$YES" = false ]; then
    read -p "Include Credential Provider (CP) package? [y/N]: " CP_CONFIRM
    case "$CP_CONFIRM" in
        [yY][eE][sS]|[yY]) INSTALL_CP=true ;;
        *) INSTALL_CP=false ;;
    esac
fi

# Bundle output location: workspace bundles/ unless --output-dir given.
if [ -n "$OUTPUT_DIR" ]; then
    BUNDLE_ROOT="$OUTPUT_DIR"
    mkdir -p "$BUNDLE_ROOT"
else
    BUNDLE_ROOT="$WS/bundles"
fi
BUNDLE_DIR="$BUNDLE_ROOT/onebox-offline-${TARGET_OS}-v${PAM_VERSION}"
# Normalise to a single absolute path. (Historically the docker mounts below
# used "$(pwd)/${BUNDLE_DIR}" while BUNDLE_DIR was already absolute, which
# created a stray "Users/..." tree inside the repo when run from elsewhere.)
case "$BUNDLE_DIR" in
    /*) ;;
    *) BUNDLE_DIR="$PWD/$BUNDLE_DIR" ;;
esac
mkdir -p "${BUNDLE_DIR}/packages"
[ "$PACKAGES_ONLY" = true ] || mkdir -p "${BUNDLE_DIR}/system_deps"

echo ""
echo "[+] Target OS      : $TARGET_OS"
echo "[+] PAM Version    : $PAM_VERSION"
echo "[+] Include CP     : $INSTALL_CP"
echo "[+] Packages only  : $PACKAGES_ONLY"
echo "[+] Arch           : $ARCH"
echo "[+] Output Directory: $BUNDLE_DIR"
echo "------------------------------------------------------------------"

# 4. Download PAM Application Packages
echo "[+] Downloading PAM Application Tarballs..."
# Per-component versions come from the manifest; a component may differ from the
# release version (e.g. core 5.10.0 but a bundled utility 5.9.0). Fall back to
# the release version when the manifest has no entry for that component.
comp_ver() {
    local comp="$1" v
    v="$(python3 "$MANIFEST_PY" tarball-version "$PAM_VERSION" "$comp" "" 2>/dev/null || echo "")"
    if [ -n "$v" ]; then
        echo "$v"
    else
        echo "Warning: '$comp' has no version in the manifest for $PAM_VERSION;" >&2
        echo "         falling back to $PAM_VERSION (may not exist on the server)." >&2
        echo "$PAM_VERSION"
    fi
}
VAULT_VERSION="$(comp_ver vault)"
PAC_VERSION="$(comp_ver pac)"
PSM_VERSION="$(comp_ver psm)"
CPM_VERSION="$(comp_ver cpm)"
CP_VERSION="$(comp_ver cp)"

PAM_FILES=("pam-vault-${VAULT_VERSION}.tar.gz" "pam-pac-${PAC_VERSION}.tar.gz" "pam-psm-${PSM_VERSION}.tar.gz" "pam-cpm-${CPM_VERSION}.tar.gz")
if [ "$INSTALL_CP" = "true" ]; then
    PAM_FILES+=("pam-cp-${CP_VERSION}.tar.gz")
fi

for file in "${PAM_FILES[@]}"; do
    TARGET_FILE="${BUNDLE_DIR}/packages/${file}"
    if [ -f "$TARGET_FILE" ] && gzip -t "$TARGET_FILE" 2>/dev/null; then
        echo " -> Skipping ${file}, already exists and is valid..."
    else
        [ -f "$TARGET_FILE" ] && rm -f "$TARGET_FILE"  # remove corrupt/partial
        PART_FILE="${TARGET_FILE}.part"
        echo " -> Downloading ${file}..."
        if curl -u "${ZENDESK_EMAIL}:${ZENDESK_PASSWORD}" -sSL -f "${DOWNLOAD_BASE_URL}/${PAM_VERSION}/${file}" -o "$PART_FILE"; then
            if gzip -t "$PART_FILE" 2>/dev/null; then
                mv "$PART_FILE" "$TARGET_FILE"
                echo "    -> verified OK"
            else
                rm -f "$PART_FILE"
                echo "Error: ${file} failed gzip integrity check; removed partial file." >&2
                exit 1
            fi
        else
            rm -f "$PART_FILE"
            echo "Error downloading ${file}. Please check version number or Zendesk credentials." >&2
            exit 1
        fi
    fi
done

# 5. Fetch OS System & Docker Dependencies via Temporary Docker Container
if [ "$PACKAGES_ONLY" = true ]; then
    echo ""
    echo "[+] --packages-only: skipping system_deps (Ansible upgrade only needs packages/)."
else
echo ""
echo "[+] Downloading System & Docker packages for ${TARGET_OS} (using Docker container)..."

if [ "$OS_FAMILY" = "ubuntu" ]; then
    if [ -f /etc/os-release ] && grep -q "ubuntu" /etc/os-release && [ "$(. /etc/os-release; echo "${VERSION_CODENAME}")" = "$CODENAME" ]; then
        echo " -> Running directly on matching Ubuntu host ($CODENAME). Fetching packages locally..."
        sudo apt-get update
        sudo apt-get install -y ca-certificates curl gnupg
        sudo install -m 0755 -d /etc/apt/keyrings
        curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg --yes
        sudo chmod a+r /etc/apt/keyrings/docker.gpg
        . /etc/os-release
        echo "deb [arch=${DEB_ARCH} signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu ${CODENAME} stable" | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
        sudo apt-get update
        sudo apt-get install --download-only -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin telnet ufw wget tar curl ca-certificates gnupg
        cp -r /var/cache/apt/archives/*.deb "${BUNDLE_DIR}/system_deps/"
        sudo chown -R $USER:$USER "${BUNDLE_DIR}/system_deps/"
    elif command -v docker &> /dev/null; then
        echo " -> Running via Docker container..."
        docker run --rm --platform "linux/${ARCH}" -v "${BUNDLE_DIR}/system_deps:/dist" $DOCKER_IMG bash -c "
            apt-get update && \
            apt-get install -y ca-certificates curl gnupg && \
            install -m 0755 -d /etc/apt/keyrings && \
            curl -fsSL https://download.docker.com/linux/ubuntu/gpg | gpg --dearmor -o /etc/apt/keyrings/docker.gpg && \
            . /etc/os-release && \
            echo \"deb [arch=${DEB_ARCH} signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu ${CODENAME} stable\" > /etc/apt/sources.list.d/docker.list && \
            apt-get update && \
            cd /dist && \
            apt-get install --download-only -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin telnet ufw wget tar curl ca-certificates gnupg && \
            cp -r /var/cache/apt/archives/*.deb /dist/
        "
    else
        echo "Warning: Docker is not installed and host is not Ubuntu. System packages (.deb) will be skipped."
    fi
elif [ "$OS_FAMILY" = "rhel" ]; then
    if command -v docker &> /dev/null; then
        docker run --rm --platform "linux/${ARCH}" -v "${BUNDLE_DIR}/system_deps:/dist" $DOCKER_IMG bash -c "
            dnf install -y dnf-plugins-core && \
            dnf config-manager --add-repo=https://download.docker.com/linux/centos/docker-ce.repo && \
            sed -i 's/\$releasever/'${RELEASEVER}'/g' /etc/yum.repos.d/docker-ce.repo && \
            cd /dist && \
            dnf download --resolve --destdir=/dist docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin docker-ce-rootless-extras telnet firewalld wget tar curl
        "
    else
        echo "Warning: Docker is not installed. System packages (.rpm) will be skipped."
    fi
fi
fi  # end of PACKAGES_ONLY guard

# 6. Ship the maintained offline installer from the onebox repo (repo B).
#    Previously an embedded heredoc copy of install_onebox_offline.sh was
#    written into the bundle; that copy drifted from the maintained installer
#    (no INSTALL_PATH, different SELinux handling, ...). Now we copy the real
#    file from the sibling checkout, or fall back to a pinned raw GitHub URL
#    when the checkout is not available.
INSTALLER_SOURCE=""
PINNED_ONEBOX_SHA="31b3e17706e4c9c757ec97ddac9113ba03d779ea"
ONEBOX_INSTALLER="${ONEBOX_DIR}/install_onebox_offline.sh"
if [ -f "$ONEBOX_INSTALLER" ]; then
    cp "$ONEBOX_INSTALLER" "${BUNDLE_DIR}/install_onebox_offline.sh"
    ONEBOX_SHA="$(git -C "$ONEBOX_DIR" rev-parse --short HEAD 2>/dev/null || echo unknown)"
    INSTALLER_SOURCE="onebox@${ONEBOX_SHA}"
    echo "[+] Installer copied from ${ONEBOX_DIR} (${INSTALLER_SOURCE})"
else
    RAW_URL="https://raw.githubusercontent.com/RankEZ/onebox/${PINNED_ONEBOX_SHA}/install_onebox_offline.sh"
    echo "[+] No onebox checkout at ${ONEBOX_DIR}; downloading pinned installer..."
    if ! curl -fsSL "$RAW_URL" -o "${BUNDLE_DIR}/install_onebox_offline.sh"; then
        echo "Error: could not obtain install_onebox_offline.sh." >&2
        echo "  Tried local onebox repo at ${ONEBOX_DIR} (not found), then:" >&2
        echo "    ${RAW_URL}" >&2
        echo "  Fix: pass --onebox-dir DIR, or clone https://github.com/RankEZ/onebox" >&2
        echo "  as a sibling of this repository." >&2
        exit 1
    fi
    INSTALLER_SOURCE="onebox@${PINNED_ONEBOX_SHA}(raw)"
    echo "[+] Installer downloaded (${INSTALLER_SOURCE})"
fi
chmod +x "${BUNDLE_DIR}/install_onebox_offline.sh"

# 6b. Write the machine-readable bundle contract (scripts/lib/bundle.py):
#     <bundle>/bundle.json + <bundle>/packages/SHA256SUMS. Component versions
#     come from the release manifest (resolved above via scripts/lib/manifest.py).
BUNDLE_PY="$SCRIPT_DIR/lib/bundle.py"
TOOL_SHA="$(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)"
WRITE_ARGS=(
    write "$BUNDLE_DIR"
    --release-version "$PAM_VERSION"
    --target-os "$TARGET_OS"
    --os-family "$OS_FAMILY"
    --arch "$ARCH"
    --tool "rankez-ansible-upgrade@${TOOL_SHA}"
    --installer-source "$INSTALLER_SOURCE"
    --component "vault=${VAULT_VERSION}"
    --component "pac=${PAC_VERSION}"
    --component "psm=${PSM_VERSION}"
    --component "cpm=${CPM_VERSION}"
)
if [ "$INSTALL_CP" = "true" ]; then
    WRITE_ARGS+=(--include-cp --component "cp=${CP_VERSION}")
fi
if [ "$PACKAGES_ONLY" = "true" ]; then
    WRITE_ARGS+=(--packages-only)
fi
if ! python3 "$BUNDLE_PY" "${WRITE_ARGS[@]}"; then
    echo "Error: failed to write bundle.json / SHA256SUMS (see message above)." >&2
    exit 1
fi

# 7. Write manifest + state, and optionally create the final archive
PACKAGES_ABS="$(cd "${BUNDLE_DIR}/packages" && pwd)"
# Component -> version map recorded so the inventory step knows each tarball's
# own version (components can diverge from the release version).
COMPONENT_VERSIONS="{\"vault\":\"${VAULT_VERSION}\",\"pac\":\"${PAC_VERSION}\",\"psm\":\"${PSM_VERSION}\",\"cpm\":\"${CPM_VERSION}\""
[ "$INSTALL_CP" = "true" ] && COMPONENT_VERSIONS="${COMPONENT_VERSIONS},\"cp\":\"${CP_VERSION}\""
COMPONENT_VERSIONS="${COMPONENT_VERSIONS}}"

BUNDLE_MANIFEST="${BUNDLE_DIR}/MANIFEST.json"
cat > "$BUNDLE_MANIFEST" <<JSONEOF
{
  "version": "${PAM_VERSION}",
  "os": "${TARGET_OS}",
  "with_cp": ${INSTALL_CP},
  "packages_only": ${PACKAGES_ONLY},
  "bundle_dir": "${BUNDLE_DIR}",
  "packages_dir": "${PACKAGES_ABS}",
  "component_versions": ${COMPONENT_VERSIONS},
  "packages": [
JSONEOF
for i in "${!PAM_FILES[@]}"; do
    comma=","
    [ "$i" -eq $((${#PAM_FILES[@]} - 1)) ] && comma=""
    echo "    \"${PAM_FILES[$i]}\"${comma}" >> "$BUNDLE_MANIFEST"
done
cat >> "$BUNDLE_MANIFEST" <<'JSONEOF'
  ]
}
JSONEOF

# Record last-used download state for the inventory step (via rankez_common).
if command -v python3 >/dev/null 2>&1; then
    python3 - "$PAM_VERSION" "$TARGET_OS" "$INSTALL_CP" "$PACKAGES_ABS" "$SCRIPT_DIR" "$VAULT_VERSION" "$PAC_VERSION" "$PSM_VERSION" "$CPM_VERSION" "$CP_VERSION" <<'PYEOF'
import sys, os, json
version, os_name, with_cp, packages_abs, script_dir = sys.argv[1:6]
v_vault, v_pac, v_psm, v_cpm, v_cp = sys.argv[6:11]
component_versions = {"vault": v_vault, "pac": v_pac, "psm": v_psm, "cpm": v_cpm}
if with_cp.lower() == "true":
    component_versions["cp"] = v_cp
sys.path.insert(0, os.path.abspath(script_dir))
try:
    import rankez_common as rc
    rc.save_state({
        "version": version,
        "os": os_name,
        "with_cp": with_cp.lower() == "true",
        "bundle_dir": packages_abs,
        "packages_dir": packages_abs,
        "component_versions": component_versions,
    })
except Exception as e:
    # Fallback: write state.json directly.
    ws = os.environ.get("RANKEZ_UPGRADE_HOME", os.path.expanduser("~/.rankez-upgrade"))
    os.makedirs(os.path.join(ws, "inventory"), exist_ok=True)
    os.makedirs(os.path.join(ws, "bundles"), exist_ok=True)
    state_file = os.path.join(ws, "state.json")
    state = {}
    if os.path.exists(state_file):
        try:
            with open(state_file) as f:
                state = json.load(f)
        except Exception:
            state = {}
    state.update({
        "version": version,
        "os": os_name,
        "with_cp": with_cp.lower() == "true",
        "bundle_dir": packages_abs,
        "packages_dir": packages_abs,
        "component_versions": component_versions,
    })
    with open(state_file, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)
PYEOF
fi

if [ "$PACKAGES_ONLY" = true ]; then
    echo ""
    echo "[+] --packages-only: skipping final archive. Only packages/ written."
else
    TAR_NAME="onebox-offline-${TARGET_OS}-v${PAM_VERSION}.tar.gz"
    echo ""
    echo "[+] Creating final tarball: ${TAR_NAME}..."
    tar -czf "${BUNDLE_ROOT}/${TAR_NAME}" -C "$BUNDLE_ROOT" "onebox-offline-${TARGET_OS}-v${PAM_VERSION}"
fi

echo ""
echo "=================================================================="
echo " Offline bundle successfully generated!"
echo " Packages dir : ${PACKAGES_ABS}"
echo "------------------------------------------------------------------"
echo " Next step - generate the inventory:"
echo "   ./rankez-upgrade inventory --version ${PAM_VERSION} --os ${TARGET_OS} --bundle-dir \"${PACKAGES_ABS}\""
echo "=================================================================="