#!/usr/bin/env python3
"""Insert the AdSense publisher meta tag into every HTML file of a built site.

Reads scripts/adsense.json ({"client": "ca-pub-<16 digits>"}). With an empty client nothing is
written, so the built site stays byte-for-byte identical. Any misconfiguration — a missing file,
broken JSON, a missing key, or a client that is not `ca-pub-` + 16 digits — is a hard error: the
build must stop rather than ship a site with a wrong or half-applied publisher id.

The tag is added once, just before </head>, and only when it is not already present. No ad script
(adsbygoogle.js) is ever inserted; only the ownership meta tag the AdSense review asks for.

Usage: python3 scripts/adsense_meta.py <site-dir> [--config scripts/adsense.json]
"""
import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# [0-9] (not \d): \d can match non-ASCII digits, which would ship a wrong publisher id
CLIENT_RE = re.compile(r"ca-pub-[0-9]{16}")  # matched with fullmatch: exact, no trailing newline or extra text
META = '<meta name="google-adsense-account" content="%s">'
HEAD_END = "</head>"
# any existing ownership meta (whatever its content), to catch a stale/different id already in the page
EXISTING_RE = re.compile(r'<meta\s+name="google-adsense-account"\s+content="([^"]*)"')


def load_client(path):
    """Return the validated client string ('' when unset). Raise ValueError on any misconfiguration."""
    p = Path(path)
    if not p.is_file():
        raise ValueError("adsense config not found: %s" % p)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ValueError("adsense config is not valid JSON (%s): %s" % (p, e))
    if not isinstance(data, dict) or "client" not in data:
        raise ValueError('adsense config must be an object with a "client" key: %s' % p)
    client = data["client"]
    if not isinstance(client, str):
        raise ValueError('adsense config "client" must be a string: %s' % p)
    if client == "":
        return ""
    if not CLIENT_RE.fullmatch(client):
        raise ValueError('adsense client must look like ca-pub-<16 digits>, got: %r' % client)
    return client


def inject(html, client):
    """Return html with exactly one publisher meta before </head>.

    No-op when client is empty. If a tag with the same id is already present, returns unchanged.
    If a tag with a *different* id is present, raises — silently mixing two publisher ids would be
    hard to notice and wrong to ship.
    """
    if client == "":
        return html
    tag = META % client
    if tag in html:
        return html
    existing = EXISTING_RE.search(html)
    if existing:
        raise ValueError("page already has a google-adsense-account meta with a different id: %r" % existing.group(1))
    i = html.rfind(HEAD_END)
    if i < 0:
        raise ValueError("no </head> to insert the AdSense meta tag before")
    return html[:i] + tag + "\n" + html[i:]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("site", help="built site directory (e.g. _site)")
    ap.add_argument("--config", default=str(ROOT / "scripts" / "adsense.json"))
    a = ap.parse_args(argv)
    try:
        client = load_client(a.config)
    except ValueError as e:
        print("adsense_meta: %s" % e, file=sys.stderr)
        return 1
    if client == "":
        print("adsense_meta: client empty — nothing to insert")
        return 0
    site = Path(a.site)
    if not site.is_dir():
        print("adsense_meta: site dir not found: %s" % site, file=sys.stderr)
        return 1
    count = 0
    try:
        for page in sorted(site.rglob("*.html")):
            text = page.read_text(encoding="utf-8")
            new = inject(text, client)
            if new != text:
                page.write_text(new, encoding="utf-8")
                count += 1
    except ValueError as e:
        print("adsense_meta: %s" % e, file=sys.stderr)
        return 1
    print("adsense_meta: inserted into %d page(s)" % count)
    return 0


if __name__ == "__main__":
    sys.exit(main())
