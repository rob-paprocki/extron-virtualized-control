#!/usr/bin/env bash
# vca-proxmox.sh: deploy a Virtual Control Appliance VM on Proxmox VE.
# Style/UX modeled on community-scripts/ProxmoxVE (whiptail prompts, colored msgs).
# Run ON a Proxmox host as root:
#     bash vca-proxmox.sh            # interactive
#     bash vca-proxmox.sh /path/or/URL/to/image.qcow2
#     bash vca-proxmox.sh --upgrade <old-vmid> [/path/or/URL/to/new.qcow2]
#
# It will: prompt for VM settings, (optionally) pin a random VCA identity and print its host
# serial (the admin password), create a Q35/OVMF VM and import the disk.
#
# --upgrade moves an existing VCA VM to a new image and keeps the unit, as a hardware VCA's
# firmware upgrade does: accounts, hostname, licenses, settings, keys, a pair's state and every
# VCP's project. It needs nothing on this host beyond Proxmox VE itself (run it from a checkout:
# it uses vca-firstboot/vca-carryover.py next to it). It shuts the old VM down and creates the
# new one with the old one's name, CPU, RAM and NICs with their MACs, and with a carry-over
# request in its SMBIOS SKU. The new image's first boot asks for the old disk on the serial
# console; this script attaches it read-only (scsi1, by volume ID, so any storage works), the
# new VM saves the unit from it and restores it, and the disk is detached again. The old VM is
# kept, stopped, with onboot off, so the two never run together. If it worked, you're offered to
# delete the old VM (default: keep it). If not, the new VM is stopped and deleted (or kept,
# stopped, if you ask for a look) and the old one is started again. The new image must take a
# carry-over request, as the default 2.0.0 image does.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" 2>/dev/null && pwd)"

# ---------- community-scripts-style UI ----------
YW=$'\033[33m'; GN=$'\033[1;92m'; RD=$'\033[01;31m'; CL=$'\033[m'; BL=$'\033[36m'
msg_info(){ printf " ${YW}•${CL} %s\n" "$*"; }
msg_ok(){   printf " ${GN}✓${CL} %s\n" "$*"; }
msg_err(){  printf " ${RD}✗${CL} %s\n" "$*" >&2; }
# shellcheck disable=SC2059  # the banner is the format string on purpose (its \\ escapes)
header(){ printf "${BL}
   __   ___  ___      ___  ___
  \\ \\ / / |/ __|__ _ / __|/ _ \\   Virtual Control Appliance
   \\ V /| | (__/ _\` | (__| (_) |  Proxmox deployer
    \\_/ |_|\\___\\__,_|\\___|\\___/
${CL}\n"; }

# --help works anywhere (no Proxmox, no root): it prints the header comment and stops.
for a in "$@"; do
  case "$a" in -h|--help) awk 'NR > 1 { if (!/^#/) exit; sub(/^# ?/, ""); print }' "$0"; exit 0;; esac
done
command -v qm >/dev/null || { msg_err "not a Proxmox host (qm not found)"; exit 1; }
[ "$(id -u)" = 0 ] || { msg_err "run as root"; exit 1; }
header

IMG_SRC=""; UPGRADE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --upgrade) UPGRADE=${2:-}; [ -n "$UPGRADE" ] || { msg_err "--upgrade needs the old VM's ID"; exit 1; }; shift 2;;
    -*) msg_err "unknown option: $1"; exit 1;;
    *) IMG_SRC=$1; shift;;
  esac
done
need(){ command -v "$1" >/dev/null || { msg_info "installing $1"; apt-get install -y -q "$2" >/dev/null; }; }

ask(){ whiptail --title "VCA Deploy" --inputbox "$1" 9 64 "$2" 3>&1 1>&2 2>&3; }
yesno(){ whiptail --title "VCA Deploy" --yesno "$1" 9 64 3>&1 1>&2 2>&3; }
yesno_no(){ whiptail --title "VCA Deploy" --defaultno --yesno "$1" 11 70 3>&1 1>&2 2>&3; }
vm_state(){ qm status "$1" 2>/dev/null | awk '{print $2}'; }
# disk_vol <vmid>: the volume ID of a VM's boot disk (first disk in its boot order, else scsi0).
disk_vol(){
  local conf dev line
  conf=$(qm config "$1" --current) || return 1
  dev=$(printf '%s\n' "$conf" | sed -n 's/^boot: .*order=\([^;,]*\).*/\1/p')
  [ -n "$dev" ] || dev=scsi0
  line=$(printf '%s\n' "$conf" | sed -n "s/^$dev: //p")
  case "$line" in ""|/*|*media=cdrom*) return 1;; esac
  printf '%s\n' "${line%%,*}"
}
NEXTID=$(pvesh get /cluster/nextid 2>/dev/null || echo 900)
# A guest ID is free only if no VM and no container on any cluster node has it. `qm status` sees
# only this node's VMs, so it passes an ID a container has, and `qm create` fails later.
id_free(){ pvesh get /cluster/nextid --vmid "$1" >/dev/null 2>&1; }

if [ -n "$UPGRADE" ]; then
  # ---------- upgrade: settings come from the old VM ----------
  CARRY="$HERE/vca-firstboot/vca-carryover.py"
  [ -f "$CARRY" ] || { msg_err "--upgrade needs vca-firstboot/vca-carryover.py next to this script (run it from a checkout of the repo)"; exit 1; }
  command -v python3 >/dev/null || { msg_err "--upgrade needs python3 (Proxmox VE has it)"; exit 1; }
  OLDCONF=$(qm config "$UPGRADE" 2>/dev/null) || { msg_err "no VM $UPGRADE on this host"; exit 1; }
  cfg(){ printf '%s\n' "$OLDCONF" | sed -n "s/^$1: //p" | head -n1; }
  NAME=$(cfg name); CORES=$(cfg cores); RAM=$(cfg memory); NET0=$(cfg net0); NET1=$(cfg net1)
  ONBOOT_OLD=$(cfg onboot); ONBOOT_OLD=${ONBOOT_OLD:-0}
  [ -n "$NET0" ] || { msg_err "VM $UPGRADE has no net0"; exit 1; }
  OLDVOL=$(disk_vol "$UPGRADE") || OLDVOL=""
  [ -n "$OLDVOL" ] || { msg_err "VM $UPGRADE has no boot disk on a Proxmox storage; can't attach it"; exit 1; }
  pvesm path "$OLDVOL" >/dev/null 2>&1 || { msg_err "VM $UPGRADE's boot disk ($OLDVOL) isn't reachable on this node"; exit 1; }
  OLDSTOR=$(printf '%s\n' "$OLDCONF" | sed -n 's/^efidisk0: \([^:]*\):.*/\1/p')
  VMID=$(ask "VM ID for the upgraded VM (VM $UPGRADE stays, stopped)" "$NEXTID")
  if [ "$VMID" = "$UPGRADE" ] || ! id_free "$VMID"; then msg_err "VM ID $VMID is taken; pick a free one"; exit 1; fi
  STOR=$(ask "Target storage (VM disk)" "${OLDSTOR:-local-lvm}")
  RANDID=no; FIXVTLP=no; DUALNIC=no; [ -n "$NET1" ] && DUALNIC=yes
  yesno "Upgrade VM $UPGRADE (${NAME:-unnamed}) to a new image as VM $VMID?\nVM $UPGRADE is shut down and kept until VM $VMID is up." || exit 0
else
# ---------- gather settings ----------
VMID=$(ask "VM ID" "$NEXTID")
id_free "$VMID" || { msg_err "VM ID $VMID is taken (a VM or container has it); pick a free one"; exit 1; }
NAME=$(ask "VM name (hostname)" "vca-100")
CORES=$(ask "vCPU cores" "4")
RAM=$(ask "RAM (MB)   (>=8192 for the five VCPs)" "8192")
# storage + bridge menus from the host
STOR=$(ask "Target storage (VM disk)" "local-lvm")
BRIDGE=$(ask "LAN bridge" "vmbr0")
DUALNIC=no; yesno "Add a second NIC for an isolated AV-LAN plane?" && DUALNIC=yes
AVBRIDGE=""; [ "$DUALNIC" = yes ] && AVBRIDGE=$(ask "AV-LAN bridge (separate switch/VLAN)" "vmbr1")
RANDID=yes; yesno "Pin a random identity now and show its host serial (the admin password)?\n(No: the image makes its own on first boot.)" || RANDID=no
FIXVTLP=yes; yesno "Point deployed virtual panels (VTLP) at the local VCP so they come ONLINE\nin a browser / the Extron Control app with no physical panel? (Recommended.)" || FIXVTLP=no
NET0="virtio,bridge=$BRIDGE,firewall=0"; NET1=""; [ "$DUALNIC" = yes ] && NET1="virtio,bridge=$AVBRIDGE,firewall=0"
fi
# Default image source: $VCA_IMAGE_URL or ~/.vca_image_url if set (your own image, such as a
# presigned URL from scripts/r2-publish-image.sh), else the published image, which is checked
# against its own sha256 below. No secret lives in this script.
IMG_URL_BUILTIN="https://vca-images.rpaprocki.com/vca-bookworm-20261214-587e5a1.qcow2"
IMG_SHA_BUILTIN="511b4505281a7789b3e2adefb2e5fb27725b2668cca264063111d8278fe90b32"
IMG_URL_DEFAULT="${VCA_IMAGE_URL:-}"
[ -z "$IMG_URL_DEFAULT" ] && [ -f "$HOME/.vca_image_url" ] && IMG_URL_DEFAULT=$(cat "$HOME/.vca_image_url")
[ -z "$IMG_URL_DEFAULT" ] && IMG_URL_DEFAULT="$IMG_URL_BUILTIN"
if [ -z "$IMG_SRC" ]; then
  IMG_SRC=$(ask "Path or URL to the VCA image (.qcow2)" "$IMG_URL_DEFAULT")
fi

# ---------- fetch image ----------
WORK=$(mktemp -d /var/tmp/vca.XXXX); QCOW="$WORK/vca.qcow2"
# The work folder holds a full copy of the image (3.4 GB). Every exit removes it: a failed
# download, checksum, copy, mount, qm create or disk import, Ctrl-C; once the disk is imported it
# goes, before any --upgrade carry-over starts. The identity mount and the nbd device it sits on
# go first, so the removal never reaches into the image's own files.
NBD_DEV=""; MNT=""; NEW_MADE=0
work_cleanup(){
  if [ -n "$MNT" ] && mountpoint -q "$MNT" 2>/dev/null; then
    umount "$MNT" 2>/dev/null || { sleep 2; umount "$MNT" 2>/dev/null; } || msg_err "unmount $MNT yourself"
  fi
  if [ -n "$NBD_DEV" ]; then qemu-nbd -d "$NBD_DEV" >/dev/null 2>&1 || msg_err "detach $NBD_DEV yourself: qemu-nbd -d $NBD_DEV"; NBD_DEV=""; fi
  if [ -d "$WORK" ]; then rm -rf --one-file-system "$WORK" 2>/dev/null || msg_err "remove $WORK yourself"; fi
}
trap work_cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
if printf '%s' "$IMG_SRC" | grep -qE '^https?://'; then
  need curl curl
  msg_info "downloading image (curl)"
  curl -fSL --retry 3 --retry-delay 5 "$IMG_SRC" -o "$QCOW" || { msg_err "download failed"; exit 1; }
  msg_ok "downloaded"
  # integrity check: $VCA_IMAGE_SHA256, else the published image's own sha256 when that's the URL
  # (a leftover ~/.vca_image_url.sha256 from another image says nothing about it), else
  # ~/.vca_image_url.sha256 (a URL with none of these is not checked)
  SHA="${VCA_IMAGE_SHA256:-}"
  [ -z "$SHA" ] && [ "$IMG_SRC" = "$IMG_URL_BUILTIN" ] && SHA="$IMG_SHA_BUILTIN"
  [ -z "$SHA" ] && [ -f "$HOME/.vca_image_url.sha256" ] && SHA=$(cat "$HOME/.vca_image_url.sha256")
  if [ -n "$SHA" ]; then
    msg_info "verifying sha256"
    if echo "$SHA  $QCOW" | sha256sum -c - >/dev/null 2>&1; then msg_ok "checksum OK"; else msg_err "checksum MISMATCH"; exit 1; fi
  fi
else
  [ -f "$IMG_SRC" ] || { msg_err "image not found: $IMG_SRC"; exit 1; }
  cp --reflink=auto "$IMG_SRC" "$QCOW"
fi

# ---------- upgrade: stop the old VM ----------
if [ -n "$UPGRADE" ]; then
  # Until the new VM is up with the unit, any exit (an error under set -e, a failed carry-over,
  # Ctrl-C) goes through upgrade_undo: the work folder goes; a new VM this script made is stopped,
  # the old disk is taken out of it, and it is deleted (or kept, stopped, if you ask for a look
  # after a failed carry-over); the old VM gets its onboot back and is started if this script
  # stopped it. A VM under the new ID that this script didn't make (NEW_MADE=0) is never touched.
  OLD_STOPPED=0; ONBOOT_SET=0; UPGRADE_DONE=0; ASK_KEEP=0
  # The carry-over request: the new VM's SMBIOS SKU, and the old disk's serial while it's attached.
  NONCE="vcacarry$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n')"
  NEWUUID=$(cat /proc/sys/kernel/random/uuid)
  # carry_detach: take the old disk out of the new VM and check that no reference to it is left in
  # the VM's settings, applied or pending.
  carry_detach(){
    local conf
    python3 -I "$CARRY" detach "pve:$VMID" "$NONCE" >/dev/null 2>&1 || true
    # Both configs are read first: piped straight into grep -q under pipefail, the second qm
    # dies of SIGPIPE once grep has matched, and the failed pipeline reads as "no reference".
    conf=$({ qm config "$VMID" --current; qm config "$VMID"; } 2>/dev/null || true)
    if grep -qF -e "$OLDVOL" -e "serial=$NONCE" <<<"$conf"; then
      msg_err "VM $VMID still lists VM $UPGRADE's disk; take it out: qm set $VMID --delete scsi1"
      return 1
    fi
    msg_ok "VM $VMID holds no reference to VM $UPGRADE's disk"
  }
  upgrade_undo(){
    work_cleanup
    [ "$UPGRADE_DONE" = 1 ] && return 0
    if [ "$NEW_MADE" = 1 ] && qm status "$VMID" >/dev/null 2>&1; then
      qm stop "$VMID" >/dev/null 2>&1 || true
      # A VM that still lists the old disk isn't offered for keeping: the old VM starts again
      # below, and the two must never share that disk. Deleting the VM drops the reference, and
      # Proxmox never frees a volume that belongs to another VM.
      carry_detach || ASK_KEEP=0
      if [ "$ASK_KEEP" = 1 ] && yesno_no "The carry-over into VM $VMID did not complete.\n\nKeep VM $VMID, stopped, for a look? (No deletes it and its disk.)"; then
        msg_info "VM $VMID kept, stopped; it holds no working unit. Delete it with: qm destroy $VMID --purge"
      elif qm destroy "$VMID" --purge >/dev/null 2>&1; then msg_ok "VM $VMID deleted"
      else msg_err "delete VM $VMID yourself: qm destroy $VMID --purge"; fi
    fi
    [ "$ONBOOT_SET" = 1 ] && { qm set "$UPGRADE" --onboot "$ONBOOT_OLD" >/dev/null 2>&1 || true; }
    if [ "$OLD_STOPPED" = 1 ] && [ "$(vm_state "$UPGRADE")" = stopped ]; then
      if qm start "$UPGRADE" >/dev/null 2>&1; then msg_ok "VM $UPGRADE started again; it runs the unit as before"; else msg_err "start VM $UPGRADE yourself: qm start $UPGRADE"; fi
    fi
  }
  trap upgrade_undo EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  if [ "$(vm_state "$UPGRADE")" != stopped ]; then
    msg_info "shutting VM $UPGRADE down (up to 5 minutes)"
    OLD_STOPPED=1
    qm shutdown "$UPGRADE" --timeout 300 >/dev/null 2>&1 || true
    [ "$(vm_state "$UPGRADE")" = stopped ] || { msg_err "VM $UPGRADE did not shut down. Stop it, then run this again."; exit 1; }
  fi
  ONBOOT_SET=1
  qm set "$UPGRADE" --onboot 0 >/dev/null
  msg_ok "VM $UPGRADE stopped (onboot off; its disk is only read from here on)"
fi

# ---------- (optional) pre-boot rootfs injection: identity + VTLP controller address ----------
if [ "$RANDID" = yes ] || [ "$FIXVTLP" = yes ]; then
  need qemu-nbd qemu-utils; modprobe nbd max_part=8 2>/dev/null || true
  ND=/dev/nbd11; qemu-nbd -d "$ND" 2>/dev/null || true
  qemu-nbd -c "$ND" --format=qcow2 "$QCOW"
  NBD_DEV=$ND
  sleep 1; partprobe "$ND" 2>/dev/null || true
  MNT="$WORK/mnt"; mkdir -p "$MNT"
  # root = the partition labelled vca-root, else the one that holds /opt/extron_config (the
  # 2.0.0 image's root). Only $ND's own partitions: a label lookup across the host
  # could pick another VM's disk (a zvol, a second nbd) and write into it.
  ROOTDEV=$(lsblk -nrpo NAME,LABEL "$ND" 2>/dev/null | awk '$2 == "vca-root" {print $1; exit}')
  if [ -z "$ROOTDEV" ]; then
    for p in "$ND"p*; do
      mount -o ro "$p" "$MNT" 2>/dev/null || continue
      [ -d "$MNT/opt/extron_config" ] && ROOTDEV=$p
      umount "$MNT"
      [ -n "$ROOTDEV" ] && break
    done
  fi
  [ -n "$ROOTDEV" ] || { msg_err "no VCA root filesystem in the image"; exit 1; }
  mount "$ROOTDEV" "$MNT"

  if [ "$RANDID" = yes ]; then
    msg_info "randomizing VCA identity (unique serials; VCP MACs on Extron's OUI, from each serial)"
    python3 -I - "$MNT" <<'PY'
import sys,os,json,secrets,hashlib
root=sys.argv[1]; CS="23456789ACDEFHJKLMNPQRTUVWXY"
ser=lambda n=7:"".join(secrets.choice(CS) for _ in range(n))
# host MAC: a stand-in; an image whose first boot keeps a pinned identity takes the VM NIC's MAC
mac=lambda:"02:"+":".join("%02x"%secrets.randbelow(256) for _ in range(5))
# VCP MACs as the image's own first boot makes them: Extron's OUI, then md5(serial)[:6]
oui=lambda s:"00:05:a6:"+":".join(hashlib.md5(s.encode()).hexdigest()[i:i+2] for i in (0,2,4))
us,um=set(),set()
def uq(g,s):
  while True:
    v=g();
    if v not in s: s.add(v); return v
def vcp():
  while True:
    s=uq(ser,us); m=oui(s)
    if m not in um: um.add(m); return {"ethaddr":m,"unitser":s}
d=os.path.join(root,"opt/extron_config")
json.dump({"unitassy":"60-1963-01","ethaddr":mac(),"unitser":uq(ser,us)}, open(os.path.join(d,"vca_config.json"),"w"))
json.dump({"unitassy":"60-1838-01","container_array":[vcp() for _ in range(50)]}, open(os.path.join(d,"mac_pool.json"),"w"))
open(os.path.join(d,".personalized"),"w").close()
print("new host serial:", json.load(open(os.path.join(d,"vca_config.json")))["unitser"])
PY
    # pin it: the packaged image ships armed to self-randomize on first boot. If it is armed and
    # its firstboot knows the .keep-identity marker, leave it armed and add the marker: first
    # boot keeps the identity written above and still gives this VM its own keys and passwords.
    # An older firstboot would overwrite the identity, so there disarm instead (its keys stay as
    # built). An unarmed image gets no marker: nothing would consume it, and a later re-arm
    # would then keep this identity instead of making a new one.
    if [ -f "$MNT/opt/extron_config/.randomize-on-boot" ] &&
       grep -qsF -- '.keep-identity' "$MNT/usr/local/sbin/vca-firstboot.sh"; then
      : > "$MNT/opt/extron_config/.keep-identity"
      PIN_NOTE="pinned now; first boot keeps it, takes the host MAC from the VM's NIC and makes new keys and passwords"
    else
      rm -f "$MNT/opt/extron_config/.randomize-on-boot"
      PIN_NOTE="pinned now"
    fi
    msg_ok "identity randomized ($PIN_NOTE)"
  fi

  if [ "$FIXVTLP" = yes ]; then
    # A GUI-Designer project bakes in the processor's design-time IP; vtlp_ws_server dials the host
    # BY that address, so on a differently-addressed VCP the panel can't bridge -> "offline". For a
    # self-hosted VTLP the host is local, so 127.0.0.1 is correct and network-independent.
    msg_info "pointing deployed VTLP panels at the local VCP (so they come online, no physical panel)"
    python3 -I - "$MNT" 127.0.0.1 <<'PY'
import sys,os,json,glob
root=sys.argv[1].rstrip("/"); target=sys.argv[2]
def fix(p):
    try:
        with open(p) as f: d=json.load(f)
    except Exception: return False
    if not isinstance(d,dict): return False
    ch=False
    for k in ("Controller","TLP"):
        v=d.get(k)
        if isinstance(v,dict) and "Address" in v and v["Address"]!=target:
            v["Address"]=target; ch=True
    if ch:
        with open(p,"w") as f: json.dump(d,f)
    return ch
bases=["/var/VCP*/var/nortxe","/var/.myroot/VCP*projc/var/nortxe","/var/.myroot/host/VCP*projc/backup/nortxe"]
pats=[b+"/"+g+"/web/vtlp/*/resources/uiinterface/config.json" for b in bases for g in ("gve",".gve")]
seen=set(); n=0
for pat in pats:
    for p in glob.glob(root+pat):
        rp=os.path.realpath(p)
        if rp in seen: continue
        seen.add(rp)
        if fix(p): n+=1
print("VTLP controller addr -> %s on %d config(s)" % (target,n))
PY
    msg_ok "VTLP panels point at local VCP (online in a browser / Extron Control app)"
  fi

  umount "$MNT"; MNT=""
  qemu-nbd -d "$ND"; NBD_DEV=""
fi

# ---------- create VM ----------
msg_info "creating VM $VMID ($NAME)"
NETS=(--net0 "$NET0"); [ -n "$NET1" ] && NETS+=(--net1 "$NET1")
SMBIOS=(); [ -n "$UPGRADE" ] && SMBIOS=(--smbios1 "uuid=$NEWUUID,sku=$NONCE")
qm create "$VMID" --name "$NAME" --memory "$RAM" --cores "$CORES" --cpu host \
  --machine q35 --bios ovmf --efidisk0 "$STOR:1,efitype=4m,pre-enrolled-keys=0" \
  --scsihw virtio-scsi-single \
  "${NETS[@]}" "${SMBIOS[@]}" --serial0 socket \
  --ostype l26 --onboot 0 --tablet 0 >/dev/null
# Only once qm create has made it: if the ID was taken meanwhile (it was checked before the
# download), qm create fails and the VM under that ID isn't this script's to delete.
NEW_MADE=1
msg_ok "VM shell created"

msg_info "importing disk into $STOR"
qm importdisk "$VMID" "$QCOW" "$STOR" >/dev/null 2>&1
DISK=$(qm config "$VMID" | awk -F': ' '/unused0/{print $2; exit}')
[ -n "$DISK" ] || { msg_err "import failed"; exit 1; }
qm set "$VMID" --scsi0 "${DISK},discard=on,ssd=1" >/dev/null
qm set "$VMID" --boot order=scsi0 >/dev/null
msg_ok "disk attached"

work_cleanup

if [ -n "$UPGRADE" ]; then
  msg_info "starting VM $VMID; its first boot reads VM $UPGRADE's disk and restores the unit (watching its serial console)"
  qm start "$VMID" >/dev/null
  QPID=$(cat "/var/run/qemu-server/$VMID.pid" 2>/dev/null || true)
  rc=0
  python3 -I "$CARRY" wait "unix:/var/run/qemu-server/$VMID.serial0" "${VCA_CARRY_TIMEOUT:-1800}" ${QPID:+"$QPID"} \
    --carry "pve:$VMID" "$OLDVOL" "$NONCE" || rc=$?
  if [ "$rc" = 0 ] || [ "$rc" = 3 ]; then
    UPGRADE_DONE=1
    DETACHED=1; carry_detach || DETACHED=0
    # The request leaves the VM's settings at its next cold start. Its first boot is done, so a
    # reboot before then ignores it.
    qm set "$VMID" --smbios1 "uuid=$NEWUUID" >/dev/null
    qm set "$VMID" --onboot "$ONBOOT_OLD" >/dev/null
    msg_ok "VM $VMID runs the unit from VM $UPGRADE"
    echo "  VM $UPGRADE is stopped and kept (onboot off). Check the new unit first: web UI, programs, licenses."
    if [ "$DETACHED" = 0 ]; then
      echo "  Before you start or delete VM $UPGRADE: shut VM $VMID down, then: qm set $VMID --delete scsi1"
      exit 1
    fi
    if yesno_no "VM $VMID is up and the carry-over worked.\n\nDelete VM $UPGRADE and its disk now? (No keeps it; delete it later with: qm destroy $UPGRADE --purge)"; then
      qm destroy "$UPGRADE" --purge >/dev/null && msg_ok "VM $UPGRADE deleted"
    else
      echo "  Kept VM $UPGRADE. Once you're happy with VM $VMID: qm destroy $UPGRADE --purge"
    fi
    exit 0
  fi
  case "$rc" in
    1) why="the new VM's first boot reported the failure above" ;;
    2) why="no carry-over result on VM $VMID's console in time" ;;
    4) why="VM $VMID stopped before its first boot finished" ;;
    5) why="VM $UPGRADE's disk could not be attached to VM $VMID" ;;
    6) why="the new image never asked for the old disk, so it doesn't take a carry-over (the 1.0.0 image doesn't)" ;;
    *) why="the console watch ended with code $rc" ;;
  esac
  msg_err "the carry-over did not complete: $why"
  echo "  Nothing was written to VM $UPGRADE's disk. Fix the cause and run this again."
  ASK_KEEP=1
  exit 1
fi

cat <<EOF

$(msg_ok "VCA $VMID ready")
  Start it:        qm start $VMID
  Console/serial:  qm terminal $VMID   (serial0 is wired)   or the noVNC console
  Web UI:          https://<vm-ip>/   user admin, password = the host serial$([ "$RANDID" = yes ] && echo " (printed above)")
                   Each VCP's web UI: admin and extron, the factory default, as on a
                   stock VCA. Extron device discovery (as Toolbelt runs it) lists the
                   unit's and every VCP's serial, and the unit's is the host password.
                   Before the unit joins a shared LAN, set the host's admin and user
                   passwords (Settings > Passwords). As on stock, a VCP's admin
                   password can't be changed in the web UI, so keep the unit on a
                   trusted network.
  Console:         root logs in there with the host serial. Limit who can open it,
                   or log in once and run passwd.
  SSH:             port 22 takes keys only, and no key is installed for it: no SSH shell

IMPORTANT networking:
  Each VCP presents its own MAC on $BRIDGE via macvlan. Ensure that bridge/NIC does NOT
  filter guest MACs: in Proxmox, leave the NIC firewall OFF (set above) and do not enable
  MAC filtering. On the physical uplink switch, the port must accept multiple MACs.
$([ "$DUALNIC" = yes ] && echo "  AV-LAN: NIC2 is on $AVBRIDGE. Put that bridge on an isolated switch/VLAN.
  The VCPs are set up for one NIC; a VM with a second NIC hasn't been tested.")
$([ "$RANDID" = yes ] && echo "  Identity: ${PIN_NOTE:-pinned now}. Unique serials; VCP MACs on Extron's OUI (00:05:A6), derived from each serial." || echo "  Identity: made by the image's first boot: unique serials, VCP MACs on Extron's OUI, the host MAC from the VM's NIC.")
$([ "$FIXVTLP" = yes ] && echo "  Virtual UI: deployed panels point at the local VCP. Open https://<vcp-ip>/web/vtlp/<id>/ (admin login) or the Extron Control app; no physical panel needed." || echo "  Virtual UI: project controller addresses left as-is. A panel may show 'offline' if the project's controller IP != this VCP (re-run with VTLP fix).")

  Each deployment runs 5 VCPs, as a stock VCA 100 does, with a unique auto-generated identity.
EOF
