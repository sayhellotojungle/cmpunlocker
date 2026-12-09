#!/bin/bash
# cmpunlocker: one attempt at a boot-time change, with the number that calls it a failure
# written down before the reboot that might not come back from.
#
# The problem this exists for: a card change here is installed, then the box is power
# cycled, and either it comes back or it does not.  When it does not there is no console
# on the machine, no SSH, and on a box whose journal was volatile no log of the boot that
# hung either.  The operator is left to decide from outside whether to go in and pull a
# drive.  That is the same position as bisecting a bug with no debugger and one shot per
# hour, so the machine is given the two things a bisect needs:
#
#   * a count of how many times the box has booted since the change was armed, kept
#     where a boot that hangs can still reach it, and
#   * a rollback it can perform itself, from a snapshot taken while the box was known
#     good, which the count triggers on its own without anybody there.
#
# So an attempt costs a reboot and a stack trace instead of a person at the rack, and
# "it hung twice" is an answer rather than a mystery.
#
#   cmp-attempt begin <name>     snapshot what decides the boot path, arm the marker
#   cmp-attempt boot-check       what the early unit runs on every boot while armed
#   cmp-attempt pass             the box came back and was read: disarm, keep the snapshot
#   cmp-attempt status           what is armed, how many tries it has left, what is kept
#
# The marker is a file in /etc, not in /run: /run is a tmpfs and would be empty by the
# time the next boot looked for it, which is the exact boot this is about.  It cannot be
# in the home directory of whoever armed it either: that is where a hand cleanup looks
# first, and a marker that has been tidied away is a guard that never fires and never
# says so.
set -u

# Everything this script reads or writes lives under one root, so the rollback can be
# exercised in a directory instead of on a machine: a guard that has never been seen to
# roll anything back is a guess about a reboot nobody wants to spend finding out.
ROOT="${CMP_ATTEMPT_ROOT:-/}"
MARK="${CMP_ATTEMPT_MARK:-${ROOT}/etc/cmpunlocker/attempt}"
SNAP="${CMP_ATTEMPT_SNAP:-${ROOT}/var/backups/cmp-attempt}"
RECORD="${CMP_ATTEMPT_RECORD:-${ROOT}/var/log/cmp-attempt.log}"
MODPROBE_D="${ROOT}/etc/modprobe.d"
MODULES_LOAD_D="${ROOT}/etc/modules-load.d"
KVER="${CMP_ATTEMPT_KVER:-$(uname -r)}"
MODDIR="${CMP_ATTEMPT_MODDIR:-${ROOT}/lib/modules/${KVER}/updates/cmpunlocker}"
# How many boots may find the marker still armed before the change is called a failure.
# Two: the first is the boot that hangs, and a box that hung once could have hung on
# something else entirely; the third is not a coincidence.
MAX_TRIES="${CMP_ATTEMPT_MAX:-2}"
# Which boot this is.  The counter is only worth anything if one boot adds one to it, and
# a boot can reach boot-check more than once: systemd starts the unit in the initrd image
# on some boxes and again on the real root, and a reboot triggered by the rollback is
# still the same kernel boot if it happens before the count was written.  The kernel's
# boot id is the one thing that changes exactly once per boot, and it is what the marker
# keeps so that the second visit can recognize itself.
BOOT_ID="${CMP_ATTEMPT_BOOT_ID:-$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo unknown)}"
# The keys that describe an installed build, and are therefore part of what a rollback has
# to put back.  verify.sh reads these instead of being told, so leaving one behind would
# have it report the driver that is no longer there.  Every file driver/build.sh writes
# into the module directory has to be named here, and tests/test_boot_guard.py checks the
# two lists against each other for that reason: a record added to the build and not to
# this one survives a rollback with the old driver under it, which is the same class of
# lie as the p2p_enabled this list exists to prevent.
RECORDS=(a100_as_cmp fuse_side p2p_enabled card_profile driver_version unlock_geometry
         gpu_inventory)

log() {
    # The journal if there is a logger, and always the file: when the thing that failed
    # is the boot, journald is the first suspect, and the operator reads this on the next
    # successful boot.  Tests switch the journal half off -- a sandbox that still calls
    # the host's logger leaves six fake attempts in the journal of whoever ran the suite.
    if [ "${CMP_ATTEMPT_NO_LOGGER:-0}" != 1 ] && command -v logger >/dev/null 2>&1; then
        logger -t cmp-attempt -- "$*"
    fi
    { mkdir -p "$(dirname "${RECORD}")" && printf '%s %s\n' "$(date '+%F %T')" "$*" >> "${RECORD}"; } 2>/dev/null
    printf '%s\n' "$*"
}

field() {
    # Reading the marker without sourcing it.  An armed field holds a timestamp, with a
    # space in the value, and a file that cannot be sourced with a space in a value is a
    # marker that fails the one time it matters: the rollback does not run, and nothing
    # on the console says it did not.
    local key=$1
    [[ -f "${MARK}" ]] || return 1
    sed -n "s/^${key}=//p" "${MARK}" | tail -1
}

write_marker() {
    # All the fields at once, written to a temporary file and moved over the old one.
    # Two things are being avoided here.  A partial line is worse than no marker -- a
    # file whose tries= line was truncated mid-write reads as tries= and this script
    # gives up on counting -- and the move is also how the caller learns whether the
    # write worked at all, which is the question a sed -i answers by printing nothing
    # and leaving the counter where it was.
    local tmp="${MARK}.cmp-attempt.$$"
    printf 'name=%s\narmed=%s\ntries=%s\nmax=%s\nsnapshot=%s\nboot=%s\n' "$@" > "${tmp}" 2>/dev/null
    mv -f "${tmp}" "${MARK}" 2>/dev/null
}

now() { date '+%F %T'; }

snapshot_dir() {
    local name=$1
    [[ "${name}" =~ ^[A-Za-z0-9._+-]+$ ]] || { log "refusing '$name' as a snapshot name"; return 1; }
    printf '%s/%s' "${SNAP}" "${name}"
}

begin() {
    local name=${1:?usage: cmp-attempt begin <name>}
    local dir
    dir="$(snapshot_dir "${name}")" || return 1
    [[ -d "${MODDIR}" ]] || { log "no ${MODDIR}: nothing to snapshot, and nothing to roll back to"; return 1; }
    # Refuse to arm over an armed attempt: two markers is one rollback that restores the
    # wrong state, and the person who armed the second one is not going to know which.
    if [[ -f "${MARK}" ]]; then
        log "already armed for '$(field name)': cmp-attempt pass first, or say what you are giving up on"
        return 1
    fi
    # One directory per place the files live, not one flat directory: the same basename,
    # cmpunlocker-hbm.conf, exists in /etc/modprobe.d and /etc/modules-load.d with
    # completely different meanings (module options in one, "load this module" in the
    # other), and a flat snapshot would hand each back to the wrong one.
    # The marker's own directory is created here and not assumed: on a machine the
    # installer ran on, /etc/cmpunlocker already exists, so a begin that could not write
    # its marker still exits 0 and looks like it armed the attempt.  It armed nothing, and
    # the boot that then hung had nothing counting it.
    mkdir -p "${SNAP}" "$(dirname "${MARK}")" \
        "${dir}/modules" "${dir}/modprobe.d" "${dir}/modules-load.d" "${dir}/record"
    cp -a "${MODPROBE_D}"/cmp-*.conf "${MODPROBE_D}"/cmpunlocker-*.conf "${dir}/modprobe.d/" 2>/dev/null
    cp -a "${MODULES_LOAD_D}"/cmpunlocker-*.conf "${dir}/modules-load.d/" 2>/dev/null
    for r in "${RECORDS[@]}"; do
        [[ -f "${MODDIR}/${r}" ]] && cp -a "${MODDIR}/${r}" "${dir}/record/"
    done
    cp -a "${MODDIR}"/*.ko "${dir}/modules/" 2>/dev/null
    ( cd "${dir}" && find record modprobe.d modules-load.d modules -type f -print0 2>/dev/null \
        | xargs -0 -r sha256sum ) > "${dir}/SHA256SUMS" 2>/dev/null
    printf 'name=%s\narmed=%s\ntries=0\nmax=%s\nsnapshot=%s\n' \
        "${name}" "$(now)" "${MAX_TRIES}" "${dir}" > "${MARK}.probe" 2>/dev/null \
        || { log "cannot write a marker into $(dirname "${MARK}"): refusing to arm, because an attempt that cannot be counted is an attempt that will never roll itself back"; rm -f "${MARK}.probe"; return 1; }
    rm -f "${MARK}.probe"
    write_marker "${name}" "$(now)" 0 "${MAX_TRIES}" "${dir}" "" \
        || { log "the marker vanished between the probe and the write: refusing to arm"; return 1; }
    local modules configs
    modules=$(find "${dir}/modules" -name '*.ko' 2>/dev/null | wc -l)
    configs=$(find "${dir}/modprobe.d" "${dir}/modules-load.d" -type f 2>/dev/null | wc -l)
    log "armed '${name}': ${modules} module(s) and ${configs} config file(s) in ${dir}, ${MAX_TRIES} boot(s) before it rolls itself back"
}

restore() {
    local dir=$1
    if [[ ! -d "${dir}" || ! -s "${dir}/SHA256SUMS" ]]; then
        log "snapshot ${dir} is not there: leaving the box as it is, which is the answer that needs a person"
        return 1
    fi
    # Config first and unconditionally: it is what usually makes a boot unbootable, it is
    # what this script is most reliable about, and a box that comes back up with the old
    # modules and the new config is still a box you can log into and read.
    if compgen -G "${dir}/modprobe.d/*.conf" > /dev/null; then
        rm -f "${MODPROBE_D}/cmp-pcie-gen2.conf" "${MODPROBE_D}/cmpunlocker-hbm.conf"
        cp -a "${dir}"/modprobe.d/*.conf "${MODPROBE_D}/"
    else
        # The one branch where a rollback can quietly do nothing: an empty or mistyped
        # snapshot directory matches no glob, the count reaches its limit, the marker is
        # removed, and the box keeps booting the change that failed while the log says
        # "restored".  A snapshot with no config in it cannot roll back the boot path, so
        # it has to be the loudest thing said about this attempt.
        log "WARNING: ${dir} holds no modprobe.d/*.conf: the boot path is NOT being rolled back"
    fi
    # A directory the snapshot has nothing for goes back to nothing: a modules-load.d
    # line that survived its own rollback loads a module on the next boot that was not
    # there on the last good one, which is how a partial rollback looks like a new bug.
    if compgen -G "${dir}/modules-load.d/*.conf" > /dev/null; then
        cp -a "${dir}"/modules-load.d/*.conf "${MODULES_LOAD_D}/"
    else
        rm -f "${MODULES_LOAD_D}/cmpunlocker-hbm.conf"
    fi
    for r in "${RECORDS[@]}"; do
        if [[ -f "${dir}/record/${r}" ]]; then
            cp -a "${dir}/record/${r}" "${MODDIR}/${r}"
        elif [[ -d "${dir}/record" ]]; then
            # The snapshot knows this layout and chose to hold nothing: the installed build
            # had no such record either, so neither should the restored one.  Leaving the
            # live copy in place would have verify.sh describing a driver that is gone --
            # a p2p_enabled of "bar1" over a mailbox driver is a lie an operator acts on.
            rm -f "${MODDIR}/${r}"
        fi
        # No record/ directory at all means this snapshot was written by a different
        # version of this script, and "I cannot find it" is not the same statement as "it
        # was not there": delete on that evidence and a rollback that fixes the config
        # quietly takes the records with it, which is how the first real use of this
        # script left p2p_enabled behind.
    done
    # Modules are verified before they go back, because a snapshot on a disk that filled
    # up mid-copy restores a module that fails to load, and a box whose driver fails to
    # load looks identical to a box whose driver hung.
    if ( cd "${dir}" && sha256sum -c --quiet SHA256SUMS ) 2>/dev/null; then
        compgen -G "${dir}/modules/*.ko" > /dev/null && cp -a "${dir}"/modules/*.ko "${MODDIR}/"
    else
        log "snapshot ${dir} does not match its own checksums: restored the config only, modules untouched"
    fi
    command -v depmod >/dev/null 2>&1 && depmod -a "${KVER}" 2>/dev/null
    # The panic arms the last try sets are kernel-global and not part of any snapshot: an
    # unarmed box that still carries them panics on an unrelated blocked task one day.
    # Written the same way they are written above -- a group, so that a kernel without
    # the knob stays quiet instead of printing a shell error on a console nobody reads.
    { echo 0 > /proc/sys/kernel/hung_task_panic; } 2>/dev/null
    { echo 0 > /proc/sys/kernel/hung_task_timeout_secs; } 2>/dev/null
    { echo 60 > /proc/sys/kernel/panic; } 2>/dev/null
    log "restored ${dir}"
}

boot_check() {
    [[ -f "${MARK}" ]] || exit 0
    local name tries max snapshot armed
    name="$(field name)"; tries="$(field tries)"; max="$(field max)"; snapshot="$(field snapshot)"
    armed="$(field armed)"
    if [[ ! "${tries}" =~ ^[0-9]+$ ]] || [[ ! "${max}" =~ ^[0-9]+$ ]]; then
        # A marker this script cannot read is a marker it cannot count, and an attempt that
        # cannot be counted is an attempt that never rolls back.  Say so and stop, rather
        # than guessing a number and rebooting a broken box again.
        log "${MARK} is not readable (tries='${tries}' max='${max}'): not counting, not rolling back"
        exit 1
    fi
    if [[ "${BOOT_ID}" != "unknown" && "$(field boot)" == "${BOOT_ID}" ]]; then
        # One boot, one count.  Without this an attempt can be spent twice by the same
        # boot -- on a box whose initrd carries this unit as well as the real root, or on
        # a re-entry after the panic settings were armed -- and the rollback then lands
        # one boot early, on the boot that might have come good.
        log "boot ${BOOT_ID} was already counted for '${name}' (tries=${tries}): counting it twice would spend the attempt on one boot"
        exit 0
    fi
    tries=$((tries + 1))
    if ! write_marker "${name}" "${armed}" "${tries}" "${max}" "${snapshot}" "${BOOT_ID}" \
        || [[ "$(field tries)" != "${tries}" ]]; then
        # This is the failure mode this script has now hit twice: it announced "boot 1 of
        # 2" while the number on disk stayed at 0, because the /etc it was handed was
        # read-only.  A counter that cannot be written is not a guard, so say it in the
        # words an operator will read, and exit non-zero so systemctl says it too.
        log "CANNOT WRITE ${MARK}: '${name}' is NOT being counted and will not roll itself back; this box is on its own"
        exit 1
    fi
    log "boot ${tries} of ${max} while '${name}' is armed (armed ${armed})"
    if (( tries > max )); then
        log "giving up on '${name}' after ${max} boot(s) that did not reach cmp-attempt pass"
        restore "${snapshot}"
        rm -f "${MARK}"
        exit 0
    fi
    if (( tries == max )); then
        # The last try has to be able to end by itself.  A probe that hangs is a box that
        # sits there forever with its log in memory; a hung task that panics instead
        # writes the blocked stack, reboots into this unit, and the count above does the
        # rollback.  This is why the arm is set here and not kept on all the time: a
        # machine that panics on any blocked task panics on ZFS or NFS one day too.
        #
        # Each knob is checked as it is written, and the log says which ones took.  The
        # three are one mechanism -- a blocked task, a panic, a reboot -- and a kernel
        # built without CONFIG_DETECT_HUNG_TASK has no hung_task_panic at all, so a line
        # claiming the box will panic on a hang is a claim about three files, not about
        # one.  A redirect that fails is reported by the shell, not by echo, so the write
        # is wrapped in a group: otherwise the failure lands on the console of the very
        # boot nobody is watching.
        local took=() absent=() knob file value
        for knob in hung_task_timeout_secs:120 hung_task_panic:1 panic:15; do
            file="/proc/sys/kernel/${knob%%:*}"; value="${knob##*:}"
            if { echo "${value}" > "${file}"; } 2>/dev/null; then
                took+=( "${file#/proc/sys/kernel/}" )
            else
                absent+=( "${file#/proc/sys/kernel/}" )
            fi
        done
        if (( ${#absent[@]} == 0 )); then
            log "last try: a hang now panics after 120s and reboots 15s later"
        elif (( ${#took[@]} == 0 )); then
            log "last try: NOT armed (${absent[*]} not writable here), so a hang sits there until the count rolls it back"
        else
            log "last try: partially armed, missing ${absent[*]} -- check that line before trusting a hang to end by itself"
        fi
    fi
}

case "${1:-}" in
    begin)
        shift; begin "$@"
        ;;
    boot-check)
        boot_check
        ;;
    pass)
        if [[ -f "${MARK}" ]]; then
            name="$(field name)"
            log "'${name}' survived the boot; disarming (snapshot kept)"
            rm -f "${MARK}"
        else
            echo "nothing armed"
        fi
        ;;
    status)
        if [[ -f "${MARK}" ]]; then
            sed 's/^/  /' "${MARK}"
        else
            echo "  nothing armed: the boot path is whatever is installed"
        fi
        echo "  snapshots:"
        find "${SNAP}" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | sort | sed 's/^/    /'
        ;;
    *)
        echo "usage: cmp-attempt {begin <name>|boot-check|pass|status}" >&2
        exit 2
        ;;
esac
