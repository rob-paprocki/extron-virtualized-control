#!/usr/bin/python3 -I
"""Fail if a published file contains a personal-looking value.

Checks every git-tracked file (or every file under a directory), except
anything in private/:

  * email addresses: only placeholders (example.com and its subdomains,
    .invalid), the project's own domain and its subdomains, and a few service
    addresses are allowed. The own domain is not written here: it is the host
    of DEFAULT_URL in vm/fetch-vca-image.sh (next to this file) minus its first
    label, and the check stops if that can't be read;
  * IPv4/IPv6 addresses: only the example network 192.168.100.0/24, loopback,
    0.0.0.0 / 255.255.255.255, the documentation ranges and a few well-known
    public resolvers;
  * MAC addresses: only the documentation range 00:00:5E:00:53:xx.

Everything else fails. This is an allow-list on purpose: it catches real
values without them ever being written down here (this file is public).
Messages name the file, line and KIND of value, never the value itself.

usage: check_repo.py [DIR]      (default: the git checkout this file is in)
"""
import hashlib
import ipaddress
import os
import re
import subprocess
import sys

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,}")
IPV4 = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.]*\d)")
IPV6 = re.compile(r"(?<![\w:.])([0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7})(?![\w:])")
MAC = re.compile(r"(?<![0-9A-Fa-f:-])[0-9A-Fa-f]{2}([:-])[0-9A-Fa-f]{2}(?:\1[0-9A-Fa-f]{2}){4}(?![0-9A-Fa-f:-])")

ALLOWED_EMAILS = {"git@github.com", "noreply@github.com",
                  "41898282+github-actions[bot]@users.noreply.github.com"}
EXAMPLE_NET = ipaddress.ip_network("192.168.100.0/24")
ALLOWED_NETS = [ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")]
ALLOWED_IPS = {ipaddress.ip_address(a) for a in (
    "0.0.0.0", "255.255.255.255", "1.1.1.1", "1.0.0.1", "8.8.8.8", "8.8.4.4", "9.9.9.9",
    # Extron's published factory-default device address: a documented public constant that Toolbelt
    # reaches a new unit on, not a private/site address. Legitimate in docs describing VCA behaviour.
    "192.168.254.250",
    "::", "::1")}


FETCH_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "vm", "fetch-vca-image.sh")
DEFAULT_URL_LINE = re.compile(r'^DEFAULT_URL="https://([A-Za-z0-9.-]+)(?::\d+)?/[^"\s]*"$', re.M)


class SetupError(Exception):
    """The check can't work out what it allows; it stops rather than guess."""


def own_domain(path=FETCH_SCRIPT):
    """The domain of the published image's host: DEFAULT_URL's host minus its first label."""
    try:
        with open(path, encoding="utf-8") as f:
            hosts = set(DEFAULT_URL_LINE.findall(f.read()))
    except (OSError, UnicodeDecodeError):
        raise SetupError("can't read vm/fetch-vca-image.sh, where the allowed email domain "
                         "comes from") from None
    if len(hosts) != 1:
        raise SetupError("vm/fetch-vca-image.sh needs exactly one DEFAULT_URL=\"https://HOST/...\" "
                         "line (the allowed email domain comes from its host)")
    labels = hosts.pop().lower().split(".")
    if len(labels) < 3 or not all(labels):
        # Two labels would leave a bare top-level domain: every address under it would pass.
        raise SetupError("DEFAULT_URL's host in vm/fetch-vca-image.sh needs at least three labels "
                         "(name.domain.tld) for the allowed email domain")
    return ".".join(labels[1:])


def email_ok(addr, own):
    a = addr.lower()
    domain = a.split("@", 1)[1]
    return (a in ALLOWED_EMAILS or domain == "example.com" or domain.endswith(".example.com")
            or domain.endswith(".invalid") or domain in ("example.org", "example.net")
            or domain == own or domain.endswith("." + own))


def ip_ok(ip):
    if ip.version == 4 and ip in EXAMPLE_NET:
        return True
    return ip in ALLOWED_IPS or any(ip in n for n in ALLOWED_NETS if n.version == ip.version)


def scan_text(text, own=None):
    """Yield (line_number, kind) for every disallowed value. OWN is the allowed own domain
    (default: own_domain())."""
    own = own_domain() if own is None else own
    for n, line in enumerate(text.splitlines(), 1):
        for m in EMAIL.finditer(line):
            if not email_ok(m.group(0), own):
                yield n, "email address"
        for m in IPV4.finditer(line):
            try:
                ip = ipaddress.ip_address(m.group(1))
            except ValueError:
                continue
            if not ip_ok(ip):
                yield n, "IP address"
        for m in IPV6.finditer(line):
            try:
                ip = ipaddress.ip_address(m.group(1))
            except ValueError:
                continue
            if not ip_ok(ip):
                yield n, "IPv6 address"
        for m in MAC.finditer(line):
            if not m.group(0).upper().replace("-", ":").startswith("00:00:5E:00:53:"):
                yield n, "MAC address"


def files_in(root):
    if os.path.isdir(os.path.join(root, ".git")) or os.path.isfile(os.path.join(root, ".git")):
        out = subprocess.run(["git", "-C", root, "ls-files", "-z"], capture_output=True,
                             check=True).stdout.decode()
        return [f for f in out.split("\0") if f]
    # No git (a release tarball, a copy): walk the tree, minus the bytecode a test run leaves.
    found = []
    for d, dirs, names in os.walk(root):
        dirs[:] = [x for x in dirs if x != "__pycache__"]
        for name in names:
            if not name.endswith(".pyc"):
                found.append(os.path.relpath(os.path.join(d, name), root).replace(os.sep, "/"))
    return found


# Screenshots are the one exception to "public files are UTF-8 text". A word-list
# or pattern scan can't read pixels, so an image is allowed only if a person has
# looked at it: its SHA-256 must be listed in docs/images/approved.sha256 (a text
# file, scanned like any other). It must also be a plain PNG with no chunk that
# can carry text (comments, EXIF, timestamps...).
IMAGE_DIR = "docs/images/"
IMAGE_NAME = re.compile(r"^docs/images/[a-z0-9][a-z0-9-]*\.png$")
APPROVED = IMAGE_DIR + "approved.sha256"
PNG_SIG = b"\x89PNG\r\n\x1a\n"
PNG_CHUNKS_OK = {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"sRGB", b"gAMA", b"cHRM", b"pHYs", b"tRNS", b"bKGD"}
IMAGE_MAX = 2 * 1024 * 1024


def approved_images(root):
    """{sha256: name} from docs/images/approved.sha256 ("<sha256>  <name>" lines)."""
    found = {}
    try:
        with open(os.path.join(root, APPROVED), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    digest, name = line.split(None, 1)
                    found[digest.lower()] = name.strip()
    except (OSError, ValueError):
        pass
    return found


def image_problem(root, rel, approved=None):
    """None if REL is an approved, metadata-free PNG; otherwise why not."""
    if not IMAGE_NAME.match(rel):
        return "%s: not UTF-8 text" % rel
    path = os.path.join(root, rel)
    if os.path.islink(path):
        return "%s: image is a symlink" % rel
    with open(path, "rb") as f:
        data = f.read(IMAGE_MAX + 1)
    if len(data) > IMAGE_MAX:
        return "%s: image is larger than 2 MB" % rel
    if not data.startswith(PNG_SIG):
        return "%s: not a PNG" % rel
    pos, ended = len(PNG_SIG), False
    while pos + 8 <= len(data):
        length = int.from_bytes(data[pos:pos + 4], "big")
        kind = data[pos + 4:pos + 8]
        if kind not in PNG_CHUNKS_OK:
            return "%s: PNG has a %r chunk (metadata is not allowed)" % (rel, kind.decode("latin-1"))
        pos += 12 + length
        if kind == b"IEND":
            ended = True
            break
    if not ended or pos != len(data):
        return "%s: PNG is malformed or has data after its end" % rel
    approved = approved_images(root) if approved is None else approved
    if approved.get(hashlib.sha256(data).hexdigest()) != rel[len(IMAGE_DIR):]:
        return "%s: image is not listed in %s (look at it, then add its sha256)" % (rel, APPROVED)
    return None


def excluded_paths(root):
    """Paths listed in private/public-exclude.txt: they never reach the public copy,
    so a private checkout does not scan them (the public copy has none of them)."""
    try:
        with open(os.path.join(root, "private", "public-exclude.txt"), encoding="utf-8") as f:
            return [l.strip().rstrip("/") for l in f if l.strip() and not l.startswith("#")]
    except OSError:
        return []


# Folders whose files are private except for the ones named here. The release removes the rest,
# file by file, so a new file in one of them would be published unless it's excluded too. A
# public copy (no private/ folder) must hold nothing else there.
PUBLIC_ONLY = {"scripts/vca-firstboot": {"vca-carryover.py"}}


def public_only_problems(root, files):
    if os.path.isdir(os.path.join(root, "private")):
        return []
    problems = []
    for rel in files:
        folder, _, name = rel.rpartition("/")
        if "__pycache__" in rel.split("/") or rel.endswith(".pyc"):
            continue
        for top, allowed in PUBLIC_ONLY.items():
            if rel.startswith(top + "/") and not (folder == top and name in allowed):
                problems.append("%s: only %s from %s/ is public" % (rel, ", ".join(sorted(allowed)), top))
    return problems


def check(root, own=None):
    """Problems under ROOT. OWN is the allowed own email domain (default: own_domain(), which
    raises SetupError when it can't be read)."""
    own = own_domain() if own is None else own
    problems = []
    skip = excluded_paths(root)
    problems.extend(public_only_problems(root, files_in(root)))
    for rel in sorted(files_in(root)):
        if rel == "private" or rel.startswith("private/") or rel.startswith(".git/"):
            continue
        if any(rel == x or rel.startswith(x + "/") for x in skip):
            continue
        path = os.path.join(root, rel)
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except UnicodeDecodeError:
            bad = image_problem(root, rel)
            if bad:
                problems.append(bad)
            for _line, kind in scan_text(rel, own):       # the image's name still counts
                problems.append("%s: %s in the file name" % (rel, kind))
            continue
        except OSError:
            continue
        for line, kind in scan_text(text, own):
            problems.append("%s:%d: %s not allowed in public files" % (rel, line, kind))
        for _line, kind in scan_text(rel, own):           # file names too
            problems.append("%s: %s in the file name" % (rel, kind))
    return problems


def main(argv):
    root = argv[1] if len(argv) > 1 else os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        problems = check(root)
    except SetupError as e:
        print("check_repo: STOPPED: %s" % e)
        return 1
    for p in problems:
        print(p)
    print("check_repo: %s" % ("%d problem(s)" % len(problems) if problems else "OK"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
