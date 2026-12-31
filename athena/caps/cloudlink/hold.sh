#!/bin/bash
# Run by the session's own Claude, again and again: while a command of its runs, the VM is not paused under the worker's
# terminal. Ends at once when athena lets go (athena retire).
end=$((SECONDS + ${1:-540}))
while [ $SECONDS -lt $end ]; do
	if [ -e /var/lib/athena/release ]; then
		echo "released: the worker is finished, end your turn"
		exit 0
	fi
	sleep 5
done
echo "holding: the worker's terminal is in use. Run athena-hold again now, in the foreground"
