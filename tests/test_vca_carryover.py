"""Tests of scripts/vca-firstboot/vca-carryover.py: save, check, stage, unpack and apply on
throwaway folder trees (no VM, no root: the root check is switched off and owners stay the
test user's)."""
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import stat
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(os.path.dirname(HERE), "scripts", "vca-firstboot", "vca-carryover.py")

spec = importlib.util.spec_from_file_location("vca_carryover", TOOL)
vc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vc)
vc.need_root = lambda: None

MAC = "00:00:5E:00:53:%02X"
DHCP_INFO = "var/extron/network/dhcp_info"
OLD_ADDR = "192.0.2.10"     # documentation addresses (RFC 5737)


def write(root, rel, text, mode=0o644):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)
    os.chmod(p, mode)
    return p


def make_db(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    c = sqlite3.connect(path)
    c.execute("create table if not exists tbl_data (bucket text, key text, value text)")
    c.execute("delete from tbl_data")
    c.executemany("insert into tbl_data values (?, ?, ?)", rows)
    c.commit()
    c.close()
    os.chmod(path, 0o640)


def db_rows(path):
    c = sqlite3.connect(path)
    try:
        return sorted(c.execute("select bucket, key, value from tbl_data"))
    finally:
        c.close()


def make_unit(root, tag, serial, vcps=(0,), extra_host_account=None, extra_vcp_account=None, dhcp_addr=None):
    """A minimal VCA tree: identity, accounts, hostname, licenses, xstore, keys, VCP folders, and
    the last DHCP address folder (empty, as on a sealed image, unless dhcp_addr is given)."""
    write(root, "opt/extron_config/vca_config.json",
          json.dumps({"unitassy": "60-1963-01", "ethaddr": MAC % 1, "unitser": serial}), 0o600)
    write(root, "opt/extron_config/mac_pool.json", json.dumps(
        {"unitassy": "60-1838-01", "container_array": [
            {"ethaddr": MAC % (16 + i), "unitser": "%s%d" % (serial, i)} for i in range(3)]}), 0o600)
    accounts = ["root", "admin", "user", "nortxe54726f4e"] + ([extra_host_account] if extra_host_account else [])
    write(root, "etc/passwd", "".join("%s:x:%d:%d:u:/:/bin/sh\n" % (a, i, i) for i, a in enumerate(accounts)))
    write(root, "etc/group", "".join("%s:x:%d:\n" % (a, i) for i, a in enumerate(accounts)))
    write(root, "etc/shadow", "".join("%s:pw-%s-%s::::::\n" % (a, tag, a) for a in accounts), 0o640)
    write(root, "etc/shadow-", "".join("%s:pw-%s-%s::::::\n" % (a, tag, a) for a in accounts), 0o600)
    write(root, "etc/hostname", "host-%s\n" % tag)
    write(root, "etc/licenses/licenses.cfg", "catalog-%s\n" % tag)
    write(root, "etc/licenses/feat-%s/lic_args" % tag, "args-%s\n" % tag)
    os.chmod(os.path.join(root, "etc/licenses/feat-%s" % tag), 0o700)
    make_db(os.path.join(root, "var/extron/xstore/xstore.db"), [("cfg.box", "/unit/name", tag)])
    write(root, "etc/certs_temp/encr_pphrase_r", "pp-%s\n" % tag, 0o600)
    write(root, "etc/nginx/iplp.key", "tlskey-%s\n" % tag, 0o600)
    write(root, "etc/nginx/iplp.crt", "tlscrt-%s\n" % tag)
    write(root, "etc/ssh/ssh_host_ed25519_key", "sshkey-%s\n" % tag, 0o600)
    write(root, "etc/ssh/ssh_host_ed25519_key.pub", "sshpub-%s\n" % tag)
    write(root, "etc/ssh/sshd_config", "config-%s\n" % tag)
    write(root, "root/.ssh/authorized_keys", "ak-%s\n" % tag, 0o600)
    write(root, "var/.myroot/version", "1.02.0000-b019-%s-VCA\n" % tag)
    os.makedirs(os.path.join(root, DHCP_INFO), 0o755, exist_ok=True)
    if dhcp_addr:
        write(root, DHCP_INFO + "/eth0.addr", dhcp_addr + "\n")
    for v in vcps:
        c = "var/.myroot/VCP%dprojc/" % v
        vacc = ["root", "admin", "nortxe54726f4e"] + ([extra_vcp_account] if extra_vcp_account else [])
        write(root, c + "etc/passwd", "".join("%s:x:%d:%d:u:/:/bin/sh\n" % (a, i, i) for i, a in enumerate(vacc)))
        write(root, c + "etc/group", "".join("%s:x:%d:\n" % (a, i) for i, a in enumerate(vacc)))
        write(root, c + "etc/shadow", "".join("%s:vpw-%s-%s::::::\n" % (a, tag, a) for a in vacc), 0o640)
        write(root, c + "etc/hostname", "vcp%d-%s\n" % (v, tag))
        write(root, c + "etc/licenses/link/lic_args", "vlic-%s\n" % tag)
        write(root, c + "var/log/messages", "log-%s\n" % tag)
        make_db(os.path.join(root, c + "var/extron/xstore/xstore.db"), [("cfg.vcp", "/name", "%s-%d" % (tag, v))])
        os.makedirs(os.path.join(root, c + "var/nortxe/.proj/eup"), exist_ok=True)
        os.chmod(os.path.join(root, c + "var/nortxe"), 0o777)
        write(root, c + DHCP_INFO + "/eth0.addr", "198.51.100.%d\n" % (10 + v))


def quiet(fn, *args, **kw):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = fn(*args, **kw)
    return rc, out.getvalue(), err.getvalue()


class CarryOver(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = self.tmp.name
        self.a = os.path.join(self.t, "a")
        self.b = os.path.join(self.t, "b")
        make_unit(self.a, "old", "AAA1111", vcps=(0, 1), extra_host_account="olduser", dhcp_addr=OLD_ADDR)
        write(self.a, "var/.myroot/VCP0projc/var/nortxe/.proj/manifest.json", '{"version": 2}\n')
        write(self.a, "var/.myroot/VCP0projc/var/nortxe/.proj/eup/main.py", "print('carried')\n")
        os.symlink(".proj/eup/main.py", os.path.join(self.a, "var/.myroot/VCP0projc/var/nortxe/link"))
        # a paired backup's redundancy folder: sessions.json and a copy of the main's VCP0 data
        write(self.a, "var/nortxe/redundancy/sessions.json", '{"vcparray": []}\n', 0o644)
        write(self.a, "var/nortxe/redundancy/VCP0/.proj/manifest.json", '{"main": 1}\n')
        os.chmod(os.path.join(self.a, "var/nortxe/redundancy"), 0o777)
        make_unit(self.b, "new", "BBB2222", vcps=(0,), extra_host_account="_newsys")
        self.bundle = os.path.join(self.t, "bundle.tgz")
        quiet(vc.save, self.bundle, root=self.a)

    def tearDown(self):
        self.tmp.cleanup()

    def unpacked(self):
        d = os.path.join(self.t, "u")
        os.mkdir(d)
        quiet(vc.unpack, self.bundle, d)
        return d

    def read(self, root, rel):
        with open(os.path.join(root, rel)) as f:
            return f.read()

    def test_save_is_root_only_and_holds_the_keep_list(self):
        self.assertEqual(stat.S_IMODE(os.stat(self.bundle).st_mode), 0o600)
        with tarfile.open(self.bundle) as t:
            names = set(t.getnames())
            manifest = json.load(t.extractfile("manifest.json"))
        for want in ("host/etc/shadow", "host/etc/passwd", "host/etc/group", "host/etc/hostname",
                     "host/etc/licenses", "host/var/extron/xstore/xstore.db",
                     "host/opt/extron_config/vca_config.json", "host/opt/extron_config/mac_pool.json",
                     "host/etc/ssh/ssh_host_ed25519_key", "host/etc/nginx/iplp.key", "host/root/.ssh",
                     "host/var/nortxe/redundancy/sessions.json",
                     "host/var/nortxe/redundancy/VCP0/.proj/manifest.json",
                     "vcp/VCP0projc/nortxe/.proj/eup/main.py", "vcp/VCP0projc/xstore/xstore.db",
                     "vcp/VCP0projc/licenses/link/lic_args", "vcp/VCP0projc/log/messages",
                     "vcp/VCP0projc/hostname", "vcp/VCP0projc/userAcct.tar", "vcp/VCP1projc/userAcct.tar",
                     "host/" + DHCP_INFO, "host/" + DHCP_INFO + "/eth0.addr"):
            self.assertIn(want, names)
        self.assertNotIn("host/etc/ssh/sshd_config", names)
        self.assertFalse([n for n in names if n.startswith("vcp/") and "dhcp" in n], "no VCP's last address")
        self.assertEqual(sorted(manifest["vcps"]), ["VCP0projc", "VCP1projc"])
        rc, out, _ = quiet(vc.check, self.bundle)
        self.assertTrue(out.startswith("ok format=1 "), out)
        self.assertIn("vcps=2", out)

    def test_apply_restores_each_item(self):
        rc, out, err = quiet(vc.apply, self.unpacked(), self.b)
        self.assertEqual(rc, 1, "VCP1 is not on the new image, so one item fails")
        shadow = self.read(self.b, "etc/shadow")
        self.assertIn("admin:pw-old-admin:", shadow)
        self.assertIn("root:pw-old-root:", shadow)
        self.assertIn("_newsys:pw-new-_newsys:", shadow, "the image's own accounts stay")
        self.assertNotIn("olduser", shadow, "accounts the image lacks are not added")
        self.assertEqual(self.read(self.b, "etc/shadow-"), shadow)
        self.assertIn("_newsys", self.read(self.b, "etc/passwd"), "passwd stays the image's")
        self.assertEqual(self.read(self.b, "etc/hostname"), "host-old\n")
        self.assertEqual(self.read(self.b, "etc/licenses/feat-old/lic_args"), "args-old\n")
        self.assertEqual(self.read(self.b, "etc/licenses/licenses.cfg"), "catalog-old\n")
        self.assertTrue(os.path.exists(os.path.join(self.b, "etc/licenses/feat-new/lic_args")))
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.b, "etc/licenses/feat-old")).st_mode), 0o700)
        self.assertEqual(db_rows(os.path.join(self.b, "var/extron/xstore/xstore.db")), [("cfg.box", "/unit/name", "old")])
        self.assertEqual(self.read(self.b, "etc/ssh/ssh_host_ed25519_key"), "sshkey-old\n")
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.b, "etc/ssh/ssh_host_ed25519_key")).st_mode), 0o600)
        self.assertEqual(self.read(self.b, "etc/ssh/sshd_config"), "config-new\n")
        self.assertEqual(self.read(self.b, "etc/nginx/iplp.key"), "tlskey-old\n")
        self.assertEqual(self.read(self.b, "etc/certs_temp/encr_pphrase_r"), "pp-old\n")
        self.assertEqual(self.read(self.b, "root/.ssh/authorized_keys"), "ak-old\n")
        self.assertEqual(self.read(self.b, "var/nortxe/redundancy/sessions.json"), '{"vcparray": []}\n')
        self.assertEqual(self.read(self.b, "var/nortxe/redundancy/VCP0/.proj/manifest.json"), '{"main": 1}\n')
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.b, "var/nortxe/redundancy")).st_mode), 0o777)
        self.assertEqual(rec_host(self.b)["var/nortxe/redundancy"], "ok")
        self.assertEqual(self.read(self.b, DHCP_INFO + "/eth0.addr"), OLD_ADDR + "\n")
        self.assertEqual(rec_host(self.b)[DHCP_INFO], "ok")
        c = "var/.myroot/VCP0projc/"
        self.assertEqual(self.read(self.b, c + DHCP_INFO + "/eth0.addr"), "198.51.100.10\n",
                         "the image's own VCP files are left to firstboot's VCP reset")
        self.assertEqual(self.read(self.b, c + "var/nortxe/.proj/eup/main.py"), "print('carried')\n")
        self.assertEqual(os.readlink(os.path.join(self.b, c + "var/nortxe/link")), ".proj/eup/main.py")
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.b, c + "var/nortxe")).st_mode), 0o777)
        self.assertEqual(db_rows(os.path.join(self.b, c + "var/extron/xstore/xstore.db")), [("cfg.vcp", "/name", "old-0")])
        self.assertEqual(self.read(self.b, c + "etc/licenses/link/lic_args"), "vlic-old\n")
        self.assertEqual(self.read(self.b, c + "var/log/messages"), "log-old\n")
        self.assertEqual(self.read(self.b, c + "etc/hostname"), "vcp0-old\n")
        self.assertIn("admin:vpw-old-admin:", self.read(self.b, c + "etc/shadow"))
        rec = json.load(open(os.path.join(self.b, vc.RECORD)))
        self.assertEqual(rec["failed"], 1)
        self.assertEqual(rec["vcps"]["VCP0projc"]["accounts"], "ok")
        self.assertTrue(rec["vcps"]["VCP1projc"]["container"].startswith("absent"))
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.b, vc.RECORD)).st_mode), 0o600)
        blob = json.dumps(rec)
        for secret in ("pw-old", "AAA1111", "sshkey", "tlskey"):
            self.assertNotIn(secret, blob)

    def test_vcp_accounts_merge_when_the_image_has_other_accounts(self):
        b2 = os.path.join(self.t, "b2")
        make_unit(b2, "new", "BBB2222", vcps=(0,), extra_vcp_account="newsvc")
        quiet(vc.apply, self.unpacked(), b2)
        c = "var/.myroot/VCP0projc/etc/"
        self.assertIn("newsvc", self.read(b2, c + "passwd"))
        self.assertIn("admin:vpw-old-admin:", self.read(b2, c + "shadow"))
        self.assertIn("newsvc:vpw-new-newsvc:", self.read(b2, c + "shadow"))
        rec = json.load(open(os.path.join(b2, vc.RECORD)))
        self.assertEqual(rec["vcps"]["VCP0projc"]["accounts"], "ok (merged)")

    def test_apply_never_writes_through_a_symlink(self):
        outside = os.path.join(self.t, "outside")
        os.mkdir(outside)
        n = os.path.join(self.b, "var/.myroot/VCP0projc/var/nortxe/.proj")
        os.rmdir(os.path.join(n, "eup"))
        os.rmdir(n)
        os.symlink(outside, n)
        rc, out, err = quiet(vc.apply, self.unpacked(), self.b)
        self.assertEqual(os.listdir(outside), [])
        rec = json.load(open(os.path.join(self.b, vc.RECORD)))
        self.assertTrue(rec["vcps"]["VCP0projc"]["nortxe"].startswith("ok"))
        self.assertFalse(os.path.islink(n), "the link was replaced by the saved folder")

    def test_an_empty_redundancy_folder_is_carried(self):
        # an unpaired unit can have the folder with nothing in it; the carry-over still lists it
        # as a member
        c = os.path.join(self.t, "c")
        make_unit(c, "old", "CCC3333", vcps=(0,))
        os.makedirs(os.path.join(c, "var/nortxe/redundancy"))
        out = os.path.join(self.t, "c.tgz")
        quiet(vc.save, out, root=c)
        with tarfile.open(out) as t:
            self.assertIn("host/var/nortxe/redundancy", t.getnames())
            self.assertIn("var/nortxe/redundancy", json.load(t.extractfile("manifest.json"))["host"])

    def test_last_dhcp_address_goes_back_as_stock_leaves_it(self):
        # udhcpc's default.script leaves dhcp_info 0755 and eth0.addr 0644, root's; the restore
        # gives them back with the saved owner and mode, over a folder the image made otherwise
        os.chmod(os.path.join(self.a, DHCP_INFO), 0o755)
        os.chmod(os.path.join(self.a, DHCP_INFO, "eth0.addr"), 0o644)
        os.unlink(self.bundle)
        quiet(vc.save, self.bundle, root=self.a)
        os.chmod(os.path.join(self.b, DHCP_INFO), 0o700)
        write(self.b, DHCP_INFO + "/eth0.addr", "203.0.113.5\n", 0o600)
        quiet(vc.apply, self.unpacked(), self.b)
        d, f = os.path.join(self.b, DHCP_INFO), os.path.join(self.b, DHCP_INFO, "eth0.addr")
        self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(os.stat(f).st_mode), 0o644)
        self.assertEqual((os.stat(f).st_uid, os.stat(f).st_gid), (os.getuid(), os.getgid()))
        self.assertEqual(self.read(self.b, DHCP_INFO + "/eth0.addr"), OLD_ADDR + "\n")

    def test_last_dhcp_address_onto_an_image_without_the_folder(self):
        shutil.rmtree(os.path.join(self.b, "var/extron/network"))
        self.assertEqual(vc.check_apply(self.unpacked(), self.b), ["VCP1projc (not on this image)"])
        quiet(vc.apply, self.unpacked2(), self.b)
        self.assertEqual(self.read(self.b, DHCP_INFO + "/eth0.addr"), OLD_ADDR + "\n")
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.b, "var/extron/network")).st_mode), 0o755)

    def test_static_and_older_units(self):
        # a static unit: platform_networking deleted eth0.addr, the folder stays (carried empty)
        c = os.path.join(self.t, "c")
        make_unit(c, "old", "CCC3333", vcps=(0,))
        out = os.path.join(self.t, "c.tgz")
        quiet(vc.save, out, root=c)
        with tarfile.open(out) as t:
            names = t.getnames()
        self.assertIn("host/" + DHCP_INFO, names)
        self.assertNotIn("host/" + DHCP_INFO + "/eth0.addr", names)
        u = tempfile.mkdtemp(dir=self.t)
        quiet(vc.unpack, out, u)
        quiet(vc.apply, u, self.b)
        self.assertEqual(os.listdir(os.path.join(self.b, DHCP_INFO)), [])
        self.assertEqual(rec_host(self.b)[DHCP_INFO], "ok")
        # a unit that never had the folder: nothing saved, nothing restored, no item in the record
        shutil.rmtree(os.path.join(c, "var/extron/network"))
        os.unlink(out)
        quiet(vc.save, out, root=c)
        with tarfile.open(out) as t:
            self.assertFalse([n for n in t.getnames() if "dhcp_info" in n])
            self.assertNotIn(DHCP_INFO, json.load(t.extractfile("manifest.json"))["host"])

    def test_stage_installs_and_arms(self):
        write(self.b, "usr/local/sbin/vca-firstboot.sh", "#!/bin/sh\n", 0o755)
        quiet(vc.stage, self.bundle, root=self.b)
        p = os.path.join(self.b, vc.BUNDLE_PATH)
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        self.assertTrue(os.path.exists(os.path.join(self.b, vc.FLAG)))

    def test_apply_check_says_what_cannot_go_back_and_writes_nothing(self):
        before = sorted(os.walk(self.b))
        problems = vc.check_apply(self.unpacked(), self.b)
        self.assertEqual(problems, ["VCP1projc (not on this image)"])
        self.assertEqual(sorted(os.walk(self.b)), before, "the check writes nothing")
        b2 = os.path.join(self.t, "b2")
        make_unit(b2, "new", "BBB2222", vcps=(0, 1))
        self.assertEqual(vc.check_apply(self.unpacked2(), b2), [])
        # a file where a folder of an item's path belongs, and a VCP's accounts that aren't files
        lic = os.path.join(b2, "etc/licenses")
        shutil.rmtree(os.path.join(b2, "var/nortxe"), ignore_errors=True)
        write(b2, "var/nortxe", "not a folder\n")
        os.unlink(os.path.join(b2, "var/.myroot/VCP1projc/etc/group"))
        problems = vc.check_apply(self.unpacked2(), b2)
        self.assertIn("host var/nortxe/redundancy", problems)
        self.assertIn("VCP1projc accounts", problems)
        self.assertTrue(os.path.isdir(lic))

    def unpacked2(self):
        d = tempfile.mkdtemp(dir=self.t)
        quiet(vc.unpack, self.bundle, d)
        return d

    def test_offline_save_reads_the_databases_without_writing_beside_them(self):
        # A powered-off disk mounted read-only: SQLite can't open the database in place, and a
        # write-ahead log left by the old unit is folded into the copy.
        db = os.path.join(self.a, "var/extron/xstore/xstore.db")
        live = os.path.join(self.t, "live.db")
        c = sqlite3.connect(live)
        c.execute("pragma journal_mode=wal")
        c.execute("pragma wal_autocheckpoint=0")
        c.execute("create table tbl_data (bucket text, key text, value text)")
        c.execute("insert into tbl_data values ('cfg.box', '/unit/wal', 'in the log')")
        c.commit()
        # the files as a unit that lost power leaves them: the row is only in the log
        shutil.copyfile(live, db)
        shutil.copyfile(live + "-wal", db + "-wal")
        c.close()
        xdir = os.path.dirname(db)
        listing = sorted(os.listdir(xdir))
        os.chmod(xdir, 0o555)
        out = os.path.join(self.t, "offline.tgz")
        try:
            quiet(vc.save, out, root=self.a, offline=True)
        finally:
            os.chmod(xdir, 0o755)
        self.assertEqual(sorted(os.listdir(xdir)), listing, "nothing written beside the database")
        d = os.path.join(self.t, "off")
        os.mkdir(d)
        quiet(vc.unpack, out, d)
        self.assertEqual(db_rows(os.path.join(d, "host/var/extron/xstore/xstore.db")),
                         [("cfg.box", "/unit/wal", "in the log")])
        self.assertEqual(sorted(os.listdir(os.path.join(d, "host/var/extron/xstore"))), ["xstore.db"])

    def test_old_root_checks(self):
        here = "60-1963-01"
        os.makedirs(os.path.join(self.a, "var/tmp"), exist_ok=True)
        write(self.a, "usr/bin/python3", "#!/bin/false\n", 0o755)
        write(self.a, vc.CFG + "/.personalized", "")
        self.assertIsNone(vc.old_root_problem(self.a, here))
        self.assertIn("another model", vc.old_root_problem(self.a, "60-0000-01"))
        write(self.a, vc.FLAG, "")
        os.unlink(os.path.join(self.a, vc.CFG, ".personalized"))
        self.assertIn("never ran", vc.old_root_problem(self.a, here))
        os.unlink(os.path.join(self.a, vc.FLAG))
        write(self.a, vc.IDENTITY[0], json.dumps({"unitassy": "60-0000-01", "ethaddr": MAC % 1, "unitser": "S"}))
        self.assertIn("doesn't take", vc.old_root_problem(self.a, here))
        os.unlink(os.path.join(self.a, vc.IDENTITY[0]))
        os.symlink("/" + vc.IDENTITY[0], os.path.join(self.a, vc.IDENTITY[0]))
        self.assertEqual(vc.old_root_problem(self.a, here), "no VCA identity on it",
                         "a symlink on the old disk is never followed into this unit's own files")
        empty = os.path.join(self.t, "empty")
        os.mkdir(empty)
        self.assertEqual(vc.old_root_problem(empty, here), "no VCA identity on it")

    def test_stage_refuses_another_model(self):
        write(self.b, "usr/local/sbin/vca-firstboot.sh", "#!/bin/sh\n", 0o755)
        write(self.b, "opt/extron_config/vca_config.json", json.dumps({"unitassy": "60-0000-01", "unitser": "X", "ethaddr": MAC % 2}))
        with self.assertRaises(SystemExit):
            quiet(vc.stage, self.bundle, root=self.b)
        self.assertFalse(os.path.exists(os.path.join(self.b, vc.BUNDLE_PATH)))


def rec_host(root):
    with open(os.path.join(root, vc.RECORD)) as f:
        return json.load(f)["host"]


class ReportAndWait(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_report(self):
        p = write(self.t, "rec.json", json.dumps({"failed": 1, "host": {"accounts": "ok", "etc/hostname": "ok"},
                                                 "vcps": {"VCP0projc": {"nortxe": "ok"},
                                                          "VCP9projc": {"container": "absent on this image; not restored"}}}))
        rc, out, _ = quiet(vc.report, p)
        self.assertEqual(rc, 1)
        self.assertIn("record: FAILED, 2 host and 2 VCP items across 2 VCPs, failed=1: VCP9projc container", out)
        write(self.t, "rec.json", json.dumps({"failed": 0, "host": {"accounts": "ok"}, "vcps": {"VCP0projc": {"log": "ok"}}}))
        rc, out, _ = quiet(vc.report, p)
        self.assertEqual((rc, out.strip()), (0, "record: ok, 1 host and 1 VCP items across 1 VCPs, failed=0"))

    def log(self, text):
        p = os.path.join(self.t, "serial.log")
        with open(p, "w") as f:
            f.write(text)
        return p

    def test_wait_on_a_log_file(self):
        boot = "[    1.0] Linux\r\n\x1b[0;32m  OK  \x1b[0m] Started x\r\n"
        ok = "vca-carryover: result ok: applied host_items=11 vcp_items=40 vcps=5 failed=0\r\n"
        login = "\r\nunit-a login: "
        rc, out, _ = quiet(vc.wait, self.log(boot + ok + "more\r\n" + login), 5)
        self.assertEqual(rc, 0, out)
        self.assertIn("result ok: applied host_items=11", out)
        self.assertNotIn("unit-a", out, "the hostname from the login prompt is never printed")
        rc, out, _ = quiet(vc.wait, self.log(boot + login + "vca-carryover: result FAILED: applied failed=2\r\n"), 5)
        self.assertEqual(rc, 1, "a login prompt before the result doesn't count; FAILED ends the wait")
        rc, out, _ = quiet(vc.wait, self.log(boot + ok), 2)
        self.assertEqual(rc, 3)
        rc, out, _ = quiet(vc.wait, self.log(boot), 2)
        self.assertEqual(rc, 2)

    def test_wait_edges(self):
        import subprocess
        boot = "[    1.0] Linux\r\n"
        ok = "vca-carryover: result ok: applied failed=0\r\n"
        rc, out, _ = quiet(vc.wait, self.log(boot + "\r\nunit-a login: " + ok), 2)
        self.assertEqual(rc, 0, "a getty that came up first counts once the result is ok")
        rc, out, _ = quiet(vc.wait, self.log(boot + "vca-carryover: result ok: applied host_it"), 2)
        self.assertEqual(rc, 2, "half a result line is not a result")
        p = subprocess.Popen(["true"])
        p.wait()
        rc, out, _ = quiet(vc.wait, self.log(boot), 30, p.pid)
        self.assertEqual(rc, 4, "a VM that is gone ends the wait at once")

    def test_wait_on_a_console_socket(self):
        import socket
        import threading
        path = os.path.join(self.t, "serial0")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(1)

        def serve():
            conn, _ = srv.accept()
            for part in (b"booting\r\n", b"vca-carryover: result ok: applied failed=0\r\n", b"x login: "):
                conn.sendall(part)
            conn.recv(1)
            conn.close()

        th = threading.Thread(target=serve, daemon=True)
        th.start()
        rc, out, _ = quiet(vc.wait, "unix:" + path, 10)
        srv.close()
        self.assertEqual(rc, 0, out)


class CarryWait(unittest.TestCase):
    """wait --carry: attach on the request, detach when the new unit is done with the disk."""
    REQ = "vcacarry0123456789ab"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = self.tmp.name
        self.calls = []
        self.attach_ok = True
        self.saved = (vc.attach, vc.detach)
        vc.attach = lambda target, disk, req: self.calls.append(("attach", target, disk, req)) or self.attach_ok
        vc.detach = lambda target, req: self.calls.append(("detach", target, req)) or True

    def tearDown(self):
        vc.attach, vc.detach = self.saved
        self.tmp.cleanup()

    def run_log(self, text, seconds=3, pid=None):
        p = os.path.join(self.t, "serial.log")
        with open(p, "w") as f:
            f.write(text)
        return quiet(vc.wait, p, seconds, pid, ("qmp:/x", "/old.qcow2", self.REQ))

    def test_attach_on_request_and_detach_when_done(self):
        rc, out, _ = self.run_log("boot\r\n" + vc.CUE_ATTACH + "\r\nsd 0:0:1:0: [sdb]\r\n" + vc.CUE_DETACH +
                                  "\r\nvca-carryover: result ok: applied failed=0\r\nx login: ")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.calls, [("attach", "qmp:/x", "/old.qcow2", self.REQ), ("detach", "qmp:/x", self.REQ)])

    def test_detach_on_a_failed_result_too(self):
        rc, out, _ = self.run_log(vc.CUE_ATTACH + "\r\nvca-carryover: result FAILED: no VCA root; nothing restored\r\n")
        self.assertEqual(rc, 1)
        self.assertEqual([c[0] for c in self.calls], ["attach", "detach"])

    def test_a_vm_that_never_asks(self):
        grace = vc.LOGIN_GRACE
        vc.LOGIN_GRACE = 1
        try:
            rc, out, _ = self.run_log("boot\r\nx login: ", seconds=10)
            self.assertEqual(rc, 6, "a login prompt and no request after it: not a fresh image that takes one")
            self.assertIn("came up without asking", out)
            self.assertEqual(self.calls, [])
            # a request that still comes after an early prompt is served
            rc, out, _ = self.run_log("x login: \r\n" + vc.CUE_ATTACH + "\r\n" + vc.CUE_DETACH +
                                      "\r\nvca-carryover: result ok: applied failed=0\r\n", seconds=10)
            self.assertEqual(rc, 0, out)
            self.assertEqual([c[0] for c in self.calls], ["attach", "detach"])
            self.calls.clear()
        finally:
            vc.LOGIN_GRACE = grace
        rc, out, _ = self.run_log("boot\r\n", seconds=2)
        self.assertEqual(rc, 6)
        import subprocess
        p = subprocess.Popen(["true"])
        p.wait()
        rc, out, _ = self.run_log("boot\r\n", seconds=10, pid=p.pid)
        self.assertEqual(rc, 6)

    def test_failed_attach(self):
        self.attach_ok = False
        rc, out, _ = self.run_log(vc.CUE_ATTACH + "\r\n")
        self.assertEqual(rc, 5)
        self.assertEqual([c[0] for c in self.calls], ["attach"], "nothing attached, nothing to detach")

    def test_request_repeated_and_detach_once(self):
        rc, out, _ = self.run_log((vc.CUE_ATTACH + "\r\n") * 3 + vc.CUE_DETACH + "\r\n" +
                                  "vca-carryover: result ok: applied failed=0\r\nx login: ")
        self.assertEqual(rc, 0)
        self.assertEqual([c[0] for c in self.calls], ["attach", "detach"])

    def test_args(self):
        self.assertEqual(vc.wait_args(["unix:/s", "60", "123", "--carry", "pve:9", "local:vm-1-disk-0", self.REQ]),
                         (("pve:9", "local:vm-1-disk-0", self.REQ), ["unix:/s", "60", "123"]))
        self.assertEqual(vc.wait_args(["log"]), (None, ["log"]))
        self.assertIsNone(vc.wait_args(["log", "--carry", "pve:9"]))
        self.assertIsNone(vc.wait_args(["log", "x"]))


class FakeQMP:
    """A QMP server on a unix socket that answers like QEMU and records the commands."""

    def __init__(self, path, fail=()):
        import socket
        import threading
        self.cmds, self.fail = [], set(fail)
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(path)
        self.srv.listen(4)
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            f = conn.makefile("rwb")
            f.write(b'{"QMP": {"version": {}, "capabilities": []}}\n')
            f.flush()
            for line in f:
                msg = json.loads(line)
                self.cmds.append((msg["execute"], msg.get("arguments", {})))
                if msg["execute"] in self.fail:
                    f.write(b'{"error": {"class": "GenericError", "desc": "Cannot find device"}}\n')
                else:
                    f.write(b'{"event": "X"}\n{"return": {}}\n')
                f.flush()
            conn.close()

    def close(self):
        self.srv.close()


class AttachDetach(unittest.TestCase):
    REQ = "vcacarry0123456789ab"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = self.tmp.name
        self.sock = os.path.join(self.t, "qmp")
        self.disk = os.path.join(self.t, "old.qcow2")
        with open(self.disk, "wb") as f:
            f.write(b"QFI\xfb" + b"\0" * 508)

    def tearDown(self):
        self.tmp.cleanup()

    def test_attach_read_only_with_the_request_as_serial(self):
        q = FakeQMP(self.sock)
        rc, out, _ = quiet(vc.attach, "qmp:" + self.sock, self.disk, self.REQ)
        q.close()
        self.assertTrue(rc, out)
        names = [c[0] for c in q.cmds]
        self.assertEqual(names, ["qmp_capabilities", "blockdev-add", "device_add"])
        add = q.cmds[1][1]
        self.assertEqual((add["driver"], add["read-only"], add["file"]["read-only"], add["file"]["filename"]),
                         ("qcow2", True, True, self.disk))
        self.assertEqual((q.cmds[2][1]["serial"], q.cmds[2][1]["bus"]), (self.REQ, "carry-scsi.0"))

    def test_detach_and_detach_again(self):
        q = FakeQMP(self.sock)
        self.assertTrue(quiet(vc.detach, "qmp:" + self.sock, self.REQ)[0])
        self.assertEqual([c[0] for c in q.cmds], ["qmp_capabilities", "device_del", "blockdev-del"])
        q.close()
        q = FakeQMP(os.path.join(self.t, "qmp2"), fail=("device_del", "blockdev-del"))
        self.assertTrue(quiet(vc.detach, "qmp:" + os.path.join(self.t, "qmp2"), self.REQ)[0],
                        "nothing attached counts as detached")
        q.close()
        self.assertTrue(quiet(vc.detach, "qmp:" + os.path.join(self.t, "gone"), self.REQ)[0],
                        "no QEMU, no disk")

    def test_a_refused_device_takes_its_node_back(self):
        q = FakeQMP(self.sock, fail=("device_add",))
        rc, out, _ = quiet(vc.attach, "qmp:" + self.sock, self.disk, self.REQ)
        q.close()
        self.assertFalse(rc)
        self.assertEqual([c[0] for c in q.cmds], ["qmp_capabilities", "blockdev-add", "device_add", "blockdev-del"])

    def test_formats_and_requests(self):
        raw = os.path.join(self.t, "old.raw")
        with open(raw, "wb") as f:
            f.write(b"\0" * 512)
        self.assertEqual(vc.image_format(raw), "raw")
        vmdk = os.path.join(self.t, "old.vmdk")
        with open(vmdk, "wb") as f:
            f.write(b"KDMV" + b"\0" * 508)
        with self.assertRaises(vc.QMPError):
            vc.image_format(vmdk)
        with self.assertRaises(SystemExit):
            quiet(vc.attach, "qmp:" + self.sock, self.disk, "not-a-request")
        with self.assertRaises(SystemExit):
            quiet(vc.attach, "nfs:x", self.disk, self.REQ)


class Superblock(unittest.TestCase):
    def test_ext_state(self):
        with tempfile.NamedTemporaryFile() as f:
            sb = bytearray(2048)
            sb[1024 + 0x38:1024 + 0x3a] = b"\x53\xef"
            sb[1024 + 0x3a:1024 + 0x3c] = (1).to_bytes(2, "little")
            f.write(sb)
            f.flush()
            self.assertEqual(vc.ext_state(f.name), "clean")
            sb[1024 + 0x60:1024 + 0x64] = (0x4 | 0x2).to_bytes(4, "little")
            f.seek(0)
            f.write(sb)
            f.flush()
            self.assertEqual(vc.ext_state(f.name), "dirty", "the journal needs recovery")
            sb[1024 + 0x60:1024 + 0x64] = (0x2).to_bytes(4, "little")
            sb[1024 + 0x3a:1024 + 0x3c] = (0).to_bytes(2, "little")
            f.seek(0)
            f.write(sb)
            f.flush()
            self.assertEqual(vc.ext_state(f.name), "dirty", "not marked clean")
            f.seek(0)
            f.write(bytes(2048))
            f.flush()
            self.assertIsNone(vc.ext_state(f.name))


class Refusals(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def bundle(self, extra=(), manifest=None, identity=True):
        p = os.path.join(self.t, "b%d.tgz" % len(os.listdir(self.t)))
        man = manifest or {"format": 1, "kind": "vca-carryover", "unitassy": "60-1963-01"}
        files = [("manifest.json", json.dumps(man).encode())]
        if identity:
            files += [("host/opt/extron_config/vca_config.json",
                       json.dumps({"unitassy": "60-1963-01", "ethaddr": MAC % 1, "unitser": "S"}).encode()),
                      ("host/opt/extron_config/mac_pool.json",
                       json.dumps({"container_array": [{"ethaddr": MAC % 2, "unitser": "T"}]}).encode())]
        with tarfile.open(p, "w:gz") as t:
            for name, data in files:
                ti = tarfile.TarInfo(name)
                ti.size = len(data)
                t.addfile(ti, io.BytesIO(data))
            for ti, data in extra:
                t.addfile(ti, io.BytesIO(data) if data is not None else None)
        return p

    def refused(self, path):
        with self.assertRaises(vc.BundleError):
            vc.read_bundle(path)

    def test_minimal_bundle_is_accepted(self):
        vc.read_bundle(self.bundle())

    def test_path_outside_the_keep_list(self):
        ti = tarfile.TarInfo("host/etc/sudoers")
        ti.size = 1
        self.refused(self.bundle(extra=[(ti, b"x")]))

    def test_last_dhcp_address_members(self):
        ok = tarfile.TarInfo("host/" + DHCP_INFO + "/eth0.addr")
        ok.size = 1
        vc.read_bundle(self.bundle(extra=[(ok, b"x")]))
        for name in ("host/var/extron/network/addr_key", "host/var/extron/network/other",
                     "vcp/VCP0projc/" + DHCP_INFO + "/eth0.addr"):
            ti = tarfile.TarInfo(name)
            ti.size = 1
            self.refused(self.bundle(extra=[(ti, b"x")]))
        link = tarfile.TarInfo("host/" + DHCP_INFO)
        link.type, link.linkname = tarfile.SYMTYPE, "/etc"
        self.refused(self.bundle(extra=[(link, None)]))

    def test_dotdot(self):
        ti = tarfile.TarInfo("host/etc/licenses/../../../tmp/x")
        ti.size = 1
        self.refused(self.bundle(extra=[(ti, b"x")]))

    def test_absolute(self):
        ti = tarfile.TarInfo("/etc/shadow")
        ti.size = 1
        self.refused(self.bundle(extra=[(ti, b"x")]))

    def test_member_under_a_symlink(self):
        link = tarfile.TarInfo("vcp/VCP0projc/nortxe/x")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc"
        f = tarfile.TarInfo("vcp/VCP0projc/nortxe/x/passwd")
        f.size = 1
        self.refused(self.bundle(extra=[(f, b"x"), (link, None)]))

    def test_device_and_hardlink(self):
        dev = tarfile.TarInfo("vcp/VCP0projc/log/dev")
        dev.type = tarfile.CHRTYPE
        self.refused(self.bundle(extra=[(dev, None)]))
        hl = tarfile.TarInfo("vcp/VCP0projc/log/hl")
        hl.type, hl.linkname = tarfile.LNKTYPE, "host/etc/shadow"
        self.refused(self.bundle(extra=[(hl, None)]))

    def test_symlink_where_a_file_belongs(self):
        link = tarfile.TarInfo("host/etc/shadow")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/shadow"
        self.refused(self.bundle(extra=[(link, None)]))

    def test_wrong_kind_and_missing_identity(self):
        self.refused(self.bundle(manifest={"format": 2, "kind": "vca-carryover", "unitassy": "60-1963-01"}))
        self.refused(self.bundle(manifest={"format": 1, "kind": "other", "unitassy": "60-1963-01"}))
        self.refused(self.bundle(identity=False))

    def test_not_a_bundle(self):
        p = os.path.join(self.t, "junk.tgz")
        with open(p, "wb") as f:
            f.write(b"not a tarball")
        self.refused(p)


if __name__ == "__main__":
    unittest.main()
