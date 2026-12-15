#!/usr/bin/python3 -I
"""vca-carryover.py: carry a unit over to a new image, the way stock's upgrade keeps it.

On stock, a firmware upgrade runs in place. The host's upgrade.sh backs up the user accounts
(/etc/passwd, shadow, group), the link licenses (/etc/licenses) and /etc/hostname, puts them back
after the new deb is installed, and leaves the settings database (/var/extron/xstore/xstore.db)
where it is. Each VCP moved to new firmware goes through preinstall-vcp.sh and postinstall-vcp.sh
(recovervcp.sh's fwUpgrade mode), which keep the VCP's /var/nortxe (the deployed project), its
xstore, /etc/licenses, /var/log, /etc/hostname and accounts. The unit's serial and MACs live in
its EEPROM, and what the upgrade never touches (the SSH host keys, the TLS certificate, root's
.ssh, the cstore passphrase, the SNMP engine ID, a paired unit's /var/nortxe/redundancy, the last
DHCP address in /var/extron/network/dhcp_info) is simply still there afterwards. The upgrade
removes the old Extron package with `dpkg -P` before it installs the new one, so a file that
package owns (redundancy_conf.json, for one) comes back as the new package's copy; such files are
left to the new image here too.

Here an upgrade is an image swap, so the same items travel in a bundle: `save` collects them on
the old unit (live, or offline from its disk), and on the new image vca-firstboot.sh restores
them at the first boot that finds the bundle (`stage` puts one in place on a running unit), before
its network starts. So the new unit's first DHCP request asks for the old unit's last address, as
the reboot after a stock upgrade does. Each VCP's own TLS key, SSH host keys, IPv6 addr_key and
last DHCP address are not carried: stock's fwUpgrade rebuilds the container from the new image
(which has none of them), its init makes new keys, and its first DHCP request asks for no address.

The deploy tools (vm/run-vca-lan.sh --carry-from, scripts/vca-proxmox.sh --upgrade) leave the old
disk to the new image: they boot it with a carry-over request and hot-plug the old disk, read-only,
when its first boot asks for it (`fetch` below, and `wait --carry` on the host). The host needs
no disk tools for that, only python3.

    vca-carryover.py save OUT|- [--offline] collect the keep-list from / (root only); --offline:
                                           / is a powered-off unit's disk, mounted read-only
    vca-carryover.py check BUNDLE|-        validate a bundle; prints counts only
    vca-carryover.py stage BUNDLE|-        on the new unit: install it for firstboot and arm it
    vca-carryover.py fetch REQUEST OUT [SECONDS]
                                           firstboot of a fresh unit: ask for the old disk on the
                                           console, wait up to SECONDS (300) for a read-only disk
                                           whose serial is REQUEST, check that it holds a VCA
                                           root of this model, save the unit from it into OUT
                                           and say on the console when it may be detached
    vca-carryover.py unpack BUNDLE DIR     firstboot: validate and extract into an empty DIR
    vca-carryover.py apply DIR [--root R] [--check]
                                           firstboot: restore an unpacked bundle into R (default
                                           /); --check: only say whether every item can go back
    vca-carryover.py report RECORD|-       summarize firstboot's carryover-result.json
    vca-carryover.py wait SOURCE [SECONDS [PID]] [--carry TARGET DISK REQUEST]
                                           on the VM host: follow a new VM's serial console (a log
                                           file, or unix:SOCKET) until firstboot prints its
                                           carry-over result and the login prompt follows; with
                                           PID, give up when that QEMU process ends. With --carry,
                                           attach DISK when the VM asks for it and detach it when
                                           the VM is done with it (TARGET below). Exit 0 ok and
                                           up, 1 failed, 2 no result in time, 3 ok but no login
                                           prompt in time, 4 the VM stopped, 5 the old disk could
                                           not be attached, 6 the VM never asked for the old disk
    vca-carryover.py attach TARGET DISK REQUEST
    vca-carryover.py detach TARGET REQUEST on the VM host: hot-plug the old disk read-only, with
                                           REQUEST as its serial, or take it out again. TARGET is
                                           qmp:SOCKET (a QEMU started with a virtio-scsi-pci
                                           named carry-scsi) or pve:VMID (Proxmox VE; DISK is a
                                           volume ID)

A REQUEST is "vcacarry" and 12 lowercase hex digits. Nothing this tool prints holds a password,
hash, key, serial or MAC.
"""
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time

FORMAT = 1
KIND = "vca-carryover"
CFG = "opt/extron_config"
BUNDLE_PATH = CFG + "/carryover.tgz"
FLAG = CFG + "/.randomize-on-boot"
RECORD = CFG + "/carryover-result.json"
IDENTITY = (CFG + "/vca_config.json", CFG + "/mac_pool.json")

# Host files: upgrade.sh's backup_data (accounts, hostname, and below the licenses tree; the
# database it backs up and then leaves in place) and the identity, plus the files an in-place
# upgrade never touches: heripc's
# VCP list with the VCP names, the cstore passphrase that goes with the database's cstore, the
# TLS key and certificate, and the SNMP engine ID.
HOST_FILES = IDENTITY + (
    "etc/passwd", "etc/shadow", "etc/group",
    "etc/hostname",
    "var/extron/xstore/xstore.db",
    "var/.myroot/host/container_backup.json",
    "etc/certs_temp/encr_pphrase_r",
    "etc/nginx/iplp.key", "etc/nginx/iplp.crt",
    "var/lib/snmp/snmpd.conf",
)
HOST_DBS = ("var/extron/xstore/xstore.db",)
# Folders: the licenses (upgrade.sh), root's .ssh, a paired unit's redundancy folder and the
# last DHCP address. The pair's settings are in the host xstore; the folder holds what the pair
# made at run time and no package owns, so a stock upgrade leaves it: on a backup, sessions.json
# (written once at pairing: the main's VCP MACs, which vcamon and `vcpct.sh standbyMode` read at
# takeover) and the copies of the main's data; on a main, the signatures and copies it serves.
# dhcp_info holds eth0.addr, the address udhcpc's default.script saves on each lease (root:root
# 0644 in a 0755 folder). platform_networking turns it into udhcpc's `-r <address>`, so the first
# DHCP request asks for that address again, and deletes it while DHCP is off. No package owns
# /var/extron and upgrade.sh never touches it, so a stock upgrade leaves the folder as it is.
HOST_TREES = ("etc/licenses", "root/.ssh", "var/nortxe/redundancy", "var/extron/network/dhcp_info")
SSH_HOST_KEY = re.compile(r"^etc/ssh/ssh_host_[A-Za-z0-9_]+_key(\.pub)?$")

# Per VCP, preinstall-vcp.sh's backup folder: name in the bundle -> path in VCPNprojc. nv_params
# is left out: stock backs it up and never puts it back (heripc stamps it from the pool).
VCP_DIR = re.compile(r"^VCP([0-9]+)projc$")
VCP_TREES = {"nortxe": "var/nortxe", "licenses": "etc/licenses", "log": "var/log"}
VCP_FILES = {"hostname": "etc/hostname", "xstore/xstore.db": "var/extron/xstore/xstore.db"}
VCP_ACCOUNTS = "userAcct.tar"
ACCOUNT_FILES = ("passwd", "shadow", "group")


class BundleError(Exception):
    pass


def die(msg, code=1):
    sys.stderr.write("vca-carryover: %s\n" % msg)
    sys.exit(code)


def need_root():
    if os.geteuid() != 0:
        die("run as root")


def own_root(path):
    """root:root, as stock's restores leave the account files (a no-op in the unit tests)."""
    if os.geteuid() == 0:
        os.chown(path, 0, 0)


def jload(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def identity_ok(host_cfg, pool):
    """The same test vca-firstboot.sh applies to a pinned identity."""
    try:
        if not (host_cfg["unitassy"] and host_cfg["unitser"] and host_cfg["ethaddr"]):
            return False
        arr = pool["container_array"]
        return isinstance(arr, list) and bool(arr) and all(e["ethaddr"] and e["unitser"] for e in arr)
    except (KeyError, TypeError):
        return False


# ---- save -------------------------------------------------------------------------------------

def tinfo(tf, path, arcname):
    """A member for path: regular files, folders and symlinks only, with numeric owners. A file
    hard-linked under two names goes in twice as a regular file, so a bundle holds no link
    entries. None for anything else (sockets, FIFOs, devices)."""
    tf.inodes = {}
    ti = tf.gettarinfo(path, arcname)
    if ti is None or not (ti.isreg() or ti.isdir() or ti.issym()):
        return None
    ti.uname = ti.gname = ""
    return ti


def add_file(tf, path, arcname):
    ti = tinfo(tf, path, arcname)
    if ti is None or not ti.isreg():
        return False
    with open(path, "rb") as f:
        tf.addfile(ti, f)
    return True


def add_tree(tf, path, arcname):
    if not os.path.isdir(path) or os.path.islink(path):
        return False

    def walk(p, a):
        ti = tinfo(tf, p, a)
        if ti is None:
            return
        if ti.isreg():
            with open(p, "rb") as f:
                tf.addfile(ti, f)
        else:
            tf.addfile(ti)
        if ti.isdir():
            for name in sorted(os.listdir(p)):
                walk(os.path.join(p, name), a + "/" + name)

    walk(path, arcname)
    return True


def add_db(tf, path, arcname, tmpdir, offline=False):
    """A consistent copy through SQLite's backup API, with the live file's owner and mode."""
    if not os.path.isfile(path):
        return False
    copy = os.path.join(tmpdir, "db-%d" % len(os.listdir(tmpdir)))
    if not offline and hasattr(sqlite3.Connection, "backup"):
        src = sqlite3.connect(path, timeout=30)
        dst = sqlite3.connect(copy)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
    else:
        # Nothing runs on the disk (a powered-off unit, mounted read-only, where SQLite can't open
        # the file in place), or Python before 3.7: copy the file with its write-ahead log or
        # rollback journal, and let SQLite recover the copy: fold the log in, or roll back a
        # write that never finished.
        shutil.copyfile(path, copy)
        for ext in ("-wal", "-journal"):
            if os.path.isfile(path + ext):
                shutil.copyfile(path + ext, copy + ext)
        c = sqlite3.connect(copy)
        try:
            c.execute("select count(*) from sqlite_master").fetchall()
            c.execute("pragma wal_checkpoint(TRUNCATE)")
        finally:
            c.close()
        for ext in ("-wal", "-shm", "-journal"):
            if os.path.exists(copy + ext):
                os.unlink(copy + ext)
    st = os.stat(path)
    ti = tf.gettarinfo(copy, arcname)
    ti.uid, ti.gid, ti.mode, ti.mtime = st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode), int(st.st_mtime)
    ti.uname = ti.gname = ""
    with open(copy, "rb") as f:
        tf.addfile(ti, f)
    os.unlink(copy)
    return True


def account_tar(etc):
    """userAcct.tar as preinstall-vcp.sh makes it: passwd, shadow and group from the VCP's /etc."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as t:
        for name in ACCOUNT_FILES:
            p = os.path.join(etc, name)
            if os.path.isfile(p) and not os.path.islink(p):
                t.add(p, name, recursive=False)
    return buf.getvalue()


def vcp_dirs(root):
    base = os.path.join(root, "var/.myroot")
    out = []
    try:
        names = os.listdir(base)
    except OSError:
        return out
    for name in names:
        m = VCP_DIR.match(name)
        p = os.path.join(base, name)
        if m and os.path.isdir(p) and not os.path.islink(p):
            out.append((int(m.group(1)), name))
    return [n for _, n in sorted(out)]


def save(out, root="/", offline=False):
    need_root()
    r = lambda rel: os.path.join(root, rel)
    try:
        host_cfg, pool = jload(r(IDENTITY[0])), jload(r(IDENTITY[1]))
    except (OSError, ValueError) as e:
        die("no readable identity in /%s (%s)" % (CFG, type(e).__name__))
    if not identity_ok(host_cfg, pool):
        die("the identity in /%s is incomplete" % CFG)
    try:
        version = open(r("var/.myroot/version"), encoding="utf-8").read().strip()
    except OSError:
        version = ""
    host = [p for p in HOST_FILES if os.path.isfile(r(p)) and not os.path.islink(r(p))]
    keys = []
    try:
        keys = sorted("etc/ssh/" + n for n in os.listdir(r("etc/ssh")) if SSH_HOST_KEY.match("etc/ssh/" + n))
    except OSError:
        pass
    trees = [p for p in HOST_TREES if os.path.isdir(r(p)) and not os.path.islink(r(p))]
    vcps = {}
    for name in vcp_dirs(root):
        v = r("var/.myroot/" + name)
        items = [k for k, rel in sorted(VCP_TREES.items()) if os.path.isdir(os.path.join(v, rel))]
        items += [k for k, rel in sorted(VCP_FILES.items()) if os.path.isfile(os.path.join(v, rel))]
        if os.path.isfile(os.path.join(v, "etc/shadow")):
            items.append(VCP_ACCOUNTS)
        vcps[name] = sorted(items)
    manifest = {
        "format": FORMAT, "kind": KIND,
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "unitassy": host_cfg["unitassy"], "source_version": version,
        "host": sorted(host + keys + trees), "vcps": vcps,
    }
    old = os.umask(0o077)
    tmpdir = tempfile.mkdtemp(prefix="vca-carryover-save.", dir=r("var/tmp") if os.path.isdir(r("var/tmp")) else None)
    part = None
    try:
        if out == "-":
            sink, final, part = sys.stdout.buffer, None, None
        else:
            final = os.path.abspath(out)
            if os.path.exists(final):
                die("%s exists; not overwriting it" % out)
            fd, part = tempfile.mkstemp(prefix=".vca-carryover.", dir=os.path.dirname(final))
            sink = os.fdopen(fd, "wb")
        with tarfile.open(fileobj=sink, mode="w|gz", format=tarfile.PAX_FORMAT) as tf:
            data = json.dumps(manifest, indent=1, sort_keys=True).encode() + b"\n"
            ti = tarfile.TarInfo("manifest.json")
            ti.size, ti.mode, ti.mtime = len(data), 0o600, int(time.time())
            tf.addfile(ti, io.BytesIO(data))
            for p in host:
                if p in HOST_DBS:
                    add_db(tf, r(p), "host/" + p, tmpdir, offline)
                else:
                    add_file(tf, r(p), "host/" + p)
            for p in keys:
                add_file(tf, r(p), "host/" + p)
            for p in trees:
                add_tree(tf, r(p), "host/" + p)
            for name, items in vcps.items():
                v = r("var/.myroot/" + name)
                a = "vcp/" + name + "/"
                for k in items:
                    if k in VCP_TREES:
                        add_tree(tf, os.path.join(v, VCP_TREES[k]), a + k)
                    elif k == "xstore/xstore.db":
                        add_db(tf, os.path.join(v, VCP_FILES[k]), a + k, tmpdir, offline)
                    elif k in VCP_FILES:
                        add_file(tf, os.path.join(v, VCP_FILES[k]), a + k)
                    elif k == VCP_ACCOUNTS:
                        data = account_tar(os.path.join(v, "etc"))
                        ti = tarfile.TarInfo(a + k)
                        ti.size, ti.mode, ti.mtime = len(data), 0o600, int(time.time())
                        tf.addfile(ti, io.BytesIO(data))
        if final:
            sink.close()
            os.chmod(part, 0o600)
            os.rename(part, final)
    except BaseException:
        if out != "-" and part and os.path.exists(part):
            os.unlink(part)
        raise
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
        os.umask(old)
    sys.stderr.write("vca-carryover: saved host items=%d vcps=%d\n" % (len(manifest["host"]), len(vcps)))


# ---- check / unpack ---------------------------------------------------------------------------

def host_member_ok(rel, ti):
    """Is host/<rel> a path the keep-list can hold?"""
    if rel in HOST_FILES or SSH_HOST_KEY.match(rel):
        return ti.isreg()
    for t in HOST_TREES:
        if rel == t:
            return ti.isdir()
        if rel.startswith(t + "/"):
            return ti.isreg() or ti.isdir() or ti.issym()
    # folders on the way to an item
    if ti.isdir():
        return any(p.startswith(rel + "/") for p in HOST_FILES + HOST_TREES + ("etc/ssh/x",))
    return False


def vcp_member_ok(rel, ti):
    parts = rel.split("/", 1)
    if not VCP_DIR.match(parts[0]):
        return False
    if len(parts) == 1:
        return ti.isdir()
    sub = parts[1]
    if sub in VCP_FILES or sub == VCP_ACCOUNTS:
        return ti.isreg()
    if sub == "xstore":
        return ti.isdir()
    top = sub.split("/", 1)[0]
    if top in VCP_TREES:
        if sub == top:
            return ti.isdir()
        return ti.isreg() or ti.isdir() or ti.issym()
    return False


def member_ok(ti):
    name = ti.name
    if not name or name.startswith("/") or "\\" in name or "\0" in name:
        return False
    parts = name.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    if name == "manifest.json":
        return ti.isreg()
    if name in ("host", "vcp"):
        return ti.isdir()
    if parts[0] == "host":
        return host_member_ok(name[5:], ti)
    if parts[0] == "vcp":
        return vcp_member_ok(name[4:], ti)
    return False


def read_bundle(bundle):
    """Open and validate a bundle. Returns (tarfile, members, manifest, identity)."""
    try:
        if bundle == "-":
            data = sys.stdin.buffer.read()
            tf = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
        else:
            tf = tarfile.open(bundle, mode="r:gz")
        members = tf.getmembers()
    except (OSError, tarfile.TarError, EOFError) as e:
        raise BundleError("not a readable bundle (%s)" % type(e).__name__)
    seen = set()
    for ti in members:
        if not member_ok(ti):
            raise BundleError("unexpected member type or path in the bundle")
        if ti.name in seen:
            raise BundleError("a path appears twice in the bundle")
        seen.add(ti.name)
    links = {ti.name for ti in members if ti.issym()}
    for ti in members:
        for i in range(1, ti.name.count("/") + 1):
            if ti.name.rsplit("/", i)[0] in links:
                raise BundleError("a member sits under a symlink in the bundle")

    def text(name):
        try:
            return tf.extractfile(name).read().decode("utf-8")
        except (KeyError, AttributeError, UnicodeDecodeError):
            raise BundleError("%s missing or unreadable" % name)

    try:
        manifest = json.loads(text("manifest.json"))
        host_cfg = json.loads(text("host/" + IDENTITY[0]))
        pool = json.loads(text("host/" + IDENTITY[1]))
    except ValueError:
        raise BundleError("manifest or identity is not JSON")
    if manifest.get("format") != FORMAT or manifest.get("kind") != KIND:
        raise BundleError("not a format-%d %s bundle" % (FORMAT, KIND))
    if not identity_ok(host_cfg, pool):
        raise BundleError("the identity in the bundle is incomplete")
    if manifest.get("unitassy") != host_cfg.get("unitassy"):
        raise BundleError("manifest and identity name different models")
    return tf, members, manifest, host_cfg


def summary(members, manifest):
    vcps = sorted({m.name.split("/")[1] for m in members if m.name.startswith("vcp/") and m.name.count("/") >= 1})
    host = sum(1 for m in members if m.name.startswith("host/") and not m.isdir())
    return "ok format=%d host_files=%d vcps=%d source=%s" % (
        manifest["format"], host, len(vcps), manifest.get("source_version") or "-")


def model_here(root):
    try:
        return jload(os.path.join(root, IDENTITY[0]))["unitassy"]
    except (OSError, ValueError, KeyError):
        return None


def check(bundle, root=None):
    try:
        tf, members, manifest, host_cfg = read_bundle(bundle)
    except BundleError as e:
        die("bundle refused: %s" % e)
    if root is not None:
        here = model_here(root)
        if here and here != host_cfg["unitassy"]:
            die("bundle refused: it is for another model")
    print(summary(members, manifest))


def unpack(bundle, dest):
    need_root()
    if not os.path.isdir(dest) or os.path.islink(dest) or os.listdir(dest):
        die("%s must be an empty folder" % dest)
    try:
        tf, members, manifest, _ = read_bundle(bundle)
    except BundleError as e:
        die("bundle refused: %s" % e)
    os.chmod(dest, 0o700)
    old = os.umask(0o077)
    # Every member was checked above (paths, types, nothing under a symlink), and owners and modes
    # must come out as saved, which tarfile's newer "data" filter would change.
    kw = {"filter": "fully_trusted"} if hasattr(tarfile, "fully_trusted_filter") else {}
    try:
        tf.extractall(dest, members=members, numeric_owner=True, **kw)
    finally:
        os.umask(old)
    print(summary(members, manifest))


# ---- stage ------------------------------------------------------------------------------------

def stage(bundle, root="/"):
    need_root()
    if not os.path.isfile(os.path.join(root, "usr/local/sbin/vca-firstboot.sh")):
        die("this image has no vca-firstboot.sh to apply a bundle")
    data = sys.stdin.buffer.read() if bundle == "-" else open(bundle, "rb").read()
    try:
        tf, members, manifest, host_cfg = read_bundle_bytes(data)
    except BundleError as e:
        die("bundle refused: %s" % e)
    here = model_here(root)
    if here and here != host_cfg["unitassy"]:
        die("bundle refused: it is for another model")
    cfg = os.path.join(root, CFG)
    fd, tmp = tempfile.mkstemp(prefix=".carryover.", dir=cfg)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    own_root(tmp)
    os.chmod(tmp, 0o600)
    os.rename(tmp, os.path.join(root, BUNDLE_PATH))
    flag = os.path.join(root, FLAG)
    if not os.path.exists(flag):
        open(flag, "w").close()
    print(summary(members, manifest))
    print("staged /%s; firstboot applies it at the next boot" % BUNDLE_PATH)


def read_bundle_bytes(data):
    tmp = tempfile.NamedTemporaryFile(prefix="vca-carryover-chk.", suffix=".tgz")
    tmp.write(data)
    tmp.flush()
    try:
        return read_bundle(tmp.name)
    finally:
        tmp.close()


# ---- apply ------------------------------------------------------------------------------------

class Unsafe(Exception):
    pass


def safe_parent(root, rel):
    """The real path of rel's parent under root, refusing any symlink or non-folder on the way.
    The program containers belong to their own root, so nothing in them is followed."""
    p = root
    for part in rel.split("/")[:-1]:
        p = os.path.join(p, part)
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            os.mkdir(p, 0o755)
            continue
        if not stat.S_ISDIR(st.st_mode):
            raise Unsafe(rel)
    return p


def remove(path):
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def set_attrs(path, st):
    os.lchown(path, st.st_uid, st.st_gid)
    if not stat.S_ISLNK(st.st_mode):
        os.chmod(path, stat.S_IMODE(st.st_mode))
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


def install_file(src, root, rel):
    """Replace root/rel with src (a regular file): content, owner, mode, mtime."""
    parent = safe_parent(root, rel)
    dst = os.path.join(parent, os.path.basename(rel))
    if os.path.isdir(dst) and not os.path.islink(dst):
        shutil.rmtree(dst)
    fd, tmp = tempfile.mkstemp(prefix=".vca-carryover.", dir=parent)
    os.close(fd)
    try:
        shutil.copyfile(src, tmp)
        set_attrs(tmp, os.lstat(src))
        os.replace(tmp, dst)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def copy_tree(src, root, rel):
    """cp -prf src/. root/rel/: the bundle's entries win, entries only on the image stay."""
    parent = safe_parent(root, rel)
    dst = os.path.join(parent, os.path.basename(rel))
    st = os.lstat(src)
    if os.path.lexists(dst) and not (os.path.isdir(dst) and not os.path.islink(dst)):
        os.unlink(dst)
    if not os.path.lexists(dst):
        os.mkdir(dst, 0o700)
    n = 0
    for name in sorted(os.listdir(src)):
        s = os.path.join(src, name)
        d = os.path.join(dst, name)
        sst = os.lstat(s)
        if stat.S_ISDIR(sst.st_mode):
            n += copy_tree(s, root, rel + "/" + name)
        elif stat.S_ISLNK(sst.st_mode):
            remove(d)
            os.symlink(os.readlink(s), d)
            os.lchown(d, sst.st_uid, sst.st_gid)
            n += 1
        else:
            install_file(s, root, rel + "/" + name)
            n += 1
    set_attrs(dst, st)
    return n


def replace_db(src, root, rel):
    """A database the way postinstall-vcp.sh gets it: the saved one, nothing of the image's."""
    for suffix in ("-wal", "-shm", "-journal"):
        p = os.path.join(root, rel + suffix)
        if os.path.lexists(p):
            safe_parent(root, rel + suffix)
            os.unlink(p)
    install_file(src, root, rel)


def read_lines(path):
    with open(path, encoding="utf-8", errors="surrogateescape") as f:
        return f.read().splitlines()


def write_like(path, lines):
    """Rewrite path in place of itself, keeping its owner and mode."""
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise Unsafe(path)
    fd, tmp = tempfile.mkstemp(prefix=".vca-carryover.", dir=os.path.dirname(path))
    with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as f:
        f.write("".join(l + "\n" for l in lines))
    set_attrs(tmp, st)
    os.replace(tmp, path)


def merge_shadow(saved_lines, path):
    """Carry each saved account's password and ageing fields onto the same account here. The
    image's own system accounts, and its passwd and group, stay as they are."""
    saved = {}
    for l in saved_lines:
        f = l.split(":")
        if len(f) >= 2 and f[0]:
            saved[f[0]] = f
    out, carried, here = [], 0, set()
    for l in read_lines(path):
        f = l.split(":")
        if len(f) >= 2 and f[0] in saved:
            here.add(f[0])
            new = [f[0]] + saved[f[0]][1:]
            if new != f:
                carried += 1
            out.append(":".join(new))
        else:
            out.append(l)
    write_like(path, out)
    backup = path + "-"
    if os.path.isfile(backup) and not os.path.islink(backup):
        write_like(backup, out)
    return carried, len(set(saved) - here)


def names(lines):
    return sorted(l.split(":", 1)[0] for l in lines if ":" in l)


def restore_vcp_accounts(tar_path, root, etc_rel):
    """postinstall-vcp.sh restores passwd, shadow and group whole and makes them root's. That is
    what happens here when the image's VCP has the same accounts; if they differ (a newer image
    added one), only the shadow entries of the accounts both have are carried."""
    with tarfile.open(tar_path) as t:
        saved = {}
        for name in ACCOUNT_FILES:
            try:
                m = t.getmember(name)
            except KeyError:
                return "absent"
            if not m.isreg():
                raise Unsafe(name)
            saved[name] = (m, t.extractfile(m).read().decode("utf-8", "surrogateescape").splitlines())
    etc = os.path.join(safe_parent(root, etc_rel + "/x"))
    cur = {n: os.path.join(etc, n) for n in ACCOUNT_FILES}
    for p in cur.values():
        if os.path.islink(p) or not os.path.isfile(p):
            raise Unsafe(p)
    same = all(names(saved[n][1]) == names(read_lines(cur[n])) for n in ("passwd", "group"))
    if same:
        for n in ACCOUNT_FILES:
            m, lines = saved[n]
            write_like(cur[n], lines)
            own_root(cur[n])
            os.chmod(cur[n], m.mode & 0o7777)
        backup = cur["shadow"] + "-"
        if os.path.isfile(backup) and not os.path.islink(backup):
            write_like(backup, saved["shadow"][1])
        return "ok"
    merge_shadow(saved["shadow"][1], cur["shadow"])
    return "ok (merged)"


def apply(src, root="/", record=True):
    need_root()
    root = os.path.abspath(root)
    try:
        manifest = jload(os.path.join(src, "manifest.json"))
    except (OSError, ValueError):
        die("%s holds no unpacked bundle" % src)
    host = os.path.join(src, "host")
    res = {"host": {}, "vcps": {}}
    failed = 0

    def run(where, item, fn, *args):
        nonlocal failed
        try:
            out = fn(*args)
            where[item] = out if isinstance(out, str) else "ok"
        except Exception as e:   # one failed item must not stop the rest
            failed += 1
            where[item] = "failed: %s" % type(e).__name__
            sys.stderr.write("vca-carryover: FAILED %s %s (%s)\n" % ("host" if where is res["host"] else "vcp", item, type(e).__name__))

    def hp(rel):
        return os.path.join(host, rel)

    h = res["host"]
    if os.path.isfile(hp("etc/shadow")):
        def accounts():
            carried, missing = merge_shadow(read_lines(hp("etc/shadow")), os.path.join(root, "etc/shadow"))
            return "ok" if not missing else "ok (%d saved account(s) not on this image)" % missing
        run(h, "accounts", accounts)
    for rel in ("etc/hostname", "var/.myroot/host/container_backup.json", "etc/certs_temp/encr_pphrase_r",
                "var/lib/snmp/snmpd.conf"):
        if os.path.isfile(hp(rel)):
            run(h, rel, install_file, hp(rel), root, rel)
    if os.path.isfile(hp("var/extron/xstore/xstore.db")):
        run(h, "var/extron/xstore/xstore.db", replace_db, hp("var/extron/xstore/xstore.db"), root, "var/extron/xstore/xstore.db")
    for rel in HOST_TREES:
        if os.path.isdir(hp(rel)):
            run(h, rel, copy_tree, hp(rel), root, rel)
    keys = sorted(n for n in os.listdir(hp("etc/ssh"))) if os.path.isdir(hp("etc/ssh")) else []
    if keys:
        def ssh_keys():
            d = os.path.join(safe_parent(root, "etc/ssh/x"))
            for n in os.listdir(d):
                if SSH_HOST_KEY.match("etc/ssh/" + n):
                    remove(os.path.join(d, n))
            for n in keys:
                install_file(hp("etc/ssh/" + n), root, "etc/ssh/" + n)
        run(h, "etc/ssh/ssh_host_*", ssh_keys)
    if os.path.isfile(hp("etc/nginx/iplp.key")) and os.path.isfile(hp("etc/nginx/iplp.crt")):
        def tls():
            install_file(hp("etc/nginx/iplp.key"), root, "etc/nginx/iplp.key")
            install_file(hp("etc/nginx/iplp.crt"), root, "etc/nginx/iplp.crt")
        run(h, "etc/nginx/iplp.{key,crt}", tls)

    vdir = os.path.join(src, "vcp")
    for name in sorted(os.listdir(vdir)) if os.path.isdir(vdir) else []:
        if not VCP_DIR.match(name):
            continue
        v = os.path.join(vdir, name)
        rv = "var/.myroot/" + name
        r = res["vcps"].setdefault(name, {})
        target = os.path.join(root, rv)
        if not os.path.isdir(target) or os.path.islink(target):
            r["container"] = "absent on this image; not restored"
            failed += 1
            continue
        for k, rel in sorted(VCP_TREES.items()):
            if os.path.isdir(os.path.join(v, k)):
                run(r, k, copy_tree, os.path.join(v, k), root, rv + "/" + rel)
        if os.path.isfile(os.path.join(v, "xstore/xstore.db")):
            run(r, "xstore", replace_db, os.path.join(v, "xstore/xstore.db"), root, rv + "/" + VCP_FILES["xstore/xstore.db"])
        if os.path.isfile(os.path.join(v, "hostname")):
            run(r, "hostname", install_file, os.path.join(v, "hostname"), root, rv + "/etc/hostname")
        if os.path.isfile(os.path.join(v, VCP_ACCOUNTS)):
            run(r, "accounts", restore_vcp_accounts, os.path.join(v, VCP_ACCOUNTS), root, rv + "/etc")

    res.update({"format": FORMAT, "applied": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "saved": manifest.get("created"), "source_version": manifest.get("source_version"),
                "failed": failed})
    if record:
        path = os.path.join(root, RECORD)
        fd, tmp = tempfile.mkstemp(prefix=".carryover-result.", dir=os.path.dirname(path))
        with os.fdopen(fd, "w") as f:
            json.dump(res, f, indent=1, sort_keys=True)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    n_host = sum(1 for x in res["host"].values() if x.startswith("ok"))
    n_vcp = sum(1 for d in res["vcps"].values() for x in d.values() if x.startswith("ok"))
    print("applied host_items=%d vcp_items=%d vcps=%d failed=%d" % (n_host, n_vcp, len(res["vcps"]), failed))
    return 1 if failed else 0


def check_apply(src, root="/"):
    """Can every item in an unpacked bundle go back into root? firstboot asks before it pins the
    bundle's identity, so that a VCP this image doesn't have, or a symlink or file where a folder
    of an item's path has to be, stops the carry before anything is written instead of half way
    through apply. Nothing is written. Returns the problems found (names only)."""
    root = os.path.abspath(root)
    problems = []

    def parent_ok(rel):
        p = root
        for part in rel.split("/")[:-1]:
            p = os.path.join(p, part)
            try:
                st = os.lstat(p)
            except FileNotFoundError:
                return True      # apply makes the rest of the path
            if not stat.S_ISDIR(st.st_mode):
                return False
        return True

    def regular(rel):
        try:
            return stat.S_ISREG(os.lstat(os.path.join(root, rel)).st_mode) and parent_ok(rel)
        except OSError:
            return False

    host = os.path.join(src, "host")
    if os.path.isfile(os.path.join(host, "etc/shadow")) and not regular("etc/shadow"):
        problems.append("host etc/shadow")
    for rel in HOST_FILES + HOST_TREES + ("etc/ssh/x", "etc/nginx/x"):
        if os.path.lexists(os.path.join(host, os.path.dirname(rel) if rel.endswith("/x") else rel)) \
                and not parent_ok(rel):
            problems.append("host " + rel)
    vdir = os.path.join(src, "vcp")
    for name in sorted(os.listdir(vdir)) if os.path.isdir(vdir) else []:
        if not VCP_DIR.match(name):
            continue
        rv = "var/.myroot/" + name
        target = os.path.join(root, rv)
        if not parent_ok(rv + "/x") or not os.path.isdir(target) or os.path.islink(target):
            problems.append(name + " (not on this image)")
            continue
        v = os.path.join(vdir, name)
        for k, rel in sorted(VCP_TREES.items()):
            if os.path.isdir(os.path.join(v, k)) and not parent_ok(rv + "/" + rel):
                problems.append("%s %s" % (name, k))
        for k, rel in sorted(VCP_FILES.items()):
            if os.path.isfile(os.path.join(v, k)) and not parent_ok(rv + "/" + rel):
                problems.append("%s %s" % (name, k))
        if os.path.isfile(os.path.join(v, VCP_ACCOUNTS)) and \
                not all(regular(rv + "/etc/" + n) for n in ACCOUNT_FILES):
            problems.append("%s accounts" % name)
    return problems


# ---- fetch: the new unit reads its old disk (first boot) ---------------------------------------
#
# The deploy tools boot the new image with a request in its SMBIOS SKU, and firstboot runs fetch
# with it. The old disk can't be there from the start: every build keeps the root filesystem
# UUID and PARTUUID of the Debian image it starts from, so with both disks attached at boot the
# firmware, GRUB or the kernel could take the old disk's root. So fetch asks for it on the console
# once this unit's own root is mounted, and the host hot-plugs it, read-only, with the request as
# its serial. fetch finds the disk by that serial, checks it, mounts its VCA root read-only and
# runs `save` in it the way guestfish used to on the host: the old image's own python3, chrooted
# into the old root, with a tmpfs over its /var/tmp for the database copies. Then it unmounts
# everything and says on the console that the disk may go.

SUPPORTED_MODELS = ("60-1963-01",)       # VCA 100
REQUEST = re.compile(r"^vcacarry[0-9a-f]{12}$")
CUE_ATTACH = "vca-carryover: attach the old disk"
CUE_DETACH = "vca-carryover: detach the old disk"
# While the old disk is here, its partitions claim the same /dev/disk/by-* names as this unit's
# own (same UUIDs and PARTUUIDs). A lower link priority keeps those names on this unit's disk.
UDEV_RULE = "/run/udev/rules.d/61-vca-carryover.rules"
NOT_DISKS = re.compile(r"^(loop|ram|zram|sr|fd|dm-|md|nbd)")


class Refused(Exception):
    pass


def say(line):
    """A line on the console, where the deploy tool follows the VM's serial port."""
    try:
        with open("/dev/console", "w") as f:
            f.write(line + "\n")
    except OSError:
        sys.stderr.write(line + "\n")


def run(args, **kw):
    return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, **kw).returncode == 0


def udev_rule(request):
    try:
        if request:
            os.makedirs(os.path.dirname(UDEV_RULE), exist_ok=True)
            with open(UDEV_RULE, "w") as f:
                f.write('SUBSYSTEM=="block", ENV{ID_SERIAL}=="*%s", OPTIONS+="link_priority=-100", '
                        'ENV{SYSTEMD_READY}="0", ENV{UDISKS_IGNORE}="1"\n' % request)
        elif os.path.exists(UDEV_RULE):
            os.unlink(UDEV_RULE)
    except OSError:
        pass
    run(["udevadm", "control", "--reload"])


def disk_serial(name):
    """A disk's serial: virtio-blk's serial file, else the SCSI unit serial number page."""
    base = "/sys/block/" + name
    try:
        with open(base + "/serial", "rb") as f:
            return f.read().decode("ascii", "replace").strip("\x00 \n")
    except OSError:
        pass
    try:
        with open(base + "/device/vpd_pg80", "rb") as f:
            b = f.read()
        if len(b) > 4:
            n = (b[2] << 8) | b[3]
            return b[4:4 + n].decode("ascii", "replace").strip("\x00 ")
    except OSError:
        pass
    try:
        with open("/run/udev/data/b" + sysread(base + "/dev")) as f:
            for line in f:
                if line.startswith("E:ID_SERIAL_SHORT="):
                    return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def find_disk(request, seconds):
    end = time.time() + seconds
    n = 0
    while True:
        for name in sorted(os.listdir("/sys/block")):
            if not NOT_DISKS.match(name) and disk_serial(name) == request:
                # Let the kernel and udev finish with its partitions (and the rule above).
                run(["udevadm", "settle", "--timeout=30"])
                return name
        if time.time() >= end:
            return None
        n += 1
        if n % 30 == 0:
            say(CUE_ATTACH)      # again, for a host that connected to the console late
        time.sleep(1)


def sysread(path):
    with open(path) as f:
        return f.read().strip()


def disk_parts(name):
    """(the device numbers of the disk and its partitions, the partitions' names)."""
    base = "/sys/block/" + name
    nums, parts = {sysread(base + "/dev")}, []
    for p in sorted(os.listdir(base)):
        if p.startswith(name) and os.path.exists(os.path.join(base, p, "partition")):
            parts.append(p)
            nums.add(sysread(os.path.join(base, p, "dev")))
    return nums, parts


def mounted_devices():
    with open("/proc/self/mountinfo") as f:
        return {line.split()[2] for line in f if len(line.split()) > 2}


def ext_state(dev):
    """'clean' or 'dirty' for an ext2/3/4 filesystem, None for anything else."""
    try:
        with open(dev, "rb") as f:
            sb = os.pread(f.fileno(), 1024, 1024)
    except OSError:
        return None
    if len(sb) < 0x64 or sb[0x38:0x3a] != b"\x53\xef":
        return None
    state = int.from_bytes(sb[0x3a:0x3c], "little")
    incompat = int.from_bytes(sb[0x60:0x64], "little")
    return "dirty" if (incompat & 0x4) or not (state & 1) else "clean"


def real_dir(root, rel):
    """root/rel is a folder and nothing on the way is a symlink: on a mounted old disk an absolute
    link would lead into this unit's own tree."""
    p = root
    for part in rel.split("/"):
        p = os.path.join(p, part)
        try:
            if not stat.S_ISDIR(os.lstat(p).st_mode):
                return False
        except OSError:
            return False
    return True


def real_file(root, rel):
    d = os.path.dirname(rel)
    if d and not real_dir(root, d):
        return False
    try:
        return stat.S_ISREG(os.lstat(os.path.join(root, rel)).st_mode)
    except OSError:
        return False


def old_root_problem(mnt, here):
    """None when mnt holds the root of a unit of this image's model that has run; else why not."""
    if not (real_file(mnt, IDENTITY[0]) and real_file(mnt, IDENTITY[1])):
        return "no VCA identity on it"
    try:
        host_cfg, pool = jload(os.path.join(mnt, IDENTITY[0])), jload(os.path.join(mnt, IDENTITY[1]))
    except (OSError, ValueError):
        return "its VCA identity is unreadable"
    if not identity_ok(host_cfg, pool):
        return "its VCA identity is incomplete"
    model = host_cfg["unitassy"]
    if model not in SUPPORTED_MODELS:
        return "it holds a model this image doesn't take (%s)" % model
    if model != here:
        return "it holds another model (%s; this image is a %s)" % (model, here)
    if not real_dir(mnt, "var/.myroot") or not real_dir(mnt, "var/tmp") or \
            not os.path.lexists(os.path.join(mnt, "usr/bin/python3")):
        return "it isn't a VCA root (no /var/.myroot, /var/tmp or python3)"
    if os.path.lexists(os.path.join(mnt, FLAG)) and not os.path.lexists(os.path.join(mnt, CFG, ".personalized")):
        return "it is a fresh image that never ran"
    return None


def fetch(request, out, seconds=300, device=None):
    """Read the unit on the old disk into the bundle OUT; see the section comment above."""
    need_root()
    if not REQUEST.match(request or ""):
        die("not a carry-over request")
    here = model_here("/")
    if here not in SUPPORTED_MODELS:
        die("this image's model (%s) can't take a carry-over" % here)
    if os.path.lexists(os.path.join("/", CFG, ".personalized")):
        die("this unit has run before; a carry-over goes into a fresh image only")
    final = os.path.abspath(out)
    if os.path.lexists(final):
        die("%s exists; not overwriting it" % out)
    tool = os.path.abspath(__file__)
    fd, part = tempfile.mkstemp(prefix=".carryover-fetch.", dir=os.path.dirname(final))
    os.close(fd)
    os.chmod(part, 0o600)
    mnt, mounts, saved, why = None, [], False, None
    udev_rule(request)
    say(CUE_ATTACH)
    try:
        name = device or find_disk(request, seconds)
        if not name:
            raise Refused("no disk with this request's serial came within %d s" % seconds)
        if sysread("/sys/block/%s/ro" % name) != "1":
            raise Refused("the old disk is attached writable; attach it read-only")
        nums, parts = disk_parts(name)
        if nums & mounted_devices():
            raise Refused("the old disk is in use on this unit")
        mnt = tempfile.mkdtemp(prefix="vca-carryover-old.", dir="/run")
        found, dirty, reasons = False, False, []
        for p in parts or [name]:
            st = ext_state("/dev/" + p)
            if st != "clean":
                dirty = dirty or st == "dirty"
                continue
            if not run(["mount", "-t", "ext4", "-o", "ro,noload,nosuid,nodev", "/dev/" + p, mnt]):
                reasons.append("a partition would not mount")
                continue
            mounts.append(mnt)
            problem = old_root_problem(mnt, here)
            if problem is None:
                found = True
                break
            reasons.append(problem)
            run(["umount", mnt])
            mounts.pop()
        if not found:
            if reasons:
                raise Refused(reasons[0])
            if dirty:
                raise Refused("the old unit wasn't shut down cleanly (its filesystem needs recovery); "
                              "start it, shut it down, then try again")
            raise Refused("no VCA root filesystem on the old disk")
        tmp = os.path.join(mnt, "var/tmp")
        if not run(["mount", "-t", "tmpfs", "-o", "mode=0700,nosuid,nodev", "vca-carryover", tmp]):
            raise Refused("no scratch space for the database copies")
        mounts.append(tmp)
        with open(tool, "rb") as script, open(part, "wb") as sink:
            r = subprocess.run(["chroot", mnt, "/usr/bin/python3", "-I", "-", "save", "-", "--offline"],
                               stdin=script, stdout=sink, stderr=subprocess.PIPE, timeout=1800,
                               env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"})
        if r.returncode != 0:
            err = [l for l in r.stderr.decode("utf-8", "replace").splitlines() if l.strip()]
            raise Refused("saving from the old disk failed (%s)" % (err[-1][:120] if err else "rc %d" % r.returncode))
        saved = True
    except Refused as e:
        why = str(e)
    except (OSError, subprocess.SubprocessError) as e:
        why = "reading the old disk failed (%s)" % type(e).__name__
    finally:
        for m in reversed(mounts):
            if not run(["umount", m]):
                run(["umount", "-l", m])
        if mnt:
            try:
                os.rmdir(mnt)
            except OSError:
                pass
        say(CUE_DETACH)
        udev_rule(None)
        if not saved and os.path.exists(part):
            os.unlink(part)
    if why:
        die(why)
    try:
        _, members, manifest, host_cfg = read_bundle(part)
        if host_cfg["unitassy"] != here:
            raise BundleError("it is for another model")
    except BundleError as e:
        # A whole bundle that doesn't check out stays for a look, root-only, as firstboot keeps one.
        own_root(part)
        os.replace(part, final + ".failed")
        die("the bundle read from the old disk was refused (%s); kept as %s.failed" % (e, os.path.basename(final)))
    own_root(part)
    os.chmod(part, 0o600)
    os.rename(part, final)
    print(summary(members, manifest))
    return 0


# ---- report / wait (on the VM host) -----------------------------------------------------------

def report(record):
    """One line from firstboot's record: counts, and the names of any items that failed."""
    try:
        r = json.load(sys.stdin if record == "-" else open(record, encoding="utf-8"))
        host, vcps = r["host"], r["vcps"]
    except (OSError, ValueError, KeyError, TypeError):
        die("no readable carry-over record")
    bad = [k for k, x in host.items() if not str(x).startswith("ok")]
    bad += ["%s %s" % (v, k) for v, d in sorted(vcps.items()) for k, x in sorted(d.items()) if not str(x).startswith("ok")]
    items = len(host) + sum(len(d) for d in vcps.values())
    print("record: %s, %d host and %d VCP items across %d VCPs, failed=%d%s" % (
        "ok" if not bad and not r.get("failed") else "FAILED", len(host), items - len(host), len(vcps),
        r.get("failed", len(bad)), (": " + ", ".join(bad[:12])) if bad else ""))
    return 1 if bad or r.get("failed") else 0


RESULT = re.compile(r"vca-carryover: result (ok|FAILED)\b[^\r\n]*[\r\n]")
LOGIN = re.compile(r"\blogin: ")
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
LOGIN_GRACE = 60     # seconds a VM that shows a login prompt still has to ask for the old disk
ASKS = re.compile(re.escape(CUE_ATTACH) + r"[^\r\n]*[\r\n]")
DONE = re.compile(re.escape(CUE_DETACH) + r"[^\r\n]*[\r\n]")


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


# ---- attach / detach the old disk (on the VM host) -------------------------------------------

class QMPError(Exception):
    pass


class QMP:
    """A minimal QMP client on a QEMU's unix socket (-qmp unix:PATH,server=on,wait=off)."""

    def __init__(self, path, timeout=30):
        import socket
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.sock.connect(path)
        self.f = self.sock.makefile("rwb")
        self.recv()
        self.cmd("qmp_capabilities")

    def recv(self):
        while True:
            line = self.f.readline()
            if not line:
                raise QMPError("QEMU closed the QMP connection")
            msg = json.loads(line.decode("utf-8", "replace"))
            if "event" not in msg:
                return msg

    def cmd(self, name, **args):
        self.f.write(json.dumps({"execute": name, "arguments": args} if args else {"execute": name}).encode() + b"\n")
        self.f.flush()
        r = self.recv()
        if "error" in r:
            raise QMPError(r["error"].get("desc", "error"))
        return r.get("return")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def image_format(disk):
    """qcow2 or raw, from the file's first bytes; other formats are refused."""
    with open(disk, "rb") as f:
        head = f.read(512)
    if head[:4] == b"QFI\xfb":
        return "qcow2"
    if head[:4] == b"KDMV" or head[:8] == b"vhdxfile" or head[0x40:0x44] == b"\x7f\x10\xda\xbe":
        raise QMPError("the old disk is not qcow2 or raw; convert it first")
    return "raw"


def carry_target(target):
    kind, _, where = (target or "").partition(":")
    if (kind == "qmp" and where) or (kind == "pve" and where.isdigit()):
        return kind, where
    die("a carry target is qmp:SOCKET or pve:VMID")


def qm_config(vmid):
    """The running config of a Proxmox VE VM (pending changes not applied)."""
    r = subprocess.run(["qm", "config", vmid, "--current"], stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    conf = {}
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        k, sep, v = line.partition(": ")
        if sep:
            conf[k] = v
    return conf


def attach(target, disk, request):
    """Hot-plug the old disk into the running new VM, read-only, with the request as its serial."""
    kind, where = carry_target(target)
    if not REQUEST.match(request or ""):
        die("not a carry-over request")
    try:
        if kind == "qmp":
            disk = os.path.abspath(disk)
            fmt = image_format(disk)
            q = QMP(where)
            try:
                # The file node's lock refuses a disk that a running VM holds for writing.
                q.cmd("blockdev-add", **{"node-name": "carry-src", "driver": fmt, "read-only": True,
                                         "file": {"driver": "file", "filename": disk, "read-only": True}})
                try:
                    q.cmd("device_add", driver="scsi-hd", bus="carry-scsi.0", drive="carry-src",
                          id="carry-disk", serial=request)
                except QMPError:
                    q.cmd("blockdev-del", **{"node-name": "carry-src"})
                    raise
            finally:
                q.close()
            return True
        # Proxmox VE: the old VM's volume as scsi1, read-only and left out of backups. A volume
        # that belongs to another VM is never freed when this one is destroyed, and taking it out
        # drops it from the config without listing it as an unused disk.
        if "scsi1" in qm_config(where):
            raise QMPError("VM %s already has a scsi1" % where)
        r = subprocess.run(["qm", "set", where, "--scsi1", "%s,ro=1,serial=%s,backup=0" % (disk, request)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if r.returncode != 0:
            err = r.stderr.decode("utf-8", "replace").strip().splitlines()
            raise QMPError(err[-1] if err else "qm set failed")
        return True
    except (OSError, ValueError, QMPError) as e:
        print("vca-carryover: could not attach the old disk: %s" % e)
        return False


def detach(target, request):
    """Take the old disk out of the new VM again. True when it isn't attached (any more)."""
    kind, where = carry_target(target)
    if kind == "qmp":
        try:
            q = QMP(where)
        except (OSError, ValueError, QMPError):
            return True              # QEMU is gone, and the disk with it
        try:
            try:
                q.cmd("device_del", id="carry-disk")
            except QMPError:
                pass                 # not attached
            for _ in range(30):
                try:
                    q.cmd("blockdev-del", **{"node-name": "carry-src"})
                    return True
                except QMPError as e:
                    if "find" in str(e).lower():
                        return True  # no such node: nothing attached
                    time.sleep(1)    # in use until the device is gone
            print("vca-carryover: could not detach the old disk")
            return False
        except (OSError, ValueError, QMPError) as e:
            print("vca-carryover: could not detach the old disk: %s" % e)
            return False
        finally:
            q.close()
    slots = [k for k, v in qm_config(where).items()
             if re.match(r"^scsi[0-9]+$", k) and ("serial=%s" % request) in v]
    for k in slots:
        subprocess.run(["qm", "set", where, "--delete", k], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    left = [k for k in slots if k in qm_config(where)]
    if left:
        print("vca-carryover: VM %s still has the old disk as %s (the guest kept it); it goes "
              "when the VM stops" % (where, ",".join(left)))
    return not left


def wait(source, seconds=1800, pid=None, carry=None):
    """Follow a serial console until firstboot's result line and, after an ok, the login prompt.
    SOURCE is a file QEMU writes (-serial file:...), read from its start, or unix:PATH for a
    console socket (Proxmox's serial0), read from the moment of connecting. With PID (the VM's
    QEMU), stop waiting as soon as that process is gone. With carry = (TARGET, DISK, REQUEST),
    attach DISK when firstboot asks for it, and detach it when firstboot is done with it or the
    wait ends any other way."""
    import socket
    end = time.time() + seconds
    buf, pos, sock, result, early_login = "", 0, None, None, False
    asked = attached = detached = False
    login_at = None

    def let_go():
        nonlocal detached
        if attached and not detached:
            detached = True
            if detach(carry[0], carry[2]):
                print("vca-carryover: the old disk is detached again")
            sys.stdout.flush()

    try:
        while time.time() < end:
            if pid is not None and not alive(pid):
                if carry and not asked and result is None:
                    print("vca-carryover: the VM (pid %d) stopped without asking for the old disk" % pid)
                    return 6
                print("vca-carryover: the VM (pid %d) stopped before %s" % (
                    pid, "its login prompt" if result else "a carry-over result"))
                return 4
            chunk = b""
            if source.startswith("unix:"):
                if sock is None:
                    try:
                        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        sock.connect(source[5:])
                        sock.settimeout(1)
                    except OSError:
                        sock = None
                        time.sleep(1)
                        continue
                try:
                    chunk = sock.recv(65536)
                    if not chunk:
                        sock.close()
                        sock = None
                except socket.timeout:
                    pass
                except OSError:
                    sock = None
            else:
                try:
                    with open(source, "rb") as f:
                        if os.fstat(f.fileno()).st_size < pos:
                            pos, buf = 0, ""
                        f.seek(pos)
                        chunk = f.read()
                        pos += len(chunk)
                except OSError:
                    pass
                if not chunk:
                    time.sleep(1)
            if chunk:
                buf += ANSI.sub("", chunk.decode("utf-8", "replace"))
            # What the console shows, in order: the request for the old disk, the note that it
            # may go, the result line, the login prompt.
            while True:
                pats = []
                if carry and not asked:
                    pats.append(("ask", ASKS))
                if attached and not detached:
                    pats.append(("done", DONE))
                if result is None:
                    pats.append(("result", RESULT))
                if result is not None or (carry and not asked):
                    pats.append(("login", LOGIN))
                hits = [(m.start(), n, kind, m) for n, (kind, p) in enumerate(pats) for m in [p.search(buf)] if m]
                if not hits:
                    break
                _, _, kind, m = min(hits)
                before, buf = buf[:m.start()], buf[m.end():]
                if kind == "ask":
                    asked = True
                    print("vca-carryover: the new VM asks for the old disk; attaching it read-only")
                    sys.stdout.flush()
                    if not attach(*carry):
                        return 5
                    attached = True
                elif kind == "done":
                    let_go()
                elif kind == "result":
                    result = m.group(0).strip()
                    print(result)
                    sys.stdout.flush()
                    let_go()
                    if m.group(1) != "ok":
                        return 1
                    # A getty that came up before firstboot printed its result has shown its prompt.
                    early_login = bool(LOGIN.search(before)) or login_at is not None
                elif result is None:
                    # A login prompt before any request: an image that doesn't take one, or (if
                    # a getty ever came up early) one that asks shortly; give it LOGIN_GRACE.
                    if login_at is None:
                        login_at = time.time()
                else:
                    print("vca-carryover: the new unit is up (login prompt on its console)")
                    return 0
            if result is not None and early_login:
                print("vca-carryover: the new unit is up (login prompt on its console)")
                return 0
            if carry and not asked and result is None and login_at is not None and \
                    time.time() - login_at >= LOGIN_GRACE:
                print("vca-carryover: the new VM came up without asking for the old disk "
                      "(not a fresh image that takes this carry-over)")
                return 6
            # Keep a tail, so a line cut between two reads is still found whole.
            buf = buf[-4096:]
        if carry and not asked and result is None:
            print("vca-carryover: the new VM didn't ask for the old disk within %d s" % seconds)
            return 6
        if result is None:
            print("vca-carryover: no carry-over result on the console within %d s" % seconds)
            return 2
        print("vca-carryover: carried, but no login prompt on the console within %d s" % seconds)
        return 3
    finally:
        let_go()
        if sock is not None:
            sock.close()


# ---- main -------------------------------------------------------------------------------------

def wait_args(args):
    """(carry, positional) for wait's arguments, or None when they don't parse."""
    carry = None
    if "--carry" in args:
        i = args.index("--carry")
        carry = tuple(args[i + 1:i + 4])
        args = args[:i] + args[i + 4:]
        if len(carry) != 3:
            return None
    if 1 <= len(args) <= 3 and all(a.isdigit() for a in args[1:]):
        return carry, args
    return None


def main(argv):
    if len(argv) < 2 or argv[1] in ("-h", "--help"):
        sys.stdout.write(__doc__)
        return 0 if len(argv) >= 2 else 2
    cmd, args = argv[1], argv[2:]
    if cmd == "save" and len(args) in (1, 2) and (len(args) == 1 or args[1] == "--offline"):
        save(args[0], offline=len(args) == 2)
    elif cmd == "check" and len(args) in (1, 3) and (len(args) == 1 or args[1] == "--root"):
        check(args[0], args[2] if len(args) == 3 else None)
    elif cmd == "stage" and len(args) == 1:
        stage(args[0])
    elif cmd == "unpack" and len(args) == 2:
        unpack(args[0], args[1])
    elif cmd == "apply" and args and args[-1] == "--check" and len(args) in (2, 4) and \
            (len(args) == 2 or args[1] == "--root"):
        problems = check_apply(args[0], args[2] if len(args) == 4 else "/")
        if problems:
            sys.stderr.write("vca-carryover: can't restore %s\n" % ", ".join(problems[:8]))
            return 1
        print("ok: every item can be restored")
    elif cmd == "apply" and len(args) in (1, 3) and (len(args) == 1 or args[1] == "--root"):
        return apply(args[0], args[2] if len(args) == 3 else "/")
    elif cmd == "fetch" and len(args) in (2, 3) and (len(args) == 2 or args[2].isdigit()):
        return fetch(args[0], args[1], int(args[2]) if len(args) == 3 else 300)
    elif cmd == "report" and len(args) == 1:
        return report(args[0])
    elif cmd == "wait" and wait_args(args):
        carry, args = wait_args(args)
        return wait(args[0], int(args[1]) if len(args) > 1 else 1800,
                    int(args[2]) if len(args) > 2 else None, carry)
    elif cmd == "attach" and len(args) == 3:
        return 0 if attach(*args) else 1
    elif cmd == "detach" and len(args) == 2:
        return 0 if detach(*args) else 1
    else:
        sys.stderr.write(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
