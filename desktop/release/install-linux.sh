#!/bin/sh
# Executed inside the clean distribution container of the install job.
set -eu
test -f /.dockerenv
test -d /candidate
installer="/candidate/$1"
expected="$2"
test -f "$installer"

case "$expected" in
  *-beta.*) package_version="${expected%-beta.*}~beta.${expected##*-beta.}" ;;
  *) package_version="$expected" ;;
esac

case "$installer" in
  *.deb)
    export DEBIAN_FRONTEND=noninteractive
    apt-get update
    apt-get install -y --no-install-recommends "$installer"
    package="$(dpkg-deb -f "$installer" Package)"
    test "$(dpkg-query -W -f='${Version}' "$package")" = "$package_version"
    ;;
  *.rpm)
    dnf install -y "$installer"
    package="$(rpm -qp --queryformat '%{NAME}' "$installer")"
    test "$(rpm -q --queryformat '%{VERSION}' "$package")" = "$package_version"
    ;;
  *) exit 2 ;;
esac

application=/usr/bin/aiteam-desktop
launcher="/usr/lib/AI Team OS/payload/aiteam-app"
test -x "$application"
test -x "$launcher"
ldd "$application" > /tmp/linked-libraries
cat /tmp/linked-libraries
if grep -F 'not found' /tmp/linked-libraries; then exit 1; fi
command -v xdpyinfo
command -v wayland-info
version="$("$launcher" --version)"
printf '%s\n' "$version" | grep -F -- "$expected"
"$launcher" desktop --help

case "$installer" in
  *.deb) dpkg --remove "$package" ;;
  *.rpm) rpm --erase "$package" ;;
esac
test ! -e "$application"
test ! -e "$launcher"
