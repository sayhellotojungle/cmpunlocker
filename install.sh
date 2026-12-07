#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mapfile -t SUPPORTED_VERSIONS < <(grep -E '^[0-9]+\.[0-9]+\.[0-9]+$' "${SCRIPT_DIR}/driver/VERSION")
SUPPORTED_VERSIONS_CSV="$(IFS=', '; echo "${SUPPORTED_VERSIONS[*]}")"
LOG_DIR="${SCRIPT_DIR}/logs"
mkdir -p "${LOG_DIR}"
LOG_FILE="${LOG_DIR}/install_$(date +%Y%m%d_%H%M%S).log"

PROFILE_OVERRIDE=""
P2P_MODE=off
CONFIGURE_IOMMU=1
CONFIGURE_PASSTHROUGH=1
DEPRECATED_GEN2_FLAG=0
# The wide layout and the fused link speed are on by default, because neither one is
# a claim about the card: both are read off the card at boot, so an untouched card is
# never asked for a layout or a speed it does not have, and one install with no flags
# serves a box of mixed cards.  P2P is the one feature still behind a flag, because it
# is the one that needs host setup and a real transfer test to mean anything.
# The variable names are the ones this has always used; only their default moved.
ENABLE_80G="${CMPUNLOCKER_EXPERIMENTAL_80G:-1}"
ENABLE_GEN4="${CMPUNLOCKER_EXPERIMENTAL_GEN4:-1}"
# Idle HBM power is the third of these, and it is on for the same reason: a card
# with one performance level never lowers its memory clock by itself, so the only
# thing this can do to a card that is not moving the framebuffer is stop paying for
# the rate it was already paying.  What makes it different from the other two is
# that it is a module that keeps running, which is why it has a step of its own
# below and a mask request in the driver build.
ENABLE_HBM_PM="${CMPUNLOCKER_HBM_PM:-1}"
for arg in "$@"; do
    case "${arg}" in
        --profile=8gb|--profile=8GB) PROFILE_OVERRIDE="8gb" ;;
        --profile=10gb|--profile=10GB) PROFILE_OVERRIDE="10gb" ;;
        --profile=a100|--profile=A100) PROFILE_OVERRIDE="a100" ;;
        # A bare --p2p names the feature and leaves the route to the default, and the
        # default is the mailbox: BAR1 P2P needs a BAR1 as large as the framebuffer,
        # which a card on the wide layout cannot be given (docs/P2P.md).  The BAR1
        # route is the one that needs Above-4G MMIO from the host, so it is asked for
        # by name.
        --p2p) P2P_MODE="mailbox" ;;
        --no-80g) ENABLE_80G=0 ;;
        --no-gen4) ENABLE_GEN4=0 ;;
        --no-hbm-pm) ENABLE_HBM_PM=0 ;;
        --p2p=*)
            P2P_MODE="${arg#*=}"
            case "${P2P_MODE}" in
                off|bar1|mailbox) ;;
                *)
                    echo "Unknown --p2p value: ${arg#*=} (use off, bar1 or mailbox)" >&2
                    exit 1
                    ;;
            esac
            ;;
        --no-iommu) CONFIGURE_IOMMU=0 ;;
        --no-gen2-service) DEPRECATED_GEN2_FLAG=1 ;;
        --no-passthrough) CONFIGURE_PASSTHROUGH=0 ;;
        -h|--help)
            cat <<'EOF'
Usage: sudo ./install.sh [--profile=8gb|10gb|a100] [--no-80g] [--no-gen4] [--no-hbm-pm]
                         [--no-iommu] [--no-passthrough] [--p2p=bar1|mailbox|off]

Everything the unlock does to a card is on by default and decided per card from the
card's own fuses, so a plain install unlocks every card it finds and asks none of them
for a layout or a link speed it does not have. Only P2P stays behind a flag, because it
is the one feature that also needs host setup and a real transfer test to mean anything.

  --profile=8gb   Force 8GB metadata label (geometry is still chosen per PCI ID)
  --profile=10gb  Force 10GB metadata label (geometry is still chosen per PCI ID)
  --profile=a100  Force the A100 metadata label, for a CMP 170HX reflashed with an
                  A100 80GB PCIe VBIOS (10de:20b5). Such a card declares its own
                  80 GiB, so this profile writes no geometry: what it unlocks is the
                  SKU block — ECC, FP64 and full-rate SMs, P2P, idle HBM power — and
                  the link and BARs are left as its own firmware configured them. A
                  genuine A100 80GB PCIe reports the same id and is treated the same
                  way. See docs/A100.md.
  --no-80g        Keep hardware-unlocked cards on the 64 GiB layout. On by default:
                  a card whose framebuffer fuses were burned reports the hidden FBP
                  pair before the driver writes anything and is sized from its own
                  CFG1/LMR to the wide (80 GiB) layout. Untouched cards keep 64 GiB,
                  and a card that cannot boot the wide layout steps back one layout
                  instead of staying down.
  --no-gen4       Leave every card at Gen2. On by default: each card is asked for the
                  speed its own PCIe speed fuses allow, so a soft-unlocked card stays
                  at Gen2 and a burned card reaches Gen4 where the slot carries it.
  --no-hbm-pm     Leave every card's HBM at the clock it boots to. On by default: the
                  card's VBIOS carries one performance level, so nothing ever asks the
                  memory PLL to come down and an idle card pays full refresh rate
                  forever. This installs cmp_hbm_pm.ko, which moves the memory clock
                  down when the activity counters have been still and a second half --
                  cmp-hbm-lease.service, asking the driver once a second -- has said the
                  card holds nothing at all, and back up the moment either disagrees.
                  /sys/kernel/cmp_hbm_pm/status is the per-card answer, and
                  docs/HBM-PM.md is what it costs and how to measure it.
  --p2p          Same as --p2p=mailbox: no large BAR1 needed, and the only route a card
                  on the wide (80 GiB) layout can take.
  --p2p=bar1     GPU-to-GPU P2P through a static BAR1 that maps the whole
                  framebuffer, with the copy engine DMAing into the peer. Needs a
                  BAR1 at least as large as each card's framebuffer, and the card's
                  resizable-BAR capability table stops at 64 GiB, so a card on the
                  80 GiB layout cannot take this path. It is also the route GPUDirect
                  Storage's native p2pdma mode needs, which is why it stays available.
  --p2p=mailbox  GPU-to-GPU P2P through the NV_P2P write-mailbox aperture instead:
                  64 KiB per peer at the bottom of BAR1 and no framebuffer mapping,
                  which is what leaves it as the route for a card whose framebuffer
                  is bigger than any BAR1 it can be given. Needs the PRI decode
                  trap that the closed GSP-RM is denied for those registers to be
                  armable; where it is not, the driver leaves P2P unsupported rather
                  than reporting copies that move garbage. Measured on two 80 GiB
                  cards at Gen4 x16, 20-25 GB/s per direction.
                  See docs/P2P.md before choosing.
  --p2p=off      No P2P overrides (the default).
                  Whichever path: a capability report is not a transfer, so verify
                  real peer copies as docs/P2P.md describes.
  --no-iommu      Do not touch the kernel command line (leave IOMMU settings alone)
  --no-gen2-service
                  Accepted and ignored. There is no boot-time retrain service any
                  more: the driver retrains the link at init and an upgrade from an
                  install that had one gets that unit disarmed. The manual helper
                  stays installed at /usr/local/sbin/gen2-hammer.
  --no-passthrough
                  Do not set the cards up for VM passthrough. By default the
                  unlock is made to survive being handed to vfio-pci, so a VM
                  sees an unlocked card with only a stock NVIDIA driver in it

By default the installer appends intel_iommu=on / amd_iommu=on plus iommu=pt to
the kernel command line so the IOMMU runs in passthrough mode. This takes effect
on the next reboot.

Without --profile, each unlockable GPU is classified by PCI device ID:
  10de:20c2 → 8gb / 64GB unlock, 80GB on a card whose framebuffer fuses were burned
  10de:2082 → 10gb / 40GB unlock
  10de:20b5 → a100 / the card already declares 80GB; ECC, FP64, P2P and idle HBM
              power are unlocked, geometry, link speed and BAR sizes are not touched

Multi-GPU and mixed 8GB+10GB systems are supported in one install, as is an A100
labelled card alongside either CMP SKU.
EOF
            exit 0
            ;;
        *)
            echo "Unknown argument: ${arg}" >&2
            echo "Try: sudo ./install.sh --help" >&2
            exit 1
            ;;
    esac
done

# Checked here, before anything is downloaded or built: these used to be opt-in
# environment variables, and a typo in one of them used to mean "stay on the small
# layout" silently.  Now that they default to on, a bad value says so.
for flag in "${ENABLE_80G}" "${ENABLE_GEN4}" "${ENABLE_HBM_PM}"; do
    case "${flag}" in
        0|1) ;;
        *)
            echo "CMPUNLOCKER_EXPERIMENTAL_80G, CMPUNLOCKER_EXPERIMENTAL_GEN4 and CMPUNLOCKER_HBM_PM take 0 or 1" >&2
            echo "(got '${flag}'; --no-80g, --no-gen4 and --no-hbm-pm are the flags for the installer)" >&2
            exit 1
            ;;
    esac
done

exec > >(tee -a "${LOG_FILE}") 2>&1

source "${SCRIPT_DIR}/common/lib.sh"

banner
step_init 8

step "Verifying root privileges"
[[ "${EUID}" -eq 0 ]] || die "Run as root: sudo ./install.sh"
ok "Running as root"

step "Detecting CMP 170HX and A100-labelled GPU(s)"
mapfile -t PCI_LINES < <(lspci -nn 2>/dev/null | grep -iE '10de:20b0|10de:20b5|10de:20c2|10de:2082' || true)
[[ ${#PCI_LINES[@]} -gt 0 ]] || die "No supported GPU found (10de:20c2 / 10de:2082 / 10de:20b5)"

SMI_MEM_CACHE=""
if command -v nvidia-smi &>/dev/null; then
    SMI_MEM_CACHE="$(nvidia-smi --query-gpu=pci.bus_id,memory.total --format=csv,noheader,nounits 2>/dev/null || true)"
fi

GPU_BDFS=()
GPU_DEVIDS=()
GPU_PROFILES=()
GPU_EXPECTED=()
GPU_CURRENT=()
COUNT_8GB=0
COUNT_10GB=0
COUNT_A100=0
COUNT_UNSUPPORTED=0

for PCI_LINE in "${PCI_LINES[@]}"; do
    PCI="$(echo "${PCI_LINE}" | awk '{print $1}')"
    PCI_FULL="$(normalize_bus_id "${PCI}")"
    DEVID="$(echo "${PCI_LINE}" | grep -oE '10de:[0-9a-fA-F]{4}' | head -1 | cut -d: -f2 | tr '[:upper:]' '[:lower:]')"
    PROF="$(profile_from_devid "${DEVID}")"
    CUR_MEM="$(smi_memory_for_bus "${PCI_FULL}" || true)"
    [[ -n "${CUR_MEM}" ]] || CUR_MEM="?"

    if [[ "${PROF}" == "unsupported" ]]; then
        COUNT_UNSUPPORTED=$((COUNT_UNSUPPORTED + 1))
        warn "GPU ${PCI_FULL} (10de:${DEVID}) — unlock path not gated for this ID; skipping"
        continue
    fi

    EXP="$(expected_mib_for_profile "${PROF}")"
    GPU_BDFS+=("${PCI_FULL}")
    GPU_DEVIDS+=("${DEVID}")
    GPU_PROFILES+=("${PROF}")
    GPU_EXPECTED+=("${EXP}")
    GPU_CURRENT+=("${CUR_MEM}")

    case "${PROF}" in
        8gb)  COUNT_8GB=$((COUNT_8GB + 1)) ;;
        10gb) COUNT_10GB=$((COUNT_10GB + 1)) ;;
        a100) COUNT_A100=$((COUNT_A100 + 1)) ;;
    esac

    # The two CMP SKUs are resized by this install, so their current size is a
    # statement about the install.  A card presenting itself as an A100 reports the
    # size its own firmware publishes whether or not this driver is loaded, so its
    # line records what the card declares and names the evidence of the unlock.
    if [[ "${PROF}" == "a100" ]]; then
        ok "GPU ${PCI_FULL} (10de:${DEVID}) → ${PROF} (card declares ${CUR_MEM} MiB; the SEC2_DEBUG lines in dmesg are the evidence of the unlock)"
    elif [[ "${CUR_MEM}" != "?" ]]; then
        ok "GPU ${PCI_FULL} (10de:${DEVID}) → ${PROF} (current ${CUR_MEM} MiB, expect ~${EXP} MiB unlocked)"
    else
        ok "GPU ${PCI_FULL} (10de:${DEVID}) → ${PROF} (expect ~${EXP} MiB unlocked)"
    fi
done

[[ ${#GPU_BDFS[@]} -gt 0 ]] || die "No unlockable GPUs found (need 10de:20c2, 10de:2082 or 10de:20b5)"
if (( COUNT_UNSUPPORTED > 0 )); then
    info "Inventory: ${#GPU_BDFS[@]} unlockable (${COUNT_8GB}× 8gb, ${COUNT_10GB}× 10gb, ${COUNT_A100}× a100), ${COUNT_UNSUPPORTED} unsupported"
else
    info "Inventory: ${#GPU_BDFS[@]} unlockable (${COUNT_8GB}× 8gb, ${COUNT_10GB}× 10gb, ${COUNT_A100}× a100)"
fi

step "Selecting card memory profile"
CARD_PROFILE=""
KINDS=0
for count in "${COUNT_8GB}" "${COUNT_10GB}" "${COUNT_A100}"; do
    if (( count > 0 )); then
        KINDS=$((KINDS + 1))
    fi
done
if (( KINDS > 1 )); then
    CARD_PROFILE="mixed"
    ok "Mixed variants detected → profile mixed (runtime geometry by PCI ID)"
    if [[ -n "${PROFILE_OVERRIDE}" ]]; then
        warn "--profile=${PROFILE_OVERRIDE} ignored for mixed inventory; card_profile stays mixed (each card unlocks by PCI ID)"
    fi
elif (( COUNT_8GB > 0 )); then
    CARD_PROFILE="8gb"
elif (( COUNT_10GB > 0 )); then
    CARD_PROFILE="10gb"
elif (( COUNT_A100 > 0 )); then
    CARD_PROFILE="a100"
else
    die "Internal error: no unlockable profiles counted"
fi

if [[ -n "${PROFILE_OVERRIDE}" && "${CARD_PROFILE}" != "mixed" ]]; then
    if [[ "${PROFILE_OVERRIDE}" != "${CARD_PROFILE}" ]]; then
        warn "Inventory is ${CARD_PROFILE} but --profile=${PROFILE_OVERRIDE} was forced (metadata only; geometry follows PCI ID)"
    else
        ok "Profile forced via --profile=${CARD_PROFILE}"
    fi
    CARD_PROFILE="${PROFILE_OVERRIDE}"
fi

case "${CARD_PROFILE}" in
    8gb)
        info "Unlock geometry: 64GB per card (CFG1=0x02779000 LMR=0x0000020B)"
        ;;
    10gb)
        info "Unlock geometry: 40GB per card (CFG1=0x02669000 LMR=0x0000028A)"
        ;;
    mixed)
        info "Unlock geometry: 64GB for 20c2 / 40GB for 2082 / 80GB as declared for 20b5"
        ;;
    a100)
        info "Unlock geometry: none written; the card declares its own 80GB (10 partitions of 8GB)"
        info "Unlock scope on an A100-labelled card: ECC, FP64 and full-rate SMs, P2P, idle HBM power"
        info "Not modified: link speed, BAR sizes and the framebuffer layout provided by the card's own firmware"
        ;;
    *)
        die "Internal error: bad profile ${CARD_PROFILE}"
        ;;
esac

if [[ "${ENABLE_80G}" == "1" ]]; then
    # The table above is what the profile guarantees; the card's own fuses decide the
    # wide layout on top of it, per card, at boot.
    info "Burned cards take the wide layout on top of that (80GiB on 20c2); dmesg's CMP-DYN DECISION line is the per-card answer"
fi

GPU_INVENTORY_LINES=()
for i in "${!GPU_BDFS[@]}"; do
    GPU_INVENTORY_LINES+=("${GPU_BDFS[$i]} ${GPU_DEVIDS[$i]} ${GPU_PROFILES[$i]} ${GPU_EXPECTED[$i]}")
done
export CMPUNLOCKER_CARD_PROFILE="${CARD_PROFILE}"
CMPUNLOCKER_GPU_INVENTORY="$(printf '%s\n' "${GPU_INVENTORY_LINES[@]}")"
export CMPUNLOCKER_GPU_INVENTORY

step "Verifying nvidia-open (${SUPPORTED_VERSIONS_CSV})"
[[ ${#SUPPORTED_VERSIONS[@]} -gt 0 ]] || die "No supported versions listed in driver/VERSION"
if [[ -d /sys/firmware/efi ]] && command -v mokutil &>/dev/null; then
    # No pipeline here on purpose: grep -q would close the pipe early, and with
    # pipefail set that can read as "Secure Boot is off" on a machine where it is on.
    sb_state="$(mokutil --sb-state 2>/dev/null || true)"
    if [[ "${sb_state}" == *"SecureBoot enabled"* ]]; then
        die "Secure Boot is enabled. Disable it before installing unsigned patched modules."
    fi
fi

version_supported() {
    local v="$1"
    local s
    for s in "${SUPPORTED_VERSIONS[@]}"; do
        [[ "${v}" == "${s}" ]] && return 0
    done
    return 1
}

detected=""
if [[ -r /proc/driver/nvidia/version ]]; then
    detected="$(grep -oE '[0-9]+\.[0-9]+\.[0-9]+' /proc/driver/nvidia/version | head -1 || true)"
fi
if [[ -z "${detected}" ]] && command -v nvidia-smi &>/dev/null; then
    smi_version="$(nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>/dev/null | head -1 | tr -d '[:space:]' || true)"
    [[ "${smi_version}" =~ ^[0-9]+(\.[0-9]+)+$ ]] && detected="${smi_version}"
fi
if [[ -z "${detected}" ]]; then
    for cand in "${SUPPORTED_VERSIONS[@]}"; do
        if [[ -d "/lib/firmware/nvidia/${cand}" ]]; then
            detected="${cand}"
            break
        fi
    done
    if [[ -z "${detected}" ]]; then
        fw="$(ls -d /lib/firmware/nvidia/*/ 2>/dev/null | sed 's|.*/nvidia/||;s|/||' | sort -rV | head -1 || true)"
        detected="${fw}"
    fi
fi

[[ -n "${detected}" ]] || die "Could not detect an installed NVIDIA driver. Install nvidia-open ${SUPPORTED_VERSIONS_CSV} first."
version_supported "${detected}" || die "Installed driver is ${detected}, but cmpunlocker requires one of: ${SUPPORTED_VERSIONS_CSV}."
ok "NVIDIA driver ${detected} is supported"

[[ -d "/lib/modules/$(uname -r)/build" ]] || die "Kernel headers missing for $(uname -r). Install linux-headers-$(uname -r) or kernel-devel."
ok "Kernel headers present for $(uname -r)"

info "Removing conflicting NVIDIA DKMS modules (not all systems have any)"
for ver in "${SUPPORTED_VERSIONS[@]}"; do
    dkms remove nvidia/"${ver}" --all 2>/dev/null || true
done
depmod -a "$(uname -r)"
ok "DKMS conflicting modules resolution complete"

step "Building and installing patched modules"
if [[ "${P2P_MODE}" == "bar1" ]]; then
    info "Enabling GPU-to-GPU BAR1 P2P"
    warn "P2P capability reports alone do not prove transfers work."
    warn "Check BAR1 on every GPU and run the transfer test in docs/P2P.md."
elif [[ "${P2P_MODE}" == "mailbox" ]]; then
    info "Enabling GPU-to-GPU mailbox P2P (no large BAR1 needed)"
    warn "This route depends on one fused register: check for the CMP-P2P"
    warn "lines in dmesg, and verify copied bytes rather than only cuMemcpyPeer's return."
    warn "tools/p2p-content-check.py is what catches a mailbox that was never armed."
else
    info "P2P overrides disabled (use --p2p for the mailbox route or --p2p=bar1)"
fi
if [[ "${ENABLE_80G}" == "1" ]]; then
    info "Wide layout on: a burned card is sized from its own fuses to 80GiB"
else
    info "80GiB path compiled out (off with --no-80g); a burned card keeps 64GiB"
fi
if [[ "${ENABLE_GEN4}" == "1" ]]; then
    info "Asking each card for the PCIe speed its own fuses allow (cmp_pcie_gen=0)"
else
    info "Every card stays at Gen2 (off with --no-gen4; drop it to ask per card)"
fi
if [[ "${ENABLE_HBM_PM}" == "1" ]]; then
    info "Asking the booter to widen the two blocks the idle HBM governor writes through"
else
    info "Idle HBM power off (off with --no-hbm-pm); the masks stay closed and no card is retimed"
fi
chmod +x "${SCRIPT_DIR}/driver/build.sh"
CMPUNLOCKER_DRIVER_VERSION="${detected}" \
CMPUNLOCKER_CARD_PROFILE="${CARD_PROFILE}" \
CMPUNLOCKER_GPU_INVENTORY="${CMPUNLOCKER_GPU_INVENTORY}" \
CMPUNLOCKER_ENABLE_P2P="${P2P_MODE}" \
CMPUNLOCKER_EXPERIMENTAL_80G="${ENABLE_80G}" \
CMPUNLOCKER_EXPERIMENTAL_GEN4="${ENABLE_GEN4}" \
CMPUNLOCKER_HBM_PM="${ENABLE_HBM_PM}" \
    "${SCRIPT_DIR}/driver/build.sh"
ok "Patched modules installed (profile ${CARD_PROFILE})"

step "Lowering idle HBM power"
HBM_PM_STATUS="skipped"
if (( ENABLE_HBM_PM == 1 )); then
    chmod +x "${SCRIPT_DIR}/tools/hbm-pm-setup.sh"
    if CMPUNLOCKER_KVER="$(uname -r)" "${SCRIPT_DIR}/tools/hbm-pm-setup.sh"; then
        HBM_PM_STATUS="running"
    else
        # A governor that would not build or would not load costs watts and nothing
        # else: the card is on the clock it has always been on, which is the state a
        # machine without this feature is in anyway.
        HBM_PM_STATUS="unavailable"
        warn "idle HBM power not active; every card keeps the clock it booted with"
    fi
else
    warn "--no-hbm-pm given; an idle card still pays full refresh rate"
fi

step "Setting up VM passthrough"
PASSTHROUGH_STATUS="skipped"
if (( CONFIGURE_PASSTHROUGH == 1 )); then
    chmod +x "${SCRIPT_DIR}/tools/passthrough-setup.sh"
    if CMPUNLOCKER_KVER="$(uname -r)" "${SCRIPT_DIR}/tools/passthrough-setup.sh"; then
        PASSTHROUGH_STATUS="armed"
    else
        PASSTHROUGH_STATUS="failed"
        warn "passthrough setup failed; the unlock still works on this host"
    fi
else
    warn "--no-passthrough given; cards are not prepared for VM passthrough"
fi

info "Disarming boot-time PCIe retrain, and installing the manual helper"
# driver/build.sh writes the combined Gen2/P2P module options before it
# rebuilds initramfs and reloads NVIDIA. Do not overwrite those options here.
#
# Nothing here retrains the link at boot any more, and gen2.service is in the
# disarm list rather than the install list: nv_cmp170hx_retrain_gen2() does that
# step from nv.c's init path, with the BAR0 writes a userspace helper cannot make,
# and an upgrade that left the old unit enabled would retrain the link again after
# the driver had trained it.  Measured on the bench on 2026-11-18 with the unit
# disabled: both soft cards came up at LnkSta=0x1102 and the fused card at 0x1104,
# with no userspace write to the link at all.
#
# The helper remains installed for two operations that are performed by hand after
# boot and do not require a unit:
#
#   sudo /usr/local/sbin/gen2-hammer                  bring every card to its floor
#   sudo CMP170HX_GEN2_TARGET=3 /usr/local/sbin/gen2-hammer
#                                                     pin a card that dropped below Gen3
#
# The list is every boot-time artefact any release of this repo ever armed that touches
# the link, not just the ones the current installer knows about, because this runs on
# upgraded boxes: gen2.service and gen2-hammer.timer are the two that retrain a trained
# link back to Gen2 after the driver is up (the timer from the release that armed it, and
# a box that upgraded across that release has no unit file left to disable by hand);
# cmpretrain.service and cmp-gen2-retrain.service are its predecessors; and
# cmpunlocker.service predates the installer altogether, running daemon/watchdog.py out of
# the /opt/cmpunlocker tree that has been gone for many releases, so on such a box it is a
# failed unit forever and one of the paths that used to put the link back to Gen2.
for legacy_unit in gen2.service gen2-hammer.timer cmpretrain.service \
                   cmp-gen2-retrain.service cmpunlocker.service; do
    systemctl disable --now "${legacy_unit}" 2>/dev/null || true
    systemctl reset-failed "${legacy_unit}" 2>/dev/null || true
    # Every search path, not only the one this installer writes to.  A packaged or
    # out-of-tree install put the same unit under the distribution's directory, and
    # `disable` only removes the .wants symlink: leave the unit file behind and an alias,
    # a drop-in directory or another unit's Wants= can bring the retrain back.
    for unit_dir in /etc/systemd/system /lib/systemd/system /usr/lib/systemd/system; do
        rm -rf "${unit_dir:?}/${legacy_unit}" "${unit_dir:?}/${legacy_unit}.d" \
               "${unit_dir:?}/${legacy_unit}.wants"
    done
    # And the enablement symlinks themselves, in both targets older versions of this
    # package were installed under.  Deleting a mask at /etc can reveal a packaged copy,
    # and a .wants link that survived a failed `disable` is then enough to arm it again.
    for wants in sysinit.target.wants multi-user.target.wants; do
        rm -f "/etc/systemd/system/${wants}/${legacy_unit}"
    done
done
# The vGPU host experiment is a boot-time Gen2 killer of a different shape: modprobe
# reads /etc/modprobe.d lexically, and cmpunlocker-vgpu.conf sorts after the file this
# install writes, so a remnant of it replaces the whole NVreg_RegistryDwords string - the
# link speed key included - with its own, silently, on every boot.
rm -f /etc/modprobe.d/cmpunlocker-vgpu.conf \
      /etc/cmpunlocker/gen2.env \
      /usr/local/sbin/retrain.sh \
      /usr/local/sbin/cmp-gen2-retrain.sh
systemctl daemon-reload
# /etc/cmpunlocker/gen-policy is left alone: it is older than this change and the
# helper still reads it through CMP170HX_GEN2_POLICY, so a box that pinned a card
# keeps its pin. Nothing reads it at boot now.
if [[ -e /etc/cmpunlocker/gen-policy ]]; then
    info "Keeping /etc/cmpunlocker/gen-policy as the helper's per-card target list"
fi
if (( DEPRECATED_GEN2_FLAG == 1 )); then
    info "--no-gen2-service is accepted and ignored: there is no retrain unit to skip"
fi
command -v install >/dev/null || die "install command not found"
# -D because an installer should not require the directory to have been made by
# somebody else; on a normal box it is already there and the flag does nothing.
install -D -m 0755 "${SCRIPT_DIR}/tools/hammer.sh" /usr/local/sbin/gen2-hammer
if grep -aFq 'CMP Gen2:' \
        "/lib/modules/$(uname -r)/updates/cmpunlocker/nvidia.ko" 2>/dev/null; then
    ok "Driver trains the link at init; /usr/local/sbin/gen2-hammer installed for manual use"
else
    warn "Installed module has no Gen2 probe-retrain patch: nothing trains Gen2 at boot,"
    warn "and the helper only writes config space, so a card can sit at Gen1 until the"
    warn "patched module is loaded. Re-run the build (see driver/build.sh) if this"
    warn "surprises you."
fi

info "Configuring IOMMU (passthrough)"
IOMMU_STATUS="skipped"
IOMMU_PARAMS=""

iommu_params_for_cpu() {
    local vendor=""
    vendor="$(awk -F': ' '/^vendor_id/{print $2; exit}' /proc/cpuinfo 2>/dev/null || true)"
    case "${vendor}" in
        GenuineIntel) echo "intel_iommu=on iommu=pt" ;;
        AuthenticAMD) echo "amd_iommu=on iommu=pt" ;;
        *) echo "" ;;
    esac
}

cmdline_merge() {
    local current="$1"
    local token out=()
    for token in ${current}; do
        case "${token}" in
            intel_iommu=*|amd_iommu=*|iommu=*) continue ;;
            *) out+=("${token}") ;;
        esac
    done
    for token in ${IOMMU_PARAMS}; do
        out+=("${token}")
    done
    echo "${out[*]}"
}

configure_iommu_grub() {
    local grub_file="/etc/default/grub"
    local key="GRUB_CMDLINE_LINUX_DEFAULT"
    local current merged

    grep -q "^${key}=" "${grub_file}" || key="GRUB_CMDLINE_LINUX"
    if grep -q "^${key}=" "${grub_file}"; then
        current="$(sed -n "s/^${key}=\"\(.*\)\"$/\1/p" "${grub_file}" | head -1)"
    else
        current=""
    fi
    merged="$(cmdline_merge "${current}")"

    if [[ "${current}" == "${merged}" ]]; then
        ok "GRUB already has ${IOMMU_PARAMS} (${key})"
        IOMMU_STATUS="already-set"
        return 0
    fi

    cp -a "${grub_file}" "${grub_file}.cmpunlocker.bak"
    if grep -q "^${key}=" "${grub_file}"; then
        local escaped="${merged//\//\\/}"
        sed -i "s/^${key}=.*/${key}=\"${escaped}\"/" "${grub_file}"
    else
        printf '%s="%s"\n' "${key}" "${merged}" >> "${grub_file}"
    fi
    ok "Set ${key}=\"${merged}\" (backup: ${grub_file}.cmpunlocker.bak)"

    if command -v update-grub &>/dev/null; then
        update-grub
    elif command -v grub2-mkconfig &>/dev/null; then
        local cfg="/boot/grub2/grub.cfg"
        local efi_cfg
        efi_cfg="$(ls /boot/efi/EFI/*/grub.cfg 2>/dev/null | head -1 || true)"
        [[ -n "${efi_cfg}" ]] && cfg="${efi_cfg}"
        grub2-mkconfig -o "${cfg}"
    elif command -v grub-mkconfig &>/dev/null; then
        grub-mkconfig -o /boot/grub/grub.cfg
    else
        warn "No grub config generator found — regenerate grub.cfg manually"
        IOMMU_STATUS="needs-grub-regen"
        return 0
    fi
    ok "Regenerated GRUB config"
    IOMMU_STATUS="configured"
}

configure_iommu_kernel_cmdline() {
    local file="/etc/kernel/cmdline"
    local current merged
    current="$(tr -d '\n' < "${file}")"
    merged="$(cmdline_merge "${current}")"

    if [[ "${current}" == "${merged}" ]]; then
        ok "${file} already has ${IOMMU_PARAMS}"
        IOMMU_STATUS="already-set"
        return 0
    fi

    cp -a "${file}" "${file}.cmpunlocker.bak"
    printf '%s\n' "${merged}" > "${file}"
    ok "Set ${file} to \"${merged}\" (backup: ${file}.cmpunlocker.bak)"

    if command -v kernel-install &>/dev/null && [[ -d /boot/loader/entries ]]; then
        for kdir in /lib/modules/*/; do
            kver="$(basename "${kdir}")"
            [[ -f "${kdir}/vmlinuz" ]] || continue
            kernel-install add "${kver}" "${kdir}/vmlinuz" 2>/dev/null || true
        done
        ok "Refreshed systemd-boot entries"
        IOMMU_STATUS="configured"
    else
        warn "Update your boot entries so ${file} takes effect"
        IOMMU_STATUS="needs-boot-refresh"
    fi
}

if (( CONFIGURE_IOMMU == 0 )); then
    warn "--no-iommu given; leaving kernel command line untouched"
else
    IOMMU_PARAMS="$(iommu_params_for_cpu)"
    if [[ -z "${IOMMU_PARAMS}" ]]; then
        warn "Unrecognized CPU vendor — cannot pick IOMMU kernel parameters; skipping"
    elif [[ -f /etc/default/grub ]]; then
        info "Target: ${IOMMU_PARAMS} (GRUB)"
        configure_iommu_grub
    elif [[ -f /etc/kernel/cmdline ]]; then
        info "Target: ${IOMMU_PARAMS} (systemd-boot)"
        configure_iommu_kernel_cmdline
    else
        warn "No /etc/default/grub or /etc/kernel/cmdline found"
        warn "Add these to your kernel command line manually: ${IOMMU_PARAMS}"
        IOMMU_STATUS="manual"
    fi

    if grep -qw iommu=pt /proc/cmdline 2>/dev/null && [[ -d /sys/class/iommu ]] && [[ -n "$(ls -A /sys/class/iommu 2>/dev/null)" ]]; then
        ok "IOMMU is already active in passthrough mode on the running kernel"
    elif [[ "${IOMMU_STATUS}" != "skipped" ]]; then
        info "IOMMU passthrough takes effect after the next reboot"
        warn "IOMMU must also be enabled in BIOS/UEFI (VT-d / AMD-Vi / SVM)"
    fi
fi

step "Done"
banner
echo "cmpunlocker install finished!"
echo "Profile: ${CARD_PROFILE}  |  ${#GPU_BDFS[@]} GPU(s): ${COUNT_8GB}× 8gb, ${COUNT_10GB}× 10gb, ${COUNT_A100}× a100"
echo "Passthrough: ${PASSTHROUGH_STATUS}"
if [[ "${P2P_MODE}" == "off" ]]; then
    echo "P2P: disabled"
else
    echo "P2P: ${P2P_MODE} (verify actual transfers using docs/P2P.md)"
    if [[ "${P2P_MODE}" == "mailbox" ]]; then
        echo "     dmesg | grep CMP-P2P is the difference between armed and not"
    fi
fi
if [[ "${ENABLE_80G}" == "1" ]]; then
    echo "Memory:  per card from its own fuses; wide (80 GiB) layout on"
else
    echo "Memory:  profile table only; wide layout compiled out (--no-80g)"
fi
if [[ "${ENABLE_GEN4}" == "1" ]]; then
    echo "PCIe:    per card from its own speed fuses (Gen4 where the card and slot allow)"
else
    echo "PCIe:    every card pinned to Gen2 (--no-gen4)"
fi
case "${HBM_PM_STATUS}" in
    running)     echo "HBM:     idle cards retimed by cmp_hbm_pm (cat /sys/kernel/cmp_hbm_pm/status)"
                 # Worth saying here rather than only in the step above: with no lease
                 # answer the governor is loaded, harmless, and doing nothing, which a
                 # reader of this summary would otherwise take for a card with nothing
                 # idle on it.
                 if [[ -r /sys/kernel/cmp_hbm_pm/status ]] &&
                    grep -qE 'lease (none|stale)' /sys/kernel/cmp_hbm_pm/status; then
                     echo "         but the lease keeper has not answered for every card: those keep the busy clock"
                 fi ;;
    unavailable) echo "HBM:     busy clock on every card (cmp_hbm_pm.ko did not take; see above)" ;;
    *)           echo "HBM:     busy clock on every card (--no-hbm-pm)" ;;
esac
if [[ -n "${IOMMU_PARAMS}" && "${IOMMU_STATUS}" != "skipped" ]]; then
    echo "IOMMU:   ${IOMMU_PARAMS} (${IOMMU_STATUS})"
else
    echo "IOMMU:   not configured"
fi
echo ""
echo "Per-GPU expectations after unlock:"
printf "  %-16s %-8s %-8s %s\n" "BDF" "PCI ID" "Variant" "Expect MiB"
for i in "${!GPU_BDFS[@]}"; do
    printf "  %-16s %-8s %-8s ~%s\n" "${GPU_BDFS[$i]}" "${GPU_DEVIDS[$i]}" "${GPU_PROFILES[$i]}" "${GPU_EXPECTED[$i]}"
done
if [[ "${ENABLE_80G}" == "1" ]]; then
    echo "  That table is the floor, not the ceiling: a card whose framebuffer fuses"
    echo "  were burned takes the wide layout and comes up larger (80 GiB on an 8 GB"
    echo "  SKU).  dmesg's CMP-DYN DECISION line is the per-card answer, read back"
    echo "  from the card's own CFG1/LMR rather than from this table."
fi
echo ""
echo "Next:"
echo -e "  1. Cold reboot recommended: ${CYAN}sudo shutdown -h now${NC}  (then power on)"
echo -e "  2. Verify all GPUs: ${CYAN}sudo ./verify.sh${NC}"
if [[ "${ENABLE_GEN4}" == "1" ]]; then
    echo -e "  3. PCIe: Gen2 or better everywhere; a card whose speed fuses allow it asks for"
    echo -e "     Gen4 and keeps the speed its link actually trains (Gen3 under a Gen3 bridge),"
    echo -e "     falling back to Gen2 only if nothing above Gen2 holds.  Read the negotiated link,"
    echo -e "     not what the SKU claims: ${CYAN}cat /sys/bus/pci/devices/<bdf>/current_link_speed${NC},"
    echo -e "     or ${CYAN}sudo setpci -s <bdf> CAP_EXP+12.w${NC} (0x1102 Gen2, 0x1103 Gen3, 0x1104 Gen4)"
else
    echo -e "  3. Verify PCIe Gen2: ${CYAN}nvidia-smi --query-gpu=pcie.link.gen.current,pcie.link.gen.max --format=csv${NC}  (expect 2,2)"
fi
echo -e "  4. Or check manually: ${CYAN}nvidia-smi${NC}"
echo -e "  5. Unlock logs: ${CYAN}sudo dmesg | grep SEC2_DEBUG${NC}"
echo -e "  6. Verify IOMMU after reboot: ${CYAN}cat /proc/cmdline${NC} and ${CYAN}ls /sys/class/iommu${NC}"
echo -e "  7. Verify the negotiated link: ${CYAN}sudo ./verify.sh${NC}  (reads LnkSta at both ends, not nvidia-smi)"
echo -e "     Retrain a link by hand, if one ever droops: ${CYAN}sudo /usr/local/sbin/gen2-hammer${NC}"
echo ""
echo "This script removed the nvidia DKMS kernel modules. Re-run with the same options (including --p2p, if enabled) after each kernel upgrade."
echo "Log saved to: ${LOG_FILE}"
echo ""
