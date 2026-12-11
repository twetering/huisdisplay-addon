"""Data sources. Each fetcher is cached for a sensible time, and returns plain
dicts/lists so pages and the assistant can both use them. Failures return
None (pages show a quiet placeholder rather than crashing)."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass
from zoneinfo import ZoneInfo

import httpx

from .config import settings

log = logging.getLogger("hub.sources")
TZ = ZoneInfo(settings.tz)
_client = httpx.AsyncClient(timeout=15, headers={"User-Agent": "huisdisplay/0.1"})
_cache: dict[str, tuple[float, object]] = {}
_locks: dict[str, asyncio.Lock] = {}
health: dict[str, dict] = {}  # per source: last fetch ok?, when, error


_now_override: ContextVar[dt.datetime | None] = ContextVar("now_override", default=None)


def real_now() -> dt.datetime:
    return dt.datetime.now(TZ)


def now() -> dt.datetime:
    """Current time; previews can pretend it's another time of day (set_now)."""
    return _now_override.get() or real_now()


def set_now(t: dt.datetime | None) -> None:
    _now_override.set(t)


# Until when a caller may wait for a source that has no usable value yet (monotonic
# time). Page renders set a deadline ~2.5 s ahead (render_for), shared by every source
# on that page, so a slow website never blocks the display; without a deadline (the
# assistant) a fetch may take up to 30 s.
deadline: ContextVar[float | None] = ContextVar("deadline", default=None)
_tasks: dict[str, asyncio.Task] = {}


async def _refresh(key: str, fn):
    try:
        val = await fn()
    except Exception as e:  # keep serving stale data on errors
        log.warning("%s failed: %s", key, e)
        health[key] = {"ok": False, "t": time.time(), "error": str(e)[:160]}
        return None
    _cache[key] = (time.time(), val)
    health[key] = {"ok": True, "t": time.time(), "error": ""}
    return val


def _start(key: str, fn) -> asyncio.Task:
    t = _tasks.get(key)
    if t is None or t.done():
        t = _tasks[key] = asyncio.create_task(_refresh(key, fn))
    return t


async def cached(key: str, ttl: float, fn):
    """Stale-while-revalidate: a fresh value returns at once; a stale one also returns
    at once while a single background task refreshes it. A value that was never fetched,
    or was invalidated (after a change or the OK button), is waited for until the
    deadline; past it the old value (or None) is returned and the fetch carries on."""
    hit = _cache.get(key)
    if hit and hit[0] > 0:
        if time.time() - hit[0] >= ttl:
            _start(key, fn)
        return hit[1]
    task = _start(key, fn)
    dl = deadline.get()
    wait = 30.0 if dl is None else max(0.05, dl - time.monotonic())
    try:
        return await asyncio.wait_for(asyncio.shield(task), wait)
    except asyncio.TimeoutError:
        log.info("%s not ready in time, page uses %s", key, "the old value" if hit else "a placeholder")
        return hit[1] if hit else None


def peek(key: str):
    """Last cached value without fetching (for sync code like the page order)."""
    hit = _cache.get(key)
    return hit[1] if hit else None


def invalidate(prefix: str) -> None:
    """Mark values stale: the next read returns them and refreshes in the background."""
    for k in list(_cache):
        if k.startswith(prefix):
            _cache[k] = (0.0, _cache[k][1])


# ------------------------------------------------------------------ Home Assistant
def _ha_headers():
    return {"Authorization": f"Bearer {settings.ha_token}", "Content-Type": "application/json"}


async def ha_states() -> dict[str, dict]:
    async def f():
        r = await _client.get(f"{settings.ha_url}/api/states", headers=_ha_headers())
        r.raise_for_status()
        return {e["entity_id"]: e for e in r.json()}
    return await cached("ha:states", 20, f) or {}


async def ha_call(domain: str, service: str, data: dict, return_response: bool = False):
    url = f"{settings.ha_url}/api/services/{domain}/{service}"
    if return_response:
        url += "?return_response"
    r = await _client.post(url, headers=_ha_headers(), json=data)
    r.raise_for_status()
    if not return_response:  # a write: re-read states and lists next time
        invalidate("ha:states")
        invalidate("ha:shopping")
        invalidate("ha:reminders")
    return r.json()


async def todo_items(entity: str) -> list[dict]:
    res = await ha_call("todo", "get_items", {"entity_id": entity, "status": "needs_action"}, True)
    return res["service_response"][entity]["items"]


def _parse_due(v) -> dt.datetime | None:
    if not v:
        return None
    try:
        if len(v) == 10:
            return dt.datetime.combine(dt.date.fromisoformat(v), dt.time(0), TZ)
        return dt.datetime.fromisoformat(v).astimezone(TZ)
    except ValueError:
        return None


async def reminders() -> list[dict]:
    """Open items on the household to-do list: {uid, summary, due (datetime|None), timed}."""
    async def f():
        out = []
        for it in await todo_items(settings.reminders_list):
            due = it.get("due")
            out.append({"uid": it.get("uid"), "summary": it.get("summary", ""), "due": _parse_due(due),
                        "timed": bool(due and len(due) > 10), "description": it.get("description", "")})
        return sorted(out, key=lambda r: (r["due"] is None, r["due"] or now()))
    return await cached("ha:reminders", 60, f) or []


async def packages() -> list[dict]:
    """Parcels on their way, from the PostNL integration (HACS: arjenbos/ha-postnl).

    Its sensors carry 'enroute'/'delivered' lists; the 'distribution' one is for
    parcels you send, so it's skipped."""
    states = await ha_states()
    out = []
    for eid, e in states.items():
        a = e.get("attributes", {})
        if not eid.startswith("sensor.") or not isinstance(a.get("enroute"), list) or eid.endswith("distribution"):
            continue
        for p in a["enroute"]:
            start = _parse_due(p.get("expected_from") or p.get("planned_from") or p.get("expected_datetime") or p.get("planned_date"))
            end = _parse_due(p.get("expected_to") or p.get("planned_to"))
            out.append({"carrier": "PostNL", "name": p.get("name", ""), "status": p.get("status_message", ""),
                        "start": start, "end": end, "delivered": False})
        today = now().date()
        for p in a.get("delivered") or []:
            d = _parse_due(p.get("delivery_date"))
            if d and d.date() == today:
                out.append({"carrier": "PostNL", "name": p.get("name", ""), "status": "bezorgd",
                            "start": d, "end": None, "delivered": True})
    return sorted(out, key=lambda p: p["start"] or now() + dt.timedelta(days=30))


async def shopping() -> list[str]:
    async def f():
        res = await ha_call("todo", "get_items", {"entity_id": settings.shopping_list, "status": "needs_action"}, True)
        return [i["summary"] for i in res["service_response"][settings.shopping_list]["items"]]
    return await cached("ha:shopping", 60, f) or []


async def ha_forecast(kind: str = "hourly") -> list[dict]:
    async def f():
        res = await ha_call("weather", "get_forecasts", {"entity_id": settings.weather_entity, "type": kind}, True)
        return res["service_response"][settings.weather_entity]["forecast"]
    return await cached(f"ha:forecast:{kind}", 900, f) or []


def state_val(states: dict, eid: str, default=None):
    e = states.get(eid)
    if not e or e["state"] in ("unknown", "unavailable"):
        return default
    return e["state"]


async def home_location() -> tuple[float, float]:
    """LAT/LON from the settings, else the home location configured in Home Assistant."""
    if settings.lat is not None and settings.lon is not None:
        return settings.lat, settings.lon

    async def f():
        r = await _client.get(f"{settings.ha_url}/api/config", headers=_ha_headers())
        r.raise_for_status()
        j = r.json()
        return j["latitude"], j["longitude"]
    return await cached("ha:location", 86400, f) or (52.09, 5.12)


# ------------------------------------------------------------------ Buienradar
@dataclass
class RainPoint:
    time: dt.datetime
    mm: float  # mm/h


async def rain() -> list[RainPoint]:
    """Precipitation forecast for the next 2 hours in 5-minute steps."""
    async def f():
        lat, lon = await home_location()
        r = await _client.get("https://gpsgadget.buienradar.nl/data/raintext",
                              params={"lat": f"{lat:.2f}", "lon": f"{lon:.2f}"})
        r.raise_for_status()
        pts = []
        base = real_now()
        for line in r.text.strip().splitlines():
            v, hhmm = line.split("|")
            h, m = map(int, hhmm.strip().split(":"))
            t = base.replace(hour=h, minute=m, second=0, microsecond=0)
            if t < base - dt.timedelta(hours=1):
                t += dt.timedelta(days=1)
            v = int(v)
            mm = 10 ** ((v - 109) / 32) if v > 0 else 0.0
            pts.append(RainPoint(t, round(mm, 2)))
        return pts
    return await cached("rain", 300, f) or []


def rain_summary(pts: list[RainPoint]) -> dict:
    """Headline like 'Regen 13:10–13:55' or 'Droog tot 11:30'."""
    if not pts:
        return {"headline": "Geen buiendata", "rain": False}
    wet = [p for p in pts if p.mm >= 0.1]
    if not wet:
        return {"headline": "Droog, komende 2 uur", "short": "Droog", "rain": False}
    start = wet[0].time
    end = start
    for p in pts[pts.index(wet[0]):]:
        if p.mm < 0.1:
            break
        end = p.time
    peak = max(p.mm for p in wet)
    kind = "Lichte regen" if peak < 1 else ("Regen" if peak < 4 else "Flinke buien")
    if start <= now() + dt.timedelta(minutes=5):
        head = f"{kind} tot {end:%H:%M}" if end < pts[-1].time else f"{kind}, aanhoudend"
    else:
        head = f"{kind} {start:%H:%M}–{end:%H:%M}"
    return {"headline": head, "short": f"{kind.split()[0] if kind != 'Regen' else 'Regen'} {start:%H:%M}", "rain": True,
            "start": start, "end": end, "peak": peak}


# ------------------------------------------------------------------ NS
async def trains() -> dict | None:
    if not settings.ns_api_key:
        return {"error": "Geen NS API-key ingesteld"}
    if not settings.ns_station:
        return {"error": "Geen vertrekstation ingesteld"}

    async def f():
        r = await _client.get("https://gateway.apiportal.ns.nl/reisinformatie-api/api/v2/departures",
                              params={"station": settings.ns_station, "maxJourneys": 25},
                              headers={"Ocp-Apim-Subscription-Key": settings.ns_api_key})
        r.raise_for_status()
        out = []
        for d in r.json()["payload"]["departures"]:
            route = [s.get("mediumName", "") for s in d.get("routeStations", [])]
            # NS lists only a few stations along the way, so match direction OR any via-station.
            toward = [t.strip().lower() for t in settings.ns_toward.split(",") if t.strip()]
            hay = [d.get("direction", "").lower()] + [s.lower() for s in route]
            if toward and not any(t in h for t in toward for h in hay):
                continue
            planned = dt.datetime.fromisoformat(d["plannedDateTime"]).astimezone(TZ)
            actual = dt.datetime.fromisoformat(d.get("actualDateTime", d["plannedDateTime"])).astimezone(TZ)
            out.append({
                "planned": planned, "actual": actual,
                "delay": max(0, round((actual - planned).total_seconds() / 60)),
                "track": d.get("actualTrack") or d.get("plannedTrack", ""),
                "track_changed": bool(d.get("actualTrack") and d.get("actualTrack") != d.get("plannedTrack")),
                "direction": d.get("direction", ""),
                "type": d.get("product", {}).get("longCategoryName", d.get("trainCategory", "")),
                "cancelled": bool(d.get("cancelled")),
                "messages": [m.get("message", "") for m in d.get("messages", []) if m.get("message")],
            })
        dis = []
        try:
            r2 = await _client.get("https://gateway.apiportal.ns.nl/reisinformatie-api/api/v3/disruptions/station/" + settings.ns_station,
                                   headers={"Ocp-Apim-Subscription-Key": settings.ns_api_key})
            if r2.status_code == 200:
                for x in r2.json():
                    dis.append(x.get("title") or x.get("titleSections", [[{}]])[0][0].get("value", ""))
        except Exception:
            pass
        return {"departures": out, "disruptions": [d for d in dis if d]}
    return await cached("trains", 60, f)


# ------------------------------------------------------------------ Afval
WASTE_NAMES = {
    "gft": "GFT", "restafval": "Restafval", "papier": "Papier", "pmd": "PMD",
    "takken": "Snoeiafval", "milieubus": "Milieubus", "kerstbomen": "Kerstbomen",
}


async def waste() -> list[dict]:
    if not (settings.postcode and settings.housenumber):
        return []

    async def f():
        r = await _client.get("https://api.mijnafvalwijzer.nl/webservices/appsinput/", params={
            "apikey": "5ef443e778f41c4f75c69459eea6e6ae0c2d92de729aa0fc61653815fbd6a8ca",
            "method": "postcodecheck", "postcode": settings.postcode, "street": "",
            "huisnummer": settings.housenumber, "toevoeging": "", "app_name": "afvalwijzer",
            "platform": "web", "afvaldata": real_now().date().isoformat(), "langs": "nl"})
        r.raise_for_status()
        d = r.json()
        items = d["ophaaldagen"]["data"] + d.get("ophaaldagenNext", {}).get("data", [])
        today = real_now().date()
        out = []
        for x in items:
            day = dt.date.fromisoformat(x["date"])
            if day >= today and x["type"] in WASTE_NAMES:
                out.append({"date": day, "type": x["type"], "name": WASTE_NAMES[x["type"]]})
        return sorted(out, key=lambda x: x["date"])
    return await cached("waste", 6 * 3600, f) or []


# ------------------------------------------------------------------ Agenda
def _parse_ics(blobs: list[bytes], start: dt.datetime, end: dt.datetime) -> list[dict]:
    """Expand events (pure Python, slow on big calendars: runs in a worker thread)."""
    import icalendar
    import recurring_ical_events
    events = []
    for blob in blobs:
        cal = icalendar.Calendar.from_ical(blob)
        for ev in recurring_ical_events.of(cal).between(start, end):
            s = ev.get("DTSTART").dt
            e = ev.get("DTEND").dt if ev.get("DTEND") else s
            allday = not isinstance(s, dt.datetime)
            if allday:
                s = dt.datetime.combine(s, dt.time(0), TZ)
                e = dt.datetime.combine(e, dt.time(0), TZ)
            else:
                s, e = s.astimezone(TZ), e.astimezone(TZ)
            events.append({"title": str(ev.get("SUMMARY", "")), "start": s, "end": e,
                           "allday": allday, "location": str(ev.get("LOCATION", "") or "")})
    return sorted(events, key=lambda x: (x["start"], not x["allday"]))


CAL_DAYS = 31  # always fetch this far ahead (the assistant may ask for weeks); callers filter


async def calendar(days: int = 7) -> list[dict]:
    if not settings.gcal_ics:
        return []

    async def f():
        start = real_now().replace(hour=0, minute=0, second=0, microsecond=0)
        blobs = []
        for url in settings.gcal_ics:
            r = await _client.get(url)
            r.raise_for_status()
            blobs.append(r.content)
        return await asyncio.to_thread(_parse_ics, blobs, start, start + dt.timedelta(days=CAL_DAYS))
    events = await cached("calendar", 600, f) or []
    until = real_now().replace(hour=0, minute=0, second=0, microsecond=0) + dt.timedelta(days=days)
    return [e for e in events if e["start"] < until]


# ------------------------------------------------------------------ Stock prices
def stock_list() -> list[tuple[str, str]]:
    """Configured stocks as (name, Yahoo symbol); a bare symbol is its own name."""
    out = []
    for part in settings.stocks.split(","):
        if part.strip():
            name, _, sym = part.partition("|")
            out.append((name.strip(), (sym or name).strip().upper()))
    return out


async def stocks() -> list[dict]:
    """Price, day change and the last month of closes per stock (Yahoo Finance, 15 min delay)."""
    lst = stock_list()
    if not lst:
        return []

    async def one(name: str, sym: str) -> dict | None:
        try:
            r = await _client.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}",
                                  params={"range": "1mo", "interval": "1d"}, headers={"User-Agent": "Mozilla/5.0"})
            r.raise_for_status()
            res = r.json()["chart"]["result"][0]
            m = res["meta"]
            closes = [c for c in res["indicators"]["quote"][0]["close"] if c is not None]
            price = m["regularMarketPrice"]
            chg = m.get("regularMarketChangePercent")
            if chg is None and len(closes) > 1:
                chg = (price / closes[-2] - 1) * 100
            return {"name": name, "symbol": sym, "price": price, "currency": m.get("currency", ""),
                    "change_pct": chg or 0.0, "month_pct": (price / closes[0] - 1) * 100 if closes else 0.0,
                    "closes": closes, "when": dt.datetime.fromtimestamp(m.get("regularMarketTime", 0), TZ)}
        except Exception as e:
            log.warning("stock %s: %s", sym, e)
            return None

    async def f():
        got = await asyncio.gather(*(one(n, s) for n, s in lst))
        if not any(got):
            raise RuntimeError("geen koersen opgehaald")
        return [g for g in got if g]
    return await cached("stocks", 900, f) or []


# ------------------------------------------------------------------ Pokémon of the day
async def pokemon_of_the_day() -> dict | None:
    """A different Pokémon every day (PokeAPI), with its picture dithered to 1 bit."""
    async def f():
        import hashlib
        import io

        from PIL import Image
        day = real_now().date().isoformat()
        pid = int(hashlib.sha1(day.encode()).hexdigest(), 16) % 1025 + 1
        p = (await _client.get(f"https://pokeapi.co/api/v2/pokemon/{pid}")).json()
        sp = (await _client.get(f"https://pokeapi.co/api/v2/pokemon-species/{pid}")).json()
        art = p["sprites"]["other"]["official-artwork"]["front_default"] or p["sprites"]["front_default"]
        img = Image.open(io.BytesIO((await _client.get(art)).content)).convert("RGBA")
        bg = Image.new("RGBA", img.size, "white")
        bg.alpha_composite(img)
        gray = bg.convert("L")
        flavor = next((x["flavor_text"] for x in reversed(sp.get("flavor_text_entries", []))
                       if x["language"]["name"] == "en"), "")
        return {"id": pid, "name": next((n["name"] for n in sp["names"] if n["language"]["name"] == "en"), p["name"]),
                "types": [t["type"]["name"] for t in p["types"]], "height_m": p["height"] / 10,
                "weight_kg": p["weight"] / 10, "genus": next((g["genus"] for g in sp.get("genera", [])
                                                              if g["language"]["name"] == "en"), ""),
                "flavor_en": " ".join(flavor.split()), "image": gray, "legendary": sp.get("is_legendary", False)}
    return await cached("pokemon", 6 * 3600, f)


# ------------------------------------------------------------------ School holidays
def _region() -> str:
    from .moments import conf
    return conf().get("region") or settings.school_region


def _team() -> str:
    from .moments import conf
    return conf().get("team") or settings.football_team


async def school_holidays() -> list[tuple[dt.date, dt.date, str]]:
    """(first day, last day, name) of the school holidays in your region (Rijksoverheid
    open data), this school year and the next."""
    async def f():
        today = real_now().date()
        y = today.year if today.month >= 8 else today.year - 1
        out = []
        for sy in (f"{y}-{y + 1}", f"{y + 1}-{y + 2}"):
            r = await _client.get(f"https://opendata.rijksoverheid.nl/v1/infotypes/schoolholidays/schoolyear/{sy}",
                                  params={"output": "json"})
            if r.status_code == 404:
                continue
            r.raise_for_status()
            for v in r.json()["content"][0]["vacations"]:
                for reg in v["regions"]:
                    if reg["region"].strip() in (_region(), "heel Nederland"):
                        s = dt.datetime.fromisoformat(reg["startdate"].replace("Z", "+00:00")).astimezone(TZ).date()
                        e = dt.datetime.fromisoformat(reg["enddate"].replace("Z", "+00:00")).astimezone(TZ).date()
                        out.append((s, e, v["type"].strip()))
        if not out:
            raise RuntimeError("geen schoolvakanties gevonden")
        return out
    return await cached(f"schoolvakanties:{_region()}", 24 * 3600, f) or []


def _easter(y: int) -> dt.date:
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return dt.date(y, month, day + 1)


def public_holiday(d: dt.date) -> str | None:
    """Dutch public holidays on which schools are closed."""
    e = _easter(d.year)
    koningsdag = dt.date(d.year, 4, 27)
    if koningsdag.weekday() == 6:
        koningsdag -= dt.timedelta(days=1)
    days = {dt.date(d.year, 1, 1): "Nieuwjaarsdag", e - dt.timedelta(days=2): "Goede Vrijdag",
            e + dt.timedelta(days=1): "Tweede Paasdag", koningsdag: "Koningsdag",
            e + dt.timedelta(days=39): "Hemelvaartsdag", e + dt.timedelta(days=50): "Tweede Pinksterdag",
            dt.date(d.year, 12, 25): "Kerstmis", dt.date(d.year, 12, 26): "Tweede Kerstdag"}
    if d.year % 5 == 0:
        days[dt.date(d.year, 5, 5)] = "Bevrijdingsdag"
    return days.get(d)


async def school_day(d: dt.date) -> tuple[bool, str]:
    """(is there school?, why not). Weekends, public holidays, school holidays, and
    all-day agenda items with 'studiedag' or 'vrij' in the title count as no school."""
    if d.weekday() >= 5:
        return False, "weekend"
    if (h := public_holiday(d)):
        return False, h
    for s, e, name in await school_holidays():
        if s <= d <= e:
            return False, name
    for ev in await calendar(CAL_DAYS):
        if ev["allday"] and ev["start"].date() <= d < max(ev["end"].date(), ev["start"].date() + dt.timedelta(days=1)):
            t = ev["title"].lower()
            if "studiedag" in t or "schoolvrij" in t or t.startswith("vrij"):
                return False, ev["title"]
    return True, ""


# ------------------------------------------------------------------ Football (ESPN's public scoreboard)
FOOTBALL_LEAGUES = ("ned.1", "ned.cup", "uefa.champions", "uefa.europa", "uefa.europa.conf")


def _match(ev: dict, team: str) -> dict | None:
    c = ev["competitions"][0]
    teams = {x["homeAway"]: x for x in c["competitors"]}
    ours = next((x for x in c["competitors"] if team.lower() in x["team"]["displayName"].lower()), None)
    if not ours or len(teams) != 2:
        return None
    other = next(x for x in c["competitors"] if x is not ours)
    goals = []
    for k in c.get("details", []):
        if k.get("scoringPlay"):
            who = (k.get("athletesInvolved") or [{}])[0].get("displayName", "")
            goals.append({"minute": (k.get("clock") or {}).get("displayValue", ""), "player": who,
                          "ours": k.get("team", {}).get("id") == ours["team"]["id"],
                          "penalty": k.get("penaltyKick", False), "own_goal": k.get("ownGoal", False)})
    st = c["status"]["type"]
    return {"id": ev["id"], "start": dt.datetime.fromisoformat(ev["date"].replace("Z", "+00:00")).astimezone(TZ),
            "home": teams["home"]["team"]["shortDisplayName"], "away": teams["away"]["team"]["shortDisplayName"],
            "home_score": int(teams["home"].get("score") or 0), "away_score": int(teams["away"].get("score") or 0),
            "we_home": ours is teams["home"], "us": ours["team"]["shortDisplayName"],
            "them": other["team"]["shortDisplayName"],
            "venue": (c.get("venue") or {}).get("address", {}).get("city", ""),
            "state": st.get("state", ""),  # pre / in / post
            "clock": c["status"].get("displayClock", ""), "goals": goals}


async def football_today(live: bool = False) -> dict | None:
    """Today's match of your team (FOOTBALL_TEAM) in the Eredivisie, cup or Europe, or None."""
    team = _team()
    if not team:
        return None

    async def f():
        day = real_now().strftime("%Y%m%d")

        async def one(lg):
            r = await _client.get(f"https://site.api.espn.com/apis/site/v2/sports/soccer/{lg}/scoreboard",
                                  params={"dates": day})
            r.raise_for_status()
            return r.json().get("events", [])
        for evs in await asyncio.gather(*(one(lg) for lg in FOOTBALL_LEAGUES), return_exceptions=True):
            if isinstance(evs, Exception):
                continue
            for ev in evs:
                if (m := _match(ev, team)):
                    return m
        return {}
    return await cached(f"football:{team}", 50 if live else 1800, f) or None


# ------------------------------------------------------------------ keep everything warm
async def warm(mode: str) -> None:
    """Called every minute in the background. Each call only fetches when its cache is
    stale (and then in the background), so pages always find data ready."""
    from . import art, fun, strava
    jobs = [ha_states(), reminders(), shopping(), ha_forecast("hourly"), ha_forecast("daily"), rain(),
            waste(), calendar(), pokemon_of_the_day(), art.today(real_now().date())]
    if stock_list():
        jobs.append(stocks())
    if strava.connected():
        jobs.append(strava.summary())
    if mode in ("ochtend", "dag") or settings.announce_delays:
        jobs.append(trains())
    for r in await asyncio.gather(*jobs, return_exceptions=True):
        if isinstance(r, Exception):
            log.warning("warm: %s", r)
    if (pk := peek("pokemon")):
        try:
            await fun.pokemon_fact(pk)
        except Exception as e:
            log.warning("warm pokemon fact: %s", e)
