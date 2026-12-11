#!/usr/bin/env python3
"""Severe Weather Score - logger and back-test.

Usage (run from the folder that holds this file and "Severe Weather Score.html"):

    python3 sws.py log        Fetch every model now, score it, append to history.
                              Run it on a schedule to build run-to-run tracking.
    python3 sws.py testalert  Send a test push to the phone topic in NTFY_TOPIC.
    python3 sws.py verify     Rebuild the model scorecard from the logs (log does this too).
    python3 sws.py backtest   Score 2021-2025 for 16 cities and compare against
                              SPC tornado reports. Slow (rate-limited); resumable.

Only the Python standard library is used. Network calls go through curl.
The scoring here must stay identical to the scoring in the HTML page.
"""
import csv, json, math, os, subprocess, sys, time, urllib.request
from datetime import datetime, timedelta, timezone

# ---------------- configuration ----------------
# Location: defaults to Cartersville. Set SWS_LAT / SWS_LON (and optionally SWS_NAME) in the environment
# to log an exact point without writing it into this file. Saved files only ever hold it rounded to 0.1 degree.
NAME = os.environ.get("SWS_NAME") or "Cartersville, Georgia"
LAT = float(os.environ.get("SWS_LAT") or 34.165)
LON = float(os.environ.get("SWS_LON") or -84.80)
PAGE_URL = "https://kevinlpate.github.io/severe-weather-score/"
BANDS = [(8.5, "Stay inside, be ready to act"), (6.5, "Stay home if you can"), (4.0, "Have a plan")]   # alert levels 3, 2, 1
HAZNAME = {"storm": "Severe storms", "ice": "Ice", "snow": "Snow", "rain": "Flooding rain", "wind": "Wind", "cold": "Cold", "heat": "Heat"}
LEVELS = [1000, 925, 850, 700, 500]
MODELS = [("ncep_hrrr_conus", "HRRR"), ("ncep_rrfs_conus", "RRFS"), ("ncep_gfs_global", "GFS"),
          ("ecmwf_ifs025", "ECMWF"), ("gem_seamless", "GEM"), ("icon_seamless", "ICON")]
VARS = ["temperature_2m", "dew_point_2m", "cape", "convective_inhibition", "precipitation",
        "precipitation_probability", "weather_code", "wind_speed_10m", "wind_direction_10m", "wind_gusts_10m", "snowfall"]
for _l in LEVELS:
    VARS += ["wind_speed_%dhPa" % _l, "wind_direction_%dhPa" % _l, "geopotential_height_%dhPa" % _l]
FORECAST_DAYS = 7
KEEP_DAYS = 10                       # how many days of logged runs to keep
LEADS = [0, 1, 2, 3, 6, 9, 12, 18, 24, 36, 48, 60]   # forecast lead times (hours) saved per model for verification
BUCKETS = [("1-6 h", 1, 6), ("9-24 h", 9, 24), ("36-60 h", 36, 60)]
LOG_COLS = ["run_at", "model", "valid", "lead_h", "threat", "env", "tor", "sev", "temp_f", "dewpt_f", "cape", "srh1", "shear6", "trig"]
HERE = os.path.dirname(os.path.abspath(__file__))
TRIG_FLOOR = 0.75     # share of the environment score that counts even with no storms in the model
TRIG_WINDOW = 2       # storms within this many hours either side count toward storm chance

HAZ = ["storm", "ice", "snow", "rain", "wind", "cold", "heat"]
ICE_PTS = [(0, 0), (0.01, 2), (0.05, 4), (0.1, 6), (0.25, 8), (0.5, 10), (1, 12)]
SNOW_PTS = [(0, 0), (0.1, 1.5), (0.5, 3), (1, 5), (2, 7), (4, 9), (6, 10), (12, 13)]
COLD_PTS = [(0, 0), (12, 2), (22, 4), (32, 6), (42, 8), (52, 10), (72, 12)]
HEAT_PTS = [(0, 0), (5, 1), (10, 3), (15, 5), (20, 7), (25, 8.5), (30, 10), (40, 12)]
RATE_PTS = [(0, 0), (0.5, 2), (1, 5), (2, 8), (3, 10), (5, 12)]
R24_PTS = [(0, 0), (1, 1), (2, 3), (3, 5), (4, 7), (6, 9), (8, 10), (12, 12)]
WIND_PTS = [(0, 0), (25, 0), (30, 1.5), (40, 3.5), (50, 6), (58, 7.5), (70, 9.5), (80, 10.5), (100, 12)]
OUT_T = [(25, 0), (40, 3), (55, 7), (65, 10), (80, 10), (88, 7), (95, 4), (105, 0)]
OUT_W = [(15, 1), (25, 0.8), (35, 0.5), (45, 0.2)]

BACKTEST_YEARS = [2021, 2022, 2023, 2024, 2025]
BACKTEST_MODEL = "ncep_hrrr_conus"
RADIUS_KM = 40.2                     # 25 miles, the same radius SPC outlook probabilities use
POINTS = [("Cartersville GA", 34.165, -84.80), ("Atlanta GA", 33.75, -84.39), ("Birmingham AL", 33.52, -86.81),
          ("Huntsville AL", 34.73, -86.59), ("Tuscaloosa AL", 33.21, -87.57), ("Montgomery AL", 32.37, -86.30),
          ("Jackson MS", 32.30, -90.18), ("Tupelo MS", 34.26, -88.70), ("Memphis TN", 35.15, -90.05),
          ("Nashville TN", 36.16, -86.78), ("Chattanooga TN", 35.05, -85.31), ("Little Rock AR", 34.75, -92.29),
          ("Shreveport LA", 32.52, -93.75), ("Paducah KY", 37.08, -88.60), ("Oklahoma City OK", 35.47, -97.52),
          ("Dallas TX", 32.78, -96.80)]
SPC_TORNADO_CSV = "https://www.spc.noaa.gov/wcm/data/1950-2025_actual_tornadoes.csv"


# ---------------- scoring (mirror of the JavaScript in the page) ----------------
def clamp(x, a=0.0, b=1.0):
    return max(a, min(b, x))

def uv(s, d):
    r = d * math.pi / 180
    return (-s * math.sin(r), -s * math.cos(r))

def interp(prof, z):
    if z <= prof[0][0]:
        return (prof[0][1], prof[0][2])
    for i in range(1, len(prof)):
        if z <= prof[i][0]:
            a, b = prof[i - 1], prof[i]
            f = (z - a[0]) / (b[0] - a[0])
            return (a[1] + f * (b[1] - a[1]), a[2] + f * (b[2] - a[2]))
    return (prof[-1][1], prof[-1][2])

def kinematics(prof):
    top = min(6000, prof[-1][0])
    mu = mv = 0.0
    n = 0
    z = 0
    while z <= top:
        w = interp(prof, z); mu += w[0]; mv += w[1]; n += 1; z += 250
    mu /= n; mv /= n
    lo, hi = interp(prof, 250), interp(prof, top - 250)
    su, sv = hi[0] - lo[0], hi[1] - lo[1]
    sm = math.hypot(su, sv) or 1.0
    cx, cy = mu + 7.5 * sv / sm, mv - 7.5 * su / sm          # Bunkers right-mover
    def srh(zt):
        pts = [interp(prof, z) for z in range(0, int(zt), 100)] + [interp(prof, zt)]
        s = 0.0
        for a, b in zip(pts, pts[1:]):
            s += (b[0] - cx) * (a[1] - cy) - (a[0] - cx) * (b[1] - cy)
        return s
    s0, s1, s6 = interp(prof, 0), interp(prof, 1000), interp(prof, top)
    return {"srh1": srh(1000), "srh3": srh(3000),
            "shear1": math.hypot(s1[0] - s0[0], s1[1] - s0[1]),
            "shear6": math.hypot(s6[0] - s0[0], s6[1] - s0[1])}

def pw(x, pts):
    if x <= pts[0][0]:
        return pts[0][1]
    for i in range(1, len(pts)):
        if x <= pts[i][0]:
            a, b = pts[i - 1], pts[i]
            return a[1] + (b[1] - a[1]) * (x - a[0]) / (b[0] - a[0])
    return pts[-1][1]

def feels_f(Tc, Tdc, wind_ms):
    T, V = Tc * 9 / 5 + 32, wind_ms * 2.23694
    if T <= 50 and V > 3:
        return 35.74 + 0.6215 * T - 35.75 * V ** 0.16 + 0.4275 * T * V ** 0.16
    if T >= 80:
        RH = 100 * math.exp(17.625 * Tdc / (243.04 + Tdc)) / math.exp(17.625 * Tc / (243.04 + Tc))
        HI = (-42.379 + 2.04901523 * T + 10.14333127 * RH - 0.22475541 * T * RH - 0.00683783 * T * T - 0.05481717 * RH * RH
              + 0.00122874 * T * T * RH + 0.00085282 * T * RH * RH - 0.00000199 * T * T * RH * RH)
        return max(T, HI)
    return T

def score_hour(h, i, elev):
    """One model, one hour: the severe-storm environment. Needs temperature, dew point and surface wind at minimum."""
    def g(k):
        a = h.get(k)
        return a[i] if a is not None and a[i] is not None else None
    T, Td, s, d = g("temperature_2m"), g("dew_point_2m"), g("wind_speed_10m"), g("wind_direction_10m")
    if None in (T, Td, s, d):
        return None
    tdF, lcl = Td * 9 / 5 + 32, 125 * max(0.0, T - Td)
    p, wc, pp = g("precipitation") or 0.0, g("weather_code"), g("precipitation_probability")
    trig = max(1.0 if (wc is not None and wc >= 95) else 0.0, min(1.0, p / 2), (pp / 100 * 0.7) if pp is not None else 0.0)
    out = {"T": T, "Td": Td, "tdF": tdF, "tF": T * 9 / 5 + 32, "wind": s, "cape": None, "srh1": None, "shear6": None,
           "lcl": lcl, "tor": 0.0, "sev": 0.0, "env": 0.0, "trig": trig, "threat": 0.0}
    cape = g("cape")
    w = uv(s, d)
    prof = [(0.0, w[0], w[1])]
    for L in LEVELS:
        ws, wd, z = g("wind_speed_%dhPa" % L), g("wind_direction_%dhPa" % L), g("geopotential_height_%dhPa" % L)
        if None in (ws, wd, z):
            continue
        agl = z - elev
        if agl < 50:
            continue
        w = uv(ws, wd)
        prof.append((agl, w[0], w[1]))
    if cape is None or len(prof) < 3:
        return out
    k = kinematics(prof)
    cin = g("convective_inhibition")
    I = math.sqrt(max(0.0, cape) / 2500)                     # instability (uncapped)
    S6 = clamp((k["shear6"] - 10) / 20, 0, 1.5)              # deep shear
    R = clamp(k["srh1"] / 300, 0, 2)                         # low-level rotation
    Lc = clamp((2000 - lcl) / 1000)                          # cloud-base height
    C = 1.0 if cin is None else clamp((250 - abs(cin)) / 200)  # cap
    M = clamp((tdF - 50) / 12)                               # moisture gate
    out.update(cape=cape, srh1=k["srh1"], shear6=k["shear6"], cin=cin)
    out["tor"] = 10 * math.sqrt(I * S6 * R * Lc * C) * M
    # Wind/hail weights re-fit Dec 2026 on 25,825 city-days against SPC wind, hail and tornado reports:
    # instability counts for more (exponent 1.3, was 0.6) and shear stops adding credit past 58 kt.
    out["sev"] = 10 * (I ** 1.3) * (0.25 + 0.75 * min(S6, 1.0)) * math.sqrt(C)
    out["env"] = max(out["tor"], 0.85 * out["sev"])
    return out

def finish_model(sc, h):
    """One model, all hours: finish the storm score and add the other hazards and the outdoor rating."""
    n = len(sc)
    def g(k, i):
        a = h.get(k)
        return a[i] if a is not None and a[i] is not None else None
    ice, sn, pr = [0.0] * n, [0.0] * n, [0.0] * n
    for i in range(n):
        if not sc[i]:
            continue
        p, sf, wc = g("precipitation", i) or 0.0, g("snowfall", i) or 0.0, g("weather_code", i)
        liquid = max(0.0, p - sf / 0.7)
        frz = 0.0
        if wc in (56, 57, 66, 67):
            frz = p
        elif sc[i]["T"] <= 0 and liquid > 0.05:
            frz = liquid
        ice[i], sn[i], pr[i] = frz * 0.6 / 25.4, sf / 2.54, p / 25.4
    tsum = lambda a, i, w: sum(a[max(0, i - w + 1):i + 1])
    for i in range(n):
        s = sc[i]
        if not s:
            continue
        gt = 0.0
        for j in range(max(0, i - TRIG_WINDOW), min(n - 1, i + TRIG_WINDOW) + 1):
            if sc[j]:
                gt = max(gt, sc[j]["trig"])
        s["trigw"] = gt
        s["threat"] = s["env"] * (TRIG_FLOOR + (1 - TRIG_FLOOR) * gt)
        ice12, sn12, r24, r6 = tsum(ice, i, 12), tsum(sn, i, 12), tsum(pr, i, 24), tsum(pr, i, 6)
        gm = g("wind_gusts_10m", i)
        gust = (gm if gm is not None else s["wind"] * 1.5) * 2.23694
        feels = feels_f(s["T"], s["Td"], s["wind"])
        hz = {"storm": s["threat"]}
        hz["ice"] = pw(ice12, ICE_PTS) if (ice[i] > 0 or (ice12 > 0 and s["T"] <= 0.5)) else 0.0
        snow = pw(sn12, SNOW_PTS) if (sn[i] > 0 or (sn12 > 0 and s["T"] <= 0.5)) else 0.0
        if sn[i] > 0.05 and gust >= 35:
            snow += 2
        hz["snow"] = snow
        hz["rain"] = max(pw(pr[i], RATE_PTS), pw(r24, R24_PTS)) if r6 > 0 else 0.0
        hz["wind"] = pw(gust, WIND_PTS)
        hz["cold"] = pw(32 - feels, COLD_PTS)
        hz["heat"] = pw(feels - 85, HEAT_PTS)
        top = "storm"
        for k in HAZ:
            if hz[k] > hz[top]:
                top = k
        pp = g("precipitation_probability", i)
        out = pw(feels, OUT_T) * (1 - 0.85 * max((pp / 100 * 0.8) if pp is not None else 0.0, min(1.0, pr[i] * 25.4 / 0.5))) * pw(gust, OUT_W)
        if hz[top] >= 3:
            out = min(out, max(0.0, 10 - hz[top] * 1.2))
        s.update(hz=hz, overall=hz[top], driver=top, feels=feels, gust=gust, out=out, rate=pr[i], pp=pp)
    return sc


# ---------------- network ----------------
def fetch_text(url, timeout=120):
    try:
        r = subprocess.run(["curl", "-sS", "-L", "--compressed", "-A", "SevereWeatherScore/0.3 (personal use)",
                            "--max-time", str(timeout), url],
                           capture_output=True, timeout=timeout + 10)
        if r.returncode == 0:
            return r.stdout.decode("utf-8", "replace")
        raise RuntimeError(r.stderr.decode("utf-8", "replace").strip())
    except FileNotFoundError:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")

def fetch_json(url):
    return json.loads(fetch_text(url))


# ---------------- log: run-to-run tracking ----------------
def cmd_log():
    base = ("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s&hourly=%s&forecast_days=%d"
            "&past_days=1&wind_speed_unit=ms&timezone=auto&models=") % (LAT, LON, ",".join(VARS), FORECAST_DAYS)
    per_model, times, offset, used = [], None, 0, []
    for mid, name in MODELS:
        try:
            j = fetch_json(base + mid)
        except Exception as e:
            print("  %s: fetch failed (%s)" % (name, e)); continue
        if j.get("error") or "hourly" not in j:
            print("  %s: %s" % (name, j.get("reason", "no data"))); continue
        h = j["hourly"]
        if times is None:
            times, offset = h["time"], j.get("utc_offset_seconds", 0)
        sc = finish_model([score_hour(h, i, j.get("elevation", 0) or 0) for i in range(len(h["time"]))], h)
        if any(sc):
            per_model.append(sc); used.append(name)
    if not per_model:
        print("No model data; nothing logged."); return 1
    now_local = datetime.now(timezone.utc) + timedelta(seconds=offset)
    stamp = now_local.strftime("%Y-%m-%dT%H:%M")
    cutoff = (now_local - timedelta(hours=1)).strftime("%Y-%m-%dT%H:00")
    hours = {}
    for i, t in enumerate(times):
        if t < cutoff:
            continue
        vals = [m[i] for m in per_model if i < len(m) and m[i]]
        if not vals:
            continue
        avg = lambda k: sum(v[k] for v in vals) / len(vals)
        hzavg = {k: sum(v["hz"][k] for v in vals) / len(vals) for k in HAZ}
        top = "storm"
        for k in HAZ:
            if hzavg[k] > hzavg[top]:
                top = k
        ov = [v["overall"] for v in vals]
        hours[t] = [round(hzavg[top], 2), round(avg("env"), 2), round(min(ov), 2), round(max(ov), 2),
                    len(vals), round(avg("tor"), 2), round(avg("sev"), 2), top]
    path = os.path.join(HERE, "history.json")
    hist = {"name": NAME, "lat": round(LAT, 1), "lon": round(LON, 1), "runs": []}
    if os.path.exists(path):
        try:
            old = json.load(open(path))
            if abs(old.get("lat", 0) - LAT) <= 0.08 and abs(old.get("lon", 0) - LON) <= 0.08:
                hist["runs"] = old.get("runs", [])
        except Exception:
            pass
    keep_from = (now_local - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%dT%H:%M")
    recent = (now_local - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M")
    hist["runs"] = [r for r in hist["runs"] if r["at"] >= keep_from and r["at"] != stamp
                    and (r["at"] >= recent or int(r["at"][11:13]) % 6 == 0)]   # hourly for 2 days, then every 6 hours
    hist["runs"].append({"at": stamp, "models": used, "h": hours})
    hist["runs"].sort(key=lambda r: r["at"])
    json.dump(hist, open(path, "w"), separators=(",", ":"))
    with open(os.path.join(HERE, "history.js"), "w") as f:
        f.write("window.SWS_HISTORY=" + json.dumps(hist, separators=(",", ":")) + ";\n")
    # per-model forecasts at fixed lead times, for verification later
    run_hour = now_local.replace(minute=0, second=0, microsecond=0)
    index = {t: i for i, t in enumerate(times)}
    lp = os.path.join(HERE, "forecast_log_%s.csv" % stamp[:7])
    new = not os.path.exists(lp)
    with open(lp, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(LOG_COLS)
        for name, sc in zip(used, per_model):
            for lead in LEADS:
                valid = (run_hour + timedelta(hours=lead)).strftime("%Y-%m-%dT%H:00")
                i = index.get(valid)
                v = sc[i] if i is not None and i < len(sc) else None
                if not v:
                    continue
                if v["cape"] is None:
                    continue
                w.writerow([stamp, name, valid, lead] + [round(v[k], 2) for k in ("threat", "env", "tor", "sev")] +
                           [round(v["tF"], 1), round(v["tdF"], 1), round(v["cape"]), round(v["srh1"]), round(v["shear6"], 1), round(v["trig"], 2)])
    try:
        n_obs = log_observations(offset)
        print("Observations on file: %d hours." % n_obs)
    except Exception as e:
        print("Observation fetch failed (%s); forecasts were still logged." % e)
    try:
        cmd_verify(quiet=True)
    except Exception as e:
        print("Scorecard not updated (%s)." % e)
    try:
        send_alerts(hours, now_local)
        send_daily(times, per_model, hours, now_local, force=(os.environ.get("SWS_FORCE_DAILY") == "true"))
    except Exception as e:
        print("Alert step failed (%s)." % e)
    today = stamp[:10]
    pk = max(((v[0], t) for t, v in hours.items() if t.startswith(today)), default=None)
    print("Logged %s from %d models (%s). %d runs on file." % (stamp, len(used), ", ".join(used), len(hist["runs"])))
    if pk:
        print("Today's peak overall score: %.1f at %s (%s)" % (pk[0], pk[1][11:16], hours[pk[1]][7]))
    return 0


# ---------------- phone alerts (ntfy.sh) ----------------
def band_of(score):
    for level, (floor, _) in zip((3, 2, 1), BANDS):
        if score >= floor:
            return level
    return 0

def push(title, body, priority="default", tags="cloud", env="NTFY_TOPIC", link=None):
    topic = (os.environ.get(env) or "").strip()
    if not topic:
        return False
    r = subprocess.run(["curl", "-sS", "--max-time", "30", "-o", os.devnull, "-H", "Title: " + title, "-H", "Priority: " + priority,
                        "-H", "Tags: " + tags, "-H", "Click: " + (link or PAGE_URL),
                        "-H", "Actions: view, See the full forecast, " + (link or PAGE_URL),
                        "-d", body, "https://ntfy.sh/" + topic],
                       capture_output=True, timeout=40)
    return r.returncode == 0

def send_alerts(hours, now_local):
    """Push once when a day in the next four first reaches an alert level, when it climbs a level, or jumps 2+ points."""
    if not (os.environ.get("NTFY_TOPIC") or "").strip():
        return
    sp = os.path.join(HERE, "alert_state.json")
    state = json.load(open(sp)) if os.path.exists(sp) else {}
    days = {}
    for t, v in hours.items():
        d = days.setdefault(t[:10], [0.0, "storm", t])
        if v[0] > d[0]:
            d[:] = [v[0], v[7], t]
    today = now_local.strftime("%Y-%m-%d")
    sent = 0
    for k in range(4):
        dstr = (now_local + timedelta(days=k)).strftime("%Y-%m-%d")
        if dstr not in days:
            continue
        score, driver, t = days[dstr]
        band, prev = band_of(score), state.get(dstr, {"band": 0, "score": 0.0})
        if band > prev["band"] or (band >= 1 and score >= prev["score"] + 2):
            when = "Today" if k == 0 else "Tomorrow" if k == 1 else datetime.strptime(dstr, "%Y-%m-%d").strftime("%A")
            hr = int(t[11:13])
            title = "%s: weather score %.1f (%s)" % (when, score, HAZNAME[driver])
            body = "%s. Worst around %d %s." % (BANDS[3 - band][1], hr % 12 or 12, "AM" if hr < 12 else "PM")
            if prev["score"] >= 1.5:
                body += " Up from %.1f." % prev["score"]
            if push(title, body, {1: "default", 2: "high", 3: "urgent"}[band], "warning" if band >= 2 else "cloud", link=PAGE_URL + "#d" + dstr):
                sent += 1
                state[dstr] = {"band": band, "score": round(score, 1)}
        elif band < prev["band"] and score < BANDS[3 - prev["band"]][0] - 1:
            state[dstr] = {"band": band, "score": round(score, 1)}     # it eased off; a later climb will alert again
    state = {d: v for d, v in state.items() if d >= today}
    json.dump(state, open(sp, "w"))
    print("Alerts sent: %d." % sent)

def wear_line(rows):
    """Plain sentence on how to dress. rows: model-average hours (t, tF, feels, gust, pp, rate, snow, ice). Mirrors the page."""
    if len(rows) < 2:
        return ""
    word = lambda t: "hot" if t >= 85 else "warm" if t >= 75 else "mild" if t >= 62 else "cool" if t >= 50 else "chilly" if t >= 38 else "cold" if t >= 25 else "very cold"
    gear = lambda t: ("short sleeves" if t >= 80 else "short sleeves or a light layer" if t >= 65 else "long sleeves or a light jacket" if t >= 52
                      else "a jacket" if t >= 40 else "a warm coat" if t >= 28 else "a heavy coat, hat and gloves")
    hl = lambda t: "%d %s" % (int(t[11:13]) % 12 or 12, "AM" if int(t[11:13]) < 12 else "PM")
    hi = max(rows, key=lambda r: r["tF"])
    lo = min(rows, key=lambda r: r["feels"])
    hiT, hiFeel, loFeel, gust = hi["tF"], hi["feels"], lo["feels"], max(r["gust"] for r in rows)
    windy = gust >= 25
    out = "%s (high %.0f F)" % (word(hiT).capitalize(), hiT)
    if hiT - hiFeel >= 5 and word(hiFeel) != word(hiT):
        out += ", but %s, so it will feel %s (about %.0f F). Dress for %s: %s." % ("windy" if windy else "breezy", word(hiFeel), hiFeel, word(hiFeel), gear(hiFeel))
    elif hiFeel - hiT >= 5:
        out += ", and the humidity makes it feel like %.0f F. Dress light: %s." % (hiFeel, gear(hiFeel))
    else:
        out += (" and windy (gusts to %.0f mph)" % gust if windy else "") + ". Wear %s." % gear(hiFeel)
    if hiFeel - loFeel >= 15 and lo is not hi:
        out += " It feels like %.0f F around %s" % (loFeel, hl(lo["t"])) + (", so add %s for then." % gear(loFeel) if gear(loFeel) != gear(hiFeel) else ".")
    wet = [r for r in rows if (r["pp"] is not None and r["pp"] >= 50) or r["rate"] >= 0.02]
    if any(r["ice"] >= 1 for r in rows):
        out += " Ice is possible: wear shoes with grip."
    elif any(r["snow"] >= 1 for r in rows):
        out += " Snow is possible: waterproof shoes."
    elif wet:
        out += " Rain is likely %s: bring a rain jacket or umbrella." % (
            "much of the day" if len(wet) >= len(rows) * 0.6 else "around " + hl(wet[0]["t"]) + (" to " + hl(wet[-1]["t"]) if len(wet) > 1 else ""))
    return out

def daily_message(times, per_model, hours, day):
    """Title and body for the what-to-wear message covering 6 AM to 5 PM on `day`."""
    rows = []
    for i, t in enumerate(times):
        if not t.startswith(day) or not (6 <= int(t[11:13]) <= 17):
            continue
        v = [m[i] for m in per_model if i < len(m) and m[i]]
        if not v:
            continue
        avg = lambda k: sum(x[k] for x in v) / len(v)
        pps = [x["pp"] for x in v if x["pp"] is not None]
        rows.append({"t": t, "h": int(t[11:13]), "tF": avg("tF"), "feels": avg("feels"), "gust": avg("gust"), "rate": avg("rate"),
                     "pp": sum(pps) / len(pps) if pps else None,
                     "snow": sum(x["hz"]["snow"] for x in v) / len(v), "ice": sum(x["hz"]["ice"] for x in v) / len(v)})
    am, pm = [r for r in rows if r["h"] <= 9], [r for r in rows if r["h"] >= 12]
    if not am or not pm:
        return None
    word = lambda t: "hot" if t >= 85 else "warm" if t >= 75 else "mild" if t >= 62 else "cool" if t >= 50 else "chilly" if t >= 38 else "cold" if t >= 25 else "very cold"
    gear = lambda t: ("short sleeves" if t >= 80 else "short sleeves or a light layer" if t >= 65 else "long sleeves or a light jacket" if t >= 52
                      else "a jacket" if t >= 40 else "a warm coat" if t >= 28 else "a heavy coat, hat and gloves")
    hl = lambda h: "%d %s" % (h % 12 or 12, "AM" if h < 12 else "PM")
    cold = min(am, key=lambda r: r["feels"])                 # coldest-feeling morning hour
    warm = max(pm, key=lambda r: r["tF"])                    # warmest afternoon hour
    am_gust, pm_gust = max(r["gust"] for r in am), max(r["gust"] for r in pm)
    lines = ["Morning (6-9 AM): %.0f F, feels like %.0f (%s). Wear %s." % (cold["tF"], cold["feels"], word(cold["feels"]), gear(cold["feels"])),
             "Afternoon (noon-5 PM): high %.0f F, feels like %.0f (%s). Wear %s." % (warm["tF"], warm["feels"], word(warm["feels"]), gear(warm["feels"]))]
    if am_gust >= 25 or pm_gust >= 25:
        when = "all day" if (am_gust >= 25 and pm_gust >= 25) else "in the morning" if am_gust >= 25 else "in the afternoon"
        lines.append("Windy %s: gusts to %.0f mph." % (when, max(am_gust, pm_gust)))
    wet = [r for r in rows if (r["pp"] is not None and r["pp"] >= 50) or r["rate"] >= 0.02]
    if any(r["ice"] >= 1 for r in rows):
        icy = [r for r in rows if r["ice"] >= 1]
        lines.append("Ice possible around %s to %s: shoes with grip, and allow extra time." % (hl(icy[0]["h"]), hl(icy[-1]["h"] + 1)))
    elif any(r["snow"] >= 1 for r in rows):
        sn = [r for r in rows if r["snow"] >= 1]
        lines.append("Snow possible around %s to %s: waterproof shoes." % (hl(sn[0]["h"]), hl(sn[-1]["h"] + 1)))
    elif wet:
        lines.append("Rain likely %s: bring an umbrella." % ("much of the day" if len(wet) >= len(rows) * 0.6 else "%s to %s" % (hl(wet[0]["h"]), hl(wet[-1]["h"] + 1))))
    else:
        lines.append("Dry through 5 PM.")
    if gear(cold["feels"]) != gear(warm["feels"]):
        lines.append("Bottom line: dress in layers. %s for the morning; %s is enough by afternoon." % (gear(cold["feels"]).capitalize(), gear(warm["feels"])))
    else:
        lines.append("Bottom line: %s works all day." % gear(warm["feels"]))
    pk = max(((v[0], v[7], t) for t, v in hours.items() if t.startswith(day)), default=None)
    if pk and pk[0] >= 4:
        lines.append("Weather score %.1f (%s), worst around %s." % (pk[0], HAZNAME[pk[1]], hl(int(pk[2][11:13]))))
    wa, wp = word(cold["feels"]), word(warm["feels"])
    return ("%s all day" % wa) if wa == wp else ("%s morning, %s afternoon" % (wa, wp)), "\n".join(lines)

def send_daily(times, per_model, hours, now_local, force=False):
    """One what-to-wear message each morning (first run between 5 and 9 AM) to the NTFY_TOPIC_DAILY topic.
    force=True sends a sample right away (tomorrow's if it is already past 5 PM) without marking the day as sent."""
    if not (os.environ.get("NTFY_TOPIC_DAILY") or "").strip():
        return
    today = now_local.strftime("%Y-%m-%d")
    sp = os.path.join(HERE, "daily_state.json")
    last = json.load(open(sp)).get("sent") if os.path.exists(sp) else None
    if not force and (last == today or not (5 <= now_local.hour < 9)):
        return
    tomorrow = force and now_local.hour >= 17
    day = (now_local + timedelta(days=1)).strftime("%Y-%m-%d") if tomorrow else today
    msg = daily_message(times, per_model, hours, day)
    if not msg:
        return
    title = ("Tomorrow: " if tomorrow else "Today: ") + msg[0]
    if push(title, msg[1], "default", "coat", env="NTFY_TOPIC_DAILY", link=PAGE_URL + "#d" + day):
        if not force:
            json.dump({"sent": today}, open(sp, "w"))
        print("What-to-wear message sent%s." % (" (sample)" if force else ""))

def cmd_testalert():
    a = push("Severe Weather Score: test", "If you can read this, hazard alerts are set up. Tap to open the page.")
    print("Hazard alert topic: %s. (The what-to-wear sample is sent by the log step.)" % ("sent" if a else "not set"))
    return 0


# ---------------- observations and model scorecard ----------------
def log_observations(offset):
    """Append the nearest NWS station's hourly temperature and dew point to obs_log.csv."""
    sp = os.path.join(HERE, "station.json")
    st = json.load(open(sp)) if os.path.exists(sp) else None
    if not st or abs(st.get("lat", 0) - LAT) > 0.08 or abs(st.get("lon", 0) - LON) > 0.08:
        j = fetch_json("https://api.weather.gov/points/%.4f,%.4f/stations" % (LAT, LON))
        feat = j["features"][0]
        st = {"id": feat["properties"]["stationIdentifier"], "name": feat["properties"]["name"], "lat": round(LAT, 1), "lon": round(LON, 1)}
        json.dump(st, open(sp, "w"))
    j = fetch_json("https://api.weather.gov/stations/%s/observations?limit=48" % st["id"])
    op = os.path.join(HERE, "obs_log.csv")
    have = {}
    if os.path.exists(op):
        for r in csv.DictReader(open(op)):
            have[r["valid"]] = r
    for feat in j.get("features", []):
        p = feat["properties"]
        t, td = p.get("temperature", {}).get("value"), p.get("dewpoint", {}).get("value")
        if t is None or td is None:
            continue
        ts = datetime.fromisoformat(p["timestamp"].replace("Z", "+00:00")) + timedelta(seconds=offset)
        valid = (ts + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:00")       # nearest hour, station-local
        have[valid] = {"valid": valid, "station": st["id"], "temp_f": round(t * 9 / 5 + 32, 1), "dewpt_f": round(td * 9 / 5 + 32, 1)}
    with open(op, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["valid", "station", "temp_f", "dewpt_f"]); w.writeheader()
        for k in sorted(have):
            w.writerow(have[k])
    return len(have)

def cmd_verify(quiet=False):
    op = os.path.join(HERE, "obs_log.csv")
    logs = sorted(f for f in os.listdir(HERE) if f.startswith("forecast_log") and f.endswith(".csv"))
    if not logs:
        print("No forecast log yet. Run: python3 sws.py log"); return 1
    rows = [r for f in logs for r in csv.DictReader(open(os.path.join(HERE, f)))]
    obs = {r["valid"]: r for r in csv.DictReader(open(op))} if os.path.exists(op) else {}
    truth = {}                                             # HRRR's current-hour analysis stands in for "what happened" aloft
    for r in rows:
        if r["model"] == "HRRR" and int(r["lead_h"]) == 0:
            truth[r["valid"]] = r
    acc = {}
    for r in rows:
        lead = int(r["lead_h"])
        b = next((name for name, lo, hi in BUCKETS if lo <= lead <= hi), None)
        if not b:
            continue
        a = acc.setdefault((r["model"], b), {"temp": [], "dew": [], "tor": [], "cape": [], "srh": []})
        o, t = obs.get(r["valid"]), truth.get(r["valid"])
        if o:
            a["temp"].append(float(r["temp_f"]) - float(o["temp_f"]))
            a["dew"].append(float(r["dewpt_f"]) - float(o["dewpt_f"]))
        if t:
            a["tor"].append(float(r["tor"]) - float(t["tor"]))
            a["cape"].append(float(r["cape"]) - float(t["cape"]))
            a["srh"].append(float(r["srh1"]) - float(t["srh1"]))
    mae = lambda v: round(sum(abs(x) for x in v) / len(v), 2) if v else None
    bias = lambda v: round(sum(v) / len(v), 2) if v else None
    out = {"updated": datetime.now().strftime("%Y-%m-%d %H:%M"), "runs": len({r["run_at"] for r in rows}),
           "buckets": [b[0] for b in BUCKETS], "models": [m[1] for m in MODELS], "cells": {}}
    for (model, b), a in acc.items():
        out["cells"][model + "|" + b] = {"n_obs": len(a["temp"]), "n_an": len(a["tor"]),
            "temp_mae": mae(a["temp"]), "temp_bias": bias(a["temp"]), "dew_mae": mae(a["dew"]), "dew_bias": bias(a["dew"]),
            "tor_mae": mae(a["tor"]), "tor_bias": bias(a["tor"]), "cape_mae": mae(a["cape"]), "srh_mae": mae(a["srh"])}
    with open(os.path.join(HERE, "scorecard.js"), "w") as f:
        f.write("window.SWS_SCORECARD=" + json.dumps(out, separators=(",", ":")) + ";\n")
    lines = ["Model scorecard - %d logged runs (updated %s)" % (out["runs"], out["updated"]),
             "Temperature and dew point are checked against the nearest NWS station.",
             "Tornado-environment score, CAPE and rotation are checked against HRRR's current-hour analysis (so HRRR has a home advantage there).", ""]
    for b in out["buckets"]:
        lines += ["Lead time %s" % b, "  model   temp err  temp bias  dewpt err  dewpt bias  score err  score bias  CAPE err  rotation err   n(obs) n(aloft)"]
        for m in out["models"]:
            c = out["cells"].get(m + "|" + b)
            if not c:
                continue
            fm = lambda x, w: ("%*s" % (w, "-")) if x is None else ("%*.1f" % (w, x))
            lines.append("  %-6s %s %s %s %s %s %s %s %s %8d %8d" % (m, fm(c["temp_mae"], 9), fm(c["temp_bias"], 10), fm(c["dew_mae"], 10),
                         fm(c["dew_bias"], 11), fm(c["tor_mae"], 10), fm(c["tor_bias"], 11), fm(c["cape_mae"], 9), fm(c["srh_mae"], 13), c["n_obs"], c["n_an"]))
        lines.append("")
    txt = "\n".join(lines)
    open(os.path.join(HERE, "scorecard.txt"), "w").write(txt + "\n")
    if not quiet:
        print(txt)
    return 0


# ---------------- backtest ----------------
def haversine_km(a, b, c, d):
    p1, p2 = math.radians(a), math.radians(c)
    x = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(d - b) / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(x))

def load_tornadoes(cache_dir):
    path = os.path.join(cache_dir, "spc_tornadoes.csv")
    if not os.path.exists(path):
        print("Downloading SPC tornado database...")
        txt = fetch_text(SPC_TORNADO_CSV, 300)
        if not txt.startswith("om,"):
            raise RuntimeError("SPC download did not look like the tornado CSV")
        open(path, "w").write(txt)
    out = {}
    for r in csv.DictReader(open(path)):
        try:
            if int(r["yr"]) < BACKTEST_YEARS[0]:
                continue
            lat, lon, mag = float(r["slat"]), float(r["slon"]), int(float(r["mag"]))
        except (ValueError, KeyError):
            continue
        if lat == 0 or lon == 0:
            continue
        out.setdefault(r["date"], []).append((lat, lon, mag))   # dates are Central Standard Time
    return out

def cmd_backtest():
    cache = os.path.join(HERE, "backtest_ing")
    os.makedirs(cache, exist_ok=True)
    torn = load_tornadoes(cache)
    hv = [v for v in VARS if v not in ("precipitation_probability", "wind_gusts_10m")]
    todo = [(p, y) for p in POINTS for y in BACKTEST_YEARS]
    done = 0
    for (pname, lat, lon), yr in todo:
        fp = os.path.join(cache, "%s_%d.json" % (pname.replace(" ", "_"), yr))
        if os.path.exists(fp):
            done += 1; continue
        url = ("https://historical-forecast-api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
               "&start_date=%d-01-01&end_date=%d-12-31&hourly=%s&models=%s&wind_speed_unit=ms&timezone=America%%2FChicago"
               % (lat, lon, yr, yr, ",".join(hv), BACKTEST_MODEL))
        tries = 0
        while True:
            tries += 1
            try:
                j = fetch_json(url)
            except Exception as e:
                j = {"error": True, "reason": "fetch failed: %s" % e}
            if not j.get("error"):
                break
            reason = str(j.get("reason", ""))
            low = reason.lower()
            if "daily" in low:
                print("\nDaily data limit reached after %d of %d city-years. Run the same command again tomorrow; it resumes where it stopped." % (done, len(todo)))
                return summarize(cache, torn, partial=True)
            wait = 3700 if "hourly" in low else 65 if "minutely" in low else 30
            if tries > 6:
                print("  giving up on %s %d for now: %s" % (pname, yr, reason)); j = None; break
            print("  %s %d: %s -> waiting %d s" % (pname, yr, reason[:60], wait)); time.sleep(wait)
        if j is None:
            continue
        h, elev = j["hourly"], j.get("elevation", 0) or 0
        days = {}
        for i, t in enumerate(h["time"]):
            s = score_hour(h, i, elev)
            d = days.setdefault(t[:10], {k: [] for k in "etsgchrldn"})
            ok = s is not None and s.get("cape") is not None
            d["e"].append(round(s["env"], 1) if s else None)
            d["t"].append(round(s["tor"], 1) if s else None)
            d["s"].append(round(s["sev"], 1) if s else None)
            d["g"].append(round(s["trig"], 2) if s else None)
            d["c"].append(round(s["cape"]) if ok else None)                    # CAPE J/kg
            d["h"].append(round(s["shear6"], 1) if ok else None)               # 0-6 km shear m/s
            d["r"].append(round(s["srh1"]) if ok else None)                    # 0-1 km helicity
            d["l"].append(round(s["lcl"]) if ok else None)                     # cloud base m
            d["d"].append(round(s["tdF"]) if ok else None)                     # dew point F
            d["n"].append(round(abs(s["cin"])) if ok and s.get("cin") is not None else None)   # cap J/kg
        days = {k: v for k, v in days.items() if any(x is not None for x in v["e"])}
        json.dump({"point": pname, "lat": lat, "lon": lon, "year": yr, "days": days}, open(fp, "w"))
        done += 1
        print("  [%d/%d] %s %d: %d days scored" % (done, len(todo), pname, yr, len(days)))
        time.sleep(4)                                       # stay under the free rate limits
    return summarize(cache, torn, partial=False)

def day_scores(d, floor, window):
    """Daily peaks from one day of hourly [env, tor, sev, storm chance]."""
    best, hr = 0.0, None
    n = len(d["e"])
    for i in range(n):
        if d["e"][i] is None:
            continue
        g = max((d["g"][j] or 0.0) for j in range(max(0, i - window), min(n, i + window + 1)))
        v = d["e"][i] * (floor + (1 - floor) * g)
        if v >= best:
            best, hr = v, i
    mx = lambda k: max([x for x in d[k] if x is not None] or [0.0])
    return best, hr, mx("e"), mx("t"), mx("s")

def load_cache(cache, torn):
    out = []
    for fn in sorted(os.listdir(cache)):
        if not fn.endswith(".json"):
            continue
        j = json.load(open(os.path.join(cache, fn)))
        for day, d in j["days"].items():
            near = [m for (a, b, m) in torn.get(day, []) if haversine_km(j["lat"], j["lon"], a, b) <= RADIUS_KM]
            out.append((j["point"], day, d, near))
    return out

def auc(scores, labels):
    """Chance a random event day outranks a random non-event day (0.5 = useless, 1.0 = perfect)."""
    order = sorted(range(len(scores)), key=lambda i: scores[i])
    ranks = [0.0] * len(scores)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and scores[order[j + 1]] == scores[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    pos = [r for r, l in zip(ranks, labels) if l]
    npos, nneg = len(pos), len(labels) - len(pos)
    return (sum(pos) - npos * (npos + 1) / 2) / (npos * nneg) if npos and nneg else float("nan")

def cmd_tune():
    cache = os.path.join(HERE, "backtest_ing")
    data = load_cache(cache, load_tornadoes(cache))
    tor = [bool(n) for (_, _, _, n) in data]
    ef2 = [any(m >= 2 for m in n) for (_, _, _, n) in data]
    print("%d city-days, %d tornado days, %d EF2+ days" % (len(data), sum(tor), sum(ef2)))
    print("floor window | AUC tornado  AUC EF2+ | top 1%% of days: tornado days caught, EF2+ caught, tornado rate")
    top = max(1, len(data) // 100)
    for floor in (0.3, 0.45, 0.6, 0.75, 1.0):
        for window in (0, 1, 2, 3, 6):
            sc = [day_scores(d, floor, window)[0] for (_, _, d, _) in data]
            idx = sorted(range(len(sc)), key=lambda i: -sc[i])[:top]
            print("%5.2f %6d | %10.3f %9.3f | %4d of %d, %3d of %d, %5.1f%%" % (
                floor, window, auc(sc, tor), auc(sc, ef2), sum(tor[i] for i in idx), sum(tor),
                sum(ef2[i] for i in idx), sum(ef2), 100.0 * sum(tor[i] for i in idx) / top))
    return 0

def summarize(cache, torn, partial):
    rows = []
    for point, day, d, near in load_cache(cache, torn):
        threat, hr, env, tr, sv = day_scores(d, TRIG_FLOOR, TRIG_WINDOW)
        rows.append({"point": point, "date": day, "threat": round(threat, 2), "env": round(env, 2),
                     "tor_env": round(tr, 2), "sev_env": round(sv, 2), "peak_hour_cst": hr,
                     "tornado_25mi": int(bool(near)), "ef2_25mi": int(any(m >= 2 for m in near)),
                     "max_ef": max(near) if near else ""})
    if not rows:
        print("Nothing scored yet."); return 1
    with open(os.path.join(HERE, "backtest_days.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys())); w.writeheader(); w.writerows(rows)
    lines = ["Severe Weather Score back-test%s" % (" (PARTIAL - more data still to fetch)" if partial else ""),
             "%d city-days, %d with a tornado within 25 miles, %d with EF2+" % (
                 len(rows), sum(r["tornado_25mi"] for r in rows), sum(r["ef2_25mi"] for r in rows)), ""]
    for key, title in (("threat", "Daily peak THREAT score"), ("tor_env", "Daily peak TORNADO ENVIRONMENT score")):
        lines += [title, "  score      days   tornado days   rate     EF2+ days   rate"]
        for lo in range(0, 11):
            sel = [r for r in rows if (r[key] >= lo and (r[key] < lo + 1 or lo == 10))]
            if not sel:
                continue
            t, e = sum(r["tornado_25mi"] for r in sel), sum(r["ef2_25mi"] for r in sel)
            lines.append("  %-9s %6d   %8d     %5.1f%%   %7d    %5.1f%%" % (
                ("%d-%d" % (lo, lo + 1)) if lo < 10 else "10+", len(sel), t, 100.0 * t / len(sel), e, 100.0 * e / len(sel)))
        lines.append("")
    lines.append("Top 20 city-days by threat score")
    for r in sorted(rows, key=lambda r: -r["threat"])[:20]:
        lines.append("  %-18s %s  threat %5.1f  tornado env %5.1f  %s" % (
            r["point"], r["date"], r["threat"], r["tor_env"],
            ("tornado within 25 mi (max EF%s)" % r["max_ef"]) if r["tornado_25mi"] else "no tornado within 25 mi"))
    miss = sorted([r for r in rows if r["ef2_25mi"]], key=lambda r: r["threat"])[:10]
    lines += ["", "Lowest-scored days that had an EF2+ within 25 miles (the misses)"]
    for r in miss:
        lines.append("  %-18s %s  threat %5.1f  tornado env %5.1f  max EF%s" % (r["point"], r["date"], r["threat"], r["tor_env"], r["max_ef"]))
    txt = "\n".join(lines)
    open(os.path.join(HERE, "backtest_summary.txt"), "w").write(txt + "\n")
    print("\n" + txt + "\n\nWrote backtest_summary.txt and backtest_days.csv")
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "log":
        sys.exit(cmd_log())
    if cmd == "testalert":
        sys.exit(cmd_testalert())
    if cmd == "verify":
        sys.exit(cmd_verify())
    if cmd == "tune":
        sys.exit(cmd_tune())
    if cmd == "backtest":
        sys.exit(cmd_backtest())
    print(__doc__)
