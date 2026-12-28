"""The default image's name, URL and sha256 agree everywhere they're written.

The fetch script, the QEMU launcher, the Proxmox installer and the deploy docs each carry the
published image's name (and the scripts its URL and checksum). A new image moves all of them at
once; this catches one left behind.
"""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def one(pattern, text, what):
    found = set(re.findall(pattern, text, re.M))
    if len(found) != 1:
        raise AssertionError("%s: expected one value, found %r" % (what, sorted(found)))
    return found.pop()


class ImageDefaults(unittest.TestCase):
    def test_name_url_and_sha256_agree(self):
        fetch = read("vm/fetch-vca-image.sh")
        name = one(r"^OUT=(\S+\.qcow2)$", fetch, "fetch OUT")
        url = one(r'^DEFAULT_URL="(\S+)"$', fetch, "fetch DEFAULT_URL")
        sha = one(r'^DEFAULT_SHA="([0-9a-f]{64})"$', fetch, "fetch DEFAULT_SHA")
        self.assertEqual(url.rsplit("/", 1)[-1], name)

        proxmox = read("scripts/vca-proxmox.sh")
        self.assertEqual(one(r'^IMG_URL_BUILTIN="(\S+)"$', proxmox, "proxmox URL"), url)
        self.assertEqual(one(r'^IMG_SHA_BUILTIN="([0-9a-f]{64})"$', proxmox, "proxmox sha256"), sha)

        lan = read("vm/run-vca-lan.sh")
        self.assertEqual(one(r"^IMG=\$\{1:-\$D/(\S+\.qcow2)\}$", lan, "run-vca-lan default"), name)

        deploy = read("docs/DEPLOY.md")
        self.assertEqual(one(r"^    (https://\S+\.qcow2)$", deploy, "DEPLOY URL"), url)
        self.assertEqual(one(r"^    sha256  ([0-9a-f]{64})$", deploy, "DEPLOY sha256"), sha)

        # Every image name the user-facing docs mention is this one (or the 1.0.0 image's).
        pat = r"vca-bookworm-\d{8}-[0-9a-f]{7}"
        for rel in ("README.md", "docs/DEPLOY.md", "docs/FIRSTBOOT_IDENTITY.md"):
            names = set(re.findall(pat, read(rel)))
            self.assertEqual(names, {name[:-len(".qcow2")]}, rel)
        # The changelog's newest section that names an image names this one; older release
        # sections keep the image they shipped with.
        for section in re.split(r"^## ", read("CHANGELOG.md"), flags=re.M)[1:]:
            names = set(re.findall(pat, section))
            if names:
                self.assertEqual(names, {name[:-len(".qcow2")]}, "CHANGELOG.md: " + section.split("\n", 1)[0])
                break
        else:
            self.fail("CHANGELOG.md names no image")

    @unittest.skipUnless(os.path.isfile(os.path.join(ROOT, "private", "release.conf")),
                         "no private/ here (a published copy)")
    def test_release_settings_allow_the_default_url(self):
        # The release's word-list check ignores only the exact URLs ALLOWED_URLS lists, so a new
        # default image needs its URL there too, or the release stops at the public copy.
        url = one(r'^DEFAULT_URL="(\S+)"$', read("vm/fetch-vca-image.sh"), "fetch DEFAULT_URL")
        allowed = re.findall(r"^\s*ALLOWED_URLS\s*=\s*(\S*)\s*$", read("private/release.conf"), re.M)
        self.assertTrue(url in allowed, "add DEFAULT_URL to ALLOWED_URLS in private/release.conf")


if __name__ == "__main__":
    unittest.main()
