#!/usr/bin/env bash
# IdleMesh setup for Linux. Run it with:   bash IdleMeshSetup.run
#
# scripts/make_installer.py puts the programs after the last line of this file. Everything is installed for the current
# user only, in ~/.local/share/idlemesh; nothing here needs an administrator.
[ -n "${BASH_VERSION:-}" ] || { echo "Please run this with:  bash $0"; exit 1; }
set -u
umask 077

# Filled in by scripts/make_installer.py.
COORDINATOR=@COORDINATOR@
FINGERPRINT=@FINGERPRINT@
NODE_ADDRESS=@NODE_ADDRESS@
CODE=@CODE@
BACKEND_DIGEST=@BACKEND_DIGEST@
PAYLOAD_BYTES=@PAYLOAD_BYTES@
PAYLOAD_SHA256=@PAYLOAD_SHA256@

ROOT="$HOME/.local/share/idlemesh"
APP="$ROOT/app"
DATA="$ROOT/data"

fail() { printf '\n%s\n\n' "$*" >&2; exit 1; }

reach() { # HOST:PORT
    timeout 5 bash -c 'exec 3<>"/dev/tcp/$0/$1"' "${1%:*}" "${1##*:}" 2>/dev/null || fail \
"This computer cannot reach the IdleMesh server ($1).

Check that it is connected to the campus network, then try again."
}

check() {
    [ "$(id -u)" != 0 ] || fail "Please run this without sudo:  bash $(basename "$0")"
    if [ "$(uname -m)" != x86_64 ] || ! grep -qw avx2 /proc/cpuinfo; then
        fail "This computer's processor cannot run IdleMesh (it needs a 64-bit Intel or AMD processor with AVX2)."
    fi
    local glibc; glibc=$(getconf GNU_LIBC_VERSION 2>/dev/null | cut -d' ' -f2)
    [ "$(printf '2.31\n%s\n' "${glibc:-0}" | sort -V | head -1)" = 2.31 ] \
        || fail "This Linux is too old for IdleMesh. It needs Ubuntu 20.04 or newer."
    systemctl --user show-environment >/dev/null 2>&1 \
        || fail "IdleMesh could not reach this account's service manager. Sign in to the desktop, open a terminal there and try again."
    [ "$(tail -c "$PAYLOAD_BYTES" "$SELF" | sha256sum | cut -d' ' -f1)" = "$PAYLOAD_SHA256" ] \
        || fail "This file was damaged while being copied. Copy it again."
    reach "${COORDINATOR#https://}"
    reach "$NODE_ADDRESS"
}

ask_yes() { # QUESTION DEFAULT(y or n)
    local reply
    read -r -p "$1 " reply || reply=n
    case "${reply:-$2}" in [Yy]*) return 0 ;; *) return 1 ;; esac
}

node_config() { # [CODE]: JSON, which is valid YAML
    local name; name=$(uname -n | tr -cd 'A-Za-z0-9._-')
    printf '{"coordinator":"%s","coordinator_fingerprint":"%s","name":"%s","memory_cap_gb":%d,"allow_battery":false,"backend_digest":"%s","consent":{"idle_data":true,"diagnostics":true}%s}\n' \
        "$COORDINATOR" "$FINGERPRINT" "${name:-linux-computer}" "$MEMORY_GB" "$BACKEND_DIGEST" \
        "${1:+,\"enrollment_code\":\"$1\"}" > "$DATA/node.yaml"
}

agent_said() { sed -n 's/^idlemesh-agent: //p' "$DATA/agent-error.txt" 2>/dev/null | tail -1; }

undo() { # nothing is left half-installed
    bash "$APP/idlemesh" remove --yes >/dev/null 2>&1
    rm -rf "$ROOT"
    fail "$1"
}

enroll() {
    node_config "$CODE"
    rm -f "$DATA/agent-error.txt"
    systemctl --user restart idlemesh.service || undo "IdleMesh could not be started."
    trap 'undo "Stopped. Nothing was installed."' INT TERM
    printf 'Joining'
    local i line
    for i in $(seq 120); do # the agent first measures this computer's memory speed
        if [ -e "$DATA/state.json" ]; then
            echo
            node_config # the code is not kept
            trap - INT TERM
            return
        fi
        line=$(agent_said)
        case "$line" in
            "") ;;
            *"enrollment code"*) undo "This installer has expired, or has already been used on as many computers as it was made for.
Ask your administrator for a new one." ;;
            *) undo "This computer could not join IdleMesh.
$line" ;;
        esac
        printf '.'
        sleep 1
    done
    undo "The IdleMesh server did not answer in time. Try again in a few minutes."
}

install() {
    echo "Installing..."
    systemctl --user stop idlemesh.service 2>/dev/null
    rm -rf "$ROOT/app.new"
    mkdir -p "$ROOT/app.new" "$DATA" || fail "Cannot create $ROOT."
    tail -c "$PAYLOAD_BYTES" "$SELF" | tar -xz -C "$ROOT/app.new" || fail "Cannot unpack IdleMesh. Is the disk full?"
    rm -rf "$APP"
    mv "$ROOT/app.new" "$APP"
    local threads=$(( $(nproc) / 2 ))
    [ "$threads" -ge 2 ] || threads=2
    [ "$threads" -le 16 ] || threads=16
    if grep -qs '^ALWAYS_IDLE=yes' "$DATA/settings"; then ALWAYS_IDLE=yes; fi
    printf 'NODE_ADDRESS=%s\nTHREADS=%d\nALWAYS_IDLE=%s\n' "$NODE_ADDRESS" "$threads" "$ALWAYS_IDLE" > "$DATA/settings"
    bash "$APP/idlemesh" register || fail "Cannot set up the IdleMesh service."

    if [ -e "$DATA/state.json" ]; then
        rm -f "$DATA/agent-error.txt"
        systemctl --user restart idlemesh.service
        sleep 4
        systemctl --user is-active --quiet idlemesh.service || fail "IdleMesh did not start.
$(agent_said)

If an administrator removed this computer, remove IdleMesh and install it again:
  bash ~/.local/share/idlemesh/app/idlemesh remove"
    else
        enroll
    fi
    if [ "$AT_SIGN_IN" = yes ]; then bash "$APP/idlemesh" sign-in on; fi
}

advise() { # desktop settings that would keep this computer from ever helping
    command -v gsettings >/dev/null || return 0
    if [ "$(gsettings get org.gnome.desktop.session idle-delay 2>/dev/null)" = "uint32 0" ]; then
        echo "Note: this computer's screen is set never to turn off, so it will never count as idle."
        echo "      Change it in Settings > Power > Screen Blank."
    fi
}

main() {
    local yes=no ram
    AT_SIGN_IN=no
    ALWAYS_IDLE=no
    ram=$(awk '/^MemTotal:/ {print int($2 / 1048576 + 0.5)}' /proc/meminfo)
    MEMORY_GB=$(( ram / 2 ))
    [ "$MEMORY_GB" -ge 1 ] || MEMORY_GB=1
    while [ $# -gt 0 ]; do
        case "$1" in
            --yes) yes=yes ;;
            --at-sign-in) AT_SIGN_IN=yes ;;
            --always-idle) ALWAYS_IDLE=yes ;; # a spare computer that nobody uses: work whatever its keyboard does
            --memory-gb) shift; MEMORY_GB=${1:-}; [[ "$MEMORY_GB" =~ ^[1-9][0-9]{0,3}$ ]] || fail "--memory-gb needs a whole number." ;;
            *) fail "Options: --yes  --memory-gb N  --at-sign-in  --always-idle" ;;
        esac
        shift
    done
    SELF=$(readlink -f "$0")
    check
    if [ $yes = no ]; then
        cat <<EOF

IdleMesh: share this computer when it is idle?

When nobody is using this computer and it is plugged in, IdleMesh lets it help run AI models for the group.
It may use up to $MEMORY_GB GB of this computer's $ram GB of memory, and eases off as soon as you come back.
While it is on and plugged in, this computer does not go to sleep by itself; the screen still turns off and locks.

It tells the server how long the computer has been idle, whether it is locked, what hardware it has and how busy it
is, and IdleMesh's own error logs. It never sends what you type, your files or your screen.

EOF
        ask_yes "Install? [Y/n]" y || { echo "Nothing was installed."; exit 1; }
        ask_yes "Start IdleMesh every time you sign in? [y/N]" n && AT_SIGN_IN=yes
    fi
    install
    echo
    echo "Done. This computer is now part of IdleMesh, and will help when it is idle and plugged in."
    advise
    echo
    echo "To turn it off, on, or remove it: open IdleMesh from the applications menu, or run"
    echo "  bash ~/.local/share/idlemesh/app/idlemesh"
    systemctl --user is-enabled --quiet idlemesh.service 2>/dev/null || echo "It stays on until you sign out or restart."
}

main "$@"
exit
