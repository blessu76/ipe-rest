import contextlib
import datetime as dt
import fcntl
import io
import json
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import publish_next as pub  # noqa: E402

DATE = dt.date(2026, 12, 3)
FIXED = dt.datetime(2026, 12, 3, 17, 45, tzinfo=pub.KST)
TEST_SLUG = "synthetic-publisher-fixture"


def fixture(queue, slug=TEST_SLUG, date=DATE):
    """An invented article and simulated review, used only in an isolated queue."""
    folder = queue / slug
    (folder / "i18n").mkdir(parents=True)
    src = (ROOT / "scripts/journal-post-template.html").read_text(encoding="utf-8")
    src = src.split("-->\n", 1)[1].replace("YYYY-MM-DD-slug", f"YYYY-MM-DD-{slug}")
    src = src.replace('    <p>TODO EN body.', '    <h2>Test passage</h2>\n    <p>' + "fixture " * 405)
    (folder / "source.html").write_text(src.replace("TODO", "Synthetic"), encoding="utf-8")
    for name in pub.TRANSLATIONS:
        text = f"Fixture {Path(name).stem}"
        data = {key: text for key in pub.I18N.POST_KEYS}
        data["body"] = f"<p>{text}</p>"
        (folder / name).write_text(json.dumps(data), encoding="utf-8")
    manifest = {"slug": slug, "reviewer": "iris", "date": date.isoformat(),
                "sha256": {name: pub.sha256((folder / name).read_bytes()) for name in pub.REVIEWED_FILES}}
    (folder / "iris-review.json").write_text(json.dumps(manifest), encoding="utf-8")
    return folder


class PublisherTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.base = self.root / "state"
        self.base.mkdir()
        self.queue = self.root / "queue"
        self.args = types.SimpleNamespace(base=self.base, queue=self.queue, schedule=None,
                                          dry_run=False, now=FIXED, local_origin=None)
        self.publisher = pub.Publisher(self.args)
        self.schedule = self.base / "slots.json"
        self.row = {"idle": ["15:14"], "draft": ["16:00-16:10"], "pawstcard": ["12:00"], "ipe-rest": "17:45"}
        self.schedule.write_text(json.dumps({str(DATE): self.row}), encoding="utf-8")

    def test_schedule_is_stable_and_disallows_forbidden_and_nearby_ticks(self):
        blocked, reserved = pub.read_schedule(self.schedule, DATE)
        self.assertEqual(reserved, pub.minute("17:45"))
        self.assertEqual(pub.pick_slot(DATE, blocked), pub.pick_slot(DATE, blocked))
        for hm in ("11:55", "12:00", "13:00", "14:25", "15:10", "15:20", "16:15", "17:55"):
            with self.subTest(hm=hm):
                self.assertFalse(pub.available(pub.minute(hm), blocked))
        for hm in ("12:10", "14:30", "17:50"):
            self.assertTrue(pub.available(pub.minute(hm), blocked))
        self.assertEqual(self.publisher.choose_slot(DATE), (reserved, True))
        self.row["draft"].append("17:47")
        self.schedule.write_text(json.dumps({str(DATE): self.row}), encoding="utf-8")
        self.assertEqual(self.publisher.choose_slot(DATE), (reserved, False))
        with self.assertRaises(pub.SoftFail):
            self.publisher.choose_slot(DATE + dt.timedelta(days=1))

    def test_live_draft_slot_can_block_a_saved_reservation(self):
        self.assertEqual(self.publisher.choose_slot(DATE), (pub.minute("17:45"), True))
        slot = self.publisher.draft_slot
        slot.parent.mkdir()
        slot.write_text(json.dumps({"day": str(DATE), "minute": pub.minute("17:46")}), encoding="utf-8")
        self.assertEqual(self.publisher.choose_slot(DATE), (pub.minute("17:45"), False))

    def test_future_slot_is_automatic_when_no_manual_rows_exist(self):
        self.schedule.unlink()
        future = DATE + dt.timedelta(days=1)
        reports = {
            "idle": "published today (from clone content/): none\ntoday's slot: 15:19 KST\n",
            "pawstcard": f"  next eligible publish: {future}T12:58+09:00 (queued)\n",
        }
        with mock.patch.object(pub, "peer_report", side_effect=lambda _, peer, now: reports[peer]):
            slot, allowed = self.publisher.choose_slot(future)
        self.assertTrue(allowed)
        self.assertFalse(15 * 60 + 10 <= slot < 15 * 60 + 29)
        self.assertFalse(12 * 60 + 50 <= slot < 13 * 60 + 8)
        self.assertEqual(self.publisher.read("daily-slot.json"), {"day": str(future), "slot": pub.clock(slot)})

    def test_pawstcard_published_after_probe_still_protects_its_actual_slot(self):
        self.schedule.write_text(json.dumps({str(DATE): {"ipe-rest": "17:45"}}), encoding="utf-8")
        for peer, script in (("idle", "publish_next.py"), ("pawstcard", "publish_journal.py")):
            path = self.root / f"{peer}-publish" / "repo" / "scripts" / script
            path.parent.mkdir(parents=True)
            path.touch()
        actual = f"{DATE}T12:02+09:00"
        failure = f"journal: errors\n  pet-sitting.md: published_at {actual} is in the future\n"
        replies = [
            subprocess.CompletedProcess([], 0, "published today (from clone content/): none\ntoday's slot: 15:14 KST\n"),
            subprocess.CompletedProcess([], 1, failure),
            subprocess.CompletedProcess([], 0, f"---\npublished_at: {actual}\n---\n"),
            subprocess.CompletedProcess([], 0, "  would publish: —\n  next eligible publish: 2026-12-04T13:00+09:00\n"),
        ]
        with mock.patch.object(pub, "command", side_effect=replies) as command:
            blocked, reserved = self.publisher.peer_reservations(DATE)
        self.assertEqual(reserved, pub.minute("17:45"))
        self.assertTrue(pub.available(reserved, blocked))
        self.assertFalse(pub.available(pub.minute("15:15"), blocked))
        self.assertFalse(pub.available(pub.minute("12:10"), blocked))
        self.assertTrue(pub.available(pub.minute("12:15"), blocked))
        idle, probe, evidence, retry = [call.args for call in command.call_args_list]
        self.assertEqual(idle[-1], f"{DATE}T11:55:00+09:00")
        self.assertEqual(probe[-1], f"{DATE}T11:55:00+09:00")
        self.assertEqual(evidence[1:], ("git", "show", "refs/remotes/origin/main:journal/posts/pet-sitting.md"))
        self.assertEqual(retry[-1], f"{DATE}T12:02:00+09:00")

    def test_pawstcard_schedule_errors_still_soft_fail(self):
        script = self.root / "pawstcard-publish/repo/scripts/publish_journal.py"
        script.parent.mkdir(parents=True)
        script.touch()
        actual = f"{DATE}T12:02+09:00"
        valid_error = f"pet-sitting.md: published_at {actual} is in the future"
        cases = (
            ("updated date", [valid_error.replace("published_at", "updated")], []),
            ("mixed errors", [valid_error, "other.md: placeholder text in the body"], []),
            ("after observation", [valid_error.replace("12:02", "17:46")], []),
            ("next day", [valid_error.replace(str(DATE), "2026-12-04")], []),
            ("not committed on origin/main", [valid_error], [subprocess.CompletedProcess([], 128, "")]),
            ("retry error", [valid_error], [
                subprocess.CompletedProcess([], 0, f"---\npublished_at: {actual}\n---\n"),
                subprocess.CompletedProcess([], 1, "journal: errors\n  other.md: missing image\n"),
            ]),
        )
        for name, errors, remaining in cases:
            with self.subTest(name=name):
                report = "journal: errors\n  " + "\n  ".join(errors) + "\n"
                replies = [subprocess.CompletedProcess([], 1, report), *remaining]
                with mock.patch.object(pub, "command", side_effect=replies) as command:
                    with self.assertRaisesRegex(pub.SoftFail, "pawstcard schedule reader failed"):
                        pub.peer_targets(self.root, "pawstcard", DATE, FIXED)
                self.assertEqual(command.call_count, len(replies))

    def test_pre_push_check_blocks_a_peer_that_missed_its_planned_slot(self):
        reports = {
            "idle": "queue: 2 entries\ndecision now: (False, 'already published')\n",
            "pawstcard": "  would publish: —\n",
        }
        with mock.patch.object(pub, "peer_report", side_effect=lambda _, peer, now: reports[peer]):
            pub.check_peer_delay(self.root, FIXED)
            reports["pawstcard"] = "  would publish: delayed-article (+11 langs)\n"
            with self.assertRaisesRegex(pub.SoftFail, "pawstcard reports a publication due now"):
                pub.check_peer_delay(self.root, FIXED)
            lock = self.root / "pawstcard-publish" / "lock"
            lock.mkdir(parents=True)
            with self.assertRaisesRegex(pub.SoftFail, "pawstcard publishing lock is active"):
                pub.check_peer_delay(self.root, FIXED)
            lock.rmdir()
            reports["idle"] = "queue: 2 entries\ndecision now: (True, 'slot overdue')\n"
            with self.assertRaisesRegex(pub.SoftFail, "idle reports a publication due now"):
                pub.check_peer_delay(self.root, FIXED)

    def test_queue_requires_exact_reviewed_bytes(self):
        folder = fixture(self.queue)
        loaded = pub.load_item(folder, DATE)
        self.assertEqual(set(loaded.files), pub.REVIEWED_FILES)
        self.assertIn("i18n/pt.json", loaded.files)
        with self.assertRaises(pub.HardFail):
            pub.load_item(folder, DATE - dt.timedelta(days=1))
        path = folder / "i18n/pt.json"
        path.write_bytes(path.read_bytes() + b" ")
        with self.assertRaisesRegex(pub.HardFail, "SHA-256 mismatch"):
            pub.load_item(folder, DATE)
        path.write_bytes(loaded.files["i18n/pt.json"])
        extra = folder / "i18n/zh.json"
        extra.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(pub.HardFail, "exactly 10"):
            pub.load_item(folder, DATE)
        extra.unlink()
        source = folder / "source.html"
        source.unlink()
        source.symlink_to(folder / "iris-review.json")
        with self.assertRaisesRegex(pub.HardFail, "regular file"):
            pub.load_item(folder, DATE)

    def test_unknown_and_duplicate_manifest_keys_are_rejected(self):
        report = fixture(self.queue) / "iris-review.json"
        original = report.read_text(encoding="utf-8")
        report.write_text(original.replace('{"slug"', '{"reviewer": "iris", "slug"'), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            pub.load_item(report.parent, DATE)
        report.write_text(original.replace('{"slug"', '{"unknown": true, "slug"'), encoding="utf-8")
        with self.assertRaisesRegex(pub.HardFail, "review identity"):
            pub.load_item(report.parent, DATE)

    def test_stamp_uses_kst_publication_and_manifest_review_dates(self):
        folder = fixture(self.queue, date=DATE - dt.timedelta(days=1))
        (self.root / pub.SOURCE).mkdir(parents=True)
        (self.root / pub.I18N_DIR).mkdir(parents=True)
        key = pub.stage_item(self.root, pub.load_item(folder, DATE), FIXED)
        src = (self.root / pub.SOURCE / f"{key}.html").read_text(encoding="utf-8")
        self.assertEqual(pub.journal.meta(src, "ipe:published-at"), "2026-12-03T17:45+09:00")
        self.assertEqual(pub.journal.meta(src, "ipe:copy-review-date"), "2026-12-02")
        self.assertEqual(pub.journal.meta(src, "ipe:copy-review"), "iris")
        self.assertFalse((self.root / pub.I18N_DIR / key / "iris-review.json").exists())

    def test_origin_guards_date_slug_and_timestamp(self):
        paths = ["scripts/journal_src/2026-12-02-one-story.html"]
        lookup = lambda _: '<meta name="ipe:published-at" content="2026-12-03T17:45+09:00">'
        self.assertIn("already published on", pub.publication_conflict(paths, lookup, DATE))
        self.assertIn("slug already", pub.publication_conflict(paths, lookup, dt.date(2026, 12, 4), "one-story"))
        self.assertIn("timestamp", pub.publication_conflict(paths, lookup, DATE, timestamp=pub.datetime_stamp(FIXED)))
        self.assertIsNone(pub.publication_conflict(paths, lookup, dt.date(2026, 12, 4), "other-story"))

    def test_lock_and_hard_latch_prevent_work(self):
        (self.base / "repo" / ".git").mkdir(parents=True)
        with (self.base / "publish.lock").open("a") as lock, mock.patch.object(self.publisher, "tick") as tick:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.publisher.run(False), 0)
            tick.assert_not_called()
        with mock.patch.object(self.publisher, "tick", side_effect=pub.HardFail("red green gate")) as tick:
            self.assertEqual(self.publisher.run(False), 1)
            self.assertIn("red green gate", (self.base / "FAILED").read_text(encoding="utf-8"))
            self.assertEqual(self.publisher.run(False), 0)
            tick.assert_called_once()

    def test_soft_failures_and_low_stock_are_private(self):
        (self.base / "repo" / ".git").mkdir(parents=True)
        with mock.patch.object(self.publisher, "tick", side_effect=pub.SoftFail("fetch failed")):
            for _ in range(3):
                self.assertEqual(self.publisher.run(False), 1)
        self.assertTrue((self.base / "SOFT_ALERT").is_file())
        self.assertFalse((self.base / "FAILED").exists())
        self.publisher.stock([None] * 6, {})
        self.assertTrue((self.base / "STOCK_ALERT").is_file())
        self.publisher.stock([None] * 7, {})
        self.assertFalse((self.base / "STOCK_ALERT").exists())

    def test_unknown_push_is_reconciled_before_any_new_attempt(self):
        pending = {"sha": "a" * 40, "slug": TEST_SLUG}
        self.publisher.save("pending.json", pending)
        error = subprocess.CompletedProcess([], 1)
        with mock.patch.object(self.publisher, "sync", return_value="b" * 40), \
                mock.patch.object(pub, "command", return_value=error), \
                mock.patch.object(self.publisher, "push") as push:
            with self.assertRaisesRegex(pub.SoftFail, "push outcome unknown"):
                self.publisher.tick(self.root)
            push.assert_not_called()
        self.assertEqual(self.publisher.read("pending.json"), pending)

    def test_live_failure_keeps_remote_identity_and_does_not_requeue(self):
        folder = fixture(self.queue)
        pending = {"sha": "a" * 40, "slug": TEST_SLUG, "key": f"{DATE}-{TEST_SLUG}",
                   "stamp": pub.datetime_stamp(FIXED), "review_hash": pub.load_item(folder, DATE).review_hash,
                   "confirmed_at": (FIXED - pub.LIVE_GRACE).isoformat()}
        self.publisher.save("pending.json", pending)
        with mock.patch.object(pub, "command", return_value=subprocess.CompletedProcess([], 0)), \
                mock.patch.object(pub, "git", return_value='<div class="prose">\n<p>Expected.</p>\n  </div>'), \
                mock.patch.object(pub, "verify_live", return_value=["https://ipe.rest/example/"]), \
                mock.patch.object(pub, "checkout", return_value=contextlib.nullcontext(self.root)), \
                mock.patch.object(self.publisher, "inventory", return_value=([], [], {})):
            self.assertEqual(self.publisher.reconcile(self.root, "b" * 40, pending), 1)
        self.assertFalse(folder.exists())
        self.assertTrue((self.queue / ".published" / TEST_SLUG).is_dir())
        self.assertFalse((self.base / "pending.json").exists())
        self.assertEqual(self.publisher.read("last-result.json")["status"], "published_with_warning")

    def test_live_requires_same_body_timestamp_list_and_canonical_sitemap(self):
        key = f"{DATE}-{TEST_SLUG}"
        stamp = pub.datetime_stamp(FIXED)
        sha = "a" * 40
        prose = "<p>Expected.</p>"
        editions = {lang: (prose, stamp) for lang in pub.LANGUAGES}
        responses = {}
        sitemap = ['<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
        for lang in pub.LANGUAGES:
            url = pub.I18N.post_url(key, lang)
            responses[url] = (
                f'<link rel="canonical" href="{url}"><time datetime="{stamp}">'
                f'<div class="prose">\n{prose}\n  </div>'
            )
            responses[pub.I18N.list_url(lang)] = f'<a href="/journal/{lang}/{key}/">Fixture</a>'
            sitemap.append(f"<url><loc>{url}</loc><lastmod>{DATE}</lastmod></url>")
        sitemap_url = "https://ipe.rest/sitemap.xml"
        responses[sitemap_url] = "\n".join(sitemap) + "</urlset>"

        def get(url, version):
            self.assertEqual(version, sha)
            return responses[url]

        self.assertEqual(pub.verify_live(key, editions, sha, get), [])
        wrong = pub.I18N.post_url(key, "ko")
        responses[wrong] = responses[wrong].replace(prose, "<p>Different article.</p>")
        responses[pub.I18N.list_url("ja")] = "A stale list"
        responses[sitemap_url] = "A stale sitemap"
        self.assertEqual(set(pub.verify_live(key, editions, sha, get)),
                         {wrong, pub.I18N.list_url("ja"), sitemap_url})

    def test_status_does_not_write_to_state_directory(self):
        self.publisher.dry = True
        before = {p.name for p in self.base.iterdir()}
        with mock.patch.object(self.publisher, "inventory", return_value=([], [], {})), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.publisher.status(self.root, "a" * 40), 0)
        self.assertEqual({p.name for p in self.base.iterdir()}, before)


if __name__ == "__main__":
    unittest.main()
