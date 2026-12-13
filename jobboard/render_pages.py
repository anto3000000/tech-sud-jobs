#!/usr/bin/env python3
"""Layer 5 — static SEO pages.

Reads jobboard/site/jobs.json (built by build.py) and writes, into jobboard/site/:

    offre/<slug>.html     one page per job — JobPosting JSON-LD, OpenGraph, canonical
                          (or a noindex tombstone once the offer leaves the feed)
    emploi/<facet>.html   filtered list pages (métier × ville, techno × ville, télétravail…)
    emploi/index.html     hub linking every facet page
    sitemap.xml           sitemap index -> sitemap-pages.xml + sitemap-offres.xml
    feed.xml              RSS 2.0 of the 50 newest postings (Slack/Discord bots, social auto-post)
    feed-dept-<dept>.xml  same, scoped to one PACA département (partner imports, e.g. a
                          French Tech chapter re-feeding its own stale job page)
    robots.txt            points crawlers at the sitemap index
    llms.txt              curated site map for LLM agents (llmstxt.org)

A closed posting is de-listed the Google-for-Jobs way: dropped from the offers
sitemap, JobPosting markup removed, `noindex` + a redirect to its métier facet,
kept TOMBSTONE_DAYS then left to 404. State lives in data/offer_index.json
(committed by CI, like data/seen.json).

All the HTML/XML is build output: git-ignored, regenerated on every run, deployed
from the GitHub Pages artifact (not from git). The SPA home (index.html) is untouched.

    python3 jobboard/render_pages.py
    SITE_URL=https://exemple.fr python3 jobboard/render_pages.py   # override the base URL
"""
import hashlib
import html
import json
import os
import re
import statistics
import sys
import unicodedata
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from urllib.parse import (parse_qsl, quote, urlencode, urlsplit,
                          urlunsplit)

HERE = os.path.dirname(os.path.abspath(__file__))
SITE = os.path.join(HERE, "site")
DATA = os.path.join(HERE, "data")
FEED = os.path.join(SITE, "jobs.json")

# slug -> {first_seen,last_seen,expired_at,title,company,city,category,facet_slug}
# persisted (committed by CI, like data/seen.json) so a job that drops out of the
# feed leaves a noindex tombstone instead of a bare 404 — Google for Jobs wants
# closed postings de-listed, not 404-storming its crawler.
OFFER_INDEX = os.path.join(DATA, "offer_index.json")
TOMBSTONE_DAYS = 120   # keep the tombstone this long after an offer vanishes, then let it 404

# one row per hiring company (build_companies.py); optional — company pages are
# skipped with a warning if it's missing.
COMPANIES = os.path.join(SITE, "companies.json")

# city -> real Wikimedia photo for the /emploi/<ville>.html hero (city_images.py,
# optional — cities fall back to the designed gradient/skyline banner without it)
CITY_IMAGES = os.path.join(DATA, "city_images.json")

# daily {date, count, by_city, ...} snapshots (history.py) — used for the
# "évolution" line on city pages. Optional: pages just skip that line without it.
HISTORY_PATH = os.path.join(DATA, "history.jsonl")

MOIS_FR = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet",
           "août", "septembre", "octobre", "novembre", "décembre"]

SITE_URL = os.environ.get(
    "SITE_URL", "https://sudtechjobs.com"
).rstrip("/")

# destination host -> label for the "Postuler sur …" button. Keyed on a
# substring of the apply URL's host; first match wins.
APPLY_HOSTS = (
    ("welcometothejungle.com", "Welcome to the Jungle"),
    ("smartrecruiters.com", "SmartRecruiters"),
    ("lever.co", "Lever"),
    ("ashbyhq.com", "Ashby"),
    ("teamtailor.com", "Teamtailor"),
    ("recruitee.com", "Recruitee"),
    ("taleez.com", "Taleez"),
    ("greenhouse.io", "Greenhouse"),
    ("workable.com", "Workable"),
    ("francetravail.fr", "France Travail"),
    ("pole-emploi.fr", "France Travail"),
)


def apply_dest_label(url):
    """Human label for the apply destination, or "" when we can't name it
    (plain "Postuler" then)."""
    if not url:
        return ""
    host = re.sub(r"^https?://", "", url).split("/", 1)[0].lower()
    for frag, label in APPLY_HOSTS:
        if frag in host:
            return label
    return ""


# WTTJ's apply links carry WTTJ's own source tags (utm_source=jungle,
# source=WelcomeToTheJungle, sType=…, lever-source=wttj, SmartRecruiters
# sid/trid…), so applications we send are credited to WTTJ in the employer's
# ATS. Retag them so sudtechjobs shows up instead.
SOURCE_NAME = "sudtechjobs"
AGGREGATOR_RX = re.compile(r"jungle|wttj|welcometothejungle", re.I)
# opaque per-source ids we can't remap: drop them rather than credit WTTJ.
# idOrigine = Profils (Naval Group, CEA, Vinci) origin id; sid/trid/oga =
# SmartRecruiters sourcing tracker.
DROP_PARAMS = {"idOrigine", "sid", "trid", "oga"}
NO_RETAG_HOSTS = ("welcometothejungle.com", "francetravail.fr", "pole-emploi.fr")


def retag_apply_url(url):
    if not url:
        return url
    p = urlsplit(url)
    host = p.netloc.lower()
    if any(h in host for h in NO_RETAG_HOSTS):
        return url
    q = []
    for k, v in parse_qsl(p.query, keep_blank_values=True):
        if k in DROP_PARAMS:
            continue
        if AGGREGATOR_RX.search(v):
            v = SOURCE_NAME
        q.append((k, v))
    keys = {k for k, _ in q}
    if "lever.co" in host and "lever-source" not in keys:
        q.append(("lever-source", SOURCE_NAME))
    if "utm_source" not in keys:
        q += [("utm_source", SOURCE_NAME), ("utm_medium", "jobboard")]
    # bare flags (`&apply`) must stay bare: `apply=` breaks some career sites
    query = "&".join(quote(k, safe="-_.") + ("=" + quote(v, safe="-_.:/") if v else "")
                     for k, v in q)
    return urlunsplit((p.scheme, p.netloc, p.path, query, p.fragment))

MIN_FACET = 3       # min jobs for a ville / métier×ville / techno×ville page
MIN_STACK = 8        # min jobs for a techno-only page
VALID_DAYS = 90      # JobPosting.validThrough = datePosted + this

# tags that show up in `stack` but aren't a tech skill worth its own landing page
STACK_DENY = {"claude", "excel", "notion", "slack", "google-ads", "google-analytics",
              "confluence", "jira", "office", "microsoft-office", "powerpoint", "word",
              "sonar", "windows"}

CATS = {
    "eng":           ("Développeur", "Développeur · Infra"),
    "devops":        ("DevOps / SRE", "DevOps"),
    "cybersecurite": ("Cybersécurité", "Cyber"),
    "architecte":    ("Architecte", "Architecte"),
    "qa":            ("QA / Test", "QA"),
    "data":          ("Data / IA", "Data · IA"),
    "product":       ("Product Manager", "Product"),
    "design":        ("Design", "Design · UX"),
    "tech-adjacent": ("IT & Tech", "IT & support"),
}

# PACA département code -> (slug, name, "dans <article+name>" for the H1).
PACA_DEPTS = {
    "04": ("alpes-de-haute-provence", "Alpes-de-Haute-Provence", "dans les Alpes-de-Haute-Provence"),
    "05": ("hautes-alpes", "Hautes-Alpes", "dans les Hautes-Alpes"),
    "06": ("alpes-maritimes", "Alpes-Maritimes", "dans les Alpes-Maritimes"),
    "13": ("bouches-du-rhone", "Bouches-du-Rhône", "dans les Bouches-du-Rhône"),
    "83": ("var", "Var", "dans le Var"),
    "84": ("vaucluse", "Vaucluse", "dans le Vaucluse"),
}

# slugify(city) -> département code. Cities missing here simply don't roll up
# into a département page (harmless); render_pages prints the misses so the map
# can be extended. Covers what the feed carries today plus other likely PACA
# towns so a feed refresh doesn't silently drop offers from the dept pages.
CITY_DEPT = {c: "13" for c in (
    "aix-en-provence", "ais-en-provence", "marseille",
    "marseille-2e-arrondissement", "la-ciotat", "la-ciotat-la-vigie",
    "vitrolles", "marignane", "aubagne", "gemenos", "rousset", "berre-l-etang",
    "la-penne-sur-huveaune", "penne-sur-huveaune", "la-fare-les-oliviers",
    "saint-paul-les-durance", "meyreuil", "port-de-bouc", "fos-sur-mer",
    "martigues", "salon-de-provence", "istres", "gardanne", "bouc-bel-air",
    "cabries", "les-pennes-mirabeau", "chateauneuf-les-martigues", "peynier",
)}
CITY_DEPT.update({c: "06" for c in (
    "sophia-antipolis", "valbonne", "nice", "biot", "cannes", "mougins",
    "cagnes-sur-mer", "carros", "la-trinite", "antibes", "grasse", "vallauris",
    "le-cannet", "menton", "villeneuve-loubet", "saint-laurent-du-var",
)})
CITY_DEPT.update({c: "83" for c in (
    "ollioules", "toulon", "six-fours-les-plages", "saint-tropez",
    "la-valette-du-var", "valette-du-var", "frejus", "la-seyne-sur-mer",
    "draguignan", "la-garde", "hyeres", "sanary-sur-mer", "cuers", "brignoles",
    "saint-raphael", "le-pradet",
)})
CITY_DEPT.update({c: "84" for c in (
    "avignon", "orange", "carpentras", "cavaillon", "sorgues", "le-pontet",
    "l-isle-sur-la-sorgue", "pertuis", "apt",
)})

# schema.org employmentType, matched on a cleaned contract string
EMP_TYPE = [
    ("cdi", "FULL_TIME"), ("permanent", "FULL_TIME"), ("fulltime", "FULL_TIME"),
    ("full time", "FULL_TIME"), ("full-time", "FULL_TIME"),
    ("cdd", "TEMPORARY"), ("temporary", "TEMPORARY"), ("interim", "TEMPORARY"),
    ("stage", "INTERN"), ("intern", "INTERN"), ("alternance", "INTERN"),
    ("apprenti", "INTERN"),
    ("freelance", "CONTRACTOR"), ("contractor", "CONTRACTOR"),
    ("part", "PART_TIME"), ("vie", "OTHER"), ("vie ", "OTHER"),
]

REMOTE_FULL = {"remote", "full remote"}


def esc(s):
    return html.escape(str(s or ""), quote=True)


def slugify(s):
    s = str(s or "").lower()
    for a, b in (("c++", "cpp"), ("c#", "csharp"), (".net", "dotnet"), ("f#", "fsharp"),
                 ("node.js", "nodejs"), ("next.js", "nextjs")):
        s = s.replace(a, b)
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return re.sub(r"-{2,}", "-", s)


def _company_key(s):
    """compact, punctuation-free key for matching a company name across job
    records — MUST match build_companies.py's _slug(). A given company can
    show up under slightly different spellings across sources/ATS postings
    (e.g. "SIGNE +" vs "Signe+"); build_companies.py already groups those
    into one record with this same key, so re-matching jobs to that record
    on the exact display-name string would silently drop the odd-spelling
    ones. Do not confuse with slugify() above, the dash-separated URL slug."""
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def abs_url(u):
    """self-hosted assets are stored as site-root paths; JSON-LD wants a full URL"""
    return SITE_URL + u if (u or "").startswith("/") else u


def _logo_html(src, name, css_class):
    """<img> with a `css_class` + `css_class ph` (letter placeholder) fallback.
    A logo that fails to load (e.g. a remote URL gone stale) swaps to the
    letter tile instead of leaving a broken image icon."""
    letter = (name or "?")[:1]
    if not src:
        return '<div class="%s ph">%s</div>' % (css_class, esc(letter))
    onerror = ("this.replaceWith(Object.assign(document.createElement('div'),"
               "{className:%s,textContent:%s}))") % (
        json.dumps("%s ph" % css_class), json.dumps(letter))
    return '<img class="%s" src="%s" alt="%s" loading="lazy" onerror="%s">' % (
        css_class, esc(src), esc(name), esc(onerror))


def _company_about_html(crec, fallback_name=""):
    """"À propos de {company}" block: short blurb + key facts + a link to the
    full company page. build_companies.py guarantees every company record
    carries a `profile.description` — a real WTTJ bio when there is one,
    otherwise a couple of factual sentences derived from the feed itself — so
    this only comes back empty when `crec` has no matching company record at
    all (shared by the offer page and the tombstone: a closed posting
    shouldn't leave a visitor with zero context on who was hiring)."""
    crec = crec or {}
    cprof = crec.get("profile") or {}
    about_txt = re.sub(r"\s+", " ", (cprof.get("description") or "")).strip()
    if not about_txt:
        return ""
    if len(about_txt) > 340:
        about_txt = about_txt[:340].rsplit(" ", 1)[0].rstrip(".,;:") + " […]"
    cfacts = " · ".join(x for x in [
        (cprof.get("sectors") or [None])[0],
        _fmt_headcount(cprof.get("headcount")) if cprof.get("headcount") else None,
        ("créée en %s" % cprof["founded"]) if cprof.get("founded") else None,
        ("siège à %s" % cprof["hq_city"]) if cprof.get("hq_city") else None,
    ] if x)
    more = ('<a href="../entreprise/%s.html">→ Fiche complète de %s : '
            "toutes ses offres, sa stack, ses chiffres</a>"
            % (crec["slug"], esc(crec["name"]))) if crec.get("slug") else ""
    return (
        '<h2>À propos de %s</h2>\n<div class="desc about"><p>%s</p>%s%s</div>' % (
            esc(crec.get("name") or fallback_name),
            esc(about_txt),
            ('<p class="sub">%s</p>' % esc(cfacts)) if cfacts else "",
            ("<p>%s</p>" % more) if more else ""))


ONE_SENTENCE_RX = re.compile(r"(.{20,140}?[.!?])(?:\s|$)")


def _company_teaser_html(crec):
    """One-line company hook shown in the offer card itself, right next to the
    apply button — the full `_company_about_html()` blurb only appears after
    the (often long) job description, too late to help someone decide whether
    to even start reading. First sentence only, so it stays a teaser rather
    than duplicating the fuller block below."""
    crec = crec or {}
    cprof = crec.get("profile") or {}
    txt = re.sub(r"\s+", " ", (cprof.get("description") or "")).strip()
    if not txt or not crec.get("slug"):
        return ""
    m = ONE_SENTENCE_RX.match(txt)
    short = m.group(1) if m else (txt[:140].rsplit(" ", 1)[0].rstrip(".,;:") + "…")
    return ('<p class="co-teaser">%s <a href="../entreprise/%s.html">%s →</a></p>'
            % (esc(short), crec["slug"], esc("En savoir plus sur " + crec.get("name", ""))))


# job descriptions routinely come in as plain text with bullet points that
# were never given their own blank line — either one marker per source line
# ("- Do X\n- Do Y") or, worse, several markers run together inline on one
# line ("• Do X • Do Y"). Either way a bare text_to_html() used to dump the
# whole thing into one wall-of-text <p>; detect both shapes and emit a real
# <ul> so "responsabilités" / "avantages" blocks read as a list.
LINE_BULLET_RX = re.compile(r"^[-•▪●‣◦*]\s+")
INLINE_BULLET_RX = re.compile(r"(?:^|\s)[•▪●‣◦]\s+")


def text_to_html(txt):
    txt = (txt or "").replace("\r\n", "\n")
    out = []
    buf_p, buf_ul = [], []

    def flush_p():
        if buf_p:
            para = re.sub(r"\s+", " ", " ".join(buf_p)).strip()
            if para:
                out.append("<p>" + esc(para) + "</p>")
            buf_p.clear()

    def flush_ul():
        if buf_ul:
            out.append("<ul>" + "".join("<li>%s</li>" % esc(it) for it in buf_ul) + "</ul>")
            buf_ul.clear()

    # a blank line only breaks a running *paragraph* — a bullet run keeps
    # going across one (sources routinely put a blank line between items).
    for raw in txt.strip("\n").split("\n"):
        line = raw.strip()
        if not line:
            flush_p()
            continue
        if LINE_BULLET_RX.match(line):
            flush_p()
            buf_ul.append(LINE_BULLET_RX.sub("", line))
            continue
        parts = [p.strip() for p in INLINE_BULLET_RX.split(line)]
        if len(parts) >= 2:
            # "Intro • item one • item two" on one physical line — the intro
            # (if any) closes any unrelated list run already buffered, and
            # the items feed straight into buf_ul so a following bullet-led
            # line (see above) merges into the same <ul>.
            intro, items = parts[0], [p for p in parts[1:] if p]
            if intro:
                flush_ul()
                buf_p.append(intro)
            flush_p()
            buf_ul.extend(items)
            continue
        flush_ul()
        buf_p.append(line)
    flush_p()
    flush_ul()
    return "\n".join(out)


def emp_type(contract):
    c = unicodedata.normalize("NFKD", str(contract or "")).encode(
        "ascii", "ignore").decode().lower()
    for needle, val in EMP_TYPE:
        if needle in c:
            return val
    return None


SAL_RX = re.compile(
    r"(\d[\d\s]*\d|\d)\s*(k)?\s*(?:[-–/]|à|to)\s*(\d[\d\s]*\d|\d)\s*(k)?", re.I)
SAL_ONE_RX = re.compile(r"(\d[\d\s]*\d|\d)\s*(k)?", re.I)


def parse_salary(s):
    if not s:
        return None
    txt = str(s)
    unit = "YEAR"
    if re.search(r"/\s*(j|jour|day)", txt, re.I):
        unit = "DAY"
    elif re.search(r"/\s*(m|mois|month)", txt, re.I):
        unit = "MONTH"
    m = SAL_RX.search(txt)

    def val(num, k):
        n = int(re.sub(r"\s", "", num))
        return n * 1000 if (k or (n < 1000 and unit == "YEAR")) else n

    if m:
        lo, hi = val(m.group(1), m.group(2)), val(m.group(3), m.group(4))
        if lo and hi:
            return {"minValue": lo, "maxValue": hi, "unitText": unit}
    m = SAL_ONE_RX.search(txt)
    if m:
        v = val(m.group(1), m.group(2))
        if v:
            return {"value": v, "unitText": unit}
    return None


def job_slug(j):
    base = slugify("%s-%s" % (j.get("company", ""), j.get("title", "")))[:70].strip("-")
    h = hashlib.sha1(j["id"].encode()).hexdigest()[:6]
    return "%s-%s" % (base, h) if base else h


# --------------------------------------------------------------------------- #
#  HTML shell                                                                 #
# --------------------------------------------------------------------------- #
CSS = """
:root{
  --bg:#EDF2F6; --card:#FFFFFF; --card-2:#F4F8FB;
  --ink:#16303F; --muted:#5F7488; --line:#DCE4EC;
  --accent:#F2A63B; --accent-ink:#93600F; --on-accent:#3A2708;
  --brand:#7CBDE8; --brand-ink:#2C6C9E;
  --wash:#FBEBD6; --pine:#2C9A6B;
  --tag-eng:#2C6C9E; --tag-data:#7B4BD8; --tag-product:#2C9A6B; --tag-design:#D6455D; --tag-adj:#8A6D1F;
  --tag-devops:#1C8C8C; --tag-cyber:#B23A3A; --tag-architecte:#4C5B8C; --tag-qa:#C07A1E;
  --remote:#0E8FA8;
  --shadow:0 1px 2px rgba(22,48,63,.05), 0 12px 28px -16px rgba(22,48,63,.18);
  --iris:
    radial-gradient(105% 70% at 96% -8%,  color-mix(in srgb,var(--accent) 22%,transparent) 0%, transparent 55%),
    radial-gradient(105% 80% at -8% -4%,  color-mix(in srgb,var(--brand) 46%,transparent) 0%, transparent 52%),
    radial-gradient(120% 55% at 50% 118%, color-mix(in srgb,var(--brand) 16%,transparent) 0%, transparent 60%);
}
*{box-sizing:border-box}
html{background:var(--bg)}
body{margin:0;color:var(--ink);min-height:100vh;
 font:15px/1.6 "Hanken Grotesk",ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
 -webkit-font-smoothing:antialiased;background:var(--iris),var(--bg);background-attachment:fixed}
a{color:var(--brand-ink);text-decoration:none}a:hover{text-decoration:underline}
:focus-visible{outline:2.5px solid var(--accent);outline-offset:2px;border-radius:6px}
.wrap{max-width:820px;margin:0 auto;padding:0 20px 80px}
header{padding:24px 0 6px}
.brandline{display:flex;align-items:center;gap:12px}
.brandline svg{flex:none;width:40px;height:40px;filter:drop-shadow(0 4px 10px rgba(22,48,63,.16))}
.brandline .wm{font-family:"Bricolage Grotesque",sans-serif;font-weight:700;font-size:22px;
 letter-spacing:-.02em;color:var(--ink);line-height:1}
.brandline .wm i{color:var(--accent);font-style:normal}
.brandline .rb{margin-left:auto;font-family:"IBM Plex Mono",monospace;font-size:11px;font-weight:500;
 color:var(--accent-ink);background:color-mix(in srgb,var(--accent) 20%,transparent);
 border:1px solid color-mix(in srgb,var(--accent) 40%,transparent);border-radius:999px;
 padding:5px 10px;letter-spacing:.02em;white-space:nowrap}
a.brandline:hover{text-decoration:none}a.brandline:hover .wm{color:var(--brand-ink)}
nav.bc{font-size:12.5px;color:var(--muted);margin:16px 0 4px}
nav.bc a{color:var(--muted)}
h1{font-family:"Bricolage Grotesque",sans-serif;font-weight:600;font-size:23px;line-height:1.3;
 letter-spacing:-.01em;margin:12px 0 6px;text-wrap:balance}
.sub{color:var(--muted);font-size:14px;margin:0 0 18px}
.sub a{color:var(--brand-ink);text-decoration:underline;text-underline-offset:2px;
 text-decoration-color:color-mix(in srgb,var(--brand-ink) 38%,transparent)}
.sub a:hover{text-decoration-color:currentColor}
.offer-head{display:flex;gap:14px;align-items:center;margin:12px 0 0}
.offer-head .logo{width:52px;height:52px;border-radius:13px;object-fit:contain;background:var(--card);
 border:1px solid var(--line);flex:none;box-shadow:var(--shadow)}
.offer-head .logo.ph{display:flex;align-items:center;justify-content:center;
 font-family:"Bricolage Grotesque",sans-serif;font-weight:700;font-size:20px;color:var(--brand-ink);
 background:color-mix(in srgb,var(--brand) 22%,transparent);
 border-color:color-mix(in srgb,var(--brand) 34%,transparent)}
.offer-head .txt{min-width:0}
.offer-head h1{margin:0 0 4px}
.offer-head .sub{margin:0}
/* offer cover banner — same look as the company page; the logo straddles it */
.cover + .offer-head{align-items:flex-start;padding:0 4px}
.cover + .offer-head .logo{width:64px;height:64px;border-radius:15px;background:#fff;padding:6px;margin-top:-44px}
.cover + .offer-head h1{margin-top:0}
.cover + .offer-head .logo.ph{background:var(--card);padding:0;font-size:26px}
.facets{display:flex;flex-wrap:wrap;gap:7px;margin:0 0 22px}
.facets a{font-size:12.5px;background:var(--card);border:1px solid var(--line);border-radius:8px;
 padding:5px 10px;color:var(--brand-ink);box-shadow:var(--shadow)}
.card{background:var(--card);border:1px solid var(--line);border-radius:13px;padding:15px 17px;
 margin:0 0 20px;box-shadow:var(--shadow)}
.k{display:flex;flex-wrap:wrap;gap:7px;font-size:12px;color:var(--muted);margin:8px 0 0}
.k span{background:var(--card-2);border:1px solid var(--line);border-radius:6px;padding:3px 8px}
.k .sal{color:var(--pine);border-color:color-mix(in srgb,var(--pine) 35%,transparent);
 background:color-mix(in srgb,var(--pine) 12%,transparent);font-weight:500}
.stack{display:flex;flex-wrap:wrap;gap:6px;margin:12px 0 0}
.stack b{font:500 11.5px/1 "IBM Plex Mono",ui-monospace,monospace;background:var(--card-2);
 color:var(--brand-ink);border:1px solid var(--line);border-radius:6px;padding:4px 7px}
.alert-box{display:flex;align-items:center;justify-content:space-between;gap:14px;
 background:color-mix(in srgb,var(--accent) 9%,var(--card));
 border:1px dashed color-mix(in srgb,var(--accent) 45%,transparent)}
.alert-box p{margin:0;font-size:14px;line-height:1.5}
.alert-box .apply{margin:0;flex:none}
@media (max-width:560px){.alert-box{flex-direction:column;align-items:stretch;text-align:center}}
.apply{display:inline-block;margin:16px 0 4px;font-family:"IBM Plex Mono",monospace;font-weight:600;
 font-size:13px;background:var(--accent);color:var(--on-accent);border-radius:10px;padding:11px 18px;
 box-shadow:0 8px 22px -8px color-mix(in srgb,var(--accent) 75%,transparent)}
/* offer top card: badges + button side by side instead of stacked — a sparse
   posting (no stack, no salary) otherwise leaves a big empty-looking gap */
.offer-meta{display:flex;flex-wrap:wrap;align-items:center;gap:12px 16px}
.offer-meta .k{margin:0;flex:1 1 auto}
.offer-meta .stack{margin:0;flex-basis:100%}
.offer-meta .co-teaser{margin:0;flex-basis:100%;font-size:12.5px;line-height:1.5;color:var(--muted)}
.offer-meta .co-teaser a{color:var(--brand-ink);white-space:nowrap;text-decoration:underline;
 text-underline-offset:2px;text-decoration-color:color-mix(in srgb,var(--brand-ink) 38%,transparent)}
.offer-meta .co-teaser a:hover{text-decoration-color:currentColor}
.offer-meta .apply{margin:0;flex:none}
.apply:hover{text-decoration:none;filter:brightness(1.05)}
/* mobile-only floating apply bar (offer pages): the in-card "Postuler" scrolls
   out of view fast on a long description, so keep the CTA reachable */
.apply-bar{display:none}
@media (max-width:640px){
  body.has-apply-bar .apply-bar{display:flex;position:fixed;left:0;right:0;bottom:0;z-index:55;
   gap:10px;align-items:center;padding:10px 16px;background:var(--card);
   border-top:1px solid var(--line);box-shadow:0 -8px 24px -14px rgba(22,48,63,.3)}
  body.has-apply-bar .apply-bar .t{flex:1;min-width:0;font-size:12.5px;color:var(--muted);
   white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  body.has-apply-bar .apply-bar .apply{margin:0;flex:none}
  body.has-apply-bar #cookie-notice{bottom:66px}
}
.desc{margin:18px 0 0}.desc p{margin:0 0 11px}
.desc ul{margin:0 0 13px;padding-left:20px}.desc li{margin:0 0 6px;padding-left:2px}
.about{margin:6px 0 0}.about .sub{font-size:12.5px;margin:0 0 8px}
.about a{color:var(--brand-ink)}
h2{font-family:"Bricolage Grotesque",sans-serif;font-size:15px;margin:26px 0 8px}
.city-stats{margin-top:8px}
.city-stats .stats-title{font-size:17px;margin-top:2px}
.city-stats h3{font-family:"Bricolage Grotesque",sans-serif;font-size:13.5px;margin:18px 0 6px;color:var(--muted)}
.city-stats h3:first-of-type{margin-top:14px}
.bars{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:6px}
.bars li{position:relative;display:flex;align-items:center;justify-content:space-between;
 gap:10px;font-size:12.5px;padding:6px 9px;border-radius:8px;background:var(--card-2);
 border:1px solid var(--line);overflow:hidden}
.bars li>b{position:relative;font-weight:500}
.bars li>span{position:relative;color:var(--muted);font:500 11.5px "IBM Plex Mono",ui-monospace,monospace}
.bars li i{position:absolute;inset:0;width:var(--pct);background:color-mix(in srgb,var(--brand) 22%,transparent);
 border-radius:8px;font-style:normal}
.bars li>b em{font-style:normal;font:500 11px "IBM Plex Mono",ui-monospace,monospace;margin-left:6px}
.bars li>b em.up{color:var(--pine)}.bars li>b em.down{color:var(--tag-design)}
.ed-block ol{margin:0;padding-left:20px}.ed-block ol li{margin:0 0 4px}
.evo{font-size:12.5px;color:var(--muted);margin:8px 0 0}
.evo b{color:var(--pine)}
.evo b.down{color:var(--tag-design)}
ul.jobs{list-style:none;margin:0;padding:0}
ul.jobs li{background:var(--card);border:1px solid var(--line);border-radius:12px;
 margin:0 0 11px;box-shadow:var(--shadow);overflow:hidden}
/* direct-child combinator: this is the plain "whole card is one <a>" pattern
   (companies hub, offer page's "similaires" list) — must NOT leak into the
   richer .job card below, whose <a> tags sit several levels deep */
ul.jobs li > a{display:block;padding:13px 15px;font-family:"Bricolage Grotesque",sans-serif;
 font-weight:600;color:var(--ink);font-size:15px}
ul.jobs li > a:hover{text-decoration:none;background:var(--card-2)}
ul.jobs .co{display:block;color:var(--muted);font-size:13px;font-weight:400;margin:3px 0 0;
 white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
/* rich job card (job_li / _company_job_li) — same anatomy as the homepage's
   .job card, so a facet/company page doesn't look like a stripped-down site */
ul.jobs li.job{overflow:visible;padding:16px 18px;position:relative;
 transition:border-color .12s ease,transform .12s ease}
ul.jobs li.job:hover{border-color:var(--brand);transform:translateY(-1px)}
ul.jobs li.job .head{display:flex;gap:13px;align-items:flex-start}
ul.jobs li.job .head .info{min-width:0;flex:1}
ul.jobs li.job .logo{width:44px;height:44px;border-radius:11px;object-fit:contain;background:var(--card);
 border:1px solid var(--line);flex:none}
ul.jobs li.job .logo.ph{display:flex;align-items:center;justify-content:center;
 font-family:"Bricolage Grotesque",sans-serif;font-weight:700;font-size:17px;color:var(--brand-ink);
 background:color-mix(in srgb,var(--brand) 22%,transparent);
 border-color:color-mix(in srgb,var(--brand) 34%,transparent)}
ul.jobs li.job .t{font-family:"Bricolage Grotesque",sans-serif;font-size:16px;font-weight:600;
 letter-spacing:-.01em;line-height:1.3}
ul.jobs li.job .t a{color:var(--ink)}
ul.jobs li.job .t a::after{content:"";position:absolute;inset:0}
ul.jobs li.job .co{display:block;color:var(--muted);font-size:13px;margin:3px 0 0;
 white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
ul.jobs li.job .co b{color:var(--ink);font-weight:600}
ul.jobs li.job .co b a{position:relative;z-index:1;color:var(--brand-ink);text-decoration:underline;
 text-decoration-color:color-mix(in srgb,var(--brand-ink) 35%,transparent);text-underline-offset:2px}
ul.jobs li.job .co b a:hover{text-decoration-color:currentColor}
ul.jobs li.job.co-job .t{margin-top:0}
ul.jobs li.job .meta{display:flex;gap:7px;flex-wrap:wrap;margin-top:11px;font-size:12px;
 color:var(--muted);align-items:center}
ul.jobs li.job .meta span{background:var(--card-2);border:1px solid var(--line);border-radius:6px;
 padding:3px 8px;white-space:nowrap}
ul.jobs li.job .meta .sal{color:var(--pine);border-color:color-mix(in srgb,var(--pine) 35%,transparent);
 background:color-mix(in srgb,var(--pine) 12%,transparent);font-weight:500}
ul.jobs li.job .meta .new{color:var(--accent-ink);border-color:color-mix(in srgb,var(--accent) 42%,transparent);
 background:color-mix(in srgb,var(--accent) 16%,transparent);font-weight:600;font-family:"IBM Plex Mono",monospace}
ul.jobs li.job .meta .tag{font-family:"IBM Plex Mono",monospace;font-size:11px;font-weight:600;
 text-transform:uppercase;letter-spacing:.04em;padding:3px 8px;border-radius:6px;color:#fff;border:0}
ul.jobs li.job .meta .tag.eng{background:var(--tag-eng)}
ul.jobs li.job .meta .tag.data{background:var(--tag-data)}
ul.jobs li.job .meta .tag.product{background:var(--tag-product)}
ul.jobs li.job .meta .tag.design{background:var(--tag-design)}
ul.jobs li.job .meta .tag.tech-adjacent{background:var(--tag-adj)}
ul.jobs li.job .meta .tag.devops{background:var(--tag-devops)}
ul.jobs li.job .meta .tag.cybersecurite{background:var(--tag-cyber)}
ul.jobs li.job .meta .tag.architecte{background:var(--tag-architecte)}
ul.jobs li.job .meta .tag.qa{background:var(--tag-qa)}
ul.jobs li.job .meta .remote{color:#fff;background:var(--remote);border-color:var(--remote);
 font-weight:600;font-family:"IBM Plex Mono",monospace;letter-spacing:.01em;text-transform:lowercase}
/* city facet hero — a real Wikimedia Commons photo of the city (city_images.py)
   when we have one; a designed gradient + abstract skyline otherwise */
.city-hero{position:relative;overflow:hidden;border-radius:16px;margin:14px 0 18px;
 padding:28px 22px 22px;min-height:104px;display:flex;align-items:flex-end;
 background:linear-gradient(175deg,color-mix(in srgb,var(--brand) 32%,var(--bg)) 0%,var(--bg) 100%);
 border:1px solid var(--line)}
.city-hero .skyline{position:absolute;inset:0;width:100%;height:100%;
 filter:hue-rotate(var(--hue,0deg));opacity:.55}
.city-hero .skyline rect,.city-hero .skyline circle{fill:var(--brand-ink)}
.city-hero-text{position:relative;z-index:1}
.city-hero .eyebrow{display:block;font-family:"IBM Plex Mono",monospace;font-size:11px;
 letter-spacing:.08em;text-transform:uppercase;color:var(--brand-ink);margin:0 0 4px;font-weight:600}
.city-hero h1{margin:0}
.city-hero.has-photo{min-height:220px;padding:22px;background-size:cover;background-position:center;border:0}
.city-hero-scrim{position:absolute;inset:0;
 background:linear-gradient(180deg,rgba(16,28,38,.12) 0%,rgba(16,28,38,.78) 100%)}
.city-hero.has-photo .eyebrow{color:#fff;opacity:.85}
.city-hero.has-photo h1{color:#fff}
.city-hero-credit{position:absolute;z-index:1;right:12px;bottom:8px;font-size:10.5px;
 color:rgba(255,255,255,.8)}
.city-hero-credit:hover{color:#fff}
footer{margin-top:40px;padding-top:20px;border-top:1px solid var(--line);color:var(--muted);font-size:12.5px}
footer .social{display:flex;gap:10px;margin:14px 0 0}
footer .social a{display:inline-flex;align-items:center;justify-content:center;width:30px;height:30px;
 border:1px solid var(--line);border-radius:8px;color:var(--muted);background:var(--card)}
footer .social a:hover{color:var(--brand-ink);border-color:var(--brand);text-decoration:none}
footer .social svg{width:15px;height:15px;fill:currentColor}
/* company page */
.cover{height:150px;border-radius:14px;background:var(--card-2) center/cover no-repeat;
 border:1px solid var(--line);margin:8px 0 12px}
.cover.cover-fallback{background:
   repeating-linear-gradient(135deg, color-mix(in srgb,var(--brand-ink) 7%,transparent) 0 2px, transparent 2px 16px),
   linear-gradient(175deg, var(--card-2) 0%, var(--bg) 100%)}
.cohead{display:flex;gap:15px;align-items:flex-end;padding:0 4px}
.cohead .lg{width:74px;height:74px;border-radius:16px;background:#fff;border:1px solid var(--line);
 object-fit:contain;padding:7px;box-shadow:var(--shadow);flex:none}
.cover + .cohead .lg{margin-top:-56px}
.cohead .lg.ph{display:flex;align-items:center;justify-content:center;font-family:"Bricolage Grotesque",sans-serif;
 font-weight:700;font-size:30px;color:var(--brand-ink);background:var(--card)}
.cohead h1{margin:0 0 3px}
.lead{font-size:15.5px;line-height:1.6;margin:16px 4px 4px}.lead a{color:inherit;text-decoration-color:var(--brand)}
.badges{display:flex;flex-wrap:wrap;gap:6px;margin:14px 0 20px}
.badges span{font-size:11.5px;background:color-mix(in srgb,var(--brand) 16%,transparent);color:var(--brand-ink);
 border:1px solid color-mix(in srgb,var(--brand) 34%,transparent);border-radius:999px;padding:3px 9px}
.badges span.eco{background:color-mix(in srgb,var(--pine) 14%,transparent);color:var(--pine);
 border-color:color-mix(in srgb,var(--pine) 34%,transparent)}
dl.facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px 18px;margin:0}
dl.facts div{margin:0}
dl.facts dt{font-size:11px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted)}
dl.facts dd{margin:2px 0 0;font-size:14px;font-weight:500}
.social{display:flex;flex-wrap:wrap;gap:7px;margin:12px 0 0}
.social a{font-size:12px;background:var(--card-2);border:1px solid var(--line);border-radius:8px;padding:5px 10px}
.spark{display:flex;align-items:flex-end;gap:3px;height:44px;margin:8px 0 4px}
.spark i{flex:1;background:var(--brand);border-radius:2px 2px 0 0;min-height:2px;opacity:.75}
.spark i.now{background:var(--accent);opacity:1}
.mini{display:flex;flex-wrap:wrap;gap:7px;margin:6px 0 0}
.mini a,.mini span{font-size:12.5px;background:var(--card-2);border:1px solid var(--line);border-radius:8px;
 padding:4px 9px;color:var(--brand-ink)}
.mini .chip-filter{font:inherit;font-size:12.5px;color:var(--brand-ink);background:var(--card-2);
 border:1px solid var(--line);border-radius:8px;padding:4px 9px;cursor:pointer}
.mini .chip-filter:hover{border-color:var(--brand)}
.mini .chip-filter[aria-pressed=true]{background:var(--brand-ink);color:#fff;border-color:var(--brand-ink)}
.filter-status{display:flex;align-items:center;gap:6px}
.filter-status button{font:inherit;font-size:12.5px;color:var(--muted);background:none;
 border:1px solid var(--line);border-radius:8px;padding:3px 9px;cursor:pointer}
.filter-status button:hover{border-color:var(--accent);color:var(--ink)}
li.job[hidden]{display:none}
/* audience-notice bar (Umami is cookieless — informational, not a consent gate) */
#cookie-notice[hidden]{display:none}
#cookie-notice{position:fixed;left:12px;right:12px;bottom:12px;max-width:560px;margin:0 auto;
 background:var(--card);border:1px solid var(--line);border-radius:12px;
 box-shadow:0 12px 34px -12px rgba(22,48,63,.32);padding:11px 14px;display:flex;gap:12px;
 align-items:center;font-size:12.5px;color:var(--muted);z-index:60}
#cookie-notice p{margin:0}
#cookie-notice a{color:var(--brand-ink)}
#cookie-notice button{flex:none;font:inherit;font-weight:600;border:1px solid var(--line);
 background:var(--card-2);color:var(--ink);border-radius:8px;padding:6px 13px;cursor:pointer}
#cookie-notice button:hover{border-color:var(--brand)}
/* legal pages */
.legal{max-width:680px}
.legal h2{font-family:"Bricolage Grotesque",sans-serif;font-size:16px;margin:28px 0 8px}
.legal p,.legal li{font-size:14px;line-height:1.65;color:var(--ink)}
.legal ul{margin:6px 0 13px;padding-left:20px}
.legal li{margin:0 0 5px}
.legal a{color:var(--brand-ink);text-decoration:underline}
.legal code{font:500 12.5px/1 "IBM Plex Mono",ui-monospace,monospace;background:var(--card-2);
 border:1px solid var(--line);border-radius:5px;padding:1px 5px}
.legal .upd{color:var(--muted);font-size:12.5px;margin:0 0 4px}
.legal .note{background:var(--card-2);border:1px solid var(--line);border-radius:10px;
 padding:12px 14px;font-size:13px;color:var(--muted);margin:16px 0}
/* dashboard */
.kpi-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(128px,1fr));gap:10px;margin:16px 0 8px}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:13px;padding:14px 15px;box-shadow:var(--shadow)}
.kpi b{display:block;font-family:"Bricolage Grotesque",sans-serif;font-weight:700;font-size:25px;
 color:var(--brand-ink);line-height:1.15}
.kpi span{display:block;font-size:11.5px;color:var(--muted);margin-top:3px}
/* facet pages: editorial layer above the job list */
.ed-lead p{margin:0;font-size:14.5px;line-height:1.7}
.ed-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:12px;margin:0 0 20px}
.ed-grid .card{margin:0}
.ed-block h2{font-size:14.5px;margin:0 0 10px;text-wrap:balance}
.ed-table{width:100%;border-collapse:collapse;font-size:13px}
.ed-table th{text-align:left;font-weight:500;font-size:11.5px;color:var(--muted);padding:0 0 5px}
.ed-table td{padding:5px 0;border-top:1px solid var(--line)}
.ed-table th:last-child,.ed-table td:last-child{text-align:right;
 font:500 12px "IBM Plex Mono",ui-monospace,monospace;color:var(--muted)}
.ed-big{font-family:"Bricolage Grotesque",sans-serif;font-weight:700;font-size:24px;
 color:var(--pine);margin:0;line-height:1.2}
.ed-note{font-size:12.5px;color:var(--muted);margin:6px 0 0}
.ed-note b{color:var(--ink)}
.list-title{font-size:18px;margin:30px 0 12px}
.faq{margin:30px 0 8px}
.faq h2{font-size:18px;margin:0 0 4px}
.faq h3{font-family:"Bricolage Grotesque",sans-serif;font-size:15px;margin:18px 0 6px;text-wrap:balance}
.faq p{margin:0;font-size:14px;line-height:1.65}
.faq p.ed-note{margin-top:16px;font-size:12.5px}
.faq a{color:var(--brand-ink)}
"""


def shell(*, title, description, canonical, head_extra="", body, body_class=""):
    return """<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<meta name="description" content="{desc}">
<link rel="canonical" href="{canon}">
<meta property="og:type" content="website">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{desc}">
<meta property="og:url" content="{canon}">
<meta name="twitter:card" content="summary">
<link rel="alternate" type="application/rss+xml" title="sudtechjobs — dernières offres" href="{feed}">
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<link rel="icon" type="image/png" sizes="96x96" href="/favicon-96.png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:opsz,wght@12..96,600;12..96,700&family=Hanken+Grotesk:wght@400;500;600&family=IBM+Plex+Mono:wght@400;500&display=swap">
<script defer src="https://cloud.umami.is/script.js" data-website-id="b11bf5e9-a867-4c49-8dc5-b1a7b4cc6eb6"></script>
<style>{css}</style>
{head_extra}
</head>
<body class="{body_class}">
<div class="wrap">
<header>
  <a class="brandline" href="{home}">
    <svg viewBox="0 0 64 64" fill="none" aria-hidden="true">
      <rect x="5" y="8" width="42" height="34" rx="8" fill="var(--brand)" stroke="var(--ink)" stroke-width="3.5"/>
      <path d="M22 42v6M14 50h16" stroke="var(--ink)" stroke-width="3.5" stroke-linecap="round"/>
      <circle cx="20" cy="24" r="2.6" fill="var(--ink)"/><circle cx="32" cy="24" r="2.6" fill="var(--ink)"/>
      <path d="M20 31c2.4 2.6 7.6 2.6 10 0" stroke="var(--ink)" stroke-width="3" stroke-linecap="round"/>
      <circle cx="44" cy="40" r="12" fill="var(--wash)" stroke="var(--accent)" stroke-width="4.5"/>
      <path d="M53 49l7 7" stroke="var(--accent)" stroke-width="5" stroke-linecap="round"/>
    </svg>
    <span class="wm">sudtechjobs<i>.</i></span>
    <span class="rb">RÉGION · PACA</span>
  </a>
</header>
{body}
<footer>
  <a href="{home}">Toutes les offres</a> ·
  <a href="{hub}">Parcourir par ville &amp; techno</a> ·
  <a href="{companies}">Entreprises</a> ·
  <a href="{dashboard}">Chiffres clés</a> ·
  job board tech du sud de la France
  <br><br>Une offre à ajouter, une remarque, ou juste envie de papoter du Sud&nbsp;?
  Écrivez-moi, ça fait toujours plaisir 🫰
  <a href="mailto:hello@sudtechjobs.com">✉️ hello@sudtechjobs.com</a>
  <br><br><a href="/a-propos.html">À propos</a> ·
  <a href="/methodologie.html">Méthodologie</a> ·
  <a href="/mentions-legales.html">Mentions légales</a> ·
  <a href="/cgu.html">CGU</a> ·
  <a href="/confidentialite.html">Confidentialité</a>
  <div class="social">
    <a href="/feed.xml" title="Fil RSS des offres" aria-label="Fil RSS des offres">
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M19.199 24C19.199 13.467 10.533 4.8 0 4.8V0c13.165 0 24 10.835 24 24h-4.801zM3.291 17.415a3.294 3.294 0 100 6.588 3.294 3.294 0 000-6.588zM15.909 24h-4.665c0-6.169-5.075-11.244-11.244-11.244V8.09c8.727 0 15.909 7.184 15.909 15.91z"/></svg>
    </a>
    <a href="https://www.linkedin.com/company/sudtechjobs/" target="_blank" rel="noopener" title="sudtechjobs sur LinkedIn" aria-label="sudtechjobs sur LinkedIn">
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20.447 20.452h-3.554v-5.569c0-1.328-.027-3.037-1.852-3.037-1.853 0-2.136 1.445-2.136 2.939v5.667H9.351V9h3.414v1.561h.046c.477-.9 1.637-1.85 3.37-1.85 3.601 0 4.267 2.37 4.267 5.455v6.286zM5.337 7.433a2.062 2.062 0 01-2.063-2.065 2.064 2.064 0 112.063 2.065zm1.782 13.019H3.555V9h3.564v11.452zM22.225 0H1.771C.792 0 0 .774 0 1.729v20.542C0 23.227.792 24 1.771 24h20.451C23.2 24 24 23.227 24 22.271V1.729C24 .774 23.2 0 22.222 0h.003z"/></svg>
    </a>
  </div>
</footer>
</div>
<div id="cookie-notice" hidden>
  <p>Mesure d’audience sans cookie ni donnée personnelle (Umami).
  <a href="/confidentialite.html">En savoir plus</a>.</p>
  <button type="button" id="cookie-ok">OK</button>
</div>
<script>
(function(){{try{{
  var k="sjt-notice-ok";if(localStorage.getItem(k))return;
  var n=document.getElementById("cookie-notice");if(!n)return;n.hidden=false;
  document.getElementById("cookie-ok").addEventListener("click",function(){{
    n.hidden=true;try{{localStorage.setItem(k,"1")}}catch(e){{}}
  }});
}}catch(e){{}}}})();
</script>
</body>
</html>""".format(
        title=esc(title), desc=esc(description), canon=esc(canonical),
        css=CSS, head_extra=head_extra, body=body, body_class=esc(body_class),
        home=SITE_URL + "/", hub=SITE_URL + "/emploi/",
        companies=SITE_URL + "/entreprise/", feed=SITE_URL + "/feed.xml",
        dashboard=SITE_URL + "/dashboard.html",
    )


def jsonld(obj):
    return ('<script type="application/ld+json">'
            + json.dumps(obj, ensure_ascii=False) + "</script>")


# --------------------------------------------------------------------------- #
#  offer pages                                                                #
# --------------------------------------------------------------------------- #
def render_offer(j, similar, same_company=None):
    slug = j["_slug"]
    canonical = "%s/offre/%s.html" % (SITE_URL, slug)
    city = j.get("city") or ""
    is_remote = city == "Remote" or (j.get("remote") or "") in REMOTE_FULL
    posted = j.get("published_at") or j.get("first_seen") or ""
    # apply button: there is always a destination — `apply_url` (the real ATS
    # deep link, when the WTTJ enrichment resolved one) or, failing that, the
    # `url` (the WTTJ posting, which has its own "Postuler" flow). The label is
    # derived from the destination host, not the noisy `ats` field.
    apply_href = retag_apply_url(j.get("apply_url") or j.get("url") or "")
    dest_label = apply_dest_label(apply_href)
    # Umami tracks clicks on `data-umami-event` elements by itself, so the
    # outbound apply links need no JS; `where` tells the card from the bar.
    track_attrs = (
        'data-umami-event="apply_click" data-umami-event-company="%s" '
        'data-umami-event-title="%s" data-umami-event-category="%s" '
        'data-umami-event-dest="%s"' % (
            esc((j.get("company") or "")[:80]), esc((j.get("title") or "")[:120]),
            esc(j.get("category") or ""), esc(dest_label or "")))
    apply_btn = (
        '<a class="apply" href="%s" target="_blank" rel="nofollow noopener" %s '
        'data-umami-event-where="card">Postuler%s</a>' % (
            esc(apply_href), track_attrs,
            " sur " + esc(dest_label) if dest_label else "")
    ) if apply_href else ""
    # mobile floating bar: the in-card apply button scrolls out of view fast
    # on a long description, so mirror it in a bar pinned to the viewport.
    apply_bar_html = ""
    if apply_href:
        apply_bar_html = (
            '<div class="apply-bar"><span class="t">%s — %s</span>'
            '<a class="apply" href="%s" target="_blank" rel="nofollow noopener" %s '
            'data-umami-event-where="bar">Postuler</a></div>'
            % (esc(j.get("title")), esc(j.get("company")), esc(apply_href), track_attrs))

    posted_h = ""
    try:
        posted_h = datetime.fromisoformat(
            posted.replace("Z", "+00:00")).strftime("%d/%m/%Y") if posted else ""
    except ValueError:
        posted_h = ""
    bits = [b for b in [
        None if is_remote else city,
        "télétravail" if is_remote else (j.get("remote_detail") or None),
        j.get("contract"),
        j.get("experience"),
        ("publiée le " + posted_h) if posted_h else None,
    ] if b]
    krow = "".join('<span>%s</span>' % esc(b) for b in bits)
    if j.get("salary"):
        krow += '<span class="sal">%s</span>' % esc(j["salary"])

    stack = j.get("stack") or []
    stack_html = ""
    if stack:
        stack_html = '<div class="stack">%s</div>' % "".join(
            "<b>%s</b>" % esc(s) for s in stack[:16])

    body_txt = j.get("description") or j.get("description_excerpt") or ""
    desc_html = text_to_html(body_txt) or (
        "<p>Offre publiée par %s%s.%s</p>" % (
            esc(j.get("company")),
            " à " + esc(city) if city and not is_remote else "",
            " Consultez l'annonce complète et postulez via le bouton ci-dessus."
            if apply_btn else ""))
    profile_html = ""
    if j.get("profile_excerpt"):
        profile_html = ('<h2>Profil recherché</h2>\n<div class="desc">%s</div>'
                         % text_to_html(j["profile_excerpt"]))
    benefits_html = ""
    if j.get("benefits_preview"):
        benefits_html = '<h2>Avantages</h2>\n<div class="desc"><ul>%s</ul></div>' % "".join(
            "<li>%s</li>" % esc(b) for b in j["benefits_preview"])

    # ---- "À propos de {company}" — a short company blurb + key facts, reusing
    # the WTTJ profile we already carry for the company page (≈75% of companies).
    about_html = _company_about_html(j.get("_company"), j.get("company") or "")
    co_teaser_html = _company_teaser_html(j.get("_company"))

    cat = j.get("category")
    cat_label = CATS.get(cat, (cat, cat))[0]
    # email alert prompt: opens the home page's alert dialog (`#alerte`)
    # pre-filtered on this offer's métier + ville
    alert_q = [("cat", cat)] if cat else []
    if is_remote:
        alert_q.append(("remote", "1"))
    elif city:
        alert_q.append(("city", city))
    alert_scope = (cat_label or "tech") + (
        " en télétravail" if is_remote else (" à " + city if city else ""))
    alert_html = (
        '<div class="card alert-box"><p><b>🔔 Pas tout à fait ça ?</b> '
        "Reçois par email les nouvelles offres %s dès qu'elles sortent.</p>"
        '<a class="apply" href="/?%s#alerte" data-umami-event="alert_link">'
        "Créer l'alerte</a></div>" % (esc(alert_scope), esc(urlencode(alert_q))))
    facet_link = ""
    fslug = j.get("_facet_slug")
    if fslug:
        has_city = fslug != slugify(cat or "")
        where = (" à " + esc(city)) if (has_city and not is_remote and city) else " en PACA"
        facet_link = '<p><a href="../emploi/%s.html">→ Toutes les offres %s%s</a></p>' % (
            fslug, esc(cat_label), where)

    def _job_list(items):
        return "<ul class=\"jobs\">%s</ul>" % "".join(
            '<li><a href="%s.html"><span class="t">%s</span>'
            '<span class="co">%s%s</span></a></li>' % (
                s["_slug"], esc(s["title"]), esc(s.get("company")),
                " · " + esc(s.get("city")) if s.get("city") else "")
            for s in items)

    sim_html = ""
    if similar:
        sim_html = "<h2>Offres similaires</h2>\n" + _job_list(similar)
    cslug = j.get("_company_slug")
    co_link = ('<a href="../entreprise/%s.html">%s</a>' % (cslug, esc(j.get("company")))) \
        if cslug else esc(j.get("company"))
    if same_company:
        sim_html += "\n<h2>Autres offres chez %s</h2>\n%s" % (co_link, _job_list(same_company))
    if cslug:
        sim_html += ('\n<p><a href="../entreprise/%s.html">→ Fiche entreprise %s : '
                     "toutes ses offres, sa stack, ses chiffres</a></p>"
                     % (cslug, esc(j.get("company"))))

    meta_desc = (j.get("description_excerpt") or body_txt or
                 "%s chez %s" % (j.get("title"), j.get("company")))
    meta_desc = re.sub(r"\s+", " ", meta_desc).strip()[:180]

    # ---- JobPosting JSON-LD -------------------------------------------------
    org = {"@type": "Organization", "name": j.get("company") or "—"}
    if j.get("careers_url"):
        org["sameAs"] = j["careers_url"]
    if j.get("logo"):
        org["logo"] = abs_url(j["logo"])

    ld = {
        "@context": "https://schema.org/",
        "@type": "JobPosting",
        "title": j.get("title") or "",
        "description": desc_html,
        "hiringOrganization": org,
        "url": canonical,
        "directApply": False,
        # Google for Jobs: `identifier` is recommended and helps it dedupe the
        # same posting seen through several aggregators.
        "identifier": {
            "@type": "PropertyValue",
            "name": j.get("company") or "sudtechjobs",
            "value": j.get("id") or slug,
        },
    }
    # `datePosted` is REQUIRED. Prefer our own first-seen date over the source's
    # `published_at`: WTTJ frequently re-publishes with a months-old date, which
    # makes a live listing look stale and drags `validThrough` into the past, so
    # Google for Jobs drops it. Clamp so datePosted is never in the future.
    now_d = datetime.now(timezone.utc).date()

    def _as_date(s):
        try:
            return datetime.fromisoformat(
                (s or "").replace("Z", "+00:00")).date()
        except ValueError:
            return None

    dp_date = (_as_date(j.get("first_seen"))
               or _as_date(j.get("published_at")) or now_d)
    if dp_date > now_d:
        dp_date = now_d
    ld["datePosted"] = dp_date.isoformat()
    # A `validThrough` in the past signals a closed posting. This offer is still
    # in the feed, so keep the window open.
    vt_date = dp_date + timedelta(days=VALID_DAYS)
    if vt_date <= now_d:
        vt_date = now_d + timedelta(days=30)
    ld["validThrough"] = vt_date.isoformat()
    et = emp_type(j.get("contract"))
    if et:
        ld["employmentType"] = et
    if is_remote:
        ld["jobLocationType"] = "TELECOMMUTE"
        ld["applicantLocationRequirements"] = {"@type": "Country", "name": "France"}
    if city and city != "Remote":
        ld["jobLocation"] = {
            "@type": "Place",
            "address": {
                "@type": "PostalAddress",
                "addressLocality": city,
                "addressRegion": "Provence-Alpes-Côte d'Azur",
                "addressCountry": "FR",
            },
        }
    elif not is_remote:
        # REQUIRED unless the role is TELECOMMUTE: fall back to a region-level
        # place so the posting still validates when we have no precise city.
        ld["jobLocation"] = {
            "@type": "Place",
            "address": {
                "@type": "PostalAddress",
                "addressRegion": "Provence-Alpes-Côte d'Azur",
                "addressCountry": "FR",
            },
        }
    sal = parse_salary(j.get("salary"))
    if sal:
        qv = {"@type": "QuantitativeValue"}
        qv.update(sal)
        ld["baseSalary"] = {"@type": "MonetaryAmount", "currency": "EUR", "value": qv}

    crumbs = {
        "@context": "https://schema.org/",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Accueil", "item": SITE_URL + "/"},
            {"@type": "ListItem", "position": 2, "name": "Offres " + (cat_label or "tech"),
             "item": "%s/emploi/%s.html" % (SITE_URL, slugify(cat or "tech"))},
            {"@type": "ListItem", "position": 3, "name": j.get("title") or "", "item": canonical},
        ],
    }

    logo_html = _logo_html(j.get("logo"), j.get("company"), "logo")
    # cover banner, as on the company page: the company's WTTJ cover photo when
    # we have one, else the same neutral textured fallback
    cover_img = ((j.get("_company") or {}).get("profile") or {}).get("cover_image")
    cover_html = ('<div class="cover" style="background-image:url(%s)"></div>' % esc(cover_img)
                  if cover_img else '<div class="cover cover-fallback"></div>')

    body = """
<nav class="bc"><a href="{home}">Accueil</a> › <a href="../emploi/{catslug}.html">{catlabel}</a> › {title}</nav>
{cover}
<div class="offer-head">
  {logo}
  <div class="txt">
    <h1>{title}</h1>
    <p class="sub">{company}{cityline}</p>
  </div>
</div>
<div class="card offer-meta">
  <div class="k">{krow}</div>
  {stack}
  {co_teaser}
  {apply_btn}
</div>
<div class="desc">{desc}</div>
{profile}
{benefits}
{about}
{alert}
{facet_link}
{similar}
{apply_bar}
""".format(
        home=SITE_URL + "/", catslug=slugify(cat or "tech"), catlabel=esc(cat_label),
        title=esc(j.get("title")), company=co_link, logo=logo_html, cover=cover_html,
        cityline=(" — télétravail" if is_remote else (" — " + esc(city) if city else "")),
        krow=krow, stack=stack_html, co_teaser=co_teaser_html, apply_btn=apply_btn,
        desc=desc_html, profile=profile_html, benefits=benefits_html,
        about=about_html, facet_link=facet_link, similar=sim_html,
        apply_bar=apply_bar_html, alert=alert_html,
    )
    head_extra = jsonld(ld) + "\n" + jsonld(crumbs)
    return shell(
        title="%s — %s%s | sudtechjobs" % (
            j.get("title"), j.get("company"),
            ", " + city if city and city != "Remote" else ""),
        description=meta_desc, canonical=canonical, head_extra=head_extra, body=body,
        body_class="has-apply-bar" if apply_href else "",
    )


def render_tombstone(slug, e, crec=None):
    """Page kept at a vanished offer's URL: no JobPosting markup, `noindex`, and a
    redirect to the matching facet list. Google for Jobs then drops the closed
    posting; a human arriving from a stale Google result still lands somewhere
    useful instead of a 404. `crec` (the hiring company's record, when main()
    can resolve one) adds a short "À propos" blurb so the page isn't just a
    bare "gone" notice for the few seconds before the redirect fires."""
    canonical = "%s/offre/%s.html" % (SITE_URL, slug)
    cat = e.get("category")
    cat_label = CATS.get(cat, (cat, cat))[0] if cat else "tech"
    # point at the broad métier facet (always built, threshold 1) rather than the
    # métier×ville one, which can fall below MIN_FACET and 404 months from now.
    facet = slugify(cat) if cat else None
    dest = ("%s/emploi/%s.html" % (SITE_URL, facet)) if facet else (SITE_URL + "/emploi/")
    title = e.get("title") or "Cette offre"
    company = e.get("company") or ""
    about_html = _company_about_html(crec, company)
    body = """
<nav class="bc"><a href="{home}">Accueil</a> › <a href="{hub}">Emplois</a> › offre expirée</nav>
<h1>Offre pourvue ou expirée</h1>
<p class="sub">«&nbsp;{title}&nbsp;»{co} n'est plus en ligne.</p>
<div class="card">
  <p>Cette annonce a été retirée du board&nbsp;: la source ne la diffuse plus,
  elle a sans doute été pourvue.</p>
  <p><a class="apply" href="{dest}">Voir les offres {catlabel} toujours ouvertes →</a></p>
</div>
{about}
<p class="sub">Redirection automatique dans quelques secondes…</p>
<script>setTimeout(function(){{location.replace({dest_js})}},5000)</script>
""".format(
        home=SITE_URL + "/", hub=SITE_URL + "/emploi/",
        title=esc(title), co=(" chez " + esc(company)) if company else "",
        dest=esc(dest), dest_js=json.dumps(dest), catlabel=esc(cat_label),
        about=about_html,
    )
    head_extra = ('<meta name="robots" content="noindex, follow">\n'
                  '<meta http-equiv="refresh" content="5; url=%s">' % esc(dest))
    return shell(title="Offre expirée | sudtechjobs",
                 description="Cette offre n'est plus disponible.",
                 canonical=canonical, head_extra=head_extra, body=body)


# --------------------------------------------------------------------------- #
#  facet (list) pages                                                         #
# --------------------------------------------------------------------------- #
def _job_meta_html(j):
    """meta pills shared by job_li and the company page's own job list:
    métier tag, "new" badge, remote, contract, experience, salary."""
    cat = j.get("category") or ""
    cat_label = CATS.get(cat, (cat,))[0] if cat else ""
    rem = j.get("remote_detail") or (
        j.get("remote") if j.get("remote") and "sur site" not in (j.get("remote") or "").lower() else "")
    if rem == "remote":
        rem = "full remote"
    if rem and "ponctuel" in rem.lower():
        rem = ""
    exp = j.get("experience") or ""
    exp_txt = ("%s d'expérience" % exp) if "ans" in exp else exp
    meta = []
    if cat_label:
        meta.append('<span class="tag %s">%s</span>' % (esc(cat), esc(cat_label)))
    if j.get("is_new"):
        meta.append('<span class="new">✨ nouveau</span>')
    if rem:
        meta.append('<span class="remote">%s</span>' % esc(rem))
    if j.get("contract"):
        meta.append("<span>%s</span>" % esc(j["contract"]))
    if exp_txt:
        meta.append("<span>%s</span>" % esc(exp_txt))
    if j.get("salary"):
        meta.append('<span class="sal">%s</span>' % esc(j["salary"]))
    return "".join(meta)


def _job_stack_html(j):
    stack = (j.get("stack") or [])[:10]
    if not stack:
        return ""
    return '<div class="stack">%s</div>' % "".join("<b>%s</b>" % esc(s) for s in stack)


def job_li(j):
    """rich job card for facet pages — same anatomy as the homepage's card:
    logo, title, company + city, stack chips, meta pills."""
    logo_html = _logo_html(j.get("logo"), j.get("company"), "logo")
    co_slug = j.get("_company_slug") or slugify(j.get("company"))
    city = j.get("city")
    city_html = (" · %s" % esc(city)) if city and city != "Remote" else ""
    return (
        '<li class="job"><div class="head">{logo}'
        '<div class="info"><div class="t"><a href="../offre/{slug}.html">{title}</a></div>'
        '<div class="co"><b><a href="../entreprise/{coslug}.html">{co}</a></b>{city}</div>'
        '</div></div>{stack}<div class="meta">{meta}</div></li>'
    ).format(
        logo=logo_html, slug=j["_slug"], title=esc(j.get("title")),
        coslug=esc(co_slug), co=esc(j.get("company")), city=city_html,
        stack=_job_stack_html(j), meta=_job_meta_html(j),
    )


# hash-based hue so repeat visits/pages give the same city the same tint
def _hue_seed(s):
    return int(hashlib.sha1((s or "").encode()).hexdigest(), 16) % 360


def _city_hero(city, image=None):
    if image and image.get("url"):
        credit = ('<a class="city-hero-credit" href="%s" target="_blank" rel="nofollow noopener">'
                  "Photo : Wikimedia Commons</a>") % esc(image["commons_url"]) if image.get("commons_url") else ""
        return """<div class="city-hero has-photo" style="background-image:url({url})">
  <div class="city-hero-scrim"></div>
  <div class="city-hero-text">
    <span class="eyebrow">PACA · Sud de la France</span>
    <h1>Emplois tech à {city}</h1>
  </div>
  {credit}
</div>""".format(url=esc(image["url"]), city=esc(city), credit=credit)

    buildings = [22, 40, 30, 54, 26, 46, 34, 20, 42, 28]
    x = 6
    bars = []
    for i, h in enumerate(buildings):
        w = 26
        bars.append('<rect x="%d" y="%d" width="%d" height="%d" rx="2"></rect>'
                     % (x, 90 - h, w, h))
        x += w + 8
    return """<div class="city-hero" style="--hue:{hue}deg">
  <svg class="skyline" viewBox="0 0 {vw} 90" preserveAspectRatio="none" aria-hidden="true">{bars}</svg>
  <div class="city-hero-text">
    <span class="eyebrow">PACA · Sud de la France</span>
    <h1>Emplois tech à {city}</h1>
  </div>
</div>""".format(hue=_hue_seed(city), vw=x, bars="".join(bars), city=esc(city))


def _load_history():
    if not os.path.exists(HISTORY_PATH):
        return []
    rows = []
    with open(HISTORY_PATH, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    rows.sort(key=lambda r: r["date"])
    return rows


def _city_evolution(city, n_now, history):
    """'+12 offres (+18 %) sur 30 jours' style lines, from the daily by_city
    snapshots in history.jsonl. Tries 90j then 30j and only renders a window
    that actually has a same-or-earlier snapshot to compare against — the
    tracker only started recently, so on a young city page (or early on,
    site-wide) neither window may be available yet; it fills in on its own
    as history.jsonl accumulates, no code change needed."""
    if not history:
        return []
    today = datetime.strptime(history[-1]["date"], "%Y-%m-%d").date()
    lines = []
    for days in (90, 30):
        target = (today - timedelta(days=days)).isoformat()
        past_rows = [r for r in history if r["date"] <= target]
        if not past_rows:
            continue
        past = past_rows[-1]
        past_n = past.get("by_city", {}).get(city)
        if past_n is None:
            continue
        actual_days = (today - datetime.strptime(past["date"], "%Y-%m-%d").date()).days
        delta = n_now - past_n
        if past_n:
            pct = " (%s%d %%)" % ("+" if delta >= 0 else "", round(100 * delta / past_n))
        else:
            pct = ""
        cls = "" if delta >= 0 else ' class="down"'
        lines.append('<p class="evo">Évolution sur %d jours : <b%s>%s%d offre%s</b>%s '
                     "(%d → %d)</p>" % (
                         actual_days, cls, "+" if delta >= 0 else "", delta,
                         "s" if abs(delta) > 1 else "", pct, past_n, n_now))
        break  # one window is enough — the longest one actually available
    return lines


def _city_stats_block(city, jobs, generated, history):
    """KPI strip for a /emploi/<ville>.html page (offers, companies, new this
    week, remote share, median salary) + how the market has moved recently.
    The breakdowns (métiers, technos, recruteurs, salaires) are the shared
    editorial blocks from _facet_editorial."""
    n = len(jobs)
    if not n:
        return ""
    company_counts = Counter(j.get("company") for j in jobs if j.get("company"))
    remote_n = sum(1 for j in jobs if j.get("city") == "Remote"
                   or (j.get("remote_detail") or "") in ("full remote", "hybride"))
    # a real 7-day count, not job.is_new (that flag's window is 10 days —
    # fine for the "New" badge on a job card, but "cette semaine" below
    # should mean an actual week, like the dashboard's new_7d already does.
    now = datetime.now(timezone.utc)
    new_n = sum(1 for j in jobs
               if (dt := _parse_iso(j.get("first_seen"))) and (now - dt).days <= 7)

    try:
        gen_date = datetime.strptime(generated, "%Y-%m-%d")
        month_label = "%s %d" % (MOIS_FR[gen_date.month - 1], gen_date.year)
    except ValueError:
        month_label = ""

    headline = ['<h2 class="stats-title">%s en chiffres</h2>' % esc(city)]
    if month_label:
        headline.append('<p class="sub">Marché tech · %s</p>' % esc(month_label))

    def kpi(value, label):
        return '<div class="kpi"><b>%s</b><span>%s</span></div>' % (esc(str(value)), esc(label))

    kpis = [kpi(n, "offre%s active%s" % (("s", "s") if n > 1 else ("", "")))]
    if company_counts:
        nc = len(company_counts)
        kpis.append(kpi(nc, "entreprise%s" % ("s" if nc > 1 else "")))
    if new_n:
        kpis.append(kpi(new_n, "nouvelle%s offre%s cette semaine" % (
            ("s", "s") if new_n > 1 else ("", ""))))
    if remote_n:
        kpis.append(kpi("%d %%" % round(100 * remote_n / n), "hybride ou remote"))
    sal_all = [_parse_salary_eur(j.get("salary")) for j in jobs]
    sal_all = [(lo + hi) / 2 for p in sal_all if p for lo, hi in [p]]
    if len(sal_all) >= MIN_SAMPLE:
        kpis.append(kpi(_fmt_keur(statistics.median(sal_all)), "salaire médian brut/an"))
    headline.append('<div class="kpi-grid">%s</div>' % "".join(kpis))

    headline.extend(_city_evolution(city, n, history))

    return '<div class="card city-stats">%s</div>' % "\n".join(headline)


# how a métier reads inside a sentence ("Les offres concernent principalement
# le développement logiciel, la data / IA et le DevOps / SRE.")
CAT_PHRASE = {
    "eng": "le développement logiciel", "devops": "le DevOps / SRE",
    "cybersecurite": "la cybersécurité", "architecte": "l’architecture SI",
    "qa": "la QA et le test", "data": "la data / IA", "product": "le product management",
    "design": "le design produit / UX", "tech-adjacent": "l’IT et le support",
}


def _fr_join(items):
    items = list(items)
    if len(items) <= 1:
        return "".join(items)
    return "%s et %s" % (", ".join(items[:-1]), items[-1])


def _plural(n, word):
    return "%d %s%s" % (n, word, "s" if n > 1 else "")


def _is_real_city(c):
    return bool(c) and c != "Remote" and "Provence-Alpes" not in c


def _facet_editorial(jobs, ctx, live_facets):
    """Editorial layer above a facet page's job list: a lead paragraph written
    from the data, then "où / quels métiers / salaires / technos / qui
    recrute" blocks — so the page reads as a reference page on its topic, not
    a raw result list; the offers come only after.

    `ctx` (built per facet in main()) says what the page is about:
      count_tpl  sentence with {n} -> the live count ("{n} mentionnent ...")
      of         "Python" / "Data / IA" / "tech"   (-> "d'offres Python")
      at         question suffix ("en Python", "à Marseille", ...)
      tech_q     the technologies question (worded differently on techno pages)
      fixed      dimensions the facet pins: cat / city / stack / remote
      cat, city, stack  the pinned values, when any
    Each block is skipped when the data behind it is too thin to say anything
    (one city, one métier, < MIN_SAMPLE salaries...).

    Returns (lead_html, sections_html, meta_description)."""
    n = len(jobs)
    fixed = ctx.get("fixed", set())
    cat_fixed, city_fixed, stack_fixed = ctx.get("cat"), ctx.get("city"), ctx.get("stack")
    count_tpl = ctx["count_tpl"]
    if n == 1:   # métier pages go live from a single offer
        count_tpl = count_tpl.replace("ouvertes", "ouverte").replace("mentionnent", "mentionne")

    # count cities by slug so case/spelling variants of one town merge
    # ("Six-Fours-Les-Plages" / "Six-Fours-les-Plages"), shown under the
    # most frequent spelling; "Marseille Area" is just Marseille
    city_by_slug, city_names = Counter(), {}
    for j in jobs:
        c = j.get("city")
        if _is_real_city(c):
            c = "Marseille" if c == "Marseille Area" else c
            city_by_slug[slugify(c)] += 1
            city_names.setdefault(slugify(c), Counter())[c] += 1
    city_counts = Counter({city_names[k].most_common(1)[0][0]: v
                           for k, v in city_by_slug.items()})
    cat_counts = Counter(j.get("category") for j in jobs if j.get("category"))
    stack_counts = Counter()
    for j in jobs:
        for s in (j.get("stack") or []):
            if s != stack_fixed and slugify(s) not in STACK_DENY:
                stack_counts[s] += 1
    company_counts = Counter(j.get("company") for j in jobs if j.get("company"))
    company_slug = {j["company"]: j["_company_slug"] for j in jobs
                    if j.get("company") and j.get("_company_slug")}
    contract_counts = Counter(j.get("contract") for j in jobs if j.get("contract"))
    remote_n = sum(1 for j in jobs if j.get("city") == "Remote"
                   or (j.get("remote_detail") or "") in ("full remote", "hybride"))
    mids = sorted((lo + hi) / 2 for p in (_parse_salary_eur(j.get("salary")) for j in jobs)
                  if p for lo, hi in [p])
    sal_ok = len(mids) >= MIN_SAMPLE
    if sal_ok:
        q1, med, q3 = statistics.quantiles(mids, n=4, method="inclusive")

    show_cities = ("city" not in fixed and len(city_counts) >= 2
                   and city_counts.most_common(1)[0][1] >= 2)
    show_cats = "cat" not in fixed and len(cat_counts) >= 2
    top_cities = [c for c, v in city_counts.most_common(4) if v >= 2]

    # ---- lead paragraph -------------------------------------------------
    lead = [esc(count_tpl).format(n="<b>%s</b>" % _plural(n, "offre"))]
    if show_cities and len(top_cities) >= 2:
        lead.append("Les principaux pôles sont %s." % _fr_join(esc(c) for c in top_cities))
    elif show_cities:
        tpl = "La majorité se trouve à %s." if city_counts[top_cities[0]] * 2 > n else \
              "%s en concentre le plus."
        lead.append(tpl % esc(top_cities[0]))
    if show_cats:
        main_cats = ([c for c, v in cat_counts.most_common(3) if v / n >= 0.1]
                     or [cat_counts.most_common(1)[0][0]])
        lead.append("Les offres concernent principalement %s." % _fr_join(
            CAT_PHRASE.get(c, esc(CAT_LABEL.get(c, c))) for c in main_cats))
    top_stacks = [s for s, v in stack_counts.most_common(4) if v >= 2]
    if len(top_stacks) >= 2:
        if stack_fixed:
            lead.append("%s y est souvent associé à %s." % (
                esc(stack_fixed), _fr_join(esc(s) for s in top_stacks)))
        else:
            lead.append("Les technologies les plus citées sont %s." % _fr_join(
                esc(s) for s in top_stacks))
    if contract_counts:
        known = sum(contract_counts.values())
        top_c, top_v = contract_counts.most_common(1)[0]
        if known >= 3 and top_v / known >= 0.5:
            lead.append("%d %% des offres qui précisent le contrat sont en %s." % (
                round(100 * top_v / known), esc(top_c)))
    if "remote" not in fixed and n >= 5 and remote_n:
        lead.append("%d %% proposent du télétravail (hybride ou full remote)." % round(
            100 * remote_n / n))
    if sal_ok:
        lead.append("Le salaire médian affiché est de %s brut/an." % _fmt_keur(med))
    top_cos = [(c, v) for c, v in company_counts.most_common(3) if v >= 2]
    if len(company_counts) >= 2 and top_cos:
        lead.append("%s : %s." % (
            "Employeurs les plus actifs" if len(top_cos) > 1 else "Employeur le plus actif",
            _fr_join("%s (%d)" % (esc(c), v) for c, v in top_cos)))
    lead_html = '<div class="card ed-lead"><p>%s</p></div>' % " ".join(lead)

    # ---- structured blocks ---------------------------------------------
    def first_live(*cands):
        return next((c for c in cands if c and c in live_facets), None)

    blocks = []
    if show_cities:
        rows = []
        for c, v in city_counts.most_common(8):
            cs = slugify(c)
            h = first_live(stack_fixed and "stack-%s-%s" % (slugify(stack_fixed), cs),
                           cat_fixed and "%s-%s" % (slugify(cat_fixed), cs), cs)
            name = '<a href="%s.html">%s</a>' % (h, esc(c)) if h else esc(c)
            rows.append("<tr><td>%s</td><td>%d</td></tr>" % (name, v))
        blocks.append(
            '<div class="card ed-block"><h2>Où trouve-t-on le plus d’offres %s&nbsp;?</h2>'
            '<table class="ed-table"><thead><tr><th>Ville</th><th>Offres</th></tr></thead>'
            "<tbody>%s</tbody></table></div>" % (esc(ctx["of"]), "".join(rows)))

    if show_cats:
        top = cat_counts.most_common()
        maxn = top[0][1]
        items = []
        for k, v in top:
            h = first_live(city_fixed and "%s-%s" % (slugify(k), slugify(city_fixed)),
                           "remote" in fixed and "%s-teletravail" % slugify(k), slugify(k))
            lbl = esc(CAT_LABEL.get(k, k))
            lbl = '<a href="%s.html">%s</a>' % (h, lbl) if h else lbl
            items.append('<li style="--pct:%d%%"><i></i><b>%s</b><span>%d</span></li>'
                         % (round(100 * v / maxn), lbl, v))
        blocks.append('<div class="card ed-block"><h2>Quels métiers recrutent %s&nbsp;?</h2>'
                      '<ul class="bars">%s</ul></div>' % (esc(ctx["at"]), "".join(items)))

    # salaries: always shown — an honest "pas assez de données" still tells
    # the reader something, and keeps every facet page the same shape
    if sal_ok:
        sal_body = ('<p class="ed-big">%s – %s</p>'
                    '<p class="ed-note">Salaire observé (moitié centrale des offres) · '
                    "médiane <b>%s</b> brut/an</p>"
                    '<p class="ed-note">Sur %s affichant un salaire (sur %d). '
                    "Extrêmes : %s – %s.</p>" % (
                        _fmt_keur(q1), _fmt_keur(q3), _fmt_keur(med),
                        _plural(len(mids), "offre"), n, _fmt_keur(mids[0]), _fmt_keur(mids[-1])))
    elif mids:
        sal_body = ('<p class="ed-note">%s sur %d affiche%s un salaire&nbsp;: trop peu '
                    "pour une médiane fiable.</p>" % (
                        _plural(len(mids), "offre"), n, "nt" if len(mids) > 1 else ""))
    else:
        sal_body = '<p class="ed-note">Aucune offre n’affiche de salaire pour le moment.</p>'
    blocks.append('<div class="card ed-block"><h2>Salaires</h2>%s'
                  '<p class="ed-note"><a href="/guide-salaires-tech-paca.html">→ Guide des '
                  "salaires tech en PACA</a></p></div>" % sal_body)

    wide = []
    if stack_counts:
        chips = []
        top = stack_counts.most_common(14)
        if sum(1 for _, v in top if v >= 2) >= 4:
            top = [(s, v) for s, v in top if v >= 2]
        for s, v in top:
            ss = slugify(s)
            h = first_live(city_fixed and "stack-%s-%s" % (ss, slugify(city_fixed)), "stack-" + ss)
            txt = "%s · %d" % (esc(s), v)
            chips.append('<a href="%s.html">%s</a>' % (h, txt) if h else "<span>%s</span>" % txt)
        wide.append('<div class="card ed-block"><h2>%s</h2><div class="mini">%s</div></div>'
                    % (esc(ctx["tech_q"]), "".join(chips)))
    if len(company_counts) >= 2:
        chips = []
        top = company_counts.most_common(12)
        if sum(1 for _, v in top if v >= 2) >= 4:
            top = [(c, v) for c, v in top if v >= 2]
        for comp, v in top:
            txt = "%s · %d" % (esc(comp), v)
            sl = company_slug.get(comp)
            chips.append('<a href="../entreprise/%s.html">%s</a>' % (sl, txt) if sl
                         else "<span>%s</span>" % txt)
        wide.append('<div class="card ed-block"><h2>Qui recrute %s&nbsp;?</h2>'
                    '<div class="mini">%s</div></div>' % (esc(ctx["at"]), "".join(chips)))

    sections_html = '<div class="ed-grid">%s</div>\n%s' % ("".join(blocks), "\n".join(wide))

    # data-written meta description instead of the generic intro line
    desc = count_tpl.format(n=_plural(n, "offre"))
    if show_cities:
        desc += " Surtout à %s." % _fr_join(top_cities[:3])
    if sal_ok:
        desc += " Salaire médian %s brut/an." % _fmt_keur(med)
    desc += " Mis à jour chaque jour."
    return lead_html, sections_html, desc


# --------------------------------------------------------------------------- #
#  facet FAQ  (questions searchers actually type, answered from the data)     #
# --------------------------------------------------------------------------- #
# Only on the head landing pages (ville / département / métier / techno): the
# combo pages (métier×ville...) would repeat the same questions with thinner
# answers. Every answer is computed from the live jobs, and a question whose
# data is too thin to answer is dropped rather than padded.
FAQ_KINDS = ("ville", "département", "métier", "techno")
# métier -> (noun for "emplois X", "un X" for the salary question)
FAQ_CAT = {
    "eng": ("développeur", "un développeur"), "devops": ("DevOps / SRE", "un DevOps / SRE"),
    "cybersecurite": ("cybersécurité", "un poste en cybersécurité"),
    "architecte": ("architecte", "un architecte"), "qa": ("QA / test", "un poste QA / test"),
    "data": ("data / IA", "un poste data / IA"), "product": ("product manager", "un product manager"),
    "design": ("design / UX", "un designer"), "tech-adjacent": ("IT & support", "un poste IT & support"),
}


def _salary_quartiles(jobs):
    mids = sorted((lo + hi) / 2 for p in (_parse_salary_eur(j.get("salary")) for j in jobs)
                  if p for lo, hi in [p])
    if len(mids) < MIN_SAMPLE:
        return len(mids), None
    return len(mids), statistics.quantiles(mids, n=4, method="inclusive")


def _faq_salary(jobs, where):
    k, qs = _salary_quartiles(jobs)
    if not qs:
        return None
    q1, med, q3 = qs
    return ("<p>D’après les %d offres %s qui affichent un salaire, le salaire médian est de "
            "<b>%s brut/an</b>&nbsp;; la moitié centrale des offres se situe entre %s et %s. "
            "Ce sont les montants annoncés par les employeurs, pas des salaires réellement "
            'perçus. <a href="/guide-salaires-tech-paca.html">Détail par métier et '
            "expérience</a>.</p>" % (k, where, _fmt_keur(med), _fmt_keur(q1), _fmt_keur(q3)))


def _faq_companies(jobs, n_show=6):
    counts = Counter(j.get("company") for j in jobs if j.get("company"))
    if len(counts) < 2:
        return None
    slugs = {j["company"]: j["_company_slug"] for j in jobs
             if j.get("company") and j.get("_company_slug")}
    items = []
    for c, v in counts.most_common(n_show):
        name = ('<a href="../entreprise/%s.html">%s</a>' % (slugs[c], esc(c))
                if c in slugs else esc(c))
        items.append("%s (%s)" % (name, _plural(v, "offre")))
    return ("<p>%s entreprises publient en ce moment. Les plus actives&nbsp;: %s.</p>"
            % (len(counts), _fr_join(items)))


def _faq_cities(jobs, live_facets, prefix=""):
    counts = Counter()
    for j in jobs:
        c = j.get("city")
        if _is_real_city(c):
            counts["Marseille" if c == "Marseille Area" else c] += 1
    top = [(c, v) for c, v in counts.most_common(5) if v >= 2]
    if len(top) < 2:
        return None
    items = []
    for c, v in top:
        h = next((x for x in (prefix and "%s-%s" % (prefix, slugify(c)), slugify(c))
                  if x and x in live_facets), None)
        name = '<a href="%s.html">%s</a>' % (h, esc(c)) if h else esc(c)
        items.append("%s (%d)" % (name, v))
    remote = sum(1 for j in jobs if j.get("city") == "Remote")
    tail = (" %s en télétravail complet." % _plural(remote, "offre")) if remote else ""
    return "<p>Les offres se concentrent à %s.%s</p>" % (_fr_join(items), tail)


def _facet_faq(jobs, kind, ctx, live_facets):
    """[(question, answer_html), ...] for a head facet page, [] otherwise."""
    if kind not in FAQ_KINDS:
        return []
    n = len(jobs)
    faq = []
    if kind in ("ville", "département"):
        at = ctx["at"]   # "à Marseille" / "dans les Bouches-du-Rhône"
        city = ctx.get("city")
        cats = Counter(j.get("category") for j in jobs if j.get("category"))
        if len(cats) >= 2:
            items = []
            for c, v in cats.most_common(5):
                h = city and "%s-%s" % (slugify(c), slugify(city))
                lbl = esc(CAT_LABEL.get(c, c))
                lbl = '<a href="%s.html">%s</a>' % (h, lbl) if h and h in live_facets else lbl
                items.append("%s (%d)" % (lbl, v))
            faq.append(("Quels métiers tech recrutent %s ?" % at,
                        "<p>Sur les %d offres tech ouvertes %s, les métiers qui recrutent le "
                        "plus sont %s.</p>" % (n, esc(at), _fr_join(items))))
        dev = [j for j in jobs if j.get("category") == "eng"]
        a = _faq_salary(dev, "de développeur " + esc(at))
        if a:
            faq.append(("Combien gagne un développeur %s ?" % at, a))
        else:
            a = _faq_salary(jobs, "tech " + esc(at))
            if a:
                faq.append(("Quel salaire pour un emploi tech %s ?" % at, a))
        a = _faq_companies(jobs)
        if a:
            faq.append(("Quelles entreprises recrutent dans la tech %s ?" % at, a))
        b = Counter(_remote_bucket(j) or ("remote" if j.get("city") == "Remote" else None)
                    for j in jobs)
        known = n - b[None]
        if known >= MIN_SAMPLE:
            some = b["remote"] + b["hybride"] + b["ponctuel"]
            parts = ["%d %s" % (b[k], lbl) for k, lbl in (
                ("remote", "en full remote"), ("hybride", "en hybride"),
                ("ponctuel", "en télétravail ponctuel")) if b[k]]
            link = (' <a href="teletravail.html">Toutes les offres tech en télétravail</a>.'
                    if "teletravail" in live_facets else "")
            if some:
                ans = ("Oui. Parmi les %d offres qui précisent leur politique, %d proposent du "
                       "télétravail&nbsp;: %s." % (known, some, _fr_join(parts)))
            else:
                ans = ("Pas pour l’instant&nbsp;: les %d offres qui précisent leur politique "
                       "sont sur site." % known)
            if some and b["sur site"]:
                ans += " %d %s sur site." % (b["sur site"], "sont" if b["sur site"] > 1 else "est")
            faq.append(("Y a-t-il des emplois tech en télétravail %s ?" % at,
                        "<p>%s%s</p>" % (ans, link)))
    elif kind == "métier":
        cat = ctx["cat"]
        noun, who = FAQ_CAT.get(cat, (CAT_LABEL.get(cat, cat), "un poste " + CAT_LABEL.get(cat, cat)))
        a = _faq_cities(jobs, live_facets, prefix=slugify(cat))
        if a:
            faq.append(("Où sont les emplois %s en PACA ?" % noun, a))
        a = _faq_salary(jobs, esc(noun) + " en PACA")
        if a:
            faq.append(("Quel salaire pour %s en PACA ?" % who, a))
        stacks = Counter(s for j in jobs for s in (j.get("stack") or [])
                         if slugify(s) not in STACK_DENY)
        top = [(s, v) for s, v in stacks.most_common(8) if v >= 2]
        if len(top) >= 3:
            with_stack = sum(1 for j in jobs if j.get("stack"))
            items = []
            for st, v in top:
                h = "stack-" + slugify(st)
                items.append("%s (%d)" % ('<a href="%s.html">%s</a>' % (h, esc(st))
                                          if h in live_facets else esc(st), v))
            faq.append(("Quelles technologies sont les plus demandées pour les postes %s ?" % noun,
                        "<p>Sur les %d offres %s dont la stack est connue, les technologies les "
                        "plus citées sont %s.</p>" % (with_stack, esc(noun), _fr_join(items))))
        a = _faq_companies(jobs)
        if a:
            faq.append(("Quelles entreprises recrutent des profils %s en PACA ?" % noun, a))
    elif kind == "techno":
        st = ctx["stack"]
        a = _faq_companies(jobs)
        if a:
            faq.append(("Quelles entreprises recrutent des profils %s en PACA ?" % st, a))
        a = _faq_cities(jobs, live_facets, prefix="stack-" + slugify(st))
        if a:
            faq.append(("Où trouver des emplois %s en PACA ?" % st,
                        a[:-4] + " Toutes sont listées sur cette page, mise à jour chaque "
                        "jour.</p>"))
        a = _faq_salary(jobs, "mentionnant " + esc(st) + " en PACA")
        if a:
            faq.append(("Quel salaire pour un poste %s en PACA ?" % st, a))
        cats = Counter(j.get("category") for j in jobs if j.get("category"))
        if len(cats) >= 2:
            faq.append(("Quels métiers demandent %s ?" % st,
                        "<p>%s apparaît surtout dans des offres %s.</p>" % (esc(st), _fr_join(
                            "%s (%d)" % (esc(CAT_LABEL.get(c, c)), v)
                            for c, v in cats.most_common(4)))))
    return faq


def _faq_html_ld(faq):
    if not faq:
        return "", None
    html = ('<section class="card faq" id="faq"><h2>Questions fréquentes</h2>%s'
            '<p class="ed-note">Réponses calculées à partir des offres en ligne, '
            'recalculées chaque jour. <a href="/methodologie.html">Méthodologie</a>.</p>'
            "</section>" % "".join("<h3>%s</h3>%s" % (esc(q), a) for q, a in faq))
    ld = {
        "@context": "https://schema.org",
        "@type": "FAQPage",
        "mainEntity": [{
            "@type": "Question", "name": q,
            "acceptedAnswer": {"@type": "Answer",
                               "text": re.sub(r"<[^>]+>", "", a).replace("&nbsp;", " ")},
        } for q, a in faq],
    }
    return html, ld


def render_facet(*, slug, h1, intro, jobs, siblings, generated, kind=None, city=None,
                  city_image=None, live_facets=None, history=None, ctx=None,
                  hiring_hub=None):
    canonical = "%s/emploi/%s.html" % (SITE_URL, slug)
    facet_html = ""
    if siblings:
        facet_html = '<h2>Recherches associées</h2>\n<div class="facets">%s</div>' % "".join(
            '<a href="%s.html">%s</a>' % (s, esc(label)) for s, label in siblings)
    lis = "".join(job_li(j) for j in jobs)
    ld = {
        "@context": "https://schema.org/",
        "@type": "ItemList",
        "itemListElement": [
            {"@type": "ListItem", "position": i + 1,
             "url": "%s/offre/%s.html" % (SITE_URL, j["_slug"])}
            for i, j in enumerate(jobs)
        ],
    }
    is_city = kind == "ville" and city
    header = (_city_hero(city, city_image) if is_city else "<h1>%s</h1>" % esc(h1))
    # city pages keep their KPI strip (+ évolution line); its long breakdown
    # card is superseded by the editorial blocks, which now sit above the list
    stats_headline = (
        _city_stats_block(city, jobs, generated, history or [])
        if is_city else "")
    ctx = ctx or {"count_tpl": "{n} actuellement ouvertes.", "of": "tech", "at": "",
                  "tech_q": "Quelles technologies sont demandées ?",
                  "list_h2": "Les offres actuellement ouvertes"}
    ed_lead, ed_sections, desc = _facet_editorial(jobs, ctx, live_facets or {})
    faq_html, faq_ld = _faq_html_ld(_facet_faq(jobs, kind, ctx, live_facets or {}))
    if hiring_hub:
        ed_sections += ('<p class="sub"><a href="../%s/%s.html">→ Quelles entreprises tech '
                        'recrutent %s&nbsp;? Le détail employeur par employeur</a></p>'
                        % (HIRING_DIR, hiring_hub[0], esc(hiring_hub[2])))
    body = """
<nav class="bc"><a href="{home}">Accueil</a> › <a href="{hub}">Emplois</a> › {h1}</nav>
{header}
<p class="sub">{intro} <a href="#offres">Voir les {n} offre{s} ↓</a></p>
{ed_lead}
{stats_headline}
{ed_sections}
<h2 class="list-title" id="offres">{list_h2}</h2>
<ul class="jobs">{lis}</ul>
{faq}
{facets}
""".format(home=SITE_URL + "/", hub=SITE_URL + "/emploi/", h1=esc(h1), header=header,
           intro=esc(intro), facets=facet_html, lis=lis, ed_lead=ed_lead, faq=faq_html,
           stats_headline=stats_headline, ed_sections=ed_sections,
           list_h2=esc(ctx["list_h2"]), n=len(jobs), s="s" if len(jobs) > 1 else "")
    return shell(title=facet_title(h1, jobs), description=desc, canonical=canonical,
                 head_extra=jsonld(ld) + (jsonld(faq_ld) if faq_ld else ""), body=body)


# short labels for the city list in PACA-wide facet titles; Valbonne/Biot are
# Sophia Antipolis to a searcher, "Marseille Area" is just Marseille
_TITLE_CITY = {"Aix-en-Provence": "Aix", "Marseille Area": "Marseille",
               "Valbonne": "Sophia", "Biot": "Sophia", "Sophia Antipolis": "Sophia"}
TITLE_MAX = 65       # Google truncates around 60-65 chars


def facet_title(h1, jobs):
    """'Emplois Python en PACA : 71 offres | sudtechjobs' — the live count
    answers the searcher's question right in the SERP (CTR). PACA-wide pages
    also name their top cities (2+) when that still fits in TITLE_MAX."""
    n = len(jobs)
    base = "%s : %d offre%s" % (h1, n, "s" if n > 1 else "")
    brand = " | sudtechjobs"
    if h1.endswith("en PACA"):
        tops = []
        for c, _ in Counter(j.get("city") for j in jobs
                            if j.get("city") and j["city"] != "Remote").most_common():
            c = _TITLE_CITY.get(c, c)
            if c not in tops:
                tops.append(c)
            if len(tops) == 4:
                break
        while len(tops) >= 2:           # a lone "— Aix" reads as noise
            t = "%s — %s%s" % (base, ", ".join(tops), brand)
            if len(t) <= TITLE_MAX:
                return t
            tops.pop()
    return base + brand


def render_hub(groups, generated):
    canonical = SITE_URL + "/emploi/"
    sec = []
    for name, links in groups:
        if not links:
            continue
        sec.append("<h2>%s</h2>\n<div class=\"facets\">%s</div>" % (
            esc(name),
            "".join('<a href="%s.html">%s</a>' % (s, esc(l)) for s, l in links)))
    body = """
<nav class="bc"><a href="{home}">Accueil</a> › Emplois</nav>
<h1>Emplois tech en Provence-Alpes-Côte d'Azur</h1>
<p class="sub">Offres dev, data, produit &amp; design des boîtes tech du sud, par ville
et par techno. Mis à jour le {gen}.</p>
{sec}
""".format(home=SITE_URL + "/", gen=esc(generated), sec="\n".join(sec))
    return shell(
        title="Emplois tech en PACA — par ville & techno | sudtechjobs",
        description="Toutes les offres tech du sud de la France, classées par ville "
                    "(Marseille, Aix, Sophia-Antipolis, Nice, Toulon…) et par techno.",
        canonical=canonical, body=body)


# --------------------------------------------------------------------------- #
#  legal pages  (/mentions-legales, /cgu, /confidentialite — site root)       #
# --------------------------------------------------------------------------- #
# Bump this whenever the wording below changes (the pages are rebuilt on every
# CI run but the text is static, so the date must not track the build).
LEGAL_UPDATED = "9 septembre 2026"

MENTIONS_LEGALES = """
<h2>Éditeur du site</h2>
<p>Le site <strong>sudtechjobs</strong> (<a href="https://sudtechjobs.com">sudtechjobs.com</a>)
est édité à titre non professionnel par une personne physique.</p>
<p>Conformément à l’article 6 III 2 de la loi n° 2004-575 du 21 juin 2004 pour la confiance
dans l’économie numérique (LCEN), l’éditeur, personne physique non professionnelle, a choisi
de ne pas rendre publiques ses coordonnées d’identité. Celles-ci ont été communiquées à
l’hébergeur du site, qui les tiendra à la disposition de toute autorité judiciaire qui en
ferait la demande.</p>
<p><strong>Contact :</strong>
<a href="mailto:hello@sudtechjobs.com">hello@sudtechjobs.com</a></p>
<p><strong>Directeur de la publication :</strong> l’éditeur du site.</p>
<div class="note">sudtechjobs est un projet personnel et gratuit. Dès qu’une activité
commerciale sera exercée (première facturation), ces mentions seront complétées par
l’identité complète de l’éditeur — nom ou dénomination sociale, statut, numéro SIREN,
adresse — conformément à l’article 6 III 1 de la LCEN.</div>

<h2>Hébergement</h2>
<p>Le site est hébergé par <strong>GitHub, Inc.</strong> (service GitHub Pages),
88 Colin P. Kelly Jr. Street, San Francisco, CA 94107, États-Unis —
<a href="https://github.com">github.com</a>, support :
<a href="https://support.github.com">support.github.com</a>.</p>
<p>La mesure d’audience est opérée par <strong>Umami Software, Inc.</strong>
(<a href="https://umami.is">umami.is</a>). Voir la
<a href="/confidentialite.html">politique de confidentialité</a>.</p>

<h2>Origine des offres d’emploi</h2>
<p>sudtechjobs est un agrégateur. Les offres affichées sont collectées automatiquement
depuis des sources publiques : Welcome to the Jungle et les pages de recrutement (ATS)
publiques des entreprises (Ashby, Lever, SmartRecruiters, Taleez, Recruitee, Workable).
Chaque annonce renvoie vers sa source d’origine, où s’effectue la candidature.</p>
<p>L’éditeur n’est pas l’auteur des annonces. Les marques, logos, dénominations et contenus
des offres restent la propriété de leurs titulaires respectifs et ne sont repris qu’à des
fins d’information et de référencement.</p>
<p>Toute entreprise ou ayant droit peut demander la rectification ou le retrait d’une
annonce, d’un logo ou d’une fiche entreprise en écrivant à
<a href="mailto:hello@sudtechjobs.com">hello@sudtechjobs.com</a> ; la demande est traitée
sous 7 jours ouvrés.</p>

<h2>Propriété intellectuelle</h2>
<p>En dehors des contenus tiers mentionnés ci-dessus, la structure du site, sa charte
graphique, ses textes de présentation et son code sont la propriété de l’éditeur. Toute
reproduction ou réutilisation non autorisée est interdite.</p>

<h2>Responsabilité</h2>
<p>Les informations sont fournies « en l’état », sans garantie d’exactitude, d’exhaustivité
ni d’actualité. Les intitulés, rémunérations, localisations, modalités de télétravail et la
disponibilité des postes dépendent des sources et doivent être vérifiés auprès de
l’employeur. L’éditeur ne saurait être tenu responsable d’un dommage lié à l’utilisation du
site ou au contenu des sites tiers vers lesquels il renvoie.</p>

<h2>Droit applicable</h2>
<p>Les présentes mentions sont soumises au droit français.</p>
"""

CGU = """
<h2>1. Objet</h2>
<p>sudtechjobs est un service gratuit d’agrégation d’offres d’emploi dans les métiers de la
tech (développement, data, produit, design) en Provence-Alpes-Côte d’Azur et dans le sud de
la France. Il référence des annonces publiées par des tiers et renvoie vers leur source
d’origine. Les présentes conditions générales d’utilisation (CGU) régissent l’accès et
l’usage du site.</p>

<h2>2. Acceptation</h2>
<p>L’utilisation du site vaut acceptation pleine et entière des présentes CGU. Si vous ne
les acceptez pas, n’utilisez pas le site.</p>

<h2>3. Accès au service</h2>
<p>Le site est fourni gratuitement et « en l’état », sans garantie de disponibilité
continue. L’éditeur peut à tout moment faire évoluer, suspendre ou interrompre tout ou
partie du service, sans préavis ni indemnité.</p>

<h2>4. Contenu des offres</h2>
<p>Les annonces sont collectées automatiquement depuis des sources publiques (Welcome to the
Jungle, pages ATS publiques des entreprises). L’éditeur n’en est pas l’auteur et ne garantit
ni leur exactitude, ni leur actualité, ni la disponibilité des postes, ni les conditions
annoncées (rémunération, lieu, télétravail, type de contrat). Aucune relation de
recrutement, de mandat, de courtage ou de placement n’est établie entre sudtechjobs et
l’utilisateur ou l’employeur.</p>

<h2>5. Candidatures</h2>
<p>Les candidatures se font exclusivement auprès de l’employeur, via le lien « postuler » de
chaque annonce. sudtechjobs ne reçoit, ne stocke et ne transmet aucun CV ni aucune
candidature.</p>

<h2>6. Obligations de l’utilisateur</h2>
<ul>
<li>utiliser le site conformément à la loi et aux présentes CGU ;</li>
<li>ne pas procéder à une extraction massive ou automatisée du contenu (<em>scraping</em>)
au-delà de ce qu’autorise le fichier <a href="/robots.txt">robots.txt</a> ;</li>
<li>ne pas porter atteinte au fonctionnement ou à la sécurité du site.</li>
</ul>

<h2>7. Propriété intellectuelle</h2>
<p>Les marques, logos et contenus des offres appartiennent à leurs titulaires respectifs.
Les autres éléments du site (structure, design, textes, code) sont la propriété de
l’éditeur. Voir les <a href="/mentions-legales.html">mentions légales</a>.</p>

<h2>8. Signalement et retrait</h2>
<p>Toute entreprise ou ayant droit peut demander la correction ou le retrait d’une annonce,
d’un logo ou d’une fiche à
<a href="mailto:hello@sudtechjobs.com">hello@sudtechjobs.com</a>.</p>

<h2>9. Responsabilité</h2>
<p>L’éditeur ne saurait être tenu responsable d’un préjudice direct ou indirect résultant de
l’utilisation du site, de l’indisponibilité d’une offre, d’informations erronées issues des
sources, ou du contenu des sites tiers vers lesquels le site renvoie.</p>

<h2>10. Données personnelles</h2>
<p>Le traitement des données est décrit dans la
<a href="/confidentialite.html">politique de confidentialité</a>.</p>

<h2>11. Droit applicable et litiges</h2>
<p>Les présentes CGU sont soumises au droit français. En cas de différend, une solution
amiable sera recherchée avant toute action judiciaire (contact :
<a href="mailto:hello@sudtechjobs.com">hello@sudtechjobs.com</a>). À défaut, les tribunaux
français sont compétents.</p>

<h2>12. Évolution des CGU</h2>
<p>Les présentes CGU peuvent être modifiées à tout moment. La version applicable est celle
en ligne à la date de votre visite.</p>
"""

CONFIDENTIALITE = """
<p>Cette politique décrit les traitements de données à caractère personnel liés au site
<strong>sudtechjobs</strong> (<a href="https://sudtechjobs.com">sudtechjobs.com</a>).</p>

<h2>Responsable de traitement</h2>
<p>L’éditeur du site (voir les <a href="/mentions-legales.html">mentions légales</a>).
Contact : <a href="mailto:hello@sudtechjobs.com">hello@sudtechjobs.com</a>.</p>

<h2>En résumé</h2>
<ul>
<li>Aucun compte, aucun formulaire, aucune inscription.</li>
<li>Aucun cookie, aucun traceur publicitaire, aucune revente de données.</li>
<li>Une mesure d’audience sans cookie et sans donnée personnelle (Umami).</li>
</ul>

<h2>Mesure d’audience (Umami)</h2>
<p>Le site utilise <strong>Umami</strong> pour comptabiliser la fréquentation. Umami
fonctionne <strong>sans cookie</strong> et sans empreinte numérique
(<em>fingerprinting</em>). Les données collectées sont agrégées et anonymes : pages vues,
site référent, pays, navigateur, système d’exploitation, type d’appareil. L’adresse IP et
l’agent utilisateur servent uniquement, de façon transitoire, à calculer un identifiant de
visite haché, renouvelé chaque jour et non réversible ; ils ne sont pas conservés.</p>
<p><strong>Base légale :</strong> intérêt légitime de l’éditeur (article 6.1.f du RGPD) à
mesurer l’audience de son site. Ce traitement, anonyme et sans cookie, ne requiert pas votre
consentement et s’inscrit dans les recommandations de la CNIL sur la mesure d’audience.</p>
<p><strong>Sous-traitant :</strong> Umami Software, Inc. —
<a href="https://umami.is/privacy">umami.is/privacy</a>.</p>

<h2>Courriels</h2>
<p>Si vous écrivez à <a href="mailto:hello@sudtechjobs.com">hello@sudtechjobs.com</a>, votre
adresse électronique et le contenu de votre message sont traités dans le seul but de vous
répondre et d’assurer le suivi de l’échange (base légale : intérêt légitime). Ces messages
sont conservés au maximum 12 mois après le dernier contact, sauf obligation légale
contraire.</p>

<h2>Cookies et stockage local</h2>
<p>Le site ne dépose <strong>aucun cookie</strong>. Il utilise une seule clé de stockage
local (<code>localStorage</code>), purement technique, pour mémoriser que vous avez fermé le
bandeau d’information. Cette donnée reste sur votre appareil et n’est jamais transmise.</p>

<h2>Hébergement et transferts hors Union européenne</h2>
<p>Le site est servi par GitHub Pages (GitHub, Inc., États-Unis). À ce titre, des journaux
techniques de serveur — dont l’adresse IP — peuvent être traités aux États-Unis par
GitHub, Inc. Ces transferts sont encadrés par les clauses contractuelles types de la
Commission européenne et/ou le <em>Data Privacy Framework</em> UE–États-Unis.</p>

<h2>Destinataires</h2>
<p>L’éditeur ; le sous-traitant de mesure d’audience (Umami) ; l’hébergeur (GitHub Pages)
pour les seuls journaux techniques. Aucune donnée n’est cédée ni louée à des tiers.</p>

<h2>Vos droits</h2>
<p>Conformément au RGPD (articles 15 à 21), vous disposez d’un droit d’accès, de
rectification, d’effacement, de limitation, d’opposition et de portabilité. Vous pouvez les
exercer à <a href="mailto:hello@sudtechjobs.com">hello@sudtechjobs.com</a>.</p>
<p>Vous pouvez introduire une réclamation auprès de la CNIL : 3 place de Fontenoy,
TSA 80715, 75334 Paris Cedex 07 — <a href="https://www.cnil.fr">www.cnil.fr</a>.</p>

<h2>Modifications</h2>
<p>Cette politique peut être mise à jour ; la version applicable est celle publiée sur cette
page, datée en tête de document.</p>
"""


def render_legal(*, slug, title, description, h1, inner):
    canonical = "%s/%s.html" % (SITE_URL, slug)
    body = """
<nav class="bc"><a href="{home}">Accueil</a> › {h1}</nav>
<h1>{h1}</h1>
<div class="legal">
<p class="upd">Dernière mise à jour : {upd}</p>
{inner}
</div>
""".format(home=SITE_URL + "/", h1=esc(h1), upd=esc(LEGAL_UPDATED), inner=inner)
    return shell(title=title, description=description, canonical=canonical, body=body)


# --------------------------------------------------------------------------- #
#  404                                                                         #
# --------------------------------------------------------------------------- #
def render_404():
    canonical = "%s/404.html" % SITE_URL
    body = """
<div style="font-size:58px;line-height:1;margin:10px 0 2px" aria-hidden="true">👻</div>
<h1>404 — ce poste a été pourvu avant même d'exister</h1>
<p class="sub">La page que vous cherchez n'est plus en ligne, ou n'a jamais
été postée. Au moins ici, pas besoin d'attendre trois semaines pour avoir
une réponse.</p>
<div class="card">
<div class="k">
<span>Statut : offre clôturée sans email de refus</span>
<span>Délai de réponse : illimité</span>
<span>Feedback du recruteur : aucun</span>
</div>
</div>
<div class="facets">
<a href="{home}">Toutes les offres</a>
<a href="{hub}">Parcourir par ville &amp; techno</a>
<a href="{companies}">Entreprises</a>
<a href="{guides}">Guides</a>
</div>
""".format(home=SITE_URL + "/", hub=SITE_URL + "/emploi/",
           companies=SITE_URL + "/entreprise/", guides=SITE_URL + "/guides/")
    return shell(
        title="Page introuvable (404) | sudtechjobs",
        description="Cette page n'existe pas ou plus. Retrouvez toutes les "
                    "offres tech du sud de la France sur sudtechjobs.",
        canonical=canonical,
        head_extra='<meta name="robots" content="noindex,follow">',
        body=body)


# --------------------------------------------------------------------------- #
#  à propos                                                                   #
# --------------------------------------------------------------------------- #
ABOUT = """
<p class="sub">Le job board des métiers de la tech dans le sud de la France.</p>

<h2>Pourquoi ce site</h2>
<p>La tech dans le sud de la France, c'est Sophia-Antipolis, Marseille, Aix, Nice,
Montpellier, Toulon, des scale-ups, des ESN, des labos et les pôles French Tech
d'Aix-Marseille et de la Côte d'Azur. Mais quand on cherche un poste tech, tout
ramène à Paris. sudtechjobs rassemble au même endroit les offres tech, data,
produit et design de la région PACA (les autres régions du Sud suivront), mises à
jour tous les jours.</p>

<h2>Qui est derrière</h2>
<p>Anto. Je travaille dans la tech et j'adore le Sud. C'est un projet perso, fait
sur mon temps libre. Pas de société derrière, pas de levée, pas d'agenda caché :
juste l'envie d'un job board du Sud qui soit correct.</p>

<h2>D'où viennent les offres</h2>
<p>sudtechjobs est un agrégateur. Les annonces sont collectées automatiquement
depuis&nbsp;:</p>
<ul>
<li>Welcome to the Jungle (index public) ;</li>
<li>les outils de recrutement des entreprises en direct (Greenhouse, Lever, Ashby,
Teamtailor, Taleez, Recruitee et d'autres) ;</li>
<li>France Travail ;</li>
<li>les annuaires French Tech Aix-Marseille et Côte d'Azur, Telecom Valley,
Aktantis.</li>
</ul>
<p>Ce qui est fait dessus&nbsp;:</p>
<ul>
<li>un tri tech, data, produit, design par un classifieur maison (la catégorie
«&nbsp;métier&nbsp;» des sources est trop lacunaire pour s'y fier) ;</li>
<li>une déduplication quand la même offre apparaît sur plusieurs sources, en
gardant le lien vers le canal officiel ;</li>
<li>le retrait des offres expirées&nbsp;: la page devient un cul-de-sac, puis
disparaît ;</li>
<li>chaque offre renvoie vers l'annonce d'origine pour postuler. Je ne reçois
aucune candidature et aucun CV.</li>
</ul>
<p>Le détail (sources, fréquence, déduplication, salaires, télétravail,
technologies) est sur la page <a href="/methodologie.html">méthodologie</a>.</p>
<p>Je ne suis affilié à aucune des entreprises listées. Une offre en trop, une
erreur, une demande de retrait&nbsp;? Écrivez à
<a href="mailto:hello@sudtechjobs.com">hello@sudtechjobs.com</a>, je corrige vite.</p>

<h2>Combien ça coûte</h2>
<p>Gratuit pour les candidats. Gratuit aussi pour les entreprises, pour l'instant.
Pas de compte à créer. La mesure d'audience se fait sans cookie ni donnée
personnelle (Umami). Voir la
<a href="/confidentialite.html">politique de confidentialité</a>.</p>

<h2>La suite</h2>
<p>Au programme&nbsp;: des alertes email par recherche enregistrée, plus de villes
et de régions du Sud. Un <a href="/guide-salaires-tech-paca.html">guide des
salaires tech en PACA</a> et un flux <a href="/feed.xml">RSS</a> sont déjà en
ligne. Une idée, une source à ajouter, ou
juste envie de papoter du Sud 🫰&nbsp;? Écrivez-moi, ça fait toujours plaisir&nbsp;:
<a href="mailto:hello@sudtechjobs.com">hello@sudtechjobs.com</a>
· <a href="https://www.linkedin.com/company/sudtechjobs/" target="_blank" rel="noopener">LinkedIn</a>.</p>
"""


def render_about():
    canonical = "%s/a-propos.html" % SITE_URL
    ld = {
        "@context": "https://schema.org",
        "@type": "AboutPage",
        "name": "À propos de sudtechjobs",
        "url": canonical,
        "publisher": {"@type": "Organization", "name": "sudtechjobs",
                      "url": SITE_URL + "/"},
    }
    body = """
<nav class="bc"><a href="{home}">Accueil</a> › À propos</nav>
<h1>À propos de sudtechjobs</h1>
<div class="legal">
{inner}
</div>
""".format(home=SITE_URL + "/", inner=ABOUT)
    return shell(
        title="À propos | sudtechjobs",
        description="Qui est derrière sudtechjobs, pourquoi le site existe et d'où "
                    "viennent les offres d'emploi tech du sud de la France.",
        canonical=canonical, head_extra=jsonld(ld), body=body)


# --------------------------------------------------------------------------- #
#  methodology  (/methodologie.html — how the data is collected and cleaned)  #
# --------------------------------------------------------------------------- #
# The wording mirrors what the pipeline actually does (build.py, classify.py,
# wttj_enrich.py, the tombstones above): change one, change the other. The
# numbers in it are recomputed on every build.
METHODO_UPDATED = "9 octobre 2026"
NEW_WINDOW_DAYS = 10   # must match build.py NEW_WINDOW_DAYS ("Nouvelle" badge)


def compute_method_stats(jobs):
    n = len(jobs)
    src = Counter()
    for j in jobs:
        s = j.get("source")
        src[s if s in ("wttj", "francetravail") else "direct"] += 1

    def pct(k):
        return round(100 * k / n) if n else 0
    return {
        "n": n,
        "companies": len({_company_key(j.get("company")) for j in jobs if j.get("company")}),
        "src": src,
        "n_ats": len({j.get("source") for j in jobs} - {"wttj", "francetravail", None}),
        "salary_pct": pct(sum(1 for j in jobs if _parse_salary_eur(j.get("salary")))),
        "remote_pct": pct(sum(1 for j in jobs if _remote_bucket(j) or j.get("city") == "Remote")),
        "stack_pct": pct(sum(1 for j in jobs if j.get("stack"))),
        "new": sum(1 for j in jobs if j.get("is_new")),
    }


def render_methodology(jobs, generated):
    slug = "methodologie"
    canonical = "%s/%s.html" % (SITE_URL, slug)
    st = compute_method_stats(jobs)
    n, src = st["n"], st["src"]
    home = SITE_URL + "/"

    def share(k):
        return "%d (%d&nbsp;%%)" % (src[k], round(100 * src[k] / n) if n else 0)

    inner = """
<p class="upd">Méthode mise à jour le {upd}. Chiffres recalculés à chaque mise à jour du site — dernière génération&nbsp;: {gen}.</p>
<p class="sub">sudtechjobs est un agrégateur&nbsp;: aucune offre n’est rédigée ici. Cette page
explique d’où viennent les {n} offres en ligne, comment elles sont triées, nettoyées et
dédoublonnées, et comment sont calculés les chiffres affichés sur le site (salaires,
télétravail, technologies). Elle décrit ce que fait réellement le code, limites comprises.</p>

<h2>Sources</h2>
<p>Les offres actuellement en ligne viennent de trois familles de sources&nbsp;:</p>
<table class="ed-table"><thead><tr><th>Source</th><th>Offres</th></tr></thead><tbody>
<tr><td>Outils de recrutement et pages carrière des entreprises, en direct ({n_ats} plateformes&nbsp;: Greenhouse, Lever, Ashby, Teamtailor, SmartRecruiters, Workday, Taleez, Recruitee…)</td><td>{direct}</td></tr>
<tr><td>Welcome to the Jungle (index public des offres)</td><td>{wttj}</td></tr>
<tr><td>France Travail (API officielle des offres d’emploi)</td><td>{ft}</td></tr>
</tbody></table>
<p>La liste des entreprises suivies en direct est construite à partir des annuaires
de l’écosystème régional&nbsp;: French Tech Aix-Marseille, French Tech Côte d’Azur, Telecom
Valley, Aktantis (ex-pôle SCS), Medinsoft, complétés à la main. Pour chacune, le site
détecte l’outil de recrutement utilisé et lit son flux public. Aucune donnée n’est
collectée derrière un compte ou un paywall.</p>

<h2>Fréquence de mise à jour</h2>
<p>Toutes les sources sont relues <b>une fois par jour</b>. Chaque passage reconstruit
entièrement le flux&nbsp;: les nouvelles offres apparaissent, celles qui ont disparu de leur
source sont retirées. Le badge «&nbsp;Nouvelle&nbsp;» signale une offre vue pour la première
fois il y a moins de {new_days}&nbsp;jours ({new} en ce moment). On se fie à cette date de
première détection plutôt qu’à la date de publication affichée par les sources, souvent
remise à zéro lors d’une simple republication.</p>

<h2>Ce qui est retenu</h2>
<ul>
<li><b>Zone</b>&nbsp;: l’offre doit être localisée en Provence-Alpes-Côte d’Azur (ville,
code postal ou département 04, 05, 06, 13, 83, 84). Les offres en télétravail complet sont
gardées seulement si elles sont accessibles depuis la France&nbsp;: un poste
«&nbsp;Remote – US&nbsp;» ou basé à Madrid est écarté.</li>
<li><b>Métier</b>&nbsp;: un classifieur maison (règles sur l’intitulé, en français et en
anglais, et sur la stack technique quand elle est connue) range chaque offre dans une
catégorie&nbsp;: développement, DevOps / SRE, cybersécurité, architecture, QA, data / IA,
product, design, IT &amp; support. La catégorie fournie par les sources couvre trop peu
d’offres pour s’y fier. Les offres hors tech sont écartées&nbsp;: un «&nbsp;Business
Developer&nbsp;» est un commercial, pas un développeur&nbsp;; un «&nbsp;Business
Analyst&nbsp;» est classé en data.</li>
<li><b>Annonces de test</b> publiées par erreur sur les outils de recrutement sont retirées.</li>
</ul>

<h2>Déduplication</h2>
<p>Une même offre est souvent diffusée à la fois sur l’outil de recrutement de
l’entreprise, sur Welcome to the Jungle et sur France Travail. Deux annonces sont
considérées comme identiques quand elles ont la même entreprise et le même intitulé,
après normalisation (casse, accents, ponctuation, mentions H/F ou F/H, «&nbsp;CDI&nbsp;» ou
«&nbsp;Stage&nbsp;» en préfixe). Une seule est gardée, dans cet ordre de préférence&nbsp;:</p>
<ol>
<li>le lien direct vers l’outil de recrutement de l’entreprise (le canal officiel)&nbsp;;</li>
<li>puis Welcome to the Jungle, puis France Travail&nbsp;;</li>
<li>à source égale, l’annonce qui affiche un salaire, puis la plus récente.</li>
</ol>

<h2>Offres expirées</h2>
<p>Dès qu’une offre disparaît de sa source, elle sort du site au passage suivant&nbsp;:
plus de liste, plus de sitemap, plus de balisage <code>JobPosting</code>. Son adresse reste
active {tomb}&nbsp;jours sous la forme d’une page «&nbsp;offre expirée&nbsp;», non indexée, qui
renvoie vers des offres similaires&nbsp;; ensuite elle renvoie une erreur 404. Tant qu’une
offre reste publiée chez l’employeur, sa date de fin de validité pour les moteurs de
recherche est repoussée.</p>

<h2>Salaires</h2>
<p>Seuls les salaires <b>affichés par l’employeur</b> dans l’annonce sont utilisés&nbsp;: rien
n’est estimé ni déduit de l’intitulé. {sal_pct}&nbsp;% des offres en ligne en affichent un.
Pour chaque offre, la fourchette (minimum – maximum, brut annuel en euros) est ramenée à
son point milieu. Les chiffres publiés sur les pages et les
<a href="{home}guide-salaires-tech-paca.html">guides</a> sont des médianes et des
fourchettes interquartiles (la moitié centrale des offres), arrondies à 500&nbsp;€. En
dessous de {min_sample} offres avec salaire, aucune médiane n’est affichée&nbsp;: le site
indique seulement le nombre d’offres concernées. Ce sont les salaires des offres
diffusées, pas les salaires réels du marché&nbsp;: les entreprises qui affichent un salaire
ne forment pas un échantillon représentatif.</p>

<h2>Localisation</h2>
<p>Les villes sont normalisées&nbsp;: codes postaux convertis en commune, variantes
d’orthographe et de casse fusionnées («&nbsp;AVIGNON&nbsp;», «&nbsp;Six-Fours-Les-Plages&nbsp;»),
arrondissements de Marseille regroupés. Chaque commune est rattachée à son département
pour les pages départementales.</p>

<h2>Télétravail</h2>
<p>Le mode de travail vient uniquement de ce que déclare la source&nbsp;: <b>full
remote</b>, <b>hybride</b>, <b>télétravail ponctuel</b> ou <b>sur site</b>. Rien n’est
deviné à partir du texte de l’annonce&nbsp;: quand la source ne dit rien, l’offre est
comptée «&nbsp;non précisé&nbsp;» et sort des pourcentages. L’information est connue pour
{remote_pct}&nbsp;% des offres. Les pages «&nbsp;télétravail&nbsp;» listent les offres en full
remote.</p>

<h2>Technologies</h2>
<p>Les technologies (Python, React, AWS…) viennent de la liste d’outils que
l’entreprise renseigne elle-même sur l’offre, quand la source la fournit. Elles ne sont
pas extraites du texte libre, pour éviter les faux positifs («&nbsp;Go&nbsp;»,
«&nbsp;R&nbsp;», un outil cité en passant). Conséquence&nbsp;: {stack_pct}&nbsp;% des offres ont
une stack connue, et les pages par technologie ne couvrent que cette partie du marché.
Les outils non techniques (Excel, Notion, Slack…) sont ignorés.</p>

<h2>Contrats</h2>
<p>Les types de contrat, très hétérogènes selon les sources («&nbsp;FullTime&nbsp;»,
«&nbsp;Permanent Contract&nbsp;», «&nbsp;CDD - 7 mois&nbsp;»…), sont ramenés à une liste fermée&nbsp;:
CDI, CDD, Stage, Alternance, VIE, Freelance, Intérim, Temps partiel. Quand l’intitulé
parle explicitement de stage ou d’alternance, il l’emporte sur la source, qui étiquette
parfois ces postes «&nbsp;CDI&nbsp;».</p>

<h2>Entreprises</h2>
<p>Un même employeur apparaît sous plusieurs graphies selon les sources («&nbsp;SIGNE
+&nbsp;» / «&nbsp;Signe+&nbsp;»). Les noms sont rapprochés sur une clé sans casse, accents ni
ponctuation, et les offres regroupées sur une seule
<a href="{home}entreprise/">fiche entreprise</a> ({companies} entreprises recrutent en ce
moment). Les fiches sont complétées par les informations publiques de Welcome to the
Jungle, des annuaires régionaux et de la page LinkedIn de l’entreprise, avec des
corrections manuelles.</p>

<h2>Limites</h2>
<ul>
<li>Le site ne voit que les offres publiées en ligne&nbsp;: les recrutements par réseau,
cooptation ou cabinet n’apparaissent pas.</li>
<li>Les classifications sont automatiques et peuvent se tromper sur un intitulé ambigu.</li>
<li>Les volumes mesurent l’activité de publication, pas la santé d’une entreprise ou du
marché&nbsp;: une entreprise peut multiplier les offres pour un même besoin.</li>
</ul>
<p>Une erreur, une offre mal classée, une source à ajouter ou une demande de
retrait&nbsp;? Écrivez à <a href="mailto:hello@sudtechjobs.com">hello@sudtechjobs.com</a>.
Les données brutes sont publiques&nbsp;: <a href="{home}jobs.json">jobs.json</a>,
<a href="{home}feed.xml">flux RSS</a>, <a href="{home}dashboard.html">chiffres clés</a>.
Voir aussi <a href="{home}a-propos.html">qui est derrière le site</a>.</p>
""".format(upd=METHODO_UPDATED, gen=esc(generated), n=n, n_ats=st["n_ats"],
           direct=share("direct"), wttj=share("wttj"), ft=share("francetravail"),
           new_days=NEW_WINDOW_DAYS, new=st["new"], tomb=TOMBSTONE_DAYS,
           sal_pct=st["salary_pct"], min_sample=MIN_SAMPLE, remote_pct=st["remote_pct"],
           stack_pct=st["stack_pct"], companies=st["companies"], home=home)

    ld = {
        "@context": "https://schema.org",
        "@type": "WebPage",
        "name": "Méthodologie des données sudtechjobs",
        "url": canonical,
        "dateModified": generated,
        "about": {"@type": "Dataset", "name": "Offres d'emploi tech en PACA — sudtechjobs",
                  "url": SITE_URL + "/dashboard.html"},
        "publisher": {"@type": "Organization", "name": "sudtechjobs", "url": home},
    }
    body = """
<nav class="bc"><a href="{home}">Accueil</a> › Méthodologie</nav>
<h1>Méthodologie&nbsp;: comment sudtechjobs collecte les offres</h1>
<div class="legal">
{inner}
</div>
""".format(home=home, inner=inner)
    return shell(
        title="Méthodologie : comment sudtechjobs collecte les offres | sudtechjobs",
        description="Sources, fréquence de mise à jour, déduplication, offres expirées, "
                    "salaires, localisation, télétravail, technologies : comment sudtechjobs "
                    "collecte et nettoie les offres d'emploi tech en PACA.",
        canonical=canonical, head_extra=jsonld(ld), body=body)


# --------------------------------------------------------------------------- #
#  guides (FAQ articles — /guide-....html, site root)                        #
# --------------------------------------------------------------------------- #
# City -> hiring zone, for the geographic breakdown. Only the cities that show
# up often enough in salary-disclosed postings to be worth a bucket; anything
# else is left out of that breakdown rather than mis-bucketed.
SALARY_ZONES = {
    "Marseille / Aix-en-Provence": (
        "Marseille", "Aix-en-Provence", "Vitrolles", "Marignane", "Aubagne",
        "La Ciotat", "Six-Fours-les-Plages", "La Seyne-sur-Mer"),
    "Nice / Sophia Antipolis": (
        "Sophia Antipolis", "Nice", "Valbonne", "Cagnes-sur-Mer", "Biot"),
    "Toulon / Var": ("Toulon", "Saint-Tropez"),
}
CITY_ZONE = {c: z for z, cities in SALARY_ZONES.items() for c in cities}

MIN_SAMPLE = 5  # below this, show the count but skip median/range as unreliable


def _parse_salary_eur(s):
    """'Annuel de 45000 Euros à 55000 Euros' / '45000–50000 EUR' -> (lo, hi) or None."""
    if not s:
        return None
    nums = [int(n) for n in re.findall(r"\d+", s.replace(" ", "").replace("\xa0", ""))]
    nums = [n for n in nums if n > 5000]  # drop stray small numbers (e.g. a duration)
    if not nums:
        return None
    return min(nums), max(nums)


def _fmt_keur(v):
    v = round(v / 500) * 500  # round to the nearest 500€, salaries are rarely finer
    return ("%.1f k€" % (v / 1000)) if v % 1000 else ("%d k€" % (v // 1000))


def compute_salary_stats(jobs):
    """Recomputed on every build from the live feed — the guide never goes stale."""
    parsed = []
    for j in jobs:
        p = _parse_salary_eur(j.get("salary"))
        if not p:
            continue
        lo, hi = p
        parsed.append({
            "mid": (lo + hi) / 2, "cat": j.get("category"),
            "exp": j.get("experience_min_years") or 0,
            "zone": CITY_ZONE.get(j.get("city")),
        })

    def stat(rows):
        n = len(rows)
        if n == 0:
            return {"n": 0}
        vals = sorted(r["mid"] for r in rows)
        return {"n": n, "median": statistics.median(vals),
                "lo": min(vals), "hi": max(vals)}

    by_cat = {}
    for cat in CATS:
        by_cat[cat] = stat([r for r in parsed if r["cat"] == cat])

    eng = [r for r in parsed if r["cat"] == "eng"]

    def exp_bucket(r):
        if r["exp"] < 2:
            return "junior"
        if r["exp"] < 5:
            return "confirme"
        return "senior"

    by_exp = {}
    for b in ("junior", "confirme", "senior"):
        by_exp[b] = stat([r for r in eng if exp_bucket(r) == b])

    by_zone = {}
    for zone in SALARY_ZONES:
        by_zone[zone] = stat([r for r in eng if r["zone"] == zone])

    return {
        "n_total": len(jobs), "n_salary": len(parsed),
        "overall": stat(parsed), "by_cat": by_cat,
        "by_exp": by_exp, "by_zone": by_zone,
    }


def _stat_line(label, s):
    if s["n"] < MIN_SAMPLE:
        return "<li><b>%s</b> — seulement %d offre%s avec salaire affiché, pas assez pour un chiffre fiable.</li>" % (
            esc(label), s["n"], "s" if s["n"] > 1 else "")
    return ("<li><b>%s</b> — médiane <b>%s</b> brut/an (%s offres, de %s à %s)</li>"
            % (esc(label), _fmt_keur(s["median"]), s["n"],
               _fmt_keur(s["lo"]), _fmt_keur(s["hi"])))


def render_salary_guide(jobs, generated):
    slug = "guide-salaires-tech-paca"
    canonical = "%s/%s.html" % (SITE_URL, slug)
    st = compute_salary_stats(jobs)
    ov = st["overall"]
    pct = round(100 * st["n_salary"] / st["n_total"]) if st["n_total"] else 0

    cat_list = "".join(
        _stat_line(CATS[cat][0], st["by_cat"][cat])
        for cat in ("eng", "devops", "cybersecurite", "architecte", "qa", "data", "product", "design", "tech-adjacent")
        if st["by_cat"][cat]["n"] > 0)
    exp_list = "".join(
        _stat_line(label, st["by_exp"][key]) for key, label in (
            ("junior", "Junior (moins de 2 ans d’expérience)"),
            ("confirme", "Confirmé (2 à 5 ans)"),
            ("senior", "Senior (5 ans et plus)"),
        ))
    zone_list = "".join(_stat_line(zone, st["by_zone"][zone]) for zone in SALARY_ZONES)

    faq = [
        ("Quel est le salaire moyen dans la tech en PACA en 2026 ?",
         "<p>Sur les offres actuellement diffusées sur sudtechjobs qui affichent un "
         "salaire (%d offres sur %d, soit %d%% du flux), la médiane tous métiers "
         "confondus se situe autour de <b>%s brut par an</b>, avec un éventail qui va "
         "typiquement de %s à %s selon le métier, l’expérience et l’entreprise.</p>"
         % (ov["n"], st["n_total"], pct, _fmt_keur(ov["median"]) if ov["n"] else "n/a",
            _fmt_keur(ov["lo"]) if ov["n"] else "n/a", _fmt_keur(ov["hi"]) if ov["n"] else "n/a")),

        ("Le salaire change-t-il selon le métier (dev, data, produit, design) ?",
         "<p>Oui, et c’est souvent l’écart le plus net. D’après les offres avec salaire "
         "affiché en ce moment&nbsp;:</p><ul class=\"faq-stats\">%s</ul>"
         "<p>Le design et le produit ont trop peu d’offres avec salaire affiché pour un "
         "chiffre fiable : ces métiers sont sous-représentés dans l’agrégat par rapport "
         "au développement, pas forcément moins bien payés.</p>" % cat_list),

        ("Quel est l’écart de salaire entre un profil junior et un profil senior ?",
         "<p>Sur les postes de développement (l’échantillon le plus large)&nbsp;:</p>"
         "<ul class=\"faq-stats\">%s</ul>"
         "<p>L’écart type entre profils est réel mais souvent plus resserré qu’attendu sur "
         "la médiane : l’expérience élargit surtout le haut de fourchette (les postes "
         "seniors les mieux payés) plutôt qu’elle ne déplace la médiane. Beaucoup de grilles "
         "d’ESN et de PME du Sud restent proches d’une bande commune, indépendamment du "
         "niveau affiché.</p>" % exp_list),

        ("Marseille, Aix, Nice, Sophia Antipolis, Toulon : où les salaires "
         "tech sont-ils les plus élevés en PACA ?",
         "<p>Sur les postes de développement, avec assez de volume pour comparer&nbsp;:</p>"
         "<ul class=\"faq-stats\">%s</ul>"
         "<p>Les écarts entre bassins d’emploi de la région restent faibles : la vraie "
         "différence de salaire en PACA se joue sur le métier, le niveau d’expérience et "
         "le type d’entreprise (ESN, scale-up, grand groupe), pas sur la ville.</p>"
         % zone_list),

        ("Le salaire tech en PACA est-il plus bas qu’à Paris ?",
         "<p>En valeur affichée, souvent un peu, notamment sur les postes seniors et les "
         "profils rares (data/IA, plateformes). L’écart se réduit une fois pris en compte "
         "le coût de la vie et du logement, nettement plus élevé en Île-de-France, et il "
         "s’efface presque complètement pour les postes en full remote payés au même "
         "niveau national. C’est justement l’argument de beaucoup d’entreprises du Sud "
         "pour attirer des candidats parisiens : le salaire net d’un côté, le cadre de vie "
         "de l’autre.</p>"),

        ("Le télétravail change-t-il le salaire proposé ?",
         "<p>Pas de règle générale observée dans les offres du Sud : un poste en télétravail "
         "partiel (2–3 jours) proposé par une entreprise locale suit en général la même "
         "grille que ses postes sur site. C’est surtout le <i>type</i> d’entreprise qui fait "
         "varier le niveau — une scale-up ou une entreprise parisienne qui recrute en full "
         "remote depuis le Sud aligne parfois ses salaires sur sa propre grille nationale, "
         "au-dessus de la médiane régionale.</p>"),

        ("Pourquoi autant d’offres n’affichent pas de salaire ?",
         "<p>Seule environ une offre sur quatre (%d%% du flux actuel) précise une "
         "fourchette. C’est une habitude française plus qu’un signal en soi : beaucoup "
         "d’entreprises du Sud (ESN, PME, grands groupes) ne communiquent le montant qu’en "
         "entretien. Ne pas afficher de salaire ne veut pas dire qu’il est bas — mais ça "
         "vaut le coup de le demander tôt dans le process pour ne pas perdre de temps.</p>"
         % pct),

        ("Comment ces chiffres sont-ils calculés ?",
         "<p>Ce guide n’est pas une étude de marché figée : les chiffres ci-dessus sont "
         "recalculés à chaque mise à jour du site, directement à partir des %d offres tech, "
         "data, produit et design actuellement diffusées sur sudtechjobs en PACA, parmi "
         "lesquelles %d affichent une fourchette de salaire exploitable. Un chiffre reposant "
         "sur moins de %d offres n’est pas publié tel quel : le nombre d’offres est indiqué à "
         "chaque fois pour que vous puissiez juger vous-même de sa fiabilité.</p>"
         % (st["n_total"], st["n_salary"], MIN_SAMPLE)),

        ("Comment négocier son salaire avec ces chiffres en main ?",
         "<p>Trois réflexes simples&nbsp;: comparez-vous d’abord au même métier (dev, data, "
         "produit…), pas à la moyenne tous métiers confondus qui ne veut rien dire pour vous "
         "personnellement&nbsp;; regardez la fourchette haute de votre tranche d’expérience, "
         "pas seulement la médiane, si votre stack ou votre séniorité sort du lot&nbsp;; et "
         "demandez le budget dès le premier échange quand l’offre n’en affiche pas — ça évite "
         "d’avancer dans un process pour découvrir un écart trop grand à la fin.</p>"),
    ]

    return (slug,) + _render_faq_guide(
        slug=slug, breadcrumb="Guide salaires tech PACA",
        h1="Quel salaire pour un poste tech en PACA en 2026&nbsp;? (dev, data, produit, design)",
        intro="Développeur, data/IA, produit, design&nbsp;: combien ça paie à Marseille, Aix, "
              "Nice, Sophia Antipolis ou Toulon&nbsp;? Ce guide répond aux questions les plus "
              "fréquentes à partir des offres réellement diffusées sur "
              "<a href=\"%s/\">sudtechjobs</a>, pas d’une étude de marché nationale hors-sol."
              % SITE_URL,
        faq=faq, generated=generated,
        links_html='<p class="sub">Vous voulez comparer directement des offres&nbsp;?'
                   '<a href="/emploi/eng.html">Développement</a> · '
                   '<a href="/emploi/data.html">Data / IA</a> · '
                   '<a href="/emploi/product.html">Produit</a> · '
                   '<a href="/emploi/design.html">Design</a>.</p>',
        title="Salaire tech en PACA en 2026 : dev, data, produit, design | sudtechjobs",
        description="Combien gagne un développeur, un data/IA, un product manager ou un "
                    "designer en PACA en 2026 ? Chiffres calculés à partir des offres "
                    "réellement diffusées sur sudtechjobs, par métier, expérience et ville.")


def _render_faq_guide(*, slug, breadcrumb, h1, intro, faq, generated, links_html,
                       title, description):
    """Shared scaffold for a data-backed FAQ guide: Q&A body + FAQPage JSON-LD."""
    canonical = "%s/%s.html" % (SITE_URL, slug)
    faq_html = "".join(
        '<h2 id="q%d">%s</h2>%s' % (i, esc(q), a) for i, (q, a) in enumerate(faq, 1))

    ld = {
        "@context": "https://schema.org",
        "@type": "FAQPage",
        "mainEntity": [{
            "@type": "Question", "name": q,
            "acceptedAnswer": {"@type": "Answer",
                               "text": re.sub(r"<[^>]+>", "", a).replace("&nbsp;", " ")},
        } for q, a in faq],
    }

    body = """
<nav class="bc"><a href="{home}">Accueil</a> › <a href="{home}guides/">Guides</a> › {breadcrumb}</nav>
<h1>{h1}</h1>
<div class="legal">
<p class="upd">Chiffres recalculés à chaque mise à jour du site — dernière génération&nbsp;: {gen}.</p>
<p class="sub">{intro}</p>
{faq}
{links}
<p class="sub"><a href="{home}guides/">← Tous les guides sudtechjobs</a></p>
</div>
""".format(home=SITE_URL + "/", breadcrumb=esc(breadcrumb), h1=h1, gen=esc(generated),
           intro=intro, faq=faq_html, links=links_html)

    card_title = h1.replace("&nbsp;", " ")
    html = shell(title=title, description=description, canonical=canonical,
                head_extra=jsonld(ld), body=body)
    return html, card_title, description


def _remote_bucket(j):
    r = j.get("remote") or j.get("remote_detail") or ""
    if r in REMOTE_FULL:
        return "remote"
    if r in ("hybride", "sur site", "ponctuel"):
        return r
    return None  # policy not disclosed


def compute_remote_stats(jobs):
    """Recomputed on every build, like compute_salary_stats — never goes stale."""
    def stat(rows):
        n = len(rows)
        known = [r for r in rows if r["bucket"]]
        n_known = len(known)
        if n_known == 0:
            return {"n": n, "n_known": 0}
        some_remote = sum(1 for r in known if r["bucket"] != "sur site")
        return {"n": n, "n_known": n_known,
                "pct_remote": round(100 * some_remote / n_known),
                "pct_full": round(100 * sum(1 for r in known if r["bucket"] == "remote") / n_known)}

    rows = [{"cat": j.get("category"), "bucket": _remote_bucket(j)} for j in jobs]

    by_cat = {cat: stat([r for r in rows if r["cat"] == cat]) for cat in CATS}

    top_remote = Counter()
    top_hybride = Counter()
    for j in jobs:
        b = _remote_bucket(j)
        if b == "remote":
            top_remote[j.get("company")] += 1
        elif b == "hybride":
            top_hybride[j.get("company")] += 1

    return {
        "overall": stat(rows), "by_cat": by_cat,
        "top_remote": [(c, n) for c, n in top_remote.most_common(6) if n >= 2],
        "top_hybride": [(c, n) for c, n in top_hybride.most_common(6) if n >= 3],
    }


def _remote_pct_line(label, s):
    if s.get("n_known", 0) < MIN_SAMPLE:
        return "<li><b>%s</b> — trop peu d’offres précisant leur politique de télétravail " \
               "pour un chiffre fiable.</li>" % esc(label)
    return ("<li><b>%s</b> — <b>%d%%</b> proposent au moins du télétravail ponctuel "
            "(dont %d%% en full remote), sur %d offres qui précisent leur politique.</li>"
            % (esc(label), s["pct_remote"], s["pct_full"], s["n_known"]))


def render_remote_guide(jobs, generated):
    slug = "guide-teletravail-tech-paca"
    st = compute_remote_stats(jobs)
    ov = st["overall"]
    pct_disclosed = round(100 * ov["n_known"] / ov["n"]) if ov["n"] else 0

    cat_list = "".join(
        _remote_pct_line(CATS[cat][0], st["by_cat"][cat])
        for cat in ("eng", "devops", "cybersecurite", "architecte", "qa", "data", "product", "design", "tech-adjacent")
        if st["by_cat"][cat]["n"] > 0)

    def company_list(rows, word):
        if not rows:
            return "pas assez d’offres pour dégager des entreprises récurrentes en ce moment"
        return ", ".join("<b>%s</b> (%d offre%s %s)" % (esc(c), n, "s" if n > 1 else "", word)
                          for c, n in rows)

    faq = [
        ("Quelle part des offres tech en PACA propose du télétravail ?",
         "<p>Sur les offres tech, data, produit et design actuellement diffusées sur "
         "sudtechjobs, %d%% précisent une politique de télétravail (le reste ne dit rien, "
         "voir plus bas). Parmi celles qui le précisent, <b>%d%%</b> proposent au moins du "
         "télétravail ponctuel — hybride, ponctuel ou full remote — et <b>%d%%</b> sont "
         "en full remote.</p>" % (pct_disclosed, ov.get("pct_remote", 0), ov.get("pct_full", 0))),

        ("Full remote, hybride, ponctuel : quelle est la différence, et qu’est-ce qui domine ?",
         "<p><b>Full remote</b>&nbsp;: le poste se fait entièrement à distance, aucun jour "
         "sur site imposé. <b>Hybride</b>&nbsp;: un rythme fixe de jours au bureau (souvent "
         "2 à 4 jours/semaine dans les offres du Sud). <b>Ponctuel</b>&nbsp;: télétravail "
         "possible occasionnellement, sans rythme fixe, à la discrétion du manager. En PACA, "
         "c’est <b>l’hybride qui domine largement</b> les offres qui précisent une politique "
         "— le full remote reste minoritaire, contrairement à ce qu’on voit parfois sur des "
         "boards nationaux dominés par des postes 100% à distance.</p>"),

        ("Le télétravail est-il plus fréquent pour un poste dev, data ou produit ?",
         "<p>Oui, nettement. D’après les offres qui précisent leur politique&nbsp;:</p>"
         "<ul class=\"faq-stats\">%s</ul>"
         "<p>Les postes produit et data ont proportionnellement plus de télétravail que le "
         "développement pur — une partie du développement en PACA passe par des ESN qui "
         "placent leurs consultants chez le client, ce qui pousse vers l’hybride ou le sur "
         "site plutôt que le full remote.</p>" % cat_list),

        ("Quelles entreprises proposent du full remote en PACA ?",
         "<p>Parmi les entreprises qui recrutent actuellement en full remote sur "
         "sudtechjobs&nbsp;: %s. Ce ne sont que les entreprises les plus présentes dans le "
         "flux du moment, pas une liste exhaustive ni figée — elle change avec les offres "
         "publiées.</p>" % company_list(st["top_remote"], "en full remote")),

        ("Quelles entreprises proposent le plus d’hybride, et à quel rythme ?",
         "<p>Sur le même principe, les entreprises les plus présentes en hybride en ce "
         "moment&nbsp;: %s. Le rythme exact (2, 3 ou 4 jours de télétravail) n’est presque "
         "jamais le même d’une entreprise à l’autre — il se négocie souvent en entretien "
         "plutôt qu’il n’est figé dans l’annonce, à demander explicitement si l’offre reste "
         "vague.</p>" % company_list(st["top_hybride"], "en hybride")),

        ("Pourquoi tant d’offres ne précisent pas leur politique de télétravail ?",
         "<p>Environ %d%% du flux actuel ne mentionne rien. C’est plus transparent que pour "
         "le salaire (où seule une offre sur quatre communique un montant), mais ça reste "
         "un angle mort fréquent&nbsp;: beaucoup de PME et d’ESN du Sud gèrent le télétravail "
         "au cas par cas plutôt que comme une politique affichée. Ne pas voir de mention ne "
         "veut pas dire « zéro télétravail » — ça vaut le coup de demander en entretien.</p>"
         % (100 - pct_disclosed)),

        ("Un poste « télétravail » en PACA est-il vraiment basé dans le Sud ?",
         "<p>Pas toujours. Une partie des offres en full remote proviennent d’entreprises "
         "dont le siège est ailleurs (souvent Paris) et qui recrutent à distance sans "
         "exiger de présence dans le Sud&nbsp;: le poste est ouvert aux candidats basés en "
         "PACA, mais l’équipe et les rares journées sur site, s’il y en a, seront ailleurs. "
         "Pour un poste réellement ancré dans l’écosystème local (rencontrer l’équipe, les "
         "meetups, les bureaux du Sud), l’hybride avec une ville PACA précisée est un "
         "signal plus fiable que « full remote » seul.</p>"),

        ("Comment filtrer uniquement les offres télétravail sur sudtechjobs ?",
         "<p>Le plus simple&nbsp;: la page <a href=\"/emploi/teletravail.html\">Emplois en "
         "télétravail</a>, ou le filtre télétravail directement sur la <a href=\"/\">page "
         "d’accueil</a>, à combiner avec un filtre métier ou ville pour restreindre encore "
         "plus.</p>"),
    ]

    return (slug,) + _render_faq_guide(
        slug=slug, breadcrumb="Guide télétravail tech PACA",
        h1="Télétravail dans la tech en PACA en 2026&nbsp;: quelles entreprises, quel rythme&nbsp;?",
        intro="Full remote, hybride, ponctuel&nbsp;: quelle part des offres tech du Sud propose "
              "vraiment du télétravail, et quelles entreprises recrutent en ce moment sans "
              "exiger d’être sur site&nbsp;? Réponses à partir des offres réellement diffusées "
              "sur <a href=\"%s/\">sudtechjobs</a>." % SITE_URL,
        faq=faq, generated=generated,
        links_html='<p class="sub">Voir directement les offres&nbsp;? '
                   '<a href="/emploi/teletravail.html">Télétravail</a>.</p>',
        title="Télétravail tech en PACA en 2026 : quelles entreprises, quel rythme | sudtechjobs",
        description="Full remote, hybride, ponctuel : quelle part des offres tech en PACA "
                    "propose du télétravail, pour quels métiers, et quelles entreprises "
                    "recrutent en ce moment sans exiger d'être sur site ?")


def compute_hiring_stats(jobs):
    """Recomputed on every build, like the other guides — a live snapshot, not a ranking."""
    counts = Counter()
    slug_by_company = {}
    for j in jobs:
        c = j.get("company")
        counts[c] += 1
        if j.get("_company_slug"):
            slug_by_company[c] = j["_company_slug"]

    by_cat = {cat: Counter() for cat in CATS}
    for j in jobs:
        cat = j.get("category")
        if cat in by_cat:
            by_cat[cat][j.get("company")] += 1

    by_zone = {zone: Counter() for zone in SALARY_ZONES}
    for j in jobs:
        z = CITY_ZONE.get(j.get("city"))
        if z:
            by_zone[z][j.get("company")] += 1

    return {
        "n_total": len(jobs), "n_companies": len(counts),
        "overall_top": counts.most_common(10),
        "by_cat_top": {cat: by_cat[cat].most_common(5) for cat in CATS},
        "by_zone_top": {zone: by_zone[zone].most_common(3) for zone in SALARY_ZONES},
        "slug_by_company": slug_by_company,
    }


def _company_link(name, slugs):
    slug = slugs.get(name)
    if slug:
        return '<a href="/entreprise/%s.html">%s</a>' % (esc(slug), esc(name))
    return "<b>%s</b>" % esc(name)


def render_hiring_guide(jobs, generated, hiring_hubs=()):
    slug = "guide-entreprises-qui-recrutent-tech-paca"
    st = compute_hiring_stats(jobs)
    slugs = st["slug_by_company"]

    def name_list(rows, with_n=True):
        if not rows:
            return "pas assez d’offres pour dégager une tendance nette en ce moment"
        return ", ".join(
            "%s%s" % (_company_link(c, slugs),
                      " (%d offre%s)" % (n, "s" if n > 1 else "") if with_n else "")
            for c, n in rows)

    top10_html = "<ol style=\"margin:6px 0 13px;padding-left:20px\">%s</ol>" % "".join(
        "<li>%s — %d offre%s ouvertes</li>" % (_company_link(c, slugs), n, "s" if n > 1 else "")
        for c, n in st["overall_top"])

    cat_list = "".join(
        "<li><b>%s</b> — %s</li>" % (esc(CATS[cat][0]), name_list(st["by_cat_top"][cat]))
        for cat in ("eng", "devops", "cybersecurite", "architecte", "qa", "data", "product", "design", "tech-adjacent")
        if st["by_cat_top"][cat])

    zone_list = "".join(
        "<li><b>%s</b> — %s</li>" % (esc(zone), name_list(st["by_zone_top"][zone]))
        for zone in SALARY_ZONES if st["by_zone_top"][zone])

    faq = [
        ("Quelles entreprises tech recrutent le plus en PACA en ce moment ?",
         "<p>Sur les %d offres tech, data, produit et design actuellement diffusées sur "
         "sudtechjobs (réparties sur %d entreprises), les 10 employeurs avec le plus "
         "d’offres ouvertes en ce moment&nbsp;:</p>%s"
         "<p>C’est un volume d’offres publiées, pas un classement qualité employeur ni une "
         "recommandation&nbsp;: une grosse entreprise avec beaucoup de turnover peut publier "
         "plus d’offres qu’une petite boîte qui recrute rarement mais dans de bonnes "
         "conditions.</p>" % (st["n_total"], st["n_companies"], top10_html)),

        ("Ce classement est-il figé ?",
         "<p>Non, il est recalculé à chaque mise à jour du site à partir des offres "
         "réellement en ligne&nbsp;: une entreprise qui pourvoit ses postes ou arrête de "
         "recruter en sort, une autre qui ouvre une campagne de recrutement y entre. Ce "
         "n’est pas une liste d’entreprises figée à surveiller une fois pour toutes.</p>"),

        ("Qui recrute le plus en développement, data ou produit ?",
         "<p>Le classement change sensiblement selon le métier&nbsp;:</p><ul>%s</ul>"
         "<p>Les gros volumes en développement viennent surtout de l’industrie (défense, "
         "naval) et des ESN&nbsp;; la data et le produit sont davantage portés par des "
         "éditeurs et des scale-ups.</p>" % cat_list),

        ("Marseille, Aix, Sophia Antipolis, Toulon : les mêmes entreprises "
         "recrutent-elles partout ?",
         "<p>Non, chaque bassin d’emploi a sa propre dominante&nbsp;:</p><ul>%s</ul>"
         "<p>C’est souvent plus révélateur que le classement global&nbsp;: une entreprise "
         "très présente dans le top 10 national du Sud peut être quasi absente d’une ville "
         "donnée, et inversement.</p>" % zone_list),

        ("Pourquoi des groupes industriels comme Thales ou Naval Group apparaissent "
         "dans une recherche « tech » ?",
         "<p>Parce qu’ils en sont, dans le Sud plus qu’ailleurs&nbsp;: Sophia Antipolis et "
         "le bassin toulonnais concentrent une grosse activité d’ingénierie logicielle "
         "embarquée, systèmes et cybersécurité pour la défense et le naval — des postes de "
         "développeur, d’ingénieur systèmes ou de data au même titre qu’en startup, "
         "simplement chez un industriel plutôt qu’un éditeur. Le classement les inclut "
         "parce que le poste est réellement technique, pas parce que l’entreprise est "
         "labellisée « tech ».</p>"),

        ("ESN vs entreprises qui recrutent en direct : comment les distinguer "
         "dans cette liste ?",
         "<p>Une bonne partie du volume vient de sociétés de conseil informatique (ESN) qui "
         "recrutent pour ensuite placer le profil chez un client — Sopra Steria, Capgemini, "
         "CGI, Groupe SII, Atos, Keyrus ou eXalt en sont des exemples connus. En face, des "
         "entreprises comme Alan, Thales ou Naval Group recrutent en direct&nbsp;: vous "
         "travaillez pour elles, pas pour un client qu’elles vous affectent. Ni l’un ni "
         "l’autre n’est un meilleur choix dans l’absolu&nbsp;: l’ESN donne de la variété de "
         "missions et souvent plus de flexibilité géographique, le direct donne plus de "
         "visibilité sur le produit final et l’équipe. À vérifier en entretien si l’intitulé "
         "de poste ne le précise pas.</p>"),

        ("Comment être alerté quand une de ces entreprises publie une nouvelle offre ?",
         "<p>La fiche de chaque entreprise (accessible depuis <a href=\"/entreprise/\">la "
         "liste des entreprises</a>) liste ses offres du moment. Pour ne rien rater "
         "automatiquement&nbsp;: une alerte email sur une recherche enregistrée (bouton "
         "« recevoir ces offres par email » sur la page d’accueil), ou le "
         "<a href=\"/feed.xml\">flux RSS</a> de sudtechjobs.</p>"),
    ]

    return (slug,) + _render_faq_guide(
        slug=slug, breadcrumb="Guide entreprises qui recrutent",
        h1="Quelles entreprises tech recrutent le plus en PACA en 2026&nbsp;?",
        intro="Thales, Naval Group, Alan, Sopra Steria, Capgemini&nbsp;: qui recrute vraiment "
              "dans la tech en PACA en ce moment, pour quels métiers et dans quelle ville&nbsp;? "
              "Classement calculé à partir des offres réellement diffusées sur "
              "<a href=\"%s/\">sudtechjobs</a>, pas d’un baromètre marque employeur." % SITE_URL,
        faq=faq, generated=generated,
        links_html=('<h2>Qui recrute dans votre ville&nbsp;?</h2><div class="facets">%s</div>'
                    % "".join('<a href="/%s/%s.html">Entreprises qui recrutent %s</a>'
                              % (HIRING_DIR, h[0], esc(h[2])) for h in hiring_hubs)
                    if hiring_hubs else "")
                   + '<p class="sub">Voir directement les offres&nbsp;? '
                   '<a href="/entreprise/">Toutes les entreprises</a>.</p>',
        title="Quelles entreprises tech recrutent le plus en PACA en 2026 | sudtechjobs",
        description="Thales, Naval Group, Alan, Sopra Steria, Capgemini : classement des "
                    "entreprises qui recrutent le plus dans la tech en PACA en ce moment, "
                    "par métier et par ville, calculé à partir des offres réelles.")


# --------------------------------------------------------------------------- #
#  "Quelles entreprises tech recrutent à <ville> ?" — one page per hiring hub  #
# --------------------------------------------------------------------------- #
# Company-first counterpart of /emploi/<ville>.html (which is offer-first): who
# the employers are, ESN vs direct, startups vs groups, which métiers each one
# hires for. A hub groups the towns a searcher means by that name (Valbonne and
# Biot are "Sophia Antipolis", Ollioules is Toulon's tech park). Pages below
# MIN_HIRING_COMPANIES aren't generated — a 2-company list isn't worth indexing;
# they appear on their own once the feed grows.
HIRING_DIR = "entreprises-qui-recrutent"
MIN_HIRING_COMPANIES = 5
HIRING_HUBS = [
    # slug, label, "à <label>" phrase, towns (slugify'd, prefix match), area note
    ("marseille", "Marseille", "à Marseille",
     ("marseille", "aubagne", "la-ciotat", "gemenos", "vitrolles", "marignane",
      "la-penne-sur-huveaune", "penne-sur-huveaune", "les-pennes-mirabeau"),
     "Marseille et sa périphérie (Vitrolles, Marignane, Aubagne, La Ciotat, Gémenos)"),
    ("aix-en-provence", "Aix-en-Provence", "à Aix-en-Provence",
     ("aix-en-provence", "ais-en-provence", "meyreuil", "rousset", "fuveau",
      "saint-paul-les-durance", "venelles", "gardanne"),
     "Aix-en-Provence, Les Milles et le pays d’Aix (Rousset, Meyreuil, Cadarache)"),
    ("sophia-antipolis", "Sophia Antipolis", "à Sophia Antipolis",
     ("sophia-antipolis", "valbonne", "biot", "mougins", "antibes"),
     "la technopole de Sophia Antipolis (Valbonne, Biot, Mougins, Antibes)"),
    ("nice", "Nice", "à Nice",
     ("nice", "cagnes-sur-mer", "carros", "la-trinite", "saint-laurent-du-var"),
     "Nice et sa métropole (Carros, Cagnes-sur-Mer, Saint-Laurent-du-Var)"),
    ("toulon", "Toulon", "à Toulon",
     ("toulon", "ollioules", "la-seyne-sur-mer", "six-fours-les-plages", "la-garde",
      "la-valette-du-var", "valette-du-var", "hyeres", "sanary-sur-mer"),
     "Toulon et sa métropole (Ollioules, La Seyne-sur-Mer, Six-Fours, La Garde)"),
    ("cannes", "Cannes", "à Cannes", ("cannes", "le-cannet", "mandelieu"),
     "Cannes et Le Cannet"),
    ("avignon", "Avignon", "à Avignon",
     ("avignon", "le-pontet", "sorgues", "orange", "carpentras", "cavaillon"),
     "Avignon et le Vaucluse"),
]
# company.type (build_companies.company_type) -> family used on the page
TYPE_FAMILY = {"ESN / conseil": "esn", "Startup": "startup", "Scale-up / PME": "startup",
               "ETI": "groupe", "Grand groupe": "groupe"}


def _in_hub(city, towns):
    s = slugify(city or "")
    return bool(s) and any(s == t or s.startswith(t + "-") for t in towns)


def compute_city_hiring(jobs, towns):
    """Per-company rollup of the offers located in one hub — live snapshot."""
    now = datetime.now(timezone.utc)
    by_co = {}
    for j in jobs:
        if not _in_hub(j.get("city"), towns):
            continue
        by_co.setdefault(j.get("company") or "—", []).append(j)
    rows = []
    for name, cj in by_co.items():
        crec = cj[0].get("_company") or {}
        prof = crec.get("profile") or {}
        seen = [d for d in (_parse_iso(j.get("first_seen") or j.get("published_at"))
                            for j in cj) if d]
        sal = [p for p in (_parse_salary_eur(j.get("salary")) for j in cj) if p]
        cats = Counter(j.get("category") for j in cj if j.get("category") in CATS)
        towns_here = Counter(j.get("city") for j in cj)
        rows.append({
            "name": name, "display": _display_name(name), "n": len(cj),
            "slug": cj[0].get("_company_slug"),
            "logo": crec.get("logo") or cj[0].get("logo"),
            "type": crec.get("type"), "family": TYPE_FAMILY.get(crec.get("type")),
            "sector": (prof.get("sectors") or [None])[0],
            "headcount": prof.get("headcount"),
            "ecosystem": (crec.get("ecosystems") or [None])[0],
            "cats": cats.most_common(),
            "towns": [t for t, _ in towns_here.most_common()],
            "newest_days": min((now - d).days for d in seen) if seen else None,
            "new_7d": sum(1 for d in seen if (now - d).days <= 7),
            "salary": (min(lo for lo, _ in sal), max(hi for _, hi in sal)) if sal else None,
            "remote": sum(1 for j in cj if (j.get("remote") or "") in REMOTE_FULL
                          or (j.get("remote_detail") or "") in ("full remote", "hybride")),
            "jobs": cj,
        })
    rows.sort(key=lambda r: (-r["n"], r["display"].lower()))
    return rows


def _hiring_co_li(r):
    meta = []
    meta.append('<span><b>%s</b></span>' % _plural(r["n"], "offre"))
    for cat, n in r["cats"][:3]:
        meta.append('<span class="tag %s">%s · %d</span>' % (cat, esc(CATS[cat][1]), n))
    if r["salary"]:
        lo, hi = r["salary"]
        meta.append('<span class="sal">%s</span>' % esc(
            _fmt_keur(lo) if lo == hi else "%s – %s" % (_fmt_keur(lo), _fmt_keur(hi))))
    if r["remote"]:
        meta.append("<span>%d en hybride / remote</span>" % r["remote"])
    if r["newest_days"] is not None and r["newest_days"] <= 7:
        meta.append('<span class="new">offre publiée cette semaine</span>')
    sector = r["sector"]
    if sector and r["family"] == "esn" and re.search(r"ESN|conseil", sector, re.I):
        sector = None   # "ESN / conseil · ESN / conseil en ingénierie" says it twice
    facts = " · ".join(esc(x) for x in [
        r["type"], sector,
        _fmt_headcount(r["headcount"]) if r["headcount"] else None,
        r["ecosystem"],
    ] if x)
    where = ", ".join(r["towns"][:3])
    href = "../entreprise/%s.html" % r["slug"] if r["slug"] else None
    title = ('<a href="%s">%s</a>' % (href, esc(r["display"])) if href else esc(r["display"]))
    return (
        '<li class="job"><div class="head">{logo}<div class="info">'
        '<div class="t">{title}</div><div class="co">{facts}{sep}{where}</div>'
        '</div></div><div class="meta">{meta}</div></li>'
    ).format(logo=_logo_html(r["logo"], r["display"], "logo"), title=title,
             facts=facts, sep=" · " if facts and where else "", where=esc(where),
             meta="".join(meta))


def _hiring_name_list(rows, max_n=6):
    out = []
    for r in rows[:max_n]:
        nm = esc(r["display"])
        if r["slug"]:
            nm = '<a href="../entreprise/%s.html">%s</a>' % (r["slug"], nm)
        out.append("%s (%d)" % (nm, r["n"]))
    return _fr_join(out)


def render_city_hiring(hub, rows, generated, live_facets, other_hubs):
    slug, label, at, _towns, area = hub
    n_jobs = sum(r["n"] for r in rows)
    n_co = len(rows)
    canonical = "%s/%s/%s.html" % (SITE_URL, HIRING_DIR, slug)
    fam = {k: [r for r in rows if r["family"] == k] for k in ("esn", "startup", "groupe")}
    fam_jobs = {k: sum(r["n"] for r in v) for k, v in fam.items()}
    new_co = [r for r in rows if r["new_7d"]]
    top = rows[0]

    def kpi(value, lab):
        return '<div class="kpi"><b>%s</b><span>%s</span></div>' % (esc(str(value)), esc(lab))
    kpis = [kpi(n_co, "entreprises qui recrutent"), kpi(n_jobs, "offres ouvertes")]
    if new_co:
        kpis.append(kpi(len(new_co), "ont publié cette semaine"))
    if fam_jobs["esn"]:
        kpis.append(kpi("%d %%" % round(100 * fam_jobs["esn"] / n_jobs), "des offres en ESN"))
    stats = ('<div class="card city-stats"><div class="kpi-grid">%s</div>'
             '<p class="evo">Périmètre&nbsp;: %s. Mis à jour le %s.</p></div>'
             % ("".join(kpis), esc(area), esc(generated)))

    # ---- who hires for which métier
    cat_blocks = []
    for cat in CATS:
        rc = sorted(((r, dict(r["cats"]).get(cat, 0)) for r in rows), key=lambda x: -x[1])
        rc = [(r, n) for r, n in rc if n]
        if not rc:
            continue
        names = []
        for r, n in rc[:6]:
            nm = esc(r["display"])
            if r["slug"]:
                nm = '<a href="../entreprise/%s.html">%s</a>' % (r["slug"], nm)
            names.append("%s (%d)" % (nm, n))
        cat_blocks.append("<li><b>%s</b> — %s</li>" % (esc(CATS[cat][0]), _fr_join(names)))

    # ---- FAQ (answers computed from the rows above)
    faq = []
    top5 = _hiring_name_list(rows, 5)
    faq.append((
        "Quelles entreprises tech recrutent le plus %s ?" % at,
        "<p>%s entreprises publient en ce moment %s offres tech, data, produit ou design %s "
        "sur sudtechjobs. Celles qui ont le plus de postes ouverts&nbsp;: %s.</p>"
        "<p>C’est un volume d’offres publiées, pas un classement de qualité employeur.</p>"
        % (n_co, n_jobs, at, top5)))
    if fam["esn"]:
        direct = [r for r in rows if r["family"] != "esn"]
        a = ("<p>%d des %d offres (%d %%) viennent de sociétés de conseil (ESN)&nbsp;: %s. "
             "Elles recrutent pour placer le profil en mission chez un client. "
             % (fam_jobs["esn"], n_jobs, round(100 * fam_jobs["esn"] / n_jobs),
                _hiring_name_list(fam["esn"], 5)))
        if direct:
            a += ("Le reste vient d’employeurs que sudtechjobs n’a pas identifiés comme ESN, "
                  "dont %s — à confirmer en entretien si le poste est en direct ou en "
                  "mission." % _hiring_name_list(direct, 5))
        faq.append(("Les offres tech %s viennent-elles surtout d’ESN ?" % at, a + "</p>"))
    if fam["startup"]:
        faq.append((
            "Quelles startups et PME tech recrutent %s ?" % at,
            "<p>Parmi les entreprises de moins de 250 salarié·es qui recrutent %s en ce "
            "moment&nbsp;: %s.</p>" % (at, _hiring_name_list(fam["startup"], 8))))
    if fam["groupe"]:
        faq.append((
            "Quels grands groupes recrutent des profils tech %s ?" % at,
            "<p>Côté grands groupes et ETI&nbsp;: %s.</p>" % _hiring_name_list(fam["groupe"], 8)))
    if new_co:
        faq.append((
            "Qui a publié de nouvelles offres tech %s cette semaine ?" % at,
            "<p>%s %s mis en ligne au moins une nouvelle offre %s ces 7 derniers jours"
            "&nbsp;: %s.</p>" % (
                _plural(len(new_co), "entreprise"), "ont" if len(new_co) > 1 else "a", at,
                _fr_join("%s (%s)" % (
                    ('<a href="../entreprise/%s.html">%s</a>' % (r["slug"], esc(r["display"]))
                     if r["slug"] else esc(r["display"])),
                    _plural(r["new_7d"], "nouvelle offre").replace("nouvelle offres", "nouvelles offres"))
                    for r in new_co[:10]))))
    sal_rows = [r for r in rows if r["salary"]]
    if sal_rows:
        faq.append((
            "Quelles entreprises affichent un salaire %s ?" % at,
            "<p>%d des %d entreprises affichent un salaire sur au moins une offre %s&nbsp;: %s. "
            "Pour les médianes par métier, voir le <a href=\"/guide-salaires-tech-paca.html\">"
            "guide des salaires tech en PACA</a>.</p>" % (
                len(sal_rows), n_co, at, _fr_join(
                    "%s (%s)" % (esc(r["display"]), esc(
                        _fmt_keur(r["salary"][0]) if r["salary"][0] == r["salary"][1]
                        else "%s – %s" % (_fmt_keur(r["salary"][0]), _fmt_keur(r["salary"][1]))))
                    for r in sal_rows[:6]))))
    faq_html, faq_ld = _faq_html_ld(faq)

    ld = {
        "@context": "https://schema.org", "@type": "ItemList",
        "name": "Entreprises tech qui recrutent %s" % at,
        "itemListElement": [
            {"@type": "ListItem", "position": i + 1, "name": r["display"],
             **({"url": "%s/entreprise/%s.html" % (SITE_URL, r["slug"])} if r["slug"] else {})}
            for i, r in enumerate(rows)],
    }

    emploi_slug = slugify(label)
    links = []
    if emploi_slug in live_facets:
        links.append('<a href="../emploi/%s.html">Toutes les offres tech %s</a>'
                     % (emploi_slug, esc(at)))
    links.extend('<a href="%s.html">Entreprises qui recrutent %s</a>' % (h[0], esc(h[2]))
                 for h in other_hubs if h[0] != slug)
    links.append('<a href="../guide-entreprises-qui-recrutent-tech-paca.html">'
                 'Qui recrute en PACA</a>')

    body = """
<nav class="bc"><a href="{home}">Accueil</a> › <a href="{home}guides/">Guides</a> › <a href="{home}guide-entreprises-qui-recrutent-tech-paca.html">Entreprises qui recrutent</a> › {label}</nav>
<h1>Quelles entreprises tech recrutent {at}&nbsp;?</h1>
<p class="sub">{n_co} entreprises recrutent en ce moment des développeurs, profils data, produit
ou design {at}&nbsp;: {top_name} en tête avec {top_n} offres. Liste calculée chaque jour à partir
des offres réellement en ligne, pas d’un annuaire. <a href="#liste">Voir les {n_co} entreprises ↓</a></p>
{stats}
<div class="card ed-block"><h2>Qui recrute quel métier {at}&nbsp;?</h2><ul>{cat_blocks}</ul></div>
<h2 class="list-title" id="liste">Les {n_co} entreprises qui recrutent {at}</h2>
<ul class="jobs">{lis}</ul>
{faq}
<h2>Voir aussi</h2>
<div class="facets">{links}</div>
""".format(home=SITE_URL + "/", label=esc(label), at=esc(at), n_co=n_co,
           top_name=esc(top["display"]), top_n=top["n"], stats=stats,
           cat_blocks="".join(cat_blocks), lis="".join(_hiring_co_li(r) for r in rows),
           faq=faq_html, links="".join(links))

    title = "Entreprises tech qui recrutent %s en %s" % (at, generated[:4] or "2026")
    if len(title) + len(" | sudtechjobs") <= TITLE_MAX:
        title += " | sudtechjobs"
    desc = ("%d entreprises tech recrutent %s : %s… %d offres dev, data, produit & design, "
            "ESN ou en direct. Mis à jour chaque jour." % (
                n_co, at, ", ".join(r["display"] for r in rows[:3]), n_jobs))
    return shell(title=title, description=desc, canonical=canonical,
                 head_extra=jsonld(ld) + (jsonld(faq_ld) if faq_ld else ""), body=body)


# --------------------------------------------------------------------------- #
#  Baromètre mensuel — /barometre/<mois>-<année>.html                          #
# --------------------------------------------------------------------------- #
# One dated page per month, computed from data/offer_ledger.json (history.py):
# every offer with the first/last day it was live, kept for a year, so a past
# month stays recomputable after its offers are gone. Honesty rules, because
# the feed's coverage grew while the site was young:
#   - the launch month (ledger starts inside it) is a snapshot only: its
#     "new"/"closed" flows are the site's own ramp-up, not the market's;
#   - the month in progress is provisional and never compared;
#   - month-over-month deltas only between two complete, non-launch months.
LEDGER = os.path.join(DATA, "offer_ledger.json")
BARO_DIR = "barometre"
BARO_MIN_SAL = 20      # min salaried offers for a median, overall
BARO_MIN_SAL_CAT = 10  # ... and per métier
CONTRACT_ORDER = ("CDI", "Stage", "Alternance", "CDD", "Freelance")


def _month_slug(y, m):
    return "%s-%d" % (MOIS_FR[m - 1], y)


def _month_label(y, m):
    return "%s %d" % (MOIS_FR[m - 1], y)


def _month_bounds(y, m):
    start = "%04d-%02d-01" % (y, m)
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    end = (datetime(ny, nm, 1) - timedelta(days=1)).date().isoformat()
    return start, end


def _hub_of(city):
    for hub in HIRING_HUBS:
        if _in_hub(city, hub[3]):
            return hub[1]
    return "Télétravail (sans ville)" if city == "Remote" else "Reste de la région"


def _remote_of(r):
    v = (r.get("remote") or "").lower()
    if v in REMOTE_FULL:
        return "Full remote"
    if v in ("hybride", "ponctuel"):
        return "Hybride / ponctuel"
    if v == "sur site":
        return "Sur site"
    return None


def compute_month(ledger, y, m, ledger_start, ledger_last):
    start, end = _month_bounds(y, m)
    act = [r for r in ledger if r["first_seen"] <= end and r["last_seen"] >= start]
    launch = ledger_start > start
    in_progress = ledger_last <= end
    flows = not launch
    new = [r for r in act if r["first_seen"] >= start] if flows else []
    closed = ([r for r in act if r["last_seen"] <= end and r["last_seen"] < ledger_last]
              if flows else [])
    companies = Counter(r.get("company") for r in act if r.get("company"))
    new_companies = []
    if flows:
        before = {r.get("company") for r in ledger if r["first_seen"] < start}
        nc = Counter(r.get("company") for r in new if r.get("company") not in before)
        new_companies = nc.most_common()
    sal = [p for p in (_parse_salary_eur(r.get("salary")) for r in act) if p]
    sal_mid = [(lo + hi) / 2 for lo, hi in sal]
    sal_by_cat = {}
    for cat in CATS:
        vals = [(lo + hi) / 2 for r in act if r.get("category") == cat
                for p in [_parse_salary_eur(r.get("salary"))] if p for lo, hi in [p]]
        if len(vals) >= BARO_MIN_SAL_CAT:
            sal_by_cat[cat] = (statistics.median(vals), len(vals))
    contracts = Counter()
    for r in act:
        c = r.get("contract") or ""
        contracts[c if c in CONTRACT_ORDER else ("Autre" if c else "Non précisé")] += 1
    return {
        "y": y, "m": m, "start": start, "end": end, "launch": launch,
        "in_progress": in_progress, "flows": flows,
        "n": len(act), "n_new": len(new), "n_closed": len(closed),
        "n_companies": len(companies), "top_companies": companies.most_common(10),
        "new_companies": new_companies,
        "by_cat": Counter(r.get("category") for r in act if r.get("category") in CATS),
        "by_hub": Counter(_hub_of(r.get("city")) for r in act),
        "remote": Counter(x for x in (_remote_of(r) for r in act) if x),
        "contracts": contracts,
        "sal_n": len(sal_mid),
        "sal_median": statistics.median(sal_mid) if len(sal_mid) >= BARO_MIN_SAL else None,
        "sal_by_cat": sal_by_cat,
        "first_day": max(start, ledger_start), "last_day": min(end, ledger_last),
    }


def _bars(counter, total, labels=None, deltas=None, links=None):
    if not counter:
        return ""
    maxn = max(counter.values())
    items = []
    for k, v in counter.most_common():
        lbl = esc((labels or {}).get(k, k))
        if links and links.get(k):
            lbl = '<a href="%s">%s</a>' % (links[k], lbl)
        d = ""
        if deltas is not None and k in deltas:
            dv = deltas[k]
            d = ' <em class="%s">%s%d %%</em>' % ("down" if dv < 0 else "up",
                                                  "+" if dv >= 0 else "", dv)
        items.append('<li style="--pct:%d%%"><i></i><b>%s%s</b><span>%d · %d %%</span></li>'
                     % (round(100 * v / maxn), lbl, d, v, round(100 * v / total)))
    return '<ul class="bars">%s</ul>' % "".join(items)


def _pct_deltas(cur, prev):
    return {k: round(100 * (cur[k] - prev[k]) / prev[k]) for k in cur if prev.get(k)}


def _co_link(name, slugs):
    sl = slugs.get(_company_key(name))
    nm = esc(_display_name(name))
    return '<a href="../entreprise/%s.html">%s</a>' % (sl, nm) if sl else nm


def render_barometre(st, prev, months, slugs, generated):
    y, m = st["y"], st["m"]
    label = _month_label(y, m)
    slug = _month_slug(y, m)
    canonical = "%s/%s/%s.html" % (SITE_URL, BARO_DIR, slug)
    n = st["n"] or 1
    compare = (prev is not None and not st["in_progress"] and not st["launch"]
               and not prev["launch"])
    cat_labels = {k: CATS[k][0] for k in CATS}
    first_day = datetime.strptime(st["first_day"], "%Y-%m-%d")
    last_day = datetime.strptime(st["last_day"], "%Y-%m-%d")

    def fr_date(d):
        return "%d %s %d" % (d.day, MOIS_FR[d.month - 1], d.year)

    if st["launch"]:
        status = ("Premier mois de suivi&nbsp;: le site a commencé à enregistrer les offres le "
                  "%s. Ce mois sert de point de départ — les entrées/sorties d’offres et les "
                  "comparaisons démarrent avec le mois suivant." % fr_date(first_day))
    elif st["in_progress"]:
        status = ("Mois en cours&nbsp;: chiffres provisoires au %s, recalculés chaque jour. "
                  "L’édition devient définitive le 1<sup>er</sup> du mois suivant."
                  % fr_date(last_day))
    else:
        status = "Mois clos&nbsp;: chiffres définitifs du %s au %s." % (
            fr_date(first_day), fr_date(last_day))

    top_cat, top_cat_n = st["by_cat"].most_common(1)[0] if st["by_cat"] else (None, 0)
    hubs_named = [(h, v) for h, v in st["by_hub"].most_common()
                  if h not in ("Reste de la région", "Télétravail (sans ville)")]
    lead = ["En %s, <b>%d offres tech</b> (développement, data, produit, design, IT) ont été "
            "en ligne en Provence-Alpes-Côte d’Azur, publiées par <b>%d entreprises</b>."
            % (label, st["n"], st["n_companies"])]
    if top_cat:
        lead.append("Le développement logiciel reste le premier métier recherché"
                    if top_cat == "eng" else "Le premier métier recherché est %s" % CAT_PHRASE[top_cat])
        lead[-1] += " (%d %% des offres)." % round(100 * top_cat_n / n)
    if hubs_named:
        lead.append("%s concentre %d %% des offres%s." % (
            hubs_named[0][0], round(100 * hubs_named[0][1] / n),
            (", devant %s (%d %%)" % (hubs_named[1][0], round(100 * hubs_named[1][1] / n)))
            if len(hubs_named) > 1 else ""))
    if st["top_companies"]:
        c, v = st["top_companies"][0]
        lead.append("Premier recruteur du mois&nbsp;: %s, avec %d offres." % (_co_link(c, slugs), v))
    if st["flows"]:
        lead.append("%d nouvelles offres ont été publiées%s." % (
            st["n_new"], " depuis le début du mois" if st["in_progress"] else " sur le mois"))
    if st["sal_median"]:
        lead.append("Salaire médian affiché&nbsp;: %s brut/an (sur %d offres avec salaire)."
                    % (_fmt_keur(st["sal_median"]), st["sal_n"]))
    if compare:
        dv = round(100 * (st["n"] - prev["n"]) / prev["n"]) if prev["n"] else 0
        lead.append("Par rapport à %s, le volume d’offres actives évolue de %s%d %%."
                    % (_month_label(prev["y"], prev["m"]), "+" if dv >= 0 else "", dv))

    def kpi(value, lab):
        return '<div class="kpi"><b>%s</b><span>%s</span></div>' % (value, esc(lab))
    kpis = [kpi(st["n"], "offres actives sur le mois"),
            kpi(st["n_companies"], "entreprises qui recrutent")]
    if st["flows"]:
        kpis.append(kpi(st["n_new"], "nouvelles offres"))
        if not st["in_progress"]:
            kpis.append(kpi(st["n_closed"], "offres retirées"))
        kpis.append(kpi(len(st["new_companies"]), "nouveaux recruteurs"))
    if st["sal_median"]:
        kpis.append(kpi(esc(_fmt_keur(st["sal_median"])), "salaire médian affiché"))

    sections = []
    cat_deltas = _pct_deltas(st["by_cat"], prev["by_cat"]) if compare else None
    sections.append('<div class="card ed-block"><h2>Offres par métier</h2>%s</div>' % _bars(
        st["by_cat"], n, cat_labels, cat_deltas,
        {k: "../emploi/%s.html" % slugify(k) for k in CATS}))
    hub_links = {h[1]: "../%s/%s.html" % (HIRING_DIR, h[0]) for h in HIRING_HUBS}
    sections.append('<div class="card ed-block"><h2>Offres par bassin d’emploi</h2>%s'
                    '<p class="ed-note">Chaque bassin regroupe sa ville et ses communes '
                    'voisines (Valbonne et Biot dans Sophia Antipolis, Ollioules dans Toulon…).'
                    '</p></div>' % _bars(st["by_hub"], n,
                                         deltas=_pct_deltas(st["by_hub"], prev["by_hub"])
                                         if compare else None, links=hub_links))
    top = "".join("<li>%s — %d offre%s</li>" % (_co_link(c, slugs), v, "s" if v > 1 else "")
                  for c, v in st["top_companies"])
    sections.append('<div class="card ed-block"><h2>Les 10 entreprises qui ont le plus recruté'
                    '</h2><ol>%s</ol><p class="ed-note">Volume d’offres publiées, pas un '
                    'classement de qualité employeur.</p></div>' % top)
    if st["new_companies"]:
        nc = st["new_companies"][:12]
        sections.append(
            '<div class="card ed-block"><h2>Nouveaux recruteurs du mois</h2><p>%d entreprises '
            'ont publié leur première offre tech du suivi en %s, dont %s.</p></div>'
            % (len(st["new_companies"]), esc(label),
               _fr_join("%s (%d)" % (_co_link(c, slugs), v) for c, v in nc)))
    rem_total = sum(st["remote"].values())
    contract_html = _bars(st["contracts"], n)
    remote_html = ""
    if rem_total >= 30:
        remote_html = ('<h2>Télétravail</h2>%s<p class="ed-note">Sur les %d offres qui précisent '
                       'leur politique de télétravail (%d %% du total).</p>'
                       % (_bars(st["remote"], rem_total), rem_total, round(100 * rem_total / n)))
    sections.append('<div class="card ed-block"><h2>Types de contrat</h2>%s%s</div>'
                    % (contract_html, remote_html))
    if st["sal_median"]:
        rows = "".join("<tr><td>%s</td><td>%s · %d offres</td></tr>" % (
            esc(CATS[c][0]), esc(_fmt_keur(v)), k)
            for c, (v, k) in sorted(st["sal_by_cat"].items(), key=lambda x: -x[1][0]))
        sections.append(
            '<div class="card ed-block"><h2>Salaires affichés</h2><p class="ed-big">%s</p>'
            '<p class="ed-note">Médiane brute annuelle sur %d offres avec salaire (%d %% des '
            'offres du mois).</p>%s<p class="ed-note">Par métier, à partir de %d offres avec '
            'salaire. Détail dans le <a href="../guide-salaires-tech-paca.html">guide des '
            'salaires</a>.</p></div>' % (
                esc(_fmt_keur(st["sal_median"])), st["sal_n"], round(100 * st["sal_n"] / n),
                ('<table class="ed-table"><tr><th>Métier</th><th>Médiane</th></tr>%s</table>'
                 % rows) if rows else "", BARO_MIN_SAL_CAT))

    others = []
    for o in months:
        if (o["y"], o["m"]) == (y, m):
            continue
        others.append('<a href="%s.html">%s</a>' % (_month_slug(o["y"], o["m"]),
                                                     esc(_month_label(o["y"], o["m"]).capitalize())))
    method = (
        "<p><b>Méthode.</b> Une offre compte pour le mois si elle a été en ligne sur "
        "sudtechjobs au moins un jour du mois (offres tech uniquement, entreprises situées en "
        "PACA ou recrutant en télétravail depuis la région). «&nbsp;Nouvelles&nbsp;» = vue "
        "pour la première fois ce mois-ci&nbsp;; «&nbsp;retirées&nbsp;» = disparue du site "
        "avant la fin du mois (pourvue, expirée ou retirée par l’employeur). Le périmètre de "
        "collecte s’enrichit au fil des mois (nouvelles sources, nouvelles entreprises "
        "suivies)&nbsp;: une hausse peut en partie venir de là. Sources et calculs détaillés "
        "dans la <a href=\"../methodologie.html\">méthodologie</a>.</p>")

    h1 = "Baromètre de l’emploi tech en PACA — %s" % label
    body = """
<nav class="bc"><a href="{home}">Accueil</a> › <a href="{home}{d}/">Baromètre</a> › {lab}</nav>
<h1>{h1}</h1>
<p class="sub">{status}</p>
<div class="card ed-lead"><p>{lead}</p></div>
<div class="kpi-grid">{kpis}</div>
<div class="ed-grid">{grid}</div>
{wide}
<div class="legal"><div class="note">{method}</div></div>
<h2>Autres éditions</h2>
<div class="facets">{others}<a href="../dashboard.html">Chiffres du jour</a><a href="../guides/">Guides</a></div>
""".format(home=SITE_URL + "/", d=BARO_DIR, lab=esc(label.capitalize()), h1=esc(h1),
           status=status, lead=" ".join(lead), kpis="".join(kpis),
           grid="".join(sections[:2]), wide="\n".join(sections[2:]),
           method=method, others="".join(others))

    ld = {"@context": "https://schema.org", "@type": "Article", "headline": h1,
          "inLanguage": "fr-FR", "datePublished": st["first_day"],
          "dateModified": generated or st["last_day"],
          "author": {"@type": "Organization", "name": "sudtechjobs", "url": SITE_URL + "/"},
          "mainEntityOfPage": canonical}
    desc = re.sub(r"<[^>]+>", "", " ".join(lead[:3])).replace("&nbsp;", " ")
    if len(desc) > 300:
        desc = desc[:300].rsplit(" ", 1)[0] + "…"
    de = "d’" if label[0] in "aeiouy" else "de "
    title = "Emploi tech PACA : le baromètre %s%s | sudtechjobs" % (de, label)
    return slug, shell(title=title, description=desc, canonical=canonical,
                       head_extra=jsonld(ld), body=body)


def render_barometre_hub(months, slugs_written):
    items = "".join(
        '<li><a href="{s}.html"><span class="t">{lab}</span><span class="co">{n} offres tech · '
        '{c} entreprises{note}</span></a></li>'.format(
            s=_month_slug(st["y"], st["m"]), lab=esc(_month_label(st["y"], st["m"]).capitalize()),
            n=st["n"], c=st["n_companies"],
            note=" · en cours" if st["in_progress"] else (" · mois de lancement" if st["launch"] else ""))
        for st in reversed(months))
    body = """
<nav class="bc"><a href="{home}">Accueil</a> › Baromètre</nav>
<h1>Baromètre mensuel de l’emploi tech en PACA</h1>
<p class="sub">Chaque mois, l’état du marché tech en Provence-Alpes-Côte d’Azur calculé à partir de
toutes les offres passées sur sudtechjobs&nbsp;: volume, métiers, bassins d’emploi, entreprises qui
recrutent, contrats, télétravail, salaires affichés.</p>
<ul class="jobs">{items}</ul>
""".format(home=SITE_URL + "/", items=items)
    return shell(title="Baromètre mensuel de l’emploi tech en PACA | sudtechjobs",
                 description="Chaque mois, les chiffres de l’emploi tech en PACA : offres, "
                             "métiers, villes, entreprises qui recrutent, salaires — calculés "
                             "à partir des offres réelles.",
                 canonical="%s/%s/" % (SITE_URL, BARO_DIR), body=body)


def _parse_iso(s):
    try:
        dt = datetime.fromisoformat((s or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def compute_dashboard_stats(jobs):
    """Recomputed on every build, like the guides — a live snapshot of the feed."""
    now = datetime.now(timezone.utc)
    new_7d = new_30d = 0
    for j in jobs:
        dt = _parse_iso(j.get("first_seen"))
        if not dt:
            continue
        age = (now - dt).days
        if age <= 7:
            new_7d += 1
        if age <= 30:
            new_30d += 1

    dept_counts = Counter()
    remote_n = 0
    for j in jobs:
        city = j.get("city") or ""
        if city == "Remote" or (j.get("remote") or "") in REMOTE_FULL:
            remote_n += 1
        code = CITY_DEPT.get(slugify(city))
        if code:
            dept_counts[code] += 1

    cat_counts = Counter(j.get("category") for j in jobs if j.get("category") in CATS)

    return {
        "n_total": len(jobs), "new_7d": new_7d, "new_30d": new_30d,
        "remote_n": remote_n,
        "dept_counts": dept_counts, "cat_counts": cat_counts,
        "hiring": compute_hiring_stats(jobs),
        "remote": compute_remote_stats(jobs),
        "salary": compute_salary_stats(jobs),
    }


def render_dashboard(jobs, generated):
    slug = "dashboard"
    canonical = "%s/%s.html" % (SITE_URL, slug)
    st = compute_dashboard_stats(jobs)
    slugs = st["hiring"]["slug_by_company"]
    n_total = st["n_total"]

    def kpi(value, label):
        return '<div class="kpi"><b>%s</b><span>%s</span></div>' % (esc(value), esc(label))

    kpis = [kpi(n_total, "offres ouvertes en ce moment"),
            kpi(st["hiring"]["n_companies"], "entreprises qui recrutent"),
            kpi(st["new_7d"], "offres apparues cette semaine")]
    rem = st["remote"]["overall"]
    if rem.get("n_known", 0) >= MIN_SAMPLE:
        kpis.append(kpi("%d%%" % rem["pct_remote"], "au moins du télétravail"))
    sal_eng = st["salary"]["by_cat"].get("eng", {"n": 0})
    if sal_eng.get("n", 0) >= MIN_SAMPLE:
        kpis.append(kpi(_fmt_keur(sal_eng["median"]), "salaire médian dev, brut/an"))
    kpi_html = '<div class="kpi-grid">%s</div>' % "".join(kpis)

    cat_items = "".join(
        "<li><b>%s</b> — %d offre%s</li>" % (esc(CATS[cat][0]), n, "s" if n > 1 else "")
        for cat, n in st["cat_counts"].most_common())
    dept_items = "".join(
        "<li><b>%s</b> — %d offre%s</li>" % (esc(PACA_DEPTS[code][1]), n, "s" if n > 1 else "")
        for code, n in st["dept_counts"].most_common())
    if st["remote_n"]:
        dept_items += "<li><b>Télétravail</b> — %d offre%s</li>" % (
            st["remote_n"], "s" if st["remote_n"] > 1 else "")

    top10 = st["hiring"]["overall_top"]
    top_html = ("<ol style=\"margin:6px 0 13px;padding-left:20px\">%s</ol>" % "".join(
        "<li>%s — %d offre%s ouvertes</li>" % (_company_link(c, slugs), n, "s" if n > 1 else "")
        for c, n in top10)) if top10 else "<p class=\"sub\">Pas assez de données pour un classement.</p>"

    ld = {
        "@context": "https://schema.org",
        "@type": "Dataset",
        "name": "Offres d'emploi tech en PACA — sudtechjobs",
        "description": "Instantané du marché de l'emploi tech (dev, data, produit, design) "
                        "en Provence-Alpes-Côte d'Azur, recalculé à chaque mise à jour du site "
                        "à partir des offres réellement en ligne.",
        "url": canonical,
        "creator": {"@type": "Organization", "name": "sudtechjobs", "url": SITE_URL + "/"},
        "distribution": [
            {"@type": "DataDownload", "encodingFormat": "application/json",
             "contentUrl": SITE_URL + "/jobs.json"},
            {"@type": "DataDownload", "encodingFormat": "application/rss+xml",
             "contentUrl": SITE_URL + "/feed.xml"},
        ],
    }

    body = """
<nav class="bc"><a href="{home}">Accueil</a> › Chiffres clés</nav>
<h1>Le marché de l’emploi tech en PACA, en chiffres</h1>
<div class="legal">
<p class="upd">Recalculé à chaque mise à jour du site à partir des offres réellement en ligne — dernière génération&nbsp;: {gen}.</p>
<p class="sub">Un instantané du recrutement tech (dev, data, produit, design) en Provence-Alpes-Côte d’Azur, calculé à partir des {n} offres actuellement diffusées sur <a href="{home}">sudtechjobs</a> — pas un baromètre déclaratif.</p>
{kpis}
<h2>Par métier</h2>
<ul>{cats}</ul>
<h2>Par territoire</h2>
<ul>{depts}</ul>
<h2>Qui recrute le plus en ce moment</h2>
{top}
<p class="note">Un volume d’offres publiées, pas un classement qualité employeur&nbsp;: une entreprise avec du turnover peut publier plus d’offres qu’une petite structure qui recrute rarement. Détail par entreprise sur <a href="{companies}">la liste des entreprises</a>.</p>
<h2>Données ouvertes</h2>
<p>Ces chiffres sont recalculés depuis le flux public&nbsp;: <a href="{home}jobs.json">jobs.json</a> (offres actives), <a href="{home}feed.xml">feed.xml</a> (RSS), <a href="{home}sitemap.xml">sitemap.xml</a>. Voir aussi <a href="{home}guides/">les guides</a> (salaires, télétravail, entreprises qui recrutent) pour l’analyse détaillée, et <a href="{home}methodologie.html">la méthodologie</a> pour la façon dont les offres sont collectées et comptées.</p>
</div>
""".format(home=SITE_URL + "/", gen=esc(generated), n=n_total, kpis=kpi_html,
           cats=cat_items, depts=dept_items, top=top_html,
           companies=SITE_URL + "/entreprise/")

    return shell(
        title="Chiffres clés du recrutement tech en PACA | sudtechjobs",
        description="Offres ouvertes, entreprises qui recrutent, part de télétravail et "
                    "salaire médian dev : le marché de l'emploi tech en Provence-Alpes-Côte "
                    "d'Azur en chiffres, recalculé en direct depuis sudtechjobs.",
        canonical=canonical, head_extra=jsonld(ld), body=body)


def render_guides_hub(guides, generated):
    """guides: [(slug, title, description), ...] in display order."""
    cards = "".join(
        '<li><a href="/%s"><span class="t">%s</span>'
        '<span class="co">%s</span></a></li>' % (
            esc(slug if slug.endswith("/") else slug + ".html"), esc(title), esc(desc))
        for slug, title, desc in guides)
    body = """
<nav class="bc"><a href="{home}">Accueil</a> › Guides</nav>
<h1>Guides sudtechjobs</h1>
<p class="sub">Des réponses aux questions les plus fréquentes sur la tech en PACA, calculées
à partir des offres réellement diffusées sur sudtechjobs — jamais figées, recalculées à
chaque mise à jour du site.</p>
<ul class="jobs">{cards}</ul>
""".format(home=SITE_URL + "/", cards=cards)
    return shell(
        title="Guides sudtechjobs : salaires, télétravail, recrutement tech en PACA",
        description="Tous les guides sudtechjobs sur la tech en PACA : salaires, "
                    "télétravail, entreprises qui recrutent, et plus à venir.",
        canonical="%s/guides/" % SITE_URL, body=body)


def compute_intern_stats(jobs):
    """Recomputed on every build, like the other guides."""
    rows = [j for j in jobs if j.get("contract") in ("Stage", "Alternance")]

    by_contract = Counter(j.get("contract") for j in rows)
    by_cat = Counter(j.get("category") for j in rows)
    by_company = Counter(j.get("company") for j in rows)
    by_zone = Counter()
    for j in rows:
        z = CITY_ZONE.get(j.get("city"))
        if z:
            by_zone[z] += 1

    return {
        "n_total": len(jobs), "n": len(rows),
        "by_contract": by_contract,
        "by_cat_top": [(cat, n) for cat, n in by_cat.most_common() if n > 0],
        "top_companies": [(c, n) for c, n in by_company.most_common(6) if n >= 2],
        "by_zone": [(z, by_zone.get(z, 0)) for z in SALARY_ZONES if by_zone.get(z, 0) > 0],
    }


def render_intern_guide(jobs, generated):
    slug = "guide-stage-alternance-tech-paca"
    st = compute_intern_stats(jobs)
    pct = round(100 * st["n"] / st["n_total"]) if st["n_total"] else 0

    cat_list = "".join(
        "<li><b>%s</b> — %d offre%s</li>" % (esc(CATS.get(cat, (cat,))[0]), n, "s" if n > 1 else "")
        for cat, n in st["by_cat_top"])

    if st["top_companies"]:
        company_txt = ", ".join(
            "<b>%s</b> (%d)" % (esc(c), n) for c, n in st["top_companies"])
    else:
        company_txt = "pas assez d’offres pour dégager des entreprises récurrentes en ce moment"

    if st["by_zone"]:
        zone_txt = ", ".join("<b>%s</b> (%d)" % (esc(z), n) for z, n in st["by_zone"])
    else:
        zone_txt = "pas assez d’offres pour comparer les bassins d’emploi en ce moment"

    faq = [
        ("Combien y a-t-il d’offres de stage et d’alternance tech en PACA en ce moment ?",
         "<p>%d offres sur les %d actuellement diffusées sur sudtechjobs (%d%% du flux), "
         "dont %d stages et %d alternances. C’est un volume réel mais modeste&nbsp;: la "
         "tech en PACA reste un marché où l’essentiel des offres est en CDI direct.</p>"
         % (st["n"], st["n_total"], pct,
            st["by_contract"].get("Stage", 0), st["by_contract"].get("Alternance", 0))),

        ("Stage ou alternance : quelle est la différence ?",
         "<p>Le <b>stage</b> est une période temporaire (quelques mois) intégrée à une "
         "formation, sans contrat de travail classique, avec une gratification (pas un "
         "vrai salaire). L’<b>alternance</b> (apprentissage ou professionnalisation) est un "
         "vrai contrat de travail à temps partagé entre l’entreprise et l’école, rémunéré "
         "selon une grille légale liée à l’âge et au niveau d’études, et débouche plus "
         "souvent sur une embauche directe à la clé.</p>"),

        ("Quelles entreprises recrutent le plus en stage/alternance en ce moment ?",
         "<p>%s. Ce sont surtout des grands groupes et ESN (Capgemini, Sopra Steria, "
         "Wavestone, Deloitte…) qui structurent des campagnes de recrutement stage/"
         "alternance chaque année&nbsp;: une bonne partie du volume vient d’elles plutôt "
         "que de petites startups qui recrutent au coup par coup.</p>" % company_txt),

        ("Dans quelles villes trouve-t-on le plus de stages et d’alternances ?",
         "<p>%s. Sans surprise, ce sont les bassins qui concentrent aussi le plus gros "
         "volume d’offres tech tout court (voir le <a href=\"/guide-entreprises-qui-"
         "recrutent-tech-paca.html\">guide des entreprises qui recrutent</a>).</p>"
         % zone_txt),

        ("Pour quels métiers trouve-t-on des stages et alternances ?",
         "<p>La répartition par métier&nbsp;:</p><ul>%s</ul>"
         "<p>Le développement domine très largement&nbsp;: c’est le métier qui a le plus "
         "besoin de volume junior à former en continu.</p>" % cat_list),

        ("Ce volume est-il représentatif de tout ce qui existe réellement ?",
         "<p>Non, probablement pas complètement. Une bonne partie des stages et "
         "alternances tech se pourvoit via les réseaux d’écoles (42 Nice, Epitech, Ynov, "
         "Simplon, Polytech…), les forums étudiants et le bouche-à-oreille, sans jamais "
         "passer par Welcome to the Jungle ni par les pages carrière publiques que "
         "sudtechjobs agrège. Le nombre réel d’opportunités est très certainement plus "
         "élevé que ce que montre ce guide — considérez-le comme un aperçu du marché "
         "« public », pas comme l’inventaire complet.</p>"),

        ("Comment repérer une offre sérieuse et bien préparer sa candidature ?",
         "<p>Quelques signaux utiles&nbsp;: une fiche de poste précise (missions, stack, "
         "durée, gratification/rémunération annoncée) plutôt qu’une annonce vague et "
         "recyclée d’année en année&nbsp;; un tuteur ou maître d’apprentissage identifié "
         "dès l’entretien&nbsp;; et, pour l’alternance, la confirmation que l’entreprise a "
         "déjà accueilli des alternants (le rythme école/entreprise, souvent mal expliqué "
         "en entretien, vaut la peine d’être posé comme question directe).</p>"),

        ("Comment être alerté sur les nouvelles offres de stage et d’alternance ?",
         "<p>Sur la <a href=\"/\">page d’accueil</a>, le filtre « Tous contrats » permet de "
         "restreindre l’affichage au stage ou à l’alternance, à combiner avec une ville ou "
         "un métier&nbsp;; une alerte email peut ensuite être créée sur cette recherche "
         "précise pour être prévenu à chaque nouvelle offre.</p>"),
    ]

    return (slug,) + _render_faq_guide(
        slug=slug, breadcrumb="Guide stage & alternance",
        h1="Stage et alternance tech en PACA en 2026&nbsp;: où et comment postuler&nbsp;?",
        intro="Développement, data, design&nbsp;: combien de stages et d’alternances tech "
              "sont réellement ouverts en PACA en ce moment, chez qui, et dans quelle "
              "ville&nbsp;? Chiffres calculés à partir des offres diffusées sur "
              "<a href=\"%s/\">sudtechjobs</a>." % SITE_URL,
        faq=faq, generated=generated,
        links_html='<p class="sub">Voir directement les offres&nbsp;? '
                   '<a href="/">Page d’accueil (filtre « Tous contrats »)</a>.</p>',
        title="Stage et alternance tech en PACA en 2026 : où et comment postuler | sudtechjobs",
        description="Combien de stages et d'alternances tech sont ouverts en PACA en ce "
                    "moment, chez quelles entreprises et dans quelle ville, calculé à "
                    "partir des offres réellement diffusées sur sudtechjobs.")


def compute_junior_stats(jobs):
    """Recomputed on every build. Only experience_min_years == 0 counts as
    'débutant accepté' — a None value means undisclosed, not junior-friendly."""
    junior = [j for j in jobs if j.get("experience_min_years") == 0]

    by_cat = Counter(j.get("category") for j in junior)
    by_company = Counter(j.get("company") for j in junior)
    by_zone = Counter()
    for j in junior:
        z = CITY_ZONE.get(j.get("city"))
        if z:
            by_zone[z] += 1
    n_bac5 = sum(1 for j in junior if j.get("education_level") == "bac_5")
    n_edu_known = sum(1 for j in junior if j.get("education_level"))

    return {
        "n_total": len(jobs), "n": len(junior),
        "n_undisclosed": sum(1 for j in jobs if j.get("experience_min_years") is None),
        "by_cat_top": [(cat, n) for cat, n in by_cat.most_common() if n > 0],
        "top_companies": [(c, n) for c, n in by_company.most_common(6) if n >= 2],
        "by_zone": [(z, by_zone.get(z, 0)) for z in SALARY_ZONES if by_zone.get(z, 0) > 0],
        "n_bac5": n_bac5, "n_edu_known": n_edu_known,
    }


def render_junior_guide(jobs, generated):
    slug = "guide-premier-emploi-junior-tech-paca"
    st = compute_junior_stats(jobs)
    pct = round(100 * st["n"] / st["n_total"]) if st["n_total"] else 0
    pct_undisclosed = round(100 * st["n_undisclosed"] / st["n_total"]) if st["n_total"] else 0

    cat_list = "".join(
        "<li><b>%s</b> — %d offre%s</li>" % (esc(CATS.get(cat, (cat,))[0]), n, "s" if n > 1 else "")
        for cat, n in st["by_cat_top"])

    company_txt = (", ".join("<b>%s</b> (%d)" % (esc(c), n) for c, n in st["top_companies"])
                   if st["top_companies"]
                   else "pas assez d’offres pour dégager des entreprises récurrentes en ce moment")
    zone_txt = (", ".join("<b>%s</b> (%d)" % (esc(z), n) for z, n in st["by_zone"])
                if st["by_zone"]
                else "pas assez d’offres pour comparer les bassins d’emploi en ce moment")
    pct_bac5 = round(100 * st["n_bac5"] / st["n_edu_known"]) if st["n_edu_known"] else None

    faq = [
        ("Combien d’offres tech en PACA sont vraiment accessibles sans expérience ?",
         "<p>%d offres sur les %d actuellement diffusées sur sudtechjobs affichent "
         "explicitement « débutant accepté, 0 an d’expérience » (%d%% du flux). Ce n’est "
         "qu’un plancher&nbsp;: %d%% des offres du site ne précisent aucune expérience "
         "minimale — elles ne sont pas forcément fermées aux débutants, l’information "
         "manque simplement.</p>" % (st["n"], st["n_total"], pct, pct_undisclosed)),

        ("Sur quels métiers ces offres débutant sont-elles les plus fréquentes ?",
         "<p>La répartition par métier parmi les offres « 0 an d’expérience »&nbsp;:</p>"
         "<ul>%s</ul>"
         "<p>Le développement concentre l’essentiel du volume débutant, comme pour le "
         "reste du marché&nbsp;: voir aussi le <a href=\"/guide-stage-alternance-tech-"
         "paca.html\">guide stage &amp; alternance</a> pour les profils encore en "
         "formation.</p>" % cat_list),

        ("Quelles entreprises recrutent le plus de profils débutants en ce moment ?",
         "<p>%s. Comme pour le stage et l’alternance, ce sont surtout des ESN et grands "
         "groupes qui structurent un volume régulier de recrutement junior, plutôt que des "
         "petites structures qui recrutent au coup par coup.</p>" % company_txt),

        ("Faut-il un bac+5 pour décrocher un premier poste tech, même sans "
         "expérience exigée ?",
         "<p>%s Beaucoup d’offres « débutant accepté » ne précisent pas de niveau "
         "d’études du tout — l’absence de bac+5 affiché n’est pas un rejet, mais un "
         "diplôme d’ingénieur reste, dans les faits, le profil le plus visible sur cette "
         "partie du marché.</p>"
         % ("Pas systématiquement, mais c’est fréquent&nbsp;: parmi les offres débutant "
            "qui précisent un niveau d’études, %d%% demandent un bac+5." % pct_bac5
            if pct_bac5 is not None else
            "Les données actuelles ne permettent pas de trancher avec assez de recul.")),

        ("Où se trouvent le plus d’offres débutant en PACA ?",
         "<p>%s. Même logique que pour le reste du marché tech régional&nbsp;: le volume "
         "suit la taille du bassin d’emploi plus qu’une politique « junior friendly » "
         "propre à telle ou telle ville.</p>" % zone_txt),

        ("Et si aucune offre « débutant » ne correspond, que faire ?",
         "<p>Élargir la recherche à ce qui n’affiche <i>aucune</i> expérience minimale "
         "(%d%% du flux) plutôt que de se limiter aux offres explicitement « débutant » — "
         "beaucoup d’entreprises ne filtrent pas aussi strictement qu’annoncé, surtout "
         "pour un profil motivé avec un projet ou un stage concret à montrer. Le "
         "<a href=\"/guide-stage-alternance-tech-paca.html\">stage et l’alternance</a> "
         "restent aussi le sas le plus direct vers un premier CDI, souvent chez la même "
         "entreprise.</p>" % pct_undisclosed),

        ("Le salaire d’un premier poste tech en PACA, ça donne quoi ?",
         "<p>Voir le détail dans le <a href=\"/guide-salaires-tech-paca.html\">guide des "
         "salaires tech PACA</a>, section junior&nbsp;: la médiane observée sur les postes "
         "de développement junior (moins de 2 ans) tourne autour de 45&nbsp;k€ brut par "
         "an, un chiffre étonnamment proche de celui des profils confirmés sur ce marché.</p>"),

        ("Comment repérer une offre qui accepte les débutants sans le dire explicitement ?",
         "<p>Ouvrir la description complète plutôt que de se fier au résumé&nbsp;: une "
         "fourchette d’expérience large (« 0 à 3 ans »), une formulation du type "
         "« autodidacte bienvenu » ou l’absence totale de mention d’ancienneté dans la "
         "section profil sont de meilleurs signaux qu’un simple filtre. En cas de doute, "
         "candidater reste la meilleure façon de vérifier — beaucoup d’annonces généralistes "
         "sont recyclées d’un recrutement à l’autre sans être ajustées au profil réellement "
         "reçu.</p>"),
    ]

    return (slug,) + _render_faq_guide(
        slug=slug, breadcrumb="Guide premier emploi junior",
        h1="Premier emploi tech en PACA en 2026&nbsp;: comment décrocher un poste "
           "sans expérience&nbsp;?",
        intro="Quelles offres tech du Sud sont vraiment ouvertes aux débutants, chez "
              "quelles entreprises, et pour quels métiers&nbsp;? Chiffres calculés à "
              "partir des offres diffusées sur <a href=\"%s/\">sudtechjobs</a>." % SITE_URL,
        faq=faq, generated=generated,
        links_html='<p class="sub">Voir directement les offres&nbsp;? '
                   '<a href="/guide-stage-alternance-tech-paca.html">Guide stage & '
                   'alternance</a> · <a href="/guide-salaires-tech-paca.html">Guide des '
                   'salaires</a>.</p>',
        title="Premier emploi tech en PACA en 2026 : décrocher un poste sans "
              "expérience | sudtechjobs",
        description="Quelles offres tech en PACA sont vraiment accessibles aux "
                    "débutants, chez quelles entreprises et pour quels métiers, calculé "
                    "à partir des offres réellement diffusées sur sudtechjobs.")


SOPHIA_CITIES = ("Sophia Antipolis", "Nice", "Valbonne", "Cagnes-sur-Mer", "Biot")


def compute_sophia_stats(jobs):
    """Recomputed on every build, scoped to the Nice / Sophia Antipolis bassin."""
    rows = [j for j in jobs if j.get("city") in SOPHIA_CITIES]

    by_cat = Counter(j.get("category") for j in rows)
    by_company = Counter(j.get("company") for j in rows)

    sal = []
    for j in rows:
        p = _parse_salary_eur(j.get("salary"))
        if p:
            sal.append((p[0] + p[1]) / 2)

    remote_n = sum(1 for j in rows if _remote_bucket(j) and _remote_bucket(j) != "sur site")
    remote_known = sum(1 for j in rows if _remote_bucket(j))

    return {
        "n_total": len(jobs), "n": len(rows),
        "by_cat_top": [(cat, n) for cat, n in by_cat.most_common() if n > 0],
        "top_companies": [(c, n) for c, n in by_company.most_common(8) if n >= 2],
        "sal_n": len(sal), "sal_median": statistics.median(sal) if sal else None,
        "remote_n": remote_n, "remote_known": remote_known,
    }


def render_sophia_guide(jobs, generated):
    slug = "guide-emploi-tech-sophia-antipolis-cote-dazur"
    st = compute_sophia_stats(jobs)
    pct = round(100 * st["n"] / st["n_total"]) if st["n_total"] else 0

    cat_list = "".join(
        "<li><b>%s</b> — %d offre%s</li>" % (esc(CATS.get(cat, (cat,))[0]), n, "s" if n > 1 else "")
        for cat, n in st["by_cat_top"])
    company_txt = (", ".join("<b>%s</b> (%d)" % (esc(c), n) for c, n in st["top_companies"])
                   if st["top_companies"]
                   else "pas assez d’offres pour dégager des entreprises récurrentes en ce moment")
    pct_remote = (round(100 * st["remote_n"] / st["remote_known"])
                  if st["remote_known"] >= MIN_SAMPLE else None)
    sal_txt = (_fmt_keur(st["sal_median"]) if st["sal_n"] >= MIN_SAMPLE
               else "pas assez d’offres avec salaire affiché pour un chiffre fiable")

    faq = [
        ("Combien d’offres tech à Sophia Antipolis et sur la Côte d’Azur en ce moment ?",
         "<p>%d offres sur les %d actuellement diffusées sur sudtechjobs pour le bassin "
         "Nice / Sophia Antipolis / Valbonne / Biot (%d%% du flux PACA) — le deuxième "
         "bassin d’emploi tech de la région derrière l’axe Marseille / Aix-en-Provence.</p>"
         % (st["n"], st["n_total"], pct)),

        ("Quelles entreprises recrutent le plus sur ce bassin ?",
         "<p>%s. Le mix est révélateur&nbsp;: de gros industriels de la défense et des "
         "télécoms côtoient des ESN qui staffent leurs clients locaux — moins de "
         "startups pures que ce que l’image « tech park » de Sophia Antipolis suggère.</p>"
         % company_txt),

        ("Quels métiers dominent à Sophia Antipolis ?",
         "<p>La répartition par métier&nbsp;:</p><ul>%s</ul>"
         "<p>Le développement écrase largement le reste, avec une bonne part "
         "d’ingénierie systèmes/embarqué liée à l’activité télécom et défense du bassin.</p>"
         % cat_list),

        ("Le salaire est-il différent à Sophia Antipolis par rapport au reste de "
         "la PACA ?",
         "<p>La médiane observée sur ce bassin tourne autour de %s brut par an — voir le "
         "détail complet, par métier et par expérience, dans le <a href=\"/guide-salaires-"
         "tech-paca.html\">guide des salaires tech PACA</a>, qui ne montre pas d’écart "
         "marqué entre les grands bassins d’emploi de la région.</p>" % sal_txt),

        ("Le télétravail à Sophia Antipolis, c’est comment ?",
         "<p>%s</p>" % (
             "Sur les offres qui précisent leur politique, environ %d%% proposent au "
             "moins du télétravail ponctuel — voir le <a href=\"/guide-teletravail-tech-"
             "paca.html\">guide télétravail</a> pour la répartition détaillée par métier "
             "et par entreprise." % pct_remote
             if pct_remote is not None else
             "Pas assez d’offres précisant leur politique de télétravail sur ce bassin "
             "pour un chiffre fiable — voir le <a href=\"/guide-teletravail-tech-paca."
             "html\">guide télétravail</a> à l’échelle de toute la région.")),

        ("Qu’est-ce que French Tech Côte d’Azur, et à quoi ça sert pour chercher "
         "un job ?",
         "<p>French Tech Côte d’Azur est le réseau labellisé qui fédère les startups et "
         "scale-ups de Sophia Antipolis et de la région niçoise&nbsp;: annuaire "
         "d’entreprises, événements, mise en réseau. Beaucoup de ces startups ne publient "
         "pas systématiquement sur Welcome to the Jungle ni sur les job boards "
         "généralistes&nbsp;: consulter directement leur annuaire, ou aller à leurs "
         "meetups, reste un bon complément à une recherche par job board.</p>"),

        ("Sophia Antipolis, c’est vraiment un « pôle tech », ou surtout de "
         "l’industrie et des ESN ?",
         "<p>Les deux à la fois, et c’est important de le savoir avant de candidater&nbsp;: "
         "à côté des startups French Tech, une bonne partie du volume d’offres vient de "
         "grands comptes télécom/défense (ingénierie logicielle embarquée, systèmes, "
         "cybersécurité) et d’ESN qui y placent des consultants. Le poste « développeur à "
         "Sophia Antipolis » peut aussi bien être chez une startup de 15 personnes que "
         "chez un sous-traitant d’un grand groupe&nbsp;: à clarifier dès l’offre ou en "
         "entretien.</p>"),

        ("Comment suivre les nouvelles offres sur ce bassin spécifiquement ?",
         "<p>Les pages <a href=\"/emploi/sophia-antipolis.html\">Sophia Antipolis</a> et "
         "<a href=\"/emploi/nice.html\">Nice</a> listent les offres du moment, avec une "
         "alerte email possible sur cette recherche précise depuis la page d’accueil.</p>"),
    ]

    return (slug,) + _render_faq_guide(
        slug=slug, breadcrumb="Guide Sophia Antipolis & Côte d’Azur",
        h1="Trouver un job tech à Sophia Antipolis et sur la Côte d’Azur en 2026",
        intro="Deuxième bassin d’emploi tech de la région derrière Marseille/Aix&nbsp;: "
              "qui recrute à Sophia Antipolis et à Nice, pour quels métiers, et à quel "
              "salaire&nbsp;? Chiffres calculés à partir des offres diffusées sur "
              "<a href=\"%s/\">sudtechjobs</a>." % SITE_URL,
        faq=faq, generated=generated,
        links_html='<p class="sub">Voir directement les offres&nbsp;? '
                   '<a href="/emploi/sophia-antipolis.html">Sophia Antipolis</a> · '
                   '<a href="/emploi/nice.html">Nice</a>.</p>',
        title="Trouver un job tech à Sophia Antipolis et Nice en 2026 | sudtechjobs",
        description="Qui recrute dans la tech à Sophia Antipolis et sur la Côte d'Azur, "
                    "pour quels métiers et à quel salaire, calculé à partir des offres "
                    "réellement diffusées sur sudtechjobs.")


def render_reconversion_guide(jobs, generated):
    """Unlike the other guides, there's no 'career change' field on a job posting —
    this one leans on general knowledge + the few real anchors the board does have
    (junior/débutant volume, stage & alternance), not a fresh stats breakdown."""
    slug = "guide-reconversion-tech-paca"
    jr = compute_junior_stats(jobs)
    it = compute_intern_stats(jobs)
    pct_undisclosed = round(100 * jr["n_undisclosed"] / jr["n_total"]) if jr["n_total"] else 0

    faq = [
        ("Une reconversion vers la tech est-elle réaliste en PACA, ou faut-il "
         "partir à Paris ?",
         "<p>Réaliste, mais avec un marché plus restreint qu’à Paris&nbsp;: moins "
         "d’offres au total, et une bonne part du volume junior/débutant vient d’ESN et "
         "de grands groupes (voir le <a href=\"/guide-premier-emploi-junior-tech-paca."
         "html\">guide premier emploi junior</a>) plutôt que de startups en forte "
         "croissance. Ce n’est pas un obstacle en soi — l’essentiel des embauches en "
         "reconversion se fait via ce type d’employeur, pas seulement en startup — mais "
         "le volume d’offres à cibler est mécaniquement plus réduit qu’en Île-de-France.</p>"),

        ("Faut-il repasser par une formation, ou peut-on candidater directement "
         "avec un projet perso ?",
         "<p>Les deux se voient. Un projet perso solide (une vraie application "
         "déployée, du code public, pas un simple tutoriel terminé) peut suffire à "
         "décrocher un entretien, surtout côté développement web&nbsp;; mais une formation "
         "structurée (bootcamp, titre professionnel, alternance) reste le chemin le plus "
         "prévisible pour la majorité, notamment parce qu’elle inclut souvent un stage ou "
         "une mission qui sert de premier CDI. %d%% des offres du site ne précisent "
         "aucune expérience minimale&nbsp;: beaucoup ne filtrent pas aussi strictement sur "
         "le diplôme ou le parcours qu’on pourrait le croire.</p>" % pct_undisclosed),

        ("Quelles formations reconversion existent dans le Sud ?",
         "<p>Plusieurs écoles et organismes forment au développement et à la data dans la "
         "région&nbsp;: 42 Nice, Epitech, Ynov, Simplon (souvent en alternance ou avec des "
         "frais réduits, orienté profils en reconversion) et Polytech pour un format plus "
         "académique. Comparer leur taux de retour à l’emploi réel et leurs partenariats "
         "entreprises locaux avant de s’engager reste le meilleur réflexe&nbsp;: tous ne se "
         "valent pas sur ce point.</p>"),

        ("Quels métiers sont les plus accessibles en reconversion ?",
         "<p>Le développement web reste le point d’entrée le plus courant&nbsp;: c’est "
         "aussi, de loin, le métier avec le plus d’offres débutant et de stages/"
         "alternances sur sudtechjobs (voir les guides "
         "<a href=\"/guide-premier-emploi-junior-tech-paca.html\">premier emploi</a> et "
         "<a href=\"/guide-stage-alternance-tech-paca.html\">stage &amp; alternance</a>). "
         "La data et le support technique (QA, no-code) sont d’autres portes d’entrée "
         "courantes, souvent perçues comme moins verrouillées sur un diplôme d’ingénieur "
         "que les postes de développement senior.</p>"),

        ("Quelles entreprises embauchent des profils en reconversion en PACA ?",
         "<p>Le board ne permet pas d’identifier ça directement&nbsp;: aucune offre ne se "
         "déclare « ouverte à la reconversion ». Une bonne indication indirecte&nbsp;: les "
         "entreprises qui recrutent le plus de profils débutants (ESN comme Meritis ou "
         "Capgemini, voir le <a href=\"/guide-premier-emploi-junior-tech-paca.html\">guide "
         "premier emploi</a>) ont en général des process de recrutement junior moins "
         "centrés sur le diplôme d’origine que sur les compétences démontrées en "
         "entretien technique — c’est une inférence raisonnable, pas une donnée mesurée.</p>"),

        ("Le diplôme compte-t-il vraiment moins en reconversion qu’ailleurs ?",
         "<p>Sur le papier, oui&nbsp;: la majorité des offres du site (plus de la moitié) "
         "ne précisent aucun niveau d’études. Dans les faits, dès qu’un niveau est "
         "affiché, c’est très souvent un bac+5&nbsp;— même sur des postes qui acceptent "
         "des débutants. Le diplôme pèse donc moins comme filtre explicite que comme "
         "défaut implicite du recruteur&nbsp;: à combler par un dossier de compétences "
         "concret plutôt qu’à contourner en espérant qu’il ne soit pas remarqué.</p>"),

        ("Combien de temps ça prend, entre la décision et le premier poste ?",
         "<p>Compter, dans les grandes lignes&nbsp;: quelques mois de formation intensive "
         "(bootcamp) à un an ou plus en alternance, puis une recherche de premier poste "
         "qui peut prendre de quelques semaines à plusieurs mois selon le réseau déjà "
         "construit pendant la formation — le stage ou la mission de fin de formation "
         "reste souvent le raccourci le plus direct vers un premier CDI.</p>"),

        ("Comment mettre toutes les chances de son côté avec sudtechjobs ?",
         "<p>Suivre les offres <a href=\"/guide-premier-emploi-junior-tech-paca.html\">"
         "premier emploi</a> et <a href=\"/guide-stage-alternance-tech-paca.html\">stage "
         "&amp; alternance</a> plutôt que de se limiter aux intitulés « développeur "
         "confirmé »&nbsp;; regarder les fiches entreprise pour repérer celles qui "
         "recrutent en volume (souvent plus ouvertes à un parcours atypique qu’une petite "
         "structure qui recrute un seul profil très spécifique)&nbsp;; et créer une alerte "
         "email sur une recherche large (métier + « débutant ») pour ne rien rater sans "
         "devoir repasser tous les jours.</p>"),
    ]

    return (slug,) + _render_faq_guide(
        slug=slug, breadcrumb="Guide reconversion",
        h1="Reconversion vers la tech en PACA en 2026&nbsp;: par où commencer&nbsp;?",
        intro="Formations, métiers accessibles, diplôme ou pas&nbsp;: ce que montrent "
              "les offres réellement diffusées sur <a href=\"%s/\">sudtechjobs</a>, et ce "
              "qu’il faut savoir en plus, quand on change de métier vers la tech dans le "
              "Sud." % SITE_URL,
        faq=faq, generated=generated,
        links_html='<p class="sub">Voir directement les offres&nbsp;? '
                   '<a href="/guide-premier-emploi-junior-tech-paca.html">Guide premier '
                   'emploi</a> · <a href="/guide-stage-alternance-tech-paca.html">Guide '
                   'stage &amp; alternance</a>.</p>',
        title="Reconversion vers la tech en PACA en 2026 : par où commencer | sudtechjobs",
        description="Formations, métiers accessibles, entreprises qui recrutent des "
                    "profils juniors : ce qu'il faut savoir pour une reconversion vers "
                    "la tech dans le Sud de la France.")


# --------------------------------------------------------------------------- #
#  company pages                                                              #
# --------------------------------------------------------------------------- #
CAT_LABEL = {k: v[0] for k, v in CATS.items()}


def _mini_links(pairs, live_facets, href=None):
    """"<label> · <n>" pills — a real link to the facet page when it exists
    and has enough jobs to be live, a plain span otherwise. Shared by the
    company page's "Par métier/contrat/ville" breakdowns and the city facet
    page's bottom SEO block."""
    out = []
    for lbl, cnt in pairs:
        txt = "%s · %d" % (esc(lbl), cnt)
        h = href(lbl) if href else None
        out.append('<a href="../emploi/%s.html">%s</a>' % (h, txt) if h and h in live_facets
                   else "<span>%s</span>" % txt)
    return '<div class="mini">%s</div>' % "".join(out)


def _fmt_headcount(n):
    if not n:
        return None
    if n >= 1000:
        return "%s salarié·es" % (("%.1f" % (n / 1000)).rstrip("0").rstrip(".") + " k")
    return "%d salarié·es" % n


def _company_job_li(j):
    """same card as job_li but without the logo/company line — the page
    header already carries those for every job in the list. `data-cat` /
    `data-contract` let the page's own script filter this list in place when
    the "Par métier" / "Par contrat" chips above are clicked."""
    city = j.get("city")
    city_txt = "Télétravail" if city == "Remote" else (city or "")
    co_html = ('<div class="co">%s</div>' % esc(city_txt)) if city_txt else ""
    return ('<li class="job co-job" data-cat="{cat}" data-contract="{contract}">'
            '<div class="t"><a href="../offre/{slug}.html">{title}</a></div>'
            '{co}{stack}<div class="meta">{meta}</div></li>').format(
        cat=esc(j.get("category")), contract=esc(j.get("contract")),
        slug=j["_slug"], title=esc(j.get("title")), co=co_html,
        stack=_job_stack_html(j), meta=_job_meta_html(j))


def _company_list(jobs):
    return '<ul class="jobs" id="companyJobs">%s</ul>' % "".join(_company_job_li(j) for j in jobs)


# Search Console shows people looking for some employers under a former or
# colloquial name ("eurocopter recrutement" lands on Airbus Helicopters) —
# naming it once in the lead lets the page answer that query too.
COMPANY_ALIASES = {"airbus-helicopters-logiciel-r-d": "ex-Eurocopter"}
# "Naval Group recrute 16 développeurs, avec des offres mentionnant…"
CAT_HEADCOUNT = {
    "eng": ("développeur", "développeurs"), "devops": ("profil DevOps / SRE", "profils DevOps / SRE"),
    "cybersecurite": ("profil cybersécurité", "profils cybersécurité"),
    "architecte": ("architecte", "architectes"), "qa": ("profil QA / test", "profils QA / test"),
    "data": ("profil data / IA", "profils data / IA"),
    "product": ("product manager", "product managers"), "design": ("designer", "designers"),
    "tech-adjacent": ("profil IT & support", "profils IT & support"),
}
_NAME_SUFFIX_RX = re.compile(r"\s*[\[(][^\])]*[\])]\s*$")


def _display_name(name):
    """'Naval Group [FR]' -> 'Naval Group', 'Airbus Helicopters (Logiciel / R&D)'
    -> 'Airbus Helicopters': the qualifier is a source artefact nobody types
    into Google, and it was eating title/H1 space."""
    return _NAME_SUFFIX_RX.sub("", name or "").strip() or name


def _company_cities(rec):
    """[(display city, raw city, n)] by offer count — 'Marseille Area' -> 'Marseille'."""
    out, seen = [], set()
    for c, cnt in (rec.get("by_city") or {}).items():
        if not _is_real_city(c):
            continue
        d = re.sub(r"\s+Area$", "", c)
        if d not in seen:
            seen.add(d)
            out.append((d, c, cnt))
    return out


def company_title(dname, n, cities):
    """'Naval Group recrutement : 35 offres à Ollioules, Saint-Tropez & Toulon'.
    GSC: the clicks we miss are '<marque> recrutement <ville>' queries, so the
    cities matter more than our own brand — drop the brand before a city."""
    base = "%s recrutement : %d offre%s" % (dname, n, "s" if n > 1 else "")
    brand = " | sudtechjobs"

    def at(tops):
        if len(tops) == 1:
            return "%s à %s" % (base, tops[0])
        return "%s à %s & %s" % (base, ", ".join(tops[:-1]), tops[-1])

    tops = list(cities[:3])
    for i in range(len(tops), 1, -1):
        if len(at(tops[:i]) + brand) <= TITLE_MAX:
            return at(tops[:i]) + brand
    for i in range(len(tops), 0, -1):
        if len(at(tops[:i])) <= TITLE_MAX + 5:
            return at(tops[:i])
    return base + brand


def _company_lead(rec, dname, n, cities, live_facets):
    """2-3 sentences computed from the live data (no filler): where, which
    métiers, which contracts — the words the searcher typed, in prose."""
    def city_a(d, raw):
        h = slugify(raw)
        return ('<a href="../emploi/%s.html">%s</a>' % (h, esc(d))) if h in live_facets else esc(d)

    alias = COMPANY_ALIASES.get(rec["slug"])
    who = "<strong>%s</strong>%s" % (esc(dname), (" (%s)" % esc(alias)) if alias else "")
    out = []
    remote = rec.get("remote_roles") or 0
    if cities:
        first = cities[0]
        if len(cities) == 1:
            where = "à %s" % city_a(first[0], first[1])
        else:
            rest = _fr_join("%s (%d)" % (city_a(d, raw), c) for d, raw, c in cities[1:4])
            where = "principalement à %s (%d offre%s), mais aussi à %s" % (
                city_a(first[0], first[1]), first[2], "s" if first[2] > 1 else "", rest)
        if remote * 2 >= n:
            where += ", avec %s ouvert%s au télétravail" % (
                _plural(remote, "poste"), "s" if remote > 1 else "")
        out.append("%s recrute actuellement %s tech en PACA, %s." % (
            who, _plural(n, "profil"), where))
    else:
        out.append("%s recrute actuellement %s tech en PACA." % (who, _plural(n, "profil")))

    cats = [(k, v) for k, v in (rec.get("by_category") or {}).items() if k in CAT_PHRASE][:3]
    if cats:
        def cat_a(k, v):
            txt = "%s (%d)" % (CAT_PHRASE[k], v)
            h = slugify(k)
            return ('<a href="../emploi/%s.html">%s</a>' % (h, txt)) if h in live_facets else txt
        out.append("Les recrutements concernent surtout %s." % _fr_join(cat_a(k, v) for k, v in cats))

    bc = rec.get("by_contract") or {}
    if bc:
        top, tn = max(bc.items(), key=lambda kv: kv[1])
        stages = bc.get("Stage", 0)
        if tn * 2 > n:
            noun = "des stages" if top == "Stage" else "en %s" % top
            sent = "La majorité des postes sont %s (%d sur %d)" % (noun, tn, n)
            if stages and top != "Stage":
                sent += ", et %s %s aussi proposé%s" % (
                    _plural(stages, "stage"), "sont" if stages > 1 else "est",
                    "s" if stages > 1 else "")
            out.append(esc(sent) + ".")
        elif stages:
            out.append("On compte aussi %s parmi les offres." % esc(_plural(stages, "stage")))
    return '<p class="lead">%s</p>' % " ".join(out)


def _cat_stack_sentences(dname, jobs):
    """'Naval Group recrute 7 profils DevOps / SRE, avec des offres mentionnant
    notamment Kubernetes, GitLab CI, ArgoCD…' — per-métier stack, the most
    informative line we can write about an employer from its postings."""
    by = {}
    for j in jobs:
        by.setdefault(j.get("category"), []).append(j)
    out = []
    for cat, js in sorted(by.items(), key=lambda kv: -len(kv[1])):
        if cat not in CATS or len(js) < 2:
            continue
        st = Counter(s for j in js for s in (j.get("stack") or []))
        top = [s for s, _ in st.most_common(6)]
        if len(top) < 3:
            continue
        out.append("%s recrute %d %s, avec des offres mentionnant notamment %s." % (
            esc(dname), len(js), esc(CAT_HEADCOUNT[cat][1]), esc(_fr_join(top))))
        if len(out) == 3:
            break
    return "".join('<p class="sub">%s</p>' % x for x in out)


def render_company(rec, jobs, generated, live_facets):
    slug = rec["slug"]
    name = rec["name"]
    canonical = "%s/entreprise/%s.html" % (SITE_URL, slug)
    p = rec.get("profile") or {}
    city = rec.get("city") or ""
    n = rec.get("open_roles", len(jobs))
    dname = _display_name(name)
    cities = _company_cities(rec)
    city_names = [d for d, _raw, _c in cities]

    # ---- header: cover banner + big logo straddling it, then badges --------
    # real WTTJ cover photo when we have one; otherwise a restrained, neutral
    # textured banner (no photo pipeline for arbitrary companies — a loud
    # random-hued gradient here read as "n'importe quoi" rather than branded)
    if p.get("cover_image"):
        cover = '<div class="cover" style="background-image:url(%s)"></div>' % esc(p["cover_image"])
    else:
        cover = '<div class="cover cover-fallback"></div>'
    logo_html = _logo_html(rec.get("logo"), name, "lg")

    badges = []
    for eco in rec.get("ecosystems") or []:
        badges.append('<span class="eco">%s</span>' % esc(eco))
    for s in (p.get("sectors") or [])[:3]:
        badges.append("<span>%s</span>" % esc(s))
    if not p.get("sectors") and rec.get("category"):
        badges.append("<span>%s</span>" % esc(rec["category"]))
    for t in (rec.get("tags") or [])[:4]:
        if not p.get("sectors"):
            badges.append("<span>%s</span>" % esc(t))
    badges_html = ('<div class="badges">%s</div>' % "".join(badges)) if badges else ""

    # ---- facts grid ----------------------------------------------------------
    facts = []

    def fact(dt, dd):
        if dd:
            facts.append("<div><dt>%s</dt><dd>%s</dd></div>" % (esc(dt), dd))

    fact("Postes ouverts", str(n))
    fact("Type", esc(rec.get("type")) if rec.get("type") else None)
    fact("Effectif", esc(_fmt_headcount(p.get("headcount"))) if p.get("headcount") else None)
    fact("Création", esc(p.get("founded")) if p.get("founded") else None)
    fund = p.get("funding") or {}
    if fund.get("stage"):
        bits = [fund["stage"]]
        if fund.get("amount"):
            bits.append(fund["amount"] + (" (%s)" % fund["year"] if fund.get("year") else ""))
        elif fund.get("year"):
            bits.append(str(fund["year"]))
        fact("Financement", esc(" · ".join(bits)))
    if fund.get("valuation"):
        fact("Valorisation", esc(fund["valuation"]))
    hq = p.get("hq_city")
    if hq and hq.lower() != (city or "").lower():
        fact("Siège", esc(hq))
    fact("Recrute à", esc(city) if city else None)
    if p.get("parity_women") is not None:
        fact("Parité F/H", "%s%% / %s%%" % (esc(p.get("parity_women")), esc(p.get("parity_men"))))
    if p.get("equality_index") is not None:
        fact("Index égalité", "%s/100" % esc(p["equality_index"]))
    if rec.get("experience_min_years") is not None:
        fact("Exp. moyenne demandée", "%s ans" % esc(rec["experience_min_years"]))
    if rec.get("ats"):
        fact("Recrutement via", esc(str(rec["ats"]).title()))
    dom = p.get("socials", {}).get("website") or (
        ("https://" + rec["domain"]) if rec.get("domain") else None)
    if dom:
        fact("Site", '<a href="%s" target="_blank" rel="nofollow noopener">%s</a>'
             % (esc(dom), esc(re.sub(r"^https?://(www\.)?", "", dom).rstrip("/"))))
    if rec.get("careers_url"):
        fact("Page carrières", '<a href="%s" target="_blank" rel="nofollow noopener">voir</a>'
             % esc(rec["careers_url"]))
    if p.get("wttj_url"):
        fact("Fiche WTTJ", '<a href="%s" target="_blank" rel="nofollow noopener">'
             "Welcome to the Jungle</a>" % esc(p["wttj_url"]))
    facts_html = ('<dl class="facts">%s</dl>' % "".join(facts)) if facts else ""

    SOCIAL_LABEL = {"linkedin": "LinkedIn", "twitter": "X / Twitter", "instagram": "Instagram",
                    "youtube": "YouTube", "facebook": "Facebook"}
    social = "".join(
        '<a href="%s" target="_blank" rel="nofollow noopener">%s</a>' % (esc(u), esc(lbl))
        for k, lbl in SOCIAL_LABEL.items()
        for u in [p.get("socials", {}).get(k)] if u)
    social_html = ('<div class="social">%s</div>' % social) if social else ""

    desc_html = ""
    if p.get("description"):
        desc_html = '<div class="desc">%s</div>' % text_to_html(p["description"])

    # ---- hiring rhythm sparkline ------------------------------------------
    hm = rec.get("hiring_months") or {}
    counts = hm.get("counts") or []
    spark = ""
    # only worth a chart once there's a bit of signal (≥1 non-empty month among
    # several, or a real backlog) — a lone bar on a 1-role company says nothing
    if sum(1 for c in counts if c) >= 2 or rec.get("posted_90d", 0) >= 5:
        mx = max(counts) or 1
        bars = "".join(
            '<i class="%s" style="height:%d%%" title="%s : %d"></i>' % (
                "now" if i == len(counts) - 1 else "", max(4, round(c / mx * 100)),
                esc((hm.get("labels") or [""] * len(counts))[i]), c)
            for i, c in enumerate(counts))
        rhythm = "%d offre%s repérée%s ces 90 jours" % (
            rec.get("posted_90d", 0), "s" if rec.get("posted_90d", 0) > 1 else "",
            "s" if rec.get("posted_90d", 0) > 1 else "")
        spark = ('<h2>Rythme de recrutement</h2>\n<div class="spark">%s</div>'
                 '<p class="sub">%s · sur 12 mois (première apparition sur le board).</p>'
                 % (bars, esc(rhythm)))

    # ---- stack cloud (links to techno facets when they exist) -----------
    stack_html = ""
    if rec.get("stack"):
        chips = []
        for item in rec["stack"]:
            s = item["name"]
            fslug = "stack-%s" % slugify(s)
            label = "%s<span style='opacity:.55'> ·%d</span>" % (esc(s), item["n"])
            if fslug in live_facets:
                chips.append('<a href="../emploi/%s.html"><b>%s</b></a>' % (fslug, label))
            else:
                chips.append("<b>%s</b>" % label)
        top = [item["name"] for item in rec["stack"][:8]]
        intro = ('<p class="sub">Les offres tech actuellement publiées par %s mentionnent '
                 'notamment %s.</p>' % (esc(dname), esc(_fr_join(top)))) if len(top) >= 3 else ""
        stack_html = ('<h2>Technologies utilisées dans les offres %s</h2>\n%s<div class="stack">%s</div>'
                      % (esc(dname), intro, "".join(chips)))

    # ---- breakdowns (métier / contrat / ville) ---------------------------
    # métier & contrat filter the "Offres ouvertes" list below in place (see
    # the script at the end of this page) rather than linking out to the
    # global facet page — clicking them is expected to filter *this* page.
    # "Où ils recrutent" still links out: there's no per-city list to filter to.
    has_filters = bool(rec.get("by_category")) or bool(rec.get("by_contract"))
    bre = []
    if rec.get("by_category"):
        chips = "".join(
            '<button type="button" class="chip-filter" data-cat="%s" aria-pressed="false">%s · %d</button>'
            % (esc(k), esc(CAT_LABEL.get(k, k)), v)
            for k, v in rec["by_category"].items())
        bre.append('<h2>Quels métiers tech recrute %s ?</h2>\n<div class="mini">%s</div>\n%s'
                   % (esc(dname), chips, _cat_stack_sentences(dname, jobs)))
    if rec.get("by_contract"):
        chips = "".join(
            '<button type="button" class="chip-filter" data-contract="%s" aria-pressed="false">%s · %d</button>'
            % (esc(k), esc(k), v)
            for k, v in rec["by_contract"].items())
        bre.append('<h2>Contrats proposés</h2>\n<div class="mini">%s</div>' % chips)
    if rec.get("by_city"):
        bre.append("<h2>Où %s recrute-t-il ?</h2>\n" % esc(dname)
                   + _mini_links([(d, c) for d, _raw, c in cities], live_facets,
                                 lambda d: next((slugify(r) for dd, r, _ in cities if dd == d), None)))
    if rec.get("remote_roles"):
        bre.append('<p class="sub">%d poste%s ouvert%s au télétravail.</p>' % (
            rec["remote_roles"], "s" if rec["remote_roles"] > 1 else "",
            "s" if rec["remote_roles"] > 1 else ""))
    if has_filters:
        bre.append('<p class="sub filter-status" id="filterStatus" hidden></p>')
    breakdown_html = "\n".join(bre)

    sal_html = ""
    if rec.get("salary_samples"):
        sal_html = ("<h2>Salaires affichés</h2>\n<div class=\"k\">%s</div>" % "".join(
            '<span class="sal">%s</span>' % esc(s) for s in rec["salary_samples"]))

    benefits_html = ""
    if rec.get("benefits"):
        benefits_html = ('<h2>Avantages mentionnés dans les offres</h2>\n<div class="mini">%s</div>'
                         % "".join("<span>%s</span>" % esc(b) for b in rec["benefits"]))

    jobs_sorted = sorted(jobs, key=lambda j: (j.get("first_seen") or "", j.get("published_at") or ""),
                         reverse=True)
    jobs_html = "<h2>Offres ouvertes (%d)</h2>\n%s" % (len(jobs_sorted), _company_list(jobs_sorted))

    # in-place filtering for the "Par métier" / "Par contrat" chips above —
    # no page reload, no navigation away from the company (see has_filters)
    filter_js = "" if not has_filters else """<script>
(function(){
  var list = document.getElementById('companyJobs');
  var status = document.getElementById('filterStatus');
  if(!list) return;
  var active = {cat: null, contract: null};
  var items = Array.prototype.slice.call(list.querySelectorAll('li.job'));
  var chips = Array.prototype.slice.call(document.querySelectorAll('.chip-filter'));
  function apply(){
    var shown = 0;
    items.forEach(function(li){
      var ok = (!active.cat || li.dataset.cat === active.cat)
             && (!active.contract || li.dataset.contract === active.contract);
      li.hidden = !ok;
      if(ok) shown++;
    });
    chips.forEach(function(c){
      var on = (c.dataset.cat && c.dataset.cat === active.cat)
            || (c.dataset.contract && c.dataset.contract === active.contract);
      c.setAttribute('aria-pressed', String(!!on));
    });
    if(!status) return;
    if(active.cat || active.contract){
      status.hidden = false;
      status.innerHTML = (shown ? shown + (shown > 1 ? ' offres correspondent' : ' offre correspond')
        : 'Aucune offre ne correspond') + ' · <button type="button" id="filterClearBtn">✕ afficher toutes les offres</button>';
      document.getElementById('filterClearBtn').addEventListener('click', function(){
        active.cat = null; active.contract = null; apply();
      });
    } else {
      status.hidden = true; status.innerHTML = '';
    }
  }
  chips.forEach(function(c){
    c.addEventListener('click', function(){
      if(c.dataset.cat) active.cat = (active.cat === c.dataset.cat) ? null : c.dataset.cat;
      if(c.dataset.contract) active.contract = (active.contract === c.dataset.contract) ? null : c.dataset.contract;
      apply();
    });
  });
})();
</script>"""

    # ---- JSON-LD -------------------------------------------------------------
    org_ld = {"@context": "https://schema.org", "@type": "Organization", "name": dname,
              "url": dom or canonical}
    if rec.get("logo"):
        org_ld["logo"] = abs_url(rec["logo"])
    if p.get("description"):
        org_ld["description"] = p["description"]
    same_as = [u for u in p.get("socials", {}).values() if u]
    if same_as:
        org_ld["sameAs"] = same_as
    if p.get("headcount"):
        org_ld["numberOfEmployees"] = {"@type": "QuantitativeValue", "value": p["headcount"]}
    if p.get("founded"):
        org_ld["foundingDate"] = str(p["founded"])
    if p.get("hq_city"):
        org_ld["address"] = {"@type": "PostalAddress", "addressLocality": p["hq_city"],
                             "addressCountry": p.get("hq_country") or "FR"}
    list_ld = {
        "@context": "https://schema.org", "@type": "ItemList",
        "itemListElement": [
            {"@type": "ListItem", "position": i + 1,
             "url": "%s/offre/%s.html" % (SITE_URL, j["_slug"])}
            for i, j in enumerate(jobs_sorted)],
    }
    crumbs = {
        "@context": "https://schema.org", "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Accueil", "item": SITE_URL + "/"},
            {"@type": "ListItem", "position": 2, "name": "Entreprises",
             "item": SITE_URL + "/entreprise/"},
            {"@type": "ListItem", "position": 3, "name": dname, "item": canonical},
        ],
    }

    where = (" à " + esc(city_names[0] if city_names else city)) if (city_names or city) else " en PACA"
    h1_where = ("à %s" % _fr_join(city_names[:3])) if city_names else "en PACA"
    lead_html = _company_lead(rec, dname, n, cities, live_facets)
    body = """
<nav class="bc"><a href="{home}">Accueil</a> › <a href="{hub}">Entreprises</a> › {name}</nav>
{cover}
<div class="cohead">{logo}
  <div><h1>{dname} recrutement : offres tech {h1_where}</h1>
  <p class="sub" style="margin:0">{n} offre{s} dev · data · produit · design{where}.</p></div>
</div>
{lead}
{badges}
<div class="card">
  {facts}
  {social}
  {desc}
</div>
{spark}
{stack}
{breakdown}
{benefits}
{sal}
{jobs}
{filter_js}
<p class="sub" style="margin-top:22px">Données agrégées depuis les offres publiées, mises à jour le {gen}.
Une info à corriger ? <a href="mailto:hello@sudtechjobs.com">hello@sudtechjobs.com</a></p>
""".format(
        home=SITE_URL + "/", hub=SITE_URL + "/entreprise/", name=esc(dname),
        dname=esc(dname), h1_where=esc(h1_where), lead=lead_html,
        cover=cover, logo=logo_html,
        n=n, s="s" if n > 1 else "", where=where,
        badges=badges_html, facts=facts_html, social=social_html, desc=desc_html,
        spark=spark, stack=stack_html, breakdown=breakdown_html,
        benefits=benefits_html, sal=sal_html, jobs=jobs_html, filter_js=filter_js,
        gen=esc(generated),
    )
    # recruitment-intent snippet (the GSC queries are "<marque> recrutement
    # <ville>"), not the company blurb — that one still goes in the JSON-LD
    cats = [CAT_LABEL[k] for k in (rec.get("by_category") or {}) if k in CAT_LABEL][:3]
    meta = "%s recrute : %d offre%s tech %s%s. Postes, stack et contrats, mis à jour chaque jour." % (
        dname, n, "s" if n > 1 else "", h1_where,
        (" (%s)" % ", ".join(cats)) if cats else "")
    head_extra = jsonld(org_ld) + "\n" + jsonld(list_ld) + "\n" + jsonld(crumbs)
    return shell(title=company_title(dname, n, city_names),
                 description=meta, canonical=canonical, head_extra=head_extra, body=body)


def render_companies_hub(companies, generated):
    canonical = SITE_URL + "/entreprise/"
    rows = "".join(
        '<li><a href="{s}.html">{n}</a><div class="co">{meta}</div></li>'.format(
            s=c["slug"], n=esc(_display_name(c["name"])),
            meta=esc(" · ".join(x for x in [
                "%d offre%s" % (c["open_roles"], "s" if c["open_roles"] > 1 else ""),
                c.get("city") or "",
                (c.get("profile") or {}).get("sectors", [None])[0] or "",
                (c.get("ecosystems") or [None])[0] or "",
            ] if x)))
        for c in companies)
    ld = {
        "@context": "https://schema.org", "@type": "ItemList",
        "itemListElement": [
            {"@type": "ListItem", "position": i + 1, "name": _display_name(c["name"]),
             "url": "%s/entreprise/%s.html" % (SITE_URL, c["slug"])}
            for i, c in enumerate(companies)],
    }
    total = sum(c["open_roles"] for c in companies)
    body = """
<nav class="bc"><a href="{home}">Accueil</a> › Entreprises</nav>
<h1>Les entreprises qui recrutent dans la tech en PACA</h1>
<p class="sub">{nc} entreprises, {total} offres dev, data, produit &amp; design dans le sud
de la France. Mis à jour le {gen}.</p>
<ul class="jobs">{rows}</ul>
""".format(home=SITE_URL + "/", nc=len(companies), total=total, gen=esc(generated), rows=rows)
    return shell(
        title="Entreprises tech qui recrutent en PACA | sudtechjobs",
        description="Toutes les boîtes tech du sud de la France qui recrutent : "
                    "effectif, secteur, stack, offres ouvertes. Marseille, Aix, Nice, "
                    "Sophia-Antipolis, Toulon, Avignon.",
        canonical=canonical, head_extra=jsonld(ld), body=body)


# --------------------------------------------------------------------------- #
#  main                                                                       #
# --------------------------------------------------------------------------- #
def wipe_html(dirpath, keep):
    if not os.path.isdir(dirpath):
        return
    for fn in os.listdir(dirpath):
        if fn.endswith(".html") and fn not in keep:
            os.remove(os.path.join(dirpath, fn))


def patch_home_count(n, n_remote):
    """site/index.html is hand-written (not rendered here) but its "about" block and
    meta description quote the live offer count, so crawlers that don't run
    the page's JS still see today's number. Rewrite just those spots."""
    p = os.path.join(SITE, "index.html")
    try:
        html = open(p, encoding="utf-8").read()
    except OSError:
        return
    new = re.sub(r'(<b id="heroCount">)\d+(</b>)', r"\g<1>%d\g<2>" % n, html)
    new = re.sub(r'(<b id="remoteCount">)\d+(</b>)', r"\g<1>%d\g<2>" % n_remote, new)
    new = re.sub(r'(<meta name="description" content=")\d+( offres)', r"\g<1>%d\g<2>" % n, new)
    if new != html:
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(new)


def main():
    if not os.path.exists(FEED):
        sys.exit("no %s — run jobboard/build.py first" % FEED)
    feed = json.load(open(FEED, encoding="utf-8"))
    jobs = feed.get("jobs", [])
    if not jobs:
        sys.exit("feed has no jobs")
    generated = (feed.get("generated_at") or "")[:10]

    for j in jobs:
        j["_slug"] = j.get("slug") or job_slug(j)   # build.py stamps `slug`; recompute if absent

    # company rows (build_companies.py). Optional: without it the offer/facet
    # pages still render, just with no company pages and no cross-links.
    companies = []
    try:
        companies = json.load(open(COMPANIES, encoding="utf-8")).get("companies", [])
    except (OSError, ValueError):
        print("render_pages: no %s — skipping company pages "
              "(run jobboard/build_companies.py)" % COMPANIES, file=sys.stderr)
    company_by_key = {_company_key(c["name"]): c for c in companies}
    for j in jobs:
        c = company_by_key.get(_company_key(j.get("company")))
        if c:
            j["_company_slug"] = c["slug"]
            j["_company"] = c
            # WTTJ jobs already carry their own `logo`; ATS-sourced ones
            # (SmartRecruiters, Workday, ...) never do, so without this
            # fallback job_li() and the JobPosting JSON-LD silently show a
            # letter tile / omit the logo for roughly half the feed even
            # though build_companies.py already resolved one (WTTJ or a
            # manual profile) onto the company record.
            j.setdefault("logo", c.get("logo"))

    # real photo per city for the /emploi/<ville>.html hero (city_images.py).
    # Optional: cities just get the designed gradient/skyline banner without it.
    city_images = {}
    try:
        city_images = json.load(open(CITY_IMAGES, encoding="utf-8"))
    except (OSError, ValueError):
        print("render_pages: no %s — city hero banners use the designed "
              "fallback (run jobboard/city_images.py)" % CITY_IMAGES, file=sys.stderr)

    # daily snapshots (history.py) for the city pages' "évolution" line.
    # Optional: pages just skip that line without it.
    history = _load_history()

    # company-per-city hiring pages (needs the _company stamps above)
    hiring_live = []
    for hub in HIRING_HUBS:
        rows = compute_city_hiring(jobs, hub[3])
        if len(rows) >= MIN_HIRING_COMPANIES:
            hiring_live.append((hub, rows))
    hiring_hubs = [h for h, _ in hiring_live]

    def hiring_hub_for(city):
        return next((h for h in hiring_hubs if _in_hub(city, h[3])), None)

    offre_dir = os.path.join(SITE, "offre")
    emploi_dir = os.path.join(SITE, "emploi")
    entreprise_dir = os.path.join(SITE, "entreprise")
    os.makedirs(offre_dir, exist_ok=True)
    os.makedirs(emploi_dir, exist_ok=True)
    os.makedirs(entreprise_dir, exist_ok=True)

    # ---- facets ----------------------------------------------------------
    # slug -> dict(h1, intro, test, kind)
    facets = {}

    def add_facet(slug, h1, intro, test, kind, ctx):
        facets[slug] = {"h1": h1, "intro": intro, "test": test, "kind": kind, "ctx": ctx}

    # ctx = what the page is about, for its editorial layer (_facet_editorial)
    def ctx_for(*, count_tpl, of, at, list_h2, tech_q=None, fixed=(), cat=None,
                city=None, stack=None):
        return {"count_tpl": count_tpl, "of": of, "at": at, "list_h2": list_h2,
                "tech_q": tech_q or "Quelles technologies sont demandées %s ?" % at,
                "fixed": set(fixed), "cat": cat, "city": city, "stack": stack}

    cities = sorted({j["city"] for j in jobs if j.get("city") and j["city"] != "Remote"})
    stacks = {}
    for j in jobs:
        for s in (j.get("stack") or []):
            stacks[s] = stacks.get(s, 0) + 1

    for cat, (label, _short) in CATS.items():
        add_facet(slugify(cat), "Emplois %s en PACA" % label,
                  "Postes %s dans les entreprises tech de Provence-Alpes-Côte d'Azur." % label,
                  (lambda c: (lambda j: j.get("category") == c))(cat), "métier",
                  ctx_for(count_tpl="{n} %s actuellement ouvertes en PACA." % label,
                          of=label, at="pour les postes %s" % label, fixed=("cat",), cat=cat,
                          list_h2="Les offres %s actuellement ouvertes" % label))

    for city in cities:
        add_facet(slugify(city), "Emplois tech à %s" % city,
                  "Offres dev, data, produit & design à %s et alentours." % city,
                  (lambda c: (lambda j: j.get("city") == c))(city), "ville",
                  ctx_for(count_tpl="{n} tech actuellement ouvertes à %s." % city,
                          of="tech", at="à %s" % city, fixed=("city",), city=city,
                          list_h2="Les offres tech à %s actuellement ouvertes" % city))

    # ---- département roll-ups (PACA) ------------------------------------
    # One page per département, aggregating its cities. Thin ones (04/05 and
    # usually 84) fall below MIN_FACET and are dropped by the live_facets gate.
    seen_depts = {CITY_DEPT.get(slugify(c)) for c in cities}
    unknown = sorted({c for c in cities if slugify(c) not in CITY_DEPT})
    if unknown:
        print("render_pages: cities with no département mapping: %s"
              % ", ".join(unknown), file=sys.stderr)
    for code, (dslug, _dname, dwhere) in PACA_DEPTS.items():
        if code not in seen_depts:
            continue
        add_facet(
            "dept-%s" % dslug,
            "Emplois tech %s" % dwhere,
            "Toutes les offres dev, data, produit & design des entreprises tech "
            "%s (%s) et de ses villes." % (dwhere, code),
            (lambda cd: (lambda j: CITY_DEPT.get(slugify(j.get("city") or "")) == cd))(code),
            "département",
            ctx_for(count_tpl="{n} tech actuellement ouvertes %s." % dwhere,
                    of="tech", at=dwhere,
                    list_h2="Les offres tech %s actuellement ouvertes" % dwhere))

    for cat, (label, _short) in CATS.items():
        for city in cities:
            n = sum(1 for j in jobs if j.get("category") == cat and j.get("city") == city)
            if n >= MIN_FACET:
                add_facet(
                    "%s-%s" % (slugify(cat), slugify(city)),
                    "Emplois %s à %s" % (label, city),
                    "Postes %s à %s : %d offres des boîtes tech du sud." % (label, city, n),
                    (lambda c, ci: (lambda j: j.get("category") == c and j.get("city") == ci))(cat, city),
                    "métier×ville",
                    ctx_for(count_tpl="{n} %s actuellement ouvertes à %s." % (label, city),
                            of=label, at="pour les postes %s à %s" % (label, city),
                            fixed=("cat", "city"), cat=cat, city=city,
                            list_h2="Les offres %s à %s actuellement ouvertes" % (label, city)))

    top_stacks = [s for s, n in sorted(stacks.items(), key=lambda x: -x[1])
                  if n >= MIN_STACK and slugify(s) not in STACK_DENY]
    for s in top_stacks:
        add_facet("stack-%s" % slugify(s), "Emplois %s en PACA" % s,
                  "Offres tech mentionnant %s dans le sud de la France." % s,
                  (lambda st: (lambda j: st in (j.get("stack") or [])))(s), "techno",
                  ctx_for(count_tpl="{n} mentionnent actuellement %s dans la région." % s,
                          of=s, at="en %s" % s, fixed=("stack",), stack=s,
                          tech_q="Quelles technologies accompagnent %s ?" % s,
                          list_h2="Les offres %s actuellement ouvertes" % s))
        for city in cities:
            n = sum(1 for j in jobs if s in (j.get("stack") or []) and j.get("city") == city)
            if n >= MIN_FACET:
                add_facet(
                    "stack-%s-%s" % (slugify(s), slugify(city)),
                    "Emplois %s à %s" % (s, city),
                    "Postes tech %s à %s : %d offres." % (s, city, n),
                    (lambda st, ci: (lambda j: st in (j.get("stack") or []) and j.get("city") == ci))(s, city),
                    "techno×ville",
                    ctx_for(count_tpl="{n} mentionnent actuellement %s à %s." % (s, city),
                            of=s, at="en %s à %s" % (s, city), fixed=("stack", "city"),
                            stack=s, city=city,
                            tech_q="Quelles technologies accompagnent %s à %s ?" % (s, city),
                            list_h2="Les offres %s à %s actuellement ouvertes" % (s, city)))

    add_facet("teletravail", "Emplois tech en télétravail dans le sud",
              "Offres full remote et télétravail des entreprises tech de PACA.",
              lambda j: j.get("city") == "Remote" or (j.get("remote") or "") in REMOTE_FULL,
              "télétravail",
              ctx_for(count_tpl="{n} tech en full remote ou télétravail actuellement ouvertes.",
                      of="en télétravail", at="en télétravail", fixed=("remote",),
                      list_h2="Les offres en télétravail actuellement ouvertes"))
    for cat, (label, _short) in CATS.items():
        n = sum(1 for j in jobs
                if (j.get("category") == cat)
                and (j.get("city") == "Remote" or (j.get("remote") or "") in REMOTE_FULL))
        if n >= MIN_FACET:
            add_facet("%s-teletravail" % slugify(cat),
                      "Emplois %s en télétravail" % label,
                      "Postes %s full remote / télétravail, entreprises tech du sud." % label,
                      (lambda c: (lambda j: j.get("category") == c and (
                          j.get("city") == "Remote" or (j.get("remote") or "") in REMOTE_FULL)))(cat),
                      "métier×télétravail",
                      ctx_for(count_tpl="{n} %s en télétravail actuellement ouvertes." % label,
                              of="%s en télétravail" % label,
                              at="pour les postes %s en télétravail" % label,
                              fixed=("cat", "remote"), cat=cat,
                              list_h2="Les offres %s en télétravail actuellement ouvertes" % label))

    # resolve which facets actually have enough jobs; attach jobs
    live_facets = {}
    for slug, f in facets.items():
        matched = [j for j in jobs if f["test"](j)]
        threshold = 1 if f["kind"] == "métier" else MIN_FACET
        if len(matched) >= threshold:
            matched.sort(key=lambda j: (j.get("first_seen") or "", j.get("published_at") or ""),
                         reverse=True)
            f["jobs"] = matched
            live_facets[slug] = f

    # give each job a link to its best "métier×ville" facet (for the offer page)
    for j in jobs:
        cand = "%s-%s" % (slugify(j.get("category") or ""), slugify(j.get("city") or ""))
        j["_facet_slug"] = cand if cand in live_facets else (
            slugify(j.get("category") or "") if slugify(j.get("category") or "") in live_facets else None)

    # ---- write offer pages --------------------------------------------------
    by_cat_city = {}
    by_company = {}
    for j in jobs:
        by_cat_city.setdefault((j.get("category"), j.get("city")), []).append(j)
        ckey = (j.get("company") or "").strip().lower()
        if ckey:
            by_company.setdefault(ckey, []).append(j)

    offer_files = set()
    for j in jobs:
        ckey = (j.get("company") or "").strip().lower()
        # other openings at the same company (shown in a dedicated block)
        same_co = [s for s in by_company.get(ckey, []) if s is not j][:8]
        same_co_ids = {id(s) for s in same_co}
        # "similaires" = same métier×ville, but not the same company (that has its own block)
        sims = [s for s in by_cat_city.get((j.get("category"), j.get("city")), [])
                if s is not j and id(s) not in same_co_ids][:5]
        fn = j["_slug"] + ".html"
        offer_files.add(fn)
        with open(os.path.join(offre_dir, fn), "w", encoding="utf-8") as fh:
            fh.write(render_offer(j, sims, same_co))

    # ---- expired-offer hygiene -----------------------------------------------
    # Track every slug we have ever published. When one drops out of the feed,
    # keep its URL alive as a `noindex` tombstone (redirect to the facet) for
    # TOMBSTONE_DAYS, then let it 404. Tombstones are NOT put in the sitemap.
    today = datetime.now(timezone.utc).date().isoformat()
    tomb_cutoff = (datetime.now(timezone.utc)
                   - timedelta(days=TOMBSTONE_DAYS)).date().isoformat()
    try:
        oindex = json.load(open(OFFER_INDEX, encoding="utf-8"))
    except (OSError, ValueError):
        oindex = {}

    live_slugs = set()
    for j in jobs:
        s = j["_slug"]
        live_slugs.add(s)
        e = oindex.get(s) or {}
        e.update({
            "title": j.get("title"), "company": j.get("company"),
            "city": j.get("city"), "category": j.get("category"),
            "facet_slug": j.get("_facet_slug"),
            "last_seen": today, "expired_at": None,
        })
        e.setdefault("first_seen",
                     (j.get("first_seen") or j.get("published_at") or today)[:10])
        oindex[s] = e

    for s, e in oindex.items():
        if s not in live_slugs and not e.get("expired_at"):
            e["expired_at"] = today

    tombstone_files = set()
    for s in list(oindex):
        e = oindex[s]
        exp = e.get("expired_at")
        if not exp:
            continue
        if exp < tomb_cutoff:
            del oindex[s]                       # long gone — forget it, let it 404
            continue
        fn = s + ".html"
        if fn in offer_files:                   # somehow back in the feed — skip
            continue
        tombstone_files.add(fn)
        crec = company_by_key.get(_company_key(e.get("company")))
        with open(os.path.join(offre_dir, fn), "w", encoding="utf-8") as fh:
            fh.write(render_tombstone(s, e, crec))

    os.makedirs(DATA, exist_ok=True)
    with open(OFFER_INDEX, "w", encoding="utf-8") as fh:
        json.dump(oindex, fh, ensure_ascii=False, indent=0, sort_keys=True)

    # ---- write facet pages ------------------------------------------------
    FAMILY = {
        "métier": ("métier", "métier×ville"),
        "métier×ville": ("métier", "métier×ville"),
        "ville": ("ville", "département"),
        "département": ("département", "ville"),
        "techno": ("techno", "techno×ville"),
        "techno×ville": ("techno", "techno×ville"),
        "télétravail": ("télétravail", "métier×télétravail"),
        "métier×télétravail": ("télétravail", "métier×télétravail"),
    }

    def siblings_for(slug, f):
        want = FAMILY.get(f["kind"], (f["kind"],))
        toks = set(slug.split("-"))
        fam = [(s2, f2["h1"].replace("Emplois ", "")
                              .replace("tech dans ", "").replace("tech à ", ""))
               for s2, f2 in live_facets.items()
               if s2 != slug and f2["kind"] in want]
        # related first (shares a city / techno / métier token with this slug)
        fam.sort(key=lambda sl: (-len(toks & set(sl[0].split("-"))), sl[1]))
        return fam[:12]

    facet_files = set()
    for slug, f in live_facets.items():
        fn = slug + ".html"
        facet_files.add(fn)
        city = f["h1"][len("Emplois tech à "):] if f["kind"] == "ville" else None
        with open(os.path.join(emploi_dir, fn), "w", encoding="utf-8") as fh:
            fh.write(render_facet(slug=slug, h1=f["h1"], intro=f["intro"],
                                  jobs=f["jobs"], siblings=siblings_for(slug, f),
                                  generated=generated, kind=f["kind"], city=city,
                                  city_image=city_images.get(city) if city else None,
                                  live_facets=live_facets, history=history, ctx=f["ctx"],
                                  hiring_hub=hiring_hub_for(city) if city else None))

    # ---- hub -------------------------------------------------------------
    def grp(kinds, strip):
        return sorted(
            ((s, f["h1"].replace(strip, "")) for s, f in live_facets.items() if f["kind"] in kinds),
            key=lambda x: x[1])
    groups = [
        ("Par ville", grp(("ville",), "Emplois tech à ")),
        ("Par département", grp(("département",), "Emplois tech dans ")),
        ("Par métier", grp(("métier", "métier×ville"), "Emplois ")),
        ("Par techno", grp(("techno", "techno×ville"), "Emplois ")),
        ("Télétravail", grp(("télétravail", "métier×télétravail"), "Emplois ")),
    ]
    with open(os.path.join(emploi_dir, "index.html"), "w", encoding="utf-8") as fh:
        fh.write(render_hub(groups, generated))
    facet_files.add("index.html")

    # ---- company pages --------------------------------------------------
    jobs_by_company = {}
    for j in jobs:
        jobs_by_company.setdefault(j.get("company"), []).append(j)
    company_files = set()
    for c in companies:
        cjobs = jobs_by_company.get(c["name"]) or []
        if not cjobs:
            continue
        fn = c["slug"] + ".html"
        company_files.add(fn)
        with open(os.path.join(entreprise_dir, fn), "w", encoding="utf-8") as fh:
            fh.write(render_company(c, cjobs, generated, live_facets))
    if companies:
        live_companies = [c for c in companies if (c["slug"] + ".html") in company_files]
        with open(os.path.join(entreprise_dir, "index.html"), "w", encoding="utf-8") as fh:
            fh.write(render_companies_hub(live_companies, generated))
        company_files.add("index.html")

    # ---- "entreprises qui recrutent à <ville>" ---------------------------
    hiring_dir = os.path.join(SITE, HIRING_DIR)
    os.makedirs(hiring_dir, exist_ok=True)
    hiring_files = set()
    for hub, rows in hiring_live:
        fn = hub[0] + ".html"
        hiring_files.add(fn)
        with open(os.path.join(hiring_dir, fn), "w", encoding="utf-8") as fh:
            fh.write(render_city_hiring(hub, rows, generated, live_facets, hiring_hubs))

    # ---- monthly barometer -------------------------------------------------
    baro_dir = os.path.join(SITE, BARO_DIR)
    os.makedirs(baro_dir, exist_ok=True)
    baro_files = set()
    baro_months = []
    try:
        ledger = list(json.load(open(LEDGER, encoding="utf-8")).values())
    except (OSError, ValueError):
        ledger = []
        print("render_pages: no %s — skipping the barometer (run jobboard/history.py "
              "ledger)" % LEDGER, file=sys.stderr)
    if ledger:
        # the ledger keeps the category an offer had when last seen, so offers
        # that expired before a taxonomy change (DevOps / Cyber / Architecte
        # split out of "eng" mid-September) would skew month-to-month mixes.
        # Re-run today's title classifier; keep the stored one when the title
        # alone isn't conclusive (the full classify also uses the stack).
        from classify import classify
        for r in ledger:
            c = classify(r.get("title") or "")
            if c:
                r["category"] = c
        l_start = min(r["first_seen"] for r in ledger)
        l_last = max(r["last_seen"] for r in ledger)
        y, mo = int(l_start[:4]), int(l_start[5:7])
        while "%04d-%02d" % (y, mo) <= l_last[:7]:
            baro_months.append(compute_month(ledger, y, mo, l_start, l_last))
            y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
        co_slugs = {_company_key(c["name"]): c["slug"] for c in companies
                    if (c["slug"] + ".html") in company_files}
        for i, st in enumerate(baro_months):
            prev = baro_months[i - 1] if i else None
            bslug, bhtml = render_barometre(st, prev, baro_months, co_slugs, generated)
            baro_files.add(bslug + ".html")
            with open(os.path.join(baro_dir, bslug + ".html"), "w", encoding="utf-8") as fh:
                fh.write(bhtml)
        with open(os.path.join(baro_dir, "index.html"), "w", encoding="utf-8") as fh:
            fh.write(render_barometre_hub(baro_months, baro_files))
        baro_files.add("index.html")

    # ---- legal pages (site root) ----------------------------------------
    legal = [
        ("mentions-legales", "Mentions légales | sudtechjobs",
         "Mentions légales de sudtechjobs : éditeur, hébergeur, origine des offres, "
         "propriété intellectuelle, responsabilité.",
         "Mentions légales", MENTIONS_LEGALES),
        ("cgu", "Conditions générales d’utilisation | sudtechjobs",
         "Conditions générales d’utilisation de sudtechjobs, agrégateur gratuit d’offres "
         "d’emploi tech dans le sud de la France.",
         "Conditions générales d’utilisation", CGU),
        ("confidentialite", "Politique de confidentialité | sudtechjobs",
         "Politique de confidentialité (RGPD) de sudtechjobs : mesure d’audience sans "
         "cookie, données traitées, vos droits.",
         "Politique de confidentialité", CONFIDENTIALITE),
    ]
    for slug, title, desc, h1, inner in legal:
        with open(os.path.join(SITE, slug + ".html"), "w", encoding="utf-8") as fh:
            fh.write(render_legal(slug=slug, title=title, description=desc,
                                  h1=h1, inner=inner))
    with open(os.path.join(SITE, "a-propos.html"), "w", encoding="utf-8") as fh:
        fh.write(render_about())
    with open(os.path.join(SITE, "methodologie.html"), "w", encoding="utf-8") as fh:
        fh.write(render_methodology(jobs, generated))
    patch_home_count(len(jobs), sum(1 for j in jobs if j.get("city") == "Remote"))
    with open(os.path.join(SITE, "dashboard.html"), "w", encoding="utf-8") as fh:
        fh.write(render_dashboard(jobs, generated))
    with open(os.path.join(SITE, "404.html"), "w", encoding="utf-8") as fh:
        fh.write(render_404())

    # ---- guides (FAQ articles, site root + /guides/ hub) -------------------
    guides_meta = []
    for build_guide in (render_salary_guide, render_remote_guide,
                        lambda j, g: render_hiring_guide(j, g, hiring_hubs),
                        render_intern_guide, render_junior_guide, render_sophia_guide,
                        render_reconversion_guide):
        guide_slug, guide_html, card_title, card_desc = build_guide(jobs, generated)
        guides_meta.append((guide_slug, card_title, card_desc))
        with open(os.path.join(SITE, guide_slug + ".html"), "w", encoding="utf-8") as fh:
            fh.write(guide_html)
    guide_slugs = [g[0] for g in guides_meta]
    guides_dir = os.path.join(SITE, "guides")
    os.makedirs(guides_dir, exist_ok=True)
    with open(os.path.join(guides_dir, "index.html"), "w", encoding="utf-8") as fh:
        hub_cards = guides_meta
        if baro_months:
            last = baro_months[-1]
            hub_cards = [(BARO_DIR + "/", "Baromètre mensuel de l’emploi tech en PACA",
                          "%s : %d offres tech, %d entreprises qui recrutent. Métiers, villes, "
                          "salaires, mois par mois." % (
                              _month_label(last["y"], last["m"]).capitalize(), last["n"],
                              last["n_companies"]))] + guides_meta
        fh.write(render_guides_hub(hub_cards, generated))

    # ---- sitemaps + robots -------------------------------------------------
    # A sitemap index pointing at two children: the browse pages, and a dedicated
    # offers sitemap (live postings only — Google for Jobs discovers JobPosting
    # pages from this one). Tombstones and 404s stay out of both.
    def _urlset(entries):
        return ('<?xml version="1.0" encoding="UTF-8"?>\n'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
                + "\n".join(entries) + "\n</urlset>\n")

    pages = ['<url><loc>%s/</loc><changefreq>daily</changefreq><priority>1.0</priority></url>'
             % SITE_URL,
             '<url><loc>%s/emploi/</loc><changefreq>daily</changefreq><priority>0.8</priority></url>'
             % SITE_URL]
    pages.append('<url><loc>%s/a-propos.html</loc><changefreq>monthly</changefreq>'
                 '<priority>0.5</priority></url>' % SITE_URL)
    pages.append('<url><loc>%s/methodologie.html</loc><lastmod>%s</lastmod>'
                 '<changefreq>weekly</changefreq><priority>0.5</priority></url>'
                 % (SITE_URL, today))
    pages.append('<url><loc>%s/dashboard.html</loc><lastmod>%s</lastmod>'
                 '<changefreq>daily</changefreq><priority>0.6</priority></url>'
                 % (SITE_URL, today))
    pages.append('<url><loc>%s/guides/</loc><lastmod>%s</lastmod><changefreq>daily</changefreq>'
                 '<priority>0.7</priority></url>' % (SITE_URL, today))
    for guide_slug in guide_slugs:
        pages.append('<url><loc>%s/%s.html</loc><lastmod>%s</lastmod><changefreq>daily</changefreq>'
                     '<priority>0.7</priority></url>' % (SITE_URL, guide_slug, today))
    for fn in sorted(baro_files):
        loc = "%s/%s/%s" % (SITE_URL, BARO_DIR, "" if fn == "index.html" else fn)
        pages.append('<url><loc>%s</loc><lastmod>%s</lastmod><changefreq>daily</changefreq>'
                     '<priority>0.7</priority></url>' % (loc, today))
    for fn in sorted(hiring_files):
        pages.append('<url><loc>%s/%s/%s</loc><lastmod>%s</lastmod><changefreq>daily</changefreq>'
                     '<priority>0.7</priority></url>' % (SITE_URL, HIRING_DIR, fn, today))
    for slug in ("mentions-legales", "cgu", "confidentialite"):
        pages.append('<url><loc>%s/%s.html</loc><changefreq>yearly</changefreq>'
                     '<priority>0.2</priority></url>' % (SITE_URL, slug))
    for slug in sorted(live_facets):
        pages.append('<url><loc>%s/emploi/%s.html</loc><lastmod>%s</lastmod>'
                     '<changefreq>daily</changefreq><priority>0.7</priority></url>'
                     % (SITE_URL, slug, today))
    if companies:
        pages.append('<url><loc>%s/entreprise/</loc><lastmod>%s</lastmod>'
                     '<changefreq>daily</changefreq><priority>0.7</priority></url>'
                     % (SITE_URL, today))
        for fn in sorted(company_files):
            if fn == "index.html":
                continue
            pages.append('<url><loc>%s/entreprise/%s</loc><lastmod>%s</lastmod>'
                         '<changefreq>weekly</changefreq><priority>0.6</priority></url>'
                         % (SITE_URL, fn, today))

    offers = []
    for j in jobs:
        lm = (j.get("first_seen") or j.get("published_at") or today)[:10]
        offers.append('<url><loc>%s/offre/%s.html</loc><lastmod>%s</lastmod>'
                      '<changefreq>daily</changefreq><priority>0.6</priority></url>'
                      % (SITE_URL, j["_slug"], lm))

    with open(os.path.join(SITE, "sitemap-pages.xml"), "w", encoding="utf-8") as fh:
        fh.write(_urlset(pages))
    with open(os.path.join(SITE, "sitemap-offres.xml"), "w", encoding="utf-8") as fh:
        fh.write(_urlset(offers))
    index = ('<?xml version="1.0" encoding="UTF-8"?>\n'
             '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
             '<sitemap><loc>%s/sitemap-pages.xml</loc><lastmod>%s</lastmod></sitemap>\n'
             '<sitemap><loc>%s/sitemap-offres.xml</loc><lastmod>%s</lastmod></sitemap>\n'
             '</sitemapindex>\n' % (SITE_URL, today, SITE_URL, today))
    with open(os.path.join(SITE, "sitemap.xml"), "w", encoding="utf-8") as fh:
        fh.write(index)
    with open(os.path.join(SITE, "robots.txt"), "w", encoding="utf-8") as fh:
        fh.write("User-agent: *\nAllow: /\n\nSitemap: %s/sitemap.xml\n" % SITE_URL)

    # llms.txt — a short, curated map for LLM agents (llmstxt.org format).
    hiring_lines = "".join(
        "- [Entreprises tech qui recrutent %s](%s/%s/%s.html): employeurs, ESN ou direct, "
        "métiers recherchés\n" % (h[2], SITE_URL, HIRING_DIR, h[0]) for h in hiring_hubs)
    guide_lines = "\n".join("- [%s](%s/%s.html): %s" % (t, SITE_URL, s, d)
                            for s, t, d in guides_meta)
    llms = (
        "# sudtechjobs\n\n"
        "> Agrégateur d'offres d'emploi tech (dev, data, produit, design, stages et "
        "alternances) des entreprises de Provence-Alpes-Côte d'Azur, de Marseille à "
        "Sophia-Antipolis. %d offres en ligne, mises à jour chaque jour. Chaque offre "
        "renvoie vers la page carrière de l'employeur.\n\n"
        "## Données\n\n"
        "- [jobs.json](%s/jobs.json): toutes les offres actives, JSON\n"
        "- [feed.xml](%s/feed.xml): RSS des 50 offres les plus récentes\n"
        "- [sitemap.xml](%s/sitemap.xml): index de toutes les pages\n\n"
        "## Parcourir\n\n"
        "- [Offres par métier et ville](%s/emploi/): pages filtrées (métier, techno, ville, télétravail)\n"
        "- [Entreprises qui recrutent](%s/entreprise/): fiches des employeurs tech de la région\n"
        "%s"
        "- [Baromètre mensuel](%s/barometre/): l'emploi tech en PACA mois par mois (offres, "
        "métiers, villes, recruteurs, salaires)\n"
        "- [Chiffres clés](%s/dashboard.html): instantané du marché (volumes, télétravail, salaires, top recruteurs)\n\n"
        "## Guides\n\n%s\n\n"
        "## À propos\n\n"
        "- [À propos](%s/a-propos.html): qui est derrière le site et d'où viennent les offres\n"
        "- [Méthodologie](%s/methodologie.html): sources, fréquence de mise à jour, "
        "déduplication, calcul des salaires, télétravail, technologies\n"
    ) % (len(jobs), SITE_URL, SITE_URL, SITE_URL, SITE_URL, SITE_URL, hiring_lines,
         SITE_URL, SITE_URL, guide_lines,
         SITE_URL, SITE_URL)
    with open(os.path.join(SITE, "llms.txt"), "w", encoding="utf-8") as fh:
        fh.write(llms)

    # ---- RSS feeds (site/feed.xml + site/feed-dept-<dept>.xml) --------------
    # A machine-readable stream of the newest postings. Less a reader feature
    # than plumbing: Slack/Discord RSS bots in the PACA ecosystems can point a
    # channel at it, the social auto-posters read it as their "what's new"
    # source, and partners with their own (often stale, manually-fed) job page
    # — a French Tech chapter, a cluster — can import a département-scoped feed
    # to keep theirs fresh without anyone re-posting by hand.
    RSS_MAX = 50

    def _rfc822(s):
        try:
            dt = datetime.fromisoformat((s or "").replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return format_datetime(dt)

    def _write_rss(job_list, filename, title, description):
        rss_jobs = sorted(
            job_list,
            key=lambda j: (j.get("first_seen") or j.get("published_at") or "", j["_slug"]),
            reverse=True,
        )[:RSS_MAX]
        items = []
        for j in rss_jobs:
            link = "%s/offre/%s.html" % (SITE_URL, j["_slug"])
            city = j.get("city") or ""
            is_remote = city == "Remote" or (j.get("remote") or "") in REMOTE_FULL
            cat_label = CATS.get(j.get("category"), (j.get("category"), ""))[0] or "Tech"
            meta = " · ".join(x for x in [
                cat_label, j.get("contract"),
                "télétravail" if is_remote else (city or None),
            ] if x)
            excerpt = re.sub(r"\s+", " ", (j.get("description_excerpt")
                                          or j.get("description") or "")).strip()
            if len(excerpt) > 300:
                excerpt = excerpt[:300].rsplit(" ", 1)[0].rstrip(".,;:") + "…"
            desc = meta + ((" — " + excerpt) if excerpt else "")
            pub = _rfc822(j.get("first_seen") or j.get("published_at"))
            items.append(
                "<item>"
                "<title>%s — %s</title>"
                "<link>%s</link>"
                '<guid isPermaLink="true">%s</guid>'
                "%s"
                "<description>%s</description>"
                "</item>" % (
                    esc(j.get("title")), esc(j.get("company") or "—"),
                    esc(link), esc(link),
                    ("<pubDate>%s</pubDate>" % pub) if pub else "",
                    esc(desc)))
        rss = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">\n'
            "<channel>\n"
            "<title>%s</title>\n"
            "<link>%s/</link>\n"
            '<atom:link href="%s/%s" rel="self" type="application/rss+xml"/>\n'
            "<description>%s</description>\n"
            "<language>fr-FR</language>\n"
            "<lastBuildDate>%s</lastBuildDate>\n"
            "%s\n"
            "</channel>\n</rss>\n" % (
                esc(title), SITE_URL, SITE_URL, filename, esc(description),
                format_datetime(datetime.now(timezone.utc)),
                "\n".join(items)))
        with open(os.path.join(SITE, filename), "w", encoding="utf-8") as fh:
            fh.write(rss)
        return len(items)

    n_global = _write_rss(
        jobs, "feed.xml",
        "sudtechjobs — offres tech en PACA",
        "Les dernières offres dev, data, produit & design des entreprises tech "
        "du sud de la France.")

    dept_feed_counts = {}
    for code, (dslug, _dname, dwhere) in PACA_DEPTS.items():
        dept_jobs = [j for j in jobs
                     if CITY_DEPT.get(slugify(j.get("city") or "")) == code]
        if not dept_jobs:
            continue
        fname = "feed-dept-%s.xml" % dslug
        dept_feed_counts[fname] = _write_rss(
            dept_jobs, fname,
            "sudtechjobs — offres tech %s" % dwhere,
            "Les dernières offres dev, data, produit & design des entreprises "
            "tech %s (%s)." % (dwhere, code))

    # ---- prune stale files -------------------------------------------------
    wipe_html(offre_dir, offer_files | tombstone_files)
    wipe_html(emploi_dir, facet_files)
    wipe_html(entreprise_dir, company_files)
    wipe_html(hiring_dir, hiring_files)
    wipe_html(baro_dir, baro_files)

    print("render_pages: %d offers, %d tombstones, %d facet pages, %d company pages, "
          "%d sitemap urls, feed.xml (%d items), %s"
          % (len(offer_files), len(tombstone_files), len(facet_files),
             len(company_files), len(pages) + len(offers), n_global,
             ", ".join("%s (%d)" % (f, n) for f, n in dept_feed_counts.items())
             or "no dept feeds"),
          file=sys.stderr)


if __name__ == "__main__":
    main()
