#!/usr/bin/env python3
"""Background flight monitor for the CAP FRO board.

Runs in GitHub Actions every 5 minutes. Each run checks the squadron's aircraft on
community ADS-B feeds; while any aircraft is airborne it keeps checking every minute
(up to ~50 minutes, then the next scheduled run carries on). It emails the FRO on
takeoff, landing, probable landing, signal lost, overdue and emergency squawks.

ADS-B receivers often can't hear a plane below a few hundred feet, so most landings end
with the signal dropping on final approach. When the last report shows a plane low,
descending and close to an airport, the monitor reports "probably landed" (not urgent)
instead of "signal lost" (urgent). Any other loss of signal in flight is still urgent.

State (last status, return times) is kept in state.json on the `monitor-state` branch.
Return times and "down safe" confirmations come from the web board through a small
ntfy.sh control topic.

Secrets (repo Settings > Secrets and variables > Actions):
  GMAIL_USER          Gmail address that sends the alerts
  GMAIL_APP_PASSWORD  16-character Google app password for that account
  ALERT_EMAILS        who gets alerts, comma separated
"""
import csv
import json
import math
import os
import smtplib
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from email.message import EmailMessage
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(HERE, "config.json")))
TZ = ZoneInfo(CFG.get("timezone", "America/Chicago"))
LOST_MS = CFG.get("lost_minutes", 10) * 60_000    # quiet this long in flight: signal lost
QUIET_MS = CFG.get("landing_minutes", 3) * 60_000  # quiet this long after a likely landing: probably landed
LANDING_NM = CFG.get("landing_radius_nm", 3)
LANDING_FT = CFG.get("landing_height_ft", 1000)
FIX_MAX_AGE_MS = 2 * 60_000  # last good fix must be this close to the last signal heard
OVERDUE_REPEAT_MS = 15 * 60_000
OVERDUE_MAX_REPEATS = 4
FEED_DOWN_MS = 15 * 60_000
EMERG = {"7500": "hijack", "7600": "radio failure", "7700": "emergency"}
UA = "cap-fro-flight-monitor (github.com/DonHendrix/CAP-FRO)"

PROVIDERS = [
    ("adsb.lol", "https://api.adsb.lol/v2/reg/{}"),
    ("adsb.fi", "https://opendata.adsb.fi/api/v2/registration/{}"),
]


def now_ms():
    return int(time.time() * 1000)


def hhmm(ms):
    return datetime.fromtimestamp(ms / 1000, TZ).strftime("%-I:%M %p")


def get_json(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode()


# ---------- real I/O (replaced in tests) ----------
_provider = [0]


def fetch_tail(tail):
    """Return (ok, aircraft-or-None)."""
    for i in range(len(PROVIDERS)):
        idx = (_provider[0] + i) % len(PROVIDERS)
        name, url = PROVIDERS[idx]
        try:
            j = json.loads(get_json(url.format(tail)))
            _provider[0] = idx
            acs = j.get("ac") or j.get("aircraft") or []
            ac = next((a for a in acs if (a.get("r") or "").upper() == tail), acs[0] if acs else None)
            return True, ac
        except Exception as e:  # try the next feed
            print(f"  {name} failed for {tail}: {e}", file=sys.stderr)
    return False, None


def read_ctl(since):
    topic = CFG.get("ctl_topic")
    if not topic:
        return []
    url = f"https://ntfy.sh/{topic}/json?poll=1&since={since or '12h'}"
    try:
        lines = get_json(url).splitlines()
    except Exception as e:
        print(f"  control topic read failed: {e}", file=sys.stderr)
        return []
    out = []
    for ln in lines:
        try:
            ev = json.loads(ln)
            if ev.get("event") == "message":
                out.append(ev)
        except ValueError:
            pass
    return out


def send_email(subject, body, urgent):
    user, pw = os.environ.get("GMAIL_USER"), os.environ.get("GMAIL_APP_PASSWORD")
    to = [a.strip() for a in os.environ.get("ALERT_EMAILS", "").split(",") if a.strip()]
    print(f"ALERT: {subject}\n{body}\n")
    if not (user and pw and to):
        print("  (email not sent: GMAIL_USER, GMAIL_APP_PASSWORD or ALERT_EMAILS not set)")
        return
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"FRO Flight Board <{user}>"
    msg["To"] = ", ".join(to)
    if urgent:
        msg["X-Priority"] = "1"
        msg["Importance"] = "High"
    msg.set_content(body)
    user, pw = user.strip(), pw.replace(" ", "").strip()
    # Safe diagnostics (no secret values): app passwords are 16 lowercase letters.
    print(f"  sender domain: {user.rsplit('@', 1)[-1] if '@' in user else '(no @ in GMAIL_USER)'}; "
          f"password length {len(pw)}, letters only {pw.isalpha()}, ascii {pw.isascii() and user.isascii()}")
    # Try SSL on 465 first, then STARTTLS on 587.
    for attempt, port in enumerate((465, 587, 465)):
        stage = "connect"
        try:
            if port == 465:
                s = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30)
            else:
                s = smtplib.SMTP("smtp.gmail.com", 587, timeout=30)
                stage = "starttls"
                s.ehlo(); s.starttls(); s.ehlo()
            with s:
                stage = "login"
                s.login(user, pw)
                stage = "send"
                s.send_message(msg)
            print(f"  email sent (port {port})")
            return
        except Exception as e:
            print(f"  email attempt {attempt + 1} (port {port}) failed at {stage}: {type(e).__name__}: {e}", file=sys.stderr)
            time.sleep(5)


# ---------- logic ----------
def phase(ac):
    if ac.get("alt_baro") == "ground":
        return "ground"
    gs = ac.get("gs")
    if isinstance(gs, (int, float)) and gs < 35:
        return "ground"
    return "air"


def is_num(v):
    return isinstance(v, (int, float))


def load_airports():
    """US public-use airports (from OurAirports, public domain)."""
    try:
        with open(os.path.join(HERE, "airports.csv"), encoding="utf-8", newline="") as f:
            return [(r["code"], r["name"], float(r["lat"]), float(r["lon"]), int(r["elev_ft"]))
                    for r in csv.DictReader(f)]
    except (OSError, ValueError, KeyError) as e:
        # Without the list every loss of signal is reported as urgent, the safe way to fail.
        print(f"  airport list unavailable: {e}", file=sys.stderr)
        return []


AIRPORTS = load_airports()


def probable_landing(t):
    """If the last report before the signal dropped looks like a landing, return
    {code, name, nm, ft}; otherwise None. Altitude is pressure altitude, so the height
    above the field can be off by a few hundred feet."""
    fix = t.get("fix")
    if not fix or not t.get("at") or t["at"] - fix["at"] > FIX_MAX_AGE_MS or fix["vs"] >= 0:
        return None
    best = None
    for code, name, lat, lon, elev in AIRPORTS:
        dlat = (lat - fix["lat"]) * 60
        if abs(dlat) > LANDING_NM:
            continue
        nm = math.hypot(dlat, (lon - fix["lon"]) * 60 * math.cos(math.radians(lat)))
        ft = fix["alt"] - elev
        if nm <= LANDING_NM and ft <= LANDING_FT and (best is None or nm < best["nm"]):
            best = {"code": code, "name": name, "nm": round(nm, 1), "ft": round(ft)}
    return best


LABEL = {"air": "airborne", "ground": "on the ground", "landed": "probably landed, not confirmed", "off": "not transmitting", "lost": "signal lost"}


class Monitor:
    def __init__(self, state, fetch=fetch_tail, ctl=read_ctl, send=send_email, clock=now_ms):
        self.s = state
        self.s.setdefault("tails", {})
        self.s.setdefault("returns", {})
        self.fetch, self.ctl, self.send, self.clock = fetch, ctl, send, clock

    def alert(self, tail, title, lines, urgent=False):
        t = self.s["tails"].get(tail, {})
        body = list(lines)
        if isinstance(t.get("lat"), (int, float)):
            body.append(f"Last position: https://www.google.com/maps?q={t['lat']:.5f},{t['lon']:.5f}")
        if t.get("hex"):
            body.append(f"Live track: https://globe.adsb.lol/?icao={t['hex']}")
        if CFG.get("board_url"):
            body.append(f"FRO board: {CFG['board_url']}")
        body.append(f"\nSent {hhmm(self.clock())} by the CAP FRO flight monitor.")
        self.send(f"{'URGENT: ' if urgent else ''}{title}", "\n".join(body), urgent)

    def apply_ctl(self):
        for ev in self.ctl(self.s.get("ctl_since")):
            self.s["ctl_since"] = ev.get("id")
            try:
                m = json.loads(ev.get("message", ""))
            except ValueError:
                continue
            tail = str(m.get("tail", "")).upper()
            if tail not in CFG["tails"]:
                continue
            if m.get("t") == "ret":
                at = m.get("at")
                if isinstance(at, (int, float)) and at > 0:
                    self.s["returns"][tail] = int(at)
                else:
                    self.s["returns"].pop(tail, None)
                self.s["tails"].setdefault(tail, {}).pop("overdue_at", None)
                self.s["tails"][tail].pop("overdue_n", None)
                print(f"  {tail} return time -> {at}")
            elif m.get("t") == "ack":
                t = self.s["tails"].setdefault(tail, {})
                if t.get("status") in ("lost", "landed"):
                    t["status"] = "off"
                    print(f"  {tail} confirmed down safe by FRO")

    def check_tail(self, tail):
        now = self.clock()
        t = self.s["tails"].setdefault(tail, {})
        ok, ac = self.fetch(tail)
        if not ok:
            return False
        prev = t.get("status")
        ret = self.s["returns"].get(tail)
        if ac and isinstance(ac.get("seen"), (int, float)) and ac["seen"] * 1000 < QUIET_MS:
            nxt = phase(ac)
            if ac.get("alt_baro") is None and ac.get("gs") is None and prev:
                # A signal with no altitude or speed can't show whether it's flying.
                nxt = prev
            t.update(at=now - int(ac.get("seen", 0) * 1000), hex=ac.get("hex") or t.get("hex"),
                     type=ac.get("t") or t.get("type"))
            if isinstance(ac.get("lat"), (int, float)):
                t.update(lat=ac["lat"], lon=ac["lon"])
            if isinstance(ac.get("alt_baro"), (int, float)):
                t["alt"] = ac["alt_baro"]
            if all(is_num(ac.get(k)) for k in ("lat", "lon", "alt_baro")):
                vs = ac.get("baro_rate", ac.get("geom_rate"))
                if is_num(vs):
                    t["fix"] = {"at": t["at"], "lat": ac["lat"], "lon": ac["lon"],
                                "alt": ac["alt_baro"], "vs": vs}
                else:
                    t.pop("fix", None)
            # Live fields the FRO board shows.
            t.update(live=True, alt_baro=ac.get("alt_baro"), gs=ac.get("gs"), track=ac.get("track"),
                     vs=ac.get("baro_rate", ac.get("geom_rate")), squawk=ac.get("squawk"),
                     flight=(ac.get("flight") or "").strip() or None)
            sq = ac.get("squawk")
            if sq in EMERG:
                if t.get("squawk_alerted") != sq:
                    self.alert(tail, f"{tail} squawking {sq} ({EMERG[sq]})",
                               [f"{tail} is squawking {sq}, {EMERG[sq]}.",
                                f"Altitude {ac.get('alt_baro')} ft, ground speed {round(ac.get('gs') or 0)} kt."], True)
                t["squawk_alerted"] = sq
            else:
                t.pop("squawk_alerted", None)
        else:
            t["live"] = False
            quiet = now - t["at"] if t.get("at") else float("inf")
            if prev in ("lost", "landed"):
                nxt = prev  # until it is heard again or the FRO confirms it is down safe
            elif prev == "air" and quiet >= QUIET_MS and (field := probable_landing(t)):
                nxt = "landed"
                t["field"] = field
            elif prev == "air" and quiet >= LOST_MS:
                nxt = "lost"
            elif prev == "air":
                nxt = "air"  # brief dropout: hold until the lost timer runs out
            elif prev == "ground" and quiet < 30 * 60_000:
                nxt = "ground"
            else:
                nxt = "off"

        alt = f"{t['alt']:,} ft" if isinstance(t.get("alt"), (int, float)) else "unknown altitude"
        if prev and prev != nxt:
            if nxt == "air" and prev in ("ground", "off", "landed"):
                self.alert(tail, f"{tail} is airborne",
                           [f"{tail} took off and is climbing through {alt}.",
                            f"Expected back {hhmm(ret)}." if ret and ret > now else "No return time set on the FRO board."])
            elif nxt == "ground" and prev in ("air", "lost"):
                self.alert(tail, f"{tail} landed", [f"{tail} is on the ground."
                                                   + (" (Signal regained on the ground.)" if prev == "lost" else "")])
            elif nxt == "ground" and prev == "landed":
                self.alert(tail, f"{tail} landing confirmed", [f"{tail} is on the ground. Its signal was picked up again."])
            elif nxt == "landed":
                f = t["field"]
                height = f"about {max(f['ft'], 0):,} ft above the field" if f["ft"] >= 100 else "close to field level"
                self.alert(tail, f"{tail} probably landed at {f['code']} (not confirmed)",
                           [f"{tail} was descending near {f['name']} ({f['code']}) when its signal dropped.",
                            f"Last heard at {hhmm(t['at'])}, {f['nm']} nm from the airport, {height}.",
                            "Signal usually drops at low altitude before touchdown, so this is probably a normal "
                            "landing. The monitor did not see it on the ground.",
                            "Confirm with the crew, then tap 'Confirm down safe' on the FRO board."])
            elif nxt == "air" and prev == "lost":
                self.alert(tail, f"{tail} signal regained", [f"{tail} is back on ADS-B, airborne at {alt}."])
            elif nxt == "lost":
                self.alert(tail, f"{tail} signal lost",
                           [f"No ADS-B data from {tail} for {LOST_MS // 60000}+ minutes while airborne.",
                            f"Last heard at {hhmm(t['at'])}, {alt}.",
                            "It may have landed somewhere with poor receiver coverage. Confirm with the crew.",
                            "When the aircraft is confirmed safe, tap 'Confirm down safe' on the FRO board."], True)
        t["status"] = nxt
        if nxt != "landed":
            t.pop("field", None)

        # Overdue: first alert when the return time passes, then every 15 min, at most 4 more times.
        if ret and now > ret and nxt in ("air", "lost"):
            n = t.get("overdue_n", 0)
            if n <= OVERDUE_MAX_REPEATS and (not t.get("overdue_at") or now - t["overdue_at"] >= OVERDUE_REPEAT_MS):
                late = round((now - ret) / 60000)
                self.alert(tail, f"{tail} is overdue",
                           [f"{tail} was expected back at {hhmm(ret)} and is {late} min late.",
                            f"Current status: {LABEL[nxt]}, {alt}."], True)
                t["overdue_at"], t["overdue_n"] = now, n + 1
        elif ret and now > ret and nxt == "landed" and not t.get("overdue_n"):
            # One reminder, in case the probable landing was not a landing.
            self.alert(tail, f"{tail} landing not confirmed, return time has passed",
                       [f"{tail} was expected back at {hhmm(ret)}. It probably landed at "
                        f"{(t.get('field') or {}).get('code', 'an airport')}, last heard at {hhmm(t['at'])}, "
                        "but nobody has confirmed it.",
                        "Confirm with the crew, then tap 'Confirm down safe' on the FRO board."], True)
            t["overdue_at"], t["overdue_n"] = now, 1
        return True

    def step(self):
        self.apply_ctl()
        oks = [self.check_tail(tail) for tail in CFG["tails"]]
        now = self.clock()
        self.s["checked_at"] = now
        self.s["feed_ok"] = any(oks)
        if any(oks):
            if self.s.get("feed_alerted"):
                self.send("Flight monitor: ADS-B data is back", "The monitor can reach the ADS-B feeds again.", False)
            self.s.pop("feed_down_since", None)
            self.s.pop("feed_alerted", None)
        else:
            self.s.setdefault("feed_down_since", now)
            watching = any(t.get("status") in ("air", "lost") for t in self.s["tails"].values())
            if watching and not self.s.get("feed_alerted") and now - self.s["feed_down_since"] >= FEED_DOWN_MS:
                self.send("URGENT: Flight monitor can't reach ADS-B data",
                          "The background monitor has not been able to reach any ADS-B feed for 15 minutes "
                          "while an aircraft is airborne. Alerts may be missed. Check the FRO board directly.", True)
                self.s["feed_alerted"] = True

    def airborne(self):
        return any(t.get("status") == "air" for t in self.s["tails"].values())


# ---------- state on the monitor-state branch ----------
def load_state(path):
    try:
        return json.load(open(path))
    except (OSError, ValueError):
        return {}


_last_write = [0]


def save_state(path, state, commit):
    """Write and commit when anything but checked_at changed, or every 5 minutes
    so the board can show the monitor is alive."""
    text = json.dumps(state, indent=1, sort_keys=True) + "\n"
    try:
        old = json.load(open(path))
    except (OSError, ValueError):
        old = None
    same = old is not None and {k: v for k, v in old.items() if k != "checked_at"} == \
        {k: v for k, v in state.items() if k != "checked_at"}
    if same and now_ms() - _last_write[0] < 5 * 60_000:
        return
    _last_write[0] = now_ms()
    with open(path, "w") as f:
        f.write(text)
    if commit:
        d = os.path.dirname(os.path.abspath(path))
        subprocess.run(["git", "-C", d, "add", "-A"], check=True)
        subprocess.run(["git", "-C", d, "commit", "-qm", "Update monitor state"], check=True)
        r = subprocess.run(["git", "-C", d, "push", "-q", "origin", "HEAD:monitor-state"])
        if r.returncode:
            print("  state push failed", file=sys.stderr)


def main():
    path = os.environ.get("STATE_FILE", "state.json")
    commit = os.environ.get("COMMIT") == "1"
    max_ms = int(float(os.environ.get("MAX_RUN_MIN", "50")) * 60_000)
    nonstop = os.environ.get("NONSTOP") == "1"  # keep checking every minute even when nothing is flying
    state = load_state(path)
    mon = Monitor(state)
    if os.environ.get("TEST_EMAIL") == "true":
        send_email("FRO flight monitor test",
                   "This is a test from the CAP FRO flight monitor. Email alerts are working.\n\n"
                   f"Watching: {', '.join(CFG['tails'])}\nFRO board: {CFG.get('board_url', '')}", False)
    start = now_ms()
    # Weekly heartbeat commit keeps GitHub from pausing the schedule on a quiet repo.
    if now_ms() - state.get("heartbeat", 0) > 7 * 86_400_000:
        state["heartbeat"] = now_ms()
    while True:
        mon.step()
        summary = ", ".join(f"{k} {v.get('status')}" for k, v in state["tails"].items())
        print(f"{datetime.now(TZ):%H:%M:%S} {summary}")
        save_state(path, state, commit)
        if (not nonstop and not mon.airborne()) or now_ms() - start > max_ms:
            break
        time.sleep(60)


if __name__ == "__main__":
    main()
