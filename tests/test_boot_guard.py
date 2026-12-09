"""The boot guard: a machine that may not come back has to bring itself back.

One of this project's installs left a bench unable to reach the network, with no console,
no SSH, and no log of the boot that hung because the journal had been volatile.  Nothing
in that position is diagnosable, so the machine is given a counter it can reach from a
boot that hangs and a rollback it can perform with nobody there: ``begin`` snapshots what
decides the boot path, the early unit counts the boots that find the marker still armed,
and the last try arms a hung-task panic so that a probe that never finishes reboots the
box into its own rollback instead of sitting there.

What this checks is the seam a reboot cannot check afterwards.  The first version of the
marker file stored a timestamp with a space in it, which meant the marker could not be
read by the code that was going to act on it, and the rollback it was supposed to trigger
never ran at all, on any boot, because the reader died before reaching it.  So the
sequence here is the real one: break the boot path on purpose, boot the box three
times in a directory, and require the state that was good to be back byte for byte.
The guard unit is checked here too, because a unit file with no ``[Install]`` section
is static, and a static unit never runs at boot, which is the second version of this
script's silent failure.
"""
import os
import re
import subprocess
import uuid

import pytest

import repo

GUARD = repo.ROOT / "tools/cmp-attempt.sh"
UNIT = repo.ROOT / "tools/cmp-attempt-guard.service"
KVER = "guard-test-kernel"
GOOD_CONF = ('options nvidia cmp_pcie_gen=0 NVreg_EnableResizableBar=0 '
             'NVreg_RegistryDwords="RmForceEnableGen2=1;RMPcieLinkSpeed=0xF;'
             'RmForceDisableIomapWC=1;CMPEnable80G=1;CMPEnableHbmPm=1;CMPEnableP2PMailbox=1"\n')
BAD_CONF = ('options nvidia cmp_pcie_gen=0 NVreg_EnableResizableBar=1 '
            'NVreg_RegistryDwords="RmForceEnableGen2=1;RMPcieLinkSpeed=0x15;'
            'RmForceDisableIomapWC=1;CMPEnable80G=1;CMPEnableHbmPm=1;'
            'RMForceStaticBar1=1;RMPcieP2PType=1;CMPEnableP2PMailbox=1"\n')


class Box:
    """A root filesystem with a boot path in it, and no kernel to boot."""

    @staticmethod
    def write(path, text):
        """Write bytes, not the host's line endings.

        These are Linux files being staged on whatever machine runs the suite, and the
        assertion at the end of the rollback test is that the restored file is the one
        that booted.  Python's text mode would turn every \\n into \\r\\n on Windows and
        the comparison would then fail for a reason that has nothing to do with the
        guard -- and worse, would only fail there.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.replace("\r\n", "\n").encode())

    def __init__(self, tmp):
        if repo.bash() is None:
            pytest.skip("no bash that runs a command here: the guard is a shell script, "
                        "and asserting about it without one tests the host, not the script")
        self.root = tmp / "root"
        self.moddir = self.root / "lib/modules" / KVER / "updates/cmpunlocker"
        (self.root / "etc/modprobe.d").mkdir(parents=True)
        (self.root / "etc/modules-load.d").mkdir(parents=True)
        self.moddir.mkdir(parents=True)
        self.conf = self.root / "etc/modprobe.d/cmp-pcie-gen2.conf"
        self.write(self.conf, GOOD_CONF)
        self.write(self.root / "etc/modprobe.d/cmp-rebar-shim.conf",
                   "options cmp_rebar_shim mode=5 commit=1\n")
        self.write(self.root / "etc/modules-load.d/cmpunlocker-hbm.conf", "cmp_hbm_pm\n")
        for module in ("nvidia.ko", "cmp_hbm_pm.ko"):
            self.write(self.moddir / module, "mock module; not loadable\n")
        self.write(self.moddir / "p2p_enabled", "mailbox\n")
        self.write(self.moddir / "a100_as_cmp", "0x20b5\n")
        self.record = self.root / "var/log/cmp-attempt.log"

    def run(self, *args, boot=None):
        shell = repo.bash()          # chosen by Box.__init__, which skipped without one
        env = {"PATH": "/usr/bin:/bin", "NO_COLOR": "1",
               # as_posix, not str: the guard globs "${dir}/modprobe.d/*.conf" to find a
               # snapshot, and a Windows path's backslashes are glob escapes, so the
               # restore would silently match nothing and report that it had restored
               # everything.  A forward-slash path is what the script was written for and
               # is what a bash on any host understands; on Linux this changes nothing.
               "CMP_ATTEMPT_ROOT": self.root.as_posix(),
               "CMP_ATTEMPT_KVER": KVER,
               # Each call is a different boot unless the test says otherwise, because
               # the counter is only meaningful if one kernel boot adds one to it, and a
               # test suite that ran under the machine's real boot id would have every
               # call below be the same boot.
               "CMP_ATTEMPT_BOOT_ID": boot or uuid.uuid4().hex}
        return subprocess.run([shell, str(GUARD), *args], env=env, text=True,
                              errors="replace",        # a tool's own error message is not
                              capture_output=True,     # something to crash the suite over
                              timeout=30, cwd=str(repo.ROOT))

    def marker(self):
        path = self.root / "etc/cmpunlocker/attempt"
        if not path.exists():
            return {}
        return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines() if "=" in line)

    def break_the_boot_path(self):
        """The way an installer does it: same file, different keys, plus a new module."""
        self.conf.write_text(BAD_CONF)
        (self.moddir / "p2p_enabled").write_text("bar1\n")
        (self.moddir / "nvidia.ko").write_text("a driver that hangs in probe\n")
        (self.root / "etc/modules-load.d/cmpunlocker-hbm.conf").unlink()


def test_a_boot_that_never_reached_pass_rolls_the_boot_path_back_itself(tmp_path):
    box = Box(tmp_path)
    assert box.run("begin", "bar1-route").returncode == 0
    marker = box.marker()
    assert marker["tries"] == "0" and marker["max"] == "2"
    # The value that broke the first version: an armed timestamp holds a space, so a
    # marker read by sourcing it dies exactly when the rollback was supposed to run.
    assert " " in marker["armed"], "the marker has to survive a value with a space in it"

    box.break_the_boot_path()
    box.run("boot-check")
    assert box.conf.read_text(encoding="utf-8") == BAD_CONF, "one failed boot is not yet a failure"
    assert box.marker()["tries"] == "1"

    box.run("boot-check")
    assert box.marker()["tries"] == "2", "the last armed try must still be counted"
    box.run("boot-check")
    assert box.marker() == {}, "an attempt that gave up has to be disarmed, or it rolls back forever"
    assert box.conf.read_text(encoding="utf-8") == GOOD_CONF, "the config that booted is not back"
    assert (box.moddir / "p2p_enabled").read_text(encoding="utf-8") == "mailbox\n"
    assert "hangs in probe" not in (box.moddir / "nvidia.ko").read_text(encoding="utf-8")
    assert (box.root / "etc/modules-load.d/cmpunlocker-hbm.conf").exists()
    assert "giving up" in box.record.read_text(encoding="utf-8")


def test_a_snapshot_taken_after_the_change_restores_the_change(tmp_path):
    """begin first, or the rollback puts back the thing that failed to boot.

    There is nothing the guard can do about the order here: it cannot know which state was
    the last one a card was booted in.  What it can do is keep saying it, which is why
    this is asserted as behaviour rather than left as a comment in the usage text.
    """
    box = Box(tmp_path)
    box.break_the_boot_path()
    box.run("begin", "too-late")
    for _ in range(3):
        box.run("boot-check")
    assert box.conf.read_text(encoding="utf-8") == BAD_CONF, "the guard restored something other than its snapshot"
    assert (box.moddir / "p2p_enabled").read_text(encoding="utf-8") == "bar1\n"
    assert not box.marker(), "and disarmed itself, so a wrong snapshot is not permanent"


def test_arming_twice_is_refused_because_one_rollback_can_only_be_one_thing(tmp_path):
    box = Box(tmp_path)
    assert box.run("begin", "first").returncode == 0
    result = box.run("begin", "second")
    assert result.returncode != 0
    assert "already armed" in result.stdout + result.stderr
    assert box.marker()["name"] == "first"


def test_one_kernel_boot_spends_one_try(tmp_path):
    """Two counts for one boot is a rollback that arrives before the box had its chance.

    The unit can be started twice on the same boot -- some boxes carry it in the initrd
    image and run it again on the real root -- and the guard's whole bargain is that the
    number it holds is the number of boots that came back without a pass.  The kernel's
    boot id changes exactly once per boot, so that is what a count is keyed on.
    """
    box = Box(tmp_path)
    assert box.run("begin", "once").returncode == 0
    box.run("boot-check", boot="boot-one")
    assert box.marker()["tries"] == "1"
    box.run("boot-check", boot="boot-one")
    assert box.marker()["tries"] == "1", "the same boot counted itself twice"
    assert "already counted" in box.record.read_text(encoding="utf-8")
    box.run("boot-check", boot="boot-two")
    assert box.marker()["tries"] == "2", "a different boot must still be counted"


@pytest.mark.skipif(os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="only a posix non-root user honours a directory it should not write")
def test_a_counter_that_cannot_be_written_says_so_rather_than_reassuring_everyone(tmp_path):
    """How this guard failed on real hardware, and the reason it now exits 1.

    It printed a boot count to the console while the file on disk kept tries=0: the unit
    had been started before the root was remounted read-write, so the write went
    nowhere and nothing announced it, and the boot that needed the rollback got none.  A
    guard that cannot count has to be the loudest thing in the log that morning, and it
    must not start restoring from a count it does not have.
    """
    box = Box(tmp_path)
    assert box.run("begin", "unwritable").returncode == 0
    marker_dir = box.root / "etc/cmpunlocker"
    marker_dir.chmod(0o500)
    try:
        result = box.run("boot-check")
    finally:
        marker_dir.chmod(0o755)
    assert result.returncode != 0, "an uncounted boot must fail the unit, not please it"
    assert "NOT being counted" in result.stdout + result.stderr
    assert box.marker()["tries"] == "0"
    assert box.conf.read_text(encoding="utf-8") == GOOD_CONF, "no count, no restore: the count is the trigger"


@pytest.mark.skipif(os.name != "posix",
                    reason="Windows honours neither the mode nor the owner a directory has here")
def test_begin_refuses_to_arm_where_the_marker_cannot_be_written(tmp_path):
    """An armed attempt that was never written is an attempt nobody is watching.

    The first version of this guard let begin succeed on a box where /etc/cmpunlocker
    did not exist, so the installer's output read like the boot was covered.  Saying no
    at arm time is the only place this can be said where anybody is listening.
    """
    box = Box(tmp_path)
    marker_dir = box.root / "etc/cmpunlocker"
    marker_dir.mkdir()
    marker_dir.chmod(0o500)
    try:
        result = box.run("begin", "nowhere")
    finally:
        marker_dir.chmod(0o755)
    assert result.returncode != 0
    assert "refusing to arm" in result.stdout + result.stderr
    assert not (marker_dir / "attempt").exists()


def test_the_unit_is_ordered_where_a_counter_can_actually_be_written():
    """Ordering is not only about beating the modules; it is about /etc being writable.

    Before the modules load, so the verdict is written before the thing that can hang;
    after the root is remounted read-write, so writing the verdict is possible at all.
    Both halves were learned the hard way, one from a unit that ran too late to matter
    and one from a unit that ran too early to write anything.
    """
    unit = UNIT.read_text(encoding="utf-8")
    assert re.search(r"^After=.*systemd-remount-fs\.service", unit, re.M), \
        "the counter lives in /etc; a unit started before the rw remount cannot write it"
    assert re.search(r"^Before=.*systemd-modules-load\.service", unit, re.M), \
        "counting after the modules load is reporting on a boot that is already lost"
    assert "ConditionPathExists=/etc/cmpunlocker/attempt" in unit, \
        "an unarmed box must not run this at all"
    assert "[Install]" in unit and re.search(r"^WantedBy=", unit, re.M), \
        "a unit with no [Install] section is static: it never runs at boot, and reports success"
    for reference in re.findall(r"(docs/[\w.\-]+)", unit):
        assert (repo.ROOT / reference).exists(), "%s points at a document that is not there" % reference


def test_the_last_try_arms_the_panic_it_claims_or_says_which_part_is_missing(tmp_path):
    """"A hang now panics" is a claim about three /proc files, and one test for it.

    The arm is the difference between a box that comes back by itself and a box sitting
    in the rack with a blocked task and nobody watching.  A kernel built without
    CONFIG_DETECT_HUNG_TASK has no hung_task_panic, and the first version of this wrote
    the three files with a bare redirect: the failure printed a shell error onto the
    console of the boot nobody was reading and then logged success anyway.
    """
    source = GUARD.read_text(encoding="utf-8")
    # Every write into /proc/sys goes through one guarded form: three in the rollback and
    # the loop that arms them.  A bare redirect there is not cosmetic -- bash reports a
    # failed redirect on its own stderr, which on a headless machine means the serial
    # console of a boot that nobody is watching, next to a log line that then claims
    # success.
    bare = [line.strip() for line in source.splitlines()
            if re.search(r"^\s*echo .* > /(proc/sys/kernel|\$\{)", line)]
    assert not bare, "written with a bare redirect: %r" % bare[:3]
    assert '{ echo "${value}" > "${file}"; } 2>/dev/null' in source, \
        "the arming loop no longer checks the knob it writes"
    for knob in ("hung_task_panic", "hung_task_timeout_secs", "panic"):
        assert re.search(r'\{ echo \S+ > /proc/sys/kernel/%s; \} 2>/dev/null' % knob, source), \
            "%s is not unarmed by the rollback" % knob

    box = Box(tmp_path)
    assert box.run("begin", "panic-arm").returncode == 0
    box.run("boot-check")                                  # try 1 of 2
    result = box.run("boot-check")                          # the last try, where it arms
    record = box.record.read_text(encoding="utf-8")
    claims = [line for line in record.splitlines() if "last try" in line]
    assert len(claims) == 1, "the arm is announced exactly once, on the last try: %r" % claims
    line = claims[0]
    if os.name != "posix":       # no /proc/sys at all off Linux: the honest answer is "not armed"
        assert "armed" in line
    elif "a hang now panics" in line:
        assert "missing" not in line and "NOT" not in line
    else:
        assert ("NOT armed" in line or "partially armed" in line), \
            "the log claims something between the two: %r" % line

def test_a_marker_that_cannot_be_counted_neither_counts_nor_rolls_back(tmp_path):
    """Guessing a number here means rebooting a broken box, so the guess is refused."""
    box = Box(tmp_path)
    box.run("begin", "unreadable")
    (box.root / "etc/cmpunlocker/attempt").write_text("tries=banana\nmax=2\nsnapshot=/tmp/x\n")
    result = box.run("boot-check")
    assert result.returncode != 0
    assert box.marker()["tries"] == "banana", "an unreadable marker must not be quietly rewritten"
    assert box.conf.read_text(encoding="utf-8") == GOOD_CONF


def test_a_snapshot_that_does_not_match_its_own_checksums_restores_only_the_config(tmp_path):
    """A half-copied snapshot restoring a half-copied module is a driver that fails to load.

    A box whose driver fails to load and a box whose driver hangs look the same from
    outside over SSH, so the rollback is only allowed to put modules back that it can
    vouch for.  The config has no such risk and has to come back regardless: it is the
    thing that made the box unbootable.
    """
    box = Box(tmp_path)
    box.run("begin", "corrupt")
    box.break_the_boot_path()
    box.run("boot-check")
    box.run("boot-check")
    snapshot = box.root / "var/backups/cmp-attempt/corrupt"
    (snapshot / "modules/nvidia.ko").write_text("truncated by a disk that filled up\n")
    box.run("boot-check")
    assert box.conf.read_text(encoding="utf-8") == GOOD_CONF, "the config escape hatch may not depend on the checksum"
    assert "hangs in probe" in (box.moddir / "nvidia.ko").read_text(encoding="utf-8"), \
        "a module that cannot be vouched for must stay exactly where it is"
    assert "checksum" in box.record.read_text(encoding="utf-8")


def test_a_snapshot_that_predates_the_current_layout_deletes_nothing_it_cannot_see(tmp_path):
    """"The file is not in my snapshot" and "I do not keep files like that" are different claims.

    The first real use of this guard rolled back a config correctly and quietly dropped
    ``p2p_enabled`` on the floor, because the snapshot had been written by an earlier
    version that kept the records beside the config instead of in ``record/``, and the
    restore read a missing directory as an instruction to remove the live file.  A box
    that comes back with a record naming a P2P route the driver does not implement is
    worse than a missing record: verify.sh reads these and reports what they say.
    """
    box = Box(tmp_path)
    box.run("begin", "old-layout")
    snapshot = box.root / "var/backups/cmp-attempt/old-layout"
    for kept in (snapshot / "record").iterdir():
        kept.rename(snapshot / kept.name)
    (snapshot / "record").rmdir()
    box.break_the_boot_path()
    for _ in range(3):
        box.run("boot-check")
    assert box.conf.read_text(encoding="utf-8") == GOOD_CONF, "the config escape hatch does not depend on the layout"
    assert (box.moddir / "p2p_enabled").read_text(encoding="utf-8") == "bar1\n", \
        "a record the snapshot cannot see is not a record the snapshot may delete"


def test_pass_disarms_and_keeps_the_snapshot_for_reading(tmp_path):
    box = Box(tmp_path)
    box.run("begin", "it-worked")
    assert box.run("pass").returncode == 0
    assert box.marker() == {}
    snapshot = box.root / "var/backups/cmp-attempt/it-worked"
    assert (snapshot / "modprobe.d/cmp-pcie-gen2.conf").read_text(encoding="utf-8") == GOOD_CONF
    # Nothing armed means a boot has no opinion about the installed state at all.
    assert box.run("boot-check").returncode == 0
    assert box.conf.read_text(encoding="utf-8") == GOOD_CONF


def test_the_unit_that_runs_it_is_armed_before_the_modules_and_inert_otherwise():
    """A unit file without [Install] is static, and a static unit never runs at boot."""
    unit = UNIT.read_text(encoding="utf-8")
    assert "[Install]" in unit and "WantedBy=sysinit.target" in unit, \
        "static: it would have sat there while every boot hung"
    assert "ConditionPathExists=/etc/cmpunlocker/attempt" in unit, \
        "the guard must be absent from a box that is attempting nothing"
    assert "systemd-modules-load.service" in unit and "Before=" in unit, \
        "it has to run before the load that hangs, not report on it afterwards"
    assert "cmp-attempt boot-check" in unit
    assert 'MARK="${CMP_ATTEMPT_MARK:-${ROOT}/etc/cmpunlocker/attempt}"' in GUARD.read_text(encoding="utf-8"), \
        "the unit's ConditionPathExists and the script's marker have to be the same path"
