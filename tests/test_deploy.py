import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = (ROOT / ".github" / "workflows" / "deploy.yml").read_text(encoding="utf-8")
BUILD = ROOT / "scripts" / "build_site.sh"
ADSENSE_META = ROOT / "scripts" / "adsense_meta.py"
ADSENSE_JSON = ROOT / "scripts" / "adsense.json"
KEY_FILE = re.compile(r"^[0-9a-f]{32,}\.txt$")
CLIENT_RE = re.compile(r"ca-pub-[0-9]{16}")  # fullmatch 대상 — adsense_meta.py 와 같은 규칙
ADSENSE_TAG = re.compile(r'<meta name="google-adsense-account" content="ca-pub-[0-9]{16}">')
ACCOUNT_NAME = "google-adsense-account"  # 문자열 자체 — 빈 값일 때는 어떤 표기의 흔적도 없어야 한다

# a minimal but realistic page head, close to what the site ships
PAGE = "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n<title>x</title>\n</head>\n<body>hi</body>\n</html>\n"


def run_adsense(site, config):
    """Run scripts/adsense_meta.py with python3 and a given config; return the CompletedProcess."""
    return subprocess.run([sys.executable, str(ADSENSE_META), str(site), "--config", str(config)],
                          capture_output=True, text=True)

MUST_HAVE = ["CNAME", ".nojekyll", "robots.txt", "ads.txt", "sitemap.xml", "llms.txt", "sw.js", "manifest.webmanifest",
             "index.html", "og-image.png", "fonts/inter-400.woff2", "go/redirects.json",
             "404.html", "journal/index.html", "journal/journal.css", "journal/journal.js", "en/index.html", "ko/index.html"]
MUST_NOT = ["scripts", "tests", "vendor", ".github", ".git", ".gitignore", "README.md", "_site"]


class DeployWorkflow(unittest.TestCase):
    def test_uploads_built_site_not_repo_root(self):
        self.assertIn("scripts/build_site.sh _site", WORKFLOW)
        self.assertRegex(WORKFLOW, r"path:\s*'_site'")
        self.assertNotRegex(WORKFLOW, r"path:\s*'\.'")

    def test_indexnow_runs_after_deploy_and_never_blocks_it(self):
        i = WORKFLOW.index("- name: Notify IndexNow")
        block = WORKFLOW[i:WORKFLOW.index("- name:", i + 10)]
        self.assertGreater(i, WORKFLOW.index("actions/deploy-pages"))
        self.assertIn("continue-on-error: true", block)
        self.assertIn("scripts/indexnow.py --today", block)
        self.assertNotRegex(block, r"[0-9a-f]{32}")  # no key value in the workflow

    def test_build_script_excludes_dev_dirs(self):
        sh = BUILD.read_text(encoding="utf-8")
        for ex in ("/scripts/", "/tests/", "/vendor/", "/.github/"):
            self.assertIn("--exclude='%s'" % ex, sh)

    @unittest.skipUnless(shutil.which("rsync"), "rsync 가 PATH 에 없다 — 설치 후 다시 실행 (build_site.sh 가 rsync 를 쓴다)")
    def test_built_site_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            subprocess.run([str(BUILD), str(out)], check=True, capture_output=True)
            for rel in MUST_HAVE:
                if rel == "CNAME" and not (ROOT / "CNAME").exists():
                    continue  # 레포에 CNAME 이 있을 때만(Pages 설정에서 도메인 관리 시 없음)
                self.assertTrue((out / rel).exists(), "missing in _site: " + rel)
            for rel in MUST_NOT:
                self.assertFalse((out / rel).exists(), "must not ship: " + rel)
            self.assertEqual(list(out.rglob("*.md")), [])
            self.assertEqual(list(out.rglob(".DS_Store")), [])
            keys = [p for p in out.glob("*.txt") if KEY_FILE.match(p.name)]
            src_keys = [p for p in ROOT.glob("*.txt") if KEY_FILE.match(p.name)]
            self.assertTrue(keys and len(keys) == len(src_keys), "IndexNow key files must ship")

    def test_ads_txt_lines_are_comments_or_valid_records(self):
        record = re.compile(r"^google\.com, pub-\d{16}, (DIRECT|RESELLER), f08c47fec0942fa0$")
        lines = (ROOT / "ads.txt").read_text(encoding="utf-8").splitlines()
        self.assertTrue(lines)
        for ln in lines:
            self.assertTrue(ln.startswith("#") or record.match(ln), "bad ads.txt line: " + ln)

    def test_404_page_is_noindex_and_links_home(self):
        html = (ROOT / "404.html").read_text(encoding="utf-8")
        self.assertRegex(html, r'<meta name="robots" content="noindex, follow">')
        self.assertNotIn("canonical", html)
        self.assertNotIn("hreflang", html)
        for href in ("/en/", "/journal/en/", "/"):
            self.assertIn('href="%s"' % href, html)

    def test_public_pages_do_not_reference_dev_dirs(self):
        pat = re.compile(r"""["'(=/ ](?:scripts|tests)/""")
        bad = []
        for p in ROOT.rglob("*"):
            rel = p.relative_to(ROOT)
            if rel.parts[0] in ("scripts", "tests", ".git", ".github", "_site") or not p.is_file():
                continue
            if p.suffix not in (".html", ".js", ".css", ".json", ".xml", ".txt", ".webmanifest"):
                continue
            if pat.search(p.read_text(encoding="utf-8", errors="ignore")):
                bad.append(str(rel))
        self.assertEqual(bad, [])


class AdSenseMeta(unittest.TestCase):
    """The publisher meta tag is injected at build time from scripts/adsense.json — never into the sources."""

    def _site(self, tmp, names=("index.html", "en/index.html", "journal/en/x/index.html")):
        site = Path(tmp) / "site"
        for rel in names:
            p = site / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(PAGE, encoding="utf-8")
        return site

    def _config(self, tmp, value):
        cfg = Path(tmp) / "adsense.json"
        cfg.write_text(value, encoding="utf-8")
        return cfg

    def test_repo_config_is_empty_or_valid(self):
        data = json.loads(ADSENSE_JSON.read_text(encoding="utf-8"))
        self.assertEqual(set(data), {"client"}, "adsense.json 은 client 키 하나만 가져야 한다")
        client = data["client"]
        # 발급 전에는 빈 값, 발급 뒤에는 ca-pub-<16 digits> — 그 둘만 허용(오타로 배포되는 일 방지)
        self.assertTrue(client == "" or CLIENT_RE.fullmatch(client),
                        "client 는 빈 값이거나 ca-pub-<16 digits> 여야 한다: %r" % client)

    def test_build_script_invokes_the_injector_with_the_one_config(self):
        sh = BUILD.read_text(encoding="utf-8")
        self.assertIn("scripts/adsense_meta.py", sh)
        self.assertIn("--config scripts/adsense.json", sh)
        # no ad script is ever added at build time
        self.assertNotIn("adsbygoogle", sh)

    def test_empty_client_inserts_nothing_and_keeps_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = self._site(tmp)
            before = {p: p.read_bytes() for p in site.rglob("*.html")}
            cfg = self._config(tmp, json.dumps({"client": ""}))
            r = run_adsense(site, cfg)
            self.assertEqual(r.returncode, 0, r.stderr)
            for p, b in before.items():
                self.assertEqual(p.read_bytes(), b, "빈 값인데 결과물이 바뀌었다: " + str(p))
            for p in site.rglob("*.html"):
                text = p.read_text(encoding="utf-8")
                self.assertNotIn(ACCOUNT_NAME, text, "빈 값인데 계정 문자열이 남았다: " + str(p))
                self.assertFalse(ADSENSE_TAG.search(text))

    def test_fake_client_inserts_exactly_one_in_every_html(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = self._site(tmp)
            cfg = self._config(tmp, json.dumps({"client": "ca-pub-0000000000000000"}))
            r = run_adsense(site, cfg)
            self.assertEqual(r.returncode, 0, r.stderr)
            pages = list(site.rglob("*.html"))
            self.assertTrue(pages)
            for p in pages:
                text = p.read_text(encoding="utf-8")
                self.assertEqual(len(ADSENSE_TAG.findall(text)), 1, "HTML 마다 정확히 1개여야: " + str(p))
                self.assertIn('<meta name="google-adsense-account" content="ca-pub-0000000000000000">\n</head>', text)

    def test_running_twice_does_not_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = self._site(tmp)
            cfg = self._config(tmp, json.dumps({"client": "ca-pub-1234567890123456"}))
            run_adsense(site, cfg)
            after_first = {p: p.read_text(encoding="utf-8") for p in site.rglob("*.html")}
            r2 = run_adsense(site, cfg)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            for p, text in after_first.items():
                self.assertEqual(p.read_text(encoding="utf-8"), text, "두 번 돌리면 안 바뀌어야: " + str(p))
                self.assertEqual(len(ADSENSE_TAG.findall(text)), 1)

    def test_existing_meta_is_not_duplicated(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = self._site(tmp, names=("index.html",))
            p = site / "index.html"
            tag = '<meta name="google-adsense-account" content="ca-pub-' + "9" * 16 + '">'
            p.write_text(PAGE.replace("</head>", tag + "\n</head>"), encoding="utf-8")
            cfg = self._config(tmp, json.dumps({"client": "ca-pub-" + "9" * 16}))
            r = run_adsense(site, cfg)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(len(ADSENSE_TAG.findall(p.read_text(encoding="utf-8"))), 1)

    def test_conflicting_existing_meta_fails(self):
        """이미 다른 게시자 ID 가 박혀 있으면 조용히 덮거나 두 개를 남기지 않고 멈춘다."""
        with tempfile.TemporaryDirectory() as tmp:
            site = self._site(tmp, names=("index.html",))
            p = site / "index.html"
            p.write_text(PAGE.replace("</head>", '<meta name="google-adsense-account" content="ca-pub-' + "1" * 16 + '">\n</head>'), encoding="utf-8")
            cfg = self._config(tmp, json.dumps({"client": "ca-pub-" + "2" * 16}))
            r = run_adsense(site, cfg)
            self.assertNotEqual(r.returncode, 0, "다른 ID 가 있으면 실패해야 함")
            text = p.read_text(encoding="utf-8")
            self.assertEqual(len(re.findall(r'name="google-adsense-account"', text)), 1, "파일은 손대지 않아야 함")
            self.assertIn("ca-pub-" + "1" * 16, text)

    def test_other_id_in_reversed_attribute_order_fails(self):
        """content 가 name 앞에 오는 등 속성 순서가 달라도 다른 ID 면 멈춘다."""
        with tempfile.TemporaryDirectory() as tmp:
            site = self._site(tmp, names=("index.html",))
            p = site / "index.html"
            tag = '<meta content="ca-pub-' + "1" * 16 + '" name="google-adsense-account">'
            p.write_text(PAGE.replace("</head>", tag + "\n</head>"), encoding="utf-8")
            before = p.read_text(encoding="utf-8")
            cfg = self._config(tmp, json.dumps({"client": "ca-pub-" + "2" * 16}))
            r = run_adsense(site, cfg)
            self.assertNotEqual(r.returncode, 0, "속성 순서만 다른 다른 ID 도 실패해야 함")
            self.assertEqual(p.read_text(encoding="utf-8"), before, "파일은 손대지 않아야 함")

    def test_single_quoted_tags_are_recognized(self):
        """작은따옴표로 쓴 태그도 찾는다 — 같은 ID 면 그대로 두고, 다른 ID 면 멈춘다."""
        with tempfile.TemporaryDirectory() as tmp:
            site = self._site(tmp, names=("index.html",))
            p = site / "index.html"
            tag = "<meta name='google-adsense-account' content='ca-pub-" + "9" * 16 + "'>"
            p.write_text(PAGE.replace("</head>", tag + "\n</head>"), encoding="utf-8")
            before = p.read_text(encoding="utf-8")
            cfg = self._config(tmp, json.dumps({"client": "ca-pub-" + "9" * 16}))
            r = run_adsense(site, cfg)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(p.read_text(encoding="utf-8"), before, "같은 ID 면 바이트 그대로")
            self.assertEqual(p.read_text(encoding="utf-8").count(ACCOUNT_NAME), 1, "중복이 생기면 안 됨")
        with tempfile.TemporaryDirectory() as tmp:
            site = self._site(tmp, names=("index.html",))
            p = site / "index.html"
            tag = "<meta name='google-adsense-account' content='ca-pub-" + "1" * 16 + "'>"
            p.write_text(PAGE.replace("</head>", tag + "\n</head>"), encoding="utf-8")
            cfg = self._config(tmp, json.dumps({"client": "ca-pub-" + "9" * 16}))
            r = run_adsense(site, cfg)
            self.assertNotEqual(r.returncode, 0, "작은따옴표의 다른 ID 면 실패해야 함")

    def test_same_id_plus_other_id_fails(self):
        """설정과 같은 ID 가 있어도 다른 ID 태그가 하나 더 있으면 멈춘다."""
        with tempfile.TemporaryDirectory() as tmp:
            site = self._site(tmp, names=("index.html",))
            p = site / "index.html"
            tags = ('<meta name="google-adsense-account" content="ca-pub-' + "9" * 16 + '">\n'
                    '<meta name="google-adsense-account" content="ca-pub-' + "1" * 16 + '">\n')
            p.write_text(PAGE.replace("</head>", tags + "</head>"), encoding="utf-8")
            before = p.read_text(encoding="utf-8")
            cfg = self._config(tmp, json.dumps({"client": "ca-pub-" + "9" * 16}))
            r = run_adsense(site, cfg)
            self.assertNotEqual(r.returncode, 0, "같은 ID + 다른 ID 는 실패해야 함")
            self.assertEqual(p.read_text(encoding="utf-8"), before, "파일은 손대지 않아야 함")

    def test_same_id_twice_fails(self):
        """같은 ID 라도 태그가 두 개면 멈춘다 — 통과는 정확히 한 개일 때뿐이다."""
        with tempfile.TemporaryDirectory() as tmp:
            site = self._site(tmp, names=("index.html",))
            p = site / "index.html"
            tag = '<meta name="google-adsense-account" content="ca-pub-' + "9" * 16 + '">'
            p.write_text(PAGE.replace("</head>", tag + "\n" + tag + "\n</head>"), encoding="utf-8")
            before = p.read_text(encoding="utf-8")
            cfg = self._config(tmp, json.dumps({"client": "ca-pub-" + "9" * 16}))
            r = run_adsense(site, cfg)
            self.assertNotEqual(r.returncode, 0, "같은 ID 두 개도 실패해야 함")
            self.assertEqual(p.read_text(encoding="utf-8"), before, "파일은 손대지 않아야 함")

    def test_self_closing_tags_are_recognized(self):
        """`/>` 로 닫은 태그도 찾는다 — 같은 ID 면 그대로 두고, 다른 ID 면 멈춘다."""
        with tempfile.TemporaryDirectory() as tmp:
            site = self._site(tmp, names=("index.html",))
            p = site / "index.html"
            tag = '<meta name="google-adsense-account" content="ca-pub-' + "9" * 16 + '"/>'
            p.write_text(PAGE.replace("</head>", tag + "\n</head>"), encoding="utf-8")
            before = p.read_text(encoding="utf-8")
            cfg = self._config(tmp, json.dumps({"client": "ca-pub-" + "9" * 16}))
            r = run_adsense(site, cfg)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(p.read_text(encoding="utf-8"), before, "같은 ID 면 바이트 그대로")
            self.assertEqual(p.read_text(encoding="utf-8").count(ACCOUNT_NAME), 1, "중복이 생기면 안 됨")
        with tempfile.TemporaryDirectory() as tmp:
            site = self._site(tmp, names=("index.html",))
            p = site / "index.html"
            tag = '<meta name="google-adsense-account" content="ca-pub-' + "1" * 16 + '" />'
            p.write_text(PAGE.replace("</head>", tag + "\n</head>"), encoding="utf-8")
            cfg = self._config(tmp, json.dumps({"client": "ca-pub-" + "9" * 16}))
            r = run_adsense(site, cfg)
            self.assertNotEqual(r.returncode, 0, "`/>` 표기의 다른 ID 면 실패해야 함")

    def test_non_ascii_digits_are_rejected(self):
        """\\d 는 유니코드 숫자를 받으므로 [0-9] 로 막는다 — 아랍어-인도 숫자 16자리도 실패해야 한다."""
        arabic = "".join(chr(0x0660 + i % 10) for i in range(16))
        with tempfile.TemporaryDirectory() as tmp:
            site = self._site(tmp, names=("index.html",))
            cfg = self._config(tmp, json.dumps({"client": "ca-pub-" + arabic}))
            r = run_adsense(site, cfg)
            self.assertNotEqual(r.returncode, 0, "비-ASCII 숫자는 실패해야 함")
            self.assertFalse(ADSENSE_TAG.search((site / "index.html").read_text(encoding="utf-8")))

    def test_bad_client_format_fails(self):
        for bad in ("pub-0000000000000000", "ca-pub-123", "ca-pub-12345678901234567", "ca-pub-00000000000000xz",
                    "ca-pub-0000000000000000 extra", "ca-pub-0000000000000000\n"):
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as tmp:
                site = self._site(tmp, names=("index.html",))
                cfg = self._config(tmp, json.dumps({"client": bad}))
                r = run_adsense(site, cfg)
                self.assertNotEqual(r.returncode, 0, "형식이 틀리면 실패해야 함: " + bad)
                self.assertFalse(ADSENSE_TAG.search((site / "index.html").read_text(encoding="utf-8")))

    def test_missing_or_broken_config_fails_loudly(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = self._site(tmp, names=("index.html",))
            missing = Path(tmp) / "nope.json"
            self.assertNotEqual(run_adsense(site, missing).returncode, 0)
            for broken in ("{not json", '{"client": }', "[]", '{"other": 1}', '{"client": 123}'):
                with self.subTest(broken=broken):
                    cfg = self._config(tmp, broken)
                    r = run_adsense(site, cfg)
                    self.assertNotEqual(r.returncode, 0, "조용히 넘어가면 안 됨: " + broken)
                    self.assertFalse(ADSENSE_TAG.search((site / "index.html").read_text(encoding="utf-8")))

    @unittest.skipUnless(shutil.which("rsync"), "rsync 가 PATH 에 없다")
    def test_real_build_follows_the_repo_config(self):
        """실제 build_site.sh 를 레포 설정값으로 돌린다 — 빈 값이면 계정 문자열 자체가 0번, 유효 ID면 HTML 마다 1개."""
        client = json.loads(ADSENSE_JSON.read_text(encoding="utf-8"))["client"]
        expected = 0 if client == "" else 1
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            subprocess.run([str(BUILD), str(out)], check=True, capture_output=True)
            pages = list(out.rglob("*.html"))
            self.assertTrue(pages)
            for p in pages:
                text = p.read_text(encoding="utf-8")
                self.assertEqual(len(ADSENSE_TAG.findall(text)), expected,
                                 "%s: 설정 client=%r → 태그 %d개 기대" % (p, client, expected))
                if expected == 0:
                    self.assertNotIn(ACCOUNT_NAME, text, "%s: 빈 값이면 google-adsense-account 문자열이 아예 없어야 함" % p)
                if expected == 1:
                    self.assertIn('content="%s">\n</head>' % client, text)


if __name__ == "__main__":
    unittest.main()
