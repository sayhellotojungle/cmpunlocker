#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE_NAME="cmpunlocker"
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"
INSTALL_DIR="/opt/cmpunlocker"
PASSTHROUGH_LIB="/usr/local/lib/cmpunlocker"
mapfile -t SUPPORTED_VERSIONS < <(grep -E '^[0-9]+\.[0-9]+\.[0-9]+$' "${SCRIPT_DIR}/driver/VERSION" 2>/dev/null || true)

source "${SCRIPT_DIR}/common/lib.sh"

banner

if [[ "${1:-}" != "--yes" && "${1:-}" != "-y" ]]; then
    warn "This removes cmpunlocker patched kernel modules:"
    echo "  - Stops cmpunlocker systemd service"
    echo "  - Removes /lib/modules/*/updates/cmpunlocker/"
    echo "  - Removes ${INSTALL_DIR} (legacy install dir, if present)"
    echo "  - Disarms every boot-time retrain unit any version of this repo armed (gen2
    and its timer, both retrain units, the old watchdog) / modprobe Gen2 and P2P settings"
    echo "  - Removes the idle HBM governor (cmp_hbm_pm, its modules-load.d entry) and the
    lease keeper that tells it which cards nobody is using"
    echo "  - Removes VM passthrough helpers (service, udev rule, vfio modprobe conf)"
    echo "  - Rebuilds the stock nvidia DKMS modules that install.sh removed"
    echo "  - Reloads stock NVIDIA modules (brief display interruption)"
    echo "  - Restores the pre-install kernel command line (reverts IOMMU changes)"
    echo ""
    echo "Run: sudo ./remove.sh --yes"
    exit 1
fi

step_init 5

step "Verifying root privileges"
[[ "${EUID}" -eq 0 ]] || die "Run as root: sudo ./remove.sh --yes"
ok "Running as root"

LOG_DIR="${SCRIPT_DIR}/logs"
if ! mkdir -p "${LOG_DIR}" 2>/dev/null || [[ ! -w "${LOG_DIR}" ]]; then
    LOG_DIR="/tmp"
fi
LOG_FILE="${LOG_DIR}/remove_$(date +%Y%m%d_%H%M%S).log"
exec > >(tee -a "${LOG_FILE}") 2>&1

step "Stopping cmpunlocker service and PCIe/IOMMU helpers"
if systemctl is-active --quiet "${SERVICE_NAME}" 2>/dev/null; then
    systemctl stop "${SERVICE_NAME}" || true
    ok "Service stopped"
else
    warn "Service not running"
fi
if systemctl is-enabled --quiet "${SERVICE_NAME}" 2>/dev/null; then
    systemctl disable "${SERVICE_NAME}" || true
    ok "Service disabled"
fi
if [[ -f "${SERVICE_FILE}" ]]; then
    rm -f "${SERVICE_FILE}"
    systemctl daemon-reload
    systemctl reset-failed "${SERVICE_NAME}" 2>/dev/null || true
    ok "Removed ${SERVICE_FILE}"
fi
pkill -f "${INSTALL_DIR}/daemon/watchdog.py" 2>/dev/null || true

info "Removing PCIe Gen2 helpers"
# The same list install.sh disarms, and for the same reason: an uninstall run on an
# upgraded box has to leave nothing that retrains the link, and gen2-hammer.timer was
# armed by the release that installed it and is not in any later package, so a box that
# upgraded past that release has no unit file left to remove by hand.
for legacy_unit in gen2.service gen2-hammer.timer cmpretrain.service \
                   cmp-gen2-retrain.service cmpunlocker.service; do
    systemctl disable --now "${legacy_unit}" 2>/dev/null || true
    systemctl reset-failed "${legacy_unit}" 2>/dev/null || true
    # Every search path, not just the one this installer wrote to: a packaged or
    # out-of-tree install put the unit under the distribution's directory, where a
    # leftover alias or Wants= would still start it.
    for unit_dir in /etc/systemd/system /lib/systemd/system /usr/lib/systemd/system; do
        rm -rf "${unit_dir:?}/${legacy_unit}" "${unit_dir:?}/${legacy_unit}.d" \
               "${unit_dir:?}/${legacy_unit}.wants"
    done
    # The enablement symlinks too, under both targets older versions enabled into.
    for wants in sysinit.target.wants multi-user.target.wants; do
        rm -f "/etc/systemd/system/${wants}/${legacy_unit}"
    done
done
rm -f /usr/local/sbin/retrain.sh /usr/local/sbin/cmp-gen2-retrain.sh
# The vGPU host experiment's modprobe file, if that release ever touched this box: it
# sorts after cmp-pcie-gen2.conf and replaces the whole NVreg_RegistryDwords string, so a
# remnant of it takes the link speed key down with it.
rm -f /etc/modprobe.d/cmpunlocker-vgpu.conf /etc/modprobe.d/cmp-pcie-gen2.conf
# This package no longer installs that unit: the driver retrains the link at init and
# the helper is manual. These lines are for a box that installed it from an older
# version and is uninstalling the newer one.
rm -f /usr/local/sbin/gen2-hammer
# Everything install.sh writes under /etc/cmpunlocker, so the directory really is ours
# to remove: the P2P build records the route it chose in two of these files, and leaving
# them behind made the next install see a mode nobody had asked for.
rm -f /etc/cmpunlocker/gen2.env /etc/cmpunlocker/gen-policy
rm -f /etc/cmpunlocker/p2p.env /etc/cmpunlocker/p2p-mode
rmdir /etc/cmpunlocker 2>/dev/null || true
ok "Removed PCIe Gen2 helpers"

info "Removing VM passthrough helpers"
systemctl disable --now cmpunlocker-passthrough.service 2>/dev/null || true
systemctl reset-failed cmpunlocker-passthrough.service 2>/dev/null || true
rm -f /etc/systemd/system/cmpunlocker-passthrough.service \
      /etc/udev/rules.d/99-cmpunlocker-passthrough.rules \
      /etc/modprobe.d/cmpunlocker-vfio.conf
rm -rf "${PASSTHROUGH_LIB}"
udevadm control --reload-rules 2>/dev/null || true
if grep -q '^cmp_no_bus_reset ' /proc/modules; then
    rmmod cmp_no_bus_reset 2>/dev/null || true
fi
mapfile -t cmp_bdfs < <(lspci -Dn 2>/dev/null | awk '/10de:20c2|10de:2082|10de:20b5/{print $1}')
for bdf in "${cmp_bdfs[@]}"; do
    printf 'default' > "/sys/bus/pci/devices/${bdf}/reset_method" 2>/dev/null || true
done
systemctl daemon-reload 2>/dev/null || true
ok "Removed VM passthrough helpers"

# Before the NVIDIA modules go away: the governor maps BAR0 and owes each card the
# clock it lowered, and rmmod is where it hands that back.  The .ko itself goes with
# updates/cmpunlocker/ below, and the key that let the driver widen the two masks it
# wrote through went with /etc/modprobe.d/cmp-pcie-gen2.conf above.
info "Removing the idle HBM governor"
# The keeper first, and by name rather than by deletion below: a unit left running
# against a lease file that has just gone away exits 75, systemd restarts it, and the
# machine fills its journal with a service nobody is going to install again.
if systemctl disable --now cmp-hbm-lease.service 2>/dev/null; then
    ok "Stopped cmp-hbm-lease.service"
fi
systemctl daemon-reload 2>/dev/null || true
rm -f /etc/systemd/system/cmp-hbm-lease.service
rm -f /usr/local/lib/cmpunlocker/hbm-lease.py
# The thresholds the installed keeper was pointed at.  Leaving it behind is the
# untidy direction; leaving it behind while the keeper is gone is worse, because the
# next install of a different tree's keeper would read the floors of this one.
rm -f /usr/local/share/cmpunlocker/constants.yaml
rmdir /usr/local/share/cmpunlocker 2>/dev/null || true
if grep -q '^cmp_hbm_pm ' /proc/modules; then
    rmmod cmp_hbm_pm 2>/dev/null || true
fi
rm -f /etc/modules-load.d/cmpunlocker-hbm.conf
ok "Removed the idle HBM governor and its lease keeper"

info "Restoring IOMMU kernel command line"
iommu_restored=0
for cfg in /etc/default/grub /etc/kernel/cmdline; do
    if [[ -f "${cfg}.cmpunlocker.bak" ]]; then
        mv -f "${cfg}.cmpunlocker.bak" "${cfg}"
        ok "Restored ${cfg} from pre-install backup"
        iommu_restored=1
    fi
done
if (( iommu_restored )); then
    if command -v update-grub &>/dev/null; then
        update-grub 2>/dev/null || true
    elif command -v grub2-mkconfig &>/dev/null; then
        grub2-mkconfig -o /boot/grub2/grub.cfg 2>/dev/null || true
    elif command -v grub-mkconfig &>/dev/null; then
        grub-mkconfig -o /boot/grub/grub.cfg 2>/dev/null || true
    fi
    ok "Reverted IOMMU kernel parameters (effective after reboot)"
else
    warn "No IOMMU config backup found — kernel command line left as-is"
fi

step "Removing patched modules and restoring stock NVIDIA modules"
restore_stock_modules() {
    local kernel="$1" ver
    if modprobe -n -q -S "${kernel}" nvidia 2>/dev/null; then
        ok "Stock nvidia module present for kernel ${kernel}: $(modinfo -n -k "${kernel}" nvidia 2>/dev/null || true)"
        return 0
    fi
    if ! command -v dkms &>/dev/null; then
        warn "No nvidia module for kernel ${kernel} and dkms is not installed — reinstall your distro's nvidia driver package"
        return 0
    fi
    for ver in "${SUPPORTED_VERSIONS[@]}"; do
        [[ -f "/usr/src/nvidia-${ver}/dkms.conf" ]] || continue
        info "Rebuilding stock nvidia ${ver} DKMS modules for kernel ${kernel} (install.sh removed them)..."
        if dkms install "nvidia/${ver}" -k "${kernel}"; then
            ok "Stock nvidia ${ver} modules restored for kernel ${kernel}"
            return 0
        fi
        warn "dkms install nvidia/${ver} failed for kernel ${kernel}"
    done
    warn "No stock nvidia DKMS source found for kernel ${kernel} — reinstall your distro's nvidia driver package"
    return 0
}

mod_removed=0
kernels=("$(uname -r)")
shopt -s nullglob
for mod_dir in /lib/modules/*/updates/cmpunlocker; do
    if [[ -d "${mod_dir}" ]]; then
        kernel="$(basename "$(dirname "$(dirname "${mod_dir}")")")"
        rm -rf "${mod_dir}"
        ok "Removed patched modules for kernel ${kernel}"
        mod_removed=$((mod_removed + 1))
        [[ " ${kernels[*]} " == *" ${kernel} "* ]] || kernels+=("${kernel}")
    fi
done
[[ "${mod_removed}" -gt 0 ]] || warn "No patched kernel modules found"

for kernel in "${kernels[@]}"; do
    depmod -a "${kernel}" 2>/dev/null || true
    restore_stock_modules "${kernel}"
done

info "Rebuilding initramfs so stock modules are packed again..."
for kernel in "${kernels[@]}"; do
    if command -v update-initramfs &>/dev/null; then
        update-initramfs -u -k "${kernel}" 2>/dev/null || true
    elif command -v dracut &>/dev/null; then
        dracut --force --kver "${kernel}" 2>/dev/null || true
    fi
done
if command -v mkinitcpio &>/dev/null && ! command -v update-initramfs &>/dev/null && ! command -v dracut &>/dev/null; then
    mkinitcpio -P 2>/dev/null || true
fi
ok "initramfs rebuild attempted"

for gsp in /lib/firmware/nvidia/*/gsp_tu10x.bin; do
    rm -f \
        "${gsp}.cmpunlocker.bak" \
        "${gsp}.cmpunlocker.patched" \
        "${gsp}.cmpunlocker.tmp" \
        "${gsp}.cmpunlocker.cleanup" \
        "${gsp}.cmpunlocker.pat"
done

if [[ -d "${INSTALL_DIR}" ]]; then
    rm -rf "${INSTALL_DIR}"
    ok "Removed ${INSTALL_DIR}"
else
    warn "${INSTALL_DIR} not found (ok for module-only installs)"
fi

step "Reloading stock NVIDIA driver"
nvidia_was_loaded=0
if grep -q '^nvidia' /proc/modules; then
    nvidia_was_loaded=1
    warn "Unloading NVIDIA modules (display may flicker)"
    for svc in gdm3 sddm lightdm display-manager; do
        systemctl stop "${svc}" 2>/dev/null || true
    done
    systemctl stop nvidia-persistenced 2>/dev/null || true
    killall -9 Xorg Xwayland nvidia-persistenced 2>/dev/null || true
    sleep 1

    for mod in nvidia_drm nvidia_uvm nvidia_modeset nvidia; do
        modprobe -r "${mod}" 2>/dev/null || true
    done
    sleep 1

    if grep -q '^nvidia' /proc/modules; then
        for mod in nvidia_uvm nvidia_drm nvidia_modeset nvidia; do
            rmmod -f "${mod}" 2>/dev/null || true
        done
    fi
else
    warn "NVIDIA modules not loaded"
fi

if modprobe nvidia 2>/dev/null; then
    modprobe nvidia-modeset 2>/dev/null || true
    modprobe nvidia-uvm 2>/dev/null || true
    modprobe nvidia-drm 2>/dev/null || true
    ok "Stock NVIDIA driver loaded: $(modinfo -n nvidia 2>/dev/null || true)"
else
    warn "Could not load NVIDIA driver — reboot to finish cleanup"
fi

if (( nvidia_was_loaded )); then
    for svc in gdm3 sddm lightdm display-manager; do
        if systemctl is-enabled --quiet "${svc}" 2>/dev/null; then
            systemctl start "${svc}" 2>/dev/null || true
            break
        fi
    done
fi

step "Done"
banner
echo "cmpunlocker has been removed from system."
echo "Log saved to: ${LOG_FILE}"
echo ""
echo "If the GPU or display is not working, reboot once:"
echo -e "  ${CYAN}sudo reboot${NC}"
echo ""
