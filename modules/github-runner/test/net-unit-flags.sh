#!/bin/bash
# Static checks on the runner's network namespace: needs no root and no passt, so it runs
# anywhere. test/nspawn-test checks the behaviour itself, in a container, as root.
#
# Each runner instance lives in a network namespace of its own that pasta connects to the
# internet. pasta's defaults forward ports between the namespaces and map the gateway to the
# host's loopback: dropping any of the flags below silently reopens the host to jobs.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
pkg=$here/../pkg/github-actions-runner
runner=$pkg/github-runner@.service
pasta_unit=$pkg/github-runner-pasta@.service
netns_unit=$pkg/github-runner-netns@.service
fail=0
no() { echo "FAIL: $*"; fail=1; }

for unit in "$pasta_unit" "$netns_unit"; do
    [ -f "$unit" ] || { echo "FAIL: $unit is missing: instances share the host's network namespace"; exit 1; }
done
# The ExecStart= of the pasta unit, continuation lines joined.
pasta=$(awk '/^ExecStart=/ { line = $0
    while (line ~ /\\$/ && (getline next_line) > 0) line = substr(line, 1, length(line) - 1) next_line
    print line; exit }' "$pasta_unit")
# The whole command line: an added option (a later -t 22, say) is a change to review here.
expected='/usr/bin/pasta --quiet --config-net --netns github-runner-%i --ns-ifname tap0'
expected="$expected --pid /run/github-runner-pasta/%i/pasta.pid --ipv4-only"
expected="$expected --tcp-ports none --udp-ports none --tcp-ns none --udp-ns none"
expected="$expected --map-host-loopback none --map-guest-addr none"
expected="$expected --dns-forward 169.254.1.1 --dns-host 127.0.0.53"
[ "$(printf '%s' "${pasta#ExecStart=}" | tr -s ' ')" = "$expected" ] || no "pasta's command line changed: ${pasta#ExecStart=}"

grep -qx 'NetworkNamespacePath=/run/netns/github-runner-%i' "$runner" ||
    no "the runner does not join /run/netns/github-runner-%i"
grep -qx 'ExecStart=/usr/bin/ip netns add github-runner-%i' "$netns_unit" || no "github-runner-%i is never created"
# A sandboxed unit's mounts stay in its own mount namespace, the one `ip netns add` makes too.
grep -Eq '^(DynamicUser|Protect[A-Za-z]*|Private[A-Za-z]*|ReadOnlyPaths|InaccessiblePaths|BindPaths|BindReadOnlyPaths|TemporaryFileSystem|RootDirectory|RootImage)=' "$netns_unit" &&
    no "the namespace unit is sandboxed: its namespace would never reach the host's mounts"
for pair in "$runner github-runner-pasta" "$pasta_unit github-runner-netns"; do
    set -- $pair
    grep -qx "BindsTo=$2@%i.service" "$1" || no "${1##*/} does not bind to $2@%i"
    grep -q "^After=.*$2@%i.service" "$1" || no "${1##*/} does not start after $2@%i"
done
grep -qx 'RestartMode=direct' "$pasta_unit" || no "a pasta restart would stop the runner"
grep -q '^StartLimitBurst=' "$pasta_unit" && ! grep -qx 'StartLimitIntervalSec=0' "$pasta_unit" ||
    no "a pasta that cannot start would hold the runner's start job forever"
grep -qx 'IPAddressAllow=127.0.0.53' "$pasta_unit" || no "pasta may reach more of the host than resolved's stub"

# One DNS address in three places: pasta's forward, the runner's resolv.conf and the
# exception to its link-local block.
dns=$(printf '%s\n' "$pasta" | sed -n 's/.*--dns-forward \([^ ]*\).*/\1/p')
[ -n "$dns" ] || no "pasta forwards no DNS address"
grep -qx "nameserver $dns" "$pkg/resolv.conf" || no "resolv.conf does not name $dns"
grep -qx "IPAddressAllow=$dns" "$runner" || no "the runner cannot reach $dns"
grep -qx 'BindReadOnlyPaths=/usr/lib/github-actions-runner/resolv.conf:/etc/resolv.conf' "$runner" ||
    no "the runner keeps the host's resolv.conf"
# The egress path has the runner's LAN block too.
deny=$(grep '^IPAddressDeny=' "$runner" | sed 's/^IPAddressDeny=//')
for range in $deny; do
    grep '^IPAddressDeny=' "$pasta_unit" | grep -qw -- "$range" || no "pasta's traffic may reach $range"
done

# The package ships both, depends on what they run, and its checksums are current.
(
    cd "$pkg" && . ./PKGBUILD || { echo "FAIL: cannot read PKGBUILD"; exit; }
    for dep in passt iproute2; do
        case " ${depends[*]} " in *" $dep "*) ;; *) echo "FAIL: PKGBUILD does not depend on $dep" ;; esac
    done
    i=0
    for entry in "${source[@]}"; do
        file=${entry%%::*}
        case $entry in *://*) ;; *)
            [ "$(sha256sum "$file" | cut -d' ' -f1)" = "${sha256sums[$i]:-}" ] ||
                echo "FAIL: PKGBUILD's sha256sum for $file is stale" ;;
        esac
        i=$((i + 1))
    done
    for file in github-runner-netns@.service github-runner-pasta@.service resolv.conf; do
        case " ${source[*]} " in *" $file "*) ;; *) echo "FAIL: PKGBUILD does not ship $file" ;; esac
    done
) | grep . && fail=1

[ "$fail" -eq 0 ] && echo "ok: network namespace units"
exit "$fail"
