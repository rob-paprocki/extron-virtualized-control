"""ALLOWED_URLS: parsing and validation, and the word list's exemption for exact URLs that stand alone.

Every value here is synthetic. The allowed URL's host is built at run time from the fake word-list
hit, so the fake list matches it the way a real list matches a real image host.
"""
import os
import re
import sys
import unittest

sys.dont_write_bytecode = True
from kit_helpers import CONF, FAKE_HIT, FAKE_WORDS, GitCase  # noqa: E402

import build_public  # noqa: E402
import release_conf  # noqa: E402

HOST = FAKE_HIT + ".example.net"
URL = "https://" + HOST + "/images/demo-1.qcow2"
AT = "@"


def conf_with(*urls, extra=""):
    return CONF + "".join("ALLOWED_URLS=%s\n" % u for u in urls) + extra


def words():
    return build_public.parse_wordlist(FAKE_WORDS, "test")


class ConfTests(unittest.TestCase):
    def conf(self, text):
        return release_conf.Conf(release_conf.parse(text))

    def test_list_key_keeps_each_url_whole(self):
        other = "https://downloads.example.org:8443/a/b%20c.tar.gz"
        self.assertEqual(self.conf(conf_with(URL, other)).allowed_urls(), [URL, other])
        self.assertEqual(self.conf(CONF).allowed_urls(), [])

    def test_bad_values_are_refused_without_printing_them(self):
        bad = ["", "http://h.example.com/x", "https://h.example.com", "https://h.example.com/",
               "https://h.example.com//", "ftp://h.example.com/x", "//h.example.com/x",
               "HTTPS://h.example.com/x", "https://h.example.com/x y",
               "https://h.example.com/x https://h.example.com/y",
               "https://*.example.com/x", "https://h.example.com/*.qcow2",
               "https://h.example.com/x?sig=abc", "https://h.example.com/x#top",
               "https://user" + AT + "h.example.com/x", "https://user:pw" + AT + "h.example.com/x",
               "https://h.example.com/(x|y)", "https://h.example.com/x.+", r"https://h\.example\.com/x",
               "https://h.example.com/[ab]", "https://h.example.com/x$", "^https://h.example.com/x",
               "https://localhost/x", "https://-h.example.com/x", "https://h..example.com/x",
               "https://h.example.com:port/x"]
        for value in bad:
            with self.assertRaises(release_conf.ConfError, msg=value) as ctx:
                self.conf(conf_with(value))
            self.assertIn("ALLOWED_URLS item 1", str(ctx.exception))
            if value:
                self.assertNotIn(value, str(ctx.exception))
        with self.assertRaises(release_conf.ConfError) as ctx:
            self.conf(conf_with(URL, "https://h.example.com/x?y"))
        self.assertIn("item 2", str(ctx.exception))

    def test_never_in_the_public_settings(self):
        public = self.conf(conf_with(URL)).public_text()
        self.assertNotIn("ALLOWED_URLS", public)
        self.assertNotIn(HOST, public)


class MaskTests(unittest.TestCase):
    def setUp(self):
        self.rx = build_public.allowed_urls_rx([URL])

    def hit(self, text, patterns=None):
        masked = build_public.mask_allowed_urls(text, self.rx)
        return any(p.search(masked) for p in (patterns or words()))

    def test_exact_stand_alone_occurrences_are_masked(self):
        for text in (URL, URL + "\n", "    " + URL + "\n", "curl -fL " + URL + " -o demo-1.qcow2",
                     'DEFAULT_URL="%s"' % URL, "<%s>" % URL, "`%s`" % URL, "\t%s\t" % URL,
                     "a\n%s\nb" % URL, URL + " " + URL):
            self.assertTrue(any(p.search(text) for p in words()), "the fake list must match: " + text)
            self.assertFalse(self.hit(text), text)
            self.assertIn(build_public.URL_PLACEHOLDER, build_public.mask_allowed_urls(text, self.rx))

    def test_near_misses_are_checked_whole(self):
        near = [URL + "x", URL + "/more", URL + ".sig", URL + "?sig=1", URL + "#top", URL + ":",
                URL + ".", URL + ",", URL + "%20", "x" + URL, "=" + URL, "/" + URL, "(" + URL + ")",
                "'" + URL + "'", "https://evil.example.net/" + URL, "https://evil.example.net/?u=" + URL,
                URL.replace("https://", "http://"), URL.replace("https://", "ftp://"), URL.upper(),
                URL.replace(HOST, HOST.upper()), URL[:-1], URL + URL]
        for text in near:
            self.assertTrue(self.hit(text), text)
            self.assertNotIn(build_public.URL_PLACEHOLDER, build_public.mask_allowed_urls(text, self.rx))

    def test_another_hit_next_to_an_allowed_url_still_counts(self):
        self.assertTrue(self.hit(URL + " and serial " + FAKE_HIT))
        self.assertTrue(self.hit('URL="%s"\nxyzzy-plugh\n' % URL))

    def test_the_placeholder_keeps_the_two_sides_apart(self):
        # With the URL simply deleted, "XYZZY " and " PLUGH" would meet and match this entry.
        joined = [re.compile(r"xyzzy\s*plugh", re.I)]
        self.assertFalse(self.hit("XYZZY " + URL + " PLUGH", joined))
        self.assertTrue(self.hit("XYZZY  PLUGH", joined))

    def test_longer_allowed_url_wins(self):
        longer = URL + "/v2/demo-2.qcow2"
        rx = build_public.allowed_urls_rx([URL, longer])
        self.assertEqual(build_public.mask_allowed_urls(longer, rx), build_public.URL_PLACEHOLDER)
        self.assertEqual(build_public.mask_allowed_urls(URL + "/v2", rx), URL + "/v2")

    def test_nothing_allowed_masks_nothing(self):
        self.assertIsNone(build_public.allowed_urls_rx([]))
        self.assertEqual(build_public.mask_allowed_urls(URL, None), URL)


class BuildTests(GitCase):
    runs = 0

    def build(self, conf, messages=()):
        BuildTests.runs += 1
        out = self.path("copy-%d" % BuildTests.runs)
        return build_public.build("HEAD", out, words(), messages, self.repo, self.conf(conf))

    def stops(self, conf, messages=()):
        with self.assertRaises(build_public.PublishError) as ctx:
            self.build(conf, messages)
        text = str(ctx.exception)
        self.assertNotIn(FAKE_HIT, text)
        self.assertNotIn(HOST, text)
        return text

    def test_exact_urls_pass_only_when_allowed(self):
        self.seed({"docs/deploy.md": "Download:\n\n    " + URL + "\n\nor `curl -fL " + URL + " -o x`\n",
                   "scripts/get.sh": '#!/bin/sh\nDEFAULT_URL="%s"\n' % URL})
        text = self.stops(CONF)
        self.assertIn("docs/deploy.md: a word-list entry matches the content", text)
        self.assertIn("scripts/get.sh: a word-list entry matches the content", text)
        files = self.build(conf_with(URL))
        self.assertIn("scripts/get.sh", files)
        with open(self.path("copy-%d" % BuildTests.runs, "scripts/get.sh"), encoding="utf-8") as f:
            self.assertIn(URL, f.read(), "masking is for the check only; the copy keeps the URL")

    def test_allowed_url_plus_another_hit_in_the_same_file_fails(self):
        self.seed({"docs/deploy.md": URL + "\nserial " + FAKE_HIT + "\n"})
        self.assertIn("docs/deploy.md: a word-list entry matches the content", self.stops(conf_with(URL)))

    def test_near_miss_in_a_file_fails(self):
        self.seed({"docs/a.md": URL + "/extra\n", "docs/b.md": "see https://evil.example.net/" + URL + "\n"})
        text = self.stops(conf_with(URL))
        self.assertIn("docs/a.md: a word-list entry", text)
        self.assertIn("docs/b.md: a word-list entry", text)

    def test_file_names_are_never_exempt(self):
        self.seed({"mirror/" + HOST + "/images/demo-1.qcow2.txt": "plain\n"})
        self.assertIn("a word-list entry matches the file name", self.stops(conf_with(URL)))

    def test_messages_are_never_exempt(self):
        self.seed()
        self.assertIn("release message 1", self.stops(conf_with(URL), messages=["image: " + URL]))

    def test_binaries_are_never_exempt(self):
        self.seed({"media/clip.bin": b"\xff\xfe " + URL.encode() + b" \x00"})
        conf = conf_with(URL, extra="MEDIA_EXTENSIONS=.bin\n")
        self.assertIn("raw bytes", self.stops(conf))

    def test_public_settings_in_the_copy_hold_no_allowed_url(self):
        self.seed({"docs/deploy.md": URL + "\n"})
        self.build(conf_with(URL))
        with open(self.path("copy-%d" % BuildTests.runs, ".github/release-public.conf"),
                  encoding="utf-8") as f:
            public = f.read()
        self.assertNotIn("ALLOWED_URLS", public)
        self.assertNotIn(HOST, public)


if __name__ == "__main__":
    unittest.main()
