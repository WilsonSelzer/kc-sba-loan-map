"""Join Kansas City, MO city data to the SBA loans.

Adds two Open Data KC datasets (both maintained by the city):
  - City Council Districts, effective 2023 (5qar-bf4m)
  - Business License Holders (pnm4-68wg)
and geocodes Kansas City, MO loan addresses with the free U.S. Census
geocoder so each loan can be placed in a council district.

Writes:
  data/council_districts.geojson  district boundaries, simplified for the map
  data/civic.json                 licensed businesses by ZIP and district,
                                  loan -> district lookup, source dates
  data/geocode_cache.json         Census geocoder results, so each address
                                  is only looked up once

Usage:
  python scripts/civic.py
"""
import csv, io, json, os, time
from datetime import datetime, timezone

import requests
from shapely.geometry import Point, mapping, shape
from shapely.prepared import prep

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
SODA = "https://data.kcmo.org"
DISTRICTS_ID = "5qar-bf4m"
LICENSES_ID = "pnm4-68wg"
GEOCODER = "https://geocoding.geo.census.gov/geocoder/geographies/addressbatch"
HEADERS = {"User-Agent": "kc-sba-loan-map"}
BATCH = 1000


def log(msg):
    print(f"[civic] {msg}", flush=True)


def is_kcmo(loan):
    return loan.get("state") == "MO" and str(loan.get("city", "")).strip().lower() == "kansas city"


def get_json(url, params=None):
    for attempt in range(3):
        try:
            r = requests.get(url, params=params, headers=HEADERS, timeout=180)
            r.raise_for_status()
            return r.json()
        except requests.RequestException as e:
            if attempt == 2:
                raise
            log(f"retrying {url}: {e}")
            time.sleep(5 * (attempt + 1))


# ---------- council districts ----------

def parse_districts(geojson):
    out = []
    for f in geojson["features"]:
        d = int(float(f["properties"]["dist_id"]))
        out.append((d, shape(f["geometry"])))
    out.sort(key=lambda x: x[0])
    if len(out) != 6:
        log(f"warning: expected 6 council districts, got {len(out)}")
    return out


def district_finder(districts):
    prepared = [(d, prep(g), g.bounds) for d, g in districts]

    def find(lng, lat):
        if lng is None or lat is None:
            return None
        pt = Point(lng, lat)
        for d, pg, (x0, y0, x1, y1) in prepared:
            if x0 <= lng <= x1 and y0 <= lat <= y1 and pg.covers(pt):
                return d
        return None
    return find


def web_geojson(districts):
    """Simplified boundaries (about 20 m tolerance) so the page loads fast."""
    feats = []
    for d, g in districts:
        s = g.simplify(0.0002, preserve_topology=True)
        geom = json.loads(json.dumps(mapping(s)), parse_float=lambda x: round(float(x), 5))
        feats.append({"type": "Feature", "properties": {"district": d}, "geometry": geom})
    return {"type": "FeatureCollection", "features": feats}


# ---------- business licenses ----------

def fetch_licenses():
    rows, offset, page = [], 0, 50000
    while True:
        batch = get_json(f"{SODA}/resource/{LICENSES_ID}.json", {
            "$select": "id,zipcode,valid_license_for,location",
            "$limit": page, "$offset": offset, "$order": "id"})
        rows += batch
        if len(batch) < page:
            break
        offset += page
    meta = get_json(f"{SODA}/api/views/{LICENSES_ID}.json")
    ts = meta.get("rowsUpdatedAt")
    updated = datetime.fromtimestamp(ts, timezone.utc).date().isoformat() if ts else None
    log(f"{len(rows)} license rows, dataset updated {updated}")
    return rows, updated


def lnglat(loc):
    if not isinstance(loc, dict):
        return None, None
    if loc.get("coordinates"):
        lng, lat = loc["coordinates"][:2]
        return float(lng), float(lat)
    if loc.get("latitude") and loc.get("longitude"):
        return float(loc["longitude"]), float(loc["latitude"])
    return None, None


def license_counts(rows, find):
    """Count license holders located inside Kansas City, MO, by ZIP and by council district.

    A license counts as current if it is valid for the latest license year in the
    data or the year before (renewals trickle in early each year). Older ones are
    counted as lapsed, i.e. not renewed.
    """
    years = sorted({int(str(r.get("valid_license_for", ""))[:4]) for r in rows
                    if str(r.get("valid_license_for", ""))[:4].isdigit()})
    if not years:
        raise RuntimeError("no license years found")
    current_from = years[-1] - 1
    by_zip, by_dist = {}, {}
    current = lapsed = outside = 0
    for r in rows:
        y = str(r.get("valid_license_for", ""))[:4]
        if not y.isdigit():
            continue
        d = find(*lnglat(r.get("location")))
        if d is None:
            outside += 1
            continue
        k = 0 if int(y) >= current_from else 1
        if k == 0:
            current += 1
        else:
            lapsed += 1
        z = str(r.get("zipcode", ""))[:5]
        if z.isdigit():
            by_zip.setdefault(z, [0, 0])[k] += 1
        by_dist.setdefault(str(d), [0, 0])[k] += 1
    log(f"licenses in city: {current} current, {lapsed} lapsed; {outside} outside city or unmapped")
    return {"current_from": current_from, "total_current": current, "total_lapsed": lapsed,
            "outside_city": outside, "by_zip": dict(sorted(by_zip.items())),
            "by_district": dict(sorted(by_dist.items()))}


# ---------- geocoding loans ----------

def parse_geocoder(text):
    """Census batch geocoder CSV: id, input, Match|No_Match|Tie, type, matched, "lon,lat", tiger id, side, state, county, tract, block."""
    out = {}
    for row in csv.reader(io.StringIO(text)):
        if not row:
            continue
        lid = row[0].strip()
        if len(row) >= 6 and row[2] == "Match" and "," in row[5]:
            lng, lat = (float(x) for x in row[5].split(","))
            tract = "".join(row[8:11]) if len(row) >= 11 and all(row[8:11]) else None
            out[lid] = {"lat": round(lat, 6), "lng": round(lng, 6), "tract": tract}
        else:
            out[lid] = {"miss": True}
    return out


def geocode(loans, cache):
    todo = [l for l in loans if is_kcmo(l) and l["id"] not in cache and l.get("street")]
    log(f"geocoding {len(todo)} new Kansas City, MO loan addresses")
    for i in range(0, len(todo), BATCH):
        chunk = todo[i:i + BATCH]
        buf = io.StringIO()
        w = csv.writer(buf)
        for l in chunk:
            w.writerow([l["id"], l["street"], l["city"], l["state"], l["zip"]])
        for attempt in range(3):
            try:
                r = requests.post(GEOCODER, headers=HEADERS, timeout=900,
                                  data={"benchmark": "Public_AR_Current", "vintage": "Current_Current"},
                                  files={"addressFile": ("addresses.csv", buf.getvalue(), "text/csv")})
                r.raise_for_status()
                break
            except requests.RequestException as e:
                if attempt == 2:
                    raise
                log(f"geocoder retry: {e}")
                time.sleep(10 * (attempt + 1))
        cache.update(parse_geocoder(r.text))
        time.sleep(1)
    return cache


def loan_districts(loans, cache, find):
    kc = [l for l in loans if is_kcmo(l)]
    assigned, outside, missed = {}, 0, 0
    for l in kc:
        g = cache.get(l["id"])
        if not g or g.get("miss"):
            missed += 1
            continue
        d = find(g["lng"], g["lat"])
        if d is None:
            outside += 1
        else:
            assigned[l["id"]] = d
    log(f"{len(kc)} KC loans: {len(assigned)} placed in a district, {outside} outside city limits, {missed} not geocoded")
    return assigned, {"kcmo_loans": len(kc), "in_district": len(assigned),
                      "outside_city": outside, "not_geocoded": missed}


def build(loans, districts_geojson, license_rows, licenses_updated, cache):
    districts = parse_districts(districts_geojson)
    find = district_finder(districts)
    lic = license_counts(license_rows, find)
    lic["source"] = "Open Data KC: Business License Holders"
    lic["updated"] = licenses_updated
    cache = geocode(loans, cache)
    assigned, stats = loan_districts(loans, cache, find)
    civic = {"updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "districts_source": "Open Data KC: City Council Districts, effective 2023",
             "licenses": lic, "geocode": stats, "loan_district": assigned}
    return civic, web_geojson(districts), cache


def main():
    loans = json.load(open(os.path.join(DATA, "loans.json")))
    cache_path = os.path.join(DATA, "geocode_cache.json")
    cache = json.load(open(cache_path)) if os.path.exists(cache_path) else {}
    districts = get_json(f"{SODA}/resource/{DISTRICTS_ID}.geojson")
    rows, updated = fetch_licenses()
    civic, geo, cache = build(loans, districts, rows, updated, cache)
    json.dump(cache, open(cache_path, "w"), separators=(",", ":"))
    json.dump(geo, open(os.path.join(DATA, "council_districts.geojson"), "w"), separators=(",", ":"))
    json.dump(civic, open(os.path.join(DATA, "civic.json"), "w"), separators=(",", ":"))
    log("wrote civic.json and council_districts.geojson")


if __name__ == "__main__":
    main()
