import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

import pytest

import repo

URL = "https://github.com/NVIDIA/open-gpu-kernel-modules/archive/refs/tags/%s.tar.gz"
CACHE = pathlib.Path(os.environ.get("CMPUNLOCKER_BUILD_DIR", repo.ROOT / "driver" / ".build"))
PATCHES = repo.ROOT / "driver" / "patches"
ORDER = repo.patch_order()
VERSIONS = repo.versions()
assert VERSIONS, "driver/VERSION lists no versions"


def tarball(version):
    path = CACHE / ("open-gpu-kernel-modules-%s.tar.gz" % version)
    if not path.is_file():
        CACHE.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".partial")
        with urllib.request.urlopen(URL % version, timeout=60) as resp, open(partial, "wb") as out:
            shutil.copyfileobj(resp, out)
        partial.replace(path)
    return path


def test_patch_order_covers_patch_dir():
    assert sorted(ORDER) == sorted(p.name for p in PATCHES.glob("*.patch"))


# driver/build.sh applies these without fuzz, and so does this test: a hunk that
# only lands because patch ignored part of its context is a hunk that lands in the
# wrong function the next time the driver moves.  Everything in a subdirectory is
# optional and therefore held to that rule.
DYNFB = repo.ROOT / "driver" / "dynfb" / "apply.py"
P2P_ORDER = repo.p2p_patch_order()
BAR1_ORDER = repo.p2p_patch_order("bar1")
MAILBOX_ORDER = repo.p2p_patch_order("mailbox")

# The hooks that are allowed to anchor on a line the driver itself wrote, because
# the behaviour being changed is that line's.  Every other hook anchors on text that
# this project's patches insert, which no release can move.  This is the same split the README
# documents, and test_anchor_provenance_is_what_the_readme_claims is what keeps it
# from drifting: a hook moving from one column to the other changes how much a new
# driver release costs, which is a claim worth checking instead of asserting.
#
# The three P2P hooks are here for the same reason the P2P set has no version list:
# they are the sites a context diff used to carry, and a context diff failed there
# precisely because it depended on driver lines that were not the point.
DRIVER_NATIVE_ANCHORS = {"early-geom", "retry", "registry", "bar1",
                         "p2p-caps", "p2p-caps-mailbox",
                         "p2p-resizable-bar", "p2p-bar1dma"}


def test_the_two_p2p_paths_share_no_patch():
    """Neither build may ask for both sets, because RM will not run both.

    gate 4 of kbusIsPcieBar1P2PMappingSupported_GH100 refuses the BAR1 route over
    a peer number the mailbox route already claimed, so a shared patch would make
    --p2p mean "whichever of the two the peer pair reached first".  The split is
    what makes the option answerable.
    """
    assert BAR1_ORDER and MAILBOX_ORDER, "a path lost its patches"
    assert not set(BAR1_ORDER) & set(MAILBOX_ORDER), (BAR1_ORDER, MAILBOX_ORDER)
    assert sorted(P2P_ORDER) == sorted(set(BAR1_ORDER) | set(MAILBOX_ORDER))


def test_the_mailbox_padding_is_2_mib_on_all_three_ids_in_both_files():
    """Both files of the mailbox padding patch are checked together.

    kern_bus_gm107.c selects the offset at which the statically mapped framebuffer
    begins, and kern_bus_tu102.c charges the same padding to the BAR1 size it requires
    before enabling the mapping automatically. Either site alone can deny the window:
    the refusal then comes from the other file. The guard is therefore asserted as a
    pair, and the stock 512 MiB expression is asserted absent from both.
    """
    text = (PATCHES / "p2p" / "0022-mailbox-bar1-align-2m.patch").read_text(encoding="utf-8")
    text = text.replace("\r\n", "\n")
    added = "\n".join(line[1:] for line in text.splitlines() if line.startswith("+"))
    removed = "\n".join(line[1:] for line in text.splitlines() if line.startswith("-"))
    ids = "(cmpDevId == 0x20C2U) || (cmpDevId == 0x2082U) ||\n"
    assert added.count(ids) == 2, "the three-id guard has to be in both files"
    assert added.count("(cmpDevId == 0x20B5U)") == 2, "the A100 face is one of the three"
    assert added.count("? RM_PAGE_SIZE_2M") == 2, added
    # Stock: the gm107 offset once, the tu102 padding twice (the term and its modulus).
    assert removed.count("RM_PAGE_SIZE_512M") == 3, removed
    assert "writeMailboxTotalSize, RM_PAGE_SIZE_512M)" not in added, added


def test_the_geometry_words_are_written_only_for_a_cmp_sku():
    """The third id reaches the block that lifts the SKU locks and must not be written a layout.

    docs/A100.md and common/constants.yaml state that a card presenting itself as an A100
    keeps the ten partitions of eight GiB its own firmware declared. That statement holds
    only because of the guard below: the block sits inside the widened gate, because the
    two speed selectors in it are the FP64 lift. Writing the 10 GB pair over the card's own
    words is read back as a 40 GiB card in every report this driver makes, including the
    WPR already handed to the booter.
    """
    text = (PATCHES / "sec2-postbl-plm-ss-cfg.patch").read_text(encoding="utf-8").replace("\r\n", "\n")
    added = "\n".join(line[1:] for line in text.splitlines() if line.startswith("+"))
    guarded = """\
            if (_kgspSec2PostblTimingIsCmpSku(pGpu))
            {
                GPU_REG_WR32(pGpu, 0x009a0204U, cfg1Value);
                GPU_REG_WR32(pGpu, 0x00100ce0U, lmrValue);
            }"""
    assert guarded in added, "CFG1/LMR are written without the CMP-SKU predicate"
    # The two selectors are the other half of that block and are required under either
    # firmware, so they must stay outside the guard that contains the layout words.
    assert added.index("GPU_REG_WR32(pGpu, 0x0082381cU, 0x88888888U);") < added.index(guarded)
    assert added.index("GPU_REG_WR32(pGpu, 0x00823820U, 0x00000008U);") < added.index(guarded)


def test_the_a100_ecc_writes_are_booter_only_and_in_the_reference_order():
    """A card that enumerates as an A100 has to survive this block: its WPR belongs to its own firmware.

    The first build that launched the ECC rows on the A100 face never came back up, and the writes that
    killed it were the host ones: opening the WPR, VPR and MMU-lock permissions and then writing 0xffffffff
    over the apertures leaves the GSP boot nothing to be validated against, on a box that cannot be power
    cycled. So the A100 branch asks for the batched Booter writes and touches no WPR register from the host.
    """
    added = "\n".join(line[1:] for line in
                      (PATCHES / "ecc-enable.patch").read_text(encoding="utf-8")
                      .replace("\r\n", "\n").splitlines() if line.startswith("+"))
    start = added.index("if (bA100 && bA100Ecc)")
    end = added.index("else if (bCmp)", start)
    branch = added[start:end]
    assert "GPU_REG_WR32" not in branch, "the A100 face is being written a WPR register from the host"
    assert "kgspSec2PostblTimingRefillPayloadBatch" in branch
    assert "bSec2PostblA100GaveUp = NV_TRUE" in branch
    table = added[added.index("eccA100[] = {"):added.index("};", added.index("eccA100[] = {"))]
    rows = [int(a, 16) for a in re.findall(r"\{\s*(0x[0-9a-f]{8})U,", table)]
    assert rows == [0x82380c, 0x823810, 0x82382c, 0x9a0470, 0x9a1004, 0x9a033c,
                    0x9a0084, 0x17e318, 0x17e21c, 0x823808, 0x100b10], rows
    # The CMP still gets the block it has always gotten, host writes at both ends included.
    tail = added[end:]
    for addr in ("0x001fa81cU", "0x001fa824U", "0x001fa804U", "0x001fa82cU", "0x001fa80cU"):
        assert addr in tail, "%s is no longer written on the CMP path" % addr
    # The two ECC permissions the recipe asks for are gated on the ECC switch, so that
    # the state that was verified without them is one modprobe line away. The mask the
    # recipe does not ask for is a row of its own on top of that, reachable only by
    # naming its group.
    plm = "\n".join(line[1:] for line in
                    (PATCHES / "sec2-postbl-plm-ss-cfg.patch").read_text(encoding="utf-8")
                    .replace("\r\n", "\n").splitlines() if line.startswith("+"))
    assert re.search(r"\{\s*0x00823800U,\s*0xffffffffU,\s*\"[A-Z_]+\",\s*3,\s*0\s*\}", plm), \
        "0x00823800 is not gated on the A100 ECC switch"
    assert re.search(r"\{\s*0x009a0170U,\s*0xffffffffU,\s*\"[A-Z_]+\",\s*4,\s*"
                     r"SEC2_POSTBL_TIMING_ECC_EXTRA\s*\}", plm), \
        "0x009a0170 is opened by a recipe that never asks for it"
    # The three apertures the host half of the block writes through are what killed the
    # last build: they were rows of the mask table, so they were opened before the block
    # had decided whether it would run at all, and a card whose WPR, VPR and MMU-lock
    # masks answer to the host stops being able to boot its own GSP. They belong to the
    # one launch that also pulls WPR1 down, which is the launch the recipe makes.
    table = plm[plm.index("plmTable[] = {"):]
    table = table[:table.index("};")]
    for addr in ("0x001fa7c0U", "0x001fa7c8U", "0x001fa7d0U"):
        assert addr not in table, "%s is a mask-table row again, with nobody to close it" % addr
    priv = plm[plm.index("_kgspSec2PostblTimingA100Privileged(OBJGPU"):]
    priv = priv[:priv.index("\nstatic ")]
    for addr in ("0x001fa7c0U", "0x001fa7c8U", "0x001fa7d0U", "0x001fa820U", "0x001fa81cU"):
        assert addr in priv, "the privileged launch no longer carries %s" % addr
    assert re.search(r"A100EccGroup\(pGpu, SEC2_POSTBL_TIMING_ECC_PERM \|\s*"
                     r"SEC2_POSTBL_TIMING_ECC_WPR1\)", plm), \
        "the apertures may be opened without the WPR that has to come down with them"
    assert "SEC2_POSTBL_TIMING_A100_BATCH" in priv, \
        "the privileged launch is no longer one launch of the whole table"
    # A launch on this channel is judged by what the registers say afterwards. The Booter
    # answers 0xffff for a transaction it carried out, and the build that read that as a
    # refusal walked away from a card whose apertures it had already opened, with the
    # mode writes never asked for: the answer is printed, the register decides.
    assert "SEC2_POSTBL_TIMING_PLM_HOST_WRITE) != 0U" in priv, \
        "the privileged launch is judged by the Booter's answer instead of by the aperture"
    assert "bLanded" in branch, "the mode-write loop trusts the Booter's answer again"
    assert "row(s) unreadable" in branch, "a batch is no longer read back before it is believed"
    # The half the first build was missing: the recipe recodes the framebuffer after the
    # mode writes and hands the geometry and the permissions back, and neither is a thing
    # to do twice - the trigger especially, which the scrubber cannot be asked to replay.
    for needle in ("bSec2PostblA100EccDone", "sec2PostblA100EccVisits",
                   "_kgspSec2PostblTimingA100EccSiliconOk",
                   "_kgspSec2PostblTimingA100Privileged",
                   "_kgspSec2PostblTimingScrubFb",
                   "_kgspSec2PostblTimingA100Handover"):
        assert needle in branch, "the A100 branch no longer %s" % needle
    # RM's own attempt counter says 1 on the first arrival and on the tenth, because it
    # is not what gets bumped when the boot is retried around the hook: a gate built on
    # it declined the block forever and said nothing had been refused.
    assert "bootAttempts" not in branch, "the gate is RM's attempt counter again"
    # Every way out of the block that is not its own handover still hands the borrowed
    # permissions back: the refused launches, a WPR2 the recipe does not survive, and a
    # framebuffer the scrubber declined to recode. Leaving them open is the failure a
    # reboot does not undo, and handing the geometry over on top of memory that was never
    # recoded is how the first build lost the card.
    assert branch.count("_kgspSec2PostblTimingA100CloseBorrowed(pGpu)") == 3, \
        "a path out of the block leaves the apertures open, or hands over uncoded memory"
    # ... and it hands back what it borrowed and no more: the masks the table opens for
    # every card are what the HBM idle clock and the verified state rest on, so an abort
    # that closed them would trade a dead card for a slow one.
    borrowed = plm[plm.index("_kgspSec2PostblTimingA100CloseBorrowed(OBJGPU"):]
    borrowed = borrowed[:borrowed.index("\nstatic ")]
    assert re.search(r"addr\[3\] = \{\s*0x001fa7c0U,\s*0x001fa7c8U,\s*0x001fa7d0U\s*\}", borrowed), \
        "the abort does not close exactly the three borrowed apertures"
    for addr in ("0x009a0148U", "0x00088ff4U", "0x001fa7c4U", "0x008200d0U", "0x008200dcU"):
        assert addr not in borrowed, "the abort closes %s, which the table opens for every card" % addr
    # The apertures and WPR1 are the first thing the card is asked for, because every
    # launch after them is validated against the range they describe.
    assert branch.index("_kgspSec2PostblTimingA100Privileged") < \
        branch.index("kgspSec2PostblTimingRefillPayloadBatch"), \
        "the mode writes are asked for before the apertures that carry them"
    # The batch loop walks the table by the size of the batch it just ran: resetting the
    # stride at the end of the body adds zero to the index, and the card would be asked
    # the same five writes forever, each pass paying the falcon timeout for them.
    assert "eccI += batchCount" in branch, "the batch loop does not advance by the batch it ran"
    assert branch.count("batchCount = 0") == 1, "the batch loop resets its stride and never moves on"
    # The scrubber is eight registers, and the block above owns seven of them. The eighth is
    # the privilege mask the scrubber is reached through, and it is not written here: the
    # patch that asks for the scrub opens it as a row of the ECC table, which is also where
    # the write that needs it belongs.
    for offset in ("0x00100b14U", "0x00100b18U", "0x00100b1cU",
                   "0x00100b20U", "0x00100b24U", "0x00100b28U", "0x00100b2cU"):
        assert offset in plm, "the scrubber is not at %s" % offset
    assert re.search(r"\{\s*0x00100b10U,\s*0xffffffffU,", added), \
        "nothing opens the privilege mask the scrubber is reached through"
    assert plm.count("GPU_REG_WR32(pGpu, SEC2_POSTBL_TIMING_NISO_TRIGGER, 1U)") == 1, \
        "the scrub trigger is replayed"
    handover = plm[plm.index("} handover[] = {"):]
    handover = handover[:handover.index("};")]
    assert "0xffffffffU" not in handover, \
        "the handover opens an aperture the recipe never closed, with garbage"


def test_the_ecc_answer_for_an_a100_face_is_earned_by_the_transaction():
    """nvidia-smi asks the driver, and on this chip the honest answer is not in a stub.

    QUERY_ECC_STATUS is a stub for GA100, so what this driver answers is the only statement
    a card has about its memory. Widening that answer to a card that enumerates as an A100
    has to be paid for by the transaction that turns the coding on: a build that never asked,
    a card the mask revision declined, and a card whose Booter refused the writes all have to
    keep answering that their memory is not protected, or the answer becomes a claim about a
    device id rather than about the card.
    """
    def added_from(name):
        return "\n".join(line[1:] for line in
                         (PATCHES / name).read_text(encoding="utf-8")
                         .replace("\r\n", "\n").splitlines() if line.startswith("+"))

    reporting = added_from("ecc-reporting.patch")
    enable = added_from("ecc-enable.patch")
    plm = added_from("sec2-postbl-plm-ss-cfg.patch")

    # The two CMP SKUs keep the standing answer they have always had: their own block has
    # always written the layout words from the host, with nothing to refuse them.
    assert "if ((devId == 0x20C2) || (devId == 0x2082))\n        return NV_TRUE;" in reporting
    # Everything else is answered from the record the transaction leaves behind, not from a
    # device id list that would go on claiming ECC after the block stopped running.
    assert "return kgspSec2PostblEccIsReported(pGpu);" in reporting
    assert "0x20B5" not in reporting, "the answer is back to being a claim about a device id"
    # The answer is a lookup rather than a read: the report would otherwise depend on FBPA
    # answering an ioctl-time read, which a card in another memory state is not obliged to
    # do, and an unreadable register is not the same card as a card that is not coded.
    assert "GPU_REG_RD32" not in reporting

    # The record is made once, on the one path that finished: after the geometry has been
    # handed back, and judged by the word the recipe ends on, where bit0 is MASTER_EN and
    # bit6 SIDEBAND_EN.
    assert enable.count("kgspSec2PostblEccReportedSet(pGpu);") == 1
    hand = enable.index("_kgspSec2PostblTimingA100Handover(pGpu, groups);")
    mark = enable.index("kgspSec2PostblEccReportedSet(pGpu);")
    between = enable[hand:mark + len("kgspSec2PostblEccReportedSet(pGpu);")]
    assert re.search(r"eccControl = GPU_REG_RD32\(pGpu, 0x009a0470U\);\s*\n"
                     r"\s*if \(\(_kgspSec2PostblTimingRegAbsent\(eccControl\) == NV_FALSE\) &&\s*\n"
                     r"\s*\(\(eccControl & 0x41U\) == 0x41U\)\)\s*\n"
                     r"\s*kgspSec2PostblEccReportedSet", between), \
        "the card is answered as ECC-enabled without reading the word the transaction ends on"
    # And refusing what proves nothing: an all-ones answer is the PRI not allowing the read,
    # which is a different card from one whose memory is not coded, and this file refuses on
    # that everywhere else it judges a card by a read.
    assert "_kgspSec2PostblTimingRegAbsent(eccControl)" in between, \
        "an unreadable register is enough to claim ECC for a card"
    assert "_kgspSec2PostblTimingA100CloseBorrowed" not in between, \
        "a path that gave the apertures back records the card as ECC-enabled"

    # The scrubber's mask is opened by a row of the ECC table, which is where the write that
    # needs it is; a constant for it in the scrub block would be a second spelling of that
    # address that nothing reads.
    assert "SEC2_POSTBL_TIMING_NISO_PLM" not in plm

    # The record itself: bounded, appended once per card, and read only up to what was
    # appended, so a box that runs the block on more cards than it holds answers the extra
    # ones as not protected instead of running off the end.
    assert re.search(r"void\s+kgspSec2PostblEccReportedSet\(const void \*pGpuKey\);", plm)
    assert re.search(r"NvBool\s+kgspSec2PostblEccIsReported\(const void \*pGpuKey\);", plm)
    assert "_kgspSec2PostblEccReported[_kgspSec2PostblEccReportedCount++] = pGpuKey;" in plm
    assert "if (_kgspSec2PostblEccReportedCount < SEC2_POSTBL_TIMING_ECC_REPORTED_MAX)" in plm
    assert plm.count("_kgspSec2PostblEccReportedCount++") == 1


def stock_file(version, rel):
    """One file from the release as upstream shipped it, without a second extract."""
    with tarfile.open(tarball(version)) as archive:
        with archive.extractfile("open-gpu-kernel-modules-%s/%s" % (version, rel)) as member:
            return member.read().decode("utf-8", "replace")


def test_anchor_provenance_is_what_the_readme_claims():
    version = VERSIONS[0]
    dynfb = repo.dynfb()
    for name, key, before, after, _ in dynfb.HOOKS:
        anchor = before + after
        found = anchor in stock_file(version, dynfb.FILES[key])
        ours = name not in DRIVER_NATIVE_ANCHORS
        assert found != ours, (
            "%s: anchor %s in the %s release as shipped, so it %s; expected %s. "
            "Update DRIVER_NATIVE_ANCHORS and the README table together." % (
                name, "found" if found else "absent", version,
                "is the driver's own line and is release-sensitive" if found
                else "is patch text added by this project and cannot move",
                "ours" if ours else "the driver's own"))


def test_replace_mode_payloads_are_unique_before_placement():
    """apply.py reports "already placed" by looking for the payload text.

    That is only a real answer while the payload cannot be confused with something the
    driver already ships.  This concerns the two hooks that replace the line they change:
    nvoc's table points a second chip at the same GH100 implementation, so the
    replacement carries a trailing comment added by this project, and without it a
    missing payload would be reported as placed.  Measured against the release as
    shipped, because what is under test is the file before it is modified.
    """
    version = VERSIONS[0]
    dynfb = repo.dynfb()
    payloads = {name: payload for name, _, _, _, payload in dynfb.HOOKS}
    assert dynfb.REPLACES <= set(payloads), "REPLACES names a hook that does not exist"
    for name, key, before, after, _ in dynfb.HOOKS:
        if name not in dynfb.REPLACES:
            continue
        rel = dynfb.FILES[key]
        stock = stock_file(version, rel)
        assert stock.count(before + after) == 1, \
            "%s: anchor found %d times in %s as shipped" % (
                name, stock.count(before + after), rel)
        assert (DYNFB.parent / payloads[name]).read_text(encoding="utf-8") not in stock, \
            "%s: payload is already in %s, so a missed hook would read as placed" % (
                name, rel)


def apply_patch(src, name):
    cmd = ["patch", "--batch", "--forward", "-p1"]
    if "/" in name:
        cmd.append("--fuzz=0")
    cmd += ["-i", str(PATCHES / name)]
    r = subprocess.run(cmd, cwd=src, stdin=subprocess.DEVNULL,
                       capture_output=True, text=True)
    return r


# One hunk of pcie-gen2.patch has always landed on a line of context it did not need.
# Everything else has to land on all of its own, because a hunk that lands with fuzz
# matched less than it claims and can sit down in the wrong block for the wrong reason:
# patch reads an empty line in a hunk's leading context as the end of the hunk, so a
# payload can be accepted, and the file can still be wrong.
FUZZ_OK = {"pcie-gen2.patch"}


def extract(version, tmp, patches):
    """The release as NVIDIA shipped it, with these patches applied."""
    subprocess.run(["tar", "-xzf", str(tarball(version)), "-C", tmp], check=True)
    src = pathlib.Path(tmp, "open-gpu-kernel-modules-" + version)
    assert src.is_dir(), os.listdir(tmp)
    for name in patches:
        r = apply_patch(src, name)
        assert r.returncode == 0, "%s on %s:\n%s%s" % (name, version, r.stdout, r.stderr)
        assert "with fuzz" not in r.stdout or name in FUZZ_OK, \
            "%s on %s needed fuzz, so it checked fewer lines than it declares:\n%s" \
            % (name, version, r.stdout)
    return src


def run_dynfb(src, mode, version):
    """apply.py in the position build.sh puts it in; a missed anchor is an error."""
    r = subprocess.run([sys.executable, str(DYNFB), "--p2p=" + mode, str(src)],
                       capture_output=True, text=True)
    assert r.returncode == 0, \
        "dynfb --p2p=%s on %s:\n%s%s" % (mode, version, r.stdout, r.stderr)
    assert "FAIL" not in r.stdout, r.stdout
    return r


@pytest.mark.parametrize("version", VERSIONS)
def test_patches_apply(version):
    repo.require("patch", "tar")
    with tempfile.TemporaryDirectory() as tmp:
        # The optional set is applied on every supported release, with no version
        # list to hide behind: the three sites that used to reject on 615.x are
        # anchors now, so the only reason one of these can miss is that the driver
        # has changed the intended line.
        src = extract(version, tmp, ORDER + P2P_ORDER)

        # ...and the anchor-placed policy hooks, which is how build.sh continues.
        # Both patch sets went into this tree, which is what proves they are
        # orthogonal; the hooks only ever come from the path this build selected, so
        # the mailbox payloads are checked in the mailbox build below and asserted
        # absent here.
        r = run_dynfb(src, "bar1", version)
        dynfb = repo.dynfb()
        assert (src / dynfb.HEADER_DST).is_file(), "policy header not copied"
        payloads = {name: payload for name, _, _, _, payload in dynfb.HOOKS}
        for name, key, _, _, payload_name in dynfb.HOOKS:
            if "mailbox" in (dynfb.OPTIONAL.get(name) or ()):
                continue
            rel = dynfb.FILES[key]
            landed = (src / rel).read_text(encoding="utf-8")
            assert (DYNFB.parent / payload_name).read_text(encoding="utf-8").strip() in landed, \
                "%s missing from %s on %s" % (payload_name, rel, version)
        assert (DYNFB.parent / payloads["p2p-caps-mailbox"]).read_text(encoding="utf-8").strip() \
            not in (src / dynfb.FILES["gpu"]).read_text(encoding="utf-8"), \
            "the mailbox caps override landed in a BAR1 build"

        # And reached it in the right order.  The policy header reads the registry
        # strings and the WPR meta accessor defined by sec2-postbl-plm-ss-cfg.patch, so
        # include has to sit below both; and it is the thing every hook calls, so
        # it has to sit above them all.  An include placed too early compiles
        # everything except the one file that includes it, which is a confusing
        # way to discover the anchor moved.
        gsp = (src / dynfb.FILES["gsp"]).read_text(encoding="utf-8")
        include_at = gsp.index('#include "kernel/gpu/gsp/cmp_dynamic.h"')
        for needed in ('#include "nvrm_registry.h"',
                       "#define SEC2_POSTBL_TIMING_WPR_META"):
            assert gsp.index(needed) < include_at, "%s is used above the include" % needed
        called = set()
        for _, key, _, _, payload_name in dynfb.HOOKS:
            if dynfb.FILES[key] != dynfb.FILES["gsp"]:
                continue
            m = re.match(r"(_kgspCmpDyn\w+)\s*\(",
                         (DYNFB.parent / payload_name).read_text(encoding="utf-8").lstrip())
            if m:
                called.add(m.group(1))
        assert called, "no hook calls the policy, so what was this all for"
        for name in sorted(called):
            assert include_at < gsp.index(name + "("), \
                "%s is called above the include" % name


@pytest.mark.parametrize("version", VERSIONS)
def test_mailbox_p2p_applies_on_every_release(version):
    """The second P2P path is held to the same rule as the first.

    --p2p=mailbox builds a different driver, not a reconfigured one: neither BAR1
    patch is in it, two patches of its own are, and gpu.c gets a different caps
    override, one that will not claim support on a card whose PRI trap is fused
    shut.  None of that gets a version list either, and the one place the two paths
    meet is the anchor they share in gpu.c, which apply.py refuses to double-fill.
    """
    repo.require("patch", "tar")
    gm200 = "src/nvidia/src/kernel/gpu/bus/arch/maxwell/kern_bus_gm200.c"
    with tempfile.TemporaryDirectory() as tmp:
        src = extract(version, tmp, ORDER + MAILBOX_ORDER)
        run_dynfb(src, "mailbox", version)
        dynfb = repo.dynfb()
        payloads = {name: (DYNFB.parent / payload).read_text(encoding="utf-8")
                    for name, _, _, _, payload in dynfb.HOOKS}

        gpu_c = (src / dynfb.FILES["gpu"]).read_text(encoding="utf-8")
        assert payloads["p2p-caps-mailbox"].strip() in gpu_c, "no mailbox caps override"
        assert payloads["p2p-caps"].strip() not in gpu_c, \
            "the unconditional BAR1 caps override landed in a mailbox build"
        # The BAR1 route reaches the peer through this HAL; a mailbox build that
        # repointed it would be running both protocols out of one driver.
        assert "kbusGetBar1P2PDmaInfo_GH100; // cmpunlocker" not in \
            (src / dynfb.FILES["nvoc"]).read_text(encoding="utf-8")
        assert "skipping mailbox peer pre-registration" not in \
            (src / "src/nvidia/src/kernel/gpu/bus/arch/maxwell/kern_bus_gm107.c").read_text(encoding="utf-8"), \
            "0013 cleared the peer mask a mailbox build needs populated"

        trap = (src / gm200).read_text(encoding="utf-8")
        assert "_cmpP2PTrapArm_GM200(pGpu0, &localTrap" in trap
        assert "_cmpP2PTrapArm_GM200(pGpu1, &remoteTrap" in trap
        # Three restores, and which three matters: one after each of the two RM calls
        # that may block, and one on the arm path's own readback failure.  Two would
        # mean a peer setup that returned early left the trap armed; zero would mean
        # the patch trusts the mailbox block to stay privileged.
        assert trap.count("_cmpP2PTrapRestore_GM200(pGpu") == 3, \
            [line for line in trap.splitlines()
             if "_cmpP2PTrapRestore_GM200(pGpu" in line]

        gsp = (src / dynfb.FILES["gsp"]).read_text(encoding="utf-8")
        assert '{ 0x0012277cU, 0xffffffffU, "TRAP31_PLM", 0, 0 }' in gsp
        # The FP64 selectors are Booter writes on the A100 face and nothing else: the
        # CMP has always had them written from the host, and a row the CMP ran would
        # be a second way to set a register that card is measured by.
        assert re.search(r'\{\s*0x0082381cU,\s*0x88888888U,\s*"SS0",\s*2(?:,\s*0)?\s*\}', gsp), \
            "the A100 face is not being asked for its speed selectors"
        # The loop walks the table rather than a counted constant, because the table is
        # the thing that grows: a row added to it then means a mask opened on the next
        # boot, with no second number elsewhere in the file to forget to change.
        assert "plmIdx < sizeof(plmTable) / sizeof(plmTable[0])" in gsp, \
            "the loop still counts rows by hand, so a new mask would sit closed"
        assert '"CMPEnableP2PMailbox"' in gsp, \
            "the extra mask is not gated, so a plain build would open it too"


def test_p2p_hooks_are_off_unless_their_path_is_the_one_built():
    """A P2P path that was not built has to be absent, not merely inert.

    The gated hooks are the only part of either path that reaches outside
    driver/patches/p2p/, so they are the whole of what "optional" has to mean: each
    one reports itself off, and every file none of the placed hooks touches comes
    out byte for byte as upstream shipped it.  That matters more than it looks: one
    of them turns resizable BAR on for every GPU the module drives, because a
    registry default cannot be gated by device ID, and a plain build must not
    acquire that.  It is checked for all three modes rather than two, because the
    two paths differ only in which of these hooks they place, and both of them
    anchor on the same two lines of gpu.c.
    """
    repo.require("patch", "tar")
    version = VERSIONS[0]
    dynfb = repo.dynfb()
    payloads = {name: (DYNFB.parent / payload).read_text(encoding="utf-8")
                for name, _, _, _, payload in dynfb.HOOKS}
    gated = {name: (dynfb.FILES[key], set(dynfb.OPTIONAL[name]))
             for name, key, _, _, _ in dynfb.HOOKS if name in dynfb.OPTIONAL}
    assert len({payloads[n] for n in gated}) == len(gated), \
        "two gated hooks share a payload, so its absence would prove nothing"

    for mode in ("off", "bar1", "mailbox"):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["tar", "-xzf", str(tarball(version)), "-C", tmp], check=True)
            src = pathlib.Path(tmp, "open-gpu-kernel-modules-" + version)
            for name in ORDER:                      # the base set, as a plain build does
                r = apply_patch(src, name)
                assert r.returncode == 0, "%s on %s:\n%s%s" % (
                    name, version, r.stdout, r.stderr)

            r = run_dynfb(src, mode, version)
            reported = sorted(line.split()[0] for line in r.stdout.splitlines()
                              if " off " in line)
            assert reported == sorted(n for n, (_, modes) in gated.items()
                                      if mode not in modes), r.stdout

            placed = {n for n, (_, modes) in gated.items() if mode in modes}
            for name, (rel, _) in gated.items():
                text = (src / rel).read_text(encoding="utf-8")
                assert (payloads[name].strip() in text) == (name in placed), \
                    "%s %s in a --p2p=%s build" % (
                        name, "landed" if name not in placed else "is missing", mode)
                if name not in placed and not any(gated[n][0] == rel for n in placed):
                    assert text == stock_file(version, rel), \
                        "%s is not the file upstream shipped in a --p2p=%s build" % (
                            rel, mode)
