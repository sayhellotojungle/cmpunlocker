#!/usr/bin/env python3
import io
import os
import re
import sys

try:
    import yaml
except ImportError:
    sys.exit("error: PyYAML is required to read constants.yaml "
             "(apt install python3-yaml)")

REQUIRED_PROFILE_KEYS = ("cfg1", "lmr", "fb_bytes", "label", "geometry_rewrite")


def hex_forms(text):
    m = re.fullmatch(r"0[xX]([0-9a-fA-F]+)", text.strip())
    if not m:
        return None
    digits = m.group(1).lower().lstrip("0") or "0"
    forms = {digits, digits.zfill(8), digits.zfill(4)}
    return {"0x" + f for f in forms}


def present(blob_lower, value):
    forms = hex_forms(value)
    if forms is None:
        return False
    return any(re.search(re.escape(f) + r"u?\b", blob_lower) for f in forms)


def present_pair(blob_lower, addr, value, window=200):
    """Whether the two hex words appear near each other, in either order.

    Checked separately, an address and a value that each appear somewhere in a patch
    pass even when no single write combines them: the address in one hunk's `#define`,
    the value in another hunk's comment.  A `registers:` row describes one write, so
    adjacency over one write is what is required.  Commas, a trailing U, a C cast and
    a line break are permitted between the two words.
    """
    addr_forms, val_forms = hex_forms(addr), hex_forms(value)
    if not addr_forms or not val_forms:
        return False
    positions = []
    for forms in (addr_forms, val_forms):
        hits = []
        for f in forms:
            start = 0
            while True:
                m = re.search(re.escape(f) + r"u?\b", blob_lower[start:])
                if not m:
                    break
                hits.append(start + m.start())
                start += m.end()
        positions.append(hits)
    return any(abs(a - b) <= window
               for a in positions[0] for b in positions[1])


def read_patch_order(build_sh, array_name="PATCH_ORDER", pattern=None):
    """A bash array literal, written one item per line or on a single line."""
    text = io.open(build_sh, encoding="utf-8").read()
    name = re.escape(array_name)
    m = re.search(r"^" + name + r"=\(\n(.*?)\n\)", text, re.S | re.M)
    if m is None:
        m = re.search(r"^" + name + r"=\(([^)\n]*)\)", text, re.M)
        if m is None:
            sys.exit("error: %s not found in %s" % (array_name, build_sh))
        return [item for item in m.group(1).split() if item]
    items = [l.strip() for l in m.group(1).splitlines() if l.strip()]
    if pattern:
        problems = [l for l in items if not re.fullmatch(pattern, l)]
        if problems:
            sys.exit("error: %s has entries that are not %s: %s"
                     % (array_name, pattern, ", ".join(problems)))
    return items


def main():
    if len(sys.argv) != 5:
        sys.exit("usage: read-constants.py <constants.yaml> <patch-dir> "
                 "<build.sh> <profile>")
    cpath, patch_dir, build_sh, profile = sys.argv[1:5]
    root = os.path.join(os.path.dirname(os.path.abspath(build_sh)), "..")

    with io.open(cpath, encoding="utf-8") as f:
        c = yaml.safe_load(f)

    profiles = c.get("profiles") or {}
    if profile not in profiles:
        sys.exit("error: unknown profile %r; constants.yaml defines %s"
                 % (profile, ", ".join(sorted(profiles))))
    p = profiles[profile]
    missing = [k for k in REQUIRED_PROFILE_KEYS if k not in p]
    if missing:
        sys.exit("error: profile %r is missing: %s"
                 % (profile, ", ".join(missing)))

    unlocks = c.get("unlocks") or {}
    if not unlocks:
        sys.exit("error: constants.yaml declares no unlocks")

    problems = []

    # The PCI id table in this file and the detection in the host scripts must agree.
    # An id declared here that no script matches names a card that installs as
    # unsupported, and a profile that no id reaches can never be selected.  `mixed` is
    # the label for a box holding more than one of these cards, so it is derived rather
    # than detected and has no id.
    ids = (c.get("gpu") or {}).get("device_ids") or {}
    host_text = {}
    for rel in ("common/lib.sh", "install.sh"):
        fpath = os.path.join(root, rel)
        if not os.path.isfile(fpath):
            problems.append("gpu.device_ids: %s is missing" % rel)
            host_text[rel] = ""
            continue
        with io.open(fpath, encoding="utf-8", errors="replace") as f:
            host_text[rel] = f.read().lower()
    for prof, dev in sorted(ids.items()):
        if prof not in profiles:
            problems.append("gpu.device_ids names %r, which has no profile" % prof)
        digits = str(dev).lower()
        if digits.startswith("0x"):
            digits = digits[2:]
        if not re.fullmatch(r"[0-9a-f]{4}", digits):
            problems.append("gpu.device_ids %s: %r is not a device id" % (prof, dev))
        for rel in sorted(host_text):
            if digits and digits not in host_text[rel]:
                problems.append("gpu.device_ids %s = %s does not appear in %s,"
                                " so no card selects that profile"
                                % (prof, dev, rel))
    for prof in sorted(profiles):
        if prof not in ids and prof != "mixed":
            problems.append("profile %r is not reachable from gpu.device_ids" % prof)

    order = read_patch_order(build_sh)
    declared = {u["patch"] for u in unlocks.values() if u.get("patch")}

    # P2P is two feature sets behind one option, and both lists are checked on
    # every build, not just the one this build selected: a tree that lost a patch
    # nobody happens to be building today is still a tree that cannot build it
    # tomorrow, and the point of this file is to say so before someone tries.
    p2p = (c.get("optional_features") or {}).get("p2p") or {}
    for mode, array in (("bar1", "P2P_BAR1_PATCH_ORDER"),
                        ("mailbox", "P2P_MAILBOX_PATCH_ORDER")):
        listed = (p2p.get(mode) or {}).get("patches", [])
        built = read_patch_order(build_sh, array)
        if built != listed:
            problems.append("optional_features.p2p.%s.patches does not match %s"
                            % (mode, array))
        for pname in sorted(set(built) | set(listed)):
            if not os.path.isfile(os.path.join(patch_dir, pname)):
                problems.append("optional P2P patch missing: %s" % pname)
    if not any((p2p.get(m) or {}).get("patches") for m in ("bar1", "mailbox")):
        problems.append("optional_features.p2p declares no patches for either path")

    for name in sorted(set(order) - declared):
        problems.append("patch %s is built but not declared in constants.yaml"
                        % name)
    for name in sorted(declared - set(order)):
        problems.append("constants.yaml declares %s but it is not in "
                        "PATCH_ORDER" % name)

    def source_blob(where, owner):
        """The text of a file named by a `patch:` or `source:` key, cached."""
        if where is None:
            return None
        pname, kind = where
        # "source" names the file the feature actually lives in (dynfb's policy
        # header) instead of a patch that carries it; either way the registers it
        # claims have to appear in that file.
        ppath = (os.path.join(patch_dir, pname) if kind == "patch"
                 else os.path.join(os.path.dirname(patch_dir), pname))
        if not os.path.isfile(ppath):
            problems.append("%s: missing %s" % (owner, ppath))
            return None
        if ppath not in cache:
            cache[ppath] = io.open(ppath, encoding="utf-8",
                                   errors="replace").read().lower()
        return cache[ppath]

    cache = {}
    for uname in sorted(unlocks):
        u = unlocks[uname] or {}
        pname = u.get("patch") or u.get("source")
        if not pname:
            problems.append("unlock %s has no patch or source" % uname)
            continue
        blob = source_blob((pname, "patch" if u.get("patch") else "source"),
                           "unlock %s" % uname)
        if blob is None:
            continue
        for rname, r in sorted((u.get("registers") or {}).items()):
            # A register row may name its own file, because one feature's writes are
            # not always in one file: the mailbox trap's mask is opened by the PLM
            # patch and armed by the trap patch, so the row naming the mask value is
            # looked for in the first of the two.
            rwhere = None
            if r.get("patch") or r.get("source"):
                rname_src = r.get("patch") or r.get("source")
                rwhere = (rname_src, "patch" if r.get("patch") else "source")
                rfile = rname_src
            else:
                rwhere, rfile = (pname, "patch" if u.get("patch") else "source"), pname
            rblob = source_blob(rwhere, "unlock %s: %s" % (uname, rname))
            if rblob is None:
                continue
            addr = r.get("addr")
            if not addr or not present(rblob, addr):
                problems.append("unlock %s: %s addr %s not found in %s"
                                % (uname, rname, addr, rfile))
                continue
            val = r.get("value")
            if not val:
                continue
            # `separate: true` says the row describes a write this patch makes from
            # two places (a #define here, the value there); without it the pair has
            # to read as one write, or the row documents a write that is not there.
            if r.get("separate"):
                if not present(rblob, val):
                    problems.append("unlock %s: %s value %s not found in %s"
                                    % (uname, rname, val, rfile))
            elif not present_pair(rblob, addr, val):
                problems.append("unlock %s: %s: no %s/%s pair in %s; each word"
                                " appears separately, which does not establish the"
                                " write.  Set separate: true if the address and the"
                                " value are defined separately and paired by macro"
                                " name." % (uname, rname, addr, val, rfile))

    pt = c.get("passthrough") or {}
    if pt:
        regs = pt.get("gsp_boot_state") or {}
        if not regs:
            problems.append("passthrough block has no gsp_boot_state")
        for rname in sorted(regs):
            r = regs[rname] or {}
            for key in ("addr", "value"):
                if hex_forms(str(r.get(key, ""))) is None:
                    problems.append("passthrough %s: %s is not hex"
                                    % (rname, key))
        helper = os.path.join(root, "tools", "gsp-restore.py")
        if not os.path.isfile(helper):
            problems.append("passthrough declared but tools/gsp-restore.py "
                            "missing")

        mod = pt.get("module")
        if not mod:
            problems.append("passthrough block has no module")
        else:
            src = os.path.join(root, "driver", "passthrough", mod + ".c")
            if not os.path.isfile(src):
                problems.append("passthrough module %s: %s missing"
                                % (mod, src))
            for rel in ("tools/passthrough.sh", "tools/passthrough-arm.sh"):
                fp = os.path.join(root, rel)
                if not os.path.isfile(fp):
                    problems.append("passthrough: %s missing" % rel)
                elif mod not in io.open(fp, encoding="utf-8").read():
                    problems.append("passthrough module %s not referenced in %s"
                                    % (mod, rel))

    if problems:
        sys.exit("error: common/constants.yaml does not match the patches:\n  "
                 + "\n  ".join(problems))

    out = [
        ("CFG1", p["cfg1"]),
        ("LMR", p["lmr"]),
        ("FB_BYTES", p["fb_bytes"]),
        ("UNLOCK_LABEL", p["label"]),
        ("SKIP_GEOMETRY_REWRITE", "0" if p["geometry_rewrite"] else "1"),
        ("PROFILE_STOCK_MIB", str(p.get("stock_mib", ""))),
        ("PROFILE_UNLOCKED_MIB", str(p.get("unlocked_mib", ""))),
        ("CONSTANTS_UNLOCK_COUNT", str(len(unlocks))),
    ]
    for k, v in out:
        print("%s=%s" % (k, "'" + str(v).replace("'", "'\\''") + "'"))


if __name__ == "__main__":
    main()
