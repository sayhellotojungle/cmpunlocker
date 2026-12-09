"""The link helper's register decode: is the link already at its target.

A Gen2 x16 link carrying traffic reads LnkSta 0x1102 at the GPU and 0x2102 at its
upstream bridge: the speed and width agree at both ends and everything that differs is
an optional status bit, which the two ends do not implement alike. The helper previously
required bit 15 of that register, on the assumption that it is Data Link Layer Active;
it is Link Autonomous Bandwidth Status, and it reads clear on a settled link. The
predicate therefore never passed on a link that had settled: every card was retrained on
every boot, none was reported as a success, and the card the driver had trained to Gen4
was retrained back to Gen2. The service that ran it has been removed, which
test_the_helper_is_a_tool_and_not_a_boot_step asserts. The decode remains under test
because it is what allows this helper to be run by hand without repeating that retrain.
"""
import re
import subprocess

import pytest

import repo

HAMMER = repo.ROOT / "tools" / "hammer.sh"

# LnkSta, the minimum generations it must satisfy, the ones it must not, and what it
# is.  Speed is bits 3:0, negotiated width bits 9:4, Link Training bit 11.
CASES = [
    ("1102", [2], [3], "Gen2 x16 carrying traffic"),
    ("1103", [2, 3], [4], "Gen3 x16, the speed a Gen3 bridge caps the card to"),
    ("1104", [2, 3, 4], [5], "Gen4 x16, what the driver's Gen4 sequence produced"),
    ("F103", [2, 3], [4], "Gen3 x16 with DL_Active and both event bits set: still up"),
    ("1902", [], [2], "Gen2 x16 with Link Training set: not settled, so not yet"),
    ("0002", [], [2], "Gen2 at width zero: that is not a link"),
    ("1101", [], [2], "x16 at Gen1: below every target this package sets"),
]

# The helper is sourced, so the predicate under test is the one in tools/hammer.sh and
# not a copy of it; only the register read is replaced -- and it has to be replaced
# with a variable, because inside the function $2 is the function's own argument, and
# hammer.sh runs with set -u, so a slipped one there is an error rather than a lie.
SCRIPT = "\n".join([
    "set -uo pipefail",
    'source "$1"',
    'CMPUNLOCKER_TEST_LNKSTA="$2"',
    'read_link_status() { echo "${CMPUNLOCKER_TEST_LNKSTA}"; }',
    'for t in $3; do',
    '    if link_is_up_at "0000:05:00.0" "$t"; then echo "$t up"; else echo "$t down"; fi',
    "done",
])


def classify(status, targets):
    r = subprocess.run([repo.bash(), "-c", SCRIPT, "hammer", str(HAMMER), status,
                        " ".join(str(t) for t in targets)],
                       capture_output=True, text=True, errors="replace")
    assert r.returncode == 0, r.stderr
    verdicts = {}
    for line in r.stdout.splitlines():
        target, verdict = line.split()
        verdicts[int(target)] = verdict == "up"
    assert set(verdicts) == set(targets), \
        "the harness answered %r for %r (stdout %r)" % (verdicts, targets, r.stdout)
    return verdicts


@pytest.mark.parametrize("status,up,down,what", CASES,
                         ids=[case[3] for case in CASES])
def test_link_state_is_read_as_measured(status, up, down, what):
    verdicts = classify(status, sorted(set(up) | set(down)))
    for target in up:
        assert verdicts[target], "%s (%s) is up at Gen%d" % (status, what, target)
    for target in down:
        assert not verdicts[target], "%s (%s) is not up at Gen%d" % (status, what, target)


def test_the_event_bits_are_the_write_one_to_clear_pair():
    """The acknowledge has to write the event bits, or it acknowledges nothing.

    Bits 14 and 15 are what a retrain sets; the pair the helper used to write (11/12)
    are Link Training and Slot Clock Configuration, both read-only, so the write was
    ignored and every later read still looked like a link that had just changed.
    """
    verdicts = classify("F103", [4])          # event bits and DL_Active set, Gen3
    assert verdicts[4] is False, "bits 13/14/15 must not be mistaken for a speed"
    r = subprocess.run([repo.bash(), "-c", 'source "$1"; echo $LINKSTA_EVENT_MASK',
                        "hammer", str(HAMMER)], capture_output=True, text=True,
                       errors="replace")
    assert r.stdout.strip() == "0x6000", r.stdout


def test_the_helper_is_a_tool_and_not_a_boot_step():
    """No boot-time unit ships, and an install that had one gets it disarmed.

    The driver is the only component that can bring a card up at boot: BAR0 is mapped
    by the driver and this helper reaches only config space. A boot with the unit
    disabled is what established that: each card came up at the speed its own driver had
    trained it to, Gen2 or Gen4, and the journal held no gen2.service entry to explain
    the difference. A unit added back to the package would introduce a second writer
    that runs after the driver, which is the condition that retrained the trained Gen4
    link back to Gen2.
    """
    assert not (repo.ROOT / "systemd" / "gen2.service").exists()
    assert not (repo.ROOT / "tools" / "service.sh").exists()
    install = (repo.ROOT / "install.sh").read_text(encoding="utf-8")
    disarm = re.search(r"for legacy_unit in ([^;]+);", install)
    assert disarm and "gen2.service" in disarm.group(1), \
        "install.sh must disarm the unit older installs left enabled"
    # Two more names, both of which a box that upgraded rather than reinstalled can still
    # be running: the timer that armed the hammer on a schedule, and the watchdog unit
    # that predates this installer.  Either one retrains a link the driver has already
    # trained, which is the condition this feature cannot survive.
    assert "gen2-hammer.timer" in disarm.group(1), \
        "install.sh must disarm the hammer timer older installs armed"
    assert "cmpunlocker.service" in disarm.group(1), \
        "install.sh must disarm the watchdog unit that predates it"
    # `disable` alone only drops the .wants symlink, and this installer writes to one of
    # three search paths; a packaged install used another one.
    assert "/usr/lib/systemd/system" in install, \
        "install.sh must remove the unit wherever systemd searches for it"
    # The same list on the way out, parsed the same way: an uninstall that leaves a timer
    # behind leaves something that writes the link.
    remove = (repo.ROOT / "remove.sh").read_text(encoding="utf-8")
    removed = re.search(r"for legacy_unit in ([^;]+);", remove)
    assert removed and removed.group(1).split() == disarm.group(1).split(), \
        "install.sh and remove.sh must disarm the same legacy units"
    assert "systemctl enable" not in install, "install.sh must not arm anything at boot"
    assert "/usr/local/sbin/gen2-hammer" in install, "the manual tool is still installed"


def test_verify_owns_the_link_floor():
    """verify.sh judges the link itself, with Gen2 as the floor and nothing above it
    called a failure.

    That judgement used to be borrowed from tools/service.sh, the installer for the
    deleted unit; delegating to a script that no longer exists would silently skip the
    check, and demanding exactly Gen2 would report the driver's own Gen4 as a fault.
    """
    verify = (repo.ROOT / "verify.sh").read_text(encoding="utf-8")
    assert "generation >= 2" in verify, "Gen2 is the floor"
    assert "GEN${generation} OK" in verify, "whatever was negotiated above it is reported"
    # Above the floor, the card's own ceiling is worth reporting rather than hiding,
    # and the register that states it is Link Capabilities 2 at CAP_EXP+2c: read some
    # other offset and the extra column is a guess printed with confidence.
    assert "Gen4 missed" in verify, ("a card whose fuses allow more than its link "
                                     "carries is named, without failing the run")
    assert 'CAP_EXP+2c.l' in verify, ("the speed vector comes from Link Capabilities 2, "
                                      "not from a remembered offset")
    code = "\n".join(line.split("#")[0] for line in verify.splitlines())
    assert "service.sh" not in code, "the link check cannot be delegated to a deleted file"


def test_verify_names_the_other_writers_of_the_link():
    """LnkSta says what the link is, not who made it that way, and the two ways a card ends
    up back on Gen2 from outside the driver are invisible to that register.

    A retrain unit that survived an upgrade runs after the driver and therefore writes last;
    and a second /etc/modprobe.d file replaces the whole NVreg_RegistryDwords string, so the
    speed key the driver reasons about is not the key the driver was handed. The second of
    those is only answerable by decoding what the driver echoes, because RMPcieLinkSpeed is
    one two-bit field per generation: a value written as though the key were a mask closes a
    generation, and nothing in the driver notices.
    """
    verify = (repo.ROOT / "verify.sh").read_text(encoding="utf-8")
    assert "Checking who else writes the link" in verify
    assert "gen2-hammer.timer" in verify, "the armed hammer is one of the stale units"
    assert "/usr/lib/systemd/system" in verify, "a unit file can live in any of three places"
    assert "setpci" in verify and "current_link_speed" in verify, \
        "something else's ExecStart is found by what it writes, not by its name"
    assert "RegistryDwords" in verify, "the driver's echo of the key, not the installer's file"
    assert "reserved" in verify, "a field value of 3 is named, not decoded away"
    assert "EnablePCIeGen3" in verify, "that key rewrites the speed key to Gen3 alone"
