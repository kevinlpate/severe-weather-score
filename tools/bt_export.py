#!/usr/bin/env python3
"""One-off: fetch 2021-2025 hourly ingredients for the back-test cities, label each day with SPC tornado,
wind and hail reports within 25 miles, and save a compact copy in backtest_data/ for re-fitting the score."""
import csv, gzip, io, json, os, subprocess, sys, time, zipfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sws

OUT = os.path.join(sws.HERE, "backtest_data")
os.makedirs(OUT, exist_ok=True)

def get(url, binary=False):
    r = subprocess.run(["curl", "-sS", "-L", "--compressed", "-A", "SevereWeatherScore/0.6 (personal use)", "--max-time", "300", url], capture_output=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.decode("utf-8", "replace"))
    return r.stdout if binary else r.stdout.decode("utf-8", "replace")

def reports(kind):
    if kind == "torn":
        text = get(sws.SPC_TORNADO_CSV)
    else:
        z = zipfile.ZipFile(io.BytesIO(get("https://www.spc.noaa.gov/wcm/data/1955-2025_%s.csv.zip" % kind, binary=True)))
        text = z.read(z.namelist()[0]).decode("latin-1")
    out = {}
    for r in csv.DictReader(io.StringIO(text)):
        try:
            if int(r["yr"]) < sws.BACKTEST_YEARS[0]:
                continue
            lat, lon, mag = float(r["slat"]), float(r["slon"]), float(r["mag"])
        except (ValueError, KeyError, TypeError):
            continue
        if lat == 0 or lon == 0:
            continue
        out.setdefault(r["date"], []).append((lat, lon, mag))
    print(kind, "report days:", len(out), flush=True)
    return out

REP = {k: reports(k) for k in ("torn", "wind", "hail")}
hv = [v for v in sws.VARS if v not in ("precipitation_probability", "wind_gusts_10m", "snowfall")]
todo = [(p, y) for p in sws.POINTS for y in sws.BACKTEST_YEARS]
for n, ((pname, lat, lon), yr) in enumerate(todo, 1):
    fp = os.path.join(OUT, "%s_%d.json.gz" % (pname.replace(" ", "_"), yr))
    if os.path.exists(fp):
        continue
    url = ("https://historical-forecast-api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s&start_date=%d-01-01&end_date=%d-12-31"
           "&hourly=%s&models=%s&wind_speed_unit=ms&timezone=America%%2FChicago" % (lat, lon, yr, yr, ",".join(hv), sws.BACKTEST_MODEL))
    j = None
    for attempt in range(8):
        try:
            j = json.loads(get(url))
        except Exception as e:
            j = {"error": True, "reason": "fetch failed: %s" % e}
        if not j.get("error"):
            break
        low = str(j.get("reason", "")).lower()
        wait = 3700 if "hourly" in low else 65 if "minutely" in low else 30
        if "daily" in low:
            print("daily limit reached; stopping with what we have", flush=True); j = None; break
        print("  %s %d: %s -> waiting %d s" % (pname, yr, str(j.get("reason"))[:70], wait), flush=True); time.sleep(wait); j = None
    if j is None:
        continue
    h, elev = j["hourly"], j.get("elevation", 0) or 0
    days = {}
    for i, t in enumerate(h["time"]):
        s = sws.score_hour(h, i, elev)
        ok = s is not None and s.get("cape") is not None
        d = days.setdefault(t[:10], {k: [] for k in "chrldng"})
        d["c"].append(round(s["cape"]) if ok else -1)
        d["h"].append(round(s["shear6"]) if ok else -1)
        d["r"].append(round(s["srh1"]) if ok else -9999)
        d["l"].append(round(s["lcl"] / 10) if ok else -1)
        d["d"].append(round(s["tdF"]) if ok else -99)
        d["n"].append(round(abs(s["cin"])) if ok and s.get("cin") is not None else -1)
        d["g"].append(round(s["trig"] * 100) if s else -1)
    keep = {}
    for day, d in days.items():
        if max(d["c"]) < 0:
            continue
        lab = []
        for kind in ("torn", "wind", "hail"):
            near = [m for (a, b, m) in REP[kind].get(day, []) if sws.haversine_km(lat, lon, a, b) <= sws.RADIUS_KM]
            lab.append(-1 if not near else max(near))
        d["lab"] = lab
        keep[day] = d
    with gzip.open(fp, "wt") as f:
        json.dump({"point": pname, "lat": lat, "lon": lon, "year": yr, "days": keep}, f, separators=(",", ":"))
    print("[%d/%d] %s %d: %d days" % (n, len(todo), pname, yr, len(keep)), flush=True)
    time.sleep(2)
print("done", flush=True)
