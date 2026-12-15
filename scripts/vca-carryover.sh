#!/usr/bin/env bash
# vca-carryover.sh — carry a VCA over to a newer image, offline, on the host that holds the disks.
#
#   scripts/vca-carryover.sh upgrade <old-disk> <new-disk>     # both VMs off: the whole carry, below
#   scripts/vca-carryover.sh preflight <new-disk>              # can this image take a carry-over?
#   scripts/vca-carryover.sh wait    <serial-log|unix:socket> [seconds [qemu-pid]]
#   scripts/vca-carryover.sh result  <new-disk>                # VM off: firstboot's carry-over record
#   scripts/vca-carryover.sh scrub   <new-disk>                # VM off: delete a bundle left on it
#   scripts/vca-carryover.sh save    <old-disk> <bundle.tgz>   # the two halves of upgrade, by hand
#   scripts/vca-carryover.sh inject  <bundle.tgz> <new-disk>
#   scripts/vca-carryover.sh check   <bundle.tgz>
#
# An upgrade here is an image swap. Stock's upgrade runs in place and keeps the accounts, licenses,
# hostname, settings and VCP projects (upgrade.sh, pre/postinstall-vcp.sh), so this carries the
# same items from the old disk to the new one; scripts/vca-firstboot/vca-carryover.py says what
# goes in a bundle and how each item comes back.
#
# upgrade checks first and changes nothing if a check fails: the two disks are different files,
# neither is in use, the new one is a fresh image (never booted) that has vca-carryover.py, and
# both hold the same model. Then it saves the old unit into a bundle in a private temporary
# folder, injects it into the new disk and deletes it, on failure too. The old disk is only read;
# keep it until the new VM is up and its carry-over worked. Boot the new disk with the old VM's
# NIC MAC (the host MAC follows the NIC). vm/fetch-vca-image.sh --carry-from uses this, for a
# hypervisor it can't drive. vm/run-vca-lan.sh --carry-from and scripts/vca-proxmox.sh --upgrade
# don't: they need no disk tools on the host, because the new image's first boot reads the old
# disk itself (vca-carryover.py fetch) while they attach it read-only.
#
# save runs vca-carryover.py inside the old image, under guestfish, on a throwaway overlay: the old
# disk itself is only read, and it works on images made before this tool existed. inject hands the
# bundle to the new image's own vca-carryover.py (`stage`): it checks the bundle against the image,
# puts it at /opt/extron_config/carryover.tgz (root-only) and arms firstboot, which restores it at
# the VM's next boot, before any service starts, prints one result line on the console, and
# deletes the bundle (it keeps it as carryover.tgz.failed when an item could not be restored).
#
# wait follows the new VM's serial console until that line, and after an ok, the login prompt:
# exit 0 ok and up, 1 failed, 2 no result in time (default 1800 s), 3 ok but no login prompt in
# time. result and scrub read and clean a powered-off disk: the record (item names and counts),
# and any bundle, failed bundle or unpacked copy left on it.
#
# A bundle holds the unit's password hashes, private keys, licenses and settings. It is written
# 0600; keep it that way, and delete it once the new VM is up. Needs qemu-img and guestfish
# (libguestfs-tools), rootless with LIBGUESTFS_BACKEND=direct.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
TOOL="$HERE/vca-firstboot/vca-carryover.py"
export LIBGUESTFS_BACKEND="${LIBGUESTFS_BACKEND:-direct}"
CFG=/opt/extron_config

WORK=""
cleanup() { if [ -n "$WORK" ]; then rm -rf "$WORK"; fi; }
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
die() { echo "vca-carryover: $*" >&2; exit 1; }
usage() { sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
need() { for c in "$@"; do command -v "$c" >/dev/null 2>&1 || die "needs $c"; done; }
# work: a private folder for this run, removed on exit (bundles and overlays live in it).
work() {
    if [ -z "$WORK" ]; then
        WORK=$(mktemp -d)
        chmod 700 "$WORK"
    fi
}
[ -f "$TOOL" ] || die "no $TOOL next to this script (run it from a checkout of the repo)"

# not_running <disk>: qemu holds a write lock on a disk it runs, and qemu-img info can't take its
# shared lock then.
not_running() {
    qemu-img info "$1" >/dev/null 2>&1 || die "$1 is in use or unreadable (power its VM off first)"
}

fmt_of() { qemu-img info --output=json "$1" | python3 -I -c 'import json,sys; print(json.load(sys.stdin)["format"])'; }

# gf_ro <disk> <guestfish command...>: one read-only guestfish command on a disk; stdout only.
# Callers run `work` first: gf_ro runs in command substitutions, whose folder would be lost.
gf_ro() {
    local disk=$1; shift
    guestfish --ro --format="$(fmt_of "$disk")" -a "$disk" -i "$@" 2>"$WORK/gf.err"
}

# model_of <disk>: the unit's model (unitassy) from its identity; nothing else is printed.
model_of() {
    gf_ro "$1" cat "$CFG/vca_config.json" | python3 -I -c 'import json,sys; print(json.load(sys.stdin)["unitassy"])' 2>/dev/null
}

has_tool() { [ "$(gf_ro "$1" is-file /usr/local/sbin/vca-carryover.py)" = true ]; }

save() {
    local disk=$1 out=$2 fmt
    need qemu-img guestfish python3
    [ -f "$disk" ] || [ -b "$disk" ] || die "no disk at $disk"
    [ ! -e "$out" ] || die "$out exists; not overwriting it"
    not_running "$disk"
    fmt=$(fmt_of "$disk")
    work
    local tmp
    tmp=$(mktemp -d "$WORK/save.XXXXXX")
    qemu-img create -q -f qcow2 -b "$(readlink -f "$disk")" -F "$fmt" "$tmp/overlay.qcow2"
    guestfish --rw --format=qcow2 -a "$tmp/overlay.qcow2" -i <<EOF >"$tmp/gf.out" 2>&1 || { cat "$tmp/gf.out" >&2; die "guestfish could not save from $disk"; }
upload "$TOOL" /var/tmp/.vca-carryover.py
sh "/usr/bin/python3 -I /var/tmp/.vca-carryover.py save /var/tmp/.vca-carryover.tgz"
download /var/tmp/.vca-carryover.tgz "$tmp/bundle.tgz"
EOF
    (umask 077; cp "$tmp/bundle.tgz" "$out.part")
    chmod 600 "$out.part"
    rm -rf "$tmp"
    python3 -I "$TOOL" check "$out.part" >/dev/null || { rm -f "$out.part"; die "the saved bundle doesn't check out"; }
    mv "$out.part" "$out"
    echo "saved $(python3 -I "$TOOL" check "$out") -> $out (mode 0600)"
}

inject() {
    local bundle=$1 disk=$2 out fmt
    need qemu-img guestfish python3
    work
    [ -f "$disk" ] || [ -b "$disk" ] || die "no disk at $disk"
    python3 -I "$TOOL" check "$bundle" >/dev/null || die "bundle refused"
    not_running "$disk"
    fmt=$(fmt_of "$disk")
    has_tool "$disk" ||
        die "$disk has no vca-carryover.py, so its firstboot can't apply a bundle (use an image with carry-over support, such as the 2.0.0 image)"
    out=$(guestfish --rw --format="$fmt" -a "$disk" -i <<EOF 2>&1
upload "$bundle" /var/tmp/.vca-carryover-in.tgz
sh "/usr/bin/python3 -I /usr/local/sbin/vca-carryover.py stage /var/tmp/.vca-carryover-in.tgz 2>&1; rc=\$?; rm -f /var/tmp/.vca-carryover-in.tgz; echo stage-rc=\$rc"
EOF
) || { printf '%s\n' "$out" >&2; (scrub "$disk") >/dev/null 2>&1 || true; die "guestfish could not inject into $disk"; }
    printf '%s\n' "$out" | grep -qx 'stage-rc=0' || { printf '%s\n' "$out" >&2; die "the image refused the bundle"; }
    printf '%s\n' "$out" | grep -E '^(ok|staged) ' || true
    echo "injected into $disk: its next boot restores the bundle"
}

# preflight <new-disk>: can this disk take a carry-over? Not in use, has the tool, never booted,
# and holds a readable identity; prints its model. Nothing is written.
preflight() {
    local new=$1 mn
    need qemu-img guestfish python3
    work
    [ -f "$new" ] || [ -b "$new" ] || die "no new disk at $new"
    not_running "$new"
    has_tool "$new" ||
        die "$new has no vca-carryover.py, so it can't take a carry-over (use an image with carry-over support, such as the 2.0.0 image)"
    [ "$(gf_ro "$new" is-file "$CFG/.personalized")" = false ] ||
        die "$new has been booted before (it is a unit of its own); carry into a fresh image"
    mn=$(model_of "$new") || die "$new holds no readable VCA identity"
    [ -n "$mn" ] || die "$new holds no readable VCA identity"
    echo "$new can take a carry-over: a fresh $mn image"
}

upgrade() {
    local old=$1 new=$2 mo mn
    need qemu-img guestfish python3
    work
    [ -f "$old" ] || [ -b "$old" ] || die "no old disk at $old"
    [ "$(readlink -f "$old")" != "$(readlink -f "$new")" ] || die "the old and the new disk are the same file"
    not_running "$old"
    preflight "$new" >/dev/null
    mo=$(model_of "$old") || die "$old holds no readable VCA identity"
    mn=$(model_of "$new") || die "$new holds no readable VCA identity"
    if [ -z "$mo" ] || [ "$mo" != "$mn" ]; then
        die "refusing to carry a ${mo:-?} over to a ${mn:-?} image: different models"
    fi
    echo "checks passed: both disks are a $mo, the new image takes a carry-over"
    work
    save "$old" "$WORK/unit-carryover.tgz"
    inject "$WORK/unit-carryover.tgz" "$new"
    rm -f "$WORK/unit-carryover.tgz"
    echo "carried over: the bundle is inside $new only; the old disk was only read. Boot the new disk"
    echo "with the old VM's NIC MAC and keep the old disk until the new VM is up and its carry-over worked."
}

result() {
    local disk=$1 rec left
    need qemu-img guestfish python3
    work
    not_running "$disk"
    rec=$(gf_ro "$disk" cat "$CFG/carryover-result.json" || true)
    if [ -n "$rec" ]; then
        printf '%s' "$rec" | python3 -I "$TOOL" report - || true
    else
        echo "record: none on $disk (firstboot has not restored a bundle there)"
    fi
    left=""
    for f in carryover.tgz carryover.tgz.failed; do
        [ "$(gf_ro "$disk" is-file "$CFG/$f")" = true ] && left="$left $f"
    done
    [ -n "$(gf_ro "$disk" glob-expand '/var/tmp/vca-carryover.*')" ] && left="$left unpacked-copy"
    if [ -n "$left" ]; then echo "still on the disk:$left (vca-carryover.sh scrub removes them)"; else echo "no bundle left on the disk"; fi
}

scrub() {
    local disk=$1 fmt
    need qemu-img guestfish
    not_running "$disk"
    fmt=$(fmt_of "$disk")
    guestfish --rw --format="$fmt" -a "$disk" -i <<EOF >/dev/null 2>&1 || die "guestfish could not open $disk"
rm-f $CFG/carryover.tgz
rm-f $CFG/carryover.tgz.failed
glob rm-rf /var/tmp/vca-carryover.*
glob rm-f /var/tmp/.vca-carryover-in.tgz
EOF
    echo "scrubbed $disk: no carry-over bundle left on it (the record stays)"
}

[ $# -ge 2 ] || usage
case "$1" in
    upgrade) [ $# -eq 3 ] || usage; upgrade "$2" "$3" ;;
    preflight) [ $# -eq 2 ] || usage; preflight "$2" ;;
    wait)    case $# in 2|3|4) ;; *) usage;; esac; need python3; shift; exec python3 -I "$TOOL" wait "$@" ;;
    result)  [ $# -eq 2 ] || usage; result "$2" ;;
    scrub)   [ $# -eq 2 ] || usage; scrub "$2" ;;
    save)    [ $# -eq 3 ] || usage; save "$2" "$3" ;;
    inject)  [ $# -eq 3 ] || usage; inject "$2" "$3" ;;
    check)   [ $# -eq 2 ] || usage; python3 -I "$TOOL" check "$2" ;;
    *) usage ;;
esac
