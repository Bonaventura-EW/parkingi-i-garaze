#!/usr/bin/env python3
"""Scrapes garage/parking-spot offers for Lublin from OLX (which also
re-publishes Otodom listings) and rebuilds data.json used by index.html.

Otodom.pl is not scraped directly (yet). OLX's own "garaze-parkingi/lublin"
category already surfaces a large share of Otodom-sourced listings (otodom.pl
links appear alongside olx.pl ones), which gives partial Otodom coverage.
OLX's CloudFront WAF started hard-blocking plain `requests` traffic (HTTP 403)
again as of 2026-08; `fetch()` now goes through curl_cffi with a browser TLS
fingerprint (impersonate=) to get past it, trying a chain of profiles so one
fingerprint falling out of favour with the WAF doesn't zero out the scan.
Nominatim is left on plain `requests` since it isn't blocking and doesn't
warrant impersonation.

Usage:
    python3 scraper/scrape.py
Writes: data.json (repo root), scraper/geocode_cache.json (cache, committed
so re-runs don't re-hit Nominatim for addresses already resolved).
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import requests
from bs4 import BeautifulSoup

try:
    from curl_cffi import requests as curl_requests
    from curl_cffi.requests.exceptions import RequestException as CurlRequestException
except ImportError:
    # curl_cffi is optional as a safety net: if it isn't installed, fetch()
    # degrades to plain `requests` (which the WAF will likely still 403) rather
    # than letting an ImportError kill the whole scan. Aliasing the exception to
    # requests.RequestException keeps every `except CurlRequestException` caller
    # working unchanged on the fallback path.
    curl_requests = None
    CurlRequestException = requests.RequestException

from streets import find_street

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "geocode_cache.json")
DATA_PATH = os.path.join(ROOT, "data.json")
SKIPPED_PATH = os.path.join(ROOT, "skipped.json")
HISTORY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "history.jsonl")

INACTIVE_RETENTION_DAYS = 30

OLX_BASE = "https://www.olx.pl/nieruchomosci/garaze-parkingi/lublin/"
USER_AGENT_BROWSER = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
USER_AGENT_NOMINATIM = "parkingi-i-garaze-sonar/0.1 (github.com/Bonaventura-EW/parkingi-i-garaze)"
# TLS-impersonation profiles for curl_cffi, tried in order. OLX's WAF blocks by
# TLS fingerprint (JA3), so a single hardcoded profile is a single point of
# failure: when it stops getting past the WAF (e.g. newer builds add TLS
# extensions some proxies strip), the scan silently drops to 0 OLX offers, as it
# did for 26 runs before impersonation landed. chrome124 stays first — it is our
# verified-working profile, so the healthy path costs nothing (we only reach the
# rest after it fails). curl_cffi supplies headers matching each profile, so the
# declared User-Agent and the fingerprint tell the WAF the same story.
CURL_IMPERSONATE_PROFILES = ["chrome124", "chrome131", "chrome110", "safari17_0", "edge101"]

LUBLIN_BBOX = (22.40, 51.15, 22.70, 51.32)  # lon_min, lat_min, lon_max, lat_max
LUBLIN_CENTER = (51.2465, 22.5684)
# Lublin's main street, used as the last-resort anchor when an offer has no
# usable location info at all (not even a district name).
FALLBACK_STREET = "Krakowskie Przedmieście"

DISTRICTS = list(dict.fromkeys([
    "czechow", "czechów", "weglin", "węglin", "weglinek", "węglinek", "czuby",
    "kalinowszczyzna", "ponikwoda", "rury", "wrotkow", "wrotków", "slawinek",
    "sławinek", "srodmiescie", "śródmieście", "bronowice", "tatary", "botanik",
    "lsm", "dziesiata", "dziesiąta", "kosminek", "kośminek", "felin",
    "konstantynow", "konstantynów", "glusk", "głusk",
]))

# A real, verified-to-exist Lublin street standing in for each district, so an
# offer with only a district-level match still gets placed on an actual road
# instead of a fabricated point in the middle of nowhere. Streets are resolved
# to coordinates via Nominatim (same cache as everything else); districts not
# listed here fall back to geocoding the district/neighbourhood name itself.
DISTRICT_STREET = {
    "czechow": "Koncertowa", "czechów": "Koncertowa",
    "weglin": "Onyksowa", "węglin": "Onyksowa",
    "weglinek": "Onyksowa", "węglinek": "Onyksowa",
    "czuby": "Filaretów",
    "kalinowszczyzna": "Kalinowszczyzna",
    "ponikwoda": "Ponikwoda",
    "wrotkow": "Wrotkowska", "wrotków": "Wrotkowska",
    "slawinek": "Sławinkowska", "sławinek": "Sławinkowska",
    "srodmiescie": "Krakowskie Przedmieście", "śródmieście": "Krakowskie Przedmieście",
    "bronowice": "Bronowicka",
    "tatary": "Tatarska",
    "lsm": "Wojciechowska",
    "dziesiata": "Dziesiąta", "dziesiąta": "Dziesiąta",
    "konstantynow": "Konstantynów", "konstantynów": "Konstantynów",
    "abramowice": "Abramowicka",
    "glusk": "Głuska", "głusk": "Głuska",
}

RENT_KEYWORDS = ["wynajm", "wynajem", "do wynajęcia", "na wynajem", "wynajmę", "wynajme"]
SALE_KEYWORDS = ["sprzedam", "na sprzedaż", "sprzedaz", "sprzedaż"]
PRODUCT_KEYWORDS = [
    "transport", "montaż", "monta", "gatunek", "różne wymiary", "rozne wymiary",
    "profil zamknięty", "profil ocynkowany", "blaszak", "drewnopodobny", "blaszany",
]
PARKING_KEYWORDS = ["miejsce postojowe", "miejsce parkingowe", "postojow", "parking"]
HALA_KEYWORDS = ["hala garażowa", "hala garazowa", "wiata"]
EXCLUDE_KEYWORDS = ["mieszkanie", "pokoj", "pokoje", "kawalerk", "dzialka", "działka", "komórk", "komork", "piwnic"]

# Nearby towns that are distinct from Lublin itself; OLX's "Lublin" category search
# sometimes bleeds into these. An ad naming one of them (without also naming Lublin)
# is out of scope for a Lublin-only map and would otherwise get geocoded onto a
# same-named Lublin street by mistake.
NEARBY_TOWNS = [
    "świdnik", "swidnik", "nałęczów", "naleczow", "lubartów", "lubartow", "bychawa",
    "piaski", "niemce", "jastków", "jastkow", "konopnica", "wólka", "wolka",
    "bełżyce", "belzyce", "krzczonów", "krzczonow", "milejów", "milejow",
]


def other_city_mentioned(title):
    t = title.lower()
    if "lublin" in t:
        return None
    for town in NEARBY_TOWNS:
        if town in t:
            return town
    return None

MONTHS_PL = {
    "stycznia": 1, "lutego": 2, "marca": 3, "kwietnia": 4, "maja": 5, "czerwca": 6,
    "lipca": 7, "sierpnia": 8, "września": 9, "wrzesnia": 9, "października": 10,
    "pazdziernika": 10, "listopada": 11, "grudnia": 12,
}


def parse_loc_date(loc_raw, now=None):
    """Best-effort parse of OLX's 'location-date' string into an ISO date +
    label + refresh flag.

    OLX prefixes the date with "Odświeżono" when a listing was bumped, and
    with nothing at all when it's just showing the original listing date —
    there's no literal "Dodano" verb to match against, its absence IS the
    signal. Returns (date_iso, date_label, is_refresh).
    """
    if not loc_raw:
        return None, None, False
    now = now or datetime.now(timezone.utc)
    text = loc_raw.split(" - ", 1)[-1].strip()
    is_refresh = bool(re.match(r"odświeżono", text, re.I))
    m = re.search(r"Dzisiaj\s+o\s+(\d{1,2}):(\d{2})", text, re.I)
    if m:
        label = ("odświeżono " if is_refresh else "") + "dzisiaj o " + m.group(0).split(" o ")[-1]
        return now.strftime("%Y-%m-%d"), label, is_refresh
    m = re.search(r"(\d{1,2})\s+([a-zżźćńółęąś]+)\s+(\d{4})", text, re.I)
    if m:
        day, month_name, year = m.group(1), m.group(2).lower(), m.group(3)
        month = MONTHS_PL.get(month_name)
        if month:
            try:
                dt = datetime(int(year), month, int(day), tzinfo=timezone.utc)
                return dt.strftime("%Y-%m-%d"), text, is_refresh
            except ValueError:
                pass
    return None, text, is_refresh




def fetch(url, retries=3):
    last_err = None
    if curl_requests is None:
        # Fallback path: curl_cffi unavailable, best-effort plain requests.
        for attempt in range(retries):
            try:
                resp = requests.get(
                    url,
                    headers={"User-Agent": USER_AGENT_BROWSER},
                    timeout=20,
                )
                resp.raise_for_status()
                return resp.text
            except requests.RequestException as e:
                last_err = e
                time.sleep(2 * (attempt + 1))
        raise last_err
    # Try each impersonation profile in turn; exhaust the retries on one profile
    # before moving to the next, so a WAF change that kills a single fingerprint
    # doesn't take the whole scan down with it.
    for profile in CURL_IMPERSONATE_PROFILES:
        for attempt in range(retries):
            try:
                resp = curl_requests.get(
                    url,
                    timeout=20,
                    impersonate=profile,
                )
                resp.raise_for_status()
                return resp.text
            except CurlRequestException as e:
                last_err = e
                time.sleep(2 * (attempt + 1))
    raise last_err


def search_reason(link):
    """OLX attribution token on a listing tile's href — "promoted", "organic",
    or "" when absent.

    OLX appends ?search_reason=search|promoted (paid placement) or
    search|organic (a normal result) to each tile link; the pipe arrives
    URL-encoded as %7C. Reading placement from this param is sturdier than
    card CSS classes or data-testid, which churn between OLX front-end
    releases. Unknown/missing attribution → "".
    """
    if not link:
        return ""
    try:
        qs = parse_qs(urlparse(link).query)
    except ValueError:
        return ""
    return (qs.get("search_reason") or [""])[0].split("|")[-1].strip().lower()


def parse_page(html):
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.find_all(attrs={"data-cy": "l-card"})
    out = []
    for c in cards:
        title_el = c.find(attrs={"data-testid": "ad-card-title"})
        a = title_el.find("a") if title_el else None
        title = None
        if a:
            title = a.get("aria-label") or (a.find("h4").get_text(strip=True) if a.find("h4") else None)
        link = a["href"] if a else None
        if link and link.startswith("/"):
            link = "https://www.olx.pl" + link
        price_el = c.find(attrs={"data-testid": "ad-price"})
        price_raw = price_el.get_text(strip=True) if price_el else None
        loc_el = c.find(attrs={"data-testid": "location-date"})
        loc_raw = loc_el.get_text(strip=True) if loc_el else None
        if c.get("id") and title:
            reason = search_reason(link)
            out.append({
                "id": c["id"], "title": title, "link": link, "price_raw": price_raw,
                "loc_raw": loc_raw, "promoted": reason == "promoted", "attributed": bool(reason),
            })
    return out


def scrape_olx(max_pages=20):
    items = {}
    page = 1
    while page <= max_pages:
        url = OLX_BASE if page == 1 else f"{OLX_BASE}?page={page}"
        try:
            html = fetch(url)
        except CurlRequestException as e:
            print(f"HTTP error on page {page}: {e}", file=sys.stderr)
            break
        page_items = parse_page(html)
        if not page_items:
            break
        new_count = 0
        for it in page_items:
            if it["id"] not in items:
                items[it["id"]] = it
                new_count += 1
            else:
                # The same listing can appear twice (a promoted block above the
                # listing + its organic slot). Deduplication must RAISE the
                # promoted flag, not keep whichever occurrence came first.
                items[it["id"]]["promoted"] = items[it["id"]]["promoted"] or it["promoted"]
                items[it["id"]]["attributed"] = items[it["id"]]["attributed"] or it["attributed"]
        if new_count == 0:
            break
        page += 1
        time.sleep(1.5)
    return list(items.values())


def clean_price(raw):
    if not raw:
        return None, False
    negotiable = "negocjacji" in raw.lower()
    digits = re.sub(r"[^\d]", "", raw.split("zł")[0])
    if not digits:
        return None, negotiable
    return int(digits), negotiable


AREA_RE = re.compile(r"(\d{1,3}(?:[.,]\d{1,2})?)\s*(?:m2|m²|m\s*kw|mkw)\b", re.IGNORECASE)


def find_area(title):
    m = AREA_RE.search(title)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", "."))
    except ValueError:
        return None


def classify(title, price, has_street):
    t = title.lower()
    is_product = any(k in t for k in PRODUCT_KEYWORDS) and "ul." not in t and not has_street
    if any(k in t for k in RENT_KEYWORDS):
        transaction = "wynajem"
    elif any(k in t for k in SALE_KEYWORDS):
        transaction = "sprzedaz"
    else:
        transaction = "wynajem" if (price or 0) < 5000 else "sprzedaz"
    if any(k in t for k in PARKING_KEYWORDS):
        typ = "miejsce_parkingowe"
    elif any(k in t for k in HALA_KEYWORDS):
        typ = "hala_wiata"
    else:
        typ = "garaz"
    return transaction, typ, is_product


def fetch_description(link):
    """Fetches an ad's detail page and returns its description text, or "".

    Only olx.pl pages are fetched — Otodom detail pages have different markup
    and are not parsed here (yet).
    """
    if not link or "olx.pl" not in link:
        return ""
    try:
        html = fetch(link)
    except CurlRequestException as e:
        print(f"description fetch failed for {link}: {e}", file=sys.stderr)
        return ""
    time.sleep(1.0)
    soup = BeautifulSoup(html, "html.parser")
    el = soup.find(attrs={"data-cy": "ad_description"})
    if not el:
        return ""
    text = el.get_text(" ", strip=True)
    return re.sub(r"^Opis\s+", "", text)


def find_address(title):
    street, number = find_street(title)
    if street:
        return street, number, "street"
    tl = title.lower()
    for key in DISTRICTS:
        if key in tl:
            return key, "", "district"
    return None, None, None


def street_from_description(link):
    """Fallback when the title carries no street: a marker-prefixed ("ul.",
    "al.") street from the ad's description. Districts are deliberately not
    matched in descriptions — keys like "rury" are ordinary Polish words that
    long prose would hit constantly. A description naming a nearby town (and
    not Lublin) is ignored outright, same rule the title-level scope filter
    applies, so a same-named Lublin street doesn't capture the pin.
    """
    description = fetch_description(link)
    if not description or other_city_mentioned(description):
        return None, None
    return find_street(description, require_marker=True)


_NEXT_DATA_RE = re.compile(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


def otodom_location(link):
    """(street, number, geo_or_None) declared by an Otodom listing.

    Otodom ad pages embed the listing's own location as JSON (__NEXT_DATA__):
    the street name, sometimes a house number, and the seller's map pin
    coordinates — all more authoritative than parsing prose. The description
    is used to fill a missing house number and as a fallback street source,
    under the same rules as OLX descriptions.
    """
    try:
        html = fetch(link)
    except CurlRequestException as e:
        print(f"otodom fetch failed for {link}: {e}", file=sys.stderr)
        return None, "", None
    time.sleep(1.0)
    m = _NEXT_DATA_RE.search(html)
    if not m:
        return None, "", None
    try:
        ad = json.loads(m.group(1))["props"]["pageProps"]["ad"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return None, "", None
    loc = ad.get("location") or {}

    geo = None
    coords = loc.get("coordinates") or {}
    lat, lon = coords.get("latitude"), coords.get("longitude")
    if lat and lon and in_bbox(lat, lon):
        geo = {"lat": lat, "lon": lon}

    description = BeautifulSoup(ad.get("description") or "", "html.parser").get_text(" ", strip=True)
    desc_usable = description and not other_city_mentioned(description)

    declared = (loc.get("address") or {}).get("street") or {}
    street, number = declared.get("name"), declared.get("number") or ""
    if street:
        # Map onto our canonical street set ("Sowińskiego" -> "Józefa
        # Sowińskiego"); an unrecognized name still goes through as-is.
        canonical, _ = find_street(f"ul. {street}")
        street = canonical or street.strip()
        if not number and desc_usable:
            d_street, d_number = find_street(description, require_marker=True)
            if d_street == street and d_number:
                number = d_number
    elif desc_usable:
        street, number = find_street(description, require_marker=True)
    return street, number or "", geo


def classify_items(raw_items):
    items = []
    skipped = []
    for r in raw_items:
        try:
            title = r["title"] or ""
            if any(k in title.lower() for k in EXCLUDE_KEYWORDS):
                skipped.append({"id": r["id"], "title": title, "link": r["link"], "reason": "inny_temat"})
                continue
            other_city = other_city_mentioned(title)
            if other_city:
                skipped.append({"id": r["id"], "title": title, "link": r["link"], "reason": "inna_miejscowosc", "detail": other_city})
                continue
            price, negotiable = clean_price(r["price_raw"])
            street, number, kind = find_address(title)
            transaction, typ, is_product = classify(title, price, has_street=bool(street))
            geo_direct = None
            if not is_product and "otodom.pl" in (r["link"] or ""):
                o_street, o_number, o_geo = otodom_location(r["link"])
                if kind != "street" and o_street:
                    street, number, kind = o_street, o_number, "street"
                elif kind == "street" and o_street == street and o_number and not number:
                    number = o_number
                if kind == "street":
                    geo_direct = o_geo
            elif not is_product and kind != "street":
                d_street, d_number = street_from_description(r["link"])
                if d_street:
                    street, number, kind = d_street, d_number, "street"
            area = find_area(title)
            price_per_m2 = round(price / area) if (price and area and transaction == "sprzedaz") else None
            items.append({
                "id": r["id"], "title": title, "link": r["link"], "price": price,
                "negotiable": negotiable, "transaction": transaction, "type": typ,
                "is_product": is_product, "street": street, "number": number,
                "addr_kind": kind, "geo_direct": geo_direct,
                "loc_raw": r["loc_raw"], "area_m2": area, "price_per_m2": price_per_m2,
                "source": "otodom" if "otodom.pl" in (r["link"] or "") else "olx",
                "promoted": bool(r.get("promoted")),
            })
        except Exception as e:
            # A single malformed offer (unexpected title/link shape, a flaky
            # per-offer fetch in otodom_location/street_from_description, …)
            # must not abort classify_items() and cost the whole scan its
            # data.json write — same risk class as issue #9/#10, one level
            # down (per-offer instead of per-source/per-scan).
            print(f"classify error for {r.get('link')!r}: {e}", file=sys.stderr)
            skipped.append({"id": r.get("id"), "title": r.get("title") or "", "link": r.get("link"), "reason": "blad_klasyfikacji", "detail": "Nieoczekiwany błąd przetwarzania"})
    return items, skipped


def load_cache():
    try:
        with open(CACHE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def in_bbox(lat, lon):
    return LUBLIN_BBOX[0] <= lon <= LUBLIN_BBOX[2] and LUBLIN_BBOX[1] <= lat <= LUBLIN_BBOX[3]


def nominatim(query, cache):
    if query in cache:
        return cache[query]
    result = None
    try:
        resp = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": query, "format": "json", "limit": 1, "countrycodes": "pl"},
            headers={"User-Agent": USER_AGENT_NOMINATIM},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        if data:
            lat, lon = float(data[0]["lat"]), float(data[0]["lon"])
            if in_bbox(lat, lon):
                result = {"lat": lat, "lon": lon}
    except Exception as e:
        print(f"geocode error for {query!r}: {e}", file=sys.stderr)
    cache[query] = result
    time.sleep(1.1)
    return result


def geocode_items(items, cache):
    for it in items:
        if it["addr_kind"] == "street" and it["street"]:
            if it.get("geo_direct"):
                # Seller's own map pin (Otodom) — no need to ask Nominatim.
                it["geo"] = it["geo_direct"]
                it["precision"] = "exact" if it["number"] else "street"
                it["resolved_address"] = f"{it['street']} {it['number']}".strip()
                continue
            q1 = f"{it['street']} {it['number']}, Lublin, Polska".strip()
            q2 = f"{it['street']}, Lublin, Polska"
            r = nominatim(q1, cache) if it["number"] else None
            precision = "exact"
            if not r:
                r = nominatim(q2, cache)
                precision = "street"
            if r:
                it["geo"] = r
                it["precision"] = precision
                it["resolved_address"] = f"{it['street']} {it['number']}".strip()
                continue
        it["geo"] = None
        it["precision"] = None
    return items


def resolve_area_point(key, cache):
    """Coordinates to use for a district-level (or unknown-location) match: a
    real point on an actual street/place in that area, resolved via Nominatim,
    rather than a fabricated offset. Every offer sharing the same area lands
    on the exact same point (shown as one pin with a count), which is more
    honest than scattering fake positions around when we don't know the
    real address.
    """
    street = DISTRICT_STREET.get(key.strip().lower())
    if street:
        r = nominatim(f"{street}, Lublin, Polska", cache)
        if r:
            return r["lat"], r["lon"]
    r = nominatim(f"{key}, Lublin, Polska", cache)
    if r:
        return r["lat"], r["lon"]
    r = nominatim(f"{FALLBACK_STREET}, Lublin, Polska", cache)
    return (r["lat"], r["lon"]) if r else LUBLIN_CENTER


def price_stats(subset):
    prices = [o["price"] for o in subset if o["price"]]
    if not prices:
        return {"count": len(subset), "avg": None, "min": None, "max": None}
    return {"count": len(subset), "avg": round(sum(prices) / len(prices)), "min": min(prices), "max": max(prices)}


def load_previous_offers():
    """Returns (offers, db_corrupted). offers is {offer_id: offer_dict} from the
    data.json written by the last run, or {} if there's nothing to load yet.
    db_corrupted is True only when data.json exists but isn't valid JSON — unlike
    a missing file (first run, expected), that silently wipes first_seen/
    price_history/trend for the whole database if treated the same way, so
    callers must flag it instead of swallowing it like a normal first run.
    """
    try:
        with open(DATA_PATH, encoding="utf-8") as f:
            prev = json.load(f)
    except FileNotFoundError:
        return {}, False
    except json.JSONDecodeError:
        return {}, True
    offers = {}
    for m in prev.get("markers", []):
        for o in m["offers"]:
            offers[o["id"]] = o
    return offers, False


def merge_with_history(on_map, previous_offers, now):
    """Enriches freshly-scraped offers with first_seen/price_history/trend by
    comparing against the previous run's data.json, and keeps offers that
    disappeared from the current scrape around (marked inactive) for a
    while, so the map can show a "recently delisted" layer instead of
    listings just vanishing between runs.

    Returns (merged_offers, new_count, newly_inactive_count, reactivated_count,
    price_change_count, price_drop_count, price_increase_count).
    """
    # A scan that returns nothing while the previous run had offers is almost
    # always our own pipeline failing, not the whole market disappearing:
    # scrape_olx() swallows a first-page CurlRequestException with a bare
    # `break` and returns [], so a WAF block, a changed TLS fingerprint or a
    # network timeout all surface here as an empty on_map. Left unguarded, the
    # deactivation loop below would flip EVERY retained offer to inactive in a
    # single run, fabricating a market-wide "delisting" out of our own outage.
    # Freeze the last known-good state instead: carry previous offers forward
    # untouched, mark nothing newly inactive, and warn loudly (monitoring.html
    # still sees scraped_* == 0 and raises its dead-source alarm independently).
    if not on_map and previous_offers:
        print(
            f"WARNING: scan produced 0 mappable offers but previous run had "
            f"{len(previous_offers)} — treating as a blind scan (source outage), "
            f"skipping deactivation and keeping previous offers unchanged",
            file=sys.stderr,
        )
        return [dict(o) for o in previous_offers.values()], 0, 0, 0, 0, 0, 0

    today = now.strftime("%Y-%m-%d")
    seen_ids = set()
    new_count = 0
    # An offer we kept around as inactive (delisted, still within the retention
    # window) that shows up again in this scrape. Counted from the SAME pass as
    # new_count / newly_inactive_count so the three flows balance against one
    # source of truth — a reactivation is neither "new" nor "newly inactive".
    reactivated_count = 0
    price_change_count = 0
    price_drop_count = 0
    price_increase_count = 0
    for o in on_map:
        seen_ids.add(o["id"])
        prev = previous_offers.get(o["id"])
        if prev:
            o["reactivated"] = not prev.get("active", True)
            if o["reactivated"]:
                reactivated_count += 1
            price_history = list(prev.get("price_history") or ([prev["price"]] if prev.get("price") is not None else []))
            last_price = price_history[-1] if price_history else None
            if o["price"] is not None and o["price"] != last_price:
                price_history.append(o["price"])
                price_change_count += 1
                if last_price is not None:
                    if o["price"] > last_price:
                        price_increase_count += 1
                    else:
                        price_drop_count += 1
                o["price_trend"] = "up" if (last_price is not None and o["price"] > last_price) else (
                    "down" if last_price is not None else None)
                o["previous_price"] = last_price
                o["price_changed_at"] = today
            else:
                o["price_trend"] = prev.get("price_trend")
                o["previous_price"] = prev.get("previous_price")
                o["price_changed_at"] = prev.get("price_changed_at")
            o["price_history"] = price_history
            o["first_seen"] = prev.get("first_seen") or today
            o["is_new"] = False
            prev_refreshed_at = prev.get("last_refreshed_at")
        else:
            o["price_history"] = [o["price"]] if o["price"] is not None else []
            o["price_trend"] = None
            o["previous_price"] = None
            o["price_changed_at"] = None
            o["first_seen"] = today
            o["is_new"] = True
            o["reactivated"] = False
            new_count += 1
            prev_refreshed_at = None
        # OLX only shows "Odświeżono" when it applies to THIS scrape; carry the
        # most recent known refresh date forward otherwise, same as price_trend —
        # a scan where the bump has scrolled off OLX's display shouldn't erase
        # that it happened.
        o["last_refreshed_at"] = o["date_iso"] if (o.get("is_refresh") and o.get("date_iso")) else prev_refreshed_at
        del o["is_refresh"]
        o["active"] = True
        o["last_seen"] = today

    cutoff = now - timedelta(days=INACTIVE_RETENTION_DAYS)
    # An offer whose last confirmed sighting is more than a day old didn't just
    # leave "now" — we simply failed to notice earlier, almost always because
    # the source was unreachable for a stretch (see coverage_gap in assemble()).
    # Crediting the whole backlog to the scan that finally notices it fakes a
    # market-wide delisting spike on the day the source recovers. Which day it
    # actually left isn't recoverable from here, so it's left out of the count
    # instead of misattributed to today.
    recent_cutoff = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    newly_inactive_count = 0
    for oid, prev in previous_offers.items():
        if oid in seen_ids:
            continue
        try:
            last_seen_dt = datetime.strptime(prev.get("last_seen", ""), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            last_seen_dt = now
        if last_seen_dt < cutoff:
            continue  # dropped for good after ~30 days of being gone
        if prev.get("active", True) and prev.get("last_seen", "") >= recent_cutoff:
            newly_inactive_count += 1
        inactive = dict(prev)
        inactive["active"] = False
        inactive["is_new"] = False
        inactive["reactivated"] = False
        on_map.append(inactive)

    # A single closing pass over EVERY offer (freshly scraped and retained-inactive
    # alike): "recently" is relative to this run's `today`, so it can't be decided
    # once inside the loop above and then carried on retained dicts from an older
    # run without going stale.
    for o in on_map:
        o["refreshed_recently"] = o.get("last_refreshed_at") == today

    return on_map, new_count, newly_inactive_count, reactivated_count, price_change_count, price_drop_count, price_increase_count


def assemble(items, previous_offers, now, cache, db_corrupted=False):
    on_map, off_map = [], []
    for it in items:
        if it["is_product"]:
            off_map.append(it)
            continue
        if it.get("geo"):
            lat, lon = it["geo"]["lat"], it["geo"]["lon"]
            precision = it["precision"]
            address = it.get("resolved_address") or it["street"]
        elif it["addr_kind"] == "district" and it["street"]:
            lat, lon = resolve_area_point(it["street"], cache)
            precision = "district"
            address = it["street"].strip().title()
        else:
            r = nominatim(f"{FALLBACK_STREET}, Lublin, Polska", cache)
            lat, lon = (r["lat"], r["lon"]) if r else LUBLIN_CENTER
            precision = "unknown"
            address = "Lublin (lokalizacja nieznana)"

        date_iso, date_label, is_refresh = parse_loc_date(it["loc_raw"])
        on_map.append({
            "id": it["id"], "url": it["link"], "source": it["source"], "title": it["title"],
            "price": it["price"], "negotiable": it["negotiable"], "transaction": it["transaction"],
            "type": it["type"], "lat": round(lat, 6), "lon": round(lon, 6),
            "precision": precision, "address": address, "loc_raw": it["loc_raw"],
            "date_iso": date_iso, "date_label": date_label, "is_refresh": is_refresh,
            "area_m2": it["area_m2"], "price_per_m2": it["price_per_m2"],
            "promoted": it["promoted"],
        })

    # Counted before the merge, so these are offers actually seen in THIS scrape
    # (after the merge on_map also holds retained-but-gone offers from earlier runs).
    scraped_by_source = {"olx": 0, "otodom": 0}
    for o in on_map:
        scraped_by_source[o["source"]] = scraped_by_source.get(o["source"], 0) + 1

    # A scan that comes back with nothing while we already had offers on record
    # is almost always our own pipeline failing (WAF block, TLS fingerprint
    # change, network timeout), not the whole market disappearing overnight.
    # Flag it so history readers can tell "we didn't measure" from "nothing
    # moved" — new_count/newly_inactive_count/reactivated_count are not a real
    # market reading for a run like this.
    coverage_gap = not on_map and bool(previous_offers)

    on_map, new_count, newly_inactive_count, reactivated_count, price_change_count, price_drop_count, price_increase_count = merge_with_history(
        on_map, previous_offers, now)
    active = [o for o in on_map if o["active"]]

    markers = {}
    for o in on_map:
        key = (round(o["lat"], 4), round(o["lon"], 4))
        if key not in markers:
            markers[key] = {"coords": {"lat": key[0], "lon": key[1]}, "address": o["address"], "offers": []}
        markers[key]["offers"].append(o)

    address_matched = sum(1 for o in active if o["precision"] in ("exact", "street"))
    data = {
        "generated_at": now.strftime("%d.%m.%Y %H:%M"),
        "sources": ["olx.pl", "otodom.pl (via OLX)"],
        "city": "Lublin",
        "stats": {
            "total_offers": len(active),
            "garaz_sprzedaz": price_stats([o for o in active if o["type"] == "garaz" and o["transaction"] == "sprzedaz"]),
            "garaz_wynajem": price_stats([o for o in active if o["type"] == "garaz" and o["transaction"] == "wynajem"]),
            "parking_wynajem": price_stats([o for o in active if o["type"] == "miejsce_parkingowe" and o["transaction"] == "wynajem"]),
            "parking_sprzedaz": price_stats([o for o in active if o["type"] == "miejsce_parkingowe" and o["transaction"] == "sprzedaz"]),
        },
        "markers": list(markers.values()),
        "off_map_products": [
            {"id": i["id"], "url": i["link"], "title": i["title"], "price": i["price"]} for i in off_map
        ],
    }

    scan_meta = {
        "ts": now.isoformat(),
        "date": now.strftime("%Y-%m-%d %H:%M"),
        "active_total": len(active),
        # Paid-promoted active offers (analityka.html plots the daily share).
        # Older history.jsonl lines predate this field — readers treat a
        # missing value as a gap, never zero.
        "promoted_count": sum(1 for o in active if o.get("promoted")),
        "new_count": new_count,
        "newly_inactive_count": newly_inactive_count,
        # Delisted offers (retained as inactive) that reappeared this scan.
        # analityka.html plots inflow/outflow/reactivation as market movement.
        # Older history.jsonl lines predate this field — readers treat a
        # missing value as a gap, never zero.
        "reactivated_count": reactivated_count,
        # True when this scan had nothing to compare against a non-empty
        # previous state (see coverage_gap above). Raw flow values stay as
        # computed; analityka.html masks them into gaps for the flow charts —
        # that's a presentation concern, not something baked into the log.
        "coverage_gap": coverage_gap,
        # True when data.json from the previous run existed but failed to parse,
        # so previous_offers came back empty and every offer in this scan looks
        # "new" — first_seen/price_history/trend reset for the whole database.
        # monitoring.html surfaces this as a critical alert. Older history.jsonl
        # lines predate this field — readers treat a missing value as False.
        "db_corrupted": db_corrupted,
        # Direction of price changes this scan (analityka.html: czy rynek się
        # obniża czy podnosi). Events, not offers — an offer cut twice in one
        # scan is two events. Older history.jsonl lines predate these fields —
        # a missing value is a gap, never zero. `updated_count` below stays the
        # sum of both, unchanged, since monitoring.html only cares that
        # something moved, not which direction.
        "price_drop_count": price_drop_count,
        "price_increase_count": price_increase_count,
        "address_match_pct": round(100 * address_matched / len(active), 1) if active else None,
        "avg_garaz_wynajem": data["stats"]["garaz_wynajem"]["avg"],
        "avg_garaz_sprzedaz": data["stats"]["garaz_sprzedaz"]["avg"],
        "avg_parking_wynajem": data["stats"]["parking_wynajem"]["avg"],
        "avg_parking_sprzedaz": data["stats"]["parking_sprzedaz"]["avg"],
        # Monitoring (monitoring.html): health of the scan itself, not of the market.
        "scraped_olx": scraped_by_source.get("olx", 0),
        "scraped_otodom": scraped_by_source.get("otodom", 0),
        "active_olx": sum(1 for o in active if o["source"] == "olx"),
        "active_otodom": sum(1 for o in active if o["source"] == "otodom"),
        "updated_count": price_change_count,
        "total_in_db": len(on_map),
    }
    return data, scan_meta


def append_history(scan_meta):
    with open(HISTORY_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(scan_meta, ensure_ascii=False) + "\n")


def main():
    started = time.monotonic()
    print("Scraping OLX (garaze-parkingi/lublin)...", file=sys.stderr)
    raw_items = scrape_olx()
    print(f"Fetched {len(raw_items)} raw cards", file=sys.stderr)

    # Guard the promoted metric: if OLX ever stops appending search_reason to
    # tile hrefs, every offer silently reads as organic and the metric dies
    # unnoticed. A whole scan with cards but zero attribution means the signal
    # moved — warn loudly rather than record a false 0%.
    if raw_items and not any(r.get("attributed") for r in raw_items):
        print(
            "WARNING: no OLX search_reason attribution on any tile — "
            "promoted-listings metric may be broken",
            file=sys.stderr,
        )

    items, skipped = classify_items(raw_items)
    print(f"Classified {len(items)} garage/parking offers, skipped {len(skipped)}", file=sys.stderr)

    cache = load_cache()
    items = geocode_items(items, cache)

    previous_offers, db_corrupted = load_previous_offers()
    if db_corrupted:
        print(
            f"WARNING: {DATA_PATH} exists but is not valid JSON — treating as empty "
            "history (first_seen/price_history/trend reset for every offer this run)",
            file=sys.stderr,
        )
    now = datetime.now(timezone.utc)
    data, scan_meta = assemble(items, previous_offers, now, cache, db_corrupted)
    with open(CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    for p in data["off_map_products"]:
        skipped.append({"id": p["id"], "title": p["title"], "link": p["url"], "reason": "produkt_blaszak"})

    scan_meta["raw_cards"] = len(raw_items)
    scan_meta["skipped_count"] = len(skipped)
    scan_meta["duration_s"] = round(time.monotonic() - started, 1)
    append_history(scan_meta)

    with open(SKIPPED_PATH, "w", encoding="utf-8") as f:
        json.dump({"generated_at": data["generated_at"], "skipped": skipped}, f, ensure_ascii=False, indent=2)

    print(
        f"Wrote {DATA_PATH}: {len(data['markers'])} markers, {data['stats']['total_offers']} active offers "
        f"({scan_meta['new_count']} new, {scan_meta['newly_inactive_count']} newly inactive)",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
