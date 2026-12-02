import datetime
import json
import re
import shutil
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import journal_sync  # noqa: E402

LD = re.compile(r'<script type="application/ld\+json">\s*(.*?)\s*</script>', re.S)
SM = "{http://www.sitemaps.org/schemas/sitemap/0.9}"


SRC = ROOT / "scripts" / "journal_src"


def posts():
    """Post sources (the served pages are generated from them)."""
    return sorted(f for f in SRC.glob("*.html") if journal_sync.DIR_RE.match(f.stem))


def shortest_post():
    """The post with the fewest English prose words (the lint probes pad a copy of it)."""
    return min(posts(), key=lambda p: journal_sync.prose_words(p.read_text(encoding="utf-8"), "en"))


def shortest_words():
    return journal_sync.prose_words(shortest_post().read_text(encoding="utf-8"), "en")


STUB_WORDS = 100   # English words of the stub body used by the lint probes


def slug_of(f):
    return f.stem


def has_json(slug, lang):
    """A NO_POST_TRANSLATION language is translated for exactly the posts that carry its JSON (per post, not per language)."""
    code = journal_sync.I18N.K.legacy_code(lang)
    return (ROOT / "scripts" / "journal_i18n" / slug / ("%s.json" % code)).exists()


def real_langs(slug=None):
    """Live languages whose posts are really translated."""
    return [l for l in journal_sync.I18N.LANGS
            if l not in journal_sync.I18N.NO_POST_TRANSLATION or (slug and has_json(slug, l))]


def indexable_post_langs(slug):
    return real_langs(slug) + [l for l in journal_sync.I18N.RETIRED if has_json(slug, l)]


def fallback_langs(slug=None):
    """Live languages that show the EN original under a localised "not translated yet" note."""
    return [l for l in journal_sync.I18N.LANGS if l in journal_sync.I18N.NO_POST_TRANSLATION and not (slug and has_json(slug, l))]


def clone_translations(root, old_slug, new_slug):
    """A copy of a post's translation JSONs for a probe post (every real language must have one, or the generator errors)."""
    shutil.copytree(root / "scripts" / "journal_i18n" / old_slug, root / "scripts" / "journal_i18n" / new_slug)


def copy_site(root, names=("journal", "scripts", "sitemap.xml", "llms.txt", "og-image.png", "icon-512.png")):
    for name in names:
        src = ROOT / name
        (shutil.copytree if src.is_dir() else shutil.copy)(src, root / name)


class JournalGeo(unittest.TestCase):
    def test_in_sync_and_valid(self):
        writes, errors = journal_sync.build(ROOT)
        self.assertEqual(errors, [])
        stale = [str(p) for p, t in writes.items() if not p.exists() or p.read_text(encoding="utf-8") != t]
        self.assertEqual(stale, [], "run: python3 scripts/journal_sync.py")

    def test_post_json_ld_for_every_language(self):
        for f in posts():
            slug = slug_of(f)
            for lang in indexable_post_langs(slug):
                src = (ROOT / "journal" / lang / slug / "index.html").read_text(encoding="utf-8")
                blobs = [json.loads(b) for b in LD.findall(src)]
                bp = next(b for b in blobs if b["@type"] == "BlogPosting")
                for k in ("image", "wordCount", "keywords", "inLanguage", "about", "datePublished", "dateModified", "abstract"):
                    self.assertTrue(bp.get(k), (lang, k))
                self.assertEqual(bp["inLanguage"], lang)  # single value
                self.assertTrue(bp["image"]["url"].startswith("https://"))
                self.assertEqual(bp["author"]["@type"], "Organization")
                self.assertTrue(any(a.get("@type") == "Organization" for a in bp["about"]))
                self.assertIn("BreadcrumbList", [b["@type"] for b in blobs])
                self.assertNotIn("Davy", json.dumps(bp))

    def test_original_vs_translation_relations_and_ai_note(self):
        for f in posts():
            slug = slug_of(f)
            orig = re.search(r'ipe:original" content="(\w+)"', f.read_text(encoding="utf-8")).group(1)
            self.assertIn(orig, ("en", "ko"))
            base = "https://ipe.rest/journal/%s/%s/"
            for lang in real_langs(slug):
                src = (ROOT / "journal" / lang / slug / "index.html").read_text(encoding="utf-8")
                bp = next(json.loads(b) for b in LD.findall(src) if json.loads(b)["@type"] == "BlogPosting")
                if lang == orig:
                    self.assertEqual(len(bp["workTranslation"]), len(real_langs(slug)) - 1)
                    self.assertNotIn("translationOfWork", bp)
                else:
                    self.assertEqual(bp["translationOfWork"]["@id"], base % (orig, slug) + "#article")
                    self.assertNotIn("workTranslation", bp)
                # AI-translation note only on the 10 machine-translated languages (not on the reviewed EN/KO)
                self.assertEqual('class="ai-note"' in src, lang in journal_sync.I18N.TR_LANGS, lang)
            # fallback languages: the EN original under a localised note — canonical -> /en/, no relation of its own
            for lang in fallback_langs(slug):
                src = (ROOT / "journal" / lang / slug / "index.html").read_text(encoding="utf-8")
                self.assertIn('<link rel="canonical" href="%s">' % (base % ("en", slug)), src, lang)
                self.assertIn('class="ai-note"', src, lang)
                self.assertIn('href="/journal/en/%s/" hreflang="en"' % slug, src, lang)
                bp = next(json.loads(b) for b in LD.findall(src) if json.loads(b)["@type"] == "BlogPosting")
                self.assertNotIn("translationOfWork", bp, lang)

    def test_list_pages_have_blog_and_itemlist(self):
        for lang in journal_sync.I18N.LANGS:
            src = (ROOT / "journal" / lang / "index.html").read_text(encoding="utf-8")
            graph = json.loads(LD.findall(src)[0])["@graph"]
            types = {g["@type"]: g for g in graph}
            self.assertEqual(set(types), {"Blog", "ItemList"})
            self.assertEqual(types["ItemList"]["numberOfItems"], len(posts()))
            self.assertEqual(types["Blog"]["inLanguage"], lang)
            ids = {e["@id"] for e in types["Blog"]["blogPost"]}
            for f in posts():
                self.assertIn("https://ipe.rest/journal/%s/%s/#article" % (lang, slug_of(f)), ids)

    def test_sitemap_has_every_language_page_with_cluster_hreflang_and_image(self):
        root = ET.parse(ROOT / "sitemap.xml").getroot()
        urls = {u.find(SM + "loc").text: u for u in root.findall(SM + "url")}
        X = "{http://www.w3.org/1999/xhtml}link"
        for f in posts():
            slug = slug_of(f)
            langs = indexable_post_langs(slug)
            for lang in langs:
                u = urls[journal_sync.I18N.post_url(slug, lang)]
                self.assertTrue(u.find(SM + "lastmod").text)
                self.assertEqual(len(u.findall(X)), len(langs) + 1)
                self.assertIsNotNone(u.find("{http://www.google.com/schemas/sitemap-image/1.1}image"))
            for lang in fallback_langs(slug):  # fallback pages canonicalise to /en/: not in the sitemap
                self.assertNotIn(journal_sync.I18N.post_url(slug, lang), urls, lang)
        for lang in journal_sync.I18N.PAGE_LANGS:
            self.assertEqual(len(urls[journal_sync.I18N.list_url(lang)].findall(X)), len(journal_sync.I18N.PAGE_LANGS) + 1)
        self.assertFalse([l for l in urls if "?" in l], "no ?lang= urls in the sitemap")

    def test_sitemap_lists_all_sixteen_editions_of_the_address_post(self):
        slug = "2026-11-25-why-every-page-has-an-address-you-can-read-aloud"
        langs = {"en", "ko", "ja", "zh-Hant", "es", "pt-BR", "fr", "de",
                 "id", "th", "vi", "tr", "zh", "ru", "ar", "hi"}
        expected = {"https://ipe.rest/journal/%s/%s/" % (lang, slug) for lang in langs}
        urls = ET.parse(ROOT / "sitemap.xml").findall(SM + "url/" + SM + "loc")
        editions = [loc.text for loc in urls if loc.text.endswith("/%s/" % slug)]
        self.assertCountEqual(editions, expected)

    def test_no_query_string_urls_anywhere(self):
        for f in list((ROOT / "journal").rglob("index.html")) + [ROOT / "llms.txt"]:
            self.assertNotIn("?lang=", f.read_text(encoding="utf-8"), f)
        self.assertFalse(re.findall(r'"https://ipe\.rest/journal/[^"]*\?', (ROOT / "sitemap.xml").read_text(encoding="utf-8")))

    def test_every_journal_page_has_header_language_select(self):
        pages = [ROOT / "journal" / "index.html"] + [ROOT / "journal" / l / "index.html" for l in journal_sync.I18N.LANGS]
        for f in posts():
            pages.append(ROOT / "journal" / slug_of(f) / "index.html")
            pages += [ROOT / "journal" / l / slug_of(f) / "index.html" for l in journal_sync.I18N.LANGS]
        for f in pages:
            src = f.read_text(encoding="utf-8")
            m = re.search(r'<header class="topbar">.*?<select class="ipe-lang__select"[^>]*>(.*?)</select>.*?</header>', src, re.S)
            self.assertIsNotNone(m, f)
            opts = re.findall(r'<option value="([^"]*)"([^>]*)>', m.group(1))
            real = [v for v, _ in opts if v]
            self.assertEqual(len(real), len(journal_sync.I18N.LANGS), f)  # the picker lists all 12 (every one has a page)
            for v in real:  # every option is an existing static page (no 404 / empty page)
                self.assertTrue((ROOT / v.lstrip("/") / "index.html").is_file(), (f, v))
            self.assertNotIn("data-lang-select", src)
            selected = [v for v, a in opts if "selected" in a and "disabled" not in a and v]
            if f.parent.name in journal_sync.I18N.LANGS or f.parent.parent.name in journal_sync.I18N.LANGS:
                lang = f.parent.name if f.parent.name in journal_sync.I18N.LANGS else f.parent.parent.name
                self.assertEqual(selected, [v for v in real if v.startswith("/journal/%s/" % lang)], f)
            else:  # x-default chooser: nothing preselected
                self.assertEqual(selected, [], f)
            self.assertNotIn("langlist", src)

    def test_choosers_forward_retired_lang_query(self):
        js = (ROOT / "journal" / "journal.js").read_text(encoding="utf-8")
        i = js.index("hasAttribute('data-chooser')")
        block = js[i:js.index("// GA4")]
        self.assertIn("get('lang')", block)
        self.assertIn("localStorage.setItem('ipe_lang'", block)  # ?lang= is remembered; the redirect itself is the kit ipe-lang.js
        chooser = (ROOT / "journal" / "index.html").read_text(encoding="utf-8")
        self.assertIn("data-chooser", chooser)
        self.assertIn("journal.js?v=%s" % journal_sync.I18N.VER_JS, chooser)
        sw = (ROOT / "sw.js").read_text(encoding="utf-8")
        self.assertIn("journal.js?v=%s" % journal_sync.I18N.VER_JS, sw)

    def test_llms_and_robots(self):
        llms = (ROOT / "llms.txt").read_text(encoding="utf-8")
        for f in posts():
            for lang in real_langs(slug_of(f)):
                self.assertIn(journal_sync.I18N.post_url(slug_of(f), lang), llms)
            for lang in fallback_langs(slug_of(f)):  # fallback pages are not listed (canonical -> /en/)
                self.assertNotIn(journal_sync.I18N.post_url(slug_of(f), lang), llms)
            self.assertNotIn(journal_sync.I18N.post_url(slug_of(f)), llms)  # llms.txt points at the /en/ canonical, not the shell
        robots = (ROOT / "robots.txt").read_text()
        self.assertIn("Sitemap: https://ipe.rest/sitemap.xml", robots)
        self.assertNotRegex(robots, r"(?m)^Disallow:\s*/\s*$")

    def test_new_post_flows_through(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_site(root)
            old = posts()[0]
            new = root / "scripts" / "journal_src" / "2026-10-27-second-post.html"
            s = old.read_text(encoding="utf-8")
            s = s.replace(old.stem, new.stem).replace("2026-10-20", "2026-10-27")
            new.write_text(s, encoding="utf-8")
            clone_translations(root, old.stem, new.stem)
            writes, errors = journal_sync.build(root)
            self.assertEqual(errors, [])
            for lang in journal_sync.I18N.LANGS[:2]:  # en + ko come from the source itself
                self.assertIn(root / "journal" / lang / "2026-10-27-second-post" / "index.html", writes)
            self.assertIn(root / "journal" / "2026-10-27-second-post" / "index.html", writes)
            self.assertIn("2026-10-27-second-post", writes[root / "sitemap.xml"])
            self.assertIn("2026-10-27-second-post", writes[root / "llms.txt"])
            self.assertIn("2026-10-27-second-post", writes[root / "journal" / "en" / "index.html"])
            # translated -> a real ja page; the 4 no-translation languages get the EN-original fallback page
            self.assertIn(root / "journal" / "ja" / "2026-10-27-second-post" / "index.html", writes)
            for lang in fallback_langs():
                self.assertIn(root / "journal" / lang / "2026-10-27-second-post" / "index.html", writes)
            self.assertNotIn("/journal/th/2026-10-27-second-post/", writes[root / "sitemap.xml"])

    def test_missing_translation_is_rejected_except_for_fallback_languages(self):
        """Rule: only NO_POST_TRANSLATION languages may fall back to the EN original; any other live language needs its JSON."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_site(root)
            old = posts()[0]
            new = root / "scripts" / "journal_src" / "2026-10-27-second-post.html"
            new.write_text(old.read_text(encoding="utf-8").replace(old.stem, new.stem).replace("2026-10-20", "2026-10-27"), encoding="utf-8")
            clone_translations(root, old.stem, new.stem)
            (root / "scripts" / "journal_i18n" / new.stem / "ja.json").unlink()
            errors = journal_sync.build(root)[1]
            self.assertTrue(any("post translation missing" in e and "ja/2026-10-27-second-post" in e for e in errors), errors)
            self.assertFalse(any("/th/" in e or "/tr/" in e or "/vi/" in e or "zh-Hant/" in e for e in errors), errors)

    def test_bad_post_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_site(root)
            f = next((root / "scripts" / "journal_src").glob("2026-*.html"))
            f.write_text(f.read_text(encoding="utf-8").replace('<link rel="canonical" href="https://ipe.rest/', '<link rel="canonical" href="https://example.com/'), encoding="utf-8")
            _, errors = journal_sync.build(root)
            self.assertTrue(any("canonical" in e for e in errors), errors)


class JournalValidation(unittest.TestCase):
    """Each check must fail on a broken copy of the real post source (and pass on the real one)."""

    def build_with(self, edit):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_site(root)
            f = next((root / "scripts" / "journal_src").glob("2026-*.html"))
            f.write_text(edit(f.read_text(encoding="utf-8")), encoding="utf-8")
            return journal_sync.build(root)[1]

    def test_unchanged_copy_is_valid(self):
        self.assertEqual(self.build_with(lambda s: s), [])

    def test_missing_image_file_is_rejected(self):
        og = "https://ipe.rest/og-image.png"
        errs = self.build_with(lambda s: s.replace(og, "https://ipe.rest/journal/nope/hero.png"))
        self.assertTrue(any("not in the repo" in e and "hero.png" in e for e in errs), errs)
        for label in ("BlogPosting.image.url", "BlogPosting.thumbnailUrl", "og:image", "twitter:image"):
            self.assertTrue(any(label in e for e in errs), (label, errs))
        errs = self.build_with(lambda s: s.replace('property="og:image" content="%s"' % og,
                                                   'property="og:image" content="https://ipe.rest/gone.png"'))
        self.assertTrue(any(e.endswith("gone.png") and "og:image" in e for e in errs), errs)

    def test_image_path_cannot_escape_root(self):
        errs = self.build_with(lambda s: s.replace("https://ipe.rest/og-image.png", "https://ipe.rest/../../etc/hosts"))
        self.assertTrue(any("not in the repo" in e for e in errs), errs)

    def test_other_domain_image_is_not_checked(self):
        self.assertEqual(self.build_with(lambda s: s.replace("https://ipe.rest/og-image.png", "https://cdn.example.com/a.png")), [])

    def test_todo_placeholder_is_rejected(self):
        for field in ("excerpt-en", "excerpt-ko"):
            errs = self.build_with(lambda s: re.sub(r'(<meta name="ipe:%s" content=")' % field, r"\1TODO ", s))
            self.assertTrue(any("placeholder" in e and "TODO" in e for e in errs), (field, errs))
        errs = self.build_with(lambda s: s.replace("</p>", " TODO fix this.</p>", 1))
        self.assertTrue(any("placeholder" in e for e in errs), errs)
        errs = self.build_with(lambda s: re.sub(r'("keywords": ")', r"\1TODO ", s))
        self.assertTrue(any("placeholder" in e for e in errs), errs)

    def test_date_placeholder_is_rejected(self):
        errs = self.build_with(lambda s: re.sub(r'"dateModified": "[\d-]+"', '"dateModified": "YYYY-MM-DD"', s))
        self.assertTrue(any("YYYY-MM-DD" in e for e in errs), errs)
        errs = self.build_with(lambda s: re.sub(r'"dateModified": "[\d-]+"', '"dateModified": "2026-13-45"', s))
        self.assertTrue(any("real YYYY-MM-DD date" in e for e in errs), errs)

    def test_original_language_and_ko_meta_are_required(self):
        errs = self.build_with(lambda s: re.sub(r'<meta name="ipe:original"[^>]*>\n', "", s))
        self.assertTrue(any("ipe:original" in e for e in errs), errs)
        errs = self.build_with(lambda s: re.sub(r'<meta name="ipe:description-ko"[^>]*>\n', "", s))
        self.assertTrue(any("ipe:description-ko" in e for e in errs), errs)

    def test_template_slug_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_site(root)
            old = posts()[0]
            new = root / "scripts" / "journal_src" / "2026-10-20-slug.html"
            new.write_text(old.read_text(encoding="utf-8").replace(old.stem, new.stem), encoding="utf-8")
            errs = journal_sync.build(root)[1]
            self.assertTrue(any("template slug" in e for e in errs), errs)

    def test_unclosed_h2_is_rejected(self):
        errs = self.build_with(lambda s: s.replace("</article>", "<p>Use <h2> for sections</p></article>", 1))
        self.assertTrue(any("<h2>" in e for e in errs), errs)

    def test_untouched_template_is_rejected_and_balanced(self):
        tpl = (ROOT / "scripts" / "journal-post-template.html").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"<h2[ >]", tpl)), len(re.findall(r"</h2>", tpl)))
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "2026-10-30-new-post.html"
            f.write_text(tpl.replace("YYYY-MM-DD-slug", f.stem), encoding="utf-8")
            _, errs = journal_sync.load_post(f, ROOT)
            self.assertTrue(any("placeholder" in e for e in errs), errs)


class JournalI18n(unittest.TestCase):
    """Static per-language URLs, hreflang cluster reciprocity, JSON-LD translation links."""

    @classmethod
    def setUpClass(cls):
        import journal_i18n
        cls.I = journal_i18n
        cls.pages = {}  # url -> (path, src)
        j = ROOT / "journal"
        for f in j.rglob("index.html"):
            rel = f.relative_to(j).parent.as_posix()
            url = "https://ipe.rest/journal/" + (rel + "/" if rel != "." else "")
            cls.pages[url] = (f, f.read_text(encoding="utf-8"))
        # llms.txt lists only the languages available in the site picker.
        cls.live = {u: v for u, v in cls.pages.items() if (re.search(r"/journal/([^/]+)/", u) or [None, None])[1] not in cls.I.RETIRED}
        cls.live_tr = [l for l in cls.I.TR_LANGS if l not in cls.I.RETIRED]

    def hreflangs(self, src):
        return dict(re.findall(r'<link rel="alternate" hreflang="([^"]+)" href="([^"]+)">', src))

    def lds(self, src):
        return [json.loads(b) for b in LD.findall(src)]

    def page_for(self, url):
        return self.pages.get(url.split("?")[0])

    def test_translations_exist_for_every_language(self):
        slug = slug_of(posts()[0])
        for l in self.I.TR_LANGS:
            self.assertIn("https://ipe.rest/journal/%s/%s/" % (l, slug), self.pages, l)
            self.assertIn("https://ipe.rest/journal/%s/" % l, self.pages, l)

    def test_every_json_ld_block_parses(self):
        for url, (_, src) in self.pages.items():
            self.assertTrue(self.lds(src), url)

    def is_fallback(self, url):
        m = re.search(r"/journal/([^/]+)/([^/]+)/$", url)
        return bool(m) and m.group(1) in self.I.NO_POST_TRANSLATION and not has_json(m.group(2), m.group(1))

    def test_hreflang_clusters_are_reciprocal_and_self_referencing(self):
        for url, (_, src) in self.pages.items():
            if self.is_fallback(url):  # canonical -> /en/, outside every cluster (checked in test_fallback_pages_follow_the_rule)
                continue
            hl = self.hreflangs(src)
            canon = re.search(r'<link rel="canonical" href="([^"]+)"', src).group(1)
            self.assertIn("x-default", hl, url)
            shell = "data-chooser" in src
            if shell:  # language-less shell: canonical -> the /en/ page, same cluster as the language pages, not itself in it
                self.assertEqual(canon, hl["en"], url)
                self.assertNotIn(url, hl.values(), url)
            else:
                self.assertEqual(canon, url)
                self.assertIn(url, [h.split("?")[0] for h in hl.values()], "no self reference " + url)
            self.assertEqual(hl["x-default"], hl["en"], "x-default must be the /en/ page " + url)
            self.assertEqual(len(set(h for k, h in hl.items() if k != "x-default")), len(hl) - 1, "duplicate hreflang target " + url)
            for lang, target in hl.items():
                other = self.page_for(target)
                self.assertIsNotNone(other, "hreflang %s -> %s is not a page" % (lang, target))
                if lang != "x-default":
                    self.assertIn('<html lang="%s"' % lang, other[1], target)
                self.assertEqual(self.hreflangs(other[1]), hl, "cluster of %s differs from %s" % (target, url))

    def test_hreflang_covers_all_indexable_languages(self):
        for url, (_, src) in self.pages.items():
            if self.is_fallback(url):
                continue
            m = re.search(r"/journal/(?:[^/]+/)?(2\d{3}-[^/]+)/$", url)
            langs = indexable_post_langs(m.group(1)) if m else self.I.PAGE_LANGS
            self.assertEqual(set(self.hreflangs(src)), set(langs) | {"x-default"}, url)

    def test_fallback_pages_follow_the_rule(self):
        """A language without post translations: /journal/<lang>/<slug>/ exists, canonical -> /en/, noindex-free, in no sitemap/llms/hreflang."""
        llms = (ROOT / "llms.txt").read_text(encoding="utf-8")
        sm = (ROOT / "sitemap.xml").read_text(encoding="utf-8")
        n = 0
        for url, (_, src) in self.pages.items():
            if not self.is_fallback(url):
                continue
            n += 1
            slug = url.rstrip("/").rsplit("/", 1)[1]
            en = "https://ipe.rest/journal/en/%s/" % slug
            self.assertEqual(re.search(r'<link rel="canonical" href="([^"]+)"', src).group(1), en, url)
            hl = self.hreflangs(src)
            self.assertEqual(hl["x-default"], en, url)
            self.assertNotIn(url, hl.values(), url)
            self.assertNotIn(url, llms, url)
            self.assertNotIn("<loc>%s</loc>" % url, sm, url)
            for u, (_, other) in self.pages.items():  # no other page lists it as an hreflang alternate (the language picker may link it)
                self.assertNotIn(url, self.hreflangs(other).values(), u)
        self.assertEqual(n, sum(len(fallback_langs(slug_of(f))) for f in posts()))

    def test_html_lang_dir_and_og_locale(self):
        for url, (_, src) in self.pages.items():
            m = re.search(r"/journal/([a-z]{2}(?:-[A-Za-z]+)?)/", url)
            if not m:
                self.assertIn("data-chooser", src, url)  # x-default pages are the language choosers
                continue
            lang = m.group(1)
            self.assertIn('<html lang="%s" dir="%s">' % (lang, "rtl" if lang == "ar" else "ltr"), src, url)
            if self.is_fallback(url):  # shows the EN original: its og:locale/alternates are the en cluster's
                continue
            self.assertIn('<meta property="og:locale" content="%s">' % self.I.OG_LOCALE[lang], src, url)
            alts = re.findall(r'og:locale:alternate" content="([^"]+)"', src)
            ms = re.search(r"/journal/[^/]+/(2\d{3}-[^/]+)/$", url)
            pool = indexable_post_langs(ms.group(1)) if ms else self.I.PAGE_LANGS
            self.assertEqual(set(alts), {self.I.OG_LOCALE[l] for l in pool} - {self.I.OG_LOCALE[lang]}, url)

    def test_translated_post_json_ld_and_ai_note(self):
        slug = slug_of(posts()[0])
        orig_url = "https://ipe.rest/journal/%s/" % slug
        orig_ld = next(b for b in self.lds(self.pages["https://ipe.rest/journal/en/%s/" % slug][1]) if b["@type"] == "BlogPosting")
        listed = {w["inLanguage"]: w["@id"] for w in orig_ld["workTranslation"]}
        self.assertEqual(set(listed), set(self.I.LANGS) - set(self.I.NO_POST_TRANSLATION) - {"en"})
        orig_url = "https://ipe.rest/journal/en/%s/" % slug
        for l in [l for l in self.live_tr if l not in self.I.NO_POST_TRANSLATION]:
            url = "https://ipe.rest/journal/%s/%s/" % (l, slug)
            src = self.pages[url][1]
            blobs = self.lds(src)
            bp = next(b for b in blobs if b["@type"] == "BlogPosting")
            self.assertEqual(bp["inLanguage"], l)
            self.assertEqual(bp["@id"], url + "#article")
            self.assertEqual(listed[l], bp["@id"])
            self.assertEqual(bp["translationOfWork"]["@id"], orig_url + "#article")
            for k in ("image", "wordCount", "keywords", "about", "datePublished", "dateModified", "abstract", "author", "publisher"):
                self.assertTrue(bp.get(k), (l, k))
            self.assertNotIn("workTranslation", bp)
            self.assertIn("BreadcrumbList", [b["@type"] for b in blobs])
            self.assertIn('class="ai-note"', src)
            self.assertIn('href="/journal/en/%s/" hreflang="en"' % slug, src)  # link back to the original
            self.assertEqual(len(re.findall(r"<h1[ >]", src)), 1)
            self.assertIn("© 2026 ipe() · idle", src)
            self.assertIn("ipe(); // be still", src)

    def test_translated_list_has_blog_and_itemlist(self):
        for l in self.live_tr:
            src = self.pages["https://ipe.rest/journal/%s/" % l][1]
            graph = self.lds(src)[0]["@graph"]
            self.assertEqual({g["@type"] for g in graph}, {"Blog", "ItemList"})
            blog = next(g for g in graph if g["@type"] == "Blog")
            self.assertEqual(blog["inLanguage"], l)
            for it in next(g for g in graph if g["@type"] == "ItemList")["itemListElement"]:
                self.assertIsNotNone(self.page_for(it["url"]), it["url"])

    def test_sitemap_matches_html_hreflang(self):
        root = ET.parse(ROOT / "sitemap.xml").getroot()
        X = "{http://www.w3.org/1999/xhtml}link"
        seen = 0
        for u in root.findall(SM + "url"):
            loc = u.find(SM + "loc").text
            if not loc.startswith("https://ipe.rest/journal/"):
                continue
            self.assertNotIn("data-chooser", self.pages[loc][1], "shell in sitemap: " + loc)
            seen += 1
            self.assertIn(loc, self.pages, loc)
            sm = {l.get("hreflang"): l.get("href") for l in u.findall(X)}
            self.assertEqual(sm, self.hreflangs(self.pages[loc][1]), loc)
            self.assertTrue(u.find(SM + "lastmod").text, loc)
        self.assertEqual(seen, len([1 for u, (_, src) in self.pages.items() if "data-chooser" not in src and not self.is_fallback(u)]))

    def test_sitemap_lists_every_canonical_post_edition(self):
        canonical_editions = {}
        for url, (path, src) in self.pages.items():
            parts = path.relative_to(ROOT / "journal").parts
            if len(parts) != 3:
                continue
            _, slug, _ = parts
            urls = canonical_editions.setdefault(slug, set())
            if '<link rel="canonical" href="%s">' % url in src:
                urls.add(url)

        sitemap_editions = {}
        for loc in ET.parse(ROOT / "sitemap.xml").findall(SM + "url/" + SM + "loc"):
            post = re.fullmatch(r"https://ipe\.rest/journal/[^/]+/([^/]+)/", loc.text)
            if post:
                sitemap_editions.setdefault(post[1], []).append(loc.text)

        self.assertEqual(set(sitemap_editions), set(canonical_editions))
        for slug, urls in canonical_editions.items():
            with self.subTest(slug=slug):
                self.assertCountEqual(sitemap_editions[slug], urls)
                for url in sorted(urls):
                    alternates = self.hreflangs(self.pages[url][1])
                    self.assertEqual({href for lang, href in alternates.items() if lang != "x-default"}, urls, url)

    def test_llms_lists_every_translation(self):
        llms = (ROOT / "llms.txt").read_text(encoding="utf-8")
        for url, (_, src) in self.live.items():
            if "data-chooser" not in src and not self.is_fallback(url):  # shells and fallback pages are not listed (canonical -> /en/)
                self.assertIn(url, llms, url)

    def test_internal_links_resolve(self):
        for url, (_, src) in self.pages.items():
            for href in re.findall(r'<a [^>]*href="(/[^"#?]*)', src):
                f = ROOT / href.lstrip("/")
                self.assertTrue(f.is_dir() and (f / "index.html").exists() or f.is_file(), "%s -> %s" % (url, href))

    def test_asset_versions_match_service_worker(self):
        sw = (ROOT / "sw.js").read_text(encoding="utf-8")
        for url, (_, src) in self.pages.items():
            for asset in re.findall(r'(?:href|src)="(/journal/journal\.(?:css|js)\?v=\d+)"', src):
                self.assertIn("'%s'" % asset, sw, "%s uses %s not listed in sw.js CORE" % (url, asset))

    def test_missing_ui_strings_and_orphans_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_site(root)
            ui = root / "scripts" / "journal_i18n" / "ui.json"
            data = json.loads(ui.read_text(encoding="utf-8"))
            del data["ja"]["ai_label"]
            ui.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            _, errors = journal_sync.build(root)
            self.assertTrue(any("ui.json[ja] missing" in e and "ai_label" in e for e in errors), errors)
            # removing a translation source leaves its generated page behind -> reported as an orphan
            ui.write_text(json.dumps(json.loads((ROOT / "scripts" / "journal_i18n" / "ui.json").read_text(encoding="utf-8")), ensure_ascii=False), encoding="utf-8")
            (root / "scripts" / "journal_i18n" / slug_of(posts()[0]) / "id.json").unlink()
            _, errors = journal_sync.build(root)
            self.assertTrue(any("orphan" in e and "/id/" in e.replace("\\", "/") for e in errors), errors)


class JournalPublishTime(unittest.TestCase):
    """Dates show 'YYYY-MM-DD HH:MM' (KST, no seconds); machine values carry +09:00."""

    def test_every_post_has_published_at_and_it_is_rendered_in_all_languages(self):
        for f in posts():
            slug = slug_of(f)
            at = journal_sync.meta(f.read_text(encoding="utf-8"), "ipe:published-at")
            self.assertRegex(at or "", r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}\+09:00$", slug)
            label = at[:10] + " " + at[11:16]
            for lang in journal_sync.I18N.LANGS:
                post = (ROOT / "journal" / lang / slug / "index.html").read_text(encoding="utf-8")
                lst = (ROOT / "journal" / lang / "index.html").read_text(encoding="utf-8")
                for page in (post, lst):
                    self.assertIn('<time datetime="%s" data-ipe-time dir="ltr">%s KST</time>' % (at, label), page, (lang, slug))
                self.assertIn('"datePublished": "%s"' % at, post)
                self.assertIn('"datePublished": "%s"' % at, lst)
                self.assertIn('<meta property="article:published_time" content="%s">' % at, post)

    def test_localtime_script_is_inlined_verbatim_once_in_every_post_and_list(self):
        import hashlib
        canon = (ROOT / "shared" / "ipe-localtime.js").read_bytes()
        want = hashlib.sha256(canon).hexdigest()
        self.assertEqual(want, (ROOT / "shared" / "ipe-localtime.sha256").read_text().split()[0])
        slugs = [f.stem for f in posts()]
        n = 0
        for lang in journal_sync.I18N.LANGS:
            for rel in [Path("index.html")] + [Path(sl) / "index.html" for sl in slugs]:
                page = (ROOT / "journal" / lang / rel).read_text(encoding="utf-8")
                inline = [m for m in re.findall(r"<script>(.*?)</script>", page, re.S) if "ipe_theme" not in m]  # the ipe_theme pre-paint script is separate
                self.assertEqual(len(inline), 1, (lang, str(rel)))
                self.assertEqual(hashlib.sha256(inline[0].encode("utf-8")).hexdigest(), want, (lang, str(rel)))
                self.assertIn("</script>\n</body>", page)
                for dt in re.findall(r"<time datetime=\"([^\"]*)\" data-ipe-time", page):
                    self.assertRegex(dt, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}\+09:00$", (lang, str(rel)))
                self.assertNotRegex(page, r"<time(?![^>]*data-ipe-time)[^>]*T\d\d:\d\d", (lang, str(rel)))
                n += 1
        self.assertGreaterEqual(n, 12)

    def test_bad_published_at_is_rejected(self):
        f = posts()[0]
        src = f.read_text(encoding="utf-8")
        at = journal_sync.meta(src, "ipe:published-at")
        with tempfile.TemporaryDirectory() as d:
            for bad in (at[:16] + ":30+09:00", at[:16] + "Z", "2000-01-01T09:00+09:00"):
                g = Path(d) / f.name
                g.write_text(src.replace(at, bad), encoding="utf-8")
                _, errs = journal_sync.load_post(g)
                self.assertTrue(any("published-at" in e for e in errs), (bad, errs))


class JournalFeed(unittest.TestCase):
    """💡#126 — /journal/feed.xml (RSS 2.0, English, published posts only) + rel=alternate auto-discovery."""

    def loaded(self):
        return [journal_sync.load_post(f)[0] for f in posts()]

    def test_feed_is_valid_rss_with_one_item_per_published_post(self):
        today = journal_sync.today_kst().isoformat()
        want = [p for p in self.loaded() if p["published"] <= today]
        root = ET.fromstring((ROOT / "journal" / "feed.xml").read_text(encoding="utf-8"))
        self.assertEqual(root.tag, "rss")
        self.assertEqual(root.get("version"), "2.0")
        items = root.findall("./channel/item")
        self.assertEqual(len(items), len(want))
        self.assertGreaterEqual(len(items), 5)
        links = [i.findtext("link") for i in items]
        self.assertEqual(links, ["https://ipe.rest/journal/en/%s/" % p["slug"] for p in sorted(want, key=lambda p: (p["published"], p.get("published_at") or "", p["slug"]), reverse=True)])
        for i in items:
            self.assertEqual(i.findtext("guid"), i.findtext("link"))
            self.assertRegex(i.findtext("pubDate"), r"^[A-Z][a-z]{2}, \d\d [A-Z][a-z]{2} \d{4} \d\d:\d\d:\d\d \+0900$")
            self.assertTrue(i.findtext("title") and i.findtext("description"))

    def test_future_posts_are_left_out(self):
        posts_ = self.loaded()
        newest = max(p["published"] for p in posts_)
        before = datetime.date.fromisoformat(newest) - datetime.timedelta(days=1)
        items = ET.fromstring(journal_sync.render_feed(posts_, today=before)).findall("./channel/item")
        self.assertEqual(len(items), len([p for p in posts_ if p["published"] <= before.isoformat()]))
        self.assertLess(len(items), len(posts_))
        none = ET.fromstring(journal_sync.render_feed(posts_, today=datetime.date(2000, 1, 1)))
        self.assertEqual(none.findall("./channel/item"), [])

    def test_feed_is_not_in_the_sitemap_and_slug_is_reserved(self):
        self.assertNotIn("feed.xml", (ROOT / "sitemap.xml").read_text(encoding="utf-8"))
        self.assertIn("feed", journal_sync.RESERVED_SLUGS)

    def test_autodiscovery_link_on_list_posts_and_home(self):
        tag = '<link rel="alternate" type="application/rss+xml" title="ipe() Journal" href="https://ipe.rest/journal/feed.xml">'
        pages = [ROOT / "journal" / "index.html", ROOT / "journal" / "en" / "index.html", ROOT / "journal" / "ko" / "index.html",
                 ROOT / "index.html", ROOT / "en" / "index.html", ROOT / "ko" / "index.html"]
        pages += [ROOT / "journal" / "en" / p.stem / "index.html" for p in posts()]
        for page in pages:
            self.assertEqual(page.read_text(encoding="utf-8").count(tag), 1, str(page.relative_to(ROOT)))


if __name__ == "__main__":
    unittest.main()


class JournalPostNav(unittest.TestCase):
    """Every post page ends with prev/next + the 3 newest other posts of the same language (internal links, SEO)."""

    def test_nav_in_every_language_links_same_language_only(self):
        _p = {q["slug"]: q for q in (journal_sync.load_post(f)[0] for f in posts())}
        slugs = sorted(_p, key=lambda s: (_p[s]["published"], _p[s].get("published_at") or "", s))  # same-day posts order by time, then slug
        for lang in journal_sync.I18N.LANGS:
            for i, slug in enumerate(slugs):
                src = (ROOT / "journal" / lang / slug / "index.html").read_text(encoding="utf-8")
                m = re.search(r'<nav class="post-nav".*?</nav>', src, re.S)
                self.assertTrue(m, (lang, slug))
                links = re.findall(r'href="([^"]+)"', m.group(0))
                self.assertTrue(links and all(l.startswith("/journal/%s/20" % lang) for l in links), (lang, slug, links))
                self.assertNotIn("/journal/%s/%s/" % (lang, slug), links)
                self.assertEqual(len(re.findall(r'<ul class="pn-list">.*?</ul>', m.group(0), re.S)), 1)
                self.assertLessEqual(len(re.findall(r"<li>", m.group(0).split('pn-list')[-1])), 3)
                prev = '<li class="pn-prev">' in m.group(0)
                nxt = '<li class="pn-next">' in m.group(0)
                self.assertEqual(prev, i > 0, (lang, slug))
                self.assertEqual(nxt, i < len(slugs) - 1, (lang, slug))

    def test_nav_does_not_touch_lastmod_and_ignores_future_posts(self):
        allp = {"a": {"en": {"title": "A"}}, "b": {"en": {"title": "B"}}, "c": {"en": {"title": "C"}}, "d": {"en": {"title": "D"}}}
        ps = [{"slug": s, "published": d, "published_at": ""} for s, d in
              (("a", "2026-10-01"), ("b", "2026-10-02"), ("c", "2026-10-03"), ("d", "2026-10-09"))]
        today = datetime.date(2026, 10, 5)
        nav = journal_sync.nav_for("b", "en", ps, allp, today)
        self.assertEqual(nav["prev"], ("a", "A"))
        self.assertEqual(nav["next"], ("c", "C"))
        self.assertEqual([s for s, _ in nav["related"]], ["c", "a"])  # d is in the future
        self.assertIsNone(journal_sync.nav_for("c", "en", ps, allp, today)["next"])
        # adding links must not move lastmod: the generated sitemap is already in sync (test_in_sync_and_valid) and carries no nav text
        self.assertNotIn("post-nav", (ROOT / "sitemap.xml").read_text(encoding="utf-8"))


class JournalLengthLint(unittest.TestCase):
    """SERP length lint: warns (never fails the build) on long titles/descriptions; translated descriptions are kept within limits."""

    def test_lint_flags_long_title_and_description_per_language(self):
        ui = {"en": {"title_suffix": " — ipe() journal"}, "ja": {"title_suffix": ""}}
        allp = {"s": {"en": {"title": "t" * 50, "description": "d" * 161}, "ja": {"title": "あ" * 41, "description": "あ" * 110}}}
        w = journal_sync.length_warnings(allp, ui)
        self.assertEqual(len(w), 3, w)
        self.assertTrue(any(x.startswith("title 66 > 60: en/") for x in w))
        self.assertTrue(any(x.startswith("title 41 > 40: ja/") for x in w))
        self.assertTrue(any(x.startswith("description 161 > 160: en/") for x in w))

    def test_translated_descriptions_fit_the_limit(self):
        for f in sorted((ROOT / "scripts" / "journal_i18n").glob("*/*.json")):
            d = json.loads(f.read_text(encoding="utf-8"))["description"]
            lim = journal_sync.DESC_MAX_CJK if f.stem in journal_sync.CJK_LANGS else journal_sync.DESC_MAX
            self.assertLessEqual(len(d), lim, "%s/%s" % (f.parent.name, f.name))


class JournalWordLint(unittest.TestCase):
    """Body length (English prose): <400 words warns; a post dated 2026-10-30 or later with <300 words is an error."""

    def test_constants(self):
        self.assertEqual((journal_sync.LINT_WARN_WORDS, journal_sync.LINT_ERROR_WORDS, journal_sync.LINT_ERROR_FROM),
                         (400, 300, "2026-10-30"))

    def test_levels(self):
        lint = journal_sync.word_lint
        self.assertEqual(lint("old", "2026-10-29", 280)[0], "warning")   # existing post: warning only
        self.assertEqual(lint("old", "2026-10-29", 50)[0], "warning")
        self.assertEqual(lint("new", "2026-10-30", 280)[0], "error")
        self.assertEqual(lint("new", "2026-11-05", 299)[0], "error")
        self.assertEqual(lint("new", "2026-10-30", 300)[0], "warning")
        self.assertEqual(lint("new", "2026-10-30", 350)[0], "warning")
        self.assertEqual(lint("new", "2026-10-30", 399)[0], "warning")
        self.assertEqual(lint("new", "2026-10-30", 400)[0], None)
        self.assertEqual(lint("new", "2026-10-30", 450)[0], None)
        level, msg = lint("2026-10-30-stub", "2026-10-30", 280)
        self.assertIn("2026-10-30-stub", msg)
        self.assertIn("280 words", msg)

    def new_post_build(self, extra_words):
        """Build a copy of the site plus a 2026-10-30 post made from the oldest real one, padded by extra_words words."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_site(root)
            old = shortest_post()
            new = root / "scripts" / "journal_src" / "2026-10-30-lint-probe.html"
            s = old.read_text(encoding="utf-8").replace(old.stem, new.stem).replace(old.stem[:10], "2026-10-30")
            # fixed 100-word stub so the probe does not depend on how long the real posts are (all are 400+ now)
            s = re.sub(r'(<div class="prose" lang="en">).*?(</div>)', lambda m: m.group(1) + "<p>" + " ".join(["stub"] * 100) + "</p>" + m.group(2), s, count=1, flags=re.S)
            if extra_words:
                s = s.replace('<div class="prose" lang="en">', '<div class="prose" lang="en"><h2>Probe</h2><p>%s</p>' % " ".join(["word"] * extra_words), 1)
            new.write_text(s, encoding="utf-8")
            clone_translations(root, old.stem, new.stem)
            words = journal_sync.prose_words(s, "en")
            writes, errors = journal_sync.build(root)
            return words, errors, list(journal_sync.WARNINGS), any(f.parent.name == new.stem for f in writes)

    def test_short_new_post_fails_loudly_not_silently(self):
        words, errors, _, _ = self.new_post_build(0)
        self.assertLess(words, 300)
        self.assertTrue(any("2026-10-30-lint-probe" in e and "%d words" % words in e for e in errors), errors)

    def test_new_post_between_300_and_400_only_warns(self):
        words, errors, warnings, _ = self.new_post_build(350 - STUB_WORDS)
        self.assertTrue(300 <= words < 400, words)
        self.assertEqual(errors, [])
        self.assertTrue(any("2026-10-30-lint-probe" in w and "%d words" % words in w for w in warnings), warnings)

    def test_long_new_post_is_quiet(self):
        words, errors, warnings, _ = self.new_post_build(450 - STUB_WORDS)
        self.assertGreaterEqual(words, 400)
        self.assertEqual(errors, [])
        self.assertFalse(any("lint-probe" in w and "words" in w for w in warnings), warnings)

    def test_existing_posts_warn_but_never_fail(self):
        errors = journal_sync.build(ROOT)[1]
        self.assertEqual(errors, [])
        body = [w for w in journal_sync.WARNINGS if w.startswith("body ")]
        short = [p for p in posts() if journal_sync.prose_words(p.read_text(encoding="utf-8"), "en") < journal_sync.LINT_WARN_WORDS]
        self.assertEqual(len(body), len(short), body)   # exactly the posts still under 400 words warn


class JournalNoFutureDates(unittest.TestCase):
    """JSON-LD must never carry a datePublished/dateModified that has not happened yet (KST)."""

    def test_future_post_is_rejected_by_the_generator(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_site(root)
            old = posts()[0]
            new = root / "scripts" / "journal_src" / "2099-01-01-from-the-future.html"
            s = old.read_text(encoding="utf-8")
            new.write_text(s.replace(old.stem, new.stem).replace("2026-10-20", "2099-01-01"), encoding="utf-8")
            _, errors = journal_sync.build(root)
            self.assertTrue(any("in the future" in e for e in errors), errors)

    def test_published_pages_have_no_future_dates_in_json_ld(self):
        today = journal_sync.today_kst().isoformat()
        bad = []
        for f in (ROOT / "journal").rglob("index.html"):
            for raw in LD.findall(f.read_text(encoding="utf-8")):
                for key, val in re.findall(r'"(datePublished|dateModified)":\s*"(\d{4}-\d{2}-\d{2})', raw):
                    if val > today:
                        bad.append("%s %s=%s" % (f.relative_to(ROOT), key, val))
        self.assertEqual(bad, [])


class JournalShellSeo(unittest.TestCase):
    """The language-less shells (/journal/ and /journal/<slug>/) must never compete with the /en/ pages
    (Search Console: shell chosen as Google canonical over /journal/en/<slug>/). Rule: shell canonical = /en/,
    hreflang x-default = /en/ on EVERY journal page, shells not in the sitemap, and no noindex on the shell
    (noindex + canonical to another URL = mixed signals)."""

    SITE = "https://ipe.rest"

    def shells(self):
        return [ROOT / "journal" / "index.html"] + [ROOT / "journal" / f.stem / "index.html" for f in posts()]

    def en_url(self, shell):
        rel = shell.relative_to(ROOT / "journal").parent.as_posix()
        return "%s/journal/en/%s" % (self.SITE, "" if rel == "." else rel + "/")

    def test_shell_canonical_is_en(self):
        shells = self.shells()
        self.assertEqual(len(shells), len(posts()) + 1)
        for f in shells:
            src = f.read_text(encoding="utf-8")
            self.assertIn('<link rel="canonical" href="%s">' % self.en_url(f), src, f)
            self.assertNotRegex(src, r'<meta name="robots" content="[^"]*noindex', f)

    def test_x_default_is_en_on_every_journal_page(self):
        n = 0
        for f in (ROOT / "journal").rglob("index.html"):
            src = f.read_text(encoding="utf-8")
            m = re.search(r'<link rel="alternate" hreflang="x-default" href="([^"]+)"', src)
            self.assertIsNotNone(m, f)
            en = re.search(r'<link rel="alternate" hreflang="en" href="([^"]+)"', src).group(1)
            self.assertEqual(m.group(1), en, f)
            self.assertIn("/journal/en/", m.group(1), f)
            n += 1
        published = posts()
        retired = {
            lang: sum(has_json(post.stem, lang) for post in published)
            for lang in journal_sync.I18N.RETIRED
        }
        # The 12 live editions and the chooser have directories for every post.
        # Downloaded legacy translations also keep their article and list pages.
        live_and_chooser = (len(journal_sync.I18N.LANGS) + 1) * (len(published) + 1)
        self.assertEqual(n, live_and_chooser + sum(count + 1 for count in retired.values() if count))

    def test_sitemap_has_no_shell(self):
        root = ET.parse(ROOT / "sitemap.xml").getroot()
        locs = {u.find(SM + "loc").text for u in root.findall(SM + "url")}
        for f in self.shells():
            rel = f.relative_to(ROOT / "journal").parent.as_posix()
            self.assertNotIn("%s/journal/%s" % (self.SITE, "" if rel == "." else rel + "/"), locs, f)
        for u in root.findall(SM + "url"):  # x-default hreflang inside the sitemap points at /en/ too
            for l in u.findall("{http://www.w3.org/1999/xhtml}link"):
                if l.get("hreflang") == "x-default" and "/journal/" in l.get("href"):
                    self.assertIn("/journal/en/", l.get("href"))

    def test_generator_emits_the_rule(self):
        """The rule lives in the generator, so a new post gets it automatically."""
        I = journal_sync.I18N
        self.assertEqual(dict(I.post_cluster("2026-10-31-x", {"en", "ko"}))["x-default"], I.post_url("2026-10-31-x", "en"))
        self.assertEqual(dict(I.list_cluster({"en", "ko"}))["x-default"], I.list_url("en"))
