#!/bin/bash
# Takes out everything install.sh adds, and what the helper wrote. You run it: sudo <athena>/scripts/memory-helper/uninstall.sh
# No `set -e`: a step that fails must not stop the ones after it.
set -u
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH
IFS=$' \t\n'

LABEL=athena-memory
BINARY=/usr/local/libexec/athena-memory
PLIST=/Library/LaunchDaemons/athena-memory.plist
LOG=/var/log/athena-memory.log

[ "$(/usr/bin/id -u)" = 0 ] || {
	echo "uninstall: run this as root: sudo $0" >&2
	exit 1
}

failed=0
/bin/launchctl bootout "system/$LABEL" 2>/dev/null # not loaded is fine
for _ in 1 2 3 4 5 6 7 8 9 10; do                       # launchd may take a moment to let go
	/bin/launchctl print "system/$LABEL" >/dev/null 2>&1 || break
	/bin/sleep 0.5
done
if /bin/launchctl print "system/$LABEL" >/dev/null 2>&1; then
	echo "uninstall: launchd still has $LABEL loaded" >&2
	failed=1
fi
/bin/rm -f -- "$PLIST" "$BINARY" "$BINARY.new" "$LOG" "$LOG.1"
/bin/rmdir /usr/local/libexec 2>/dev/null # refuses while anything else lives there, and leaves it
for path in "$PLIST" "$BINARY" "$LOG" "$LOG.1"; do
	if [ -e "$path" ] || [ -L "$path" ]; then
		echo "uninstall: $path is still there" >&2
		failed=1
	fi
done
[ "$failed" = 0 ] && echo "uninstalled"
exit "$failed"
