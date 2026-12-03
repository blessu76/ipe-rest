#!/usr/bin/env python3
"""Publish one Iris-reviewed ipe.rest journal entry from the private queue."""
import argparse
import concurrent.futures
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import journal_sync as journal

I18N = journal.I18N
KST = ZoneInfo("Asia/Seoul")
ORIGIN = "https://github.com/blessu76/ipe-rest.git"
BASE = Path.home() / ".ipe/ipe-rest-publish"
QUEUE = Path.home() / ".ipe/queue/ipe-rest"
LANGUAGES = tuple(I18N.K.SUPPORTED)
TRANSLATIONS = {f"i18n/{I18N.K.legacy_code(lang)}.json" for lang in LANGUAGES if lang not in I18N.ORIG_LANGS}
REVIEWED_FILES = TRANSLATIONS | {"source.html"}
SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
HEX_SHA = re.compile(r"[0-9a-f]{64}")
SOURCE = Path("scripts/journal_src")
I18N_DIR = Path("scripts/journal_i18n")
START, END, TICK = 12 * 60, 18 * 60 - 5, 5  # 17:55 is excluded
FORBIDDEN = ((10 * 60, 11 * 60), (13 * 60, 14 * 60 + 30))
SIBLINGS = {"idle", "draft", "pawstcard"}
MIN_STOCK = 7
LIVE_GRACE = dt.timedelta(minutes=12)
NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
PROSE = re.compile(r'<div class="prose">\n(.*?)\n  </div>', re.S)
STAMP = "YYYY-MM-DDTHH:MM+09:00"
CACHE = re.compile(r"(?m)^const CACHE = 'ipe-v([0-9]+)';$")
LIVE_TIMEOUT = 6
PAW_KST_STAMP = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}\+09:00"
PAW_PUBLISHED_AFTER_PROBE = re.compile(
    rf"(?P<name>[a-z0-9-]+\.md): published_at (?P<stamp>{PAW_KST_STAMP}) is in the future"
)


class HardFail(Exception):
    """A gate failed. Requires operator review."""


class SoftFail(Exception):
    """A transient issue or an unavailable coordination entry."""


class PeerReportFailed(SoftFail):
    def __init__(self, peer, result):
        super().__init__(f"{peer} schedule reader failed")
        self.result = result


@dataclass(frozen=True)
class Item:
    slug: str
    date: str
    files: dict
    review_hash: str


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def read_json(data):
    return json.loads(data, object_pairs_hook=unique_object)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def iso_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("expected YYYY-MM-DD")
    return dt.date.fromisoformat(value)


def load_item(folder, day):
    slug = folder.name
    if (not SLUG.fullmatch(slug) or journal.DIR_RE.fullmatch(slug)
            or slug in journal.RESERVED_SLUGS or folder.is_symlink() or not folder.is_dir()):
        raise HardFail("invalid undated queue folder")
    i18n = folder / "i18n"
    if (i18n.is_symlink() or not i18n.is_dir()
            or {p.name for p in folder.iterdir()} != {"source.html", "i18n", "iris-review.json"}
            or {f"i18n/{p.name}" for p in i18n.iterdir()} != TRANSLATIONS):
        raise HardFail("expected source.html, iris-review.json and exactly 10 translation files")
    files = {}
    for name in sorted(REVIEWED_FILES | {"iris-review.json"}):
        path = folder / name
        if path.is_symlink() or not path.is_file():
            raise HardFail(f"{name} must be a regular file")
        files[name] = path.read_bytes()
    proof = files.pop("iris-review.json")
    review = read_json(proof.decode("utf-8"))
    if (not isinstance(review, dict) or set(review) != {"slug", "reviewer", "date", "sha256"}
            or review["slug"] != slug or review["reviewer"] != "iris" or iso_date(review["date"]) > day):
        raise HardFail("invalid Iris review identity, slug or date")
    hashes = review["sha256"]
    if not isinstance(hashes, dict) or set(hashes) != REVIEWED_FILES:
        raise HardFail("Iris review must bind the exact set of manuscript files")
    for name, data in files.items():
        if not isinstance(hashes[name], str) or not HEX_SHA.fullmatch(hashes[name]) or sha256(data) != hashes[name]:
            raise HardFail(f"Iris SHA-256 mismatch for {name}")
    source = files["source.html"].decode("utf-8")
    if (journal.meta(source, "ipe:published-at") != STAMP
            or "</head>" not in source
            or re.search(r"<meta\b[^>]*\bipe:copy-review", source, re.I)
            or re.search(r"\bTODO\b", source)
            or any(not journal.block(source, rf'<div class="prose" lang="{lang}">(.*?)</div>')
                   for lang in I18N.ORIG_LANGS)):
        raise HardFail("source must have EN and KO prose, an undated stamp and no copy-review meta")
    for name in sorted(TRANSLATIONS):
        data = read_json(files[name].decode("utf-8"))
        if (not isinstance(data, dict) or not set(I18N.POST_KEYS) <= data.keys()
                or any(not isinstance(data[key], str) or not data[key].strip() for key in I18N.POST_KEYS)
                or "dateModified" in data or I18N.check_post_data(name, data)):
            raise HardFail(f"invalid or independently dated translation {name}")
    return Item(slug, review["date"], files, sha256(proof))


def minute(value):
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError("expected HH:MM in KST")
    h, m = map(int, value.split(":"))
    return h * 60 + m


def clock(mins):
    return f"{mins // 60:02}:{mins % 60:02}"


def read_schedule(path, day, draft_slot=None, peer_schedule=None):
    config = read_json(path.read_text(encoding="utf-8")) if path.is_file() else {}
    if not isinstance(config, dict):
        raise HardFail("slot coordination must be a JSON object")
    row = config.get(day.isoformat(), {})
    if not isinstance(row, dict) or row.keys() - (SIBLINGS | {"ipe-rest"}):
        raise HardFail("unknown site in slot coordination")
    blocked = list(FORBIDDEN)
    for site in sorted(SIBLINGS):
        override = row.get(site, [])
        if not isinstance(override, list) or any(not isinstance(value, str) for value in override):
            raise HardFail(f"invalid slot list for {site}")
        values = list(override)
        if peer_schedule and site != "draft":
            try:
                values.extend(peer_schedule(site, day))
            except SoftFail:
                if site not in row:
                    raise
        for value in values:
            start, separator, end = value.partition("-")
            first = minute(start)
            last = minute(end) if separator else first
            if first > last:
                raise HardFail(f"reversed slot range for {site}")
            # Includes the other publisher's five-minute tick and a five-minute buffer.
            blocked.append((first - TICK, last + 2 * TICK))
    if draft_slot and draft_slot.is_file():
        draft = read_json(draft_slot.read_text(encoding="utf-8"))
        if not isinstance(draft, dict):
            raise HardFail("draft slot.json must be a JSON object")
        if draft.get("day") == day.isoformat():
            target = draft.get("minute")
            if type(target) is not int or not 0 <= target < 24 * 60:
                raise HardFail("invalid draft slot minute")
            blocked.append((target - TICK, target + 2 * TICK))
    reserved = row.get("ipe-rest")
    if reserved is not None and not isinstance(reserved, str):
        raise HardFail("ipe-rest reservation must be HH:MM in KST")
    return blocked, minute(reserved) if reserved is not None else None


def peer_report(state, peer, now):
    repo = state / f"{peer}-publish" / "repo"
    script, mode = {
        "idle": ("publish_next.py", "--status"),
        "pawstcard": ("publish_journal.py", "--dry-run"),
    }[peer]
    script = repo / "scripts" / script
    if not script.is_file():
        raise SoftFail(f"{peer} schedule reader is unavailable")
    result = command(repo, sys.executable, "-B", str(script), mode, "--now", now.isoformat(), timeout=15)
    if result.returncode:
        raise PeerReportFailed(peer, result)
    return result.stdout


def confirmed_paw_publications(repo, result, probe, observed_at):
    """Confirm that every probe error comes from a same-day publication already on origin/main."""
    lines = result.stdout.splitlines()
    if result.returncode != 1 or len(lines) < 2 or lines[0] != "journal: errors":
        return []
    errors = [PAW_PUBLISHED_AFTER_PROBE.fullmatch(line.strip()) for line in lines[1:]]
    if not all(errors):
        return []
    published = []
    for error in errors:
        stamp = error["stamp"]
        try:
            at = dt.datetime.fromisoformat(stamp)
        except ValueError:
            return []
        if at.date() != probe.date() or not probe < at <= observed_at:
            return []
        # The dry-run also reads the private queue and uncommitted files.
        path = f"refs/remotes/origin/main:journal/posts/{error['name']}"
        source = command(repo, "git", "show", path, timeout=15)
        front, close, _ = source.stdout.partition("\n---\n")
        if (source.returncode or not close or not front.startswith("---\n")
                or f"published_at: {stamp}" not in front.splitlines()[1:]):
            return []
        published.append(at)
    return published


def peer_targets(state, peer, day, observed_at):
    # The pre-window clock lets each publisher report its first eligibility without
    # simulating a due article as published. Existing published times still count.
    probe = dt.datetime.combine(day, dt.time(11, 55), KST)
    published_times = []
    try:
        report = peer_report(state, peer, probe)
    except PeerReportFailed as exc:
        if peer != "pawstcard":
            raise
        published_times = confirmed_paw_publications(
            state / "pawstcard-publish" / "repo", exc.result, probe, observed_at
        )
        if not published_times:
            raise
        report = peer_report(state, peer, max(published_times))
    if peer == "idle":
        slot = re.search(r"today's slot: (\d{2}:\d{2}) KST", report)
        published = re.search(r"published today \(from clone content/\): ([^\n]+)", report)
        if not slot or not published:
            raise SoftFail("could not read idle's scheduled time")
        times = published[1]
        return [slot[1]] if times == "none" else times.split(", ")
    slot = re.search(rf"(?m)^\s*next eligible publish: ({PAW_KST_STAMP})", report)
    if not slot:
        raise SoftFail("could not read Pawstcard's scheduled time")
    targets = [at.strftime("%H:%M") for at in published_times]
    candidate = dt.datetime.fromisoformat(slot[1])
    if candidate.date() == day:
        targets.append(candidate.strftime("%H:%M"))
    return targets


def check_peer_delay(state, now):
    # Re-evaluate the installed eligibility rules in case a peer missed its slot.
    for peer in ("idle", "pawstcard"):
        if peer_busy(state, peer):
            raise SoftFail(f"{peer} publishing lock is active")
        if (state / f"{peer}-publish" / "FAILED").is_file():
            continue
        report = peer_report(state, peer, now)
        if peer == "idle":
            queue = re.search(r"queue: (\d+) entr", report)
            due = re.search(r"decision now: \((True|False),", report)
            if not queue or not due:
                raise SoftFail("idle's current publication decision is unconfirmed")
            ready = int(queue[1]) > 0 and due[1] == "True"
        else:
            due = re.search(r"(?m)^\s*would publish: ([^\n]+)", report)
            if not due:
                raise SoftFail("Pawstcard's current publication decision is unconfirmed")
            ready = due[1].strip() != "—"
        if ready:
            raise SoftFail(f"{peer} reports a publication due now")


def available(slot, blocked):
    return (START <= slot < END and slot % TICK == 0
            and all(slot + TICK <= start or slot >= end for start, end in blocked))


def pick_slot(day, blocked):
    choices = [slot for slot in range(START, END, TICK) if available(slot, blocked)]
    if not choices:
        raise SoftFail("no five-minute slot remains after checking all constraints")
    seed = sha256(f"ipe.rest journal {day.isoformat()}".encode())
    return choices[int(seed, 16) % len(choices)]


def datetime_stamp(now):
    return now.isoformat(timespec="minutes")


def source_names(output):
    return [path for path in output.splitlines()
            if Path(path).parent == SOURCE and Path(path).suffix == ".html"
            and journal.DIR_RE.fullmatch(Path(path).stem)]


def publication_conflict(paths, source_text, day, slug=None, timestamp=None):
    for path in paths:
        key = Path(path).stem
        at = journal.meta(source_text(path), "ipe:published-at")
        if timestamp and at == timestamp:
            return f"publish timestamp already used ({key})"
        if slug and key[11:] == slug:
            return f"slug already published ({key})"
        if key[:10] == day.isoformat() or at[:10] == day.isoformat():
            return f"already published on {day} ({key})"
    return None


def stage_item(repo, item, now):
    date = now.date().isoformat()
    key = f"{date}-{item.slug}"
    source = item.files["source.html"].decode("utf-8")
    source = source.replace(STAMP, datetime_stamp(now)).replace("YYYY-MM-DD", date)
    source = source.replace(
        "</head>",
        '<meta name="ipe:copy-review" content="iris">\n'
        f'<meta name="ipe:copy-review-date" content="{item.date}">\n</head>',
        1,
    )
    (repo / SOURCE / f"{key}.html").write_text(source, encoding="utf-8")
    target = repo / I18N_DIR / key
    target.mkdir(exist_ok=True)
    for name in TRANSLATIONS:
        (target / Path(name).name).write_bytes(item.files[name])
    return key


def sitemap_entries(text):
    records = {}
    for entry in ET.fromstring(text).findall("s:url", NS):
        loc = entry.findtext("s:loc", namespaces=NS)
        if not loc or loc in records:
            raise HardFail("invalid or duplicated sitemap URL")
        records[loc] = entry.findtext("s:lastmod", namespaces=NS)
    if not records:
        raise HardFail("sitemap contains no URL entries")
    return records


def verify_sitemap(before, after, key):
    expected = {I18N.post_url(key, lang) for lang in LANGUAGES}
    if set(after) - set(before) != expected or not set(before) <= set(after):
        raise HardFail("sitemap must retain every previous URL and add exactly the 12 canonical editions")
    if any(after[url] != key[:10] for url in expected):
        raise HardFail("new sitemap URL has the wrong publication date")
    old_posts = (url for url in before if urlsplit(url).path.startswith("/journal/")
                 and urlsplit(url).path.strip("/").count("/") == 2)
    if any(before[url] != after[url] for url in old_posts):
        raise HardFail("an existing journal edition changed its sitemap date")


def verify_staged(changes, key):
    expected_inputs = {str(SOURCE / f"{key}.html")} | {
        str(I18N_DIR / key / Path(name).name) for name in TRANSLATIONS
    }
    expected_pages = {f"journal/{lang}/{key}/index.html" for lang in LANGUAGES}
    expected_additions = expected_inputs | expected_pages | {f"journal/{key}/index.html"}
    journal_page = re.compile(r"journal/(?:[a-zA-Z-]+/)?(?:\d{4}-\d{2}-\d{2}-[a-z0-9-]+/)?index\.html")
    home_pages = {"index.html"} | {f"{lang}/index.html" for lang in I18N.PAGE_LANGS}
    allowed_files = home_pages | {"sitemap.xml", "llms.txt", "sw.js", "journal/feed.xml"}
    entries = changes.rstrip("\0").split("\0")
    added = set()
    for status, path in zip(entries[::2], entries[1::2]):
        if status not in {"A", "M"}:
            raise HardFail(f"unexpected change {status} to {path}")
        if status == "A":
            added.add(path)
        elif path not in allowed_files and not journal_page.fullmatch(path):
            raise HardFail(f"unexpected modified path: {path}")
    if added != expected_additions:
        raise HardFail("staging must add precisely the source, translations, 12 localized pages and chooser")


def published_body(page):
    match = PROSE.search(page)
    if not match or not match.group(1).strip():
        raise HardFail("expected localized article prose is missing")
    return match.group(1)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def live_get(url, sha):
    nonce = os.urandom(8).hex()
    req = urllib.request.Request(f"{url}?v={sha}&check={nonce}", headers={"Cache-Control": "no-cache"})
    with urllib.request.build_opener(NoRedirect).open(req, timeout=LIVE_TIMEOUT) as response:
        if response.status != 200:
            raise OSError(f"HTTP {response.status}")
        return response.read().decode("utf-8")


def verify_live(key, pages, sha, get=live_get):
    checks = {}
    for lang, (body, stamp) in pages.items():
        url = I18N.post_url(key, lang)
        checks[url] = lambda page, u=url, b=body, at=stamp: (
            f'<link rel="canonical" href="{u}">' in page
            and f'<time datetime="{at}"' in page
            and published_body(page) == b
        )
        checks[I18N.list_url(lang)] = lambda page, u=url: f'href="{urlsplit(u).path}"' in page

    def sitemap_matches(text):
        records = sitemap_entries(text)
        return all(records.get(I18N.post_url(key, lang)) == key[:10] for lang in pages)

    checks[I18N.SITE + "/sitemap.xml"] = sitemap_matches

    def check(task):
        url, validate = task
        try:
            return None if validate(get(url, sha)) else url
        except (OSError, ValueError, HardFail, ET.ParseError):
            return url

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        return [url for url in pool.map(check, checks.items()) if url]


def peer_busy(state, peer):
    lock = state / f"{peer}-publish" / "lock"
    if not lock.is_dir():
        return False
    try:
        pid = int((lock / "pid").read_text(encoding="utf-8").strip())
        if pid <= 0:
            return True
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OSError, ValueError):
        return lock.is_dir()
    return True


def command(repo, *args, timeout=120, lock=None):
    try:
        return subprocess.run(args, cwd=repo, text=True, encoding="utf-8", errors="replace",
                              capture_output=True, timeout=timeout,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                              pass_fds=() if lock is None else (lock,))
    except subprocess.TimeoutExpired as exc:
        raise SoftFail(f"{Path(args[0]).name} timed out") from exc


def git(repo, *args):
    result = command(repo, "git", *args)
    if result.returncode:
        raise HardFail(f"git {args[0]} failed")
    return result.stdout.strip()


@contextlib.contextmanager
def checkout(repo, sha):
    with tempfile.TemporaryDirectory(prefix="ipe-journal-stage-") as tmp:
        stage = Path(tmp) / "repo"
        git(Path(tmp), "clone", "--quiet", "--shared", "--no-checkout", str(repo), str(stage))
        git(stage, "checkout", "--quiet", "--detach", sha)
        yield stage


class Publisher:
    def __init__(self, args):
        self.base = args.base.resolve()
        self.queue = args.queue.resolve()
        self.schedule = (args.schedule or self.base / "slots.json").resolve()
        self.draft_slot = self.base.parent / "draft-publish/slot.json"
        self.dry = args.dry_run
        self.fixed_now = args.now
        self.remote = str(args.local_origin.resolve()) if args.local_origin else ORIGIN
        self.lock_fd = None

    def now(self):
        return self.fixed_now or dt.datetime.now(KST)

    def read(self, name):
        path = self.base / name
        return read_json(path.read_text(encoding="utf-8")) if path.exists() else None

    def save(self, name, data):
        if self.dry:
            return
        path = self.base / name
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.base, delete=False) as fh:
            tmp = Path(fh.name)
            try:
                json.dump(data, fh, ensure_ascii=False)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
                tmp.replace(path)
            finally:
                tmp.unlink(missing_ok=True)

    def soft(self, message):
        print(f"SOFT: {message}")
        count = (self.read("soft-fails.json") or 0) + 1
        self.save("soft-fails.json", count)
        if count >= 3:
            self.save("SOFT_ALERT", {"at": datetime_stamp(self.now()), "reason": message, "count": count})

    def sync(self, repo, clone=False):
        if clone:
            result = command(repo.parent, "git", "clone", "--quiet", "--single-branch",
                             "--branch", "main", "--no-tags", self.remote, str(repo))
        else:
            for option in ((), ("--push",)):
                if git(repo, "remote", "get-url", *option, "origin") != ORIGIN:
                    raise HardFail("dedicated clone origin fetch and push URLs must match the approved origin")
            result = command(repo, "git", "fetch", "--quiet", "--no-tags", "origin",
                             "refs/heads/main:refs/remotes/origin/main")
        if result.returncode:
            raise SoftFail("could not sync origin/main")
        for option in ((), ("--push",)):
            if git(repo, "remote", "get-url", *option, "origin") != self.remote:
                raise HardFail("origin fetch and push must point to the approved repository")
        return git(repo, "rev-parse", "refs/remotes/origin/main")

    def inventory(self, repo, base_sha, day):
        names = source_names(git(repo, "ls-tree", "-r", "--name-only", base_sha, "--", str(SOURCE)))
        published = {Path(path).stem[11:] for path in names}
        accepted, rejected = [], {}
        folders = sorted(self.queue.iterdir()) if self.queue.is_dir() else []
        for folder in folders:
            if folder.name == ".published":
                continue
            if folder.name in published:
                rejected[folder.name] = "slug already published"
                continue
            try:
                item = load_item(folder, day)
                with tempfile.TemporaryDirectory(prefix="ipe-journal-validate-") as tmp:
                    key = f"{day.isoformat()}-{item.slug}"
                    source = Path(tmp) / f"{key}.html"
                    source.write_bytes(item.files["source.html"].replace(STAMP.encode(), f"{day}T12:00+09:00".encode())
                                       .replace(b"YYYY-MM-DD", str(day).encode()))
                    post, errors = journal.load_post(source, repo)
                    if errors or post.get("published") != str(day) or post.get("modified") != str(day):
                        raise HardFail("source did not pass journal validation")
                    level, _ = journal.word_lint(key, str(day), journal.prose_words(source.read_text(encoding="utf-8"), "en"))
                    if level == "error":
                        raise HardFail("English body did not pass journal length validation")
                accepted.append(item)
            except (HardFail, ValueError, OSError, TypeError, AttributeError) as exc:
                # Queue details stay in the private state/status, never in a commit.
                rejected[folder.name] = str(exc) if isinstance(exc, HardFail) else type(exc).__name__
        return names, accepted, rejected

    def stock(self, accepted, rejected):
        print(f"Eligible reviewed queue: {len(accepted)}. Rejected: {len(rejected)}.")
        if len(accepted) < MIN_STOCK:
            print(f"STOCK_ALERT: {len(accepted)} eligible, minimum {MIN_STOCK}.")
            self.save("STOCK_ALERT", {"day": self.now().date().isoformat(), "eligible": len(accepted)})
        elif not self.dry:
            (self.base / "STOCK_ALERT").unlink(missing_ok=True)

    def archive(self, pending):
        folder = self.queue / pending["slug"]
        archive = self.queue / ".published"
        target = archive / pending["slug"]
        try:
            if archive.is_symlink():
                raise HardFail("archive directory is a symlink")
            location = folder if folder.exists() else target
            item = load_item(location, self.now().date())
            if item.review_hash != pending["review_hash"]:
                raise HardFail("queue entry changed after staging")
            if location == folder:
                archive.mkdir(exist_ok=True)
                if target.exists() or target.is_symlink():
                    raise HardFail("archive destination already exists")
                folder.rename(target)
            return True
        except (HardFail, ValueError, OSError):
            return False

    def reconcile(self, repo, base_sha, pending):
        if command(repo, "git", "merge-base", "--is-ancestor", pending["sha"], base_sha).returncode:
            raise SoftFail(f"push outcome unknown for {pending['sha']}; inspect origin/main before clearing pending.json")
        if "confirmed_at" not in pending:
            pending = {**pending, "confirmed_at": self.now().isoformat()}
            self.save("pending.json", pending)
        archived = self.archive(pending)
        key = pending["key"]
        pages = {}
        for lang in LANGUAGES:
            page = git(repo, "show", f"{pending['sha']}:journal/{lang}/{key}/index.html")
            pages[lang] = (published_body(page), pending["stamp"])
        missing = verify_live(key, pages, pending["sha"])
        deadline = dt.datetime.fromisoformat(pending["confirmed_at"]) + LIVE_GRACE
        if missing and self.now() < deadline:
            print(f"Origin confirmed {pending['sha']}; waiting on {len(missing)} live checks.")
            return 0
        status = "published" if not missing and archived else "published_with_warning"
        report = {**pending, "status": status, "archived": archived, "unverified_urls": missing}
        self.save("last-result.json", report)
        with checkout(repo, base_sha) as stage:
            _, accepted, rejected = self.inventory(stage, base_sha, self.now().date())
            self.stock(accepted, rejected)
        if status == "published_with_warning":
            self.save("SOFT_ALERT", report)
        else:
            (self.base / "SOFT_ALERT").unlink(missing_ok=True)
        (self.base / "soft-fails.json").unlink(missing_ok=True)
        (self.base / "pending.json").unlink()
        print(f"{status}: {key} {pending['sha']} · live checks pending {len(missing)} · archived {archived}")
        return 0 if status == "published" else 1

    def verify_minute(self, day, slot):
        now = self.now()
        current = now.hour * 60 + now.minute
        if now.date() != day or not slot <= current < slot + TICK:
            raise SoftFail("reserved slot elapsed while checking the publication")
        blocked, reserved = self.peer_reservations(day)
        if not available(slot, blocked) or (reserved is not None and slot != reserved):
            raise SoftFail("reserved slot conflicts with a revised site schedule")
        if not self.dry and (self.base / "PAUSE").exists():
            raise SoftFail("PAUSE appeared while checking the publication")
        return now

    def build(self, stage, item, now, slot):
        baseline = git(stage, "write-tree")
        before = sitemap_entries((stage / "sitemap.xml").read_text(encoding="utf-8"))
        delay = self.verify_minute(now.date(), slot)
        sw = stage / "sw.js"
        updated, replaced = CACHE.subn(lambda m: f"const CACHE = 'ipe-v{int(m[1]) + 1}';",
                                     sw.read_text(encoding="utf-8"))
        if replaced != 1:
            raise HardFail("expected one service worker cache version")
        sw.write_text(updated, encoding="utf-8")
        for _ in range(3):
            key = stage_item(stage, item, delay)
            for script in ("journal_sync.py", "home_sync.py", "pages_sync.py", "check.sh"):
                path = f"scripts/{script}"
                args = ("bash" if script.endswith(".sh") else sys.executable, path)
                if command(stage, *args).returncode:
                    raise HardFail(f"{path} failed in the isolated checkout")
            after = sitemap_entries((stage / "sitemap.xml").read_text(encoding="utf-8"))
            verify_sitemap(before, after, key)
            chooser = (stage / "journal" / key / "index.html").read_text(encoding="utf-8")
            title = re.search(r"<title>([^<]+)</title>", chooser)
            if not title or len(journal.html.unescape(title[1])) > 80:
                raise HardFail("journal chooser title exceeds the 80-character gate")
            git(stage, "add", "-A")
            verify_staged(git(stage, "diff", "--cached", "--name-status", "-z", "--no-renames", baseline), key)
            if git(stage, "diff", "--name-only") or git(stage, "ls-files", "--others", "--exclude-standard"):
                raise HardFail("unstaged changes in the isolated checkout")
            current = self.verify_minute(now.date(), slot)
            if datetime_stamp(current) == datetime_stamp(delay):
                return key, datetime_stamp(current)
            delay = current
        raise SoftFail("publish minute did not settle within three validation passes")

    def push(self, stage, repo, base_sha, key, stamp, item, slot):
        git(stage, "-c", "user.name=ipe() journal publisher", "-c", "user.email=noreply@ipe.rest",
            "commit", "--quiet", "-m", f"journal: publish {key}",
            "--trailer", "Room: 2026-11-01-fcc2 w01.ipe.rest",
            "--trailer", "Room-Task: 발행 승인된 저널 하루 한 편")
        sha = git(stage, "rev-parse", "HEAD")
        git(stage, "remote", "set-url", "origin", ORIGIN)
        if git(stage, "remote", "get-url", "--push", "origin") != ORIGIN:
            raise HardFail("staging origin push URL does not match approved origin")
        remote = command(stage, "git", "ls-remote", "--exit-code", "origin", "refs/heads/main")
        if remote.returncode or remote.stdout.strip() != f"{base_sha}\trefs/heads/main":
            raise SoftFail("origin/main moved or could not be confirmed before push")
        check_peer_delay(self.base.parent, self.now())
        now = self.verify_minute(self.now().date(), slot)
        if datetime_stamp(now) != stamp:
            raise SoftFail("publish minute changed before push")
        pending = {"sha": sha, "base": base_sha, "key": key, "slug": item.slug,
                   "stamp": stamp, "review_hash": item.review_hash}
        self.save("pending.json", pending)
        result = command(stage, "git", "-c", "credential.helper=!gh auth git-credential",
                         "push", "--porcelain", "origin", "HEAD:refs/heads/main",
                         timeout=(slot + TICK - now.hour * 60 - now.minute) * 60 - now.second,
                         lock=self.lock_fd)
        if result.returncode:
            # A reported server rejection prevents the update. Transport errors are ambiguous.
            if re.search(r"(?m)^!\t[^\n]+\t\[rejected\] \((?:fetch first|non-fast-forward)\)$", result.stdout):
                (self.base / "pending.json").unlink()
                raise SoftFail("origin/main rejected a non-fast-forward push")
            raise SoftFail(f"push outcome unknown for {sha}; retaining pending.json")
        remote_sha = self.sync(repo)
        return self.reconcile(repo, remote_sha, pending)

    def peer_reservations(self, day):
        observed_at = self.now()

        def installed(peer, target_day):
            return peer_targets(self.base.parent, peer, target_day, observed_at)

        return read_schedule(self.schedule, day, self.draft_slot, installed)

    def choose_slot(self, day):
        blocked, reserved = self.peer_reservations(day)
        stored = self.read("daily-slot.json")
        if stored and stored["day"] == day.isoformat():
            slot = minute(stored["slot"])
        else:
            slot = pick_slot(day, blocked) if reserved is None else reserved
            if available(slot, blocked):
                self.save("daily-slot.json", {"day": day.isoformat(), "slot": clock(slot)})
        return slot, available(slot, blocked) and (reserved is None or slot == reserved)

    def prepare(self, stage, repo, base_sha, now, slot, names, accepted, rejected):
        def source_text(path):
            return (stage / path).read_text(encoding="utf-8")

        conflict = publication_conflict(names, source_text, now.date())
        if conflict:
            print(conflict)
            return 3 if self.dry else 0
        invalid = {key: reason for key, reason in rejected.items() if reason != "slug already published"}
        if invalid:
            slug = next(iter(invalid))
            raise HardFail(f"invalid private queue entry {slug}: {invalid[slug]}")
        if not accepted:
            return 3
        item = accepted[0]
        key, stamp = self.build(stage, item, now, slot)
        conflict = publication_conflict(names, source_text, now.date(), item.slug, stamp)
        if conflict:
            raise HardFail(conflict)
        if self.dry:
            print(f"DRY RUN: {key}, 12 editions, tree {git(stage, 'write-tree')}; check.sh passed.")
            return 0
        return self.push(stage, repo, base_sha, key, stamp, item, slot)

    def tick(self, repo, base_sha=None):
        now = self.now()
        pending = self.read("pending.json")
        if pending and not self.dry:
            return self.reconcile(repo, self.sync(repo), pending)
        current = now.hour * 60 + now.minute
        if not START <= current < END:
            if not self.dry and current < START:
                stored = self.read("daily-slot.json")
                if not stored or stored["day"] != now.date().isoformat():
                    slot, allowed = self.choose_slot(now.date())
                    if allowed:
                        print(f"Reserved {clock(slot)} KST for {now.date()}.")
            else:
                print("Outside the KST publication window.")
            return 3 if self.dry else 0
        slot, allowed = self.choose_slot(now.date())
        if not allowed:
            raise SoftFail(f"reserved slot {clock(slot)} conflicts with the current site schedule")
        if not slot <= current < slot + TICK:
            print(f"KST slot {clock(slot)}; current time {clock(current)}.")
            return 3 if self.dry else 0
        sha = base_sha or self.sync(repo)
        with checkout(repo, sha) as stage:
            names, accepted, rejected = self.inventory(stage, sha, now.date())
            self.stock(accepted, rejected)
            return self.prepare(stage, repo, sha, now, slot, names, accepted, rejected)

    def status(self, repo, sha):
        day = self.now().date()
        _, accepted, rejected = self.inventory(repo, sha, day)
        self.stock(accepted, rejected)
        for slug, reason in rejected.items():
            print(f"Rejected {slug}: {reason}")
        try:
            slot, allowed = self.choose_slot(day)
            print(f"{day} slot {clock(slot)} KST ({'available' if allowed else 'conflicts'}).")
        except SoftFail as exc:
            print(f"Slot unconfirmed: {exc}.")
        print(f"Inventory matched origin/main {sha}.")
        for name in ("PAUSE", "FAILED", "SOFT_ALERT", "STOCK_ALERT", "pending.json", "last-result.json"):
            path = self.base / name
            if path.is_file():
                print(f"{name}: {path.read_text(encoding='utf-8').strip()}")
        return 0

    def run(self, status):
        if self.base == self.queue or self.base in self.queue.parents or self.queue in self.base.parents:
            raise HardFail("private queue and state directories must be disjoint")
        if self.queue.is_dir() and command(self.queue, "git", "rev-parse", "--is-inside-work-tree").returncode == 0:
            raise HardFail("private queue must be outside any Git checkout")
        if self.dry:
            with tempfile.TemporaryDirectory(prefix="ipe-journal-origin-") as tmp:
                repo = Path(tmp) / "repo"
                sha = self.sync(repo, clone=True)
                return self.status(repo, sha) if status else self.tick(repo, sha)
        self.base.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (self.base / "publish.lock").open("a") as guard:
            self.lock_fd = guard.fileno()
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("Publication tick already in progress.")
                return 0
            if any((self.base / flag).exists() for flag in ("PAUSE", "FAILED")):
                print("Publishing paused. See PAUSE or FAILED in the state directory.")
                return 0
            live_repo = self.base / "repo"
            try:
                if not (live_repo / ".git").is_dir():
                    raise HardFail("dedicated origin/main clone is missing")
                return self.tick(live_repo)
            except SoftFail as exc:
                self.soft(str(exc))
                return 1
            except (HardFail, ValueError, OSError, ET.ParseError) as exc:
                reason = str(exc) if isinstance(exc, HardFail) else type(exc).__name__
                self.save("FAILED", {"at": datetime_stamp(self.now()), "reason": reason})
                print(f"FAILED: {reason}")
                return 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="check the candidate in a fresh clone without pushing or changing state")
    mode.add_argument("--status", action="store_true", help="read-only state, slot and current eligible stock")
    parser.add_argument("--base", type=Path, default=BASE)
    parser.add_argument("--queue", type=Path, default=QUEUE)
    parser.add_argument("--schedule", type=Path, help="defaults to BASE/slots.json")
    parser.add_argument("--now", type=dt.datetime.fromisoformat, help="test clock (dry-run or status only, with timezone)")
    parser.add_argument("--local-origin", type=Path, help="local Git fixture (dry-run or status only)")
    args = parser.parse_args(argv)
    if args.status:
        args.dry_run = True
    if (args.now or args.local_origin) and not args.dry_run:
        parser.error("--now and --local-origin are read-only test options")
    if args.now:
        if args.now.utcoffset() is None:
            parser.error("--now requires an explicit timezone offset")
        args.now = args.now.astimezone(KST)
    try:
        return Publisher(args).run(args.status)
    except (SoftFail, HardFail, ValueError, OSError, ET.ParseError) as exc:
        print(f"Publisher check failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
