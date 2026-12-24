"""
Scrape Platinumlist comedy and desi listings for Dubai and Abu Dhabi -> data/events.json

Findings from the scraper spike that this implementation depends on:

  * Listings are server-rendered. No browser needed, no JSON API exists.
  * A Queue-it waiting room (`protectallsite`) 302s the first request of every session
    through queue.platinumlist.net and sets a cookie. Follow redirects and keep one
    Session for the whole run; every request after the first is direct.
  * Prices default to USD. The `user_currency=AED` cookie is what makes them match
    `price_from_aed`.
  * Pagination has no reliable terminator in the markup: `<link rel="next">` is emitted
    unconditionally and points at pages that do not exist. An out-of-range `?page=N`
    302s back to the bare listing URL, and that redirect is the terminator.
  * The listing card carries title, date and price but never the venue, so each event
    needs a second pass over its detail page.
  * Detail pages carry no JSON-LD. The only machine-readable date with a *year* is the
    `Event Date Timestamp` inside a `data-webengage-click` analytics payload, and there
    are two such payloads per page, only one of which has it.
  * There is no language field anywhere on the page. Language is inferred from the
    description prose (see `infer_language`), which is why it can be wrong.

Run:  python src/scrape.py
"""
import argparse
import json
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import requests
# selectolax 1.0 deleted the Modest backend this used to import, and the daily run
# died on the import the morning it shipped. Lexbor is its replacement and follows
# the HTML5 parsing rules properly; the handful of methods used here are the same,
# so it is aliased rather than renamed at thirty call sites.
from selectolax.lexbor import LexborHTMLParser as HTMLParser

ROOT = Path(__file__).resolve().parent.parent

# (city, category, listing url). abu-dhabi.platinumlist.net/event is deliberately absent:
# it is the city homepage built from carousels, not a filtered listing, and it yields
# ballet and opera rather than comedy.
LISTINGS = [
    ("Dubai", "Comedy", "https://dubai.platinumlist.net/comedy"),
    ("Dubai", "Comedy", "https://dubai.platinumlist.net/shows/comedy-shows"),
    ("Dubai", "Desi", "https://dubai.platinumlist.net/desi"),
    ("Abu Dhabi", "Comedy", "https://abu-dhabi.platinumlist.net/comedy"),
    ("Abu Dhabi", "Desi", "https://abu-dhabi.platinumlist.net/desi"),
]

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

MAX_PAGES = 12          # guard against a pagination bug turning into an unbounded crawl
RETRIES = 4
# Seconds to wait before trying blocked listings again, once per entry.
BLOCK_PAUSES = [300, 600]
BACKOFF = [2, 4, 8, 16]

# The cache stores parsed output, not raw HTML, so a change to parse_detail has to
# invalidate it. Bump this whenever parse_detail's output shape or meaning changes.
PARSER_VERSION = 8

MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}
# The listing card writes the weekday in front of the date, and it is the only thing
# on the card that says which year is meant. See pick_year.
WEEKDAYS = {d: i for i, d in enumerate(
    ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"])}

# Applied in order; first hit wins. Deliberately conservative: anything unmatched stays
# "Not stated" rather than being guessed at.
LANGUAGE_RULES = [
    (r"\bhinglish\b", "Hinglish"),
    (r"\bhindi\b.{0,40}\benglish\b|\benglish\b.{0,40}\bhindi\b", "Hindi & English"),
    (r"\bmostly in hindi\b|\bmainly in hindi\b", "Mostly Hindi"),
    (r"\bhindi\b", "Hindi"),
    (r"\burdu\b", "Urdu"),
    (r"\bpunjabi\b", "Punjabi"),
    (r"\bgujarati\b", "Gujarati"),
    (r"\bmarathi\b", "Marathi"),
    (r"\btamil\b", "Tamil"),
    (r"\btelugu\b", "Telugu"),
    (r"\bmalayalam\b", "Malayalam"),
    (r"\bcarnatic\b|\bindian classical\b", "Carnatic / Indian classical"),
    (r"\barabic\b", "Arabic"),
    (r"\brussian\b", "Russian"),
    (r"\bfrench\b", "French"),
    (r"\bin english\b|\benglish[- ]language\b|\bperformed in english\b", "English"),
]

# The analytics payload is HTML-attribute-escaped with hex entities.
UNESCAPE = [("&#x7B;", "{"), ("&#x7D;", "}"), ("&quot;", '"'), ("&#x3A;", ":"),
            ("&#x20;", " "), ("&#x2C;", ","), ("&#x5C;", "\\"), ("&#x2F;", "/"),
            ("&#x27;", "'"), ("&amp;", "&")]


# ---------------------------------------------------------------- http

def make_session():
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Upgrade-Insecure-Requests": "1",
    })
    # Without this every price comes back in USD.
    s.cookies.set("user_currency", "AED", domain=".platinumlist.net")
    return s


def fetch(session, url, delay):
    """GET with retry on transport errors and 5xx. Returns the response."""
    last = None
    for attempt in range(RETRIES):
        try:
            r = session.get(url, timeout=45, allow_redirects=True)
            if r.status_code < 500:
                time.sleep(delay)
                return r
            last = f"HTTP {r.status_code}"
        except requests.RequestException as exc:
            last = type(exc).__name__
        if attempt < RETRIES - 1:
            time.sleep(BACKOFF[attempt])
    raise RuntimeError(f"giving up on {url} after {RETRIES} attempts ({last})")


# ---------------------------------------------------------------- listings

def parse_cards(html):
    """Listing cards only. Cross-sell carousels use different markup and are excluded."""
    out = []
    for node in HTMLParser(html).css(".event-grid-item"):
        a = node.css_first("a.event-grid-item__title")
        if a is None:
            continue
        href = (a.attributes.get("href") or "").split("?")[0].rstrip("/")
        if not href:
            continue
        price = node.css_first(".price")
        when = node.css_first(".date")
        out.append({
            "url": href,
            "title": " ".join(a.text().split()),
            "card_price": " ".join(price.text().split()) if price else None,
            "card_date": " ".join(when.text().split()) if when else None,
        })
    return out


# Words that only appear on a page that is refusing to serve the listing.
CHALLENGE = ("queue-it", "queue.platinumlist", "just a moment", "attention required",
             "access denied", "are you a robot", "captcha", "verify you are human")


def why_empty(r):
    """Say why a listing came back with no cards.

    A block and a redesign both read as "0 cards", and the log could not tell them
    apart, which cost a morning. So when a listing is empty this reports what actually
    arrived: the status, where it landed, how big it was, its title, and how much of
    the grid markup survived. A challenge page is small and oddly titled; a redesign is
    a full-size listing page with the cards renamed underneath it.
    """
    tree = HTMLParser(r.text)
    node = tree.css_first("title")
    title = " ".join(node.text().split())[:90] if node else "(no title)"
    items = len(tree.css(".event-grid-item"))
    gridish = len(tree.css("[class*=event-grid]"))
    low = f"{title} {r.url}".lower()
    if r.status_code != 200:
        verdict = "not a 200"
    elif any(word in low for word in CHALLENGE):
        verdict = "a challenge or waiting-room page, not the listing"
    elif items:
        verdict = f"{items} cards, but none carry a.event-grid-item__title any more"
    elif gridish:
        verdict = "grid markup is there but .event-grid-item is gone: renamed"
    elif len(r.text) < 50_000:
        verdict = "too small to be a listing: probably blocked"
    else:
        verdict = "a full page with no event grid in it at all"
    return (f"    ^ {verdict}\n"
            f"      HTTP {r.status_code}, {len(r.text) // 1024} KB, "
            f"{items} event-grid-item, {gridish} event-grid-ish, landed on {r.url}\n"
            f"      title: {title}")


def is_blocked(r):
    """The waiting room or a challenge page, which the site serves for a while and
    then stops serving. Worth waiting out, unlike a redesign."""
    return r.status_code == 200 and any(w in r.url.lower() for w in CHALLENGE)


def crawl_listings(session, delay, log=print, listings=None, found=None):
    """Walk every listing URL to exhaustion. Returns ({url: {...card, city, categories}},
    [listings that were blocked]). Pass found to add to an earlier crawl."""
    found = {} if found is None else found
    blocked = []
    for city, category, base in listings or LISTINGS:
        total, empty = 0, None
        for page in range(1, MAX_PAGES + 1):
            url = base if page == 1 else f"{base}?page={page}"
            try:
                r = fetch(session, url, delay)
            except RuntimeError as exc:
                # A run of 503s: the site is shedding load. Page 1 means the whole
                # listing is missing, so it is tried again later.
                log(f"  {city:9s} {base.split('.net')[1]:22s} {exc}")
                if page == 1:
                    blocked.append((city, category, base))
                    total = None
                break
            # An out-of-range page 302s back to the bare listing, dropping the query.
            # That redirect is the only trustworthy end-of-pagination signal this site
            # emits: <link rel="next"> is written unconditionally and points at pages
            # that do not exist.
            if page > 1 and f"page={page}" not in r.url:
                break
            cards = parse_cards(r.text)
            if not cards:
                # Only worth explaining on the first page; later pages run out normally.
                if page == 1:
                    empty = r
                break
            for c in cards:
                rec = found.setdefault(c["url"], {**c, "city": city, "categories": set()})
                rec["categories"].add(category)
                # A card seen on several listings: keep the first non-empty date/price.
                for k in ("card_date", "card_price"):
                    if rec.get(k) is None:
                        rec[k] = c[k]
            total += len(cards)
        if total is None:
            continue
        log(f"  {city:9s} {base.split('.net')[1]:22s} {total:3d} cards")
        if empty is not None:
            log(why_empty(empty))
            if is_blocked(empty):
                blocked.append((city, category, base))
    return found, blocked


# ---------------------------------------------------------------- detail pages

def webengage_iso(html):
    """The only date on the page that carries a year. Two payloads exist; scan both."""
    for m in re.finditer(r"data-webengage-click='([^']*)'", html):
        raw = m.group(1)
        for a, b in UNESCAPE:
            raw = raw.replace(a, b)
        try:
            blocks = json.loads(raw)
        except ValueError:
            continue
        for block in (blocks if isinstance(blocks, list) else [blocks]):
            stamp = (block.get("eventData") or {}).get("Event Date Timestamp")
            if stamp:
                return stamp
    return None


def parse_artists(tree):
    """Who is on, from the block the detail page already publishes.

    The Artists section is real markup with real names, and until this existed the
    dataset only knew the acts on the curated desi list: Trevor Noah played Dubai Opera
    and could not be picked out of the artist filter, along with about seven in ten of
    the others.

    The block is rendered twice per page, once for each breakpoint, so names repeat and
    are deduplicated in order. A name given in two scripts is split at the slash and the
    first is kept, since a filter wants one label per act rather than a transliteration
    pair.
    """
    names, seen = [], set()
    for node in tree.css(".artist-block__item-inner"):
        # A music act's tile also carries the track its preview plays, in an element
        # beside the name, so reading the whole tile glued the song onto the act:
        # "Atif AslamDil Diyan Gallan". The name has its own element; the tile's text
        # is only the fallback for a template that lacks one.
        tag = node.css_first(".artist-block__name")
        raw = tag.text() if tag is not None else node.text()
        name = clean_name(raw)
        if name and name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    return names


VENUE_SEP = " · "


def parse_venue(tree):
    """The venue line. A touring show lists every venue it plays, each in its own
    container, and reading the block's text runs them together into one name."""
    box = tree.css_first(".event-item__venue-name")
    if not box:
        return None
    names = []
    for node in box.css(".event-item__venue-name-text"):
        name = " ".join(node.text().split())
        if name and name not in names:
            names.append(name)
    return VENUE_SEP.join(names) if names else (" ".join(box.text().split()) or None)


def parse_detail(html):
    t = HTMLParser(html)
    out = {}

    node = t.css_first("[data-event-item]")
    if node:
        try:
            out["id"] = json.loads(node.attributes["data-event-item"]).get("idEvent")
        except (ValueError, KeyError):
            pass

    h1 = t.css_first("h1")
    out["title"] = " ".join(h1.text().split()) if h1 else None

    out["artists"] = parse_artists(t)

    # Works for both markup variants: venues with their own Platinumlist page and
    # venues that only render a geo-anchor.
    out["venue"] = parse_venue(t)

    # Only "Start:" is actually the start time. Plenty of pages publish "Doors:" alone,
    # or neither, and treating either of those as the start silently shifts an event
    # earlier by 30 to 120 minutes. Record which one we got so the caller can say so.
    labels = [" ".join(x.text().split()) for x in t.css(".buy-block__time-text")]
    values = [" ".join(x.text().split()) for x in t.css(".buy-block__time-value")]
    times = dict(zip(labels, values))
    if times.get("Start:"):
        out["time"], out["time_source"] = times["Start:"], "start"
    elif times.get("Doors:"):
        out["time"], out["time_source"] = times["Doors:"], "doors"
    else:
        out["time"], out["time_source"] = None, None

    price = t.css_first(".buy-block__price")
    if price:
        m = re.search(r"([\d.,]+)\s*AED", " ".join(price.text().split()))
        if m:
            value = float(m.group(1).replace(",", ""))
            out["price_from_aed"] = int(value) if value == int(value) else value

    # When a show sells out the whole on-sale block is replaced, taking the price and
    # the door/start times with it. That is real state, not a parse failure, and it has
    # to be distinguished from one: see the time carry-forward in build().
    # There are several .buy-block__section nodes; the date sits in the first one and
    # the sold-out marker in a later one, so every section has to be checked.
    sections = t.css(".buy-block__section")
    out["sold_out"] = bool(
        t.css_first(".buy-block__section--on-sale") is None
        and any("sold out" in " ".join(s.text().split()).lower() for s in sections))

    # The date as the ticket box prints it, "Sun 29 Nov". The listing card usually
    # carries the same thing, but not always: Double Trouble at Emirates Theatre had a
    # card with no date and a page with no analytics timestamp, so every run logged
    # "no date, skipping" and the show never reached the list. This is the third place
    # to look, and it is the one a person buying a ticket reads.
    box = t.css_first(".buy-block__date")
    out["page_date"] = " ".join(box.text().split()) if box else None

    stamp = webengage_iso(html)
    if stamp:
        out["iso_start"] = stamp[:10]
        if out.get("time") is None and len(stamp) >= 16:
            # Last resort. The stamp's meaning is inconsistent: it is the door time on
            # some pages and an unrelated scheduling anchor on others, so it is flagged.
            out["time"], out["time_source"] = stamp[11:16], "anchor"

    desc = t.css_first(".event-item__description-section")
    meta = t.css_first('meta[name="description"]')
    out["description"] = " ".join(filter(None, [
        " ".join(desc.text().split()) if desc else "",
        (meta.attributes.get("content") or "") if meta else "",
    ]))
    return out


# ---------------------------------------------------------------- interpretation

def pick_year(mon, day, weekday, today=None, log=print, label=""):
    """Which year a bare day-and-month means.

    This used to be "the current one", and that is wrong for every listing in the new
    year: seen in September, "31 Jan" is next January, not the one eight months gone.
    It put five 2027 shows in the dataset as 2026, where they were scored on the wrong
    dates and, once past events were tagged, sat in the list marked PAST.

    The weekday the card prints in front of the date settles it, and it is a fact
    rather than a guess: 31 Jan is a Sunday in 2027 and a Saturday in 2026, so a card
    reading "Sun 31 Jan" can only mean 2027. Where the weekday is missing or matches
    nothing, the rule falls back to the earliest year that is not already over, since
    Platinumlist sells tickets to shows that have not happened yet.
    """
    today = today or date.today()
    ahead = []
    # Three years of candidates, not more. A weekday matches one year in seven, so a
    # wider net starts preferring a real weekday match in 2031 over the obvious answer
    # next January, and nothing here sells tickets that far out.
    for year in range(today.year, today.year + 3):
        try:
            cand = date(year, mon, day)
        except ValueError:
            continue                      # 29 Feb in a common year
        if cand < today:
            continue
        ahead.append(cand)
        if weekday is not None and cand.weekday() == weekday:
            return cand
    if weekday is not None and ahead:
        # Worth saying: either the site changed how it writes dates, or it is wrong.
        log(f"  ! no year in the next three matches the weekday on {label!r}; "
            f"taking {ahead[0].isoformat()}")
    return ahead[0] if ahead else date(today.year, mon, day)


def parse_card_dates(label, year_hint, today=None, log=print):
    """'Fri 25 Sep - Sun 27 Sep' -> ('2026-09-25', '2026-09-27'). Single dates -> (d, None)."""
    if not label:
        return None, None
    parts = [p.strip() for p in label.split("-")]
    parsed = []
    for part in parts:
        m = re.search(r"(?:([A-Za-z]{3})[a-z]*\s+)?(\d{1,2})\s+([A-Za-z]{3})", part)
        if not m:
            continue
        day, mon = int(m.group(2)), MONTHS.get(m.group(3).title())
        weekday = WEEKDAYS.get((m.group(1) or "").title())
        if mon:
            parsed.append((mon, day, weekday))
    if not parsed:
        return None, None
    if year_hint:
        # The detail page carried a real timestamp, so there is nothing to infer.
        start = date(year_hint, parsed[0][0], parsed[0][1])
    else:
        start = pick_year(parsed[0][0], parsed[0][1], parsed[0][2], today, log, label)
    if len(parsed) < 2:
        return start.isoformat(), None
    # A range that runs backwards through the months has crossed into the next year.
    end_year = start.year + 1 if parsed[1][0] < parsed[0][0] else start.year
    return start.isoformat(), date(end_year, parsed[1][0], parsed[1][1]).isoformat()


def infer_language(text):
    """No language field exists on the page, so this reads the description prose."""
    low = (text or "").lower()
    for pattern, label in LANGUAGE_RULES:
        if re.search(pattern, low):
            return label
    return "Not stated"


def match_artist(title, artists):
    hay = (title or "").lower()
    for name in sorted(artists["indian_standup_artists"], key=len, reverse=True):
        if name.lower() in hay:
            return name
    return None


def looks_desi(text, artists):
    low = (text or "").lower()
    if any(k in low for k in artists.get("exclude_keywords", [])):
        return False
    return any(k in low for k in artists["desi_keywords"])


# A lowercase letter (or a full stop or bracket) running straight into a capital is
# what a song title glued onto a name looks like: "Prateek KuhadKasoor". It also
# matches a real name such as "Manal AlDowayan", which is why a match only prompts a
# re-read of the page rather than a guess at where to cut.
GLUED = re.compile(r"[a-z.)][A-Z]")
# Venues glued together look like "Abu DhabiMarriott". Stricter than GLUED so that a
# venue with an acronym in it, "(ToDA)", is not re-read on every run.
GLUED_VENUE = re.compile(r"[a-z)][A-Z][a-z]")
HEAL_PER_RUN = 25

# Descriptions typed into the artist column of the original spreadsheet, carried
# forward ever since because a page with no artist block keeps the old value. They
# are not acts, and in the artist filter they read as if they were.
PLACEHOLDER = re.compile(
    r"^\s*(rotating\b|no performer|various artists|to be announced|tba\b)", re.I)


def clean_name(raw):
    """Whitespace collapsed, and one script of a name given in two.

    The site writes "Alexander Merkul / Александр Меркуль", and sometimes drops the
    space after the slash, so a split on " / " alone left the Cyrillic attached.
    """
    name = " ".join((raw or "").split())
    return re.split(r"\s+/\s*|\s*/\s+", name)[0].strip()


def artist_key(name):
    """One key for the spellings of one act: "A. R. Rahman" and "A R Rahman"."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def canonical_artists(events):
    """Make every row spell each act the same way, and drop the placeholders.

    The live listing and the artist page disagree on punctuation, so the same act was
    offered twice in the filter. A spelling seen on a listed row wins, since that is
    the page as it stands today; otherwise the most common one.
    """
    votes = {}
    for e in events:
        weight = 10 if e.get("listed", True) else 1
        for name in (e.get("artist") or "").split("; "):
            name = clean_name(name)
            if name and not PLACEHOLDER.match(name):
                votes.setdefault(artist_key(name), {}).setdefault(name, 0)
                votes[artist_key(name)][name] += weight
    best = {k: max(c.items(), key=lambda kv: (kv[1], kv[0]))[0] for k, c in votes.items()}
    for e in events:
        out = []
        for name in (e.get("artist") or "").split("; "):
            name = clean_name(name)
            if not name or PLACEHOLDER.match(name):
                continue
            pick = best.get(artist_key(name), name)
            if pick not in out:
                out.append(pick)
        e["artist"] = "; ".join(out)
    return events


# "/event-tickets/108618/some-long-slug" -> 108618. Platinumlist is migrating these
# to "/event-tickets/short-slug", which has no id in it, and the old URL redirects to
# the new one. That migration is why the same show could appear twice: the table is
# keyed by URL, so a moved listing arrived as a new event and the old URL was kept as
# "no longer listed". The id is the thing that does not move.
def url_event_id(url):
    parts = url.rstrip("/").split("/")
    if len(parts) >= 2 and parts[-2].isdigit():
        return int(parts[-2])
    return None


# A series says so in its own words. There is nothing in the markup that marks one:
# the page of a weekly comedy night and the page of a one-night arena show are built
# from the same template and differ only in what the copy says.
RECURS = re.compile(
    r"\b(every (?:mon|tues|wednes|thurs|fri|satur|sun)day|every week|weekly|"
    r"each (?:mon|tues|wednes|thurs|fri|satur|sun)day|every other |fortnight|"
    r"recurring|every month|monthly|nightly|every night)\b", re.I)


RECUR_NOTE = "Recurring series; Platinumlist lists only the next occurrence"


def drop_note(notes, marker):
    """Take one marker back out of a carried-over note."""
    parts = [n.strip() for n in (notes or "").split(";")]
    marker_parts = [n.strip() for n in marker.split(";")]
    out, i = [], 0
    while i < len(parts):
        if parts[i:i + len(marker_parts)] == marker_parts:
            i += len(marker_parts)
            continue
        out.append(parts[i])
        i += 1
    return "; ".join(n for n in out if n)


def is_recurring(text):
    """Does this listing say it repeats?

    It used to be inferred from the URL: a slug with no numeric id meant a series.
    That held only while Platinumlist gave plain slugs to series alone, and it stopped
    holding when it began moving every listing onto slugs. The rule then put
    "Recurring series" on a one-night sitar concert at Coca-Cola Arena and on the IIFA
    Awards, which is worse than saying nothing, because the note exists to warn that
    the single date shown is not the whole story.

    Positive evidence only. This misses a series whose copy never mentions it, and
    that is the right way round to be wrong: an absent caveat is a smaller lie than a
    confident one.
    """
    return bool(RECURS.search(text or ""))


# ---------------------------------------------------------------- build

def build(session, cards, artists, cache, args, log=print):
    previous = {}
    events_path = ROOT / "data" / "events.json"
    if events_path.exists():
        for e in json.loads(events_path.read_text()):
            previous[e["url"].rstrip("/")] = e

    events, review, fetched, reused = [], [], 0, 0
    # url -> the id Platinumlist gives the event on its own page. Collected as we go
    # because a URL can change and this cannot.
    page_ids = {}
    for url in sorted(cards):
        card = cards[url]
        entry = cache.get(url)
        stale = (entry is None
                 or entry.get("parser") != PARSER_VERSION
                 or entry.get("card_price") != card["card_price"]
                 or entry.get("card_date") != card["card_date"]
                 or entry.get("fetched", "") < (date.today() - timedelta(days=args.cache_days)).isoformat())
        if stale:
            detail = parse_detail(fetch(session, url, args.delay).text)
            detail["parser"] = PARSER_VERSION
            detail["fetched"] = date.today().isoformat()
            detail["card_price"] = card["card_price"]
            detail["card_date"] = card["card_date"]
            cache[url] = detail
            fetched += 1
        else:
            detail = entry
            reused += 1

        title = detail.get("title") or card["title"]
        iso = detail.get("iso_start")
        year_hint = int(iso[:4]) if iso else None
        start, end = parse_card_dates(card["card_date"] or detail.get("page_date"),
                                      year_hint)
        start = iso or start
        if not start:
            log(f"  ! no date, skipping: {title[:60]}")
            continue

        old = previous.get(url, {})
        # The page's own Artists block first. The curated list is an allowlist of desi
        # stand-up acts, written to decide what competes with what, and using it to name
        # the performer left every act outside it nameless. It still answers for a page
        # that publishes no block at all.
        billed = detail.get("artists") or []
        # Joined rather than reduced to the headliner: a co-billed show is two acts,
        # and keeping one of them is the same bug this is fixing. The page splits on
        # the same separator, and the column stays one text field, so nothing in the
        # database has to change. Nowhere renders this string; it is a filter value.
        artist = ("; ".join(billed) if billed
                  else match_artist(title, artists) or old.get("artist") or "")
        category = ("Comedy + Desi" if len(card["categories"]) > 1
                    else next(iter(card["categories"])))

        # A sold-out page stops publishing the time, but the show still happens then, so
        # the last known time is carried forward and labelled. This is deliberately
        # limited to the sold-out case: if the selectors ever break site-wide, times go
        # null and the breakage stays visible instead of being papered over with
        # yesterday's data.
        event_time = detail.get("time")
        if not event_time and detail.get("sold_out") and old.get("time"):
            event_time = old["time"]

        # Notes are carried forward and markers are only ever added, so a marker
        # written under a rule we no longer stand behind would never leave. This one
        # is decided afresh from the page every run, so the stored copy is dropped
        # first: otherwise "Recurring series" stays on the IIFA Awards for ever
        # because a previous run read it off a URL shape.
        notes = drop_note(old.get("notes", ""), RECUR_NOTE)
        markers = []
        if detail.get("sold_out"):
            markers.append("Sold out on Platinumlist" + (
                "; time carried over from when it was on sale"
                if not detail.get("time") and event_time else ""))
        if is_recurring(f"{title} {detail.get('description', '')}"):
            markers.append(RECUR_NOTE)
        source = detail.get("time_source")
        if source == "doors":
            markers.append(f"Listing publishes the door time only ({detail['time']}); "
                           "the show starts later")
        elif source == "anchor":
            markers.append(f"Start time not published; {detail['time']} is the page's "
                           "scheduling anchor and may be wrong")
        for marker in markers:
            if marker not in notes:
                notes = f"{notes}; {marker}" if notes else marker

        events.append({
            "listed": True,
            # The day this listing first appeared. Carried across from the previous
            # run when there is one, because it can only be recorded as it happens:
            # nothing about a listing says when we first saw it.
            "first_seen": old.get("first_seen") or date.today().isoformat(),
            "last_seen": date.today().isoformat(),
            "city": card["city"],
            "category": category,
            "event": title,
            "artist": artist,
            "start": start,
            "end": end,
            "time": event_time,
            "venue": detail.get("venue") or "",
            "price_from_aed": detail.get("price_from_aed"),
            "language": infer_language(f"{title} {detail.get('description', '')}"),
            "notes": notes,
            "url": url,
        })
        if detail.get("id"):
            page_ids[url] = int(detail["id"])

        if not match_artist(title, artists) and looks_desi(
                f"{title} {detail.get('description', '')}", artists):
            review.append({"event": title, "url": url, "city": card["city"],
                           "start": start, "why": "matches desi keywords but no known artist"})

    # Keep everything ever seen. A show that has come off Platinumlist is still a fact
    # about the market: it ran, or it was cancelled, and either way dropping it silently
    # would rewrite history every time a listing expired. Delisted events keep their
    # last known fields and the date they were last on sale.
    live = {e["url"].rstrip("/") for e in events}
    archived = healed = 0
    for url, old_event in previous.items():
        if url in live:
            continue
        kept = dict(old_event)
        kept["listed"] = False
        kept.setdefault("last_seen", kept.get("start"))
        kept.setdefault("first_seen", kept.get("last_seen") or kept.get("start"))
        # A delisted row is never fetched again, so a name that was misread while it
        # was on sale would stay misread for good. The page outlives the sale and
        # still carries its artist block, so a name that looks glued is read again.
        glued_artist = GLUED.search(kept.get("artist") or "")
        glued_venue = GLUED_VENUE.search(kept.get("venue") or "")
        if healed < HEAL_PER_RUN and (glued_artist or glued_venue):
            try:
                page = HTMLParser(fetch(session, url, args.delay).text)
            except Exception:
                page = None
            names = parse_artists(page) if page and glued_artist else []
            venue = parse_venue(page) if page and glued_venue else None
            if names:
                kept["artist"] = "; ".join(names)
            if venue:
                kept["venue"] = venue
            if names or venue:
                healed += 1
        events.append(kept)
        archived += 1
    if healed:
        log(f"  re-read {healed} delisted page(s) to clean artist and venue names")

    events, superseded = merge_moved(events, page_ids, log)
    canonical_artists(events)
    events.sort(key=lambda e: (e["start"], e["city"], e["event"]))
    return events, review, fetched, reused, archived, superseded


def merge_moved(events, page_ids, log=print):
    """One row per Platinumlist event id, not per URL.

    When a listing moves to a new URL the crawl finds the new one and stops finding
    the old one, which is retained as delisted: the same show twice, once wearing NEW
    and once wearing "no longer listed". Fourteen of them had built up.

    The id on the page is the same across the move, and the old URL carries that id in
    its path, so the two can be matched even though the retained row was never
    refetched. The survivor is whichever row is still listed, and it inherits the
    earliest first_seen and the latest last_seen, so the archive keeps the day the
    show really entered the market.
    """
    groups = {}
    for e in events:
        url = e["url"].rstrip("/")
        ident = page_ids.get(url) or url_event_id(url)
        if ident is None:
            continue
        groups.setdefault(ident, []).append(e)

    superseded, dropped = [], set()
    for ident, rows in groups.items():
        if len(rows) < 2:
            continue
        # Prefer the one still on sale; between two of a kind, the one seen most
        # recently. The loser is the stale URL, not a second show.
        rows.sort(key=lambda e: (e.get("listed", True), e.get("last_seen") or ""),
                  reverse=True)
        keep, rest = rows[0], rows[1:]
        firsts = [r.get("first_seen") for r in rows if r.get("first_seen")]
        lasts = [r.get("last_seen") for r in rows if r.get("last_seen")]
        if firsts:
            keep["first_seen"] = min(firsts)
        if lasts:
            keep["last_seen"] = max(lasts)
        for r in rest:
            dropped.add(r["url"].rstrip("/"))
            superseded.append({"url": r["url"], "event": r["event"],
                               "start": r.get("start"), "moved_to": keep["url"],
                               "platinumlist_id": ident})
    if superseded:
        log(f"  {len(superseded)} listing(s) moved to a new URL; "
            f"keeping one row each")
        for sup in superseded[:6]:
            log(f"    {sup['event'][:52]}")
    kept = [e for e in events if e["url"].rstrip("/") not in dropped]

    # The pairs the id cannot reach: both rows delisted, so neither is fetched any
    # more and the slug URL never yields a page id. What is left is the migration's
    # own fingerprint, and only it: the same show, same date, same venue, same time,
    # under two URLs of which exactly one carries a numeric id. A promoter listing two
    # sittings would differ on the time; a different show would differ on the title.
    # Nothing else in the data looks like this, and without it these sit in the
    # archive as permanent doubles, since a delisted row is never looked at again.
    seen = {}
    pairs = []
    for e in kept:
        if e.get("listed", True):
            continue
        sig = (e["event"], e.get("start"), e.get("end"), e.get("venue"), e.get("time"))
        if sig in seen:
            pairs.append((seen[sig], e))
        else:
            seen[sig] = e
    for a, b in pairs:
        ids = [url_event_id(a["url"]), url_event_id(b["url"])]
        if sum(i is not None for i in ids) != 1:
            continue                      # two slugs or two ids: not a move
        older, newer = (a, b) if ids[0] is not None else (b, a)
        firsts = [r.get("first_seen") for r in (a, b) if r.get("first_seen")]
        lasts = [r.get("last_seen") for r in (a, b) if r.get("last_seen")]
        if firsts:
            newer["first_seen"] = min(firsts)
        if lasts:
            newer["last_seen"] = max(lasts)
        dropped.add(older["url"].rstrip("/"))
        superseded.append({"url": older["url"], "event": older["event"],
                           "start": older.get("start"), "moved_to": newer["url"],
                           "platinumlist_id": url_event_id(older["url"])})
    if pairs:
        matched = sum(1 for a, b in pairs
                      if a["url"].rstrip("/") in dropped or b["url"].rstrip("/") in dropped)
        if matched:
            log(f"  {matched} delisted pair(s) matched on show, date, venue and time")
    kept = [e for e in kept if e["url"].rstrip("/") not in dropped]
    return kept, superseded


def check(events, cfg, log=print):
    """Fail loudly. A quietly empty calendar is worse than a stale one.

    Counts only what is currently listed. Once the dataset retains delisted events the
    totals climb forever, and a threshold measured against them would stop detecting the
    thing it exists to detect: a scrape that came back empty.
    """
    limits = cfg.get("scrape", {})
    floor = limits.get("min_events", 60)
    current = [e for e in events if e.get("listed", True)]
    problems = []
    if len(current) < floor:
        problems.append(f"only {len(current)} events on sale, floor is {floor}")
    for city in limits.get("required_cities", ["Dubai", "Abu Dhabi"]):
        n = sum(1 for e in current if e["city"] == city)
        if n == 0:
            problems.append(f"zero events on sale for {city}")
    undated = [e for e in events if not e["start"]]
    if undated:
        problems.append(f"{len(undated)} events with no start date")
    # A show still on sale cannot already have happened. When five 2027 listings were
    # being stored as 2026 this was the visible symptom, and nothing was looking at it.
    # Not fatal: a show that ran this morning is still listed for the rest of the day.
    today = date.today().isoformat()
    stale = [e for e in current if (e.get("end") or e["start"]) < today]
    if stale:
        log(f"  NOTE: {len(stale)} still on sale but dated in the past. A wrong year "
            f"looks exactly like this.")
        for e in stale[:5]:
            log(f"    {e['start']}  {e['event'][:60]}")
    for p in problems:
        log(f"  FAIL: {p}")
    return problems


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--delay", type=float, default=1.0, help="seconds between requests")
    ap.add_argument("--cache", default=str(ROOT / ".cache" / "details.json"))
    ap.add_argument("--cache-days", type=int, default=7,
                    help="refetch a detail page older than this many days")
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--out", default=str(ROOT / "data" / "events.json"))
    ap.add_argument("--review-out", default=str(ROOT / "data" / "review_queue.json"),
                    help="where to persist the review queue for src/changes.py to diff")
    ap.add_argument("--superseded-out",
                    default=str(ROOT / "data" / "superseded.json"),
                    help="URLs that moved, for src/publish.py to delete")
    ap.add_argument("--dry-run", action="store_true", help="do not write events.json")
    args = ap.parse_args()

    cfg = json.loads((ROOT / "data" / "config.json").read_text())
    artists = json.loads((ROOT / "data" / "artists.json").read_text())

    cache_path = Path(args.cache)
    cache = {}
    if cache_path.exists() and not args.no_cache:
        try:
            cache = json.loads(cache_path.read_text())
        except ValueError:
            print("cache unreadable, starting cold")

    session = make_session()
    print("crawling listings")
    cards, blocked = crawl_listings(session, args.delay)
    # The waiting room and the 503s come and go within minutes. Failing the run on
    # them meant a red run and a day-old page; waiting a little usually gets through.
    for pause in BLOCK_PAUSES:
        if not blocked:
            break
        print(f"  {len(blocked)} listing(s) blocked; trying them again in {pause // 60} min")
        time.sleep(pause)
        session = make_session()
        cards, blocked = crawl_listings(session, args.delay, listings=blocked, found=cards)
    print(f"  {len(cards)} unique events across {len(LISTINGS)} listings")

    print("fetching detail pages")
    events, review, fetched, reused, archived, superseded = build(
        session, cards, artists, cache, args)
    print(f"  {fetched} fetched, {reused} from cache, {archived} retained after delisting")

    print("checks")
    problems = check(events, cfg)
    if problems:
        print(f"\nrefusing to write {args.out}; previous data left in place")
        return 1

    current = [e for e in events if e.get("listed", True)]
    by_city = {}
    for e in current:
        by_city[e["city"]] = by_city.get(e["city"], 0) + 1
    print(f"  {len(current)} on sale {by_city}, {len(events) - len(current)} delisted, "
          f"{len(events)} total")

    if review:
        print(f"\nreview queue ({len(review)}): desi by keyword, no artist in artists.json")
        for r in review[:15]:
            print(f"  {r['start']}  {r['event'][:64]}")

    # The cache is written even on a dry run: it is not user-facing output, and
    # discarding it would make the next run refetch every detail page for nothing.
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(cache, indent=1, ensure_ascii=False))

    if args.dry_run:
        print(f"\ndry run, {args.out} left alone")
        return 0
    Path(args.out).write_text(json.dumps(events, indent=1, ensure_ascii=False) + "\n")
    # The rows these replaced are still in the database, because the events table has
    # never deleted anything. src/publish.py reads this and removes exactly these.
    Path(args.superseded_out).write_text(
        json.dumps(superseded, indent=1, ensure_ascii=False) + "\n")
    # Persisted because it is derived from the detail-page description text, which
    # events.json does not carry: src/changes.py cannot recompute it from the dataset
    # alone, and diffing this file against its committed version is what separates a
    # newly surfaced listing from the standing backlog.
    Path(args.review_out).write_text(json.dumps(review, indent=1, ensure_ascii=False) + "\n")
    fresh = [e for e in events if e.get("first_seen") == date.today().isoformat()]
    if fresh:
        print(f"\nfirst seen today: {len(fresh)}")
        for e in fresh[:10]:
            print(f"  {e['start']}  {e['event'][:60]}")
    print(f"\nwrote {args.out} and {args.review_out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
