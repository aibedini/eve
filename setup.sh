#!/bin/bash

#############################################################
# Eve X-UI Manager | Quick Install Script
# Fixed for Ubuntu 20.04/22.04 Python installation issues
#############################################################

set -euo pipefail

# ------------------------- Styling -------------------------
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
MAGENTA='\033[0;35m'
BOLD='\033[1m'
DIM='\033[2m'
NC='\033[0m'

print_header() {
    echo
    echo -e "${CYAN}${BOLD}  ── $1 ──${NC}"
    echo
}

print_success() { echo -e "  ${GREEN}✓${NC} $1"; }
print_error()   { echo -e "  ${RED}✗${NC} $1"; }
print_warning() { echo -e "  ${YELLOW}⚠${NC} $1"; }

generate_secret() {
    local length="$1"
    local mode="${2:-alnum}"
    if ! command -v python3 >/dev/null 2>&1; then
        if [ "$mode" = "hex" ]; then
            openssl rand -hex $((length/2 + 1)) | cut -c1-${length}
        else
            openssl rand -base64 $((length*2)) | tr -dc 'A-Za-z0-9' | head -c ${length}
        fi
        return
    fi
    python3 - "$length" "$mode" <<'PY'
import secrets, string, sys
length = int(sys.argv[1])
mode = sys.argv[2]
if mode == 'hex':
    alphabet = '0123456789abcdef'
elif mode == 'alnum':
    alphabet = string.ascii_letters + string.digits
else:
    alphabet = mode
print(''.join(secrets.choice(alphabet) for _ in range(length)))
PY
}

generate_fernet_key() {
    # Fernet key: urlsafe base64 of 32 random bytes
    if ! command -v python3 >/dev/null 2>&1; then
        # Fallback: openssl random -> base64 -> urlsafe transform (keep '=' padding)
        # 32 bytes -> 44 chars base64 including '=' padding
        openssl rand -base64 32 | tr '+/' '-_' | tr -d '\n'
        return 0
    fi
    python3 - <<'PY'
import base64, os
print(base64.urlsafe_b64encode(os.urandom(32)).decode())
PY
}

ensure_server_password_key() {
    local ENV_PATH="$ENV_FILE"

    # Ensure .env exists
    if [ ! -f "$ENV_PATH" ]; then
        echo "✓ Creating $ENV_PATH"
        sudo touch "$ENV_PATH"
    fi

    # Secure permissions
    sudo chmod 600 "$ENV_PATH"

    # If key exists and not empty, do nothing
    if sudo grep -qE '^[[:space:]]*SERVER_PASSWORD_KEY=' "$ENV_PATH"; then
        local val
        val="$(sudo awk -F= '/^[[:space:]]*SERVER_PASSWORD_KEY=/{print $2; exit}' "$ENV_PATH" | tr -d '[:space:]')"
        if [ -n "$val" ]; then
            echo "✓ SERVER_PASSWORD_KEY already set in .env"
            return 0
        fi
    fi

    echo "⚠ SERVER_PASSWORD_KEY missing — generating..."
    local KEY="$(generate_fernet_key)"

    if [ -z "$KEY" ]; then
        echo "✗ Failed to generate SERVER_PASSWORD_KEY" >&2
        return 1
    fi

    # Write/replace line safely
    if sudo grep -qE '^[[:space:]]*SERVER_PASSWORD_KEY=' "$ENV_PATH"; then
        sudo sed -i "s|^[[:space:]]*SERVER_PASSWORD_KEY=.*|SERVER_PASSWORD_KEY=${KEY}|g" "$ENV_PATH"
    else
        echo "" | sudo tee -a "$ENV_PATH" >/dev/null
        echo "SERVER_PASSWORD_KEY=${KEY}" | sudo tee -a "$ENV_PATH" >/dev/null
    fi

    echo "✓ SERVER_PASSWORD_KEY written to .env"
}

ensure_systemd_envfile_evemanager() {
    local SERVICE="${SERVICE_NAME}.service"
    local ENV_PATH="$ENV_FILE"
    local restart_now="${1:-true}"

    # If service exists, ensure it loads .env
    if systemctl list-unit-files | grep -qE "^${SERVICE}\\b"; then
        sudo mkdir -p "/etc/systemd/system/${SERVICE}.d"
        cat <<EOF | sudo tee "/etc/systemd/system/${SERVICE}.d/override.conf" >/dev/null
[Service]
EnvironmentFile=${ENV_PATH}
EOF
        sudo systemctl daemon-reload
        if [ "$restart_now" = "true" ]; then
            sudo systemctl restart "${SERVICE}" >/dev/null 2>&1 || true
        fi
        echo "✓ systemd override set for ${SERVICE}: EnvironmentFile=${ENV_PATH}"
    else
        echo "ℹ ${SERVICE} not found (skipping systemd envfile override)"
    fi
}

# ------------------------- Config --------------------------
APP_NAME="Eve X-UI Manager"
SERVICE_NAME="eve-manager"
NGINX_SITE_FILE="${EVE_NGINX_SITE_FILE:-/etc/nginx/sites-enabled/${SERVICE_NAME}}"
APP_USER="evemgr"
APP_DIR="/opt/eve-xui-manager"
REPO_URL="${EVE_REPO_URL:-https://github.com/aibedini/eve.git}"
GITHUB_TOKEN="${EVE_GITHUB_TOKEN:-}"
GIT_USERNAME="${EVE_GIT_USERNAME:-x-access-token}"
GIT_TOKEN_FILE="/etc/eve-manager/github-token"
GIT_USERNAME_FILE="/etc/eve-manager/github-username"
PYTHON_VERSION="3.11"
APP_PORT="5000"
ENV_FILE="$APP_DIR/.env"
LOG_DIR="/var/log/$SERVICE_NAME"
PULSE_SITES_FILE="$APP_DIR/instance/pulse_sites.txt"
SELF_SIGNED_SSL_DIR="/etc/ssl/eve-manager"
DOMAIN=""
ENVIRONMENT="production"
# Operational flags are not positional install arguments. Treating
# --online-update as a domain used to overwrite nginx with that literal value.
if [ -n "${1:-}" ] && [[ "${1:-}" != --* ]]; then
    DOMAIN="$1"
    ENVIRONMENT="${2:-production}"
fi
INSTALL_SOURCE="github"  # Can be "github" or "zip"
SCRIPT_PATH="${BASH_SOURCE[0]:-$0}"
SCRIPT_DIR="$(cd "$(dirname "$SCRIPT_PATH")" >/dev/null 2>&1 && pwd -P 2>/dev/null || pwd)"
OFFLINE_MODE="${EVE_OFFLINE_MODE:-false}"
OFFLINE_ROOT="${EVE_OFFLINE_ROOT:-}"

DB_NAME="eve_manager_db"
DB_USER="eve_manager"
DB_PASS="$(generate_secret 20 alnum)"
SESSION_SECRET="$(generate_secret 64 hex)"
SERVER_PASSWORD_KEY="$(generate_fernet_key)"
EVE_BACKUP_KEY="$(generate_fernet_key)"
ADMIN_USERNAME_DEFAULT="admin"
ADMIN_USERNAME="$ADMIN_USERNAME_DEFAULT"
ADMIN_PASS="$(generate_secret 12 alnum)"
DB_TYPE="postgres"      # default recommendation; set by ask_database_type()
DATABASE_URL=""         # set by setup_postgresql_for_install() when DB_TYPE=postgres

reset_admin_defaults() {
    ADMIN_USERNAME="$ADMIN_USERNAME_DEFAULT"
    ADMIN_PASS="$(generate_secret 12 alnum)"
}

# Keep only the most recent N app-dir backups (${APP_DIR}.bak.<epoch>). Each
# update copies the old install aside; without pruning these pile up (~0.9 GB
# each) and fill the disk. Call right after a new backup is created.
prune_app_backups() {
    local keep="${1:-2}"
    local i=0 d
    while IFS= read -r d; do
        [ -z "$d" ] && continue
        i=$((i + 1))
        [ "$i" -le "$keep" ] && continue
        if rm -rf -- "$d" 2>/dev/null; then
            print_warning "Pruned old backup: $d"
        fi
    done < <(ls -1dt "${APP_DIR}".bak.* 2>/dev/null)
}

# ----------------------- Prerequisites ----------------------
require_root() {
    if [ "${EUID}" -ne 0 ]; then
        print_error "Run this installer as root or with sudo"
        exit 1
    fi
}

ask_domain() {
    if [ -z "$DOMAIN" ]; then
        read -rp "Enter your domain or server IP (e.g. panel.example.com): " DOMAIN
    fi
    if [ -z "$DOMAIN" ]; then
        print_error "Domain/IP is required"
        exit 1
    fi
}

prompt_admin_credentials() {
    print_header "Super Admin Credentials"
    read -rp "Enter super admin username [${ADMIN_USERNAME_DEFAULT}]: " input_username
    if [ -n "${input_username}" ]; then
        ADMIN_USERNAME="${input_username}"
    fi

    while true; do
        read -rsp "Enter password for ${ADMIN_USERNAME} (leave empty for generated): " pass1
        echo
        if [ -z "$pass1" ]; then
            print_warning "Using generated password: ${ADMIN_PASS}"
            break
        fi
        read -rsp "Confirm password: " pass2
        echo
        if [ "$pass1" != "$pass2" ]; then
            print_error "Passwords do not match. Try again."
            continue
        fi
        if [ -z "$pass1" ]; then
            print_error "Password cannot be empty."
            continue
        fi
        ADMIN_PASS="$pass1"
        break
    done
}

ask_database_type() {
    echo
    print_header "Database Selection"
    echo
    echo -e "  ${GREEN}1) PostgreSQL${NC}  ${YELLOW}← Recommended by Eve${NC}"
    echo    "     ✅ Handles concurrent users and high traffic without locking"
    echo    "     ✅ Safe for production — supports multiple resellers simultaneously"
    echo    "     ✅ Advanced backup, point-in-time recovery & monitoring tools"
    echo    "     ✅ Better performance as data grows over time"
    echo    "     ✅ Future-proof: supports read replicas and connection pooling"
    echo    "     ⚠  Requires installing PostgreSQL server on this machine"
    echo
    echo -e "  ${BLUE}2) SQLite${NC}"
    echo    "     ✅ Zero configuration — works immediately out of the box"
    echo    "     ✅ Lightweight, no separate database process needed"
    echo    "     ✅ Fine for testing or a small single-user setup"
    echo    "     ⚠  Can lock under concurrent writes (multiple resellers)"
    echo    "     ⚠  Not recommended for production with heavy traffic"
    echo
    echo -e "  ${YELLOW}💡 Our recommendation: PostgreSQL — more reliable and scalable for production.${NC}"
    echo    "     You can always migrate later via the installer menu (option 7)."
    echo
    read -rp "  Use PostgreSQL? [Y/n]: " _db_choice
    _db_choice="${_db_choice:-Y}"
    if [[ "$_db_choice" =~ ^[Yy]$ ]]; then
        DB_TYPE="postgres"
        print_success "PostgreSQL selected ✓"
    else
        DB_TYPE="sqlite"
        print_warning "SQLite selected — suitable for testing / single-user only"
    fi
    echo
}

ask_install_source() {
    echo
    print_header "Application Source"
    echo
    echo -e "  ${GREEN}1) GitHub${NC}  ${YELLOW}← Recommended (latest version)${NC}"
    echo    "     ✅ Always downloads the latest stable version"
    echo    "     ✅ Automatically resolves all dependencies"
    echo    "     ⚠  Requires internet connection"
    echo
    echo -e "  ${BLUE}2) ZIP File${NC}  ${YELLOW}(Offline / Cached)${NC}"
    echo    "     ✅ Works without internet connection"
    echo    "     ✅ Fast local installation from pre-downloaded ZIP"
    echo    "     ✅ Optional: include wheels/ folder for fully offline pip install"
    echo    "     ℹ  Upload ZIP via SCP/SFTP first"
    echo
    read -rp "  Install from GitHub or ZIP? [1/2] [default: 1]: " _source_choice
    _source_choice="${_source_choice:-1}"
    
    if [ "$_source_choice" = "2" ]; then
        INSTALL_SOURCE="zip"
        print_success "ZIP source selected"
    else
        INSTALL_SOURCE="github"
        print_success "GitHub source selected"
    fi
    echo
}


setup_postgresql_for_install() {
    print_header "Installing & Configuring PostgreSQL"
    if ! is_offline_mode; then
        wait_for_apt
        apt-get install -y postgresql postgresql-contrib libpq-dev
    else
        print_warning "Offline mode: PostgreSQL must already be installed from the apt bundle"
    fi

    # Detect installed PostgreSQL version (e.g. 14, 15, 16)
    local PG_VER=""
    PG_VER="$(ls /usr/lib/postgresql/ 2>/dev/null | sort -V | tail -1 || true)"
    [ -z "$PG_VER" ] && PG_VER="14"

    # After offline dpkg install, the post-install cluster creation often fails
    # because the `postgres` user was just created and getpwuid() returns undef.
    # We detect this and create the cluster ourselves.
    if ! pg_lsclusters -h 2>/dev/null | grep -q 'main'; then
        print_warning "PostgreSQL cluster not found — creating cluster ${PG_VER}/main ..."
        # Run as root; pg_createcluster will switch to the postgres user internally
        pg_createcluster "$PG_VER" main --start 2>&1 | tail -5 || true
    fi

    # Ensure service is enabled and started
    systemctl enable postgresql >/dev/null 2>&1 || true
    systemctl start  postgresql 2>&1 || true

    # Wait up to 30 s for PostgreSQL to accept connections
    print_warning "Waiting for PostgreSQL to be ready..."
    local _attempts=0
    until sudo -u postgres psql -c "SELECT 1" >/dev/null 2>&1; do
        _attempts=$((_attempts + 1))
        if [ $_attempts -ge 15 ]; then
            print_error "PostgreSQL is not responding after 30 s"
            print_warning "Manual fix: pg_createcluster ${PG_VER} main --start"
            return 1
        fi
        sleep 2
    done
    print_success "PostgreSQL is accepting connections"

    # Regenerate a fresh password for this install
    DB_PASS="$(generate_secret 20 alnum)"

    print_warning "Creating database '${DB_NAME}' and user '${DB_USER}'..."
    sudo -u postgres psql -c "CREATE DATABASE ${DB_NAME};"                                                                    || true
    sudo -u postgres psql -c "CREATE USER ${DB_USER} WITH PASSWORD '${DB_PASS}';"                                            || true
    sudo -u postgres psql -c "ALTER  USER ${DB_USER} WITH PASSWORD '${DB_PASS}';"                                            || true
    sudo -u postgres psql -c "GRANT ALL PRIVILEGES ON DATABASE ${DB_NAME} TO ${DB_USER};"                                    || true
    sudo -u postgres psql -c "ALTER DATABASE ${DB_NAME} OWNER TO ${DB_USER};"                                                || true
    sudo -u postgres psql -d "${DB_NAME}" -c "ALTER SCHEMA public OWNER TO ${DB_USER};"                                      || true
    sudo -u postgres psql -d "${DB_NAME}" -c "GRANT USAGE, CREATE ON SCHEMA public TO ${DB_USER};"                          || true
    sudo -u postgres psql -d "${DB_NAME}" -c "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES    TO ${DB_USER};" || true
    sudo -u postgres psql -d "${DB_NAME}" -c "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO ${DB_USER};" || true

    DATABASE_URL="postgresql://${DB_USER}:${DB_PASS}@localhost/${DB_NAME}"
    print_success "PostgreSQL ready: ${DB_NAME}"
}

detect_os() {
    if [ -f /etc/os-release ]; then
        . /etc/os-release
        if [[ "$ID" != "ubuntu" ]]; then
            print_warning "Script optimized for Ubuntu, detected $PRETTY_NAME"
        else
            print_success "Detected $PRETTY_NAME"
        fi
    else
        print_error "Cannot detect operating system"
        exit 1
    fi
}

ensure_python_pkg() {
    if command -v "python${PYTHON_VERSION}" >/dev/null 2>&1; then
        return
    fi
    print_warning "python${PYTHON_VERSION} not found, installing..."
    export DEBIAN_FRONTEND=noninteractive
    wait_for_apt
    apt-get update -qq
    apt-get install -y software-properties-common gnupg ca-certificates curl lsb-release ubuntu-keyring
    add-apt-repository universe -y
    rm -f /etc/apt/sources.list.d/deadsnakes-ubuntu-ppa-*.list
    if ! add-apt-repository -y ppa:deadsnakes/ppa; then
        print_warning "Standard PPA add failed, switching to manual method..."
    fi
    apt-get update
    if ! apt-cache show "python${PYTHON_VERSION}" >/dev/null 2>&1; then
        print_warning "Package python${PYTHON_VERSION} not found in PPA. Forcing manual entry..."
        echo "deb http://ppa.launchpad.net/deadsnakes/ppa/ubuntu $(lsb_release -cs) main" > /etc/apt/sources.list.d/deadsnakes-manual.list
        apt-key adv --keyserver keyserver.ubuntu.com --recv-keys F23C5A6CF475977595C89F51BA6932366A755776
        apt-get update
    fi
    print_warning "Installing Python ${PYTHON_VERSION}..."
    if ! apt-get install -y "python${PYTHON_VERSION}" "python${PYTHON_VERSION}-venv" "python${PYTHON_VERSION}-dev"; then
        print_warning "Failed to install ${PYTHON_VERSION}. Trying Python 3.10 as fallback..."
        PYTHON_VERSION="3.10"
        if ! apt-get install -y "python${PYTHON_VERSION}" "python${PYTHON_VERSION}-venv" "python${PYTHON_VERSION}-dev"; then
            print_error "Failed to install Python automatically. Please install python3.11 manually."
            exit 1
        fi
    fi
}

# -------------------- APT Lock Helper -------------------
wait_for_apt() {
    local waited=0
    while fuser /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/cache/apt/archives/lock >/dev/null 2>&1; do
        if [ $waited -eq 0 ]; then
            print_warning "Another package manager is running, waiting..."
        fi
        sleep 5
        waited=$((waited + 5))
        if [ $waited -ge 300 ]; then
            print_warning "Waited 5 minutes — force-killing stuck dpkg lock..."
            kill "$(fuser /var/lib/dpkg/lock-frontend 2>/dev/null)" 2>/dev/null || true
            rm -f /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/cache/apt/archives/lock
            dpkg --configure -a 2>/dev/null || true
            break
        fi
    done
    # Fix corrupt dpkg updates if any
    if ls /var/lib/dpkg/updates/*.dpkg-new >/dev/null 2>&1 || \
       grep -rlq '#padding' /var/lib/dpkg/updates/ 2>/dev/null; then
        print_warning "Corrupt dpkg update files detected — cleaning..."
        rm -f /var/lib/dpkg/updates/*
        dpkg --configure -a 2>/dev/null || true
    fi
}

# ──────────────────────────────────────────────────────────────
# Offline mode helpers
# ──────────────────────────────────────────────────────────────

is_offline_mode() {
    [ "${OFFLINE_MODE}" = "true" ] || [ "${OFFLINE_MODE}" = "1" ]
}

# Fast (<=~5s) internet check against a package index. Returns 0 if reachable.
# Used to AVOID multi-minute pip hangs on air-gapped servers.
_have_internet() {
    if command -v curl >/dev/null 2>&1; then
        timeout 4 curl -sfI https://pypi.org/simple/ >/dev/null 2>&1 && return 0
        timeout 4 curl -sfI https://mirrors.aliyun.com/pypi/simple/ >/dev/null 2>&1 && return 0
        return 1
    fi
    # No curl: try a quick TCP check to PyPI:443
    timeout 4 bash -c 'exec 3<>/dev/tcp/pypi.org/443' >/dev/null 2>&1 && return 0
    return 1
}

get_os_codename() {
    local codename=""
    if [ -f /etc/os-release ]; then
        . /etc/os-release
        codename="${VERSION_CODENAME:-}"
        [ -z "$codename" ] && codename="${UBUNTU_CODENAME:-}"
    fi
    if [ -z "$codename" ] && command -v lsb_release >/dev/null 2>&1; then
        codename="$(lsb_release -cs 2>/dev/null || true)"
    fi
    echo "$codename"
}

resolve_offline_root() {
    local candidates=()
    [ -n "${OFFLINE_ROOT:-}" ] && candidates+=("$OFFLINE_ROOT")
    candidates+=("$SCRIPT_DIR/offline" "$PWD/offline" "$APP_DIR/offline")

    for candidate in "${candidates[@]}"; do
        if [ -d "$candidate" ]; then
            OFFLINE_ROOT="$(cd "$candidate" && pwd -P)"
            print_success "Offline bundle found: $OFFLINE_ROOT"
            return 0
        fi
    done

    print_warning "Offline bundle folder not found automatically."
    read -rp "  Enter full path to offline/ folder (from the extracted bundle): " OFFLINE_ROOT
    OFFLINE_ROOT="${OFFLINE_ROOT// /}"
    if [ -z "$OFFLINE_ROOT" ] || [ ! -d "$OFFLINE_ROOT" ]; then
        print_error "Offline bundle not found: ${OFFLINE_ROOT:-<none>}"
        print_error "Extract the offline bundle first and run setup.sh from inside it."
        return 1
    fi
    OFFLINE_ROOT="$(cd "$OFFLINE_ROOT" && pwd -P)"
    print_success "Offline bundle: $OFFLINE_ROOT"
}

offline_deb_dir() {
    local codename arch
    codename="$(get_os_codename)"
    arch="$(dpkg --print-architecture 2>/dev/null || echo amd64)"
    for dir in \
        "$OFFLINE_ROOT/apt/${codename}-${arch}" \
        "$OFFLINE_ROOT/apt/${codename}" \
        "$OFFLINE_ROOT/apt/ubuntu-${codename}-${arch}"; do
        if [ -d "$dir" ] && ls "$dir"/*.deb >/dev/null 2>&1; then
            echo "$dir"
            return 0
        fi
    done
    # Fall back to any single available apt bundle
    if [ -d "$OFFLINE_ROOT/apt" ]; then
        local match
        match="$(find "$OFFLINE_ROOT/apt" -maxdepth 1 -mindepth 1 -type d -name "*-${arch}" 2>/dev/null | sort | head -1 || true)"
        if [ -n "$match" ] && ls "$match"/*.deb >/dev/null 2>&1; then
            print_warning "Expected apt bundle for '${codename}-${arch}', using: $(basename "$match")"
            echo "$match"
            return 0
        fi
    fi
    return 1
}

install_offline_apt_dependencies() {
    print_header "Installing Offline System Packages"
    resolve_offline_root

    local arch codename deb_dir
    arch="$(dpkg --print-architecture 2>/dev/null || echo amd64)"
    codename="$(get_os_codename)"
    if [ "$arch" != "amd64" ]; then
        print_error "Offline bundle supports amd64 only; detected: $arch"
        return 1
    fi

    deb_dir="$(offline_deb_dir 2>/dev/null || true)"
    if [ -z "$deb_dir" ] || ! ls "$deb_dir"/*.deb >/dev/null 2>&1; then
        print_error "No .deb packages found for Ubuntu ${codename:-unknown} / $arch"
        echo "  Expected: $OFFLINE_ROOT/apt/${codename}-${arch}/*.deb"
        [ -d "$OFFLINE_ROOT/apt" ] && find "$OFFLINE_ROOT/apt" -maxdepth 1 -mindepth 1 -type d -printf '    available: %f\n' 2>/dev/null | sort || true
        echo "  Rebuild the bundle on an online machine: bash prepare-offline-bundle.sh ."
        return 1
    fi

    local deb_count
    deb_count="$(find "$deb_dir" -name '*.deb' | wc -l)"
    print_warning "Installing $deb_count .deb files from $deb_dir (fully offline via dpkg)"
    export DEBIAN_FRONTEND=noninteractive
    wait_for_apt

    # Two-pass dpkg install handles circular/ordering issues without going online.
    dpkg -i --force-depends --force-confnew --force-overwrite "$deb_dir"/*.deb 2>&1 | \
        grep -v '^(Selecting\|Preparing\|Unpacking\|Setting\|Processing\|update-alter)' || true
    dpkg --configure -a 2>&1 || true

    print_warning "Resolving deferred package configuration (pass 2)..."
    dpkg -i --force-depends --force-confnew --force-overwrite "$deb_dir"/*.deb 2>&1 | \
        grep -v '^(Selecting\|Preparing\|Unpacking\|Setting\|Processing\|update-alter)' || true
    dpkg --configure -a 2>&1 || true

    # Enable & start Redis if it came in the offline bundle (shared cache).
    enable_redis_if_present

    if dpkg -s nginx >/dev/null 2>&1; then
        print_success "System packages installed (nginx ready)"
        return 0
    fi

    print_error "Offline apt install failed — nginx not found after install"
    print_warning "Rebuild the bundle: bash prepare-offline-bundle.sh --profile profile.txt ."
    return 1
}

enable_redis_if_present() {
    # Enable + start redis-server if it is installed (online or offline path).
    if dpkg -s redis-server >/dev/null 2>&1 || command -v redis-server >/dev/null 2>&1; then
        systemctl enable redis-server >/dev/null 2>&1 || true
        systemctl restart redis-server >/dev/null 2>&1 || true
        if systemctl is-active --quiet redis-server 2>/dev/null; then
            print_success "Redis running (localhost:6379)"
        else
            print_warning "Redis installed but not active — app will fall back to per-worker cache."
        fi
    else
        print_warning "Redis not installed — app will use per-worker in-memory cache (still works)."
    fi
}

install_offline_python_runtime() {
    resolve_offline_root

    local runtime_dir="$APP_DIR/.python/runtime"
    local py_bin
    py_bin="$(find "$runtime_dir" -path '*/bin/python3.11' -type f 2>/dev/null | head -1 || true)"
    if [ -n "$py_bin" ]; then
        OFFLINE_PY_BIN="$py_bin"
        return 0
    fi

    local archive=""
    for candidate in \
        "$SCRIPT_DIR/offline/python/python-3.11-linux-x86_64.tar.gz" \
        "$OFFLINE_ROOT/python/python-3.11-linux-x86_64.tar.gz" \
        "$APP_DIR/offline/python/python-3.11-linux-x86_64.tar.gz"; do
        if [ -f "$candidate" ]; then
            archive="$candidate"
            break
        fi
    done

    if [ -z "$archive" ]; then
        print_error "Bundled Python 3.11 runtime not found"
        echo "  Expected: offline/python/python-3.11-linux-x86_64.tar.gz"
        echo "  Rebuild the bundle: bash prepare-offline-bundle.sh ."
        return 1
    fi

    print_warning "Extracting bundled Python 3.11 runtime..."
    rm -rf "$runtime_dir"
    mkdir -p "$runtime_dir"
    tar -xzf "$archive" -C "$runtime_dir" --strip-components=1
    py_bin="$(find "$runtime_dir" -path '*/bin/python3.11' -type f 2>/dev/null | head -1 || true)"
    if [ -z "$py_bin" ]; then
        print_error "Bundled Python runtime is invalid (python3.11 binary not found)"
        return 1
    fi
    chown -R "$APP_USER:$APP_USER" "$APP_DIR/.python"
    OFFLINE_PY_BIN="$py_bin"
    print_success "Python 3.11 runtime extracted: $py_bin"
}

clone_or_update_repo_from_local_bundle() {
    print_header "Step 6: Copy application from offline bundle"

    local SOURCE_DIR="$SCRIPT_DIR"
    if [ ! -f "$SOURCE_DIR/app.py" ]; then
        SOURCE_DIR="$(cd "$OFFLINE_ROOT/.." >/dev/null 2>&1 && pwd -P || true)"
    fi

    if [ -z "$SOURCE_DIR" ] || [ ! -f "$SOURCE_DIR/app.py" ]; then
        print_warning "Cannot find app.py in bundle directory; falling back to ZIP extraction."
        clone_or_update_repo_from_zip
        return
    fi

    if [ -d "$APP_DIR" ] && [ "$(ls -A "$APP_DIR" 2>/dev/null)" ]; then
        print_warning "Backing up $APP_DIR ..."
        mv "$APP_DIR" "${APP_DIR}.bak.$(date +%s)"
        prune_app_backups 2
    fi

    mkdir -p "$APP_DIR"
    if command -v rsync >/dev/null 2>&1; then
        rsync -a \
            --exclude='.git/' --exclude='.venv/' --exclude='venv/' \
            --exclude='env/' --exclude='__pycache__/' \
            --exclude='instance/' --exclude='.env' \
            "$SOURCE_DIR/" "$APP_DIR/"
    else
        cp -r "$SOURCE_DIR"/* "$APP_DIR/" 2>/dev/null || true
        cp -r "$SOURCE_DIR"/.[!.]* "$APP_DIR/" 2>/dev/null || true
        rm -rf "$APP_DIR/.git" "$APP_DIR/.venv" "$APP_DIR/venv" "$APP_DIR/__pycache__"
    fi
    chown -R "$APP_USER:$APP_USER" "$APP_DIR"
    print_success "Source code copied from offline bundle"
}

# -------------------- Installation Steps -------------------
update_system() {
    print_header "Step 1: Update system"
    wait_for_apt
    apt-get update -qq
    print_success "Packages list updated"
}

install_dependencies() {
    print_header "Step 2: Install dependencies"
    if is_offline_mode; then
        install_offline_apt_dependencies
        return
    fi
    wait_for_apt
    apt-get install -y -qq \
        python3-pip \
        git \
        curl \
        wget \
        unzip \
        rsync \
        nginx \
        build-essential \
        supervisor \
        ufw \
        openssl \
        certbot \
        python3-certbot-nginx \
        postgresql-client \
        redis-server \
        libmagic1
    enable_redis_if_present
    print_success "Dependencies installed"
}

create_app_user() {
    print_header "Step 3: Create service account"
    if id "$APP_USER" >/dev/null 2>&1; then
        print_warning "User $APP_USER already exists"
    else
        useradd --system --shell /bin/bash --home "$APP_DIR" "$APP_USER"
        print_success "Created user $APP_USER"
    fi
}

prepare_directories() {
    print_header "Step 4: Prepare directories"
    mkdir -p "$APP_DIR" "$LOG_DIR" "$APP_DIR/instance"
    chown -R "$APP_USER:$APP_USER" "$APP_DIR" "$LOG_DIR"
    chmod 750 "$APP_DIR"
    print_success "Directories ready"
}

clone_or_update_repo_from_zip() {
    print_header "Step 6: Extract application from ZIP"
    
    local ZIP_PATH="${1:-}"
    
    # Auto-detect ZIP in common locations if not provided
    if [ -z "$ZIP_PATH" ]; then
        for _f in "/root/eve-install.zip" "/root/eve.zip" "$HOME/eve-install.zip" "$HOME/eve.zip" "/tmp/eve-install.zip" "/tmp/eve.zip"; do
            if [ -f "$_f" ]; then
                ZIP_PATH="$_f"
                print_success "Auto-detected ZIP: $ZIP_PATH"
                break
            fi
        done
    fi

    if [ -z "$ZIP_PATH" ]; then
        ZIP_PATH=$(find /root /tmp -maxdepth 1 -name "eve*.zip" 2>/dev/null | sort | head -1 || true)
        if [ -n "$ZIP_PATH" ]; then
            print_success "Found ZIP: $ZIP_PATH"
        fi
    fi

    if [ -z "$ZIP_PATH" ]; then
        read -rp "  Enter full path to ZIP file: " ZIP_PATH
        ZIP_PATH="${ZIP_PATH// /}"
    fi

    if [ -z "$ZIP_PATH" ] || [ ! -f "$ZIP_PATH" ]; then
        print_error "ZIP not found: ${ZIP_PATH:-<none>}"
        echo
        echo -e "  ${DIM}How to upload:   scp eve-install.zip root@YOUR_SERVER:/root/${NC}"
        echo
        return 1
    fi

    if ! command -v unzip >/dev/null 2>&1; then
        print_warning "unzip not installed — installing..."
        apt-get install -y -qq unzip
    fi

    local TMPDIR
    TMPDIR=$(mktemp -d /tmp/eve-install-XXXXXX)
    print_warning "Extracting $ZIP_PATH ..."
    if ! unzip -q "$ZIP_PATH" -d "$TMPDIR"; then
        print_error "Failed to extract ZIP"
        rm -rf "$TMPDIR"
        return 1
    fi

    # GitHub source ZIPs contain one sub-folder (e.g. eve-xui-manager-main/)
    local EXTRACT_ROOT="$TMPDIR"
    local _subdirs
    _subdirs=$(find "$TMPDIR" -maxdepth 1 -mindepth 1 -type d | wc -l)
    if [ "$_subdirs" -eq 1 ]; then
        EXTRACT_ROOT=$(find "$TMPDIR" -maxdepth 1 -mindepth 1 -type d | head -1)
    fi

    if [ ! -f "$EXTRACT_ROOT/app.py" ]; then
        print_error "Invalid ZIP — app.py not found inside archive"
        rm -rf "$TMPDIR"
        return 1
    fi

    # Backup if directory exists
    if [ -d "$APP_DIR" ] && [ "$(ls -A $APP_DIR)" ]; then
        print_warning "Directory $APP_DIR exists. Backing up..."
        mv "$APP_DIR" "${APP_DIR}.bak.$(date +%s)"
        prune_app_backups 2
    fi

    mkdir -p "$APP_DIR"
    chown "$APP_USER:$APP_USER" "$APP_DIR"
    
    print_warning "Extracting files to $APP_DIR ..."
    cp -r "$EXTRACT_ROOT"/* "$APP_DIR/" 2>/dev/null || true
    cp -r "$EXTRACT_ROOT"/.[^.]* "$APP_DIR/" 2>/dev/null || true
    
    # Verify wheels folder was copied
    if [ -d "$EXTRACT_ROOT/wheels" ]; then
        print_warning "Wheels folder detected, ensuring it's copied..."
        if [ -d "$APP_DIR/wheels" ]; then
            WHEELS_COUNT=$(find "$APP_DIR/wheels" -type f 2>/dev/null | wc -l)
            print_success "Copied $WHEELS_COUNT files from wheels/"
        fi
    fi
    
    chown -R "$APP_USER:$APP_USER" "$APP_DIR"
    
    rm -rf "$TMPDIR"
    print_success "Source code extracted from ZIP"
}

GIT_AUTH_DIR=""

cleanup_git_auth() {
    if [ -n "${GIT_AUTH_DIR:-}" ] && [ -d "$GIT_AUTH_DIR" ]; then
        rm -rf -- "$GIT_AUTH_DIR"
    fi
    GIT_AUTH_DIR=""
}

import_legacy_remote_auth() {
    # Older installs may have been cloned with https://user:token@github.com/...
    # Migrate that credential once, then clone_or_update_repo sanitizes origin.
    [ -z "$GITHUB_TOKEN" ] || return 0
    [ -d "$APP_DIR/.git" ] || return 0
    local old_url authority userinfo
    old_url=$(git -C "$APP_DIR" remote get-url origin 2>/dev/null || true)
    case "$old_url" in
        https://*:*@*)
            authority=${old_url#https://}
            userinfo=${authority%%@*}
            GIT_USERNAME=${userinfo%%:*}
            GITHUB_TOKEN=${userinfo#*:}
            ;;
    esac
}

prepare_git_auth() {
    cleanup_git_auth
    # An install-time token is saved once with root-only permissions so the
    # interactive `eve` update menu never asks for credentials again.
    if [ -n "$GITHUB_TOKEN" ]; then
        mkdir -p /etc/eve-manager
        chmod 700 /etc/eve-manager
        printf '%s' "$GITHUB_TOKEN" > "$GIT_TOKEN_FILE"
        printf '%s' "$GIT_USERNAME" > "$GIT_USERNAME_FILE"
        chmod 600 "$GIT_TOKEN_FILE" "$GIT_USERNAME_FILE"
    elif [ -r "$GIT_TOKEN_FILE" ]; then
        GITHUB_TOKEN=$(cat "$GIT_TOKEN_FILE")
        if [ -r "$GIT_USERNAME_FILE" ]; then
            GIT_USERNAME=$(cat "$GIT_USERNAME_FILE")
        fi
    fi
    [ -n "$GITHUB_TOKEN" ] || return 0

    # Keep credentials out of the remote URL, command line and final install.
    GIT_AUTH_DIR=$(mktemp -d /tmp/eve-git-auth-XXXXXX)
    printf '%s' "$GIT_USERNAME" > "$GIT_AUTH_DIR/username"
    printf '%s' "$GITHUB_TOKEN" > "$GIT_AUTH_DIR/token"
    cat > "$GIT_AUTH_DIR/askpass.sh" <<'ASKPASS'
#!/usr/bin/env bash
case "${1:-}" in
    *Username*) cat "$(dirname "$0")/username" ;;
    *)          cat "$(dirname "$0")/token" ;;
esac
ASKPASS
    chmod 700 "$GIT_AUTH_DIR" "$GIT_AUTH_DIR/askpass.sh"
    chmod 600 "$GIT_AUTH_DIR/username" "$GIT_AUTH_DIR/token"
}

git_for_update() {
    local timeout_seconds="${1:-0}"
    shift || true
    # Git is an installer concern, not an application-runtime concern. Running
    # it as root reuses credentials from the original installation and avoids
    # the old root-vs-evemgr credential split that broke menu updates.
    local -a cmd=(env GIT_TERMINAL_PROMPT=0)
    if [ -n "${GIT_AUTH_DIR:-}" ]; then
        cmd+=(GIT_ASKPASS="$GIT_AUTH_DIR/askpass.sh")
    fi
    cmd+=(git "$@")
    if [ "$timeout_seconds" -gt 0 ] && command -v timeout >/dev/null 2>&1; then
        timeout "$timeout_seconds" "${cmd[@]}"
    else
        "${cmd[@]}"
    fi
}

print_git_fetch_help() {
    echo "Troubleshooting:"
    echo "  - Private GitHub repo: export EVE_GITHUB_TOKEN=<fine-grained-token-with-Contents-read>"
    echo "  - SSH deploy key: EVE_REPO_URL=git@github.com:aibedini/eve.git bash setup.sh"
    echo "  - Mirror: EVE_REPO_URL=<mirror-url> bash setup.sh"
    echo "  - Connectivity: curl -I https://github.com"
}

resolve_update_target() {
    # Resolve only a branch, semantic version, tag, or commit SHA. The value is
    # passed as a Git argument (never eval'd), so browser-triggered restores do
    # not become shell injection points.
    local requested="${EVE_UPDATE_REF:-main}"
    local candidate resolved normalized pattern candidates commit
    requested="${requested//[$'\r\n ']/}"
    if [ "$requested" = "latest" ]; then
        local release_tag
        release_tag=$(git_for_update 0 -C "$APP_DIR" tag --list 'v[0-9]*' --sort=-version:refname \
            | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -n 1 || true)
        if [ -n "$release_tag" ]; then
            echo "refs/tags/$release_tag"
            return 0
        fi
        print_error "No release tag found in the fetched repository." >&2
        return 1
    fi
    [ "$requested" = "main" ] && { echo "origin/main"; return 0; }
    if [[ "$requested" == v.* ]]; then
        requested="v${requested#v.}"
    fi

    # A full or abbreviated SHA is a valid immutable restore target.
    if [[ "$requested" =~ ^[0-9a-fA-F]{7,40}$ ]]; then
        resolved=$(git_for_update 0 -C "$APP_DIR" rev-parse --verify \
            "$requested^{commit}" 2>/dev/null || true)
        [ -n "$resolved" ] && { echo "$resolved"; return 0; }
    fi

    # Prefer a real tag when one exists (including the common v-prefixed form).
    for candidate in "$requested" "v${requested#v}"; do
        resolved=$(git_for_update 0 -C "$APP_DIR" rev-parse --verify \
            "refs/tags/$candidate^{commit}" 2>/dev/null || true)
        [ -n "$resolved" ] && { echo "$resolved"; return 0; }
    done

    # Patch versions in this project are recorded in APP_VERSION but are not
    # necessarily Git tags. Find the commit that introduced the requested
    # version so v2.5.86 (for example) remains restorable.
    normalized="${requested#v}"
    if [[ "$normalized" =~ ^[0-9]+\.[0-9]+\.[0-9]+([-+][0-9A-Za-z.-]+)?$ ]]; then
        pattern="^APP_VERSION[[:space:]]*=[[:space:]]*[\"']${normalized//./\\.}[\"']"
        candidates=$(git_for_update 0 -C "$APP_DIR" log --all --format='%H' \
            -G "$pattern" -- app.py 2>/dev/null || true)
        while IFS= read -r commit; do
            [ -n "$commit" ] || continue
            if git_for_update 0 -C "$APP_DIR" show "$commit:app.py" 2>/dev/null \
                    | grep -Eq "$pattern"; then
                echo "$commit"
                return 0
            fi
        done <<< "$candidates"
    fi

    print_error "Requested update ref '$requested' was not found. Use a listed version, tag, or commit SHA." >&2
    return 1
}

clone_or_update_repo() {
    print_header "Step 6: Fetch application"
    import_legacy_remote_auth
    prepare_git_auth
    trap cleanup_git_auth EXIT
    git config --global --add safe.directory "$APP_DIR" || true
    chown -R "$APP_USER:$APP_USER" "$APP_DIR"
    if [ -d "$APP_DIR/.git" ]; then
        print_warning "Repository exists, pulling latest changes"
        # Apply mirrors/SSH overrides during upgrades too, not only first clone.
        git_for_update 0 -C "$APP_DIR" remote set-url origin "$REPO_URL"
        if ! git_for_update 240 -C "$APP_DIR" fetch --all --prune --tags --progress; then
            print_error "git fetch failed or timed out (240s)"
            print_git_fetch_help
            exit 1
        fi
        local update_target
        update_target=$(resolve_update_target) || return 1
        print_warning "Selecting application ref: ${EVE_UPDATE_REF:-main}"
        git_for_update 0 -C "$APP_DIR" reset --hard "$update_target"
    elif [ -d "$APP_DIR" ] && [ "$(ls -A "$APP_DIR")" ]; then
        print_warning "Directory $APP_DIR exists but is not a git repo. Backing up..."
        mv "$APP_DIR" "${APP_DIR}.bak.$(date +%s)"
        prune_app_backups 2
        mkdir -p "$APP_DIR"
        chown "$APP_USER:$APP_USER" "$APP_DIR"
        git_for_update 240 clone "$REPO_URL" "$APP_DIR"
    else
        mkdir -p "$APP_DIR"
        chown "$APP_USER:$APP_USER" "$APP_DIR"
        git_for_update 240 clone "$REPO_URL" "$APP_DIR"
    fi
    chown -R "$APP_USER:$APP_USER" "$APP_DIR"
    cleanup_git_auth
    trap - EXIT
    print_success "Source code synced"
}

run_migrations() {
    print_header "Running Database Initialization & Migrations"
    local migration_timeout="${EVE_MIGRATION_TIMEOUT_SECONDS:-600}"
    local migration_status=0
    local unit
    local -a active_units=()

    # Reject malformed/unreasonable overrides before passing the value to
    # coreutils timeout. Ten minutes is the normal ceiling; operators running a
    # deliberately large schema migration can raise it up to two hours.
    if ! [[ "$migration_timeout" =~ ^[0-9]+$ ]] || \
            [ "$migration_timeout" -lt 60 ] || [ "$migration_timeout" -gt 7200 ]; then
        print_warning "Invalid EVE_MIGRATION_TIMEOUT_SECONDS; using 600 seconds"
        migration_timeout=600
    fi

    if [ ! -f "$APP_DIR/panel/migrate.py" ]; then
        print_error "Migration runner not found: $APP_DIR/panel/migrate.py"
        return 1
    fi

    # PostgreSQL DDL can otherwise wait forever behind a request or background
    # transaction. Remember exactly what was running, briefly quiesce it, then
    # restore the same units after the migration attempt.
    for unit in \
        "${SERVICE_NAME}.service" \
        "${SERVICE_NAME}-background.service" \
        "${SERVICE_NAME}-telegram-egress.service" \
        "${SERVICE_NAME}-telegram-bot.service" \
        "eve-maintenance.service"; do
        if systemctl is-active --quiet "$unit" 2>/dev/null; then
            active_units+=("$unit")
        fi
    done

    if [ "${#active_units[@]}" -gt 0 ]; then
        print_warning "Pausing Eve services briefly to release database locks..."
        if ! timeout --signal=TERM --kill-after=10s 45s \
                systemctl stop "${active_units[@]}"; then
            print_warning "Graceful service stop timed out; terminating remaining Eve workers..."
            for unit in "${active_units[@]}"; do
                if systemctl is-active --quiet "$unit" 2>/dev/null; then
                    systemctl kill --kill-who=all --signal=TERM "$unit" 2>/dev/null || true
                fi
            done
            sleep 2
            for unit in "${active_units[@]}"; do
                if systemctl is-active --quiet "$unit" 2>/dev/null; then
                    print_warning "Force-stopping unresponsive unit: $unit"
                    systemctl kill --kill-who=all --signal=KILL "$unit" 2>/dev/null || true
                fi
            done
            sleep 1
        fi
    fi

    print_header "Applying Schema Updates (timeout: ${migration_timeout}s)..."
    if timeout --foreground --signal=TERM --kill-after=30s "$migration_timeout" \
            sudo -u "$APP_USER" env \
            EVE_MIGRATION_ENV_FILE="$ENV_FILE" \
            EVE_MIGRATION_APP_DIR="$APP_DIR" \
            INITIAL_ADMIN_USERNAME="$ADMIN_USERNAME" \
            INITIAL_ADMIN_PASSWORD="$ADMIN_PASS" \
            bash -c 'set -a; [ -f "$EVE_MIGRATION_ENV_FILE" ] && source "$EVE_MIGRATION_ENV_FILE" || true; set +a; source "$EVE_MIGRATION_APP_DIR/venv/bin/activate" 2>/dev/null || true; cd "$EVE_MIGRATION_APP_DIR" && export DISABLE_BACKGROUND_THREADS=true && python3 -m panel.migrate'; then
        migration_status=0
        print_success "Database migration completed"
    else
        migration_status=$?
        echo ""
        if [ "$migration_status" -eq 124 ] || [ "$migration_status" -eq 137 ]; then
            print_error "Database migration timed out after ${migration_timeout}s. Stuck processes were terminated."
        else
            print_error "Database migration failed (exit code: ${migration_status})"
        fi
    fi

    if [ "${#active_units[@]}" -gt 0 ]; then
        print_warning "Restoring services that were active before migration..."
        for unit in "${active_units[@]}"; do
            if ! systemctl start "$unit"; then
                print_warning "Could not restore $unit; inspect: systemctl status $unit --no-pager"
            fi
        done
    fi

    return "$migration_status"
}

setup_python_env() {
    print_header "Step 7: Python virtual environment"
    local PY_BIN="python${PYTHON_VERSION}"

    if is_offline_mode; then
        install_offline_python_runtime
        PY_BIN="${OFFLINE_PY_BIN:-$PY_BIN}"
    elif [ ! -x "$(command -v "$PY_BIN")" ]; then
        PY_BIN="python3"
    fi

    # Create venv
    if [ ! -d "$APP_DIR/venv" ]; then
        print_warning "Creating Python virtual environment..."
        sudo -u "$APP_USER" "$PY_BIN" -m venv "$APP_DIR/venv" || {
            print_error "Failed to create virtual environment"
            return 1
        }
    else
        print_warning "Virtual environment already exists, updating..."
    fi

    # Resolve wheels directory
    local WHEELS_DIR=""
    for _wd in \
        "$APP_DIR/offline/wheels/cp311-linux-x86_64" \
        "${OFFLINE_ROOT:-__none__}/wheels/cp311-linux-x86_64" \
        "$SCRIPT_DIR/offline/wheels/cp311-linux-x86_64" \
        "$APP_DIR/wheels"; do
        if [ -d "$_wd" ] && ls "$_wd"/*.whl >/dev/null 2>&1; then
            WHEELS_DIR="$_wd"
            break
        fi
    done
    local WHEELS_COUNT=0
    [ -n "$WHEELS_DIR" ] && WHEELS_COUNT="$(find "$WHEELS_DIR" -name '*.whl' 2>/dev/null | wc -l)"

    print_warning "Checking dependencies: requirements.lock"

    # ── OFFLINE MODE: wheels only, no internet ──────────────────
    if is_offline_mode; then
        if [ "$WHEELS_COUNT" -le 10 ]; then
            print_error "Offline wheelhouse not found or incomplete ($WHEELS_COUNT files)"
            echo "  Expected: offline/wheels/cp311-linux-x86_64/*.whl"
            echo "  Rebuild: bash prepare-offline-bundle.sh ."
            return 1
        fi
        print_success "Found $WHEELS_COUNT bundled wheels"
        print_warning "Installing Python packages from offline wheelhouse..."
        sudo -u "$APP_USER" bash -c "
            cd '$APP_DIR'
            source venv/bin/activate
            pip install --no-index --find-links='$WHEELS_DIR' pip setuptools wheel 2>&1 | tail -5
            pip install --no-index --find-links='$WHEELS_DIR' --require-hashes -r requirements.lock 2>&1 | tail -20
            pip install --no-index --find-links='$WHEELS_DIR' gunicorn psycopg2-binary 2>&1 | tail -5
        " || {
            print_error "Offline Python package installation failed"
            return 1
        }
        print_success "Python packages installed from offline wheelhouse"
    else
        # ── ONLINE MODE: try wheels first, then mirrors ─────────────
        local OFFLINE_SUCCESS=0

        if [ "$WHEELS_COUNT" -gt 10 ]; then
            print_success "Found $WHEELS_COUNT wheels — attempting offline install first"
            if sudo -u "$APP_USER" bash -c "cd '$APP_DIR' && source venv/bin/activate && \
                pip install --no-cache-dir --no-index --find-links='$WHEELS_DIR' --require-hashes -r requirements.lock 2>&1 | tail -20"; then
                print_success "Offline installation succeeded"
                OFFLINE_SUCCESS=1
            else
                print_warning "Offline install failed, trying online..."
            fi
        fi

        if [ "$OFFLINE_SUCCESS" -ne 1 ]; then
            print_warning "Attempting online install (120s timeout)..."
            if ! sudo -u "$APP_USER" bash -c "cd '$APP_DIR' && source venv/bin/activate && \
                    pip install --default-timeout=120 --retries 10 --require-hashes -r requirements.lock 2>&1 | tail -20"; then
                print_warning "PyPI failed — trying Aliyun mirror..."
                if ! sudo -u "$APP_USER" bash -c "cd '$APP_DIR' && source venv/bin/activate && \
                        pip install -i https://mirrors.aliyun.com/pypi/simple/ \
                        --default-timeout=120 --retries 10 --require-hashes -r requirements.lock 2>&1 | tail -20"; then
                    print_warning "Aliyun failed — trying Tsinghua mirror..."
                    sudo -u "$APP_USER" bash -c "cd '$APP_DIR' && source venv/bin/activate && \
                        pip install -i https://pypi.tuna.tsinghua.edu.cn/simple \
                        --default-timeout=120 --retries 10 --require-hashes -r requirements.lock 2>&1 | tail -20" || {
                        print_error "All pip install methods failed"
                        return 1
                    }
                fi
            fi
        fi

        print_warning "Installing gunicorn and psycopg2..."
        sudo -u "$APP_USER" bash -c "source '$APP_DIR/venv/bin/activate' && \
            pip install --default-timeout=120 --retries 10 gunicorn psycopg2-binary 2>&1" | tail -5 || \
            print_warning "gunicorn/psycopg2 install failed (may retry later)"
    fi

    # Verify
    local INSTALLED_PACKAGES
    INSTALLED_PACKAGES="$(sudo -u "$APP_USER" bash -c "source '$APP_DIR/venv/bin/activate' && pip list 2>/dev/null | wc -l")"
    print_success "Virtual environment configured with $INSTALLED_PACKAGES packages"

    if [ "${SKIP_DB_MIGRATIONS:-}" != "true" ]; then
        run_migrations
    else
        print_warning "Skipping migrations (will run after restore)"
    fi
}

# ── Dependency verification ─────────────────────────────────────────
# Exit 0 = every direct requirement in requirements.txt is installed at a satisfying
# version inside the venv. Exit 1 = something missing/outdated (printed to
# stderr). Exit 2 = couldn't introspect (caller should just (re)install).
verify_requirements() {
    sudo -u "$APP_USER" bash -c "cd '$APP_DIR' && source venv/bin/activate && python3 - <<'PY'
import sys
try:
    from pip._vendor.packaging.requirements import Requirement
except Exception:
    sys.exit(2)  # can't verify — let the caller install unconditionally
from importlib.metadata import version, PackageNotFoundError

missing = []
try:
    with open('requirements.txt') as fh:
        for raw in fh:
            line = raw.split('#', 1)[0].strip()
            if not line:
                continue
            try:
                req = Requirement(line)
            except Exception:
                continue
            try:
                have = version(req.name)
            except PackageNotFoundError:
                missing.append(line)
                continue
            if req.specifier and not req.specifier.contains(have, prereleases=True):
                missing.append('%s (have %s)' % (line, have))
except FileNotFoundError:
    sys.exit(0)

if missing:
    sys.stderr.write('Missing/outdated: ' + '; '.join(missing) + '\n')
    sys.exit(1)
sys.exit(0)
PY"
}

# Guarantee every requirements.lock entry is installed. Verifies first and only
# installs what's actually missing (online, with mirror fallbacks), then
# re-verifies. Lets a freshly-added dependency get picked up automatically on
# online update — no manual "pip install" needed.
ensure_requirements_satisfied() {
    print_header "Verifying Python dependencies (requirements.lock)"

    verify_requirements
    local rc=$?
    if [ "$rc" -eq 0 ]; then
        print_success "All Python requirements already satisfied"
        return 0
    fi

    if [ "$rc" -eq 2 ]; then
        print_warning "Cannot introspect installed versions — running a plain requirements install to be safe..."
    else
        print_warning "New or unsatisfied requirements detected — installing..."
    fi

    if sudo -u "$APP_USER" bash -c "cd '$APP_DIR' && source venv/bin/activate && \
            pip install --default-timeout=120 --retries 10 --require-hashes -r requirements.lock 2>&1 | tail -20"; then
        :
    elif sudo -u "$APP_USER" bash -c "cd '$APP_DIR' && source venv/bin/activate && \
            pip install -i https://mirrors.aliyun.com/pypi/simple/ \
            --default-timeout=120 --retries 10 --require-hashes -r requirements.lock 2>&1 | tail -20"; then
        :
    else
        sudo -u "$APP_USER" bash -c "cd '$APP_DIR' && source venv/bin/activate && \
            pip install -i https://pypi.tuna.tsinghua.edu.cn/simple \
            --default-timeout=120 --retries 10 --require-hashes -r requirements.lock 2>&1 | tail -20" || true
    fi

    # If we couldn't verify to begin with, trust the install we just ran.
    if [ "$rc" -eq 2 ]; then
        print_success "Requirements install completed"
        return 0
    fi

    verify_requirements
    if [ $? -eq 0 ]; then
        print_success "All Python requirements installed and verified"
        return 0
    fi

    print_error "Some requirements are still missing after install."
    print_warning "Install manually, then restart the service:"
    echo -e "  ${DIM}sudo -u ${APP_USER} bash -c 'source ${APP_DIR}/venv/bin/activate && pip install --require-hashes -r ${APP_DIR}/requirements.lock'${NC}"
    return 1
}

create_env_file() {
    print_header "Step 8: Environment variables"
    if [ -f "$ENV_FILE" ]; then
        print_warning "Existing .env detected, keeping current values"
        # Backfill required secrets without overwriting existing values
        if ! grep -q '^SESSION_SECRET=' "$ENV_FILE"; then
            echo "SESSION_SECRET=${SESSION_SECRET}" >> "$ENV_FILE"
        fi
        if ! grep -q '^SERVER_PASSWORD_KEY=' "$ENV_FILE"; then
            echo "SERVER_PASSWORD_KEY=${SERVER_PASSWORD_KEY}" >> "$ENV_FILE"
        fi
        if ! grep -q '^EVE_BACKUP_KEY=' "$ENV_FILE"; then
            echo "EVE_BACKUP_KEY=${EVE_BACKUP_KEY}" >> "$ENV_FILE"
        fi
        # Enable the shared Redis cache (safe: app falls back if Redis is down)
        if ! grep -q '^REDIS_URL=' "$ENV_FILE"; then
            echo "REDIS_URL=redis://127.0.0.1:6379/0" >> "$ENV_FILE"
        fi
        chown "$APP_USER:$APP_USER" "$ENV_FILE"
        chmod 600 "$ENV_FILE"
        print_success "Environment file updated (missing keys added)"
        return
    fi
    cat > "$ENV_FILE" <<EOF
FLASK_ENV=${ENVIRONMENT}
SESSION_SECRET=${SESSION_SECRET}
SERVER_PASSWORD_KEY=${SERVER_PASSWORD_KEY}
EVE_BACKUP_KEY=${EVE_BACKUP_KEY}
INITIAL_ADMIN_USERNAME=${ADMIN_USERNAME}
INITIAL_ADMIN_PASSWORD=${ADMIN_PASS}
API_PORT=${APP_PORT}
REDIS_URL=redis://127.0.0.1:6379/0
EOF
    # Append DATABASE_URL only when PostgreSQL was selected
    if [ -n "${DATABASE_URL:-}" ]; then
        echo "DATABASE_URL=${DATABASE_URL}" >> "$ENV_FILE"
    fi
    chown "$APP_USER:$APP_USER" "$ENV_FILE"
    chmod 600 "$ENV_FILE"
    print_success "Environment file created"
}

setup_systemd() {
    print_header "Step 9: Systemd service"
    local restart_now="${1:-true}"
    # A dedicated background process owns one large snapshot. Size only the web
    # processes here so small VPSes keep two copies total, not three or four.
    local gunicorn_workers="${GUNICORN_WORKERS:-}"
    if [ -z "$gunicorn_workers" ]; then
        local mem_kb
        mem_kb="$(awk '/^MemTotal:/{print $2}' /proc/meminfo 2>/dev/null)"
        if [ "${mem_kb:-0}" -ge 12582912 ]; then
            gunicorn_workers=3
        elif [ "${mem_kb:-0}" -ge 6291456 ]; then
            gunicorn_workers=2
        else
            gunicorn_workers=1
        fi
    fi
    cat > /etc/systemd/system/${SERVICE_NAME}.service <<EOF
[Unit]
Description=Eve X-UI Manager
After=network.target
Wants=${SERVICE_NAME}-background.service ${SERVICE_NAME}-telegram-egress.service ${SERVICE_NAME}-telegram-bot.service

[Service]
User=${APP_USER}
Group=${APP_USER}
WorkingDirectory=${APP_DIR}
Environment="PATH=${APP_DIR}/venv/bin:/usr/local/bin:/usr/bin:/bin"
EnvironmentFile=${ENV_FILE}
Environment="EVE_PROCESS_ROLE=web"
Environment="EVE_SKIP_IMPORT_MIGRATIONS=1"
# Override auto-sizing by running setup with GUNICORN_WORKERS=N.
ExecStart=${APP_DIR}/venv/bin/gunicorn --workers ${gunicorn_workers} --threads 4 --worker-class gthread --timeout 120 --graceful-timeout 30 --bind 127.0.0.1:${APP_PORT} app:app
Restart=always

[Install]
WantedBy=multi-user.target
EOF
    cat > /etc/systemd/system/${SERVICE_NAME}-background.service <<EOF
[Unit]
Description=Eve X-UI Manager Background Workers
After=network.target
PartOf=${SERVICE_NAME}.service

[Service]
User=${APP_USER}
Group=${APP_USER}
WorkingDirectory=${APP_DIR}
Environment="PATH=${APP_DIR}/venv/bin:/usr/local/bin:/usr/bin:/bin"
EnvironmentFile=${ENV_FILE}
Environment="EVE_PROCESS_ROLE=background"
Environment="EVE_SKIP_IMPORT_MIGRATIONS=1"
ExecStart=${APP_DIR}/venv/bin/python ${APP_DIR}/background_worker.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
    cat > /etc/systemd/system/${SERVICE_NAME}-telegram-egress.service <<EOF
[Unit]
Description=Eve Telegram managed Xray egress
After=network-online.target ${SERVICE_NAME}.service
Wants=network-online.target
PartOf=${SERVICE_NAME}.service
ConditionPathExists=${APP_DIR}/telegram_egress_worker.py

[Service]
User=${APP_USER}
Group=${APP_USER}
WorkingDirectory=${APP_DIR}
Environment="PATH=${APP_DIR}/venv/bin:/usr/local/bin:/usr/bin:/bin"
EnvironmentFile=${ENV_FILE}
Environment="EVE_PROCESS_ROLE=telegram-egress"
Environment="EVE_SKIP_IMPORT_MIGRATIONS=1"
ExecStart=${APP_DIR}/venv/bin/python ${APP_DIR}/telegram_egress_worker.py
Restart=always
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
ProtectSystem=strict
ReadWritePaths=${APP_DIR}/instance

[Install]
WantedBy=multi-user.target
EOF
    cat > /etc/systemd/system/${SERVICE_NAME}-telegram-bot.service <<EOF
[Unit]
Description=Eve Telegram Bot Polling Worker
After=network-online.target ${SERVICE_NAME}-telegram-egress.service
Wants=network-online.target
PartOf=${SERVICE_NAME}.service
ConditionPathExists=${APP_DIR}/telegram_bot_worker.py

[Service]
User=${APP_USER}
Group=${APP_USER}
WorkingDirectory=${APP_DIR}
Environment="PATH=${APP_DIR}/venv/bin:/usr/local/bin:/usr/bin:/bin"
EnvironmentFile=${ENV_FILE}
Environment="EVE_PROCESS_ROLE=telegram-bot"
Environment="EVE_SKIP_IMPORT_MIGRATIONS=1"
ExecStart=${APP_DIR}/venv/bin/python ${APP_DIR}/telegram_bot_worker.py
Restart=always
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
ProtectSystem=strict
ReadWritePaths=${APP_DIR}/instance

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    systemctl enable ${SERVICE_NAME}
    systemctl enable ${SERVICE_NAME}-background
    systemctl enable ${SERVICE_NAME}-telegram-egress
    systemctl enable ${SERVICE_NAME}-telegram-bot
    if [ "$restart_now" = "true" ]; then
        restart_eve_runtime_services
        print_success "Web, background, Telegram egress, and Telegram bot services started"
    else
        print_success "Web, background, Telegram egress, and Telegram bot service definitions updated"
    fi
    if ! find_xray_binary >/dev/null 2>&1; then
        print_warning "Xray runtime is not installed. Telegram managed routes will show runtime_missing."
        print_warning "Run 'eve' and choose [x], or run: eve --install-xray"
    fi
    install_maintenance_service
    install_web_update_service
    install_xray_install_service
}

restart_eve_runtime_services() {
    # Restart every runtime explicitly. `systemctl restart` on the web unit does
    # not reliably start a newly-added Wants= dependency during an update.
    systemctl restart "${SERVICE_NAME}"
    local unit
    for unit in background telegram-egress telegram-bot; do
        if ! systemctl restart "${SERVICE_NAME}-${unit}.service"; then
            print_warning "${SERVICE_NAME}-${unit}.service failed to restart"
            systemctl status "${SERVICE_NAME}-${unit}.service" --no-pager -l || true
        fi
    done
}

install_maintenance_service() {
    cat > /usr/local/sbin/eve-maintenance-root <<EOF
#!/usr/bin/env bash
set -euo pipefail
keep=2
i=0
while IFS= read -r backup; do
    [ -n "\$backup" ] || continue
    i=\$((i + 1))
    [ "\$i" -le "\$keep" ] && continue
    case "\$backup" in
        ${APP_DIR}.bak.[0-9]*) rm -rf -- "\$backup" ;;
        *) echo "Refusing unexpected backup path: \$backup" >&2; exit 1 ;;
    esac
done < <(find /opt -maxdepth 1 -type d -name '$(basename "$APP_DIR").bak.*' -printf '%T@ %p\n' 2>/dev/null | sort -rn | cut -d' ' -f2-)
EOF
    chmod 750 /usr/local/sbin/eve-maintenance-root

    cat > /etc/systemd/system/eve-maintenance.service <<EOF
[Unit]
Description=Eve resumable data maintenance
After=network.target postgresql.service
ConditionPathExists=${APP_DIR}/maintenance.py

[Service]
Type=oneshot
User=${APP_USER}
Group=${APP_USER}
WorkingDirectory=${APP_DIR}
Environment="PATH=${APP_DIR}/venv/bin:/usr/local/bin:/usr/bin:/bin"
Environment="DISABLE_BACKGROUND_THREADS=true"
EnvironmentFile=${ENV_FILE}
ExecStartPre=+/usr/local/sbin/eve-maintenance-root
ExecStart=${APP_DIR}/venv/bin/python ${APP_DIR}/maintenance.py run --skip-schema-migrations
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=7
TimeoutStartSec=infinity

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    systemctl enable eve-maintenance.service >/dev/null 2>&1 || true
}

install_web_update_service() {
    local runner_source="${EVE_LATEST_UPDATE_RUNNER:-$APP_DIR/eve_web_update_runner.sh}"
    local runner_target="/usr/local/sbin/eve-web-update-runner"
    [ -f "$runner_source" ] || runner_source="$APP_DIR/eve_web_update_runner.sh"
    [ -f "$runner_source" ] || return 0

    mkdir -p /var/lib/eve-manager/web-update
    chown root:"$APP_USER" /var/lib/eve-manager/web-update
    chmod 750 /var/lib/eve-manager/web-update

    # Atomic replacement leaves an already-running updater on its old inode.
    install -m 750 "$runner_source" "${runner_target}.new"
    chown root:root "${runner_target}.new"
    mv -f "${runner_target}.new" "$runner_target"

    cat > /etc/systemd/system/eve-web-update.service <<EOF
[Unit]
Description=Eve browser-triggered safe update
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=root
ExecStart=${runner_target}
TimeoutStartSec=infinity
Nice=5
IOSchedulingClass=best-effort
IOSchedulingPriority=6
EOF

    cat > /etc/sudoers.d/eve-web-update <<EOF
# Eve Manager: allow only starting the fixed browser-update service.
${APP_USER} ALL=(root) NOPASSWD: /bin/systemctl --no-block start eve-web-update.service
EOF
    chmod 440 /etc/sudoers.d/eve-web-update
    systemctl daemon-reload
}

install_xray_install_service() {
    cat > /etc/systemd/system/eve-xray-install.service <<EOF
[Unit]
Description=Eve browser-triggered Xray runtime installer
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=root
ExecStart=/usr/local/bin/eve --install-xray
TimeoutStartSec=infinity
Nice=5
IOSchedulingClass=best-effort
IOSchedulingPriority=6
EOF

    cat > /etc/sudoers.d/eve-xray-install <<EOF
# Eve Manager: allow only starting the fixed Xray installer service.
${APP_USER} ALL=(root) NOPASSWD: /bin/systemctl --no-block start eve-xray-install.service
EOF
    chmod 440 /etc/sudoers.d/eve-xray-install
    systemctl daemon-reload
}

show_maintenance_preflight() {
    [ -x "${APP_DIR}/venv/bin/python" ] || return 0
    [ -f "${APP_DIR}/maintenance.py" ] || return 0
    local plan
    local preflight_status=0
    print_warning "Checking post-update maintenance status (maximum 30 seconds)..."
    print_warning "Process: maintenance.py plan --skip-schema-migrations"
    if plan=$(cd "$APP_DIR" && timeout --foreground --signal=TERM --kill-after=5s 30s \
            sudo -u "$APP_USER" env DISABLE_BACKGROUND_THREADS=true \
            "${APP_DIR}/venv/bin/python" "${APP_DIR}/maintenance.py" \
            plan --skip-schema-migrations 2>&1); then
        print_success "Maintenance preflight completed"
    else
        preflight_status=$?
        if [ "$preflight_status" -eq 124 ] || [ "$preflight_status" -eq 137 ]; then
            print_warning "Maintenance preflight timed out; skipping it so the update can finish."
        else
            print_warning "Maintenance preflight failed (exit code: $preflight_status); update will continue."
        fi
        [ -n "$plan" ] && echo "$plan" | tail -10
        return 0
    fi
    if echo "$plan" | grep -q '"required": true'; then
        print_warning "One-time usage-history compaction is required."
        print_warning "It can take time on large databases; the panel may be slower or briefly unavailable."
        echo "$plan" | grep -E '"(sourceSizeBytes|diskFreeBytes|processedRows|totalRows|status)"' || true
    fi
}

start_maintenance_service() {
    install_maintenance_service
    [ "${1:-}" = "preflight-shown" ] || show_maintenance_preflight
    systemctl restart --no-block eve-maintenance.service
    print_warning "Maintenance runs safely in the background. Progress: journalctl -u eve-maintenance -f"
}

setup_nginx() {
    print_header "Step 10: Nginx configuration (with Gzip)"

    # Resolve the canonical hostname before rewriting nginx. Older releases
    # could leave the server IP in the durable file even when a real TLS
    # certificate and DNS hostname were configured from the Settings page.
    # Prefer an existing hostname, then recover one from nginx/certificates;
    # retain the IP only when no hostname evidence exists.
    if [ -z "$DOMAIN" ]; then
        if [ -r /etc/eve-manager/domain ]; then
            DOMAIN=$(tr -d '\r\n' < /etc/eve-manager/domain)
        fi
        if [ -f "/etc/nginx/sites-available/${SERVICE_NAME}" ]; then
            local NGINX_DOMAIN
            NGINX_DOMAIN=$(grep "server_name" /etc/nginx/sites-available/${SERVICE_NAME} | head -n 1 | awk '{print $2}' | tr -d ';')
            if [ -z "$DOMAIN" ] || [[ "$DOMAIN" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
                if [ -n "$NGINX_DOMAIN" ] && ! [[ "$NGINX_DOMAIN" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
                    DOMAIN="$NGINX_DOMAIN"
                fi
            fi
        fi
        if [ -z "$DOMAIN" ] || [[ "$DOMAIN" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
            local CERT_DOMAIN=""
            local CERT_CANDIDATE
            for CERT_CANDIDATE in \
                "${SELF_SIGNED_SSL_DIR}/fullchain.pem" \
                /etc/letsencrypt/live/*/fullchain.pem; do
                [ -f "$CERT_CANDIDATE" ] || continue
                CERT_DOMAIN=$(openssl x509 -in "$CERT_CANDIDATE" -noout -ext subjectAltName 2>/dev/null \
                    | sed -n 's/.*DNS:\([^, ]*\).*/\1/p' | head -n 1)
                [ -n "$CERT_DOMAIN" ] || CERT_DOMAIN=$(openssl x509 -in "$CERT_CANDIDATE" -noout -subject 2>/dev/null \
                    | sed -n 's/.*CN[[:space:]]*=[[:space:]]*\([^,\/]*\).*/\1/p' | head -n 1)
                if [ -n "$CERT_DOMAIN" ] && ! [[ "$CERT_DOMAIN" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
                    DOMAIN="$CERT_DOMAIN"
                    print_warning "Recovered panel domain from installed TLS certificate: $DOMAIN"
                    break
                fi
            done
        fi
        [[ "$DOMAIN" == --* ]] && DOMAIN=""
        # If still empty, ask
        if [ -z "$DOMAIN" ]; then
             ask_domain
        fi
    fi

    mkdir -p /etc/eve-manager
    chmod 700 /etc/eve-manager
    printf '%s' "$DOMAIN" > /etc/eve-manager/domain
    chmod 600 /etc/eve-manager/domain

    rm -f /etc/nginx/sites-enabled/default
    SSL_FULLCHAIN="/etc/letsencrypt/live/${DOMAIN}/fullchain.pem"
    SSL_PRIVKEY="/etc/letsencrypt/live/${DOMAIN}/privkey.pem"
    if [ ! -f "$SSL_FULLCHAIN" ] || [ ! -f "$SSL_PRIVKEY" ]; then
        SSL_FULLCHAIN="${SELF_SIGNED_SSL_DIR}/fullchain.pem"
        SSL_PRIVKEY="${SELF_SIGNED_SSL_DIR}/privkey.pem"
    fi
    local SSL_AUX_CONFIG=""
    if [ -f /etc/letsencrypt/options-ssl-nginx.conf ] && [ -f /etc/letsencrypt/ssl-dhparams.pem ]; then
        SSL_AUX_CONFIG="include /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;"
    fi
    SELF_SIGNED_CERT="${SELF_SIGNED_SSL_DIR}/cert.pem"
    SELF_SIGNED_KEY="${SELF_SIGNED_SSL_DIR}/privkey.pem"

    local NGINX_CONF="/etc/nginx/sites-available/${SERVICE_NAME}"
    local NGINX_BACKUP=""
    if [ -f "$NGINX_CONF" ]; then
        NGINX_BACKUP=$(mktemp /tmp/eve-nginx-backup-XXXXXX)
        cp -a "$NGINX_CONF" "$NGINX_BACKUP"
    fi

    if [ -f "$SSL_FULLCHAIN" ] && [ -f "$SSL_PRIVKEY" ]; then
        # --- Let's Encrypt or panel-managed SSL ---
        cat > /etc/nginx/sites-available/${SERVICE_NAME} <<EOF
server {
    listen 80;
    server_name ${DOMAIN};

    # --- Gzip Compression Settings ---
    gzip on;
    gzip_disable "msie6";
    gzip_vary on;
    gzip_proxied any;
    gzip_comp_level 6;
    gzip_buffers 16 8k;
    gzip_http_version 1.1;
    gzip_min_length 256;
    gzip_types
        application/atom+xml
        application/geo+json
        application/javascript
        application/x-javascript
        application/json
        application/ld+json
        application/manifest+json
        application/rdf+xml
        application/rss+xml
        application/xhtml+xml
        application/xml
        font/eot
        font/otf
        font/ttf
        image/svg+xml
        text/css
        text/javascript
        text/plain
        text/xml;
    # ---------------------------------

    return 301 https://\$host\$request_uri;
}

server {
    listen 443 ssl;
    server_name ${DOMAIN};

    ssl_certificate ${SSL_FULLCHAIN};
    ssl_certificate_key ${SSL_PRIVKEY};
    ${SSL_AUX_CONFIG}

    # --- Gzip Compression Settings ---
    gzip on;
    gzip_disable "msie6";
    gzip_vary on;
    gzip_proxied any;
    gzip_comp_level 6;
    gzip_buffers 16 8k;
    gzip_http_version 1.1;
    gzip_min_length 256;
    gzip_types
        application/atom+xml
        application/geo+json
        application/javascript
        application/x-javascript
        application/json
        application/ld+json
        application/manifest+json
        application/rdf+xml
        application/rss+xml
        application/xhtml+xml
        application/xml
        font/eot
        font/otf
        font/ttf
        image/svg+xml
        text/css
        text/javascript
        text/plain
        text/xml;
    # ---------------------------------

    client_max_body_size 2048m;

    # SSE endpoints — must NOT be buffered by nginx
    location ~* /stream\$ {
        proxy_pass http://127.0.0.1:${APP_PORT};
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
        proxy_http_version 1.1;
        proxy_set_header Connection '';
    }

    location ^~ /machine/ { access_log off; return 404; }
    location / {
        proxy_pass http://127.0.0.1:${APP_PORT};
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 600s;
        proxy_send_timeout 600s;
        proxy_request_buffering off;
    }

    location /protected-backups/ {
        internal;
        alias ${APP_DIR}/instance/backups/;
    }
}
EOF
    elif [ -f "$SELF_SIGNED_CERT" ] && [ -f "$SELF_SIGNED_KEY" ]; then
        # --- Self-Signed SSL ---
        cat > /etc/nginx/sites-available/${SERVICE_NAME} <<EOF
server {
    listen 80;
    server_name ${DOMAIN};

    # --- Gzip Compression Settings ---
    gzip on;
    gzip_disable "msie6";
    gzip_vary on;
    gzip_proxied any;
    gzip_comp_level 6;
    gzip_buffers 16 8k;
    gzip_http_version 1.1;
    gzip_min_length 256;
    gzip_types
        application/atom+xml
        application/geo+json
        application/javascript
        application/x-javascript
        application/json
        application/ld+json
        application/manifest+json
        application/rdf+xml
        application/rss+xml
        application/xhtml+xml
        application/xml
        font/eot
        font/otf
        font/ttf
        image/svg+xml
        text/css
        text/javascript
        text/plain
        text/xml;
    # ---------------------------------

    return 301 https://\$host\$request_uri;
}

server {
    listen 443 ssl;
    server_name ${DOMAIN};

    ssl_certificate ${SELF_SIGNED_CERT};
    ssl_certificate_key ${SELF_SIGNED_KEY};
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_ciphers ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:DHE-RSA-AES128-GCM-SHA256:DHE-RSA-AES256-GCM-SHA384;
    ssl_prefer_server_ciphers off;
    ssl_session_cache shared:SSL:10m;
    ssl_session_timeout 10m;
    ssl_session_tickets off;

    # --- Gzip Compression Settings ---
    gzip on;
    gzip_disable "msie6";
    gzip_vary on;
    gzip_proxied any;
    gzip_comp_level 6;
    gzip_buffers 16 8k;
    gzip_http_version 1.1;
    gzip_min_length 256;
    gzip_types
        application/atom+xml
        application/geo+json
        application/javascript
        application/x-javascript
        application/json
        application/ld+json
        application/manifest+json
        application/rdf+xml
        application/rss+xml
        application/xhtml+xml
        application/xml
        font/eot
        font/otf
        font/ttf
        image/svg+xml
        text/css
        text/javascript
        text/plain
        text/xml;
    # ---------------------------------

    client_max_body_size 2048m;

    # SSE endpoints — must NOT be buffered by nginx
    location ~* /stream\$ {
        proxy_pass http://127.0.0.1:${APP_PORT};
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
        proxy_http_version 1.1;
        proxy_set_header Connection '';
    }

    location ^~ /machine/ { access_log off; return 404; }
    location / {
        proxy_pass http://127.0.0.1:${APP_PORT};
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 600s;
        proxy_send_timeout 600s;
        proxy_request_buffering off;
    }

    location /protected-backups/ {
        internal;
        alias ${APP_DIR}/instance/backups/;
    }
}
EOF
    else
        # --- HTTP only (no SSL) ---
        cat > /etc/nginx/sites-available/${SERVICE_NAME} <<EOF
server {
    listen 80;
    server_name ${DOMAIN};

    # --- Gzip Compression Settings ---
    gzip on;
    gzip_disable "msie6";
    gzip_vary on;
    gzip_proxied any;
    gzip_comp_level 6;
    gzip_buffers 16 8k;
    gzip_http_version 1.1;
    gzip_min_length 256;
    gzip_types
        application/atom+xml
        application/geo+json
        application/javascript
        application/x-javascript
        application/json
        application/ld+json
        application/manifest+json
        application/rdf+xml
        application/rss+xml
        application/xhtml+xml
        application/xml
        font/eot
        font/otf
        font/ttf
        image/svg+xml
        text/css
        text/javascript
        text/plain
        text/xml;
    # ---------------------------------

    client_max_body_size 2048m;

    # SSE endpoints — must NOT be buffered by nginx
    location ~* /stream\$ {
        proxy_pass http://127.0.0.1:${APP_PORT};
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
        proxy_http_version 1.1;
        proxy_set_header Connection '';
    }

    location ^~ /machine/ { access_log off; return 404; }
    location / {
        proxy_pass http://127.0.0.1:${APP_PORT};
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 600s;
        proxy_send_timeout 600s;
        proxy_request_buffering off;
    }

    location /protected-backups/ {
        internal;
        alias ${APP_DIR}/instance/backups/;
    }
}
EOF
    fi
    ln -sf /etc/nginx/sites-available/${SERVICE_NAME} /etc/nginx/sites-enabled/
    if ! nginx -t; then
        print_error "Nginx validation failed; restoring the previous configuration"
        if [ -n "$NGINX_BACKUP" ] && [ -f "$NGINX_BACKUP" ]; then
            cp -a "$NGINX_BACKUP" "$NGINX_CONF"
        else
            rm -f "$NGINX_CONF"
        fi
        rm -f "$NGINX_BACKUP"
        nginx -t || true
        return 1
    fi
    if ! systemctl reload nginx; then
        print_error "Nginx reload failed; restoring the previous configuration"
        if [ -n "$NGINX_BACKUP" ] && [ -f "$NGINX_BACKUP" ]; then
            cp -a "$NGINX_BACKUP" "$NGINX_CONF"
            nginx -t && systemctl reload nginx || true
        fi
        rm -f "$NGINX_BACKUP"
        return 1
    fi
    rm -f "$NGINX_BACKUP"
    print_success "Nginx configured with Gzip enabled"
    # The template above points /protected-backups/ at instance/backups/, which the
    # nginx worker can only read if APP_DIR is traversable for it (see the helper).
    ensure_nginx_backup_permissions
}

verify_panel_proxy() {
    local NGINX_CONF="/etc/nginx/sites-available/${SERVICE_NAME}"
    nginx -t || return 1
    if grep -qE '^[[:space:]]*listen[[:space:]]+443([[:space:];]|$)' "$NGINX_CONF" 2>/dev/null; then
        local ACTIVE_CERT
        ACTIVE_CERT=$(awk '/^[[:space:]]*ssl_certificate[[:space:]]+/ && $1 == "ssl_certificate" {gsub(/;/, "", $2); print $2; exit}' "$NGINX_CONF")
        [ -n "$ACTIVE_CERT" ] && openssl x509 -in "$ACTIVE_CERT" -noout -checkend 0 >/dev/null 2>&1 || return 1
        if [[ "$DOMAIN" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
            openssl x509 -in "$ACTIVE_CERT" -noout -checkip "$DOMAIN" >/dev/null 2>&1 || return 1
        else
            openssl x509 -in "$ACTIVE_CERT" -noout -checkhost "$DOMAIN" >/dev/null 2>&1 || return 1
        fi
        curl --fail --silent --show-error --insecure --max-time 10 \
            --resolve "${DOMAIN}:443:127.0.0.1" "https://${DOMAIN}/healthz" >/dev/null
    else
        curl --fail --silent --show-error --max-time 10 \
            -H "Host: ${DOMAIN}" "http://127.0.0.1/healthz" >/dev/null
    fi
    print_success "Domain/SSL proxy check passed for ${DOMAIN}"
}

setup_certbot_ssl() {
    print_header "Step 11: SSL Configuration (Let's Encrypt)"
    if [ -z "$DOMAIN" ]; then
        ask_domain
    fi
    print_warning "Requesting SSL for $DOMAIN..."
    certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos -m "admin@$DOMAIN" --redirect
    print_success "SSL Certificate installed!"

    # Copy cert+key to /etc/ssl/eve-manager/ so the app user can read them
    local CERT_SRC="/etc/letsencrypt/live/${DOMAIN}/fullchain.pem"
    local KEY_SRC="/etc/letsencrypt/live/${DOMAIN}/privkey.pem"
    local SSL_DIR="/etc/ssl/eve-manager"

    if [ -f "$CERT_SRC" ] && [ -f "$KEY_SRC" ]; then
        mkdir -p "$SSL_DIR"
        cp -f "$CERT_SRC" "$SSL_DIR/fullchain.pem"
        cp -f "$KEY_SRC"  "$SSL_DIR/privkey.pem"
        chown root:root "$SSL_DIR/fullchain.pem" "$SSL_DIR/privkey.pem"
        chmod 644 "$SSL_DIR/fullchain.pem"
        chmod 600 "$SSL_DIR/privkey.pem"
        print_success "Cert copied to $SSL_DIR/ (readable by $APP_USER)"
    fi

    # Deploy hook: auto-copy on every renewal
    local HOOK_DIR="/etc/letsencrypt/renewal-hooks/deploy"
    mkdir -p "$HOOK_DIR"
    cat > "$HOOK_DIR/eve-manager.sh" <<HOOK
#!/bin/bash
SSL_DIR="/etc/ssl/eve-manager"
mkdir -p "\$SSL_DIR"
cp -f "/etc/letsencrypt/live/${DOMAIN}/fullchain.pem" "\$SSL_DIR/fullchain.pem"
cp -f "/etc/letsencrypt/live/${DOMAIN}/privkey.pem"  "\$SSL_DIR/privkey.pem"
chown root:root "\$SSL_DIR/fullchain.pem" "\$SSL_DIR/privkey.pem"
chmod 644 "\$SSL_DIR/fullchain.pem"
chmod 600 "\$SSL_DIR/privkey.pem"
# Reload nginx so it picks up the freshly-renewed cert (otherwise it keeps
# serving the old one in memory until a manual reload — the "SSL keeps dropping"
# symptom). Test first so a bad config never takes the site down.
nginx -t >/dev/null 2>&1 && systemctl reload nginx >/dev/null 2>&1 || true
HOOK
    chmod +x "$HOOK_DIR/eve-manager.sh"
    print_success "Certbot deploy hook installed (auto-copy on renewal)"

    # The certbot deploy hook above runs as root; the panel needs no extra sudo.
    revoke_unsafe_sudoers
}

setup_self_signed_ssl() {
    print_header "Step 11: SSL Configuration (Self-Signed)"
    if [ -z "$DOMAIN" ]; then
        ask_domain
    fi

    local CERT_FILE="${SELF_SIGNED_SSL_DIR}/cert.pem"
    local KEY_FILE="${SELF_SIGNED_SSL_DIR}/privkey.pem"

    mkdir -p "$SELF_SIGNED_SSL_DIR"
    chmod 700 "$SELF_SIGNED_SSL_DIR"

    print_warning "Generating self-signed certificate for ${DOMAIN} (valid 10 years)..."

    # Build a temp OpenSSL config to support SAN (works for both domain names and IPs)
    local TMPCONF
    TMPCONF="$(mktemp /tmp/openssl_san_XXXXXX.cnf)"

    cat > "$TMPCONF" <<SSLCONF
[req]
prompt = no
distinguished_name = req_dn
x509_extensions = v3_req

[req_dn]
CN = ${DOMAIN}
O  = Eve X-UI Manager

[v3_req]
keyUsage = keyEncipherment, dataEncipherment, digitalSignature
extendedKeyUsage = serverAuth
subjectAltName = @alt_names

[alt_names]
SSLCONF

    # Detect if DOMAIN is an IP address; add IP SAN or DNS SAN accordingly
    if [[ "${DOMAIN}" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
        echo "IP.1 = ${DOMAIN}" >> "$TMPCONF"
    else
        echo "DNS.1 = ${DOMAIN}" >> "$TMPCONF"
    fi

    openssl req -x509 -nodes -days 3650 \
        -newkey rsa:2048 \
        -keyout "$KEY_FILE" \
        -out "$CERT_FILE" \
        -config "$TMPCONF" 2>/dev/null

    rm -f "$TMPCONF"

    chmod 600 "$KEY_FILE"
    chmod 644 "$CERT_FILE"

    print_success "Self-signed certificate generated: ${CERT_FILE}"
    print_warning "Updating Nginx to use self-signed certificate..."
    setup_nginx
    print_success "Nginx configured with self-signed SSL."
    echo
    print_warning "IMPORTANT: Browsers will show a security warning because the certificate is not issued"
    print_warning "by a trusted CA. Click 'Advanced' → 'Accept the risk' to proceed."
    echo -e "  Domain : ${DOMAIN}"
    echo -e "  Cert   : ${CERT_FILE}"
    echo -e "  Key    : ${KEY_FILE}"
}

# -------------------------------------------------------------
# AUTOMATED MIGRATION TO POSTGRESQL
# -------------------------------------------------------------
migrate_to_postgres() {
    print_header "Starting Migration to PostgreSQL..."

    # 1. Install PostgreSQL
    print_warning "Installing PostgreSQL packages..."
    wait_for_apt
    apt-get update -qq
    apt-get install -y postgresql postgresql-contrib libpq-dev

    # 2. Fix app.py logic bug
    print_warning "Patching app.py to support DATABASE_URL..."
    # The regex removes the bad check: ' or db_url.startswith(\"postgresql://\")'
    if [ -f "$APP_DIR/app.py" ]; then
        sed -i 's/or db_url.startswith("postgresql:\/\/")//g' "$APP_DIR/app.py"
        print_success "Patched app.py successfully."
    else
        print_error "app.py not found in $APP_DIR"
        exit 1
    fi

    # 3. Setup Database Credentials
    read -rp "Enter new DB Password for 'eve_manager' user [leave blank to generate]: " DB_PASS_INPUT
    if [ -z "$DB_PASS_INPUT" ]; then
        MIG_DB_PASS="$(generate_secret 16 alnum)"
    else
        MIG_DB_PASS="$DB_PASS_INPUT"
    fi

    print_warning "Configuring PostgreSQL Database..."
    # Create DB and User safely
    sudo -u postgres psql -c "CREATE DATABASE ${DB_NAME};" || true
    sudo -u postgres psql -c "CREATE USER ${DB_USER} WITH PASSWORD '${MIG_DB_PASS}';" || true
    sudo -u postgres psql -c "ALTER USER ${DB_USER} WITH PASSWORD '${MIG_DB_PASS}';" || true
    sudo -u postgres psql -c "GRANT ALL PRIVILEGES ON DATABASE ${DB_NAME} TO ${DB_USER};" || true
    sudo -u postgres psql -c "ALTER DATABASE ${DB_NAME} OWNER TO ${DB_USER};" || true
    sudo -u postgres psql -d "${DB_NAME}" -c "ALTER SCHEMA public OWNER TO ${DB_USER};" || true
    sudo -u postgres psql -d "${DB_NAME}" -c "GRANT USAGE, CREATE ON SCHEMA public TO ${DB_USER};" || true
    sudo -u postgres psql -d "${DB_NAME}" -c "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO ${DB_USER};" || true
    sudo -u postgres psql -d "${DB_NAME}" -c "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO ${DB_USER};" || true
    
    # 4. Update .env
    print_warning "Updating .env file..."
    NEW_DB_URL="postgresql://${DB_USER}:${MIG_DB_PASS}@localhost/${DB_NAME}"
    
    # Ensure DATABASE_URL is updated or added
    if grep -q "DATABASE_URL" "$ENV_FILE"; then
        sed -i "s|^DATABASE_URL=.*|DATABASE_URL=${NEW_DB_URL}|" "$ENV_FILE"
    else
        echo "DATABASE_URL=${NEW_DB_URL}" >> "$ENV_FILE"
    fi
    chown "$APP_USER:$APP_USER" "$ENV_FILE"

    # 5. Run repo-tracked Migration Script
    print_warning "Executing migration script..."
    if [ ! -f "$APP_DIR/migrate_db.py" ]; then
        print_error "migrate_db.py not found in $APP_DIR (update code first)."
        exit 1
    fi
    # Export variables from .env so python script can see DATABASE_URL, etc.
    sudo -u "$APP_USER" bash -c "set -a; source $ENV_FILE; set +a; source $APP_DIR/venv/bin/activate && cd $APP_DIR && python3 migrate_db.py"

    # 7. Cleanup & Restart
    print_warning "Restarting Service..."
    systemctl restart ${SERVICE_NAME}
    
    print_success "Migration to PostgreSQL Complete!"
    echo -e "DB User: ${DB_USER}"
    echo -e "DB Pass: ${MIG_DB_PASS}"
}

# -------------------------------------------------------------
# REMOTE SERVER MIGRATION (SSH) - FULL AUTO
# -------------------------------------------------------------
remote_db_migration() {
    print_header "Remote Migration (SSH)"

    # Ensure DB server available on new host
    print_warning "Installing PostgreSQL server/client..."
    wait_for_apt
    apt-get update -qq
    apt-get install -y postgresql postgresql-contrib libpq-dev postgresql-client

    read -rp "Old server SSH (user@host): " OLD_SSH
    read -rp "Old server SSH port [22]: " OLD_SSH_PORT
    OLD_SSH_PORT=${OLD_SSH_PORT:-22}
    read -rp "Old app dir [/opt/eve-xui-manager]: " OLD_APP_DIR
    OLD_APP_DIR=${OLD_APP_DIR:-/opt/eve-xui-manager}
    OLD_ENV_PATH="${OLD_APP_DIR}/.env"

    if [ -z "$OLD_SSH" ]; then
        print_error "Old SSH host is required"
        exit 1
    fi

    print_warning "Reading old .env (DATABASE_URL, SERVER_PASSWORD_KEY)..."
    OLD_DB_URL=$(ssh -p "$OLD_SSH_PORT" "$OLD_SSH" "grep -E '^DATABASE_URL=' '$OLD_ENV_PATH' | tail -n 1 | cut -d= -f2-" || true)
    OLD_SPK=$(ssh -p "$OLD_SSH_PORT" "$OLD_SSH" "grep -E '^SERVER_PASSWORD_KEY=' '$OLD_ENV_PATH' | tail -n 1 | cut -d= -f2-" || true)

    if [ -z "$OLD_DB_URL" ]; then
        print_warning "DATABASE_URL not found; please enter it manually."
        read -rp "Old DATABASE_URL: " OLD_DB_URL
    fi

    if [ -z "$OLD_DB_URL" ]; then
        print_error "DATABASE_URL is required for migration"
        exit 1
    fi

    # Ensure SERVER_PASSWORD_KEY is preserved (needed to decrypt server passwords)
    if [ -n "$OLD_SPK" ]; then
        if grep -q '^SERVER_PASSWORD_KEY=' "$ENV_FILE"; then
            sed -i "s|^SERVER_PASSWORD_KEY=.*|SERVER_PASSWORD_KEY=${OLD_SPK}|" "$ENV_FILE"
        else
            echo "SERVER_PASSWORD_KEY=${OLD_SPK}" >> "$ENV_FILE"
        fi
        chmod 600 "$ENV_FILE"
        print_success "SERVER_PASSWORD_KEY synced from old server"
    else
        print_warning "SERVER_PASSWORD_KEY not found on old server (.env)."
    fi

    # Set local DB credentials
    read -rp "New DB name [${DB_NAME}]: " NEW_DB_NAME
    NEW_DB_NAME=${NEW_DB_NAME:-$DB_NAME}
    read -rp "New DB user [${DB_USER}]: " NEW_DB_USER
    NEW_DB_USER=${NEW_DB_USER:-$DB_USER}
    read -rp "New DB password for '${NEW_DB_USER}' [leave blank to generate]: " NEW_DB_PASS_INPUT
    if [ -z "$NEW_DB_PASS_INPUT" ]; then
        NEW_DB_PASS="$(generate_secret 20 alnum)"
    else
        NEW_DB_PASS="$NEW_DB_PASS_INPUT"
    fi

    print_warning "Creating local PostgreSQL DB/user..."
    # -H avoids noisy "could not change directory to /root" messages under sudo.
    sudo -H -u postgres psql -c "CREATE DATABASE ${NEW_DB_NAME};" || true
    sudo -H -u postgres psql -c "CREATE USER ${NEW_DB_USER} WITH PASSWORD '${NEW_DB_PASS}';" || true
    sudo -H -u postgres psql -c "ALTER USER ${NEW_DB_USER} WITH PASSWORD '${NEW_DB_PASS}';" || true
    sudo -H -u postgres psql -c "GRANT ALL PRIVILEGES ON DATABASE ${NEW_DB_NAME} TO ${NEW_DB_USER};" || true
    sudo -H -u postgres psql -c "ALTER DATABASE ${NEW_DB_NAME} OWNER TO ${NEW_DB_USER};" || true
    sudo -H -u postgres psql -d "${NEW_DB_NAME}" -c "ALTER SCHEMA public OWNER TO ${NEW_DB_USER};" || true
    sudo -H -u postgres psql -d "${NEW_DB_NAME}" -c "GRANT USAGE, CREATE ON SCHEMA public TO ${NEW_DB_USER};" || true
    sudo -H -u postgres psql -d "${NEW_DB_NAME}" -c "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO ${NEW_DB_USER};" || true
    sudo -H -u postgres psql -d "${NEW_DB_NAME}" -c "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO ${NEW_DB_USER};" || true

    NEW_DB_URL="postgresql://${NEW_DB_USER}:${NEW_DB_PASS}@localhost/${NEW_DB_NAME}"
    if grep -q "DATABASE_URL" "$ENV_FILE"; then
        sed -i "s|^DATABASE_URL=.*|DATABASE_URL=${NEW_DB_URL}|" "$ENV_FILE"
    else
        echo "DATABASE_URL=${NEW_DB_URL}" >> "$ENV_FILE"
    fi
    chown "$APP_USER:$APP_USER" "$ENV_FILE"

    print_warning "Syncing instance/ folder (read-only from old server)..."
    rsync -az -e "ssh -p ${OLD_SSH_PORT}" "${OLD_SSH}:${OLD_APP_DIR}/instance/" "$APP_DIR/instance/" || true

    # Uploaded files (tutorial files, app icons, receipt images) live under static/,
    # NOT instance/, so they must be synced separately or they go missing after migration.
    print_warning "Syncing uploaded files (static/app-files, static/uploads)..."
    for _sub in static/app-files static/uploads; do
        rsync -az -e "ssh -p ${OLD_SSH_PORT}" \
            "${OLD_SSH}:${OLD_APP_DIR}/${_sub}/" "$APP_DIR/${_sub}/" 2>/dev/null \
            && print_success "Synced ${_sub}" \
            || print_warning "Skipped ${_sub} (not present on old server)"
    done
    chown -R "$APP_USER:$APP_USER" "$APP_DIR/static" 2>/dev/null || true

    # Decide migration path based on old DATABASE_URL
    # - If old server used SQLite (or DATABASE_URL missing), we copy instance/servers.db then migrate into new Postgres.
    # - If old server used Postgres, we stream pg_dump over SSH and restore directly.
    OLD_DB_URL_LC="$(echo "${OLD_DB_URL}" | tr '[:upper:]' '[:lower:]')"
    if [ -z "${OLD_DB_URL}" ] || [[ "${OLD_DB_URL_LC}" == sqlite:* ]]; then
        print_warning "Old server appears to use SQLite; migrating instance/servers.db into PostgreSQL..."
        SQLITE_DB_LOCAL="${APP_DIR}/instance/servers.db"
        if [ ! -f "${SQLITE_DB_LOCAL}" ]; then
            print_error "SQLite DB not found after instance sync: ${SQLITE_DB_LOCAL}"
            print_warning "Verify old server has ${OLD_APP_DIR}/instance/servers.db"
            exit 1
        fi

        if [ ! -f "${APP_DIR}/migrate_db.py" ]; then
            print_error "migrate_db.py not found in ${APP_DIR} (update code first)."
            exit 1
        fi

        print_warning "Running SQLite → PostgreSQL migration script on new server..."
        sudo -u "$APP_USER" bash -c "set -a; source $ENV_FILE; set +a; source $APP_DIR/venv/bin/activate && cd $APP_DIR && SQLITE_DB_PATH='$SQLITE_DB_LOCAL' python3 migrate_db.py"
        print_success "SQLite data migrated into PostgreSQL"
    else
        print_warning "Dumping old PostgreSQL database over SSH (this does NOT modify old server)..."
        DUMP_FILE="/tmp/eve_manager_dump_$(date +%s).sql.gz"

        # Use remote .env to avoid quoting issues with special chars in passwords.
        # Best-effort install of pg_dump on old server (requires sudo/root on remote).
        if ! ssh -p "$OLD_SSH_PORT" "$OLD_SSH" "bash -lc 'set -e; [ -f ""$OLD_ENV_PATH"" ] && set -a && source ""$OLD_ENV_PATH"" && set +a || true; command -v pg_dump >/dev/null 2>&1 || (sudo apt-get update -qq && sudo apt-get install -y postgresql-client >/dev/null); pg_dump --no-owner --no-privileges --dbname=""${DATABASE_URL:-$OLD_DB_URL}""'" | gzip -9 > "$DUMP_FILE"; then
            print_error "pg_dump failed. Check SSH access and that old DATABASE_URL is valid."
            print_warning "Tip: On old server run: pg_dump --no-owner --no-privileges \"$OLD_DB_URL\" > /tmp/test.sql"
            exit 1
        fi
        print_success "DB dump saved to $DUMP_FILE"

        # The fresh install already created the schema/tables, so a plain restore
        # would fail with "relation already exists". Wipe the target schema first
        # so the old server's data lands in a clean database.
        print_warning "Resetting target schema (public) before restore..."
        if ! psql "$NEW_DB_URL" -v ON_ERROR_STOP=1 -c "DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public; GRANT ALL ON SCHEMA public TO ${NEW_DB_USER}; GRANT ALL ON SCHEMA public TO public;"; then
            print_error "Could not reset target schema. Aborting to avoid a half-migrated DB."
            exit 1
        fi

        print_warning "Restoring DB on new server..."
        if ! gunzip -c "$DUMP_FILE" | psql "$NEW_DB_URL" -v ON_ERROR_STOP=1; then
            print_error "Restore failed. Check DB credentials or dump file."
            exit 1
        fi
        print_success "Database restored"
    fi

    print_warning "Verifying imported data (row counts)..."
    psql "$NEW_DB_URL" -v ON_ERROR_STOP=0 -tAc "SELECT 'admins=' || COUNT(*) FROM admins;" 2>/dev/null || true
    psql "$NEW_DB_URL" -v ON_ERROR_STOP=0 -tAc "SELECT 'servers=' || COUNT(*) FROM servers;" 2>/dev/null || true
    psql "$NEW_DB_URL" -v ON_ERROR_STOP=0 -tAc "SELECT 'packages=' || COUNT(*) FROM packages;" 2>/dev/null || true

    print_success "Remote migration complete"
    echo -e "New DB URL: ${NEW_DB_URL}"
    echo -e "Note: old server remains untouched."
}

backup_local_db_if_configured() {
    # Best-effort safety net: if DATABASE_URL is set locally, take a compressed dump.
    if [ ! -f "$ENV_FILE" ]; then
        return 0
    fi
    LOCAL_DB_URL=$(grep -E '^DATABASE_URL=' "$ENV_FILE" | tail -n 1 | cut -d= -f2- || true)
    if [ -z "$LOCAL_DB_URL" ]; then
        return 0
    fi
    print_warning "Backing up current local DB (best-effort)..."
    BACKUP_FILE="/tmp/eve_manager_local_backup_$(date +%s).sql.gz"
    if pg_dump --no-owner --no-privileges "$LOCAL_DB_URL" | gzip -9 > "$BACKUP_FILE"; then
        print_success "Local DB backup saved to $BACKUP_FILE"
    else
        print_warning "Local DB backup failed (continuing)"
    fi
}

import_remote_db_only() {
    require_root
    detect_os
    install_dependencies

    # If the imported DB is empty (or old server used SQLite and had no admins),
    # init_db.py will create a first superadmin. Prompt so the password is known.
    reset_admin_defaults
    prompt_admin_credentials

    if [ ! -d "$APP_DIR" ]; then
        print_error "App directory not found: $APP_DIR"
        print_warning "Run full install first (menu option 1)"
        exit 1
    fi
    if [ ! -f "$ENV_FILE" ]; then
        print_error ".env not found: $ENV_FILE"
        print_warning "Run full install first (menu option 1)"
        exit 1
    fi

    backup_local_db_if_configured

    remote_db_migration

    print_warning "Running app migrations on restored DB..."
    run_migrations

    print_warning "Restarting service..."
    systemctl restart ${SERVICE_NAME} || true
    print_success "Remote DB import complete"
}

backup_letsencrypt_dirs() {
    local ts
    ts="$(date +%s)"
    if [ -d "/etc/letsencrypt" ]; then
        print_warning "Backing up /etc/letsencrypt to /etc/letsencrypt.bak.${ts}"
        cp -a /etc/letsencrypt "/etc/letsencrypt.bak.${ts}" || true
    fi
    if [ -d "/var/lib/letsencrypt" ]; then
        print_warning "Backing up /var/lib/letsencrypt to /var/lib/letsencrypt.bak.${ts}"
        cp -a /var/lib/letsencrypt "/var/lib/letsencrypt.bak.${ts}" || true
    fi
}

import_ssl_from_remote() {
    require_root
    detect_os
    install_dependencies

    print_header "Import SSL (Let's Encrypt) from Remote Server (SSH)"
    print_warning "This will copy private keys from the old server to this server."
    read -rp "Continue? (type YES): " confirm
    if [ "$confirm" != "YES" ]; then
        print_warning "Cancelled"
        return 0
    fi

    # Domain is used to validate that cert files exist and to generate nginx config.
    if [ -z "${DOMAIN}" ]; then
        ask_domain
    fi

    read -rp "Old server SSH (user@host): " OLD_SSH
    read -rp "Old server SSH port [22]: " OLD_SSH_PORT
    OLD_SSH_PORT=${OLD_SSH_PORT:-22}

    if [ -z "$OLD_SSH" ]; then
        print_error "Old SSH host is required"
        exit 1
    fi

    backup_letsencrypt_dirs

    print_warning "Streaming /etc/letsencrypt and /var/lib/letsencrypt from remote..."
    if ssh -p "$OLD_SSH_PORT" "$OLD_SSH" "sudo tar -C / -czf - etc/letsencrypt var/lib/letsencrypt" | tar -C / -xzf -; then
        print_success "SSL files imported (sudo)"
    else
        print_warning "Remote sudo tar failed; retrying without sudo (requires root SSH on remote)..."
        ssh -p "$OLD_SSH_PORT" "$OLD_SSH" "tar -C / -czf - etc/letsencrypt var/lib/letsencrypt" | tar -C / -xzf -
        print_success "SSL files imported"
    fi

    # Validate cert presence
    SSL_FULLCHAIN="/etc/letsencrypt/live/${DOMAIN}/fullchain.pem"
    SSL_PRIVKEY="/etc/letsencrypt/live/${DOMAIN}/privkey.pem"
    if [ ! -f "$SSL_FULLCHAIN" ] || [ ! -f "$SSL_PRIVKEY" ]; then
        print_warning "Imported SSL files, but cert for '${DOMAIN}' was not found at expected paths."
        print_warning "Check /etc/letsencrypt/live/ and ensure DOMAIN matches the existing certificate name."
    fi

    print_warning "Rebuilding nginx config to use imported SSL (if available)..."
    setup_nginx
    nginx -t && systemctl restart nginx
    print_success "Nginx reloaded"

    echo
    print_header "Notes"
    echo "- Certificate is now installed on this server (no re-issue)."
    echo "- Renewal will still require the domain to point here when certbot runs."
}

install_with_remote_migration() {
    require_root
    detect_os
    ask_domain
    prompt_admin_credentials
    update_system
    ensure_python_pkg
    install_dependencies
    create_app_user
    prepare_directories
    clone_or_update_repo
    create_env_file
    ensure_server_password_key

    SKIP_DB_MIGRATIONS=true setup_python_env

    remote_db_migration
    run_migrations

    setup_systemd
    ensure_systemd_envfile_evemanager
    setup_nginx
    print_header "Installation + Migration Complete!"
    echo -e "URL:      http://${DOMAIN}"
    echo -e "Logs:     journalctl -u ${SERVICE_NAME} -f"
}

_offer_rollback() {
    # $1 = backup path
    local BAK_PATH="$1"
    echo ""
    print_error "───────────────────────────────────────────────"
    print_error " Update failed at the migration step."
    print_error "───────────────────────────────────────────────"
    echo -e "  ${YELLOW}Backup is at: ${BAK_PATH}${NC}"
    echo ""
    if [ "${EVE_AUTO_ROLLBACK:-false}" = "true" ]; then
        _RB_ANS="Y"
        print_warning "Non-interactive update: rollback confirmed automatically."
    else
        echo -ne "  ${YELLOW}Roll back to previous version? [Y/n]: ${NC}"
        read -r _RB_ANS </dev/tty
        _RB_ANS="${_RB_ANS:-Y}"
    fi
    if [[ "$_RB_ANS" =~ ^[Yy]$ ]]; then
        print_warning "Rolling back..."
        systemctl stop "${SERVICE_NAME}" 2>/dev/null || true
        rsync -a --exclude='.env' --exclude='instance/' --exclude='venv/' \
            "${BAK_PATH}/" "$APP_DIR/"
        chown -R "$APP_USER:$APP_USER" "$APP_DIR"
        systemctl start "${SERVICE_NAME}"
        sleep 2
        if systemctl is-active --quiet "${SERVICE_NAME}"; then
            print_success "Rolled back successfully — previous version is running."
            [ -n "${EVE_UPDATE_ROLLED_BACK_FILE:-}" ] && touch "$EVE_UPDATE_ROLLED_BACK_FILE"
        else
            print_error "Service failed to start after rollback."
            print_warning "Check logs: journalctl -u ${SERVICE_NAME} -n 50"
        fi
    else
        print_warning "Rollback skipped. Fix the issue, then start manually:"
        echo -e "  ${DIM}systemctl start ${SERVICE_NAME}${NC}"
    fi
}

ensure_nginx_backup_permissions() {
    # nginx streams /protected-backups/ itself (X-Accel-Redirect), as its own worker
    # user (www-data) - not as the app user. APP_DIR is installed 0750 for the app
    # user, so the worker could not even traverse into instance/ and every backup
    # above 50 MB failed with "open() ... failed (13: Permission denied)" (HTTP 403)
    # while the small ones, streamed by gunicorn, worked. Grant traverse only - never
    # list - on APP_DIR, and make sure the backup files themselves are readable.
    # Idempotent; safe to call on every update.
    [ -d "$APP_DIR" ] || return 0
    local dir
    for dir in "$APP_DIR" "$APP_DIR/instance" "$APP_DIR/instance/backups"; do
        [ -d "$dir" ] || continue
        if [ "$dir" = "$APP_DIR" ]; then
            chmod o+x "$dir" 2>/dev/null || true
        else
            chmod o+rx "$dir" 2>/dev/null || true
        fi
    done
    if [ -d "$APP_DIR/instance/backups" ]; then
        find "$APP_DIR/instance/backups" -maxdepth 1 -type f -exec chmod o+r {} + 2>/dev/null || true
    fi
}

patch_nginx_backup_location() {
    # Idempotently fix the live nginx config for large backups:
    #   1. Raise client_max_body_size so 600 MB+ migration bundles can be uploaded.
    #   2. Add the /protected-backups/ internal location so large downloads
    #      bypass the gunicorn worker (X-Accel-Redirect).
    #   3. Make sure the nginx worker can actually read what the alias points at.
    # Safe to call multiple times.
    local NGINX_CONF="/etc/nginx/sites-available/${SERVICE_NAME}"
    if [ ! -f "$NGINX_CONF" ]; then
        return 0
    fi

    ensure_nginx_backup_permissions

    # 1. Raise upload size limit (old installs had 512m, too small for migration bundles)
    if grep -q 'client_max_body_size 512m;' "$NGINX_CONF" 2>/dev/null; then
        print_warning "Raising nginx client_max_body_size 512m -> 2048m for large uploads..."
        sed -i 's/client_max_body_size 512m;/client_max_body_size 2048m;/g' "$NGINX_CONF"
    fi

    # 2. Add the internal backup location if missing
    if grep -q 'protected-backups' "$NGINX_CONF" 2>/dev/null; then
        print_success "Nginx backup location already configured"
        if nginx -t 2>/dev/null; then systemctl reload nginx; fi
        return 0
    fi
    print_warning "Patching nginx config: adding /protected-backups/ internal location..."
    local BACKUP_LOCATION
    BACKUP_LOCATION="$(printf '\n    location /protected-backups/ {\n        internal;\n        alias %s/instance/backups/;\n    }' "${APP_DIR}")"
    # Insert before the last closing } of the last server block
    python3 - "$NGINX_CONF" "$BACKUP_LOCATION" <<'PY'
import sys, re
conf_path, block = sys.argv[1], sys.argv[2]
with open(conf_path, 'r') as f:
    content = f.read()
# Insert before the very last } in the file (closes the final server block)
new_content = re.sub(r'\n}(\s*)$', '\n' + block + '\n}\\1', content, count=1)
with open(conf_path, 'w') as f:
    f.write(new_content)
PY
    if nginx -t 2>/dev/null; then
        systemctl reload nginx
        print_success "Nginx patched and reloaded — large backup downloads now work"
    else
        print_error "Nginx config test failed after patch — reverting"
        # Restore from backup that setup_nginx usually creates, or just warn
        nginx -t 2>&1 | tail -5
    fi
}

do_online_update() {
    local requested_ref="${1:-${EVE_UPDATE_REF:-main}}"
    EVE_UPDATE_REF="$requested_ref"
    # Backup before pulling so we can roll back on migration failure
    local _BAK_TS; _BAK_TS="$(date +%s)"
    if [ -d "$APP_DIR" ]; then
        # Reclaim stale copies before creating another one. This matters most on
        # exactly the full-disk systems that need the compaction migration.
        prune_app_backups 1
        print_warning "Backing up current installation..."
        if rsync -a --exclude='.env' --exclude='instance/' --exclude='venv/' \
            "$APP_DIR/" "${APP_DIR}.bak.${_BAK_TS}/" 2>/dev/null; then
            print_success "Backup saved to ${APP_DIR}.bak.${_BAK_TS}"
            if [ -n "${EVE_UPDATE_BACKUP_FILE:-}" ]; then
                printf '%s\n' "${APP_DIR}.bak.${_BAK_TS}" > "$EVE_UPDATE_BACKUP_FILE"
            fi
            prune_app_backups 2
        else
            if [ "${EVE_AUTO_ROLLBACK:-false}" = "true" ]; then
                print_error "Backup failed; refusing browser update because rollback would be impossible."
                return 1
            fi
            print_warning "Backup failed (continuing anyway)"
        fi
    fi
    install_dependencies
    clone_or_update_repo
    create_env_file
    ensure_server_password_key
    # Keep the known-good web process serving while code, dependencies, and
    # migrations are prepared. The controlled restart happens at the end.
    ensure_systemd_envfile_evemanager false
    SKIP_DB_MIGRATIONS=true setup_python_env
    # Safety net: guarantee any newly-added requirement is installed before we
    # migrate/restart, even if the wheels-first path above skipped a new dep.
    ensure_requirements_satisfied || print_warning "Continuing despite a dependency warning (app has graceful fallbacks for optional deps)."
    if ! run_migrations; then
        _offer_rollback "${APP_DIR}.bak.${_BAK_TS}"
        return 1
    fi
    setup_systemd false
    setup_nginx
    patch_nginx_backup_location
    verify_panel_proxy || {
        print_error "Domain/SSL proxy validation failed after update"
        return 1
    }
    show_maintenance_preflight
    restart_eve_runtime_services
    start_maintenance_service preflight-shown
    install_eve_cli
    print_success "Updated and service restarted"
}

run_latest_online_update() {
    # The installed CLI may predate a critical preflight/cleanup fix. Execute a
    # freshly fetched copy for the whole update. Git authentication is shared
    # with the real update, so this also works for a private repository.
    local latest_script latest_runner requested_ref
    requested_ref="${1:-${EVE_UPDATE_REF:-main}}"
    latest_script=$(mktemp /tmp/eve-update-runner-XXXXXX.sh)
    latest_runner=$(mktemp /tmp/eve-web-update-runner-XXXXXX.sh)
    import_legacy_remote_auth
    prepare_git_auth
    trap cleanup_git_auth EXIT
    git config --global --add safe.directory "$APP_DIR" || true
    if [ -d "$APP_DIR/.git" ] \
            && git_for_update 0 -C "$APP_DIR" remote set-url origin "$REPO_URL" \
            && git_for_update 240 -C "$APP_DIR" fetch origin main --tags --prune --quiet \
            && git_for_update 0 -C "$APP_DIR" show origin/main:setup.sh > "$latest_script" \
            && git_for_update 0 -C "$APP_DIR" show origin/main:eve_web_update_runner.sh > "$latest_runner" \
            && [ -s "$latest_script" ]; then
        cleanup_git_auth
        trap - EXIT
        if [ "$requested_ref" = "latest" ]; then
            requested_ref=$(git_for_update 0 -C "$APP_DIR" tag --list 'v[0-9]*' --sort=-version:refname \
                | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -n 1 || true)
            if [ -z "$requested_ref" ]; then
                print_error "No release tag found in the fetched repository."
                return 1
            fi
        fi
        chmod +x "$latest_script"
        exec env EVE_UPDATE_REF="$requested_ref" \
            EVE_LATEST_SETUP_SCRIPT="$latest_script" \
            EVE_LATEST_UPDATE_RUNNER="$latest_runner" \
            bash "$latest_script" --online-update "$requested_ref"
    fi
    cleanup_git_auth
    trap - EXIT
    rm -f "$latest_script"
    rm -f "$latest_runner"
    print_warning "Could not bootstrap the latest updater; using the installed updater."
    do_online_update
}

update_self() {
    print_header "Updating Script (Online)"
    local latest_script
    latest_script=$(mktemp /tmp/eve-self-update-XXXXXX.sh)
    import_legacy_remote_auth
    prepare_git_auth
    trap cleanup_git_auth EXIT
    git config --global --add safe.directory "$APP_DIR" || true
    if [ -d "$APP_DIR/.git" ] \
            && git_for_update 0 -C "$APP_DIR" remote set-url origin "$REPO_URL" \
            && git_for_update 240 -C "$APP_DIR" fetch origin main --prune --quiet \
            && git_for_update 0 -C "$APP_DIR" show origin/main:setup.sh > "$latest_script" \
            && [ -s "$latest_script" ]; then
        cleanup_git_auth
        trap - EXIT
        cp "$latest_script" "$0"
        chmod +x "$0"
        if [ -f /usr/local/bin/eve ]; then
            cp "$0" /usr/local/bin/eve
            chmod +x /usr/local/bin/eve
            print_success "eve CLI updated"
        fi
        print_success "Script updated — re-run 'eve' or 'bash setup.sh'"
    else
        cleanup_git_auth
        trap - EXIT
        print_error "Update fetch failed. Check repository access."
        print_warning "If GitHub is blocked, use option [3] Offline Update instead."
    fi
    rm -f "$latest_script"
    exit 0
}

# ──────────────────────────────────────────────────────────────
# Status helpers for the menu banner
# ──────────────────────────────────────────────────────────────

find_xray_binary() {
    local configured=""
    if [ -r "$ENV_FILE" ]; then
        configured=$(awk -F= '$1 == "XRAY_BIN" {sub(/^[^=]*=/, ""); print; exit}' "$ENV_FILE" 2>/dev/null || true)
        configured="${configured%\"}"; configured="${configured#\"}"
        [ -x "$configured" ] && { echo "$configured"; return 0; }
    fi

    local candidate
    for candidate in \
        "${APP_DIR}/runtime/xray/xray" \
        "$(command -v xray 2>/dev/null || true)" \
        /usr/local/bin/xray \
        /usr/bin/xray \
        /usr/local/x-ui/bin/xray-linux-amd64 \
        /usr/local/x-ui/bin/xray-linux-arm64 \
        /usr/local/x-ui/bin/xray; do
        [ -n "$candidate" ] && [ -x "$candidate" ] && { echo "$candidate"; return 0; }
    done
    return 1
}

get_xray_status() {
    local binary version
    binary=$(find_xray_binary 2>/dev/null || true)
    if [ -z "$binary" ]; then
        echo -e "${YELLOW}○ Not installed${NC}"
        return
    fi
    version=$("$binary" version 2>/dev/null | head -n 1 | sed -E 's/^[Xx]ray[[:space:]]+//' || true)
    [ -z "$version" ] && version="installed"
    echo -e "${GREEN}● ${version}${NC} ${DIM}(${binary})${NC}"
}

set_eve_xray_binary() {
    local binary="$1"
    [ -f "$ENV_FILE" ] || { print_error "Eve .env not found: $ENV_FILE"; return 1; }
    if grep -q '^XRAY_BIN=' "$ENV_FILE" 2>/dev/null; then
        sed -i "s|^XRAY_BIN=.*|XRAY_BIN=${binary}|" "$ENV_FILE"
    else
        printf '\nXRAY_BIN=%s\n' "$binary" >> "$ENV_FILE"
    fi
    chown "$APP_USER:$APP_USER" "$ENV_FILE"
    chmod 600 "$ENV_FILE"
}

install_or_update_eve_xray() {
    print_header "Install / Update Eve Xray Runtime"
    [ -f "$ENV_FILE" ] || {
        print_error "Install Eve first; $ENV_FILE does not exist."
        return 1
    }
    if ! command -v unzip >/dev/null 2>&1; then
        print_warning "unzip is required for Xray; installing it now..."
        wait_for_apt
        apt-get update -qq
        if ! apt-get install -y -qq unzip; then
            print_error "Could not install unzip. Check apt connectivity and retry."
            return 1
        fi
        print_success "unzip installed"
    fi
    for command_name in curl python3 unzip sha256sum install; do
        command -v "$command_name" >/dev/null 2>&1 || {
            print_error "Required command is missing: $command_name"
            return 1
        }
    done

    local asset_arch machine
    machine=$(uname -m)
    case "$machine" in
        x86_64|amd64) asset_arch="64" ;;
        aarch64|arm64) asset_arch="arm64-v8a" ;;
        armv7l|armv7) asset_arch="arm32-v7a" ;;
        i386|i686) asset_arch="32" ;;
        *) print_error "Unsupported CPU architecture: $machine"; return 1 ;;
    esac

    local tmp_dir release_json tag asset base_url expected actual target_dir target
    tmp_dir=$(mktemp -d /tmp/eve-xray-install-XXXXXX) || return 1
    local -a curl_args=(--fail --location --silent --show-error --retry 4 --retry-delay 3 --connect-timeout 15)
    if [ -n "${XRAY_DOWNLOAD_PROXY:-}" ]; then
        curl_args+=(--proxy "$XRAY_DOWNLOAD_PROXY")
        print_warning "Using XRAY_DOWNLOAD_PROXY for the official release download."
    fi

    print_warning "Reading the latest stable version from the official XTLS/Xray-core repository..."
    if ! release_json=$(curl "${curl_args[@]}" \
            -H 'Accept: application/vnd.github+json' -H 'User-Agent: Eve-Xray-Installer' \
            https://api.github.com/repos/XTLS/Xray-core/releases/latest); then
        rm -rf "$tmp_dir"
        print_error "Could not reach the official GitHub release API."
        print_warning "On a restricted server, set XRAY_DOWNLOAD_PROXY and retry."
        return 1
    fi
    tag=$(printf '%s' "$release_json" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("tag_name", ""))' 2>/dev/null || true)
    if [[ ! "$tag" =~ ^v[0-9][0-9A-Za-z._-]*$ ]]; then
        rm -rf "$tmp_dir"
        print_error "The official release API returned an invalid version."
        return 1
    fi

    asset="Xray-linux-${asset_arch}.zip"
    base_url="https://github.com/XTLS/Xray-core/releases/download/${tag}"
    print_warning "Downloading ${asset} (${tag})..."
    if ! curl "${curl_args[@]}" -o "$tmp_dir/$asset" "$base_url/$asset" \
            || ! curl "${curl_args[@]}" -o "$tmp_dir/$asset.dgst" "$base_url/$asset.dgst"; then
        rm -rf "$tmp_dir"
        print_error "Xray release download failed. No installed runtime was changed."
        return 1
    fi

    expected=$(awk -F'= *' '/^SHA2-256=/{print tolower($2); exit}' "$tmp_dir/$asset.dgst")
    actual=$(sha256sum "$tmp_dir/$asset" | awk '{print tolower($1)}')
    if [[ ! "$expected" =~ ^[0-9a-f]{64}$ ]] || [ "$actual" != "$expected" ]; then
        rm -rf "$tmp_dir"
        print_error "Xray SHA-256 verification failed. No files were installed."
        return 1
    fi
    print_success "Official SHA-256 verified"

    mkdir -p "$tmp_dir/unpacked"
    if ! unzip -q "$tmp_dir/$asset" xray -d "$tmp_dir/unpacked" \
            || [ ! -f "$tmp_dir/unpacked/xray" ]; then
        rm -rf "$tmp_dir"
        print_error "The verified Xray archive could not be extracted."
        return 1
    fi
    chmod 755 "$tmp_dir/unpacked/xray"
    if ! "$tmp_dir/unpacked/xray" version >/dev/null 2>&1; then
        rm -rf "$tmp_dir"
        print_error "The downloaded Xray binary failed its version check."
        return 1
    fi

    target_dir="${APP_DIR}/runtime/xray"
    target="${target_dir}/xray"
    install -d -o root -g root -m 755 "$target_dir"
    install -o root -g root -m 755 "$tmp_dir/unpacked/xray" "$target.new"
    mv -f "$target.new" "$target"
    rm -rf "$tmp_dir"
    set_eve_xray_binary "$target" || return 1

    systemctl daemon-reload
    if systemctl cat "${SERVICE_NAME}-telegram-egress.service" >/dev/null 2>&1; then
        systemctl restart "${SERVICE_NAME}-telegram-egress.service"
    else
        print_warning "Telegram egress service is not installed yet; run an Eve update or full install."
    fi
    print_success "Eve Xray runtime installed: $("$target" version 2>/dev/null | head -n 1)"
    print_success "Configured XRAY_BIN=${target}"
}

restart_telegram_egress_service() {
    print_header "Restart Telegram Egress"
    if ! systemctl cat "${SERVICE_NAME}-telegram-egress.service" >/dev/null 2>&1; then
        print_error "${SERVICE_NAME}-telegram-egress.service is not installed. Run Eve Update first."
        return 1
    fi
    systemctl restart "${SERVICE_NAME}-telegram-egress.service"
    if systemctl is-active --quiet "${SERVICE_NAME}-telegram-egress.service"; then
        print_success "Telegram egress worker is running"
    else
        print_error "Telegram egress worker failed to start"
        systemctl status "${SERVICE_NAME}-telegram-egress.service" --no-pager -l || true
        return 1
    fi
}

restart_telegram_bot_service() {
    print_header "Restart Telegram Bot"
    if ! systemctl cat "${SERVICE_NAME}-telegram-bot.service" >/dev/null 2>&1; then
        print_error "${SERVICE_NAME}-telegram-bot.service is not installed. Run Eve Update first."
        return 1
    fi
    systemctl restart "${SERVICE_NAME}-telegram-bot.service"
    if systemctl is-active --quiet "${SERVICE_NAME}-telegram-bot.service"; then
        print_success "Telegram bot polling worker is running"
    else
        print_error "Telegram bot polling worker failed to start"
        systemctl status "${SERVICE_NAME}-telegram-bot.service" --no-pager -l || true
        return 1
    fi
}

get_app_version() {
    local ver=""
    if [ -f "$APP_DIR/app.py" ]; then
        ver=$(grep -m1 'APP_VERSION' "$APP_DIR/app.py" 2>/dev/null | grep -oP '"[^"]+"' | tr -d '"' || true)
    fi
    [ -z "$ver" ] && ver="not installed"
    echo "$ver"
}

get_service_status() {
    if systemctl is-active --quiet "${SERVICE_NAME}" 2>/dev/null; then
        echo -e "${GREEN}● Running${NC}"
    else
        echo -e "${RED}● Stopped${NC}"
    fi
}

get_db_type() {
    if [ -f "$ENV_FILE" ]; then
        if grep -q '^DATABASE_URL=postgresql' "$ENV_FILE" 2>/dev/null; then
            echo "PostgreSQL"
        elif grep -q '^DATABASE_URL=sqlite' "$ENV_FILE" 2>/dev/null; then
            echo "SQLite"
        elif grep -q '^DATABASE_URL=' "$ENV_FILE" 2>/dev/null; then
            echo "Custom"
        else
            echo "SQLite (default)"
        fi
    else
        echo "Not installed"
    fi
}

probe_web_http() {
    command -v curl >/dev/null 2>&1 || return 1
    curl --noproxy '*' --silent --output /dev/null --write-out '%{http_code}' \
        --connect-timeout 1 --max-time 3 \
        -H 'Host: localhost' "http://127.0.0.1:${APP_PORT}/" 2>/dev/null
}

web_http_is_healthy() {
    [[ "$1" =~ ^[23][0-9][0-9]$ ]]
}

get_web_status() {
    local code
    if ! systemctl is-active --quiet "${SERVICE_NAME}.service" 2>/dev/null; then
        echo -e "${RED}● Web service stopped${NC}"
    elif code="$(probe_web_http)" && web_http_is_healthy "$code"; then
        echo -e "${GREEN}● Responding (HTTP ${code})${NC}"
    elif [[ "${code:-}" =~ ^[0-9][0-9][0-9]$ ]] && [ "$code" != 000 ]; then
        echo -e "${RED}● HTTP ${code}${NC}"
    else
        echo -e "${RED}● Not responding${NC}"
    fi
}

health_unit() {
    local label="$1" unit="$2" state
    if ! systemctl cat "$unit" >/dev/null 2>&1; then
        printf '  %-21s : not installed\n' "$label"
        return 2
    elif systemctl is-active --quiet "$unit"; then
        printf '  %-21s : running\n' "$label"
        return 0
    else
        state="$(systemctl is-active "$unit" 2>/dev/null || true)"
        printf '  %-21s : %s\n' "$label" "${state:-stopped}"
        return 1
    fi
}

health_report() {
    require_root
    print_header "Eve Health Check"
    local failures=0 code domain nginx_code usage unit
    echo "Services"
    health_unit "Web" "${SERVICE_NAME}.service" || failures=$((failures + 1))
    health_unit "Background" "${SERVICE_NAME}-background.service" || failures=$((failures + 1))
    health_unit "Nginx" "nginx.service" || failures=$((failures + 1))
    health_unit "Redis" "redis-server.service" || failures=$((failures + 1))
    if grep -q '^DATABASE_URL=postgresql' "$ENV_FILE" 2>/dev/null; then
        if command -v pg_isready >/dev/null 2>&1 && pg_isready -q; then
            printf '  %-21s : accepting connections\n' "PostgreSQL"
        else
            printf '  %-21s : unavailable\n' "PostgreSQL"
            failures=$((failures + 1))
        fi
    fi
    for unit in "${SERVICE_NAME}-telegram-egress.service" "${SERVICE_NAME}-telegram-bot.service"; do
        health_unit "$unit" "$unit" || true
    done

    echo
    echo "Requests"
    code="$(probe_web_http)" || code="000"
    if web_http_is_healthy "$code"; then
        printf '  %-21s : HTTP %s (OK)\n' "App on port ${APP_PORT}" "$code"
    else
        printf '  %-21s : HTTP %s (FAILED)\n' "App on port ${APP_PORT}" "$code"
        echo "    The web process may be running while its workers cannot answer requests."
        failures=$((failures + 1))
    fi
    if nginx -t >/dev/null 2>&1; then
        printf '  %-21s : valid\n' "Nginx config"
    else
        printf '  %-21s : invalid (run: nginx -t)\n' "Nginx config"
        failures=$((failures + 1))
    fi
    if [ ! -f "$NGINX_SITE_FILE" ]; then
        printf '  %-21s : missing (%s)\n' "Nginx site" "$NGINX_SITE_FILE"
        failures=$((failures + 1))
    fi
    domain="$(awk '$1 == "server_name" {gsub(";", "", $2); print $2; exit}' "$NGINX_SITE_FILE" 2>/dev/null)" || domain=""
    if [ -f "$NGINX_SITE_FILE" ] && [ -z "$domain" ]; then
        printf '  %-21s : no server_name configured\n' "Nginx site"
        failures=$((failures + 1))
    fi
    if [ -n "$domain" ] && grep -Eq '^[[:space:]]*listen[[:space:]]+[^;]*443' "$NGINX_SITE_FILE" 2>/dev/null \
        && command -v curl >/dev/null 2>&1; then
        nginx_code="$(curl --noproxy '*' --insecure --silent --output /dev/null --write-out '%{http_code}' \
            --connect-timeout 1 --max-time 4 --resolve "${domain}:443:127.0.0.1" "https://${domain}/" 2>/dev/null)" || nginx_code="000"
        if web_http_is_healthy "$nginx_code"; then
            printf '  %-21s : HTTP %s (OK)\n' "Local HTTPS" "$nginx_code"
        else
            printf '  %-21s : HTTP %s (FAILED)\n' "Local HTTPS" "$nginx_code"
            failures=$((failures + 1))
        fi
    elif [ -n "$domain" ] && command -v curl >/dev/null 2>&1; then
        nginx_code="$(curl --noproxy '*' --silent --output /dev/null --write-out '%{http_code}' \
            --connect-timeout 1 --max-time 4 -H "Host: ${domain}" http://127.0.0.1/ 2>/dev/null)" || nginx_code="000"
        if web_http_is_healthy "$nginx_code"; then
            printf '  %-21s : HTTP %s (OK)\n' "Local Nginx" "$nginx_code"
        else
            printf '  %-21s : HTTP %s (FAILED)\n' "Local Nginx" "$nginx_code"
            failures=$((failures + 1))
        fi
    fi
    usage="$(df -P "$APP_DIR" 2>/dev/null | awk 'NR == 2 {gsub("%", "", $5); print $5}')"
    if [[ "$usage" =~ ^[0-9]+$ ]]; then
        printf '  %-21s : %s%% used\n' "Disk" "$usage"
        if [ "$usage" -ge 90 ]; then failures=$((failures + 1)); fi
    fi
    echo
    if [ "$failures" -eq 0 ]; then
        print_success "Core checks passed. If the site is still unavailable externally, check DNS, firewall, and TLS."
    else
        print_error "${failures} required check(s) failed. Open recent logs below for details."
    fi
    return "$((failures > 0))"
}

restart_web_service() {
    require_root
    print_header "Restart Eve Web"
    if ! systemctl restart "${SERVICE_NAME}.service"; then
        print_error "Web service restart failed. Check: journalctl -u ${SERVICE_NAME} -n 50"
        return 1
    fi
    local attempt code
    for ((attempt = 1; attempt <= 20; attempt++)); do
        code="$(probe_web_http)" || code="000"
        if web_http_is_healthy "$code"; then
            print_success "Web is responding (HTTP ${code})."
            return 0
        fi
        sleep 1
    done
    print_error "Service started, but the web app is not answering requests."
    journalctl -u "${SERVICE_NAME}.service" -n 20 --no-pager
    return 1
}

restart_eve_workers() {
    require_root
    print_header "Restart Eve Workers"
    local unit failed=0
    for unit in "${SERVICE_NAME}-background.service" "${SERVICE_NAME}-telegram-egress.service" "${SERVICE_NAME}-telegram-bot.service"; do
        if systemctl cat "$unit" >/dev/null 2>&1; then
            if systemctl restart "$unit" && systemctl is-active --quiet "$unit"; then
                print_success "$unit running"
            else
                print_error "$unit failed; check journalctl -u $unit -n 50"
                failed=1
            fi
        else
            print_warning "$unit is not installed"
        fi
    done
    return "$failed"
}

reload_nginx_checked() {
    require_root
    print_header "Check and Reload Nginx"
    nginx -t || return 1
    systemctl reload nginx.service || return 1
    print_success "Nginx configuration is valid and has been reloaded."
}

operations_menu() {
    while true; do
        print_header "Health & Recovery"
        echo "  [1] Check services, app response, HTTPS, and disk"
        echo "  [2] Restart Eve web and verify response"
        echo "  [3] Restart Eve background and Telegram workers"
        echo "  [4] Test Nginx config and reload"
        echo "  [5] Recent web logs"
        echo "  [6] Recent Nginx errors"
        echo "  [0] Back"
        echo
        local choice
        read -rp "  Select option: " choice
        case "$choice" in
            1) health_report || true ;;
            2) restart_web_service || true ;;
            3) restart_eve_workers || true ;;
            4) reload_nginx_checked || true ;;
            5) journalctl -u "${SERVICE_NAME}.service" -n 60 --no-pager || true ;;
            6) tail -n 60 /var/log/nginx/error.log 2>/dev/null || true ;;
            0|b|B|q|Q) return 0 ;;
            *) print_error "Invalid option: $choice" ;;
        esac
        read -rp "  Press Enter to continue..." _dummy
    done
}

show_banner() {
    clear
    echo -e "${CYAN}${BOLD}"
    echo "   ███████╗██╗   ██╗███████╗"
    echo "   ██╔════╝██║   ██║██╔════╝"
    echo "   █████╗  ██║   ██║█████╗"
    echo "   ██╔══╝  ╚██╗ ██╔╝██╔══╝"
    echo "   ███████╗ ╚████╔╝ ███████╗"
    echo -e "   ╚══════╝  ╚═══╝  ╚══════╝  ${NC}${BOLD}X-UI Manager${NC}"
    echo -e "${NC}"
    echo -e "  ${DIM}  github.com/aibedini/eve   by aibedini${NC}"
    echo -e "  ${DIM}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
    printf "  %-12s : %s\n"  "Version"  "$(get_app_version)"
    printf "  %-12s : " "Web process"; echo -e "$(get_service_status)"
    printf "  %-12s : " "Website";     echo -e "$(get_web_status)"
    printf "  %-12s : %s\n"  "Port"     "${APP_PORT}"
    printf "  %-12s : %s\n"  "Database" "$(get_db_type)"
    printf "  %-12s : " "Xray";     echo -e "$(get_xray_status)"
    echo -e "  ${DIM}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
    echo
}

# ──────────────────────────────────────────────────────────────
# Install the 'eve' CLI command to /usr/local/bin/eve
# ──────────────────────────────────────────────────────────────

install_eve_cli() {
    local TARGET="/usr/local/bin/eve"
    # The synced application is authoritative. $0 may still be the old CLI
    # path while an update runner is executing, which made cp target itself and
    # left the menu script one version behind.
    local SRC="$APP_DIR/setup.sh"
    [ -f "$SRC" ] || SRC="$0"
    if [ -n "${EVE_LATEST_SETUP_SCRIPT:-}" ] && [ -f "$EVE_LATEST_SETUP_SCRIPT" ]; then
        SRC="$EVE_LATEST_SETUP_SCRIPT"
    fi

    # When piped through bash (e.g. curl | bash), $0 is /dev/stdin
    if [ ! -f "$SRC" ] || [[ "$SRC" == /dev/std* ]] || [[ "$SRC" == /proc/* ]]; then
        if is_offline_mode; then
            print_warning "Offline mode: eve CLI not auto-installed (piped run detected)."
            print_warning "  Run manually: cp /path/to/setup.sh /usr/local/bin/eve && chmod +x /usr/local/bin/eve"
            return
        fi
        print_warning "Cannot copy piped script — installing CLI from the synced application..."
        if [ -f "$APP_DIR/setup.sh" ] && cp "$APP_DIR/setup.sh" "$TARGET"; then
            chmod +x "$TARGET"
            print_success "eve CLI installed — type 'eve' to manage your panel"
        else
            print_warning "Could not install eve CLI from $APP_DIR/setup.sh"
        fi
        return
    fi

    if [ "$(readlink -f "$SRC" 2>/dev/null)" = "$(readlink -f "$TARGET" 2>/dev/null)" ]; then
        chmod +x "$TARGET"
        print_success "eve CLI already current"
    elif cp "$SRC" "$TARGET" && chmod +x "$TARGET"; then
        print_success "eve CLI installed — type 'eve' to manage your panel"
    else
        print_warning "Could not install eve CLI (permission denied?)"
    fi

    # TLS keys are host-managed and never readable by the application user.
    mkdir -p /etc/ssl/eve-manager
    chown root:root /etc/ssl/eve-manager
    chmod 700 /etc/ssl/eve-manager
    print_success "/etc/ssl/eve-manager/ ready (host-managed)"

    # Minimal sudoers: only what the panel actually needs
    # - nginx reload/test/config-write for SSL apply and domain changes
    # No wildcard arguments: sudo's * also matches spaces and "../", so a rule
    # like "cat /etc/letsencrypt/live/*/fullchain.pem" can read any root file.
    local SUDOERS_FILE="/etc/sudoers.d/eve-ssl"
    cat > "$SUDOERS_FILE" <<EOF
# Eve Manager — minimal sudo for SSL + nginx management
${APP_USER} ALL=(root) NOPASSWD: /bin/systemctl reload nginx
${APP_USER} ALL=(root) NOPASSWD: /usr/sbin/nginx -t
${APP_USER} ALL=(root) NOPASSWD: /usr/bin/tee /etc/nginx/sites-available/${SERVICE_NAME}
${APP_USER} ALL=(root) NOPASSWD: /usr/bin/tee /etc/eve-manager/domain
EOF
    chmod 440 "$SUDOERS_FILE"
    print_success "Sudoers entry created: /etc/sudoers.d/eve-ssl"
    revoke_unsafe_sudoers
}

# Remove sudo grants older releases installed that let the app user act as root
# with arbitrary arguments (cp/chmod/chown/mkdir anywhere, wildcard cat).
revoke_unsafe_sudoers() {
    local f="/etc/sudoers.d/eve-nginx"
    if [ -f "$f" ] && grep -q 'NOPASSWD: /bin/cp, /bin/mkdir, /bin/chmod, /bin/chown' "$f"; then
        sed -i '\#NOPASSWD: /bin/cp, /bin/mkdir, /bin/chmod, /bin/chown#d' "$f"
        if visudo -cf "$f" >/dev/null 2>&1; then
            print_success "Removed unrestricted cp/chmod/chown sudo grant"
        else
            rm -f "$f"
            print_warning "Removed invalid $f"
        fi
    fi
    for f in /etc/sudoers.d/eve-ssl /etc/sudoers.d/eve-nginx; do
        [ -f "$f" ] || continue
        if grep -q 'NOPASSWD: /bin/cat ' "$f"; then
            sed -i '\#NOPASSWD: /bin/cat #d' "$f"
            visudo -cf "$f" >/dev/null 2>&1 || rm -f "$f"
        fi
    done
}

# ──────────────────────────────────────────────────────────────
# Offline update — apply a ZIP file without touching GitHub
# ──────────────────────────────────────────────────────────────

offline_update() {
    require_root
    print_header "Offline Update (from ZIP)"

    echo -e "  Upload the release ZIP to the server (SCP/SFTP), then choose this option."
    echo -e "  ZIP must contain full project files (app.py, templates/, static/, ...)."
    echo -e "  Optional: include a ${CYAN}wheels/${NC} folder (.whl files) for fully offline pip install."
    echo

    # Auto-detect ZIP in common locations
    local ZIP_PATH=""
    for _f in "/root/eve-update.zip" "/root/eve.zip" "$HOME/eve-update.zip" "$HOME/eve.zip" "/tmp/eve-update.zip"; do
        if [ -f "$_f" ]; then
            ZIP_PATH="$_f"
            print_success "Auto-detected ZIP: $ZIP_PATH"
            break
        fi
    done

    if [ -z "$ZIP_PATH" ]; then
        ZIP_PATH=$(find /root /tmp -maxdepth 1 -name "eve*.zip" 2>/dev/null | sort | head -1 || true)
        [ -n "$ZIP_PATH" ] && print_success "Found ZIP: $ZIP_PATH"
    fi

    if [ -z "$ZIP_PATH" ]; then
        read -rp "  Enter full path to ZIP file: " ZIP_PATH
        ZIP_PATH="${ZIP_PATH// /}"
    fi

    if [ -z "$ZIP_PATH" ] || [ ! -f "$ZIP_PATH" ]; then
        print_error "ZIP not found: ${ZIP_PATH:-<none>}"
        echo
        echo -e "  ${DIM}How to upload:   scp eve-update.zip root@YOUR_SERVER:/root/${NC}"
        echo
        return 1
    fi

    if ! command -v unzip >/dev/null 2>&1; then
        print_warning "unzip not installed — installing..."
        apt-get install -y -qq unzip
    fi

    local TMPDIR
    TMPDIR=$(mktemp -d /tmp/eve-update-XXXXXX)
    print_warning "Extracting $ZIP_PATH ..."
    if ! unzip -q "$ZIP_PATH" -d "$TMPDIR"; then
        print_error "Failed to extract ZIP"
        rm -rf "$TMPDIR"
        return 1
    fi

    # GitHub source ZIPs contain one sub-folder (e.g. eve-xui-manager-main/)
    local EXTRACT_ROOT="$TMPDIR"
    local _subdirs
    _subdirs=$(find "$TMPDIR" -maxdepth 1 -mindepth 1 -type d | wc -l)
    if [ "$_subdirs" -eq 1 ]; then
        EXTRACT_ROOT=$(find "$TMPDIR" -maxdepth 1 -mindepth 1 -type d | head -1)
    fi

    if [ ! -f "$EXTRACT_ROOT/app.py" ]; then
        print_error "Invalid ZIP — app.py not found inside archive"
        rm -rf "$TMPDIR"
        return 1
    fi

    # Backup (skip .env, database, venv). Free stale copies first so the new
    # backup cannot turn a nearly-full disk into an outage.
    local BAK_TS; BAK_TS="$(date +%s)"
    prune_app_backups 1
    print_warning "Backing up current installation..."
    if rsync -a \
        --exclude='.env' --exclude='instance/' --exclude='venv/' \
        "$APP_DIR/" "${APP_DIR}.bak.${BAK_TS}/" 2>/dev/null; then
        print_success "Backup saved to ${APP_DIR}.bak.${BAK_TS}"
        prune_app_backups 2
    else
        print_warning "Backup failed (continuing)"
    fi

    print_warning "Stopping service..."
    systemctl stop "${SERVICE_NAME}" 2>/dev/null || true

    print_warning "Applying update files..."
    rsync -a \
        --exclude='.env' \
        --exclude='instance/' \
        --exclude='venv/' \
        "$EXTRACT_ROOT/" "$APP_DIR/"
    chown -R "$APP_USER:$APP_USER" "$APP_DIR"
    print_success "Files synced"

    # ── Python packages ──────────────────────────────────────────────────
    # Prefer bundled wheels (fully offline). Only touch the network if wheels
    # are absent AND the server actually has internet — otherwise an air-gapped
    # box would hang for many minutes on pip retries.
    local _pkgs_done=false
    if [ -d "$EXTRACT_ROOT/wheels" ]; then
        WHEELS_COUNT=$(find "$EXTRACT_ROOT/wheels" -name '*.whl' -o -name '*.tar.gz' 2>/dev/null | wc -l)
        if [ "$WHEELS_COUNT" -gt 5 ]; then
            print_warning "Installing Python packages from bundled wheels ($WHEELS_COUNT files)..."
            if sudo -u "$APP_USER" bash -c \
                "source $APP_DIR/venv/bin/activate && \
                 pip install --no-index --find-links='$EXTRACT_ROOT/wheels' \
                 --require-hashes -r '$APP_DIR/requirements.lock' --retries 1"; then
                print_success "Python packages installed from wheels (offline)"
                _pkgs_done=true
            else
                print_warning "Some wheels missing — will check for internet."
            fi
        else
            print_warning "wheels/ folder exists but too few packages ($WHEELS_COUNT < 5)"
        fi
    fi

    if [ "$_pkgs_done" != true ]; then
        # Are the core deps already satisfied? (offline update of code only)
        if sudo -u "$APP_USER" bash -c "source $APP_DIR/venv/bin/activate && python -c 'import flask, sqlalchemy, psycopg2' >/dev/null 2>&1"; then
            print_success "Core Python packages already present — skipping pip."
            _pkgs_done=true
        fi
    fi

    if [ "$_pkgs_done" != true ]; then
        if _have_internet; then
            print_warning "Installing/updating packages from online sources..."
            # Hard timeout so this can NEVER hang the whole update, even if the
            # network drops mid-install.
            timeout 120 sudo -u "$APP_USER" bash -c \
                "source $APP_DIR/venv/bin/activate && \
                 pip install --timeout 15 --retries 2 --require-hashes -r '$APP_DIR/requirements.lock' 2>&1 | tail -10" \
              || print_warning "pip install skipped/failed (timeout or offline). Continuing with existing packages."
            print_success "Python packages updated/installed"
        else
            print_warning "No internet detected — skipping online pip (offline server)."
            echo -e "  ${DIM}To add new dependencies offline, include a wheels/ folder in the ZIP,${NC}"
            echo -e "  ${DIM}or use the standalone Redis add-on (redis-offline-*.tar.gz).${NC}"
        fi
    fi

    # DB migrations
    print_warning "Running database migrations..."
    if ! run_migrations; then
        _offer_rollback "${APP_DIR}.bak.${BAK_TS}"
        rm -rf "$TMPDIR"
        return 1
    fi
    setup_systemd false

    # Update eve CLI from the ZIP
    if [ -f "$EXTRACT_ROOT/setup.sh" ]; then
        print_warning "Updating eve CLI..."
        cp "$EXTRACT_ROOT/setup.sh" /usr/local/bin/eve
        chmod +x /usr/local/bin/eve
        print_success "eve CLI updated"
    fi

    print_warning "Starting service..."
    restart_eve_runtime_services
    sleep 2
    if systemctl is-active --quiet "${SERVICE_NAME}"; then
        print_success "Service is running"
        start_maintenance_service
    else
        print_error "Service failed to start"
        print_warning "Logs: journalctl -u ${SERVICE_NAME} -n 50"
    fi

    rm -rf "$TMPDIR"
    echo
    print_success "Offline update complete!"
    echo -e "  ${DIM}Backup : ${APP_DIR}.bak.${BAK_TS}${NC}"
    echo -e "  ${DIM}Logs   : journalctl -u ${SERVICE_NAME} -f${NC}"
}

# ──────────────────────────────────────────────────────────────
# Full Offline Install — runs entire setup from local bundle
# ──────────────────────────────────────────────────────────────

full_offline_install() {
    require_root
    OFFLINE_MODE=true
    detect_os
    resolve_offline_root
    ask_domain
    prompt_admin_credentials
    ask_database_type
    install_dependencies        # → install_offline_apt_dependencies
    create_app_user
    prepare_directories
    clone_or_update_repo_from_local_bundle
    [ "$DB_TYPE" = "postgres" ] && setup_postgresql_for_install
    create_env_file
    ensure_server_password_key
    setup_python_env            # → offline wheels + bundled Python 3.11
    setup_systemd
    ensure_systemd_envfile_evemanager
    setup_nginx
    install_eve_cli
    print_header "Offline Installation Complete!"
    echo -e "  URL      : http://${DOMAIN}"
    echo -e "  Admin    : ${ADMIN_USERNAME}"
    echo -e "  Password : ${ADMIN_PASS}"
    [ "$DB_TYPE" = "postgres" ] && echo -e "  DB URL   : ${DATABASE_URL}"
    echo -e "  Logs     : journalctl -u ${SERVICE_NAME} -f"
    echo -e "  CLI      : type 'eve' to manage this panel"
}

# ──────────────────────────────────────────────────────────────
# Eve Pulse — config health monitor (pulse_runner.py bridge)
# ──────────────────────────────────────────────────────────────

pulse_runner_exec() {
    # Run pulse_runner.py as the app user with the panel .env loaded
    # (DATABASE_URL, XRAY_BIN), mirroring the maintenance.py invocation.
    local quoted
    printf -v quoted '%q ' "$@"
    sudo -u "$APP_USER" bash -c "set -a; [ -f '$ENV_FILE' ] && source '$ENV_FILE' || true; set +a; cd '$APP_DIR' && export DISABLE_BACKGROUND_THREADS=true && '${APP_DIR}/venv/bin/python' '${APP_DIR}/pulse_runner.py' $quoted"
}

pulse_check_prereqs() {
    if [ ! -x "${APP_DIR}/venv/bin/python" ] || [ ! -f "${APP_DIR}/pulse_runner.py" ]; then
        print_error "pulse_runner.py not found — this Eve install is missing Pulse."
        print_warning "Run an Eve update first (menu option [2])."
        return 1
    fi
    if ! find_xray_binary >/dev/null 2>&1; then
        print_error "Xray runtime not found."
        print_warning "Install it first with menu option [x] or: eve --install-xray"
        return 1
    fi
    return 0
}

pulse_pick_server() {
    # Sets PULSE_SERVER_ID; returns 1 on cancel/failure.
    PULSE_SERVER_ID=""
    local json
    json=$(pulse_runner_exec list-servers 2>/dev/null) || true
    if ! printf '%s' "$json" | grep -q '"servers"'; then
        print_error "Could not list servers (is the panel database reachable?)."
        return 1
    fi
    local -a ids=() names=()
    while IFS=$'\t' read -r sid sname; do
        [ -n "$sid" ] || continue
        ids+=("$sid"); names+=("$sname")
    done < <(printf '%s' "$json" | python3 -c '
import json, sys
for s in json.load(sys.stdin).get("servers", []):
    print("%d\t%s" % (s["id"], s["name"]))
')
    if [ ${#ids[@]} -eq 0 ]; then
        print_error "No enabled servers found."
        return 1
    fi
    local i pick
    for i in "${!ids[@]}"; do
        echo -e "   ${GREEN}[$((i+1))]${NC}  ${names[$i]} ${DIM}(id ${ids[$i]})${NC}"
    done
    read -rp "  Select server [1-${#ids[@]}] (empty = cancel): " pick
    if ! [[ "$pick" =~ ^[0-9]+$ ]] || [ "$pick" -lt 1 ] || [ "$pick" -gt ${#ids[@]} ]; then
        return 1
    fi
    PULSE_SERVER_ID="${ids[$((pick-1))]}"
    return 0
}

pulse_pick_inbound() {
    # Sets PULSE_INBOUND_ID to an inbound id or "all"; returns 1 on cancel/failure.
    PULSE_INBOUND_ID=""
    local json
    json=$(pulse_runner_exec list-inbounds --server-id "$1" 2>/dev/null) || true
    if ! printf '%s' "$json" | grep -q '"inbounds"'; then
        local err
        err=$(printf '%s' "$json" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("error","unknown error"))' 2>/dev/null || true)
        print_error "Could not list inbounds: ${err:-unknown error}"
        return 1
    fi
    local -a ids=() labels=()
    while IFS=$'\t' read -r iid ilabel; do
        [ -n "$iid" ] || continue
        ids+=("$iid"); labels+=("$ilabel")
    done < <(printf '%s' "$json" | python3 -c '
import json, sys
for i in json.load(sys.stdin).get("inbounds", []):
    print("%s\t%s:%s (%s clients)" % (i["id"], i["protocol"], i["remark"], i["clients"]))
')
    if [ ${#ids[@]} -eq 0 ]; then
        print_error "No inbounds found on this server."
        return 1
    fi
    echo -e "   ${GREEN}[a]${NC}  ALL inbounds"
    local i pick
    for i in "${!ids[@]}"; do
        echo -e "   ${GREEN}[$((i+1))]${NC}  ${labels[$i]}"
    done
    read -rp "  Select inbound (empty = cancel): " pick
    if [ "$pick" = "a" ] || [ "$pick" = "A" ]; then
        PULSE_INBOUND_ID="all"
        return 0
    fi
    if ! [[ "$pick" =~ ^[0-9]+$ ]] || [ "$pick" -lt 1 ] || [ "$pick" -gt ${#ids[@]} ]; then
        return 1
    fi
    PULSE_INBOUND_ID="${ids[$((pick-1))]}"
    return 0
}

pulse_print_run_results() {
    python3 - "$1" <<'PY'
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        data = json.load(handle)
except Exception as exc:
    print("  x could not parse pulse output: %s" % exc)
    sys.exit(1)

if data.get("error"):
    print("  x %s" % data["error"])
    sys.exit(1)

summary = data.get("summary") or {}
print("  Run #%s - %s [%s] probed %s/%s configs" % (
    data.get("run_id"), (data.get("server") or {}).get("name"),
    data.get("profile"), data.get("probed"), data.get("total_available")))
print("  healthy: %s  degraded: %s  down: %s" % (
    summary.get("healthy", 0), summary.get("degraded", 0), summary.get("down", 0)))
print()


def fmt(value, width):
    if value is None:
        return " " * (width - 1) + "-"
    return "%*.1f" % (width, value)


print("  %-32s %-9s %8s %7s %8s  %s" % ("CONFIG", "VERDICT", "LAT ms", "LOSS %", "Mbps", "FAILED SITES"))
print("  " + "-" * 78)
for row in data.get("results", []):
    label = (row.get("label") or "")[:32]
    sites = ",".join(row.get("failed_sites") or []) or "-"
    if row.get("error") and sites == "-":
        sites = "err: %s" % str(row["error"])[:40]
    print("  %-32s %-9s %s %s %s  %s" % (
        label, row.get("verdict") or "?",
        fmt(row.get("latency_avg_ms"), 8), fmt(row.get("loss_pct"), 7),
        fmt(row.get("download_mbps"), 8), sites))

for warning in data.get("warnings") or []:
    print("  ! %s" % warning)
PY
}

pulse_run_probe() {
    print_header "Pulse — Run Probe"
    pulse_check_prereqs || return 1
    if ! pulse_pick_server; then
        print_warning "Cancelled."
        return 1
    fi
    local server_id="$PULSE_SERVER_ID"
    if ! pulse_pick_inbound "$server_id"; then
        print_warning "Cancelled."
        return 1
    fi

    local profile limit
    read -rp "  Profile [quick/full] (default quick): " profile
    [ "$profile" = "full" ] || profile="quick"

    local -a site_args=()
    if [ -s "$PULSE_SITES_FILE" ]; then
        site_args+=(--sites-file "$PULSE_SITES_FILE")
        echo -e "  ${DIM}Using site checklist: $PULSE_SITES_FILE${NC}"
    fi
    local custom_site
    while true; do
        read -rp "  Extra site check name=url[::expect] (empty = done): " custom_site
        [ -n "$custom_site" ] || break
        site_args+=(--site "$custom_site")
    done

    read -rp "  Max configs to probe [10]: " limit
    limit="${limit:-10}"

    local -a cmd=(run --server-id "$server_id" --profile "$profile" --limit "$limit")
    if [ "$PULSE_INBOUND_ID" = "all" ]; then
        cmd+=(--all-inbounds)
    else
        cmd+=(--inbound-id "$PULSE_INBOUND_ID")
    fi
    cmd+=("${site_args[@]}")

    echo
    print_warning "Probing (live progress below; this can take a while)..."
    local tmp_json rc
    tmp_json=$(mktemp /tmp/eve-pulse-run-XXXXXX.json) || return 1
    rc=0
    pulse_runner_exec "${cmd[@]}" > "$tmp_json" || rc=$?
    echo
    pulse_print_run_results "$tmp_json"
    rm -f "$tmp_json"
    if [ $rc -gt 1 ]; then
        return 1
    fi
    return 0
}

pulse_show_history() {
    print_header "Pulse — History"
    if [ ! -x "${APP_DIR}/venv/bin/python" ] || [ ! -f "${APP_DIR}/pulse_runner.py" ]; then
        print_error "pulse_runner.py not found — run an Eve update first (menu option [2])."
        return 1
    fi
    local filter
    read -rp "  Server ID filter (empty = all): " filter
    local -a cmd=(history --limit 20)
    if [[ "$filter" =~ ^[0-9]+$ ]]; then
        cmd+=(--server-id "$filter")
    fi
    local tmp_json rc
    tmp_json=$(mktemp /tmp/eve-pulse-hist-XXXXXX.json) || return 1
    rc=0
    pulse_runner_exec "${cmd[@]}" > "$tmp_json" || rc=$?
    if [ $rc -ne 0 ]; then
        print_error "Could not read history."
        rm -f "$tmp_json"
        return 1
    fi
    python3 - "$tmp_json" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
runs = data.get("runs") or []
if not runs:
    print("  (no pulse runs yet)")
for run in runs:
    s = run.get("summary") or {}
    print("  #%-4s %-19s %-20s %-8s %-6s %-8s ok=%s deg=%s down=%s" % (
        run.get("id"), str(run.get("created_at") or "?")[:19],
        str(run.get("server_name") or "?")[:20], run.get("scope"),
        run.get("profile"), run.get("status"),
        s.get("healthy", 0), s.get("degraded", 0), s.get("down", 0)))
PY
    rm -f "$tmp_json"
}

pulse_sites_menu() {
    while true; do
        print_header "Pulse — Site Checklist"
        echo -e "  ${DIM}File: $PULSE_SITES_FILE (one name=url[::expect] per line)${NC}"
        local n=0 line
        if [ -s "$PULSE_SITES_FILE" ]; then
            while IFS= read -r line; do
                case "$line" in ''|\#*) continue ;; esac
                n=$((n+1))
                echo -e "   ${GREEN}[$n]${NC}  $line"
            done < "$PULSE_SITES_FILE"
        fi
        [ $n -eq 0 ] && echo -e "  ${DIM}(empty)${NC}"
        echo
        echo -e "   ${GREEN}[a]${NC}  Add site"
        echo -e "   ${GREEN}[d]${NC}  Delete site by number"
        echo -e "   ${DIM}[b]${NC}  Back"
        read -rp "  Select option: " schoice
        case "$schoice" in
            a|A)
                local new_site
                read -rp "  Site (name=url[::expect]): " new_site
                if [ -n "$new_site" ]; then
                    mkdir -p "$(dirname "$PULSE_SITES_FILE")"
                    touch "$PULSE_SITES_FILE"
                    echo "$new_site" >> "$PULSE_SITES_FILE"
                    chown "$APP_USER:$APP_USER" "$PULSE_SITES_FILE" 2>/dev/null || true
                    chmod 644 "$PULSE_SITES_FILE" 2>/dev/null || true
                    print_success "Added."
                fi
                ;;
            d|D)
                local del
                read -rp "  Number to delete: " del
                if [[ "$del" =~ ^[0-9]+$ ]] && [ -s "$PULSE_SITES_FILE" ]; then
                    local tmp
                    tmp=$(mktemp /tmp/eve-pulse-sites-XXXXXX) || continue
                    n=0
                    : > "$tmp"
                    while IFS= read -r line; do
                        case "$line" in ''|\#*) continue ;; esac
                        n=$((n+1))
                        [ "$n" -eq "$del" ] || echo "$line" >> "$tmp"
                    done < "$PULSE_SITES_FILE"
                    cat "$tmp" > "$PULSE_SITES_FILE"
                    rm -f "$tmp"
                    print_success "Deleted."
                fi
                ;;
            b|B|q|Q)
                return 0
                ;;
            *)
                print_error "Invalid option: $schoice"
                ;;
        esac
    done
}

pulse_menu() {
    require_root
    while true; do
        print_header "Pulse — Config Health Monitor"
        echo -e "   ${MAGENTA}[1]${NC}  Run probe"
        echo -e "   ${MAGENTA}[2]${NC}  History"
        echo -e "   ${MAGENTA}[3]${NC}  Site checklist"
        echo -e "   ${DIM}[4]${NC}  Back"
        echo
        read -rp "  Select option: " pchoice
        case "$pchoice" in
            1) pulse_run_probe ;;
            2) pulse_show_history ;;
            3) pulse_sites_menu ;;
            4|b|B|q|Q) return 0 ;;
            *) print_error "Invalid option: $pchoice" ;;
        esac
    done
}

# ──────────────────────────────────────────────────────────────
# BNQO — network link monitor (agent installer over SSH)
#
# Enroll tokens are minted in the web UI (/pulse/links → "New enroll token")
# because token creation requires a logged-in session; the CLI deliberately
# has no auth bypass into the Flask app. See docs/bnqo/EVE_API_CONTRACT.md.
# ──────────────────────────────────────────────────────────────

BNQO_INSTALLER_LOCAL=""
BNQO_SSH_PASS=""

bnqo_find_installer() {
    # Sets BNQO_INSTALLER_LOCAL; returns 1 if install.sh is not on disk.
    BNQO_INSTALLER_LOCAL=""
    local candidate
    for candidate in \
        "${APP_DIR}/static/app-files/bnqo/install.sh" \
        "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/static/app-files/bnqo/install.sh"; do
        if [ -f "$candidate" ]; then
            BNQO_INSTALLER_LOCAL="$candidate"
            return 0
        fi
    done
    print_error "static/app-files/bnqo/install.sh not found (looked in ${APP_DIR} and the script directory)."
    print_warning "Run an Eve update first (menu option [2])."
    return 1
}

bnqo_detect_eve_origin() {
    # Best-effort panel origin on stdout (scheme://domain); rc 1 if unknown.
    local domain="" scheme="http"
    if [ -r /etc/eve-manager/domain ]; then
        domain=$(tr -d '\r\n' < /etc/eve-manager/domain)
    fi
    if [ -z "$domain" ] && [ -f "/etc/nginx/sites-available/${SERVICE_NAME}" ]; then
        domain=$(grep "server_name" "/etc/nginx/sites-available/${SERVICE_NAME}" | head -n 1 | awk '{print $2}' | tr -d ';')
    fi
    [ -n "$domain" ] || return 1
    if [ -f "/etc/letsencrypt/live/${domain}/fullchain.pem" ] \
        || grep -q "ssl_certificate" "/etc/nginx/sites-available/${SERVICE_NAME}" 2>/dev/null; then
        scheme="https"
    fi
    printf '%s://%s' "$scheme" "$domain"
}

bnqo_prompt_eve_origin() {
    # Sets BNQO_EVE_ORIGIN; returns 1 if empty.
    BNQO_EVE_ORIGIN=""
    local detected="" input=""
    detected=$(bnqo_detect_eve_origin || true)
    if [ -n "$detected" ]; then
        read -rp "  Panel origin [${detected}]: " input
        BNQO_EVE_ORIGIN="${input:-$detected}"
    else
        read -rp "  Panel origin (e.g. https://panel.example.com): " BNQO_EVE_ORIGIN
    fi
    BNQO_EVE_ORIGIN="${BNQO_EVE_ORIGIN%/}"
    if [ -z "$BNQO_EVE_ORIGIN" ]; then
        print_error "Panel origin is required."
        return 1
    fi
    return 0
}

bnqo_prompt_enroll_token() {
    # Sets BNQO_ENROLL_TOKEN_IN; returns 1 if empty.
    BNQO_ENROLL_TOKEN_IN=""
    echo -e "  ${DIM}Enroll tokens are single-use and are created in the web UI:${NC}"
    echo -e "  ${DIM}  /pulse/links → \"New enroll token\" (pick the role, copy the token).${NC}"
    read -rp "  Enroll token: " BNQO_ENROLL_TOKEN_IN
    if [ -z "$BNQO_ENROLL_TOKEN_IN" ]; then
        print_error "Enroll token is required (generate one in the web UI first)."
        return 1
    fi
    return 0
}

bnqo_ssh_auth() {
    # $1=user@host $2=port — probe key auth, else offer sshpass password.
    # Sets BNQO_SSH_PASS (empty = key auth). Returns 1 when no auth works.
    BNQO_SSH_PASS=""
    local target="$1" port="$2"
    if ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 -p "$port" "$target" true 2>/dev/null; then
        print_success "SSH key authentication works."
        return 0
    fi
    if command -v sshpass >/dev/null 2>&1; then
        local pass=""
        read -rsp "  No SSH key access. Password for ${target}: " pass
        echo
        if [ -n "$pass" ] && SSHPASS="$pass" sshpass -e ssh -o StrictHostKeyChecking=accept-new -o NumberOfPasswordPrompts=1 -o ConnectTimeout=10 -p "$port" "$target" true 2>/dev/null; then
            BNQO_SSH_PASS="$pass"
            print_success "Password authentication works."
            return 0
        fi
        print_error "Password authentication failed."
        return 1
    fi
    print_error "No SSH key access to ${target} and 'sshpass' is not installed."
    echo -e "  ${DIM}Set up key auth, then retry:${NC}"
    echo -e "  ${DIM}  ssh-keygen -t ed25519   (if you have no key yet)${NC}"
    echo -e "  ${DIM}  ssh-copy-id -p ${port} ${target}${NC}"
    return 1
}

bnqo_ssh_run() {
    # $1=user@host $2=port $3=remote command string
    local target="$1" port="$2" rcmd="$3"
    if [ -n "$BNQO_SSH_PASS" ]; then
        SSHPASS="$BNQO_SSH_PASS" sshpass -e ssh -o StrictHostKeyChecking=accept-new -o NumberOfPasswordPrompts=1 -p "$port" "$target" "$rcmd"
    else
        ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -p "$port" "$target" "$rcmd"
    fi
}

bnqo_scp_push() {
    # $1=local file $2=user@host $3=port $4=remote path
    local src="$1" target="$2" port="$3" dst="$4"
    if [ -n "$BNQO_SSH_PASS" ]; then
        SSHPASS="$BNQO_SSH_PASS" sshpass -e scp -o StrictHostKeyChecking=accept-new -o NumberOfPasswordPrompts=1 -P "$port" "$src" "${target}:${dst}"
    else
        scp -o BatchMode=yes -o StrictHostKeyChecking=accept-new -P "$port" "$src" "${target}:${dst}"
    fi
}

bnqo_ssh_prompt_target() {
    # Sets BNQO_TARGET / BNQO_TARGET_USER / BNQO_TARGET_PORT; returns 1 if invalid.
    BNQO_TARGET=""; BNQO_TARGET_USER="root"; BNQO_TARGET_PORT="22"
    local host=""
    read -rp "  Target host (IP or hostname): " host
    if [ -z "$host" ]; then
        print_error "Target host is required."
        return 1
    fi
    read -rp "  SSH user [root]: " BNQO_TARGET_USER
    BNQO_TARGET_USER="${BNQO_TARGET_USER:-root}"
    read -rp "  SSH port [22]: " BNQO_TARGET_PORT
    BNQO_TARGET_PORT="${BNQO_TARGET_PORT:-22}"
    BNQO_TARGET="${BNQO_TARGET_USER}@${host}"
    return 0
}

bnqo_remote_sudo_prefix() {
    # root needs no sudo; other users do.
    if [ "$BNQO_TARGET_USER" = "root" ]; then
        printf ''
    else
        printf 'sudo '
    fi
}

bnqo_install_remote() {
    print_header "BNQO — Install Agent over SSH"
    bnqo_find_installer || return 0
    bnqo_ssh_prompt_target || return 0
    bnqo_ssh_auth "$BNQO_TARGET" "$BNQO_TARGET_PORT" || return 0

    local remote_host=""
    remote_host=$(bnqo_ssh_run "$BNQO_TARGET" "$BNQO_TARGET_PORT" "hostname -s" 2>/dev/null || true)

    local role="" agent_name=""
    read -rp "  Agent role [iran/outside/relay] (default outside): " role
    role="${role:-outside}"
    case "$role" in
        iran|outside|relay) ;;
        *) print_error "Role must be one of: iran, outside, relay."; return 0 ;;
    esac
    if [ -n "$remote_host" ]; then
        read -rp "  Agent name [${remote_host}]: " agent_name
        agent_name="${agent_name:-$remote_host}"
    else
        read -rp "  Agent name: " agent_name
    fi
    if [ -z "$agent_name" ]; then
        print_error "Agent name is required."
        return 0
    fi
    bnqo_prompt_eve_origin || return 0
    bnqo_prompt_enroll_token || return 0

    print_warning "Uploading installer to ${BNQO_TARGET}:/tmp/bnqo-install.sh ..."
    if ! bnqo_scp_push "$BNQO_INSTALLER_LOCAL" "$BNQO_TARGET" "$BNQO_TARGET_PORT" "/tmp/bnqo-install.sh"; then
        print_error "scp failed — check SSH access."
        return 0
    fi

    local remote_cmd
    remote_cmd="$(bnqo_remote_sudo_prefix)env BNQO_EVE_URL=$(printf '%q' "$BNQO_EVE_ORIGIN") BNQO_ENROLL_TOKEN=$(printf '%q' "$BNQO_ENROLL_TOKEN_IN") BNQO_ROLE=$(printf '%q' "$role") BNQO_AGENT_NAME=$(printf '%q' "$agent_name") bash /tmp/bnqo-install.sh"
    echo
    print_warning "Running installer on ${BNQO_TARGET} (output below)..."
    echo
    if bnqo_ssh_run "$BNQO_TARGET" "$BNQO_TARGET_PORT" "$remote_cmd"; then
        echo
        print_success "BNQO agent installed on ${BNQO_TARGET} (name: ${agent_name}, role: ${role})."
        echo -e "  ${DIM}It should appear shortly in the web UI at ${BNQO_EVE_ORIGIN}/pulse/links${NC}"
    else
        echo
        print_error "Remote install failed — see the output above."
        print_warning "Re-run with a fresh enroll token (tokens are single-use)."
    fi
}

bnqo_show_install_command() {
    print_header "BNQO — Manual Install Command"
    local origin=""
    origin=$(bnqo_detect_eve_origin || true)
    [ -n "$origin" ] || origin="https://YOUR-EVE-PANEL"
    echo -e "  ${DIM}For servers without SSH access: mint an enroll token in the web UI${NC}"
    echo -e "  ${DIM}(/pulse/links → \"New enroll token\"), then run this ON the target server:${NC}"
    echo
    echo "  curl -fsSL ${origin}/static/app-files/bnqo/install.sh -o /tmp/bnqo-install.sh && sudo BNQO_EVE_URL=${origin} BNQO_ENROLL_TOKEN=<TOKEN> bash /tmp/bnqo-install.sh"
    echo
    echo -e "  ${DIM}Replace <TOKEN> with the one-time token. Optional env: BNQO_ROLE=iran|outside|relay,${NC}"
    echo -e "  ${DIM}BNQO_AGENT_NAME=<name>, BNQO_PORT=44818. Uninstall: sudo UNINSTALL=1 bash /tmp/bnqo-install.sh${NC}"
}

bnqo_agent_status() {
    print_header "BNQO — Agent Status"
    local db_url="" db_url_lc=""
    if [ -f "$ENV_FILE" ]; then
        db_url=$(grep -E '^DATABASE_URL=' "$ENV_FILE" | tail -n 1 | cut -d= -f2- || true)
    fi
    db_url_lc=$(printf '%s' "$db_url" | tr '[:upper:]' '[:lower:]')
    if [ -n "$db_url_lc" ] && [[ "$db_url_lc" != sqlite:* ]]; then
        print_warning "Panel database is not SQLite — agent status lives in the web UI (/pulse/links)."
        return 0
    fi
    local db="${APP_DIR}/instance/servers.db"
    if ! command -v sqlite3 >/dev/null 2>&1; then
        print_error "sqlite3 CLI not installed — use the web UI (/pulse/links) instead."
        return 0
    fi
    if [ ! -f "$db" ]; then
        print_error "SQLite DB not found: ${db}"
        return 0
    fi
    if ! sqlite3 -header -column "$db" \
        "SELECT id, name, role, address, port, enabled, last_seen_at FROM bnqo_agents ORDER BY id;" 2>/dev/null; then
        print_warning "No bnqo_agents table yet (BNQO is not enabled on this install) — use the web UI (/pulse/links)."
    fi
}

bnqo_uninstall_remote() {
    print_header "BNQO — Uninstall Agent over SSH"
    bnqo_find_installer || return 0
    bnqo_ssh_prompt_target || return 0
    read -rp "  Remove agent, config and 'bnqo' user on ${BNQO_TARGET}? (type YES): " confirm
    if [ "$confirm" != "YES" ]; then
        print_warning "Cancelled."
        return 0
    fi
    bnqo_ssh_auth "$BNQO_TARGET" "$BNQO_TARGET_PORT" || return 0
    print_warning "Uploading installer to ${BNQO_TARGET}:/tmp/bnqo-install.sh ..."
    if ! bnqo_scp_push "$BNQO_INSTALLER_LOCAL" "$BNQO_TARGET" "$BNQO_TARGET_PORT" "/tmp/bnqo-install.sh"; then
        print_error "scp failed — check SSH access."
        return 0
    fi
    if bnqo_ssh_run "$BNQO_TARGET" "$BNQO_TARGET_PORT" "$(bnqo_remote_sudo_prefix)env UNINSTALL=1 bash /tmp/bnqo-install.sh"; then
        echo
        print_success "BNQO agent removed from ${BNQO_TARGET}."
        print_warning "Also revoke the agent in the web UI (/pulse/links) so it stops showing there."
    else
        echo
        print_error "Remote uninstall failed — see the output above."
    fi
}

bnqo_binary_info() {
    print_header "BNQO — Agent Binary"
    local bin="${APP_DIR}/static/app-files/bnqo/bnqo-agent"
    if [ -f "$bin" ]; then
        print_success "Binary present: ${bin}"
        echo -e "  Size   : $(du -h "$bin" | awk '{print $1}')"
        if command -v sha256sum >/dev/null 2>&1; then
            echo -e "  SHA256 : $(sha256sum "$bin" | awk '{print $1}')"
        fi
        echo -e "  ${DIM}Served to agents at: <panel-origin>/static/app-files/bnqo/bnqo-agent${NC}"
    else
        print_warning "Agent binary not built yet: ${bin}"
        echo -e "  ${DIM}On the Eve server, run this as root (dependencies install automatically):${NC}"
        echo -e "  ${DIM}cd ${APP_DIR} && bash scripts/build_bnqo_agent.sh${NC}"
    fi
}

bnqo_menu() {
    require_root
    while true; do
        print_header "BNQO — Network Link Monitor"
        echo -e "   ${MAGENTA}[1]${NC}  Install agent on a remote server (SSH)"
        echo -e "   ${MAGENTA}[2]${NC}  Show manual one-time install command"
        echo -e "   ${MAGENTA}[3]${NC}  Agent status"
        echo -e "   ${MAGENTA}[4]${NC}  Uninstall agent over SSH"
        echo -e "   ${MAGENTA}[5]${NC}  Agent binary info / build pointer"
        echo -e "   ${DIM}[0]${NC}  Back"
        echo
        read -rp "  Select option: " nchoice
        case "$nchoice" in
            1) bnqo_install_remote ;;
            2) bnqo_show_install_command ;;
            3) bnqo_agent_status ;;
            4) bnqo_uninstall_remote ;;
            5) bnqo_binary_info ;;
            0|b|B|q|Q) return 0 ;;
            *) print_error "Invalid option: $nchoice" ;;
        esac
    done
}

# ──────────────────────────────────────────────────────────────
# Main interactive menu (loops until quit)
# ──────────────────────────────────────────────────────────────

show_menu() {
    while true; do
        show_banner
        echo -e "  ${BOLD}Installation & Update${NC}"
        echo -e "   ${GREEN}[1]${NC}  Install / Re-install (Full)"
        echo -e "   ${YELLOW}[o]${NC}  ${BOLD}Setup Full Offline${NC}  ← extract bundle → run this"
        echo -e "   ${GREEN}[2]${NC}  Update  (Online — from GitHub)"
        echo -e "   ${YELLOW}[3]${NC}  Update  (Offline — from ZIP file)"
        echo
        echo -e "  ${BOLD}SSL & Domain${NC}"
        echo -e "   ${BLUE}[4]${NC}  SSL — Let's Encrypt (Certbot)"
        echo -e "   ${BLUE}[5]${NC}  SSL — Self-Signed Certificate"
        echo
        echo -e "  ${BOLD}Database & Migration${NC}"
        echo -e "   ${CYAN}[6]${NC}  Migrate to PostgreSQL"
        echo -e "   ${CYAN}[7]${NC}  Install + Migrate from Remote Server (SSH)"
        echo -e "   ${CYAN}[8]${NC}  Import Remote DB only (SSH)"
        echo -e "   ${CYAN}[9]${NC}  Import SSL from Remote Server (SSH)"
        echo
        echo -e "  ${BOLD}Telegram Egress${NC}"
        echo -e "   ${MAGENTA}[x]${NC}  Install / Update Eve Xray Runtime"
        echo -e "   ${MAGENTA}[r]${NC}  Restart Telegram Egress Worker"
        echo -e "   ${MAGENTA}[b]${NC}  Restart Telegram Bot Worker"
        echo
        echo -e "  ${BOLD}Monitoring${NC}"
        echo -e "   ${MAGENTA}[p]${NC}  Pulse — Config Health Monitor"
        echo -e "   ${MAGENTA}[n]${NC}  BNQO — Network Link Monitor"
        echo
        echo -e "  ${BOLD}Health & Recovery${NC}"
        echo -e "   ${CYAN}[h]${NC}  Check services / website, view logs, restart"
        echo
        echo -e "  ${BOLD}System${NC}"
        echo -e "   ${DIM}[s]${NC}  Update this Script (Online — GitHub)"
        echo -e "   ${RED}[u]${NC}  Uninstall"
        echo -e "   ${DIM}[q]${NC}  Exit"
        echo
        echo -e "  ${DIM}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
        read -rp "  Select option: " choice
        echo

        case $choice in
            o|O)
                full_offline_install
                read -rp "  Press Enter to return to menu..." _dummy
                ;;
            1)
                require_root
                detect_os
                ask_domain
                prompt_admin_credentials
                ask_database_type
                ask_install_source
                update_system
                ensure_python_pkg
                install_dependencies
                create_app_user
                prepare_directories
                if [ "$INSTALL_SOURCE" = "zip" ]; then
                    clone_or_update_repo_from_zip
                else
                    clone_or_update_repo
                fi
                [ "$DB_TYPE" = "postgres" ] && setup_postgresql_for_install
                create_env_file
                ensure_server_password_key
                setup_python_env
                setup_systemd
                ensure_systemd_envfile_evemanager
                setup_nginx
                install_eve_cli
                print_header "Installation Complete!"
                echo -e "  URL      : http://${DOMAIN}"
                echo -e "  Admin    : ${ADMIN_USERNAME}"
                echo -e "  Password : ${ADMIN_PASS}"
                [ "$DB_TYPE" = "postgres" ] && echo -e "  DB URL   : ${DATABASE_URL}"
                echo -e "  Logs     : journalctl -u ${SERVICE_NAME} -f"
                echo -e "  CLI      : type 'eve' to manage this panel"
                read -rp "  Press Enter to return to menu..." _dummy
                ;;
            2)
                require_root
                detect_os
                run_latest_online_update
                read -rp "  Press Enter to return to menu..." _dummy
                ;;
            3)
                offline_update
                read -rp "  Press Enter to return to menu..." _dummy
                ;;
            4)
                require_root
                setup_certbot_ssl
                read -rp "  Press Enter to return to menu..." _dummy
                ;;
            5)
                require_root
                detect_os
                setup_self_signed_ssl
                read -rp "  Press Enter to return to menu..." _dummy
                ;;
            6)
                require_root
                migrate_to_postgres
                read -rp "  Press Enter to return to menu..." _dummy
                ;;
            7)
                install_with_remote_migration
                read -rp "  Press Enter to return to menu..." _dummy
                ;;
            8)
                import_remote_db_only
                read -rp "  Press Enter to return to menu..." _dummy
                ;;
            9)
                import_ssl_from_remote
                read -rp "  Press Enter to return to menu..." _dummy
                ;;
            x|X)
                require_root
                install_or_update_eve_xray || true
                read -rp "  Press Enter to return to menu..." _dummy
                ;;
            r|R)
                require_root
                restart_telegram_egress_service || true
                read -rp "  Press Enter to return to menu..." _dummy
                ;;
            b|B)
                require_root
                restart_telegram_bot_service || true
                read -rp "  Press Enter to return to menu..." _dummy
                ;;
            p|P)
                pulse_menu
                ;;
            n|N)
                bnqo_menu
                ;;
            h|H)
                operations_menu
                ;;
            s|S)
                update_self
                ;;
            u|U)
                require_root
                echo -e "  ${RED}${BOLD}WARNING:${NC} This removes all Eve files, configs, and the service."
                read -rp "  Type YES to confirm: " _confirm
                if [ "$_confirm" = "YES" ]; then
                    uninstall_project
                else
                    print_warning "Uninstall cancelled"
                fi
                read -rp "  Press Enter to return to menu..." _dummy
                ;;
            q|Q|0)
                echo -e "  ${DIM}Bye!${NC}"
                echo
                exit 0
                ;;
            *)
                print_error "Invalid option: $choice"
                sleep 1
                ;;
        esac
    done
}

uninstall_project() {
    print_header "Uninstalling Eve X-UI Manager"
    systemctl stop ${SERVICE_NAME} || true
    systemctl disable ${SERVICE_NAME} || true
    systemctl disable --now ${SERVICE_NAME}-background 2>/dev/null || true
    systemctl disable --now ${SERVICE_NAME}-telegram-egress 2>/dev/null || true
    systemctl disable --now ${SERVICE_NAME}-telegram-bot 2>/dev/null || true
    systemctl disable --now eve-maintenance.service 2>/dev/null || true
    systemctl disable --now eve-web-update.service 2>/dev/null || true
    systemctl disable --now eve-xray-install.service 2>/dev/null || true
    rm -f /etc/systemd/system/${SERVICE_NAME}.service
    rm -f /etc/systemd/system/${SERVICE_NAME}-background.service
    rm -f /etc/systemd/system/${SERVICE_NAME}-telegram-egress.service
    rm -f /etc/systemd/system/${SERVICE_NAME}-telegram-bot.service
    rm -f /etc/systemd/system/eve-maintenance.service
    rm -f /usr/local/sbin/eve-maintenance-root
    rm -f /etc/systemd/system/eve-web-update.service
    rm -f /etc/systemd/system/eve-xray-install.service
    rm -f /usr/local/sbin/eve-web-update-runner
    rm -f /etc/sudoers.d/eve-web-update
    rm -f /etc/sudoers.d/eve-xray-install
    rm -rf /var/lib/eve-manager/web-update
    systemctl daemon-reload
    rm -rf "$APP_DIR"
    rm -rf "$LOG_DIR"
    rm -f /etc/nginx/sites-enabled/${SERVICE_NAME}
    rm -f /etc/nginx/sites-available/${SERVICE_NAME}
    rm -f /usr/local/bin/eve
    nginx -t && systemctl restart nginx
    userdel -r ${APP_USER} 2>/dev/null || true
    print_success "Eve X-UI Manager and all related files removed."
}

# ──────────────────────────────────────────────────────────────
# Entry point — non-interactive if args given, else show menu
# ──────────────────────────────────────────────────────────────

if [ "${1:-}" = "--install-xray" ]; then
    require_root
    install_or_update_eve_xray
    exit $?
elif [ "${1:-}" = "--xray-status" ]; then
    get_xray_status
    exit 0
elif [ "${1:-}" = "--health" ]; then
    health_report
    exit $?
elif [ "${1:-}" = "--restart-web" ]; then
    restart_web_service
    exit $?
elif [ "${1:-}" = "--restart-telegram-egress" ]; then
    require_root
    restart_telegram_egress_service
    exit $?
elif [ "${1:-}" = "--restart-telegram-bot" ]; then
    require_root
    restart_telegram_bot_service
    exit $?
elif [ "${1:-}" = "--browser-update" ]; then
    require_root
    detect_os
    run_latest_online_update "${2:-${EVE_UPDATE_REF:-main}}"
    exit $?
elif [ "${1:-}" = "--online-update" ]; then
    require_root
    detect_os
    do_online_update "${2:-${EVE_UPDATE_REF:-main}}"
    exit $?
elif [ $# -gt 0 ]; then
    require_root
    detect_os
    reset_admin_defaults
    ask_database_type
    ask_install_source
    update_system
    ensure_python_pkg
    install_dependencies
    create_app_user
    prepare_directories
    if [ "$INSTALL_SOURCE" = "zip" ]; then
        clone_or_update_repo_from_zip
    else
        clone_or_update_repo
    fi
    [ "$DB_TYPE" = "postgres" ] && setup_postgresql_for_install
    create_env_file
    ensure_server_password_key
    setup_python_env
    setup_systemd
    ensure_systemd_envfile_evemanager
    setup_nginx
    install_eve_cli
    print_header "Installation Complete!"
    echo -e "  URL      : http://${DOMAIN}"
    echo -e "  Admin    : ${ADMIN_USERNAME}"
    echo -e "  Password : ${ADMIN_PASS}"
    [ "$DB_TYPE" = "postgres" ] && echo -e "  DB URL   : ${DATABASE_URL}"
    echo -e "  CLI      : type 'eve' to manage this panel"
else
    show_menu
fi
