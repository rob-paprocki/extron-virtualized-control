#!/usr/bin/env bash
# fetch-vca-image.sh -- pull the VCA qcow2 with a plain curl, and (optionally) convert it to
# another hypervisor's disk format. With no settings it fetches the published 2.0.0 image and
# checks its built-in sha256. No secret is baked in: to host your own image, point it at a
# private R2 presigned link minted by scripts/r2-publish-image.sh.
#
#   ./vm/fetch-vca-image.sh                       # -> vca-bookworm-20261214-587e5a1.qcow2
#   ./vm/fetch-vca-image.sh --out /path/img.qcow2 # custom output path
#   ./vm/fetch-vca-image.sh --convert vmdk        # fetch + make <img>.vmdk (VMware)
#   ./vm/fetch-vca-image.sh --convert raw         # fetch + make <img>.raw  (TrueNAS zvol)
#   ./vm/fetch-vca-image.sh --convert vhdx        # fetch + make <img>.vhdx (Hyper-V)
#   ./vm/fetch-vca-image.sh --force               # replace a changed file at the output path
#   # upgrade: fetch a fresh image and carry the unit on old.qcow2 (VM powered off) into it:
#   ./vm/fetch-vca-image.sh --out new.qcow2 --carry-from old.qcow2 [--convert vmdk]
#   # to a remote target over ssh (URL + checksum travel as env, not baked in):
#   VCA_IMAGE_URL="$(cat ~/.vca_image_url)" VCA_IMAGE_SHA256="$(cat ~/.vca_image_url.sha256)" \
#     ssh target 'bash -s' < vm/fetch-vca-image.sh
#
# URL     (first found): $VCA_IMAGE_URL, else ~/.vca_image_url, else the published 2.0.0 image
# sha256  (first found): $VCA_IMAGE_SHA256, else the published image's own when that's the URL,
#         else ~/.vca_image_url.sha256. A URL with none of these isn't checked.
#
# It never replaces a file. An image already at the output path that matches the sha256 is kept
# and not downloaded again; any other file there (a unit's disk that has booted, or one there's
# no sha256 for) stops the script, unless --force replaces it once the new download checks out.
# A --convert output already there is kept if it holds the same disk as the image, and refused
# otherwise, the same way. Downloads and conversions go to <name>.part first and take the real
# name only when they're complete (and, for a download, verified).
#
# --carry-from runs scripts/vca-carryover.sh upgrade on the fetched image (so it needs the repo
# checkout, not the ssh pipe above): the old disk is only read, and the image must take a
# carry-over, as the default 2.0.0 image does.
# vca-carryover.sh needs scripts/vca-firstboot/vca-carryover.py from the same checkout. It
# refuses an --out that already exists, with or without --force. With --convert, the carry goes
# into the qcow2 before it is converted, and the qcow2 is deleted after, so the bundle is on one
# disk only. The new VM's first boot restores the unit and deletes the bundle; give it the old
# VM's NIC MAC, and keep the old disk until the new unit is up (scripts/vca-carryover.sh
# wait/result tell you the outcome).
# This path needs guestfish, because it writes the bundle into a disk for another hypervisor.
# On QEMU and Proxmox VE, vm/run-vca-lan.sh --carry-from and scripts/vca-proxmox.sh --upgrade
# need no disk tools: the new image reads the old disk itself at its first boot.
set -euo pipefail

OUT=vca-bookworm-20261214-587e5a1.qcow2
CONVERT=""
CARRY_FROM=""
FORCE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --out)     OUT=$2; shift 2;;
    --convert) CONVERT=$2; shift 2;;
    --carry-from) CARRY_FROM=$2; shift 2;;
    --force)   FORCE=1; shift;;
    -h|--help) awk 'NR > 1 { if (!/^#/) exit; sub(/^# ?/, ""); print }' "$0"; exit 0;;  # the header comment
    --*)       echo "unknown option: $1"; exit 1;;
    *)         OUT=$1; shift;;   # legacy positional output path
  esac
done
case "$CONVERT" in ""|vmdk|raw|vhdx) ;; *) echo "unknown --convert format: $CONVERT (vmdk|raw|vhdx)"; exit 1;; esac
CONV=""
[ -z "$CONVERT" ] || CONV=${OUT%.qcow2}.$CONVERT

# Unfinished files (<name>.part) go on any exit; a finished one has been renamed by then.
PART=""; CPART=""
cleanup() { if [ -n "$PART" ]; then rm -f "$PART"; fi; if [ -n "$CPART" ]; then rm -f "$CPART"; fi; }
trap cleanup EXIT

# Public image (default). Override with $VCA_IMAGE_URL or ~/.vca_image_url (e.g. a private
# presigned URL) if you host your own.
if [ -n "$CARRY_FROM" ]; then
  CARRY="$(cd "$(dirname "$0")" 2>/dev/null && pwd)/../scripts/vca-carryover.sh"
  [ -x "$CARRY" ] || { echo "--carry-from needs scripts/vca-carryover.sh from the repo checkout"; exit 1; }
  # vca-carryover.sh stops without its helper; find out before the download, not after
  [ -f "${CARRY%/*}/vca-firstboot/vca-carryover.py" ] ||
    { echo "--carry-from needs scripts/vca-firstboot/vca-carryover.py from the repo checkout"; exit 1; }
  [ -f "$CARRY_FROM" ] || [ -b "$CARRY_FROM" ] || { echo "no old disk at $CARRY_FROM"; exit 1; }
  [ ! -e "$OUT" ] || { echo "$OUT exists; --carry-from needs a fresh download (pick another --out)"; exit 1; }
  if [ -n "$CONV" ] && [ -e "$CONV" ]; then echo "$CONV exists; not overwriting it"; exit 1; fi
fi

DEFAULT_URL="https://vca-images.rpaprocki.com/vca-bookworm-20261214-587e5a1.qcow2"
DEFAULT_SHA="511b4505281a7789b3e2adefb2e5fb27725b2668cca264063111d8278fe90b32"
URL=${VCA_IMAGE_URL:-}
[ -z "$URL" ] && [ -f "$HOME/.vca_image_url" ] && URL=$(cat "$HOME/.vca_image_url")
[ -z "$URL" ] && URL="$DEFAULT_URL"

SHA=${VCA_IMAGE_SHA256:-}
# The published image has its own checksum; a ~/.vca_image_url.sha256 left over from another
# image says nothing about it. Any other URL is checked against that file if there is one.
[ -z "$SHA" ] && [ "$URL" = "$DEFAULT_URL" ] && SHA="$DEFAULT_SHA"
[ -z "$SHA" ] && [ -f "$HOME/.vca_image_url.sha256" ] && SHA=$(cat "$HOME/.vca_image_url.sha256")
SHA=$(printf '%s\n' "$SHA" | awk 'NR == 1 { print tolower($1) }')
if [ -n "$SHA" ] && ! [[ "$SHA" =~ ^[0-9a-f]{64}$ ]]; then
  echo "the sha256 to check against isn't a sha256 (64 hex digits): $SHA"; exit 1
fi
sha_of() { sha256sum "$1" | cut -d' ' -f1; }

# An image already at $OUT: keep it if it's the expected one, else stop (or, with --force,
# replace it once the new download checks out).
FETCH=1
if [ -e "$OUT" ]; then
  [ -f "$OUT" ] || { echo "$OUT exists and isn't a regular file; not touching it"; exit 1; }
  if [ -n "$SHA" ] && [ "$(sha_of "$OUT")" = "$SHA" ]; then
    echo ">>> $OUT is already here and matches the expected sha256; not downloading it again"
    FETCH=0
  elif [ "$FORCE" = 1 ]; then
    echo ">>> $OUT exists and isn't the expected image; --force: it is replaced once the download checks out"
  else
    if [ -n "$SHA" ]; then why="its sha256 isn't the expected image's"; else why="there's no sha256 to check it against"; fi
    echo "$OUT exists and $why. It may be a unit's disk that has booted, so it isn't replaced."
    echo "Fetch to a new file with --out <name>, or add --force to replace it."
    exit 1
  fi
fi
# A converted disk already there is compared with the image after the download; without the
# image there's nothing to compare it with, so refuse before downloading.
if [ -n "$CONV" ] && [ -e "$CONV" ] && [ "$FORCE" != 1 ]; then
  [ -f "$CONV" ] || { echo "$CONV exists and isn't a regular file; not touching it"; exit 1; }
  if [ "$FETCH" = 1 ]; then
    echo "$CONV exists, and there's no checked $OUT to compare it with. It may be a unit's disk, so it isn't replaced."
    echo "Fetch to a new file with --out <name>, or add --force to replace it."
    exit 1
  fi
fi

if [ "$FETCH" = 1 ]; then
  PART="$OUT.part"
  echo ">>> fetching image -> $OUT"
  curl -fSL --retry 3 --retry-delay 5 "$URL" -o "$PART"
  if [ -n "$SHA" ]; then
    echo ">>> verifying sha256"
    if [ "$(sha_of "$PART")" = "$SHA" ]; then
      echo "$OUT: OK"
    else
      echo "$OUT: FAILED"; echo "CHECKSUM MISMATCH"; exit 1
    fi
  else
    echo "(no sha256 provided; skipping integrity check)"
  fi
  mv -f "$PART" "$OUT"
  PART=""
fi

if [ -n "$CARRY_FROM" ]; then
  # Carry into the downloaded qcow2 first: a converted vmdk (streamOptimized) can't be written in
  # place. The qcow2 then holds the bundle, so it goes once it is converted, or on any failure.
  echo ">>> carrying the unit on $CARRY_FROM over to $OUT"
  if ! "$CARRY" upgrade "$CARRY_FROM" "$OUT"; then
    rm -f "$OUT"
    echo "carry-over not done; $CARRY_FROM was not changed, and $OUT was deleted"
    exit 1
  fi
fi
if [ -n "$CONVERT" ]; then
  command -v qemu-img >/dev/null || { echo "need qemu-img (install qemu-utils) to --convert"; [ -z "$CARRY_FROM" ] || rm -f "$OUT"; exit 1; }
  case "$CONVERT" in
    vmdk) what="VMware";        set -- -O vmdk -o subformat=streamOptimized;;
    raw)  what="TrueNAS/bhyve"; set -- -O raw;;
    vhdx) what="Hyper-V";       set -- -O vhdx;;
  esac
  if [ -e "$CONV" ] && [ "$FORCE" != 1 ]; then
    # Only reached with a checked $OUT that was already here (see above).
    if qemu-img compare -q -U -f qcow2 -F "$CONVERT" "$OUT" "$CONV" >/dev/null 2>&1; then
      echo ">>> $CONV is already here and holds the same disk as $OUT; not converting again"
      echo ">>> done: $OUT (+ $CONV)"
      exit 0
    fi
    echo "$CONV exists and doesn't hold the same disk as $OUT. It may be a unit's disk, so it isn't replaced."
    echo "Convert to a new file (fetch with --out <name>), or add --force to replace it."
    exit 1
  fi
  echo ">>> converting -> $CONV ($what)"
  CPART="$CONV.part"
  if ! qemu-img convert -p "$@" "$OUT" "$CPART"; then
    if [ -n "$CARRY_FROM" ]; then rm -f "$OUT"; echo "conversion failed; deleted $OUT (it held the carried unit)"; fi
    exit 1
  fi
  mv -f "$CPART" "$CONV"
  CPART=""
  echo ">>> converted: $CONV"
fi
if [ -n "$CARRY_FROM" ]; then
  NEW=$OUT
  if [ -n "$CONVERT" ]; then rm -f "$OUT"; NEW=$CONV; echo ">>> deleted $OUT (only $NEW holds the carried unit)"; fi
  echo ">>> done: $NEW. Boot it with the old VM's NIC MAC; keep the old disk until the new unit is up."
  exit 0
fi
echo ">>> done: $OUT${CONV:+ (+ $CONV)}"
