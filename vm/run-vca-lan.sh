#!/usr/bin/env bash
# run-vca-lan.sh: boot the bridged (LAN) VCA on tap0/br0, under KVM when /dev/kvm is usable,
# otherwise TCG. The guest eth0 and every VCP macvlan child pull real DHCP addresses on the LAN.
# Prereq: br0 (eth0 enslaved) + tap0 up on br0 (see bridge setup).
#
#   ./vm/run-vca-lan.sh [IMAGE]                          # boot IMAGE (fetched first if it's missing)
#   ./vm/run-vca-lan.sh --carry-from OLD.qcow2 IMAGE     # upgrade: carry the unit on OLD over to
#                                                        # the fresh IMAGE, then boot IMAGE
#
# --carry-from: power the old VM off first. IMAGE boots with a carry-over request (in its SMBIOS
# SKU). Its first boot asks for the old disk on the serial console; this script then attaches OLD
# read-only (QEMU's image lock refuses it while the old VM still runs), the new unit saves itself
# from it and restores it, and OLD is detached again. This host needs only python3; the script
# uses scripts/vca-firstboot/vca-carryover.py from this checkout. It watches the console for the
# result and the login prompt, and stays attached to the VM after that, as without --carry-from.
# If the carry fails or no result comes in VCA_CARRY_TIMEOUT seconds, the VM is stopped and IMAGE
# deleted (VCA_CARRY_KEEP=1 keeps it, stopped, for a look); if IMAGE never asks for the old disk
# (it isn't a fresh image that takes a carry-over), the VM is shut down and IMAGE kept, unless
# this run fetched it. OLD is never written. Keep it until you've checked the new unit. Use the
# same VCA_MAC as for OLD, so the unit keeps its MAC, and the same network (tap0, the default), so
# its first DHCP request asks for the old unit's last address, as after a stock upgrade.
#
# Env: VCA_DIR (image, logs, NVRAM, pid; default: this folder), VCA_MEM (10G), VCA_MAC,
#      VCA_NETDEV (the QEMU -netdev for the NIC, id n0; default tap0 on its own), VCA_ACCEL
#      (auto, kvm or tcg), VCA_MONITOR_PORT (4445), VCA_CARRY_TIMEOUT (1800), VCA_CARRY_KEEP
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
D=${VCA_DIR:-$HERE}                       # dir for image + logs/vars/pid (override with VCA_DIR)
CARRY_FROM=""
while [ $# -gt 0 ]; do
  case "$1" in
    --carry-from) CARRY_FROM=${2:?--carry-from needs the old disk}; shift 2;;
    -h|--help)    awk 'NR > 1 { if (!/^#/) exit; sub(/^# ?/, ""); print }' "$0"; exit 0;;  # the header comment
    --*)          echo "unknown option: $1"; exit 1;;
    *)            break;;
  esac
done
IMG=${1:-$D/vca-bookworm-20261214-587e5a1.qcow2}
CARRY="$HERE/../scripts/vca-firstboot/vca-carryover.py"
if [ -n "$CARRY_FROM" ]; then
  [ -f "$CARRY" ] || { echo "--carry-from needs scripts/vca-firstboot/vca-carryover.py from the repo next to this script"; exit 1; }
  command -v python3 >/dev/null || { echo "--carry-from needs python3"; exit 1; }
  [ -f "$CARRY_FROM" ] || { echo "no old disk at $CARRY_FROM"; exit 1; }
  [ "$(readlink -f "$CARRY_FROM")" != "$(readlink -f "$IMG")" ] || { echo "the old disk and the new image are the same file"; exit 1; }
fi
# fetch the image if it isn't there: the published 2.0.0 image (checked against its sha256), or
# your own if $VCA_IMAGE_URL or ~/.vca_image_url names one (see fetch-vca-image.sh)
FETCHED=0
if [ ! -f "$IMG" ]; then
  if [ -x "$HERE/fetch-vca-image.sh" ]; then
    echo "image not found; fetching -> $IMG"
    "$HERE/fetch-vca-image.sh" --out "$IMG"
    FETCHED=1
  else
    echo "no image at $IMG and no fetch helper alongside this script. Pass an image path."; exit 1
  fi
fi
NAME=$(basename "$IMG" .qcow2)
MEM=${VCA_MEM:-10G}
GUESTMAC=${VCA_MAC:-00:00:5E:00:53:20}   # the unit takes its NIC's MAC as its own (vca_config.json ethaddr)
NETDEV=${VCA_NETDEV:-tap,id=n0,ifname=tap0,script=no,downscript=no}
MONPORT=${VCA_MONITOR_PORT:-4445}
LOG=$D/$NAME-serial.log
VARS=$D/$NAME-vars.fd
ACCEL=${VCA_ACCEL:-auto}
if [ "$ACCEL" = auto ]; then
  if [ -r /dev/kvm ] && [ -w /dev/kvm ]; then ACCEL=kvm; else ACCEL=tcg; fi
fi
CPU=max; [ "$ACCEL" = kvm ] && CPU=host
[ -f "$VARS" ] || cp /usr/share/OVMF/OVMF_VARS_4M.fd "$VARS"
: > "$LOG"
set -- \
  -name "$NAME" \
  -machine q35 -accel "$ACCEL" -cpu "$CPU" -m "$MEM" -smp 4 \
  -drive if=pflash,format=raw,readonly=on,file=/usr/share/OVMF/OVMF_CODE_4M.fd \
  -drive if=pflash,format=raw,file="$VARS" \
  -drive file="$IMG",if=virtio,format=qcow2 \
  -netdev "$NETDEV" \
  -device virtio-net-pci,netdev=n0,mac="$GUESTMAC" \
  -display none -serial file:"$LOG" \
  -monitor telnet:127.0.0.1:"$MONPORT",server,nowait \
  -pidfile "$D/$NAME.pid"
[ -n "$CARRY_FROM" ] || exec qemu-system-x86_64 "$@"

# The new unit's first DHCP request asks for the old unit's last address. On QEMU's NAT network it
# gets a NAT address instead and saves that one, which its next boot on the LAN then asks for.
case "$NETDEV" in
  user|user,*)
    echo "note: VCA_NETDEV puts this carry-over boot on QEMU's NAT network, not the unit's LAN. The new unit"
    echo "asks for the old unit's DHCP address there, gets a NAT address and saves that one instead, so its"
    echo "next boot on the LAN asks for the NAT address (a stock unit moved to another network does the same)."
    echo "To keep the unit's address, carry it over on its own network (the default tap0).";;
esac

# Carry-over: the request (SMBIOS SKU, and the old disk's serial once it's attached), an empty
# SCSI controller for the old disk, and a QMP socket to attach it through, in a private folder
# that goes on every exit.
NONCE="vcacarry$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n')"
QDIR=$(mktemp -d "${TMPDIR:-/tmp}/vca-carry.XXXXXX")
QPID=""
cleanup() { rm -rf "$QDIR"; }
trap cleanup EXIT
trap 'if [ -n "$QPID" ]; then kill "$QPID" 2>/dev/null; fi; exit 130' INT
trap 'if [ -n "$QPID" ]; then kill "$QPID" 2>/dev/null; fi; exit 143' TERM
set -- "$@" -smbios "type=1,sku=$NONCE" -device virtio-scsi-pci,id=carry-scsi \
  -qmp "unix:$QDIR/qmp,server=on,wait=off"
qemu-system-x86_64 "$@" &
QPID=$!
rc=0
python3 -I "$CARRY" wait "$LOG" "${VCA_CARRY_TIMEOUT:-1800}" "$QPID" \
  --carry "qmp:$QDIR/qmp" "$CARRY_FROM" "$NONCE" || rc=$?
# The watch detaches the old disk when the new unit is done with it; make sure, whatever happened.
python3 -I "$CARRY" detach "qmp:$QDIR/qmp" "$NONCE" >/dev/null 2>&1 || true

# stop_vm [gentle]: stop the new VM; gentle asks the guest to shut down first (up to 2 minutes).
stop_vm() {
  if [ "${1:-}" = gentle ] && kill -0 "$QPID" 2>/dev/null; then
    ( exec 3<>"/dev/tcp/127.0.0.1/$MONPORT" && printf 'system_powerdown\n' >&3 ) 2>/dev/null || true
    for _ in $(seq 120); do kill -0 "$QPID" 2>/dev/null || break; sleep 1; done
  fi
  kill "$QPID" 2>/dev/null || true
  wait "$QPID" 2>/dev/null || true
}

case "$rc" in
  0|3)
    cleanup
    echo "the unit from $CARRY_FROM now runs on $IMG (qemu pid $QPID)."
    echo "$CARRY_FROM was only read and is detached again: keep it until you've checked the new unit, then delete it."
    wait "$QPID"
    ;;
  6)
    echo "$IMG never asked for the old disk: it isn't a fresh image that takes a carry-over"
    echo "(booted before, or an image without carry-over support, such as the 1.0.0 image). Shutting it down."
    stop_vm gentle
    rm -f "$D/$NAME.pid"
    if [ "$FETCHED" = 1 ]; then
      rm -f "$IMG" "$VARS"
      echo "deleted $IMG (fetched for this run). $CARRY_FROM was not touched."
    else
      echo "kept $IMG; it booted without the carry-over. $CARRY_FROM was not touched."
    fi
    exit 1
    ;;
  *)
    echo "carry-over did not complete; stopping the new VM"
    stop_vm
    rm -f "$D/$NAME.pid"
    if [ "${VCA_CARRY_KEEP:-0}" = 1 ]; then
      echo "kept $IMG, stopped, for a look (VCA_CARRY_KEEP=1). It holds no working unit; delete it when done."
    else
      rm -f "$IMG" "$VARS"
      echo "deleted $IMG, the new image from this carry-over (its serial log stays for a look)."
    fi
    echo "$CARRY_FROM was not written: boot it again with ./vm/run-vca-lan.sh $CARRY_FROM, or fix the"
    echo "cause shown above and retry with a fresh image."
    exit 1
    ;;
esac
