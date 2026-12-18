#!/bin/bash
# Static checks that each runner instance runs as a user of its own: needs no root. Safe to
# run as root too: every github-runner-register call below stops at its argument checks.
# test/nspawn-test checks the users themselves, in a container.
#
# With DynamicUser= and no User=, systemd names the user after the template, so every
# instance would share one. systemd refuses user names over 31 characters, which caps NAME
# at 17 after the 14 of `github-runner-`.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
pkg=$here/../pkg/github-actions-runner
runner=$pkg/github-runner@.service
register=$pkg/github-runner-register
fail=0
no() { echo "FAIL: $*"; fail=1; }

grep -qx 'User=github-runner-%i' "$runner" || no "instances do not run as github-runner-NAME"

# github-runner-register's verdict on a NAME: the URL is invalid on purpose, so a NAME that
# passes stops at the URL check, before the root check and before anything is written.
name_verdict() {
    local status=0 message
    message=$("$register" "$1" not-a-url 2>&1 </dev/null) || status=$?
    case $status:$message in
        2:*"NAME must"*) echo refused ;;
        2:*"URL must"*) echo accepted ;;
        *) echo "unexpected (exit $status: $message)" ;;
    esac
}
seventeen=abcdefghijklmnopq
[ "$(name_verdict "$seventeen")" = accepted ] || no "a 17-character NAME is refused: $(name_verdict "$seventeen")"
[ "$(name_verdict "${seventeen}r")" = refused ] || no "an 18-character NAME is accepted: $(name_verdict "${seventeen}r")"
# grep -x matches line by line: a short first line must not carry a long second one.
[ "$(name_verdict "ok
${seventeen}r")" = refused ] || no "a NAME of two lines is accepted"

# No other unit runs as a user an instance could be named into: an instance called `pasta`
# would otherwise share the user of every instance's pasta.
for unit in "$pkg"/*.service; do
    [ "$unit" = "$runner" ] && continue
    grep -qx 'DynamicUser=yes' "$unit" || continue
    user=$(sed -n 's/^User=//p' "$unit" | tail -1)
    [ -n "$user" ] || { user=${unit##*/}; user=${user%%@*}; user=${user%.service}; }
    case $user in
        github-runner-*)
            [ "$(name_verdict "${user#github-runner-}")" = refused ] ||
                no "${unit##*/} runs as $user, the user of an instance named ${user#github-runner-}" ;;
    esac
done

[ "$fail" -eq 0 ] && echo "ok: a user per instance"
exit "$fail"
