#!/usr/bin/env python3
"""Build the Port Royale site into public/.

    python3 build.py            build from games.json and the cached release data
    python3 build.py --refresh  also fetch the latest releases from GitHub first

Pictures: drop files into images/<slug>/. They are shown in name order, the
first one is the page's hero picture, unless the game sets "hero" to a file name. Files with "logo", "banner", "splash" or "product"
in the name are shown whole instead of cropped.
"""
import hashlib
import html
import json
import os
import re
import shutil
import sys
import urllib.request
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "public"
IMAGES = ROOT / "images"
# Cache-buster so browsers fetch style.css again whenever it changes.
CSS_VERSION = hashlib.sha1((ROOT / "style.css").read_bytes()).hexdigest()[:8]
CACHE = ROOT / "releases.json"
# Package name / version of every released APK (read remotely by tools/apkinfo.py), keyed by
# download URL. Feeds catalog.json, which the Port Royale headset app uses for updates.
APKINFO = ROOT / "apkinfo.json"
# Browser installer bundle (built from installer/src by `npm run build` in installer/).
INSTALLER_JS = ROOT / "installer.js"
INSTALLER_VERSION = hashlib.sha1(INSTALLER_JS.read_bytes()).hexdigest()[:8] if INSTALLER_JS.exists() else "0"
# Newest Port Royale headset app release ({"url", "name", "size", "tag", "release_url"}), set in main().
APP = None
IMG_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}

DEFAULT_INSTALL = [
    "Enable developer mode on your Quest.",
    "Download the APK below.",
    "Sideload it with [SideQuest](https://sidequestvr.com/setup-howto) or `adb install -r <file>.apk`.",
    "Launch it from *Library → Unknown Sources*.",
]


# ---------------------------------------------------------------- helpers

def inline(text):
    """Escape text and apply the small Markdown subset used in games.json."""
    codes = []

    def keep_code(m):
        codes.append(f"<code>{html.escape(m.group(1))}</code>")
        return f"\x00{len(codes) - 1}\x00"

    text = re.sub(r"`([^`]+)`", keep_code, text)
    text = html.escape(text, quote=False)
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)",
                  lambda m: f'<a href="{html.escape(m.group(2))}" target="_blank" rel="noopener">{m.group(1)}</a>',
                  text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", text)
    return re.sub(r"\x00(\d+)\x00", lambda m: codes[int(m.group(1))], text)


def esc(text):
    return html.escape(str(text))


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024


def human_date(iso):
    try:
        return datetime.strptime(iso[:10], "%Y-%m-%d").strftime("%d %b %Y")
    except (TypeError, ValueError):
        return ""


def images_for(slug):
    folder = IMAGES / slug
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.suffix.lower() in IMG_EXT)


def hero_image(game, imgs):
    """Page header picture: the "hero" name from games.json, else the first picture."""
    name = game.get("hero")
    if name:
        for img in imgs:
            if img.name == name:
                return img
    return imgs[0] if imgs else None


def webp_size(path):
    """(width, height) of a WebP file, or None."""
    d = path.read_bytes()[:30]
    if d[:4] != b"RIFF" or d[8:12] != b"WEBP":
        return None
    if d[12:16] == b"VP8 ":
        return int.from_bytes(d[26:28], "little") & 0x3FFF, int.from_bytes(d[28:30], "little") & 0x3FFF
    if d[12:16] == b"VP8X":
        return int.from_bytes(d[24:27], "little") + 1, int.from_bytes(d[27:30], "little") + 1
    return None


def is_whole(path):
    return any(k in path.name.lower() for k in ("logo", "banner", "splash", "product"))


# ---------------------------------------------------------------- releases

def _gh_json(url):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "portroyale-site-builder"}
    # Unauthenticated requests are limited to 60 per hour, which one refresh of
    # all the repos can exhaust. GITHUB_TOKEN / GH_TOKEN (e.g. `gh auth token`,
    # or the token the GitHub Actions workflow already has) raises that a lot.
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def _assets_of(user, repo, rel):
    """Assets of a release. The releases list sometimes comes back without them
    right after an upload, so ask for the single release in that case."""
    assets = rel.get("assets") or []
    if not assets and rel.get("id"):
        try:
            assets = _gh_json(f"https://api.github.com/repos/{user}/{repo}/releases/{rel['id']}").get("assets") or []
        except Exception as e:
            print(f"  ! {repo} {rel.get('tag_name')}: {e}")
    return [{"name": a["name"], "size": a["size"], "url": a["browser_download_url"]}
            for a in assets if not a["name"].endswith(".sha256")]


def fetch_releases(user, games):
    data = {}
    for g in games:
        if g.get("coming_soon"):  # private repo: never fetch (a token could read its releases)
            continue
        url = f"https://api.github.com/repos/{user}/{g['repo']}/releases?per_page=5"
        try:
            rels = _gh_json(url)
        except Exception as e:  # keep whatever the cache had
            print(f"  ! {g['repo']}: {e}")
            continue
        data[g["repo"]] = [{
            "tag": x["tag_name"],
            "name": x.get("name") or x["tag_name"],
            "date": x.get("published_at") or x.get("created_at"),
            "prerelease": x.get("prerelease", False),
            "url": x["html_url"],
            "assets": _assets_of(user, g["repo"], x),
        } for x in rels if not x.get("draft")]
        print(f"  {g['repo']}: {len(data[g['repo']])} release(s)")
    return data


# ---------------------------------------------------------------- layout

def seo_head(site, title, desc, path, image, ld):
    url = f"{site['url']}/{path}"
    img = f"{site['url']}/{image}" if image else f"{site['url']}/images/site/share.jpg"
    tags = [
        f'<link rel="canonical" href="{esc(url)}">',
        '<meta property="og:type" content="website">',
        f'<meta property="og:site_name" content="{esc(site["title"])}">',
        f'<meta property="og:title" content="{esc(title)}">',
        f'<meta property="og:description" content="{esc(desc)}">',
        f'<meta property="og:url" content="{esc(url)}">',
        f'<meta property="og:image" content="{esc(img)}">',
        *(['<meta property="og:image:width" content="1200">', '<meta property="og:image:height" content="630">'] if not image else []),
        '<meta name="twitter:card" content="summary_large_image">',
    ]
    if ld:
        tags.append('<script type="application/ld+json">' + json.dumps(ld, ensure_ascii=False).replace("</", "<\\/") + "</script>")
    return "\n".join(tags)



def page(site, title, body, desc="", path="", image=None, ld=None):
    desc = desc or site["tagline"]
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<meta name="description" content="{esc(desc)}">
{seo_head(site, title, desc, path, image, ld)}
<link rel="icon" href="images/site/logo.png">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Alfa+Slab+One&family=Open+Sans:wght@400;600;700&display=swap">
<link rel="stylesheet" href="style.css?v={CSS_VERSION}">
</head>
<body>
<a class="skip" href="#main">Skip to main content</a>
<header class="topbar">
  <div class="wrap topbar-inner">
    <a class="brand" href="index.html"><img src="images/site/logo.png" alt="" width="44" height="44"><span>{esc(site['title'])}</span></a>
    <nav class="nav" aria-label="Main">
      <a href="index.html#full">Complete games</a>
      <a href="index.html#native">Ports</a>
      <a href="index.html#emulator">Emulators</a>
      <a href="index.html#winlator">WinlatorXR</a>
      <a href="https://github.com/{esc(site['github_user'])}" target="_blank" rel="noopener">GitHub</a>
      {discord_link(site, '<a href="{url}" target="_blank" rel="noopener">Discord</a>')}
      {f'<a href="{esc(site["youtube_url"])}" target="_blank" rel="noopener">YouTube</a>' if site.get("youtube_url") else ''}
      {f'<a class="btn btn-kofi btn-sm nav-kofi" href="{esc(site["kofi_url"])}" target="_blank" rel="noopener" title="Support the ports on Ko-fi">{KOFI} Ko-fi</a>' if site.get("kofi_url") else ''}
      {f'<a class="btn btn-primary btn-sm nav-app" href="{esc(APP["url"])}" title="Port Royale app {esc(APP["tag"])}: install and update the ports right on your headset">{DL} Get the app</a>' if APP else ''}
    </nav>
  </div>
</header>
<main id="main">
{body}
</main>
<footer class="footer">
  <div class="wrap footer-inner">
    <div>
      <img src="images/site/logo.png" alt="" width="64" height="64">
      <p class="footer-title">{esc(site['title'])}</p>
      <p>{esc(site['tagline'])}</p>
    </div>
    <div>
      <p class="footer-head">Best regards to</p>
      <p>{inline(site['thanks'])}</p>
    </div>
    <div>
      <p class="footer-head">Source</p>
      <p>Every port is free and open source on <a href="https://github.com/{esc(site['github_user'])}" target="_blank" rel="noopener">GitHub</a>.</p>
      {discord_link(site, '<p>Questions, bug reports and new releases: join us on <a href="{url}" target="_blank" rel="noopener">Discord</a>.</p>')}
    </div>
  </div>
  <p class="wrap fineprint">All game names and trademarks belong to their owners. Ports of commercial games contain no game data: you need your own copy.</p>
</footer>
</body>
</html>
"""


HEART = '<svg class="ico" viewBox="0 0 16 16" aria-hidden="true"><path d="M8 14.3 1.9 8.4A3.8 3.8 0 0 1 8 3.6a3.8 3.8 0 0 1 6.1 4.8Z"/></svg>'
GH = '<svg class="ico" viewBox="0 0 16 16" aria-hidden="true"><path d="M8 0a8 8 0 0 0-2.5 15.6c.4 0 .5-.2.5-.4v-1.5c-2.2.5-2.7-1-2.7-1-.4-.9-.9-1.2-.9-1.2-.7-.5.1-.5.1-.5.8.1 1.2.8 1.2.8.7 1.3 1.9.9 2.3.7.1-.5.3-.9.5-1.1-1.8-.2-3.6-.9-3.6-4 0-.9.3-1.6.8-2.1-.1-.2-.4-1 .1-2.1 0 0 .7-.2 2.2.8a7.6 7.6 0 0 1 4 0c1.5-1 2.2-.8 2.2-.8.4 1.1.2 1.9.1 2.1.5.6.8 1.3.8 2.1 0 3.1-1.9 3.7-3.6 3.9.3.3.5.8.5 1.5v2.2c0 .2.1.5.6.4A8 8 0 0 0 8 0Z"/></svg>'
KOFI = '<svg class="ico" viewBox="0 0 16 16" aria-hidden="true"><path d="M2 3h9.2a3.3 3.3 0 0 1 0 6.6h-.6A4 4 0 0 1 6.7 13H5.3A3.3 3.3 0 0 1 2 9.7Zm9.2 4.9a1.6 1.6 0 0 0 0-3.2h-.5v3.2ZM1.5 14h10v1.5h-10Z"/></svg>'
DISCORD = '<svg class="ico" viewBox="0 0 16 16" aria-hidden="true"><path d="M13.5 3.1A13 13 0 0 0 10.3 2l-.4.8a12 12 0 0 0-3.8 0L5.7 2a13 13 0 0 0-3.2 1.1C.5 6.2 0 9.2.2 12.1a13 13 0 0 0 4 2l.8-1.3a8.4 8.4 0 0 1-1.3-.6l.3-.3a9.3 9.3 0 0 0 8 0l.3.3-1.3.6.8 1.3a13 13 0 0 0 4-2c.3-3.4-.6-6.4-2.3-9ZM5.4 10.3c-.8 0-1.4-.7-1.4-1.6s.6-1.6 1.4-1.6 1.4.7 1.4 1.6-.6 1.6-1.4 1.6Zm5.2 0c-.8 0-1.4-.7-1.4-1.6s.6-1.6 1.4-1.6 1.4.7 1.4 1.6-.6 1.6-1.4 1.6Z"/></svg>'
USB = '<svg class="ico" viewBox="0 0 16 16" aria-hidden="true"><path d="M8 0l2.5 3H9v6.4l2.5-1.6V6H11V3.5h2.5V6H13v2.7L9 11.3v1.8a1.5 1.5 0 1 1-2 0v-2.6L3 8V5.9a1.25 1.25 0 1 1 1.5 0V7.2L7 8.8V3H5.5Z"/></svg>'
DL = '<svg class="ico" viewBox="0 0 16 16" aria-hidden="true"><path d="M7 1h2v7.2l2.6-2.6L13 7l-5 5-5-5 1.4-1.4L7 8.2ZM2 13h12v2H2Z"/></svg>'


def discord_link(site, html):
    """html with {url} filled in, or nothing while games.json has no discord_url."""
    url = site.get("discord_url")
    return html.format(url=esc(url)) if url else ""


def picture(game, img, cls="", eager=False):
    if img is None:
        return f'<div class="titlecard {cls}"><span>{esc(game["name"])}</span></div>'
    whole = " whole" if is_whole(img) else ""
    rel = img.relative_to(ROOT).as_posix()
    load = "" if eager else ' loading="lazy"'
    return f'<img class="{cls}{whole}" src="{esc(rel)}" alt="{esc(game["name"])}"{load}>'


def latest(releases, n=1):
    """The newest release. A game with "combine_latest": N ships one app per release (GT4 VR: Spec II
    and Online as separate releases of one repo): the newest N then count as one release, with all
    their assets, the shared part of their tags and the repo's releases page as the link."""
    if not releases:
        return None
    if n <= 1:
        return releases[0]
    group = releases[:n]
    r = dict(group[0])
    seen = set()
    r["assets"] = [a for x in group for a in x["assets"] if not (a["name"] in seen or seen.add(a["name"]))]
    r["name"] = " + ".join(x["name"] for x in group)
    r["tag"] = os.path.commonprefix([x["tag"] for x in group]).rstrip("-_ ") or group[0]["tag"]
    r["url"] = group[0]["url"].rsplit("/tag/", 1)[0]
    return r


# ---------------------------------------------------------------- index

def build_index(site, cats, games, rels):
    parts = [f"""
<section class="hero">
  <div class="wrap hero-inner">
    <img class="hero-logo" src="images/site/logo.png" alt="PortRoyale logo" width="220" height="220">
    <div>
      <p class="eyebrow">Welcome to {esc(site['title'])}</p>
      <h1>{esc(site['tagline'])}</h1>
      <p class="lead">{esc(site['intro'])}</p>
      <div class="actions">
        <a class="btn btn-primary" href="#full">Browse the ports</a>
        {discord_link(site, '<a class="btn btn-discord" href="{url}" target="_blank" rel="noopener">' + DISCORD + ' Join the Discord</a>')}
      </div>
      <ul class="stats">
        <li><strong>{len(games)}</strong> Own VR Ports</li>
        <li><strong>100%</strong> free</li>
        <li><strong>0</strong> PCs needed</li>
      </ul>
    </div>
  </div>
</section>"""]
    parts.append(new_releases_section(games, rels))
    if APP:
        parts.append(app_section())
    for c in cats:
        members = [g for g in games if g["category"] == c["id"]]
        if not members:
            continue
        cards = []
        for g in members:
            imgs = images_for(g["slug"])
            rel = latest(rels.get(g["repo"], []), g.get("combine_latest", 1))
            badge = f'<span class="badge">{esc(rel["tag"])}</span>' if rel else ""
            cards.append(f"""
      <a class="card" href="{esc(g['slug'])}.html">
        <div class="card-media">{picture(g, imgs[0] if imgs else None, "card-img")}{badge}</div>
        <div class="card-body">
          <h3>{esc(g['name'])}</h3>
          <p>{inline(g['tagline'])}</p>
          <span class="more">Details, manual &amp; download →</span>
        </div>
      </a>""")
        parts.append(f"""
<section class="section" id="{esc(c['id'])}">
  <div class="wrap">
    <h2 class="section-title">{esc(c['name'])}</h2>
    <p class="section-blurb">{esc(c['blurb'])}</p>
    <div class="grid">{''.join(cards)}
    </div>
  </div>
</section>""")
    parts.append(f"""
<section class="section sponsor-band">
  <div class="wrap sponsor-inner">
    <div>
      <h2>Keep the ports coming</h2>
      <p>Every port here is free and open source. A coffee on Ko-fi pays for the hours that go into the next one.</p>
    </div>
    <div class="actions">
      <a class="btn btn-kofi btn-lg" href="{esc(site['kofi_url'])}" target="_blank" rel="noopener">{KOFI} Buy me a coffee</a>
    </div>
  </div>
</section>""")
    ld = {"@context": "https://schema.org", "@type": "WebSite", "name": site["title"],
          "url": site["url"] + "/", "description": site["intro"]}
    return page(site, f"{site['title']} | {site['tagline']}", "".join(parts), site["intro"], "", None, ld)


NEW_RELEASES = 4  # cards in the index "New releases" band


def new_releases_section(games, rels):
    """Index band with the newest releases across all ports (one card per port, newest first).
    Fed by releases.json, so it updates itself with every build.py --refresh (daily deploy)."""
    recent = []
    for g in games:
        if g.get("coming_soon"):
            continue
        rel = latest(rels.get(g["repo"], []), g.get("combine_latest", 1))
        if rel and rel.get("date"):
            recent.append((rel["date"], g, rel))
    recent.sort(key=lambda x: x[0], reverse=True)
    if not recent:
        return ""
    cards = []
    for date, g, rel in recent[:NEW_RELEASES]:
        imgs = images_for(g["slug"])
        cards.append(f"""
      <a class="card" href="{esc(g['slug'])}.html">
        <div class="card-media">{picture(g, imgs[0] if imgs else None, "card-img")}<span class="badge badge-date">{esc(human_date(date))}</span><span class="badge">{esc(rel["tag"])}</span></div>
        <div class="card-body">
          <h3>{esc(g['name'])}</h3>
          <p>{inline(g['tagline'])}</p>
          <span class="more">What's new &amp; download →</span>
        </div>
      </a>""")
    return f"""
<section class="section new-releases" id="new">
  <div class="wrap">
    <h2 class="section-title">Updates &amp; Releases</h2>
    <p class="section-blurb">The latest port updates, newest first.</p>
    <div class="grid">{''.join(cards)}
    </div>
  </div>
</section>"""


def app_section():
    """Index band for the Port Royale headset app (installer + updater)."""
    a = APP
    return f"""
<section class="section section-alt app-band" id="app">
  <div class="wrap app-inner">
    <div>
      <p class="eyebrow">New: the Port Royale app</p>
      <h2 class="section-title">Install and update every port right on your headset</h2>
      <p class="lead">One app for all ports: browse them with pictures, install with one press, and get a notification when a new version is out. No PC, no SideQuest after the first install.</p>
      <ul class="app-features">
        <li><strong>One-press install</strong>: picks the right APK for Meta Quest or PICO.</li>
        <li><strong>Update notifications</strong>: checks for new releases every few hours; <em>Update all</em> does everything at once.</li>
        <li><strong>Game files</strong>: shows what's missing, downloads free game data and moves your copied game folders into place.</li>
        <li><strong>WinlatorXR mods</strong>: installs or updates WinlatorXR and unpacks the VR mod with its profile.</li>
      </ul>
      <div class="actions">
        <a class="btn btn-primary btn-lg" href="{esc(a['url'])}">{DL} Download the app ({esc(a['tag'])}, {human_size(a['size'])})</a>
        <a class="btn btn-ghost" href="{esc(a['release_url'])}" target="_blank" rel="noopener">{GH} Release notes &amp; source</a>
      </div>
      <ol class="app-steps">
        <li>On the headset: open this page in the Meta Quest Browser and press <strong>Download the app</strong>, then open it from <strong>Files → Downloads</strong> and install. Or sideload it from a PC with <a href="https://sidequestvr.com/setup-howto" target="_blank" rel="noopener">SideQuest</a> or <code>adb install -r {esc(a['name'])}</code>.</li>
        <li>Start <strong>Port Royale</strong> from <strong>Library → Unknown Sources</strong>.</li>
        <li>On the first install, allow Port Royale to install apps when asked. For game data and WinlatorXR mods, allow <strong>All files access</strong>.</li>
      </ol>
      <p class="note">Tested on Meta Quest 3. PICO 4 / Neo 3 are supported but untested.</p>
    </div>
    <a class="app-shot" href="{esc(a['release_url'])}" target="_blank" rel="noopener"><img src="images/site/app-library.jpg" alt="The Port Royale app on a Meta Quest 3: the port library" width="1600" height="1000" loading="lazy"></a>
  </div>
</section>"""


# ---------------------------------------------------------------- game page

def build_game(site, cats, game, rels, prev_g, next_g):
    user = site["github_user"]
    repo_url = f"https://github.com/{user}/{game['repo']}"
    # "coming_soon": text shown instead of downloads; the repo is private, so no GitHub links and no releases
    soon = game.get("coming_soon")
    releases = [] if soon else rels.get(game["repo"], [])
    n_latest = game.get("combine_latest", 1)
    rel = latest(releases, n_latest)
    imgs = images_for(game["slug"])
    cat = next(c for c in cats if c["id"] == game["category"])

    primary = None
    multi_assets = False
    if rel and rel["assets"]:
        non_pico = [a for a in rel["assets"] if "pico" not in a["name"].lower()]
        # A release with separate Quest and PICO APKs lists them
        # alphabetically, PICO first; the main button is for Quest.
        primary = non_pico[0] if non_pico else rel["assets"][0]
        # more than one downloadable package (e.g. a dawn zip + a .cmd installer):
        # send people to the release page to choose rather than guessing one asset.
        multi_assets = len(non_pico) > 1
    if rel and multi_assets:
        dl_btn = f'<a class="btn btn-primary" href="{esc(rel["url"])}" target="_blank" rel="noopener">{DL} Downloads ({esc(rel["tag"])})</a>'
    elif primary:
        dl_btn = f'<a class="btn btn-primary" href="{esc(primary["url"])}">{DL} Download {esc(rel["tag"])}</a>'
    elif soon:
        dl_btn = f'<a class="btn btn-primary" href="#download">{DL} Coming soon</a>'
    else:
        dl_btn = f'<a class="btn btn-primary" href="{repo_url}/releases" target="_blank" rel="noopener">{DL} Releases</a>' 

    facts = []
    if rel:
        facts.append(("Latest release", f'<a href="{esc(rel["url"])}" target="_blank" rel="noopener">{esc(rel["name"])}</a>'))
        if human_date(rel["date"]):
            facts.append(("Released", human_date(rel["date"])))
        if primary and not multi_assets:
            facts.append(("Download size", human_size(primary["size"])))
    facts.append(("Type", esc(cat["name"])))
    if soon:
        facts.append(("Status", "Coming soon"))
    else:
        facts.append(("Source", f'<a href="{repo_url}" target="_blank" rel="noopener">{esc(game["repo"])}</a>'))
    gh_btn = "" if soon else f'<a class="btn btn-ghost" href="{repo_url}" target="_blank" rel="noopener">{GH} GitHub</a>'
    all_releases = "" if soon else f'<p class="note">All releases: <a href="{repo_url}/releases" target="_blank" rel="noopener">{repo_url.replace("https://", "")}/releases</a></p>'
    facts_html = "".join(f"<div><dt>{k}</dt><dd>{v}</dd></div>" for k, v in facts)

    about = "".join(f"<p>{inline(p)}</p>" for p in game.get("about", []))
    features = "".join(f"<li>{inline(f)}</li>" for f in game.get("features", []))
    needs = "".join(f"<li>{inline(n)}</li>" for n in game.get("needs", []))

    steps = game.get("install", "default")
    if steps == "default":
        steps = DEFAULT_INSTALL
    install = "".join(f"<li>{inline(s)}</li>" for s in steps)
    if game.get("install_extra"):
        install_extra = f'<p class="note">{inline(game["install_extra"])}</p>'
    else:
        install_extra = ""

    controls = ""
    if game.get("controls"):
        c = game["controls"]
        head = "".join(f"<th scope=\"col\">{esc(h)}</th>" for h in c["columns"])
        rows = "".join(
            "<tr>" + "".join((f'<th scope="row">{inline(cell)}</th>' if i == 0 else f"<td>{inline(cell)}</td>")
                             for i, cell in enumerate(r)) + "</tr>"
            for r in c["rows"])
        note = f'<p class="note">{inline(game["controls_note"])}</p>' if game.get("controls_note") else ""
        controls = f"""
      <h3 id="controls">Controller mapping</h3>
      <div class="table-scroll"><table class="controls"><thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table></div>{note}"""
    else:
        controls = f"""
      <h3 id="controls">Controller mapping</h3>
      <p class="note">The controller mapping is documented in the <a href="{repo_url}#readme" target="_blank" rel="noopener">repository README</a>.</p>"""

    diagram = ""
    dpath = IMAGES / "controls" / f"{game['slug']}.webp"
    if dpath.exists():
        src = f"images/controls/{game['slug']}.webp"
        size = webp_size(dpath)
        dims = f' width="{size[0]}" height="{size[1]}"' if size else ""
        diagram = f"""
    <figure class="controls-diagram"><a href="{src}" target="_blank" rel="noopener"><img src="{src}" alt="{esc(game['name'])} controller mapping"{dims} loading="lazy"></a></figure>"""

    notes = ""
    if game.get("notes"):
        notes = "<h3>Good to know</h3><ul class=\"notes\">" + "".join(f"<li>{inline(n)}</li>" for n in game["notes"]) + "</ul>"

    downloads = []
    # "show_releases" caps how many releases the page lists (default 3).
    for i, r in enumerate(releases[:game.get("show_releases", 3)]):
        files = "".join(
            f'<li><a class="file" href="{esc(a["url"])}">{DL}<span>{esc(a["name"])}</span><small>{human_size(a["size"])}</small></a></li>'
            for a in r["assets"]) or '<li class="note">No files attached.</li>'
        tag = '<span class="badge badge-inline">latest</span>' if i < n_latest else ""
        downloads.append(f"""
        <div class="release">
          <p class="release-head"><a href="{esc(r['url'])}" target="_blank" rel="noopener">{esc(r['name'])}</a> {tag}<small>{esc(r['tag'])} · {human_date(r['date'])}</small></p>
          <ul class="files">{files}</ul>
        </div>""")
    if soon:
        downloads.append(f'<p class="note">{inline(soon)}</p>')
    elif not downloads:
        downloads.append(f'<p class="note">No release yet: check the <a href="{repo_url}" target="_blank" rel="noopener">repository</a>.</p>')

    installer = ""
    apks = [a for a in (rel["assets"] if rel else []) if a["name"].lower().endswith(".apk")]
    wi = game.get("winlator_install")
    wxr = rels.get("_winlatorxr")
    mod_asset = next((a for a in (rel["assets"] if rel else []) if wi and wi["asset"] in a["name"]), None)
    if wi and mod_asset and wxr and site.get("apk_relay") and INSTALLER_JS.exists():
        mod = {"kind": wi.get("kind", "zip"), "name": mod_asset["name"], "url": mod_asset["url"], "size": mod_asset["size"]}
        if mod["kind"] == "zip":
            mod.update(folder=wi["folder"], marker=wi["marker"], game_label=wi["game_label"])
        cfg = {"mode": "winlator", "relay": site["apk_relay"], "game": game["name"], "next": wi.get("next", ""),
               "winlatorxr": {"package": "com.winlator.cmod", "name": wxr["name"], "url": wxr["download"],
                              "size": wxr["size"], "release_url": wxr["url"]},
               "mod": mod}
        if mod["kind"] == "zip":
            what = f"installs or updates WinlatorXR, copies your own {esc(wi['game_label'])} folder and unpacks the VR mod into it"
        else:
            what = "installs or updates WinlatorXR and copies the ready-made container image to the headset"
        installer = f"""
      <div class="install-card" id="install">
        <h3>Install from your browser</h3>
        <p class="inst-small">Over USB, for Meta Quest 3: {what}. It checks for the <a href="{esc(wxr['url'])}" target="_blank" rel="noopener">newest WinlatorXR release</a> ({esc(wxr['name'])}) first. USB install works in Chrome or Edge on a PC or Mac. On the headset, open this page in the Meta Quest Browser to download WinlatorXR and the mod directly.</p>
        <div class="installer" data-config="{esc(json.dumps(cfg, ensure_ascii=False))}"><p class="inst-msg">The installer needs JavaScript. Use the manual download below.</p></div>
        <details class="inst-help">
          <summary>First time? Before you start</summary>
          <ol>
            <li>Turn on developer mode: Meta Horizon app on your phone → Devices → your headset → Headset settings → Developer mode.</li>
            <li>Connect the headset to this computer with a USB cable that carries data (not a charge-only cable).</li>
            <li>Close SideQuest and Meta Quest Developer Hub. If you use adb, run <code>adb kill-server</code> first: only one program can talk to the headset at a time.</li>
            <li>Windows: if the headset doesn't show up in the list, install the <a href="https://developers.meta.com/horizon/downloads/package/oculus-adb-drivers/" target="_blank" rel="noopener">Meta Quest ADB driver</a>.</li>
            <li>After pressing Connect, put on the headset and allow USB debugging for this computer.</li>
            <li>Copying a game folder takes a few minutes for big games; keep the headset plugged in and awake.</li>
          </ol>
        </details>
      </div>"""
    elif apks and site.get("apk_relay") and INSTALLER_JS.exists():
        cfg = {"relay": site["apk_relay"], "game": game["name"],
               "assets": [{"name": a["name"], "url": a["url"], "size": a["size"]} for a in apks]}
        if game.get("data"):
            cfg["data"] = game["data"]
        installer = f"""
      <div class="install-card" id="install">
        <h3>Install from your browser</h3>
        <p class="inst-small">{"Over USB, for Meta Quest and PICO: installs the app and copies your own game files to the right place. No SideQuest, no adb." if game.get("data") else "One click over USB, for Meta Quest and PICO: no SideQuest needed."} USB install works in Chrome or Edge on a PC, Mac or Android phone. <strong>No PC?</strong> Open this page in the Meta Quest Browser on your headset and install it right there.</p>
        <div class="installer" data-config="{esc(json.dumps(cfg, ensure_ascii=False))}"><p class="inst-msg">The installer needs JavaScript. Use the manual download below.</p></div>
        <details class="inst-help">
          <summary>First time? Before you start</summary>
          <ol>
            <li>Turn on developer mode. <strong>Quest:</strong> Meta Horizon app on your phone → Devices → your headset → Headset settings → Developer mode. <strong>PICO:</strong> Settings → General → About → tap <em>Software version</em> 7 times, then Settings → Developer → turn on USB debugging.</li>
            <li>Connect the headset to this computer with a USB cable that carries data (not a charge-only cable).</li>
            <li>Close SideQuest and Meta Quest Developer Hub. If you use adb, run <code>adb kill-server</code> first: only one program can talk to the headset at a time.</li>
            <li>Windows: if the headset doesn't show up in the list, install the <a href="https://developers.meta.com/horizon/downloads/package/oculus-adb-drivers/" target="_blank" rel="noopener">Meta Quest ADB driver</a>.</li>
            <li>After pressing Connect, put on the headset and allow USB debugging for this computer.</li>
          </ol>
        </details>
      </div>"""

    gallery = ""
    extra = imgs[1:]
    hero_img = hero_image(game, imgs)
    if hero_img is not None and hero_img in extra:
        # the hero is the page header picture, not one of the gallery shots
        extra = [p for p in extra if p != hero_img]
    if hero_img is not None and not is_whole(hero_img) and hero_img.suffix.lower() != ".svg":
        # the header picture also opens the gallery (not logos, banners or product photos)
        extra = [hero_img] + [p for p in extra if p != hero_img]
    videos = game.get("videos") or ([{"id": game["video"], "label": game.get("video_label", "")}] if game.get("video") else [])
    gallery_items = []
    for v in videos:
        label = f'<span class="shot-label">{esc(v["label"])}</span>' if v.get("label") else ""
        gallery_items.append(
            f'<a class="shot video" href="https://www.youtube.com/watch?v={esc(v["id"])}" target="_blank" rel="noopener">'
            f'<img src="https://img.youtube.com/vi/{esc(v["id"])}/hqdefault.jpg" alt="Video: {esc(v.get("label") or game["name"])}" loading="lazy">'
            f'{label}<span class="play" aria-hidden="true">▶</span></a>')
    gallery_items += [f'<a class="shot" href="{esc(p.relative_to(ROOT).as_posix())}" target="_blank">{picture(game, p)}</a>' for p in extra]
    if gallery_items:
        gallery = f"""
<section class="section section-alt">
  <div class="wrap">
    <h2 class="section-title">Pictures &amp; video</h2>
    <div class="gallery">{''.join(gallery_items)}</div>
  </div>
</section>"""

    pager = ""
    if prev_g or next_g:
        left = f'<a href="{esc(prev_g["slug"])}.html">← {esc(prev_g["name"])}</a>' if prev_g else "<span></span>"
        right = f'<a href="{esc(next_g["slug"])}.html">{esc(next_g["name"])} →</a>' if next_g else "<span></span>"
        pager = f'<nav class="wrap pager" aria-label="More ports">{left}{right}</nav>'

    install_btn = f'\n      <a class="btn btn-ghost" href="#install">{USB} Install on headset</a>' if installer else ""
    script = f'\n<script type="module" src="installer.js?v={INSTALLER_VERSION}"></script>' if installer else ""
    body = f"""
<section class="game-hero">
  <div class="game-hero-media">{picture(game, hero_image(game, imgs), "game-hero-img", eager=True)}</div>
  <div class="wrap game-hero-inner">
    <p class="crumbs"><a href="index.html">Home</a> / <a href="index.html#{esc(cat['id'])}">{esc(cat['name'])}</a></p>
    <h1>{esc(game['name'])}</h1>
    <p class="lead">{inline(game['tagline'])}</p>
    <div class="actions">
      {dl_btn}{install_btn}
      {gh_btn}
    </div>
  </div>
</section>

<section class="section">
  <div class="wrap two-col">
    <div class="prose">
      <h2 class="section-title">About</h2>
      {about}
      <h3>Features</h3>
      <ul class="ticks">{features}</ul>
    </div>
    <aside class="facts">
      <dl>{facts_html}</dl>
      <h3>You need</h3>
      <ul class="needs">{needs}</ul>
      <a class="btn btn-primary btn-block" href="#download">{DL} Get it</a>
    </aside>
  </div>
</section>

<section class="section section-alt" id="manual">
  <div class="wrap">
    <h2 class="section-title">Manual</h2>{diagram}
    <div class="manual">
      <div>
        <h3>Installation</h3>
        <ol class="steps">{install}</ol>{install_extra}
        {notes}
      </div>
      <div>{controls}
      </div>
    </div>
  </div>
</section>

<section class="section" id="download">
  <div class="wrap two-col">
    <div>
      <h2 class="section-title">Download</h2>{installer}
      {''.join(downloads)}
      {all_releases}
      {discord_link(site, '<div class="help-box"><p><strong>Need help or found a bug?</strong> Ask in <strong>#support</strong> on our Discord, and get new releases in <strong>#new-releases</strong>.</p><a class="btn btn-discord" href="{url}" target="_blank" rel="noopener">' + DISCORD + ' Join the Discord</a></div>')}
    </div>
    <aside class="sponsor-card">
      <p class="sponsor-heart">{KOFI}</p>
      <h3>Enjoying {esc(game['name'])}?</h3>
      <p>This port is free. A coffee on Ko-fi supports its development and the next ports.</p>
      <a class="btn btn-kofi btn-block" href="{esc(site['kofi_url'])}" target="_blank" rel="noopener">{KOFI} Buy me a coffee</a>
    </aside>
  </div>
</section>
{gallery}
<section class="section credits">
  <div class="wrap"><p><strong>Credits:</strong> {inline(game.get('credits', ''))}</p></div>
</section>
{pager}{script}
"""
    desc = re.sub(r"[*`\[\]]", "", game["tagline"])
    image = next((p.relative_to(ROOT).as_posix() for p in imgs if p.suffix.lower() != ".svg"), None)
    ld = {
        "@context": "https://schema.org", "@type": "SoftwareApplication",
        "name": game["name"], "description": desc,
        "url": f"{site['url']}/{game['slug']}.html",
        "applicationCategory": "GameApplication", "operatingSystem": "Android (Meta Quest)",
        "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
        "author": {"@type": "Person", "name": site["github_user"], "url": f"https://github.com/{user}"},
    }
    if not soon:
        ld["sameAs"] = repo_url
    if image:
        ld["image"] = f"{site['url']}/{image}"
    if rel:
        ld["softwareVersion"] = rel["tag"]
        if multi_assets:
            ld["downloadUrl"] = rel["url"]
        elif primary:
            ld["downloadUrl"] = primary["url"]
    return page(site, f"{game['name']} | {site['title']}", body, desc, f"{game['slug']}.html", image, ld)


# ---------------------------------------------------------------- main

def main():
    data = json.loads((ROOT / "games.json").read_text(encoding="utf-8"))
    site, cats, games = data["site"], data["categories"], data["games"]
    # "hidden": true keeps a port's entry (and pictures) but leaves it off the site for now
    games = [g for g in games if not g.get("hidden")]

    rels = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    if "--refresh" in sys.argv or not rels:
        print("Fetching releases from GitHub...")
        rels.update(fetch_releases(site["github_user"], games))
        if site.get("app_repo"):  # the Port Royale headset app updates itself from here
            rels.update(fetch_releases(site["github_user"], [{"repo": site["app_repo"]}]))
        try:  # newest public WinlatorXR, offered by the WinlatorXR mod installers
            x = _gh_json("https://api.github.com/repos/WinlatorXR/WinlatorXR/releases/latest")
            apk = next(a for a in x["assets"] if a["name"].endswith(".apk"))
            rels["_winlatorxr"] = {"tag": x["tag_name"], "url": x["html_url"], "name": apk["name"],
                                   "size": apk["size"], "download": apk["browser_download_url"]}
            print(f"  WinlatorXR: {apk['name']}")
        except Exception as e:
            print(f"  ! WinlatorXR: {e}")
        CACHE.write_text(json.dumps(rels, indent=1))

    global APP
    r = latest(rels.get(site.get("app_repo", ""), [])) if site.get("app_repo") else None
    apk = next((x for x in (r["assets"] if r else []) if x["name"].endswith(".apk")), None)
    APP = {"url": apk["url"], "name": apk["name"], "size": apk["size"], "tag": r["tag"], "release_url": r["url"]} if apk else None

    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir()
    shutil.copy(ROOT / "style.css", OUT / "style.css")
    if INSTALLER_JS.exists():
        shutil.copy(INSTALLER_JS, OUT / "installer.js")
    shutil.copytree(IMAGES, OUT / "images")

    (OUT / "index.html").write_text(build_index(site, cats, games, rels), encoding="utf-8")
    ordered = [g for c in cats for g in games if g["category"] == c["id"]]
    for i, g in enumerate(ordered):
        prev_g = ordered[i - 1] if i > 0 else None
        next_g = ordered[i + 1] if i + 1 < len(ordered) else None
        (OUT / f"{g['slug']}.html").write_text(build_game(site, cats, g, rels, prev_g, next_g), encoding="utf-8")
    write_seo_files(site, ordered, rels)
    write_catalog(site, cats, ordered, rels)
    print(f"Built {len(ordered) + 1} pages into {OUT}")


def plain(text):
    """games.json inline markup -> plain text (for the headset app)."""
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1", text)
    return re.sub(r"\*\*|`|(?<![\w*])\*(?!\s)|(?<!\s)\*(?![\w*])", "", text)


def asset_headset(name):
    n = name.lower()
    return "pico" if "pico" in n and "quest" not in n else "quest" if "quest" in n and "pico" not in n else "any"


def write_catalog(site, cats, ordered, rels):
    """catalog.json: everything the Port Royale headset app (installer + updater) needs.

    APK package names and versions come from apkinfo.json; missing entries are read from
    GitHub with range requests (only the zip directory + manifest, a few hundred KB)."""
    sys.path.insert(0, str(ROOT / "tools"))
    from apkinfo import apk_info, zip_root
    info = json.loads(APKINFO.read_text()) if APKINFO.exists() else {}
    changed = False

    def apk(url):
        nonlocal changed
        if url not in info:
            try:
                info[url] = apk_info(url)
                changed = True
                print(f"  apkinfo {url.rsplit('/', 1)[1]}: {info[url]}")
            except Exception as e:
                print(f"  ! apkinfo {url}: {e}")
                return {}
        return info[url]

    def hero_url(g):
        img = hero_image(g, images_for(g["slug"]))
        return f"{site['url']}/{img.relative_to(ROOT).as_posix()}" if img else None

    games = []
    for g in ordered:
        if g.get("coming_soon"):  # nothing to install yet
            continue
        r = latest(rels.get(g["repo"], []), g.get("combine_latest", 1))
        assets = []
        for a in (r["assets"] if r else []):
            ext = a["name"].rsplit(".", 1)[-1].lower()
            x = {"name": a["name"], "size": a["size"], "url": a["url"], "type": ext,
                 "headset": asset_headset(a["name"])}
            if ext == "apk":
                x.update({k: v for k, v in apk(a["url"]).items() if v is not None})
            elif ext == "zip" and not g.get("winlator_install"):
                # free game data zip (e.g. 0 A.D.): where does the app unpack it?
                for d in g.get("data", []):
                    if d.get("kind") == "folder" and d.get("marker") and d.get("target", "").startswith("/sdcard/"):
                        key = f"{a['url']}#{d['marker']}"
                        if key not in info:
                            info[key] = zip_root(a["url"], d["marker"])
                            changed = True
                            print(f"  zip root {a['name']}: {info[key]}")
                        if info[key] is not None:
                            x["extract"] = {"target": d["target"], "strip": info[key], "marker": d["marker"]}
                            break
            assets.append(x)
        games.append({
            "slug": g["slug"], "name": g["name"], "category": g["category"],
            "tagline": plain(g.get("tagline", "")),
            "about": [plain(t) for t in g.get("about", [])],
            "needs": [plain(t) for t in g.get("needs", [])],
            "notes": [plain(t) for t in g.get("notes", [])],
            "install_extra": plain(g["install_extra"]) if g.get("install_extra") else None,
            "page": f"{site['url']}/{g['slug']}.html",
            "repo": f"https://github.com/{site['github_user']}/{g['repo']}",
            "image": hero_url(g),
            "release": {"tag": r["tag"], "name": r["name"], "date": r["date"], "url": r["url"],
                        "prerelease": r.get("prerelease", False)} if r else None,
            "assets": assets,
            "data": [{k: d.get(k) for k in ("label", "kind", "target", "marker", "names", "check", "hint", "optional")
                      if d.get(k) is not None} for d in g.get("data", [])],
            "winlator": g.get("winlator_install"),
        })
    wxr = rels.get("_winlatorxr")
    if wxr:
        wxr = {"name": wxr["name"], "tag": wxr["tag"], "size": wxr["size"], "url": wxr["download"],
               "release_url": wxr["url"], **{k: v for k, v in apk(wxr["download"]).items() if v is not None}}
    app = None
    if site.get("app_repo"):
        r = latest(rels.get(site["app_repo"], []))
        a = next((a for a in (r["assets"] if r else []) if a["name"].endswith(".apk")), None)
        if a:
            app = {"tag": r["tag"], "name": a["name"], "size": a["size"], "url": a["url"],
                   "release_url": r["url"], **{k: v for k, v in apk(a["url"]).items() if v is not None}}
    if changed:
        APKINFO.write_text(json.dumps(info, indent=1, sort_keys=True) + "\n")
    cat = {"version": 1, "generated": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
           "site": {"title": site["title"], "url": site["url"], "tagline": site.get("tagline"),
                    "discord_url": site.get("discord_url"), "sponsor_url": site.get("sponsor_url"),
                    "kofi_url": site.get("kofi_url")},
           "categories": [{"id": c["id"], "name": c["name"], "blurb": plain(c.get("blurb", ""))} for c in cats],
           "games": games, "winlatorxr": wxr, "app": app}
    (OUT / "catalog.json").write_text(json.dumps(cat, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def write_seo_files(site, ordered, rels):
    """sitemap.xml, robots.txt and the IndexNow key file."""
    today = date.today().isoformat()
    urls = [(f"{site['url']}/", today, "1.0")]
    for g in ordered:
        r = latest(rels.get(g["repo"], []), g.get("combine_latest", 1))
        urls.append((f"{site['url']}/{g['slug']}.html", (r["date"] or today)[:10] if r else today, "0.8"))
    items = "".join(f"  <url><loc>{esc(u)}</loc><lastmod>{d}</lastmod><priority>{p}</priority></url>\n"
                    for u, d, p in urls)
    (OUT / "sitemap.xml").write_text('<?xml version="1.0" encoding="UTF-8"?>\n'
                                     '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
                                     f"{items}</urlset>\n", encoding="utf-8")
    (OUT / "robots.txt").write_text(f"User-agent: *\nAllow: /\n\nSitemap: {site['url']}/sitemap.xml\n")
    if site.get("indexnow_key"):
        (OUT / f"{site['indexnow_key']}.txt").write_text(site["indexnow_key"])
    write_redirects(site)


def write_redirects(site):
    """Old addresses that moved: `site.redirects` maps a file name to its new URL.

    GitHub Pages has no server-side redirects; an instant meta refresh plus a canonical
    link is what search engines treat as a permanent move. Not listed in the sitemap."""
    for name, target in site.get("redirects", {}).items():
        t = esc(target)
        (OUT / name).write_text(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>Moved</title>
<link rel="canonical" href="{t}">
<meta http-equiv="refresh" content="0; url={t}">
<script>location.replace({json.dumps(target)})</script>
</head><body><p>This page has moved to <a href="{t}">{t}</a>.</p></body></html>
""", encoding="utf-8")


if __name__ == "__main__":
    main()
