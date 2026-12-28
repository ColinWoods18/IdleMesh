#!/usr/bin/env bash
# Checks the launcher's switch and roll-back (D-53) with stand-in versions:  bash installer/linux/test-launcher.sh
set -u
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export HOME; HOME="$(mktemp -d)"
APP="$HOME/.local/share/idlemesh/app"
trap 'rm -rf "$HOME"' EXIT
fails=0
check() { if eval "$2"; then echo "ok   $1"; else echo "FAIL $1"; fails=$((fails + 1)); fi; }

version() { # NAME: a control script whose `run` exits with the code in versions/NAME/code (and stages NAME/stage)
    mkdir -p "$APP/versions/$1"
    cat > "$APP/versions/$1/idlemesh" <<'EOF'
d="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ "$1" = run ] || { echo "control $(basename "$d") $*"; exit 0; }
echo "$(basename "$d")" >> "$d/../../ran"
[ -s "$d/stage" ] && { cp "$d/stage" "$d/../../next"; rm "$d/stage"; }
exit "$(cat "$d/code")"
EOF
    echo "$2" > "$APP/versions/$1/code"
}
launch() { tr -d '\r' < "$here/launcher" > "$APP/idlemesh"; bash "$APP/idlemesh" "$@"; }

version A 0; version B 0
echo A > "$APP/current"
echo B > "$APP/versions/A/stage"; echo 42 > "$APP/versions/A/code"
launch run; code=$?
check "a switch starts the staged version at once" '[ "$(tr -d "\n" < "$APP/ran")" = AB ] && [ $code = 0 ]'
check "current and previous move along" '[ "$(cat "$APP/current")" = B ] && [ "$(cat "$APP/previous")" = A ]'
check "next is used up" '[ ! -e "$APP/next" ]'
check "other commands go to the current version" '[ "$(launch status)" = "control B status" ]'

echo 0 > "$APP/versions/A/code"; echo 1 > "$APP/versions/B/code"; : > "$APP/ran"
launch run; c1=$?; launch run; c2=$?
check "a failing new version is restarted by the service manager at first" '[ $c1 = 1 ] && [ $c2 = 1 ]'
launch run; c3=$?
check "the third failure in 10 minutes goes back" '[ $c3 = 0 ] && [ "$(cat "$APP/current")" = A ]'
check "the failed version is marked and never started again" 'grep -qx B "$APP/failed" && [ ! -e "$APP/previous" ]'
echo B > "$APP/next"; : > "$APP/ran"; launch run
check "a failed version is not switched to" '[ "$(tr -d "\n" < "$APP/ran")" = A ] && [ "$(cat "$APP/current")" = A ]'

version C 1; echo C > "$APP/next"; touch "$APP/versions/C/confirmed"
launch run; launch run; launch run; launch run; c4=$?
check "a confirmed version is never rolled back" '[ $c4 = 1 ] && [ "$(cat "$APP/current")" = C ]'
version D 2; echo D > "$APP/next"; launch run; c5=$?
check "removed by an administrator (exit 2) is passed on" '[ $c5 = 2 ]'

[ $fails = 0 ] && echo "all passed" || { echo "$fails failed"; exit 1; }
