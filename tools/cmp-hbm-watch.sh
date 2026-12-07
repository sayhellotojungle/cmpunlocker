#!/bin/bash
# cmpunlocker: one look a minute at the HBM governor, written where it survives a reboot.
#
# The governor is the only cmpunlocker feature that keeps running after boot, so it is
# also the only one that can fail in a way nobody notices until a card is gone.  Three
# states cost a card and none of them show up on a wattmeter or in nvidia-smi: the
# governor has halted a card (its framebuffer path is stopped, the firmware will not
# take it back, and only a GPU reset starts it again), the card has left the PCI bus,
# and the governor can no longer answer at all (no lease, or a status file that gave no
# text).  This script names which of those it saw, once a minute, in one file, so the
# minute a card was lost sits in the same place as the minutes around it.
#
# The directory matters more than it looks.  A lost card usually ends in a reboot, so a
# log in /tmp is a log that reports nothing about the one incident worth reading: set
# CMP_HBM_WATCH_DIR to storage that outlives the machine's next boot.
set -u

DIR="${CMP_HBM_WATCH_DIR:-/var/log/cmpunlocker}"
STATUS="${CMP_HBM_WATCH_STATUS:-/sys/kernel/cmp_hbm_pm/status}"
LOG="${DIR}/cmp-hbm-watch.log"
STATE="${DIR}/cmp-hbm-watch.state"
MAXBYTES=$((8 * 1024 * 1024))

stamp=$(date '+%Y-%m-%dT%H:%M:%S%z')
log() { printf '%s %s\n' "$stamp" "$*" >>"$LOG"; }

mkdir -p "$DIR" 2>/dev/null || LOG=/dev/null
if [ -f "$LOG" ] &&
    [ "$(stat -c %s "$LOG" 2>/dev/null || echo 0)" -gt "$MAXBYTES" ]; then
    mv "$LOG" "$LOG.1"
fi

status=$(timeout 15 cat "$STATUS" 2>/dev/null)
verdict=OK
detail=''
if [ -z "$status" ]; then
    # No text at all is not the same as a healthy answer.  The file answers
    # `status unavailable` while a policy change holds the worker list, which is
    # transient; nothing back at all means the read is waiting on a card that has
    # stopped answering for the worker list's own lock.
    verdict=NOSTATUS
elif grep -q 'status unavailable' <<<"$status"; then
    verdict=BUSY-LIST
elif grep -q 'halted release owed' <<<"$status"; then
    # Halted and still asking: the ladder is running, so this is the state in which
    # the card may yet be handed back without a reset, and the one worth a line.
    verdict=HALT-RETRY
    detail="$(grep -o 'halted release owed [0-9]*/[0-9]*' <<<"$status" | tr '\n' ' ')"
elif grep -q 'halted' <<<"$status"; then
    verdict=HALTED
elif grep -qE 'errors [1-9]' <<<"$status"; then
    verdict=ERRORS
elif grep -qE 'lease none| stale' <<<"$status"; then
    verdict=NOLEASE
fi

# A card the PCI layer has lost is off the worker list, so the governor has nothing to
# report about it.  The only reference available locally is the most cards this box has
# been seen with, which the state file keeps across the reboot that follows.
bus=$(lspci -d 10de: 2>/dev/null | wc -l)
seen=$(sed -n 's/^bus=\([0-9]*\)/\1/p' "$STATE" 2>/dev/null)
seen=${seen:-$bus}
[ "$bus" -gt "$seen" ] && seen=$bus
if [ "$verdict" = OK ] && [ "$bus" -lt "$seen" ]; then
    verdict=CARD-GONE
    detail="bus has $bus of $seen"
fi

# The fields a reader wants first, per card.  The fb pair is kept because the stop bit
# set in both words is the shape of a wedged handshake, and it is visible there a whole
# switch before the governor calls anything an error.
heart=$(awk '
    /^[0-9a-f][0-9a-f]*:[0-9a-f][0-9a-f]*:[0-9a-f][0-9a-f]*\.[0-9]/ {
        gsub(/,/, "")
        sw = "-"; er = "-"; fb = "-"
        for (i = 1; i <= NF; i++) {
            if ($i == "switches") sw = $(i + 1)
            if ($i == "errors") er = $(i + 1)
            if ($i == "fb") fb = $(i + 1)
        }
        state = $9
        if (index($0, "halted")) state = state "+halted"
        printf "%s%s %s sw=%s err=%s fb=%s", sep, $1, state, sw, er, fb
        sep = " | "
    }' <<<"$status")
log "$verdict ${detail}| ${heart:-no card in the status file}"

# The scene, once per change of verdict rather than every minute: what the module and
# the firmware said on the way, and whether the cards still answer NVML.  The nvidia-smi
# probe is bounded because a card whose firmware has stopped answering RPCs sits on one
# for twenty seconds, and a watchdog that hangs stops logging.
previous=$(sed -n 's/^verdict=\(.*\)/\1/p' "$STATE" 2>/dev/null)
if [ "$verdict" != OK ] && [ "$verdict" != "$previous" ]; then
    dmesg 2>/dev/null | grep -aE 'cmp_hbm_pm|Xid' | tail -12 |
        while read -r line; do log "  kern: ${line:0:180}"; done
    log "  nvidia-smi: $(timeout 12 nvidia-smi --query-gpu=index,name,pci.bus_id \
        --format=csv,noheader 2>&1 | tr '\n' ';' || echo 'no answer within 12 s')"
fi

printf 'verdict=%s\nbus=%s\n' "$verdict" "$seen" >"$STATE"
