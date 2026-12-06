#!/usr/bin/env python3
"""
Apartment Mapper
Scrape rental listings, geocode them, and build a filterable Google Map.

Usage:
  export GOOGLE_MAPS_API_KEY=your_key
  python scrape.py                 # scrape + build map
  python scrape.py --build-only    # rebuild map from saved data, no scraping
  python scrape.py --limit 20      # quick test run
"""
import argparse
import hashlib
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode, urljoin

import requests
from bs4 import BeautifulSoup

HERE = Path(__file__).resolve().parent
DATA_DIR = HERE / "data"
LISTINGS_FILE = DATA_DIR / "listings.json"
GEOCODE_CACHE = DATA_DIR / "geocode_cache.json"
TEMPLATE = HERE / "map_template.html"
OUTPUT = HERE / "apartments_map.html"

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

# Phrases that usually mean breed or weight limits on dogs.
RESTRICTION_RE = re.compile(
    r"breed restrict|restricted breed|breed limit|aggressive breed|"
    r"weight (limit|restriction)|"
    r"(under|max(imum)?|up to|less than|no more than)\s*\d{2,3}\s*(lb|lbs|pound)|"
    r"\d{2,3}\s*(lb|lbs|pound)s?\s*(limit|max|or less|and under)|"
    r"no (pit|large dogs|big dogs)|small dogs only|small pets only",
    re.I,
)
# Phrases that say the opposite ("no breed restrictions"), removed before matching.
NO_RESTRICTION_RE = re.compile(
    r"\b(no|without|zero|free of)\s+(dog\s+)?(breed|weight|size)\s*(or\s+(breed|weight|size)\s*)?"
    r"(restrictions?|limits?|limitations?)",
    re.I,
)


# Vintage / character detection: (pattern, weight, label)
CHARACTER_SIGNALS = [
    (r"\bvintage\b", 2, "Vintage"),
    (r"\bhistoric(al)?\b(?! site)", 2, "Historic"),
    (r"\bpre-?war\b", 2, "Pre-war"),
    (r"\bcraftsman\b", 2, "Craftsman"),
    (r"\bbungalow\b", 2, "Bungalow"),
    (r"\bvictorian\b", 2, "Victorian"),
    (r"\btudor\b", 2, "Tudor"),
    (r"\bart deco\b", 2, "Art deco"),
    (r"\bmid-?century\b", 2, "Mid-century"),
    (r"\bexposed brick\b|\bbrick walls?\b", 2, "Exposed brick"),
    (r"\bclaw-?foot\b", 2, "Clawfoot tub"),
    (r"\bstained glass\b", 2, "Stained glass"),
    (r"\bcarriage house\b|\bmansion\b|\bbrownstone\b", 2, "Old house"),
    (r"\b(original|old-growth|refinished) (hard)?wood\b", 2, "Original wood floors"),
    (r"\bconverted\b|\bconversion\b", 1, "Conversion"),
    (r"\blofts?\b", 1, "Loft"),
    (r"\bhardwood floors?\b(?!\*)", 0.5, "Hardwood"),
    (r"\bhigh ceilings?\b|\btall ceilings?\b", 0.5, "High ceilings"),
    (r"\bcrown mo(u)?lding\b|\bwainscot", 1, "Moldings"),
    (r"\bbuilt-?ins?\b", 1, "Built-ins"),
    (r"\bwood[- ]burning fireplace\b", 1, "Wood fireplace"),
    (r"\bradiators?\b", 1, "Radiators"),
    (r"\bcharm(ing)?\b|\bcharacter\b", 0.5, "Charm"),
    (r"\bquirky\b|\bone[- ]of[- ]a[- ]kind\b", 1, "Unique"),
    (r"\bavenues\b", 1, "Avenues"),
]
NEGATIVE_SIGNALS = r"brand[- ]new (build|construction|community|apartments)|new construction|newly built|opened just|luxury apartment homes"
YEAR_RE = re.compile(r"(?:built(?: in)?|circa|c\.|est\.?|constructed(?: in)?)\s*(1[89]\d\d)", re.I)


def character_info(text):
    """Score how 'vintage / character' a listing reads. Returns (is_vintage, year_built, labels)."""
    text = text or ""
    score, labels = 0, []
    m = YEAR_RE.search(text)
    year = int(m.group(1)) if m else None
    if year and year < 1960:
        score += 3
        labels.append(f"Built {year}")
    for pat, w, label in CHARACTER_SIGNALS:
        if re.search(pat, text, re.I) and label not in labels:
            score += w
            labels.append(label)
    if re.search(NEGATIVE_SIGNALS, text, re.I):
        score -= 2
    return score >= 2, year, labels[:6]


def has_pet_restriction(text):
    return bool(RESTRICTION_RE.search(NO_RESTRICTION_RE.sub(" ", text or "")))


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- http

class Fetcher:
    def __init__(self, delay_range):
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": UA,
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        })
        self.delay = delay_range

    def get(self, url, params=None):
        time.sleep(random.uniform(*self.delay))
        for attempt in range(3):
            try:
                r = self.s.get(url, params=params, timeout=25)
                if r.status_code in (429, 503):
                    wait = 10 * (attempt + 1)
                    log(f"  rate limited ({r.status_code}), waiting {wait}s")
                    time.sleep(wait)
                    continue
                r.raise_for_status()
                return r.text
            except requests.RequestException as e:
                log(f"  fetch failed ({e}), attempt {attempt + 1}/3")
                time.sleep(3)
        return None


# ---------------------------------------------------------------- parsing helpers

def money(text):
    if text is None:
        return None
    m = re.search(r"\$?\s*([\d,]{3,})", str(text))
    if not m:
        return None
    try:
        v = int(m.group(1).replace(",", ""))
        return v if 100 <= v <= 50000 else None
    except ValueError:
        return None


def num(text):
    if text is None:
        return None
    m = re.search(r"[\d.]+", str(text))
    try:
        return float(m.group(0)) if m else None
    except ValueError:
        return None


def listing_id(source, url):
    return source + ":" + hashlib.md5(url.encode()).hexdigest()[:12]


def blank_listing(source, url):
    return {
        "id": listing_id(source, url),
        "source": source,
        "url": url,
        "title": "",
        "price": None,
        "beds": None,
        "baths": None,
        "sqft": None,
        "address": "",
        "neighborhood": "",
        "lat": None,
        "lng": None,
        "dogs": None,
        "cats": None,
        "pet_restriction": False,
        "images": [],
        "posted": None,
        "description": "",
    }


# ---------------------------------------------------------------- source: Craigslist

class Craigslist:
    name = "craigslist"

    def __init__(self, cfg, fetcher, limit=None):
        self.cfg = cfg
        self.f = fetcher
        self.limit = limit or cfg.get("max_listings", 150)

    def search_urls(self):
        base = f"https://{self.cfg['site']}.craigslist.org/search/apa"
        for q in self.cfg.get("queries") or [""]:
            p = {}
            if self.cfg.get("min_price"):
                p["min_price"] = self.cfg["min_price"]
            if self.cfg.get("max_price"):
                p["max_price"] = self.cfg["max_price"]
            if self.cfg.get("min_bedrooms"):
                p["min_bedrooms"] = self.cfg["min_bedrooms"]
            if self.cfg.get("require_dogs"):
                p["pets_dog"] = 1
            if self.cfg.get("postal") and self.cfg.get("search_distance"):
                p["postal"] = self.cfg["postal"]
                p["search_distance"] = self.cfg["search_distance"]
            if q:
                p["query"] = q
            yield base + ("?" + urlencode(p) if p else "")

    @staticmethod
    def parse_search(html, base_url):
        soup = BeautifulSoup(html, "html.parser")
        out = []
        # Server-rendered (no-JS) results.
        for li in soup.select("li.cl-static-search-result"):
            a = li.find("a", href=True)
            if not a:
                continue
            out.append({
                "url": urljoin(base_url, a["href"]),
                "title": (li.select_one(".title") or a).get_text(" ", strip=True),
                "price": money(li.select_one(".price").get_text() if li.select_one(".price") else None),
                "neighborhood": li.select_one(".location").get_text(" ", strip=True) if li.select_one(".location") else "",
            })
        # Fallback for other layouts.
        if not out:
            for a in soup.select("a.posting-title, a.result-title, a.cl-app-anchor"):
                href = a.get("href")
                if href and "/apa/" in href:
                    out.append({"url": urljoin(base_url, href),
                                "title": a.get_text(" ", strip=True),
                                "price": None, "neighborhood": ""})
        return out

    @staticmethod
    def parse_detail(html, item):
        soup = BeautifulSoup(html, "html.parser")
        L = blank_listing("craigslist", item["url"])
        L["title"] = item.get("title", "")
        L["price"] = item.get("price")
        L["neighborhood"] = (item.get("neighborhood") or "").strip("() ")

        t = soup.select_one("#titletextonly")
        if t:
            L["title"] = t.get_text(" ", strip=True)
        p = soup.select_one(".price")
        if p and money(p.get_text()):
            L["price"] = money(p.get_text())
        hood = soup.select_one(".postingtitletext small")
        if hood and not L["neighborhood"]:
            L["neighborhood"] = hood.get_text(" ", strip=True).strip("() ")

        mp = soup.select_one("#map")
        if mp and mp.get("data-latitude"):
            try:
                L["lat"] = float(mp["data-latitude"])
                L["lng"] = float(mp["data-longitude"])
            except (TypeError, ValueError):
                pass
        addr = soup.select_one(".mapaddress")
        if addr:
            L["address"] = addr.get_text(" ", strip=True)

        attrs = " | ".join(x.get_text(" ", strip=True) for x in soup.select(".attrgroup"))
        housing = soup.select_one(".housing")
        if housing:
            attrs += " | " + housing.get_text(" ", strip=True)
        m = re.search(r"(\d+)\s*BR", attrs, re.I)
        if m:
            L["beds"] = int(m.group(1))
        elif re.search(r"studio", attrs + L["title"], re.I):
            L["beds"] = 0
        m = re.search(r"([\d.]+)\s*Ba", attrs, re.I)
        if m:
            L["baths"] = num(m.group(1))
        m = re.search(r"(\d{3,5})\s*ft", attrs, re.I)
        if m:
            L["sqft"] = int(m.group(1))
        low = attrs.lower()
        L["dogs"] = True if "dogs are ok" in low else None
        L["cats"] = True if "cats are ok" in low else None

        body = soup.select_one("#postingbody")
        if body:
            for junk in body.select(".print-information, .print-qrcode-container"):
                junk.decompose()
            txt = body.get_text(" ", strip=True).replace("QR Code Link to This Post", "").strip()
            L["description"] = txt[:1500]

        imgs = [a["href"] for a in soup.select("#thumbs a[href]")]
        if not imgs:
            imgs = [i["src"] for i in soup.select(".gallery img[src], .swipe img[src]")]
        if not imgs:
            imgs = re.findall(r'"url":"(https://images\.craigslist\.org/[^"]+)"', html)
        seen = []
        for u in imgs:
            if u not in seen:
                seen.append(u)
        L["images"] = seen[:6]

        tm = soup.select_one("time.date.timeago, time[datetime]")
        if tm and tm.get("datetime"):
            L["posted"] = tm["datetime"]
        return L

    def run(self):
        items, seen = [], set()
        for url in self.search_urls():
            log(f"[craigslist] search {url}")
            html = self.f.get(url)
            if not html:
                continue
            for it in self.parse_search(html, url):
                if it["url"] not in seen:
                    seen.add(it["url"])
                    items.append(it)
        items = items[: self.limit]
        log(f"[craigslist] {len(items)} listings, fetching details")
        out = []
        for i, it in enumerate(items, 1):
            html = self.f.get(it["url"])
            if not html:
                continue
            try:
                out.append(self.parse_detail(html, it))
            except Exception as e:  # keep going on odd pages
                log(f"  parse error on {it['url']}: {e}")
            if i % 10 == 0:
                log(f"  {i}/{len(items)}")
        return out


# ---------------------------------------------------------------- source: any page with schema.org JSON-LD

LD_TYPES = {
    "apartment", "apartmentcomplex", "residence", "singlefamilyresidence", "house",
    "accommodation", "realestatelisting", "lodgingbusiness", "place", "product", "offer",
}


class JsonLdPages:
    """Pulls listings from pages that publish schema.org JSON-LD.
    Works on many property-manager and building sites. Add URLs in config.json."""
    name = "web"

    def __init__(self, cfg, fetcher, limit=None):
        self.urls = cfg.get("urls", [])
        self.f = fetcher
        self.limit = limit

    @staticmethod
    def walk(node):
        if isinstance(node, list):
            for n in node:
                yield from JsonLdPages.walk(n)
        elif isinstance(node, dict):
            yield node
            for v in node.values():
                if isinstance(v, (dict, list)):
                    yield from JsonLdPages.walk(v)

    @staticmethod
    def types(node):
        t = node.get("@type", [])
        t = t if isinstance(t, list) else [t]
        return {str(x).lower() for x in t}

    @classmethod
    def parse(cls, html, page_url):
        soup = BeautifulSoup(html, "html.parser")
        out = []
        for s in soup.select('script[type="application/ld+json"]'):
            try:
                data = json.loads(s.string or s.get_text() or "")
            except json.JSONDecodeError:
                continue
            for n in cls.walk(data):
                if not (cls.types(n) & LD_TYPES):
                    continue
                addr = n.get("address") or {}
                geo = n.get("geo") or {}
                if isinstance(addr, str):
                    addr_s = addr
                elif isinstance(addr, dict):
                    addr_s = ", ".join(filter(None, [
                        addr.get("streetAddress"), addr.get("addressLocality"),
                        addr.get("addressRegion"), addr.get("postalCode")]))
                else:
                    addr_s = ""
                if not addr_s and not geo:
                    continue
                url = urljoin(page_url, n.get("url") or page_url)
                L = blank_listing("web", url)
                L["id"] = listing_id("web", url + "|" + str(n.get("name", "")) + "|" + addr_s)
                page_title = soup.title.get_text(strip=True) if soup.title else ""
                L["title"] = n.get("name") or page_title
                L["address"] = addr_s
                if isinstance(geo, dict) and geo.get("latitude"):
                    try:
                        L["lat"], L["lng"] = float(geo["latitude"]), float(geo["longitude"])
                    except (TypeError, ValueError):
                        pass
                offers = n.get("offers") or {}
                if isinstance(offers, list):
                    offers = offers[0] if offers else {}
                price = offers.get("price") or offers.get("lowPrice")
                if not price and isinstance(offers.get("priceSpecification"), dict):
                    price = offers["priceSpecification"].get("price") or offers["priceSpecification"].get("minPrice")
                L["price"] = money(price)
                L["beds"] = num(n.get("numberOfBedrooms") or n.get("numberOfRooms"))
                L["baths"] = num(n.get("numberOfBathroomsTotal") or n.get("numberOfFullBathrooms"))
                fs = n.get("floorSize")
                L["sqft"] = num(fs.get("value") if isinstance(fs, dict) else fs)
                pets = n.get("petsAllowed")
                if isinstance(pets, bool):
                    L["dogs"] = L["cats"] = pets
                img = n.get("image")
                if isinstance(img, str):
                    L["images"] = [img]
                elif isinstance(img, list):
                    L["images"] = [i if isinstance(i, str) else i.get("url", "") for i in img][:6]
                L["description"] = (n.get("description") or "")[:1500]
                if L["beds"] is not None:
                    L["beds"] = int(L["beds"])
                if L["sqft"] is not None:
                    L["sqft"] = int(L["sqft"])
                out.append(L)
        return out

    def run(self):
        out = []
        for u in self.urls[: self.limit or None]:
            log(f"[web] {u}")
            html = self.f.get(u)
            if html:
                found = self.parse(html, u)
                log(f"  {len(found)} listings found")
                out.extend(found)
        return out


# ---------------------------------------------------------------- saved snapshots from other sites

MANUAL_DIR = DATA_DIR / "manual"


def load_manual():
    """Listings saved from sites that can't be scraped automatically (Facebook, Zillow...).
    Each file in data/manual/ is a JSON list of listings in the same shape as blank_listing()."""
    out = []
    if not MANUAL_DIR.exists():
        return out
    for f in sorted(MANUAL_DIR.glob("*.json")):
        try:
            items = json.loads(f.read_text())
        except json.JSONDecodeError as e:
            log(f"[manual] skipping {f.name}: {e}")
            continue
        for it in items:
            L = blank_listing(it.get("source", f.stem), it["url"])
            L.update({k: v for k, v in it.items() if k in L or k in ("snapshot_date", "approx_location")})
            if "id" in it:
                L["id"] = it["id"]
            out.append(L)
        log(f"[manual] {f.name}: {len(items)} listings")
    return out


# ---------------------------------------------------------------- geocoding

class Geocoder:
    def __init__(self, key, city_hint):
        self.key = key
        self.hint = city_hint
        self.cache = json.loads(GEOCODE_CACHE.read_text()) if GEOCODE_CACHE.exists() else {}

    def lookup(self, query):
        if not query:
            return None
        q = query if self.hint.lower() in query.lower() else f"{query}, {self.hint}"
        if q in self.cache:
            return self.cache[q]
        if not self.key:
            return None
        try:
            r = requests.get(
                "https://maps.googleapis.com/maps/api/geocode/json",
                params={"address": q, "key": self.key}, timeout=15,
            ).json()
        except requests.RequestException as e:
            log(f"  geocode failed: {e}")
            return None
        if r.get("status") != "OK":
            if r.get("status") not in ("ZERO_RESULTS",):
                log(f"  geocode {r.get('status')}: {r.get('error_message', '')}")
            self.cache[q] = None
            return None
        loc = r["results"][0]["geometry"]["location"]
        self.cache[q] = [loc["lat"], loc["lng"]]
        return self.cache[q]

    def save(self):
        GEOCODE_CACHE.write_text(json.dumps(self.cache, indent=1))


# ---------------------------------------------------------------- pipeline

def merge(fresh, previous):
    """Keep a running history so the map can flag new and gone listings."""
    prev = {l["id"]: l for l in previous}
    now = now_iso()
    out = {}
    for l in fresh:
        old = prev.get(l["id"])
        l["first_seen"] = old.get("first_seen", now) if old else now
        l["last_seen"] = now
        l["active"] = True
        out[l["id"]] = l
    for lid, old in prev.items():
        if lid not in out:
            old["active"] = False
            out[lid] = old
    return list(out.values())


def dedupe(listings):
    seen, out = set(), []
    for l in listings:
        key = (re.sub(r"\W+", "", (l["title"] or "").lower())[:40], l["price"],
               round(l["lat"], 3) if l["lat"] else None)
        if key in seen:
            continue
        seen.add(key)
        out.append(l)
    return out


def build_map(cfg, listings, key, run_time, out=OUTPUT):
    tpl = TEMPLATE.read_text()
    payload = {
        "listings": listings,
        "config": {
            "city_label": cfg.get("city_label", ""),
            "center": cfg.get("map_center"),
            "zoom": cfg.get("map_zoom", 12),
            "anchor": cfg.get("anchor"),
            "defaults": cfg.get("ui_defaults", {}),
            "source_labels": cfg.get("source_labels", {}),
            "last_run": run_time,
        },
    }
    data = json.dumps(payload, separators=(",", ":")).replace("</", "<\\/")
    html = tpl.replace("__API_KEY__", key or "").replace("__DATA__", data)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html)
    return out


def main():
    ap = argparse.ArgumentParser(description="Scrape apartments and build a filterable Google Map.")
    ap.add_argument("--config", default=str(HERE / "config.json"))
    ap.add_argument("--key", default=os.environ.get("GOOGLE_MAPS_API_KEY", ""),
                    help="Google Maps API key (or set GOOGLE_MAPS_API_KEY)")
    ap.add_argument("--limit", type=int, help="max listings per source (for quick tests)")
    ap.add_argument("--out", default=str(OUTPUT), help="where to write the map page")
    ap.add_argument("--build-only", action="store_true", help="skip scraping, rebuild map from saved data")
    args = ap.parse_args()

    cfg = json.loads(Path(args.config).read_text())
    DATA_DIR.mkdir(exist_ok=True)
    previous = json.loads(LISTINGS_FILE.read_text()) if LISTINGS_FILE.exists() else []

    if not args.key:
        log("! No GOOGLE_MAPS_API_KEY set. The map will use OpenStreetMap, and listings "
            "without coordinates can't be geocoded.")

    if args.build_only:
        listings = previous
        run_time = max((l.get("last_seen", "") for l in listings), default=now_iso())
    else:
        f = Fetcher(cfg.get("request_delay_seconds", [1.5, 3.5]))
        fresh = []
        if cfg.get("craigslist", {}).get("enabled"):
            fresh += Craigslist(cfg["craigslist"], f, args.limit).run()
        if cfg.get("jsonld_pages", {}).get("enabled"):
            fresh += JsonLdPages(cfg["jsonld_pages"], f, args.limit).run()
        fresh += load_manual()

        geo = Geocoder(args.key, cfg.get("city_label", ""))
        missing = [l for l in fresh if l["lat"] is None]
        if missing:
            log(f"[geocode] {len(missing)} listings need coordinates")
        for l in missing:
            hit = geo.lookup(l["address"]) or geo.lookup(l["neighborhood"])
            if hit:
                l["lat"], l["lng"] = hit
                l["approx_location"] = not l["address"]
        geo.save()

        for l in fresh:
            l["pet_restriction"] = bool(l.get("pet_restriction")) or has_pet_restriction(l["title"] + " " + l["description"])
            l["vintage"], yb, l["character"] = character_info(l["title"] + " " + l["description"])
            if yb and not l.get("year_built"):
                l["year_built"] = yb

        fresh = dedupe(fresh)
        listings = merge(fresh, previous)
        run_time = now_iso()
        LISTINGS_FILE.write_text(json.dumps(listings, indent=1))
        log(f"Saved {len(fresh)} current listings ({len(listings)} incl. history) to {LISTINGS_FILE}")

    out = build_map(cfg, listings, args.key, run_time, args.out)
    mapped = sum(1 for l in listings if l.get("lat") and l.get("active", True))
    log(f"Map built: {out}  ({mapped} active listings on the map)")


if __name__ == "__main__":
    main()
