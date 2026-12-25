#!/bin/bash
# Installs athena-memory, the small root helper that writes what takes this Mac's memory to /var/log/athena-memory.log.
# You run it, once: sudo <athena>/scripts/memory-helper/install.sh    Run it again to update. uninstall.sh takes it all out.
#
# It adds two files, both root's and writable by nobody else: /usr/local/libexec/athena-memory and
# /Library/LaunchDaemons/athena-memory.plist. Root never runs the compiler, which an ordinary account may be able to change: the
# build runs as you, and root copies the result out of a folder it has checked.
set -u
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH
IFS=$' \t\n'

LABEL=athena-memory
BINARY=/usr/local/libexec/athena-memory
PLIST=/Library/LaunchDaemons/athena-memory.plist
LOG=/var/log/athena-memory.log

die() {
	echo "install: $*" >&2
	exit 1
}

[ "$(/usr/bin/id -u)" = 0 ] || die "run this as root: sudo $0"
human=${SUDO_UID:-}
case "$human" in
"" | 0* | *[!0-9]*) die "run this through sudo from your own account" ;;
esac
human_home=$(/usr/bin/id -P "$human" | /usr/bin/cut -d: -f9)
case "$human_home" in
/?*) [ -d "$human_home" ] || die "no home folder at $human_home" ;;
*) die "no home folder for uid $human" ;;
esac
source_dir=$(cd -P -- "$(/usr/bin/dirname -- "${BASH_SOURCE[0]}")" && pwd -P) || die "cannot find this script's folder"

# A regular file of yours, or root's, that no other account can write. Never a symlink.
check_source() {
	[ ! -L "$1" ] && [ -f "$1" ] || die "$1 is not a regular file"
	case "$(/usr/bin/stat -f %u "$1")" in
	"$human" | 0) ;;
	*) die "$1 belongs to another account" ;;
	esac
	case "$(/usr/bin/stat -f %Sp "$1")" in
	-????w????* | -???????w?*) die "$1 can be written by other accounts" ;;
	esac
}

# A real folder of root's that no other account can write: whoever can write it can put another program where root's was.
root_only_dir() {
	[ ! -L "$1" ] && [ -d "$1" ] || die "$1 is not a folder"
	[ "$(/usr/bin/stat -f %u "$1")" = 0 ] || die "$1 does not belong to root, so what is put there could be swapped for something else"
	case "$(/usr/bin/stat -f %Sp "$1")" in
	d????w????* | d???????w?*) die "$1 can be written by other accounts" ;;
	esac
}

check_source "$source_dir/athena-memory.c"
root_only_dir /usr/local
root_only_dir /Library/LaunchDaemons
root_only_dir /private/var/log

build=$(/usr/bin/mktemp -d /private/tmp/athena-memory-install.XXXXXX) || die "mktemp failed"
cleanup() {
	case "$build" in
	/private/tmp/athena-memory-install.*) /bin/rm -rf -- "$build" ;;
	esac
}
trap cleanup EXIT
/usr/sbin/chown "$human" "$build" || die "chown of the build folder failed"

echo "building as uid $human from $source_dir"
/usr/bin/sudo -u "#$human" /usr/bin/env -i HOME="$human_home" PATH=/usr/bin:/bin TMPDIR="$build/" \
	/usr/bin/cc -O2 -Wall -Wextra -o "$build/athena-memory" "$source_dir/athena-memory.c" || die "the build failed"
[ ! -L "$build/athena-memory" ] && [ -f "$build/athena-memory" ] || die "the build left no regular file"

/usr/bin/install -d -o root -g wheel -m 0755 /usr/local/libexec || die "could not create /usr/local/libexec"
root_only_dir /usr/local/libexec

# What is checked is root's own copy, which your account can no longer change; then it moves into place.
staged="$BINARY.new"
/bin/rm -f -- "$staged"
/usr/bin/install -o root -g wheel -m 0555 "$build/athena-memory" "$staged" || die "could not copy the program"
case "$(/usr/bin/file -b "$staged")" in
"Mach-O 64-bit executable "*) ;;
*)
	/bin/rm -f -- "$staged"
	die "the build is not a program"
	;;
esac

if /bin/launchctl print "system/$LABEL" >/dev/null 2>&1; then
	/bin/launchctl bootout "system/$LABEL" || die "could not stop the running helper"
fi
/bin/mv -f -- "$staged" "$BINARY" || die "could not move the program into place"
# Written by root itself, so nothing your account can change says what root runs.
umask 022
/bin/rm -f -- "$PLIST"
/bin/cat >"$PLIST" <<'EOF' || die "could not write the plist"
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key>
	<string>athena-memory</string>
	<key>ProgramArguments</key>
	<array>
		<string>/usr/local/libexec/athena-memory</string>
	</array>
	<key>RunAtLoad</key>
	<true/>
	<key>KeepAlive</key>
	<true/>
	<key>ThrottleInterval</key>
	<integer>10</integer>
	<key>ProcessType</key>
	<string>Interactive</string>
	<key>WorkingDirectory</key>
	<string>/</string>
</dict>
</plist>
EOF
/usr/sbin/chown root:wheel "$PLIST" && /bin/chmod 0644 "$PLIST" && /usr/bin/plutil -lint "$PLIST" >/dev/null || die "the plist did not go in whole"
started=""
for _ in 1 2 3 4; do # launchd may still be letting go of the old one
	/bin/launchctl bootstrap system "$PLIST" && started=yes && break
	/bin/sleep 1
done
[ -n "$started" ] || die "launchctl bootstrap failed"

/bin/sleep 7
echo
/bin/ls -l "$BINARY" "$PLIST" "$LOG"
/usr/bin/tail -n 1 "$LOG"
echo
echo "installed. If macOS lists athena-memory under Login Items & Extensions, leave it allowed there: turned off, it does not run."
echo "take it out: sudo $source_dir/uninstall.sh"
