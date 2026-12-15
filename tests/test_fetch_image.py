"""vm/fetch-vca-image.sh never replaces a file it wasn't asked to.

Each test fetches a small local file through a file:// URL (curl), with HOME pointed at an empty
folder so no ~/.vca_image_url is read. The --convert tests need qemu-img and are skipped without it.
"""
import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FETCH = os.path.join(ROOT, "vm", "fetch-vca-image.sh")


def sha256(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


class Scratch:
    """A scratch folder with a source image, an empty HOME and the fetch command."""

    def setUp(self):
        self.t = tempfile.mkdtemp()
        self.home = os.path.join(self.t, "home")
        os.mkdir(self.home)
        self.src = os.path.join(self.t, "src.qcow2")
        with open(self.src, "wb") as f:
            f.write(os.urandom(4096))
        self.out = os.path.join(self.t, "unit.qcow2")

    def tearDown(self):
        shutil.rmtree(self.t)

    def fetch(self, *args, sha=None, src=None):
        env = dict(os.environ, HOME=self.home, VCA_IMAGE_URL="file://" + (src or self.src),
                   VCA_IMAGE_SHA256=sha256(src or self.src) if sha is None else sha)
        p = subprocess.run(["bash", FETCH, "--out", self.out] + list(args), env=env, cwd=self.t,
                           capture_output=True, text=True)
        return p.returncode, p.stdout + p.stderr

    def leftovers(self):
        return [n for n in os.listdir(self.t) if n.endswith(".part")]


@unittest.skipUnless(shutil.which("curl") and shutil.which("sha256sum"), "needs curl and sha256sum")
class FetchGuard(Scratch, unittest.TestCase):
    def test_fetch_checks_the_sha256(self):
        rc, out = self.fetch()
        self.assertEqual(rc, 0, out)
        self.assertIn("unit.qcow2: OK", out)
        self.assertEqual(sha256(self.out), sha256(self.src))
        self.assertEqual(self.leftovers(), [])

    def test_wrong_sha256_leaves_nothing(self):
        rc, out = self.fetch(sha="0" * 64)
        self.assertEqual(rc, 1, out)
        self.assertIn("CHECKSUM MISMATCH", out)
        self.assertFalse(os.path.exists(self.out))
        self.assertEqual(self.leftovers(), [])

    def test_a_malformed_sha256_is_refused(self):
        rc, out = self.fetch(sha="abc")
        self.assertEqual(rc, 1, out)
        self.assertFalse(os.path.exists(self.out))

    def test_a_matching_file_is_kept_and_not_downloaded_again(self):
        self.assertEqual(self.fetch()[0], 0)
        before = os.stat(self.out)
        rc, out = self.fetch()
        self.assertEqual(rc, 0, out)
        self.assertIn("not downloading it again", out)
        after = os.stat(self.out)
        self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns))

    def test_a_changed_file_is_refused_and_force_replaces_it(self):
        self.assertEqual(self.fetch()[0], 0)
        with open(self.out, "r+b") as f:
            f.write(b"booted")
        changed = sha256(self.out)
        rc, out = self.fetch()
        self.assertEqual(rc, 1, out)
        self.assertIn("--force", out)
        self.assertEqual(sha256(self.out), changed)
        rc, out = self.fetch("--force")
        self.assertEqual(rc, 0, out)
        self.assertEqual(sha256(self.out), sha256(self.src))
        self.assertEqual(self.leftovers(), [])

    def test_force_keeps_the_old_file_when_the_download_fails_its_check(self):
        with open(self.out, "wb") as f:
            f.write(b"a unit")
        rc, out = self.fetch("--force", sha="0" * 64)
        self.assertEqual(rc, 1, out)
        with open(self.out, "rb") as f:
            self.assertEqual(f.read(), b"a unit")

    def test_an_existing_file_with_no_sha256_to_check_is_refused(self):
        with open(self.out, "wb") as f:
            f.write(b"a unit")
        rc, out = self.fetch(sha="")
        self.assertEqual(rc, 1, out)
        self.assertIn("no sha256", out)

    def test_an_unknown_format_stops_before_anything(self):
        rc, out = self.fetch("--convert", "qed")
        self.assertEqual(rc, 1, out)
        self.assertFalse(os.path.exists(self.out))


@unittest.skipUnless(shutil.which("curl") and shutil.which("sha256sum") and shutil.which("qemu-img"),
                     "needs curl, sha256sum and qemu-img")
class FetchGuardConvert(Scratch, unittest.TestCase):
    def setUp(self):
        super().setUp()
        os.unlink(self.src)
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", self.src, "4M"], check=True)
        if shutil.which("qemu-io"):     # some data, so the compare has something to compare
            subprocess.run(["qemu-io", "-c", "write -P 0x5a 0 64k", self.src], check=True,
                           capture_output=True)
        self.raw = os.path.join(self.t, "unit.raw")

    def test_convert_keeps_a_matching_disk_and_refuses_a_changed_one(self):
        rc, out = self.fetch("--convert", "raw")
        self.assertEqual(rc, 0, out)
        self.assertTrue(os.path.isfile(self.raw))
        before = os.stat(self.raw)
        rc, out = self.fetch("--convert", "raw")
        self.assertEqual(rc, 0, out)
        self.assertIn("holds the same disk", out)
        self.assertEqual(before.st_mtime_ns, os.stat(self.raw).st_mtime_ns)
        with open(self.raw, "r+b") as f:
            f.write(b"booted")
        rc, out = self.fetch("--convert", "raw")
        self.assertEqual(rc, 1, out)
        self.assertIn("--force", out)
        rc, out = self.fetch("--convert", "raw", "--force")
        self.assertEqual(rc, 0, out)
        cmp = subprocess.run(["qemu-img", "compare", "-q", "-f", "qcow2", "-F", "raw", self.out, self.raw])
        self.assertEqual(cmp.returncode, 0)
        self.assertEqual(self.leftovers(), [])

    def test_convert_refuses_a_disk_it_cannot_compare_before_downloading(self):
        with open(self.raw, "wb") as f:
            f.write(b"a unit")
        rc, out = self.fetch("--convert", "raw")
        self.assertEqual(rc, 1, out)
        self.assertFalse(os.path.exists(self.out))
        with open(self.raw, "rb") as f:
            self.assertEqual(f.read(), b"a unit")


if __name__ == "__main__":
    unittest.main()
