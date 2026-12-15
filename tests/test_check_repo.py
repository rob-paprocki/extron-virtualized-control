"""Tests of the repository check (check_repo.py): pattern, image and approved-file rules."""
import contextlib
import hashlib
import importlib.util
import io
import os
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


check_repo = load("check_repo", os.path.join(HERE, "check_repo.py"))

ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
           GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")


def IP(*parts):
    return ".".join(parts)


def git(repo, *args):
    return subprocess.run(["git", "-C", repo] + list(args), capture_output=True, text=True,
                          check=True, env=ENV).stdout.strip()


def make_repo(files):
    d = tempfile.mkdtemp()
    git(d, "init", "-q", "-b", "main")
    for path, text in files.items():
        p = os.path.join(d, path)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
    git(d, "add", "-A")
    git(d, "commit", "-q", "-m", "init")
    return d


class PatternTests(unittest.TestCase):
    def kinds(self, text):
        return [k for _, k in check_repo.scan_text(text)]

    def test_allowed_values(self):
        self.assertEqual(self.kinds("gw 192.168.100.1, dns 1.1.1.1, lo 127.0.0.1, doc 203.0.113.9\n"
                                    "mac 00:00:5E:00:53:0a, mail admin@example.com, x@y.invalid\n"
                                    "extron factory default 192.168.254.250\n"
                                    "bcast 255.255.255.255 v6 2001:db8::1 ::1\n"
                                    "time 01:02:52 version 1.2.3 port 8006"), [])

    def test_disallowed_values(self):
        # The "bad" samples are assembled at runtime so that no disallowed value
        # appears literally in this (public) file.
        self.assertEqual(self.kinds(IP("10", "1", "2", "3")), ["IP address"])         # private
        self.assertEqual(self.kinds(IP("100", "64", "1", "2")), ["IP address"])       # CGNAT
        self.assertEqual(self.kinds(IP("8", "8", "4", "5")), ["IP address"])          # public
        self.assertEqual(self.kinds(":".join(["fd12", "3456", "789a", "", "1"])), ["IPv6 address"])
        self.assertEqual(self.kinds(":".join(["e0", "51", "d8", "00", "11", "22"])), ["MAC address"])
        self.assertEqual(self.kinds("me" + "@" + "mail-provider.com"), ["email address"])

    def test_report_never_contains_the_value(self):
        bad = IP("10", "20", "30", "40")
        d = make_repo({"a.txt": "secret %s here\n" % bad, "private/notes.md": bad + "\n"})
        problems = check_repo.check(d)
        self.assertEqual(problems, ["a.txt:1: IP address not allowed in public files"])   # private/ skipped
        self.assertNotIn(bad, "".join(problems))

    def test_this_repo_is_clean(self):
        self.assertEqual(check_repo.check(ROOT), [])


class OwnDomainTests(unittest.TestCase):
    """The allowed own email domain comes from DEFAULT_URL in vm/fetch-vca-image.sh."""

    def fetch_script(self, *lines):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "fetch-vca-image.sh")
        with open(path, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n" + "".join(l + "\n" for l in lines))
        return path

    def test_domain_is_the_host_minus_its_first_label(self):
        path = self.fetch_script('DEFAULT_URL="https://images.own-site.example.net/img-1.qcow2"',
                                 '[ -z "$URL" ] && URL="$DEFAULT_URL"')
        self.assertEqual(check_repo.own_domain(path), "own-site.example.net")

    def test_unreadable_or_unclear_source_stops(self):
        bad = [os.path.join(tempfile.mkdtemp(), "missing.sh"),
               self.fetch_script("# no default here"),
               self.fetch_script('DEFAULT_URL="https://a.one.example/x.qcow2"',
                                 'DEFAULT_URL="https://b.two.example/x.qcow2"'),
               self.fetch_script('DEFAULT_URL="http://images.own-site.example/x.qcow2"'),
               # Two labels would leave a bare top-level domain allowed.
               self.fetch_script('DEFAULT_URL="https://own-site.example/x.qcow2"')]
        for path in bad:
            with self.assertRaises(check_repo.SetupError, msg=path):
                check_repo.own_domain(path)

    def test_own_domain_and_its_subdomains_pass(self):
        own = "own-site.test"
        at = "@"
        text = "a" + at + "own-site.test b" + at + "mail.own-site.test\n"
        self.assertEqual(list(check_repo.scan_text(text, own)), [])
        self.assertEqual([k for _, k in check_repo.scan_text(text, "other-site.test")],
                         ["email address", "email address"])
        # A look-alike that only ends with the same letters is not a subdomain.
        self.assertEqual([k for _, k in check_repo.scan_text("c" + at + "not-own-site.test", own)],
                         ["email address"])

    def test_check_stops_when_the_source_is_missing(self):
        saved = check_repo.own_domain.__defaults__
        check_repo.own_domain.__defaults__ = (os.path.join(tempfile.mkdtemp(), "missing.sh"),)
        try:
            with self.assertRaises(check_repo.SetupError):
                check_repo.check(tempfile.mkdtemp())
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = check_repo.main(["check_repo.py", tempfile.mkdtemp()])
            self.assertEqual(code, 1)
            self.assertIn("STOPPED", out.getvalue())
        finally:
            check_repo.own_domain.__defaults__ = saved

    def test_this_file_and_the_check_name_no_domain(self):
        own = check_repo.own_domain()
        for name in ("check_repo.py", "test_check_repo.py"):
            with open(os.path.join(HERE, name), encoding="utf-8") as f:
                self.assertNotIn(own, f.read().lower(), name)


def png(*chunks, tail=b""):
    out = b"\x89PNG\r\n\x1a\n"
    for kind, data in (("IHDR", b"\0" * 13),) + chunks + (("IEND", b""),):
        out += len(data).to_bytes(4, "big") + kind.encode() + data + b"\0\0\0\0"
    return out + tail


class ImageTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.root, "docs", "images"))

    def put(self, rel, data, approve=True):
        with open(os.path.join(self.root, rel), "wb") as f:
            f.write(data)
        if approve:
            with open(os.path.join(self.root, "docs/images/approved.sha256"), "a") as f:
                f.write("%s  %s\n" % (hashlib.sha256(data).hexdigest(), os.path.basename(rel)))

    def problems(self):
        return check_repo.check(self.root)

    def test_approved_png_passes(self):
        self.put("docs/images/shot.png", png(("IDAT", b"pixels")))
        self.assertEqual(self.problems(), [])

    def test_unlisted_png_fails(self):
        self.put("docs/images/shot.png", png(("IDAT", b"pixels")), approve=False)
        self.assertTrue(any("not listed" in p for p in self.problems()))

    def test_changed_png_fails(self):
        self.put("docs/images/shot.png", png(("IDAT", b"pixels")))
        with open(os.path.join(self.root, "docs/images/shot.png"), "wb") as f:
            f.write(png(("IDAT", b"other pixels")))
        self.assertTrue(any("not listed" in p for p in self.problems()))

    def test_metadata_chunk_fails_even_if_approved(self):
        self.put("docs/images/shot.png", png(("tEXt", b"Comment\0host secret"), ("IDAT", b"x")))
        self.assertTrue(any("metadata" in p for p in self.problems()))

    def test_data_after_end_fails(self):
        self.put("docs/images/shot.png", png(("IDAT", b"x"), tail=b"hidden"))
        self.assertTrue(any("after its end" in p for p in self.problems()))

    def test_png_outside_images_dir_fails(self):
        self.put("shot.png", png(("IDAT", b"x")))
        self.assertTrue(any("not UTF-8" in p for p in self.problems()))

    def test_approval_is_for_one_name(self):
        data = png(("IDAT", b"x"))
        self.put("docs/images/a.png", data)
        self.put("docs/images/b.png", data, approve=False)
        self.assertTrue(any("b.png" in p and "not listed" in p for p in self.problems()))

    def test_repo_images_pass(self):
        self.assertEqual([p for p in check_repo.check(ROOT) if "docs/images" in p], [])


class ExcludedPathTests(unittest.TestCase):
    """A private checkout doesn't scan what public-exclude.txt keeps out of the public copy."""

    def make(self, exclude_lines):
        root = tempfile.mkdtemp()
        os.makedirs(os.path.join(root, "private"))
        os.makedirs(os.path.join(root, "notes"))
        with open(os.path.join(root, "notes", "setup.md"), "w") as f:
            f.write("contact someone@" + "gmail.com\n")
        with open(os.path.join(root, "private", "public-exclude.txt"), "w") as f:
            f.write(exclude_lines)
        return root

    def test_excluded_folder_is_not_scanned(self):
        self.assertEqual(check_repo.check(self.make("notes\n")), [])

    def test_same_file_fails_when_not_excluded(self):
        self.assertTrue(any("email address" in p for p in check_repo.check(self.make("# nothing\n"))))

    def test_exclusion_is_by_whole_path_segment(self):
        root = self.make("note\n")
        self.assertTrue(any("email address" in p for p in check_repo.check(root)))


class PublicOnlyTests(unittest.TestCase):
    """A public copy (no private/) holds only the named public files of a mostly private folder."""

    def make(self, names, private=False):
        root = tempfile.mkdtemp()
        if private:
            os.makedirs(os.path.join(root, "private"))
        for rel in names:
            p = os.path.join(root, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write("x\n")
        return root

    def test_the_public_file_alone_passes(self):
        root = self.make(["scripts/vca-firstboot/vca-carryover.py",
                          "scripts/vca-firstboot/__pycache__/vca-carryover.cpython-311.pyc"])
        self.assertEqual(check_repo.check(root), [])

    def test_another_file_in_the_folder_fails(self):
        root = self.make(["scripts/vca-firstboot/vca-carryover.py", "scripts/vca-firstboot/new.sh"])
        self.assertTrue(any("only vca-carryover.py" in p for p in check_repo.check(root)))

    def test_a_subfolder_fails(self):
        root = self.make(["scripts/vca-firstboot/sub/vca-carryover.py"])
        self.assertTrue(any("only vca-carryover.py" in p for p in check_repo.check(root)))

    def test_a_private_checkout_is_not_limited(self):
        root = self.make(["scripts/vca-firstboot/vca-carryover.py", "scripts/vca-firstboot/new.sh"],
                         private=True)
        self.assertEqual(check_repo.check(root), [])


class PlainTreeTests(unittest.TestCase):
    """A tree with no .git (a release tarball) is walked, minus the bytecode a test run leaves."""

    def test_bytecode_is_skipped(self):
        root = tempfile.mkdtemp()
        os.makedirs(os.path.join(root, "tests", "__pycache__"))
        with open(os.path.join(root, "tests", "t.py"), "w") as f:
            f.write("x = 1\n")
        for rel in ("tests/__pycache__/t.cpython-312.pyc", "tests/stray.pyc"):
            with open(os.path.join(root, rel), "wb") as f:
                f.write(b"\xff\xfe\x00bytecode")
        self.assertEqual(check_repo.files_in(root), ["tests/t.py"])
        self.assertEqual(check_repo.check(root), [])

    def test_other_binary_files_still_fail(self):
        root = tempfile.mkdtemp()
        with open(os.path.join(root, "blob.bin"), "wb") as f:
            f.write(b"\xff\xfe\x00")
        self.assertNotEqual(check_repo.check(root), [])


if __name__ == "__main__":
    unittest.main()
