#!/usr/bin/env python3
"""Pulls Luna's Twitch schedule and writes it into index.html between the SCHEDULE markers.

With TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET set (GitHub Actions secrets), it uses the
official Twitch API, which knows about cancelled streams. Without them, or if the API fails,
it falls back to the public iCalendar feed plus scripts/cancelled.txt.
Usage: update_schedule.py [index.html] [optional local .ics file for testing]"""
import html, json, os, re, sys, urllib.parse, urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

BROADCASTER_ID = "58639673"
ICS_URL = f"https://api.twitch.tv/helix/schedule/icalendar?broadcaster_id={BROADCASTER_ID}"
BERLIN = ZoneInfo("Europe/Berlin")
DAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
DAY_NAMES = ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"]
START, END = "<!-- SCHEDULE:START -->", "<!-- SCHEDULE:END -->"
# Twitch's iCal feed leaves out cancelled ("skipped") segments, so they are listed by hand
# in scripts/cancelled.txt, one date per line (YYYY-MM-DD), # starts a comment.
CANCELLED_FILE = __import__("os").path.join(__import__("os").path.dirname(__file__), "cancelled.txt")


def load_cancelled():
    try:
        lines = open(CANCELLED_FILE, encoding="utf-8").read().splitlines()
    except FileNotFoundError:
        return set()
    return {l.split("#")[0].strip() for l in lines if l.split("#")[0].strip()}


CANCELLED = load_cancelled()


def unfold(text):
    return re.sub(r"\r?\n[ \t]", "", text).splitlines()


def unescape(v):
    return v.replace("\\n", " ").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")


def parse_dt(key, value):
    m = re.search(r"TZID=/?([^;:]+)", key)
    tz = ZoneInfo(m.group(1)) if m else BERLIN
    if value.endswith("Z"):
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=ZoneInfo("UTC")).astimezone(BERLIN)
    fmt = "%Y%m%dT%H%M%S" if "T" in value else "%Y%m%d"
    return datetime.strptime(value, fmt).replace(tzinfo=tz).astimezone(BERLIN)


def parse(ics):
    events, cur = [], None
    for line in unfold(ics):
        if line == "BEGIN:VEVENT":
            cur = {}
        elif line == "END:VEVENT" and cur is not None:
            events.append(cur)
            cur = None
        elif cur is not None and ":" in line:
            key, value = line.split(":", 1)
            name = key.split(";")[0]
            if name in ("DTSTART", "DTEND"):
                cur[name] = parse_dt(key, value)
            elif name == "SUMMARY":
                cur["SUMMARY"] = unescape(value).strip()
            elif name == "RRULE":
                cur["RRULE"] = dict(p.split("=", 1) for p in value.split(";") if "=" in p)
    return [e for e in events if "DTSTART" in e]


def hour(dt):
    h = dt.hour % 12 or 12
    return f"{h}:{dt.minute:02d}" if dt.minute else f"{h}"


def time_range(start, end):
    ampm = lambda d: "AM" if d.hour < 12 else "PM"
    if end is None:
        return f"{hour(start)} {ampm(start)}"
    if ampm(start) == ampm(end):
        return f"{hour(start)}–{hour(end)} {ampm(end)}"
    return f"{hour(start)} {ampm(start)}–{hour(end)} {ampm(end)}"


def split_title(summary):
    parts = re.split(r"\s+[—–·|\-\u2600-\u27BF\U0001F300-\U0001FAFF]\uFE0F?\s+|\s*[|·—–]\s*", summary, maxsplit=1)
    return (parts[0].strip(), parts[1].strip()) if len(parts) == 2 and parts[1].strip() else (summary, "")


def next_occurrence(ev, now):
    start = ev["DTSTART"]
    rule = ev.get("RRULE")
    if not rule:
        if start.date().isoformat() in CANCELLED:
            return None
        return start if start >= now - timedelta(hours=3) else None
    if rule.get("FREQ") != "WEEKLY":
        return None
    until = rule.get("UNTIL")
    weekdays = [DAYS[d[-2:]] for d in rule.get("BYDAY", "").split(",") if d[-2:] in DAYS] or [start.weekday()]
    interval = int(rule.get("INTERVAL", "1"))
    best = None
    for wd in weekdays:
        cand = start + timedelta(days=(wd - start.weekday()) % 7)
        while cand < now - timedelta(hours=3) or cand.date().isoformat() in CANCELLED:
            cand += timedelta(weeks=interval)
        if until and cand > parse_dt("", until):
            continue
        best = cand if best is None or cand < best else best
    return best


def render(events, now):
    cards = []
    for ev in events:
        nxt = next_occurrence(ev, now)
        if nxt is None:
            continue
        dur = (ev["DTEND"] - ev["DTSTART"]) if "DTEND" in ev else None
        end = nxt + dur if dur else None
        title, sub = split_title(ev.get("SUMMARY", "Stream"))
        tz = nxt.tzname()
        if ev.get("RRULE"):
            when = f"{DAY_NAMES[nxt.weekday()]} · {time_range(nxt, end)} {tz}"
            note = f"Next: {nxt.strftime('%a, %b')} {nxt.day}"
        else:
            if nxt > now + timedelta(days=21):
                continue
            when = f"{nxt.strftime('%a').upper()}, {nxt.strftime('%b').upper()} {nxt.day} · {time_range(nxt, end)} {tz}"
            note = "One-off stream"
        cards.append((nxt, f'<div class="card"><div class="when">{html.escape(when)}</div>'
                           f'<h3>{html.escape(title)}</h3>'
                           + (f'<p class="muted">{html.escape(sub)}</p>' if sub else "")
                           + f'<p class="muted small">{html.escape(note)}</p></div>'))
    if not cards:
        return ('<div class="card"><h3>No streams scheduled right now</h3><p class="muted">'
                'Follow on Twitch or join the Discord to get notified when the Moonroom opens.</p></div>')
    cards.sort(key=lambda c: c[0])
    return "\n    ".join(c[1] for c in cards)


def helix_events():
    """Returns events from the Twitch API, or None if no credentials are set."""
    cid, secret = os.environ.get("TWITCH_CLIENT_ID"), os.environ.get("TWITCH_CLIENT_SECRET")
    if not cid or not secret:
        return None
    body = urllib.parse.urlencode({"client_id": cid, "client_secret": secret,
                                   "grant_type": "client_credentials"}).encode()
    token = json.load(urllib.request.urlopen(
        urllib.request.Request("https://id.twitch.tv/oauth2/token", data=body), timeout=30))["access_token"]
    req = urllib.request.Request(
        f"https://api.twitch.tv/helix/schedule?broadcaster_id={BROADCASTER_ID}&first=25",
        headers={"Client-ID": cid, "Authorization": f"Bearer {token}"})
    try:
        data = json.load(urllib.request.urlopen(req, timeout=30))["data"]
    except urllib.error.HTTPError as e:
        if e.code == 404:  # no schedule at all
            return []
        raise
    vac = data.get("vacation") or {}
    vac_start = datetime.fromisoformat(vac["start_time"].replace("Z", "+00:00")) if vac else None
    vac_end = datetime.fromisoformat(vac["end_time"].replace("Z", "+00:00")) if vac else None
    events, seen = [], set()
    for seg in data.get("segments") or []:
        start = datetime.fromisoformat(seg["start_time"].replace("Z", "+00:00")).astimezone(BERLIN)
        end = datetime.fromisoformat(seg["end_time"].replace("Z", "+00:00")).astimezone(BERLIN) if seg.get("end_time") else None
        if seg.get("canceled_until") or (vac_start and vac_start <= start <= vac_end):
            CANCELLED.add(start.date().isoformat())
            continue
        ev = {"DTSTART": start, "SUMMARY": seg.get("title") or "Stream"}
        if end:
            ev["DTEND"] = end
        if seg.get("is_recurring"):
            key = (start.weekday(), start.time(), ev["SUMMARY"])
            if key in seen:  # only the next occurrence of each weekly slot
                continue
            seen.add(key)
            ev["RRULE"] = {"FREQ": "WEEKLY"}
        events.append(ev)
    return events


def main():
    page = sys.argv[1] if len(sys.argv) > 1 else "index.html"
    events = None
    if len(sys.argv) > 2:
        events = parse(open(sys.argv[2], encoding="utf-8").read())
    else:
        try:
            events = helix_events()
            if events is not None:
                print(f"Twitch API: {len(events)} upcoming slots")
        except Exception as e:  # keep the site updating via iCal if the API has a bad day
            print(f"Twitch API failed ({e}), using iCal feed")
        if events is None:
            req = urllib.request.Request(ICS_URL, headers={"User-Agent": "moonroom-website-schedule/1.0"})
            events = parse(urllib.request.urlopen(req, timeout=30).read().decode("utf-8"))
    block = render(events, datetime.now(BERLIN))
    src = open(page, encoding="utf-8").read()
    if src.count(START) != 1 or src.count(END) != 1:
        sys.exit("schedule markers missing")
    new = re.sub(re.escape(START) + r".*?" + re.escape(END), lambda m: f"{START}\n    {block}\n    {END}", src, flags=re.S)
    if new != src:
        open(page, "w", encoding="utf-8").write(new)
        print("schedule updated")
    else:
        print("schedule unchanged")


if __name__ == "__main__":
    main()
