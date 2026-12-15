#!/usr/bin/env bash
# r2-publish-image.sh -- upload the VCA qcow2 to a PRIVATE Cloudflare R2 bucket and
# mint a presigned GET URL for the fetch script. Run on a trusted box (your creds).
#
#   cp scripts/r2-creds.example ~/.r2_creds   # fill in, chmod 600
#   ./scripts/r2-publish-image.sh [--dry-run] [--force] /path/to/vca.qcow2 [url_ttl_seconds]
#
# Only sealed images go out: <image>.seal.json, with the image's sha256 and source commit,
# must sit next to the image and mark it as a release seal (release_seal true). An unsealed
# image hands every deployment the build's own keys, passwords and identity, so it's refused,
# and so is one whose record doesn't mark a release seal. An image that fetch-vca-image.sh
# downloaded comes without a seal record: --force publishes it. --dry-run runs the checks and
# says what it would upload, without reading creds or contacting R2.
#
# Writes the presigned URL to ~/.vca_image_url (outside the checkout) and prints the sha256 so
# the fetch side can verify. The image itself is NEVER committed; only private R2 holds it.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
CREDS=${R2_CREDS:-$HOME/.r2_creds}
USAGE="usage: r2-publish-image.sh [--dry-run] [--force] <qcow2> [ttl_seconds]"
DRY=0; FORCE=0; ARGS=()
# Options anywhere on the line: "img.qcow2 --dry-run" must never turn into an upload.
while [ $# -gt 0 ]; do case "$1" in
  --dry-run) DRY=1; shift;;
  --force) FORCE=1; shift;;
  -h|--help) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0;;
  --) shift; ARGS+=("$@"); break;;
  -*) echo "unknown option: $1"; echo "$USAGE"; exit 1;;
  *) ARGS+=("$1"); shift;;
esac; done
if [ "${#ARGS[@]}" -lt 1 ] || [ "${#ARGS[@]}" -gt 2 ]; then echo "$USAGE"; exit 1; fi
IMG=${ARGS[0]}
TTL=${ARGS[1]:-604800}   # default 7 days (R2/S3 presign hard cap)
if ! [[ "$TTL" =~ ^[0-9]{1,6}$ ]] || [ "$((10#$TTL))" -lt 1 ] || [ "$((10#$TTL))" -gt 604800 ]; then
  echo "ttl_seconds must be a whole number from 1 to 604800 (7 days), got: $TTL"; exit 1
fi
TTL=$((10#$TTL))

[ -f "$IMG" ]   || { echo "no image at $IMG"; exit 1; }

echo ">>> sha256 (for fetch-side verification)"
SHA=$(sha256sum "$IMG" | awk '{print $1}')

echo ">>> seal record"
# Prints one summary line if the record is valid for this exact file; else the reason on stderr.
if SEALED=$(python3 -I - "$IMG.seal.json" "$SHA" <<'PY'
import json, re, sys
path, sha = sys.argv[1], sys.argv[2]
try:
    with open(path) as f:
        r = json.load(f)
except FileNotFoundError:
    sys.exit("  no seal record at %s: this image wasn't sealed for distribution" % path)
except (OSError, ValueError) as e:
    sys.exit("  seal record unreadable: %s" % e)
if not isinstance(r, dict) or r.get("format") != "vca-seal/1":
    sys.exit("  seal record: unknown format")
if r.get("sha256") != sha:
    sys.exit("  seal record is for a different file (sha256 differs): the image changed after sealing")
commit = str(r.get("source_commit", ""))
if not re.fullmatch(r"[0-9a-f]{40}", commit):
    sys.exit("  seal record has no source commit")
# Only an explicit true passes: the seal sets release_seal for an image sealed for distribution,
# and a record from before that field has none.
if r.get("release_seal") is not True:
    sys.exit("  seal record doesn't mark a release seal: not for distribution")
print("  sealed %s from %s%s" % (r.get("sealed_at", "?"), commit[:12],
                                 " (uncommitted changes)" if r.get("source_dirty") else ""))
PY
); then
  echo "$SEALED"
elif [ "$FORCE" = 1 ]; then
  echo "  WARNING: --force given; publishing anyway"
else
  echo "!! refusing to publish (reason above; --force overrides)"
  exit 1
fi

if [ "$DRY" = 1 ]; then
  echo "  $SHA  ${R2_KEY:-$(basename "$IMG")}"
  echo ">>> dry run: would upload $(du -h "$IMG" | cut -f1) and mint a ${TTL}s URL; nothing uploaded"
  exit 0
fi

[ -f "$CREDS" ] || { echo "no creds at $CREDS (copy scripts/r2-creds.example)"; exit 1; }
set -a
# shellcheck source=/dev/null
. "$CREDS"
set +a
KEY=${R2_KEY:-$(basename "$IMG")}
echo "  $SHA  $KEY"

echo ">>> uploading $(du -h "$IMG" | cut -f1) to s3://$R2_BUCKET/$KEY (multipart)"
python3 "$HERE/r2.py" put "$IMG" "$KEY"

echo ">>> minting presigned GET URL (ttl ${TTL}s)"
URL=$(python3 "$HERE/r2.py" presign "$KEY" "$TTL")
umask 077; printf '%s\n' "$URL" > "$HOME/.vca_image_url"
printf '%s\n' "$SHA" > "$HOME/.vca_image_url.sha256"
echo "  wrote $HOME/.vca_image_url (and .sha256)"
echo
echo "Fetch it from a deploy target with:  vm/fetch-vca-image.sh"
echo "NOTE: presigned URL expires in $((TTL/86400))d; re-run this (or just the presign) to refresh."
