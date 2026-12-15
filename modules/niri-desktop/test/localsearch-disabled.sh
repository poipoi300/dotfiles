#!/bin/sh
# LocalSearch must stay off: its D-Bus-activated units are masked by the
# module's zero-byte unit files, and its GSettings name nothing to index.
# Runs in a scratch HOME; never touches the live session or dconf database.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
units=$here/../home/.config/systemd/user
schema=org.freedesktop.Tracker3.Miner.Files
[ -e "/usr/share/glib-2.0/schemas/$schema.gschema.xml" ] || { echo "SKIP: localsearch not installed"; exit 0; }
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
fail=0
no() { echo "FAIL: $*"; fail=1; }

# Every unit LocalSearch can be D-Bus-activated through, so one added or
# renamed upstream is caught. dbus-broker only starts SystemdService= units,
# so a service file without one would bypass the masks.
mkdir -p "$tmp/root/etc/systemd/user" "$tmp/root/usr/lib/systemd/user"
cp "$units"/localsearch-*.service "$tmp/root/etc/systemd/user/"
found=0
for service in $(grep -l '/usr/lib/localsearch' /usr/share/dbus-1/services/*.service); do
    name=$(sed -n 's/^SystemdService=//p' "$service")
    [ -n "$name" ] || { no "$service has no SystemdService=, masks cannot stop it"; continue; }
    found=1
    cp "/usr/lib/systemd/user/$name" "$tmp/root/usr/lib/systemd/user/"
    state=$(systemctl --user --global --root="$tmp/root" is-enabled "$name" 2>&1) || true
    [ "$state" = masked ] || no "$name ($service) is '$state', not masked"
done
[ $found = 1 ] || no "no LocalSearch D-Bus services found"

# The settings unit only runs if the module enables it.
grep -q '^user *=.*"localsearch-settings.service"' "$here/../module.toml" || no "module.toml does not enable localsearch-settings.service"

# Run the settings unit's own commands from the schema defaults, against a
# private keyfile backend.
export HOME="$tmp" XDG_CONFIG_HOME="$tmp/config" GSETTINGS_BACKEND=keyfile
[ "$(gsettings get $schema index-recursive-directories)" = "['\$HOME']" ] || no "scratch settings do not start at the defaults"
sed -n 's/^ExecStart=//p' "$units/localsearch-settings.service" > "$tmp/commands"
while read -r command; do
    # shellcheck disable=SC2086 # plain words, as systemd splits them
    $command || no "$command"
done < "$tmp/commands"
expect() {
    got=$(gsettings get $schema "$1")
    [ "$got" = "$2" ] || no "$1 is $got, not $2"
}
expect index-recursive-directories '@as []'
expect index-single-directories '@as []'
expect enable-monitors false
expect crawling-interval -2

[ $fail = 0 ] && echo "PASS: LocalSearch is masked and has nothing to index"
exit $fail
