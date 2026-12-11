"""Audio moments: little radio items that the display plays at set times or when
something happens, each with a recognisable tune of its own.

Configure them with MOMENTS, a comma-separated list. A timed moment is
`name|HH:MM|days`; an event moment is just its name:

  ochtend|08:00|werkdagen, school|08:15|schooldagen, filmpje|16:30, schermtijd|17:30,
  bedtijd|19:15, afval|19:30, beursflits|17:45|werkdagen, bui, voetbal

days: dagelijks (default), werkdagen, weekend, schooldagen (weekdays without school
holidays, public holidays or an all-day 'studiedag'/'vrij' in the agenda), or day
names like `ma wo vr`. Every moment can also be played on request: from the panel,
or from Home Assistant with hassio.addon_stdin {"moment": "eten"}.

What stays the same and what changes:
  - The tune is fixed per moment (Pavlov: 'ster' means shoes on). Your own WAV per
    tune can replace ours (sounds.py).
  - The kids' moments use a fixed core sentence, with today's data around it
    (weather → which coat, agenda → gym bag, countdowns, dinner), and a few
    alternative phrasings picked per day. Recognisable, never quite the same.
  - The 'radio' items (ochtendbericht, afval in Langs de lijn-style, beursflits)
    are written fresh by Claude from today's facts, with a template as fallback.

Timed moments are built a few minutes ahead (Claude + TTS) and handed to each
display on its first request after the time; battery displays wake for them.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

import numpy as np

from . import audio, fun
from . import sounds as snd
from . import sources as src
from .config import settings

log = logging.getLogger("hub.moments")
STATE = settings.data_dir / "moments.json"
PREP = dt.timedelta(minutes=3)    # build this long before the moment
LATE = dt.timedelta(minutes=10)   # still play it this long after (display asleep, hub restart)
DAYNAMES = ["maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag"]
SHORT = {"ma": 0, "di": 1, "wo": 2, "do": 3, "vr": 4, "za": 5, "zo": 6}
MONTHS = ["januari", "februari", "maart", "april", "mei", "juni", "juli", "augustus",
          "september", "oktober", "november", "december"]


@dataclass
class Package:
    name: str
    pcm: bytes
    card: dict
    due: dt.datetime
    until: dt.datetime
    delivered: set = field(default_factory=set)


@dataclass
class Moment:
    name: str
    title: str
    emoji: str
    build: Callable[[dict], Awaitable[tuple[np.ndarray, dict] | None]]
    event: bool = False   # checked every minute (bui, voetbal) instead of at a time
    example: str = ""     # suggested time|days for the docs and the panel


# ------------------------------------------------------------------ helpers
def klok(t: dt.datetime | dt.time) -> str:
    """The time the way you say it to a child: 'kwart over acht', 'half vijf'."""
    h, m = t.hour, t.minute
    names = ["twaalf", "een", "twee", "drie", "vier", "vijf", "zes", "zeven", "acht", "negen", "tien", "elf"]
    cur, nxt = names[h % 12], names[(h + 1) % 12]
    return {0: f"{cur} uur", 15: f"kwart over {cur}", 30: f"half {nxt}", 45: f"kwart voor {nxt}"}.get(
        m, f"{t:%H:%M}")


def _rnd(c: dict, name: str) -> random.Random:
    """Same choices all day (so a replay sounds the same), different tomorrow."""
    return random.Random(f"{name}:{c['now']:%Y-%m-%d}")


def _pct(v: float) -> str:
    s = f"{abs(v):.1f}".replace(".", ",").replace(",0", "")
    return f"{'plus' if v >= 0 else 'min'} {s} procent"


def kid(c: dict) -> str:
    return c.get("kid") or "jongens"


async def speak(text: str, voice: str, **kw) -> np.ndarray:
    return snd.from_pcm(await audio.tts(text, voice, max_chars=700, **kw))


def _clean(text: str) -> str:
    """Drop stage directions (*motor ronkt*, (lacht)) and quotes: only what is read aloud."""
    import re
    text = re.sub(r"\*[^*]*\*|\([^)]*\)|\[[^\]]*\]", " ", text)
    return re.sub(r"\s+", " ", text.replace('"', "").replace("“", "").replace("”", "")).strip()


async def claude(instructions: str, facts: str, fallback: str, max_tokens: int = 2000, raw: bool = False) -> str:
    """A short Dutch text written by Claude from today's facts, or the fallback."""
    if not settings.anthropic_api_key:
        return fallback
    try:
        import anthropic
        client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)
        r = await asyncio.wait_for(client.messages.create(
            model=settings.claude_model, max_tokens=max_tokens, output_config={"effort": "low"},
            system=instructions, messages=[{"role": "user", "content": facts}]), 60)
        text = " ".join(b.text for b in r.content if b.type == "text").strip()
        if r.stop_reason != "end_turn" or not text:
            log.warning("claude text: %s, using the fallback", r.stop_reason)
            return fallback
        return text if raw else (_clean(text) or fallback)
    except Exception as e:
        log.warning("claude text: %s", e)
        return fallback


async def context() -> dict:
    """Everything a moment might talk about, from the caches (fetched if missing)."""
    n = src.now()
    today, tomorrow = n.date(), n.date() + dt.timedelta(days=1)
    daily, hourly, rain, waste, cal, pk = await asyncio.gather(
        src.ha_forecast("daily"), src.ha_forecast("hourly"), src.rain(), src.waste(), src.calendar(3),
        src.pokemon_of_the_day(), return_exceptions=True)
    ok = lambda v, d: d if isinstance(v, Exception) or v is None else v  # noqa: E731
    daily, hourly, rain, waste, cal = ok(daily, []), ok(hourly, []), ok(rain, []), ok(waste, []), ok(cal, [])
    pk = ok(pk, None)
    w = daily[0] if daily else {}
    school_today, school_tomorrow = await asyncio.gather(src.school_day(today), src.school_day(tomorrow),
                                                         return_exceptions=True)
    from . import dinner
    din = dinner.today()
    kid_name = settings.kid_name
    if not kid_name and settings.birthdays:  # the youngest birthday in the list
        try:
            kid_name = max((p.split("|") for p in settings.birthdays.split(",") if "|" in p),
                           key=lambda p: p[1].strip())[0].strip()
        except Exception:
            kid_name = ""
    return {
        "now": n, "kid": kid_name, "weekday": DAYNAMES[n.weekday()], "date": f"{n.day} {MONTHS[n.month - 1]}",
        "cond": w.get("condition", ""), "high": w.get("temperature"), "low": w.get("templow"),
        "precip_prob": w.get("precipitation_probability"), "wind": w.get("wind_speed"),
        "temp_now": (hourly[0].get("temperature") if hourly else None),
        "rain": src.rain_summary(rain) if rain else {"rain": False},
        "events_today": [e for e in cal if e["start"].date() == today],
        "events_tomorrow": [e for e in cal if e["start"].date() == tomorrow],
        "waste_today": [x["name"] for x in waste if x["date"] == today],
        "waste_tomorrow": [x["name"] for x in waste if x["date"] == tomorrow],
        "countdowns": fun.all_countdowns(today)[:3],
        "dinner": (din or {}).get("title", ""),
        "pokemon": (pk or {}).get("name", ""),
        "school_today": school_today if isinstance(school_today, tuple) else (today.weekday() < 5, ""),
        "school_tomorrow": school_tomorrow if isinstance(school_tomorrow, tuple) else (tomorrow.weekday() < 5, ""),
    }


def _ev(e: dict) -> str:
    return e["title"] if e["allday"] else f"{e['start']:%H:%M} {e['title']}"


def _weather_line(c: dict) -> str:
    from .pages import COND_NL
    parts = []
    if c["cond"]:
        parts.append(COND_NL.get(c["cond"], c["cond"]))
    if c["low"] is not None and c["high"] is not None:
        parts.append(f"{round(c['low'])} tot {round(c['high'])} graden")
    elif c["high"] is not None:
        parts.append(f"maximaal {round(c['high'])} graden")
    return ", ".join(parts)


def _countdown_line(c: dict, max_nights: int = 14) -> str:
    for cd in c["countdowns"]:
        if cd.nights == 0 or cd.nights > max_nights:
            continue
        what = f"{cd.name} jarig is" if cd.birthday else cd.name
        nachtjes = "nachtje" if cd.nights == 1 else "nachtjes"
        return f"Nog {cd.nights} {nachtjes} slapen tot {what}!"
    return ""


def _coat(c: dict) -> str:
    """Which coat, from the weather."""
    t = c["temp_now"] if c["temp_now"] is not None else c["low"]
    rain = c["rain"]
    if rain.get("rain") and rain["start"] <= c["now"] + dt.timedelta(minutes=60):
        return "Het gaat regenen: doe je regenjas aan!"
    if c["cond"] in ("snowy", "snowy-rainy"):
        return "Het sneeuwt misschien: laarzen, muts en handschoenen!"
    if t is not None and t <= 3:
        return "Het is ijskoud: muts en handschoenen mee!"
    if t is not None and t <= 9:
        return "Het is fris: doe je dikke jas aan."
    if c["cond"] == "sunny" and t is not None and t >= 18:
        return "Het is lekker weer, je jas mag vandaag open."
    return ""


# ------------------------------------------------------------------ the moments
async def b_ochtend(c: dict):
    agenda = "; ".join(_ev(e) for e in c["events_today"][:4]) or "niets bijzonders"
    prob = f", kans op neerslag {c['precip_prob']} procent" if c["precip_prob"] else ""
    facts = (f"Dag: {c['weekday']} {c['date']}. Weer vandaag: {_weather_line(c) or 'onbekend'}{prob}. "
             f"Buien komende 2 uur: {c['rain'].get('headline', 'droog')}. Agenda vandaag: {agenda}. "
             f"Afval vandaag aan de straat: {', '.join(c['waste_today']) or 'nee'}. "
             f"School vandaag: {'ja' if c['school_today'][0] else 'nee (' + c['school_today'][1] + ')'}. "
             f"Aftellen: {_countdown_line(c, 30) or '-'} Avondeten: {c['dinner'] or 'nog onbekend'}.")
    fallback = (f"Goedemorgen! Het is {c['weekday']} {c['date']}. Vandaag {_weather_line(c) or 'weer onbekend'}. "
                f"{'Op de agenda: ' + agenda + '.' if c['events_today'] else ''} {_countdown_line(c, 30)}")
    text = await claude(
        "Je bent de vrolijke presentator van de huisradio van een Nederlands gezin met een jong kind. "
        "Schrijf het ochtendbericht dat om acht uur thuis klinkt: maximaal 60 woorden, spreektaal, "
        "begin met een groet en de dag, dan het weer (wat betekent het: jas, paraplu, zonnebril?), dan hooguit "
        "de twee belangrijkste agendapunten, afval alleen als het vandaag aan de straat moet, en eindig met een "
        "korte opgewekte zin. Varieer elke dag in toon en openingszin. Schrijf getallen als cijfers. "
        "Alleen de tekst die voorgelezen wordt: geen kopjes, emoji of aanhalingstekens.", facts, fallback)
    voice = await speak(text, settings.voice_studio)
    j = snd.get("ochtend")
    return snd.chain(j, voice, snd.fade(j[: snd.RATE * 2], out=1.0)), {
        "kicker": "Ochtendbericht", "title": f"{c['weekday'].capitalize()} {c['date']}", "sticker": "📻",
        "blocks": [{"type": "text", "text": text}], "keep_seconds": 900}


async def b_school(c: dict):
    r, k = _rnd(c, "school"), kid(c)
    lines = [r.choice([f"{k}! Het is {klok(c['now'])}.", f"Hé {k}, het is {klok(c['now'])}!",
                       f"Attentie, attentie: {k}, het is {klok(c['now'])}!"]),
             r.choice(["Schoenen aan, jas aan, tas mee: we gaan naar school!",
                       "Tijd voor je schoenen en je jas. Op naar school!",
                       "Schoenen aan, jas aan. Zo gaan we naar school!"])]
    if (coat := _coat(c)):
        lines.append(coat)
    titles = " ".join(e["title"].lower() for e in c["events_today"])
    if "gym" in titles:
        lines.append("En vergeet je gymtas niet!")
    if "zwem" in titles:
        lines.append("En vandaag je zwemspullen mee!")
    extra = [f"{c['pokemon']} is al klaar. Jij ook?" if c["pokemon"] else "",
             "Wie is er het eerst bij de deur?", "Drie, twee, één... start!", _countdown_line(c, 7)]
    if (e := r.choice([x for x in extra if x] or [""])):
        lines.append(e)
    text = " ".join(lines)
    voice = await speak(text, settings.voice_kids)
    j = snd.get("ster")
    return snd.chain(j, voice, snd.fade(j[: int(snd.RATE * 1.5)], out=0.8)), {
        "kicker": "Naar school", "title": "Schoenen aan, jas aan!", "sticker": "⭐",
        "blocks": [{"type": "text", "text": text}], "keep_seconds": 900}


async def b_filmpje(c: dict):
    r, k = _rnd(c, "filmpje"), kid(c)
    end = (c["now"] + dt.timedelta(hours=1))
    text = " ".join([
        r.choice([f"Het is {klok(c['now'])}: filmpjestijd!", f"Tadaa! Het is {klok(c['now'])}.",
                  "Bliep bliep, het scherm mag aan!"]),
        r.choice([f"{k}, je mag nu een uur filmpjes kijken.", f"{k}, kies maar een leuk filmpje. Je hebt een uur.",
                  f"Een uur schermtijd voor {k}. Veel plezier!"]),
        f"Om {klok(end)} is het klaar."])
    voice = await speak(text, settings.voice_kids)
    return snd.chain(snd.get("tv"), voice), {
        "kicker": "Schermtijd", "title": "Filmpjestijd!", "sticker": "📺",
        "blocks": [{"type": "text", "text": f"Tot {end:%H:%M}."}], "keep_seconds": 600}


async def b_schermtijd(c: dict):
    r, k = _rnd(c, "schermtijd"), kid(c)
    dry = not c["rain"].get("rain") and c["cond"] not in ("rainy", "pouring", "lightning-rainy", "snowy-rainy")
    light = c["now"].hour < (17 if c["now"].month in (11, 12, 1, 2) else 19)
    ideas = (["Nog even buiten spelen?", "Ga lekker een rondje buiten rennen!"] if dry and light else []) + \
            ["Wat ga je bouwen met je lego?", "Zin om te tekenen?", "Tijd voor een boek of een spelletje."]
    lines = [r.choice(["Ding dong, het uur is voorbij!", f"Het is {klok(c['now'])}: de schermtijd is op.",
                       "Piep piep, de filmpjes gaan slapen."]),
             r.choice([f"Scherm uit, {k}!", f"{k}, zet het scherm maar uit.", f"Knop uit, {k}!"]),
             r.choice(ideas)]
    if c["dinner"]:
        lines.append(f"Straks eten we {c['dinner'].lower()}.")
    text = " ".join(lines)
    voice = await speak(text, settings.voice_kids)
    return snd.chain(snd.get("uit"), voice), {
        "kicker": "Schermtijd", "title": "Scherm uit!", "sticker": "🔌",
        "blocks": [{"type": "text", "text": text}], "keep_seconds": 600}


async def b_bedtijd(c: dict):
    r, k = _rnd(c, "bedtijd"), kid(c)
    lines = [f"Het is {klok(c['now'])}: bedtijd, {k}.",
             r.choice(["Pyjama aan, tanden poetsen en naar boven.", "Tanden poetsen, plassen en dan naar boven.",
                       "Op naar boven: pyjama aan en tandjes poetsen."])]
    tomorrow_day = DAYNAMES[(c["now"].weekday() + 1) % 7]
    school, why = c["school_tomorrow"]
    if school:
        lines.append(f"Morgen is het {tomorrow_day}, een schooldag.")
    elif why and why != "weekend":
        lines.append(f"Morgen is er geen school: {why}!")
    else:
        lines.append(f"Morgen is het {tomorrow_day}: weekend!")
    if (cd := _countdown_line(c, 14)):
        lines.append(cd)
    lines.append(r.choice(["Slaap lekker!", "Welterusten, droom maar fijn.", "Slaap lekker en tot morgen!"]))
    text = " ".join(lines)
    voice = await speak(text, settings.voice_kids, settings_={"stability": 0.7, "similarity_boost": 0.8})
    box = snd.get("speeldoos")
    return snd.under(voice, box, gain=0.28, lead=2.2, tail=1.6), {
        "kicker": "Bedtijd", "title": "Naar boven!", "sticker": "🌙",
        "blocks": [{"type": "text", "text": text}], "keep_seconds": 900}


async def _dialog(lines: list[dict]) -> np.ndarray:
    """Langs de lijn: studio lines dry, reporter lines over the crowd."""
    voices = {"studio": settings.voice_studio, "verslaggever": settings.voice_reporter}
    clips = await asyncio.gather(*(speak(x["tekst"], voices.get(x["wie"], settings.voice_studio)) for x in lines))
    crowd = snd.get("publiek")
    parts = []
    for x, clip in zip(lines, clips):
        parts.append(snd.under(clip, crowd, gain=0.3, lead=0.25, tail=0.3) if x["wie"] == "verslaggever" else clip)
    return snd.chain(*parts, gap=0.18)


def _parse_dialog(text: str) -> list[dict] | None:
    try:
        s = text[text.index("["): text.rindex("]") + 1]
        out = [{"wie": x["wie"], "tekst": x["tekst"].strip()} for x in json.loads(s)
               if x.get("wie") in ("studio", "verslaggever") and x.get("tekst")]
        return out or None
    except Exception:
        return None


async def b_afval(c: dict):
    bins = c["waste_tomorrow"]
    if not bins:
        return None  # nothing to put out tonight
    what = " en ".join(bins)
    fallback = [{"wie": "studio", "tekst": f"We schakelen even naar de stoep. Daar staat de {what} nog niet, toch?"},
                {"wie": "verslaggever", "tekst": f"Nee, het is hier stil hoor. Morgenvroeg komt de wagen voor de {what}, "
                                                 f"en de bak staat nog gewoon binnen. Dat moet vanavond nog gebeuren."},
                {"wie": "studio", "tekst": "Duidelijk. Bak aan de straat dus. Dankjewel."}]
    facts = f"Morgen wordt opgehaald: {what}. Het is nu {c['now']:%H:%M} op {c['weekday']}. Weer: {_weather_line(c)}."
    text = await claude(
        "Schrijf een parodie op het radioprogramma Langs de Lijn, van 25 tot 45 seconden, met een studio-presentator "
        "en een verslaggever 'langs de lijn' die op de stoep voor het huis staat. Het onderwerp: de container die vanavond "
        "aan de straat moet, omdat morgen de wagen komt. Regels: de presentator kapt af met een droge opmerking, de "
        "verslaggever opent met 'Ja,' of 'Nou,' en geeft klok en 'stand' (bak binnen of buiten), zinnen eindigen op "
        "'hoor' of 'hè', kort en droog, 4 tot 6 beurten van 1 tot 2 zinnen. Noem geen echte namen of adressen. "
        "Antwoord alleen met JSON: een lijst van objecten {\"wie\": \"studio\"|\"verslaggever\", \"tekst\": \"...\"}.",
        facts, "", raw=True)
    lines = _parse_dialog(text) or fallback
    for x in lines:
        x["tekst"] = _clean(x["tekst"])
    body = await _dialog(lines)
    sting = snd.get("sport")
    return snd.chain(sting, body, snd.fade(sting[: snd.RATE], out=0.6)), {
        "kicker": "Langs de lijn", "title": f"{what} aan de straat!", "sticker": "🗑️",
        "blocks": [{"type": "text", "text": f"Morgen wordt de {what} opgehaald."}], "keep_seconds": 1800}


async def b_beursflits(c: dict):
    stocks = await src.stocks()
    if not stocks:
        return None
    mv = sorted(stocks, key=lambda s: s["change_pct"], reverse=True)
    facts = "Koersen vandaag (dagverandering, maandverandering): " + "; ".join(
        f"{s['name']} {s['change_pct']:+.1f}% vandaag, {s['month_pct']:+.1f}% deze maand" for s in mv)
    fallback = (f"Flits van de beurs. Vooraan rijdt {mv[0]['name']}, {_pct(mv[0]['change_pct'])}. "
                f"Achteraan moet {mv[-1]['name']} lossen: {_pct(mv[-1]['change_pct'])}.")
    text = await claude(
        "Je bent de verslaggever op de motor in een radio-tourflits, maar je verslaat de beurs alsof het een "
        "wielerkoers is: aandelen zijn renners (demarreren, in de kopgroep, moeten lossen, op kop sleuren, "
        "het peloton). Maximaal 55 woorden, opgewonden spreektaal, begin met 'Ja,' of 'Nou,'. Noem de "
        "uitschieters met hun procent (schrijf '3,2 procent', 'plus' of 'min'); bij weinig beweging: een rustige "
        "etappe. Geen advies om te kopen of te verkopen. Alleen de tekst die voorgelezen wordt.", facts, fallback)
    voice = await speak(text, settings.voice_flits)
    return snd.chain(snd.get("flits"), snd.under(voice, snd.get("motor"), gain=0.22, lead=0.5, tail=0.9)), {
        "kicker": "Beursflits", "title": f"{mv[0]['name']} {mv[0]['change_pct']:+.1f}%", "sticker": "🚴",
        "blocks": [{"type": "text", "text": text}], "keep_seconds": 900}


async def b_eten(c: dict):
    r = _rnd(c, "eten")
    with_ = f", met vandaag {c['dinner'].lower()}," if c["dinner"] else ""
    text = (f"Attentie. De maaltijd van {c['now']:%H:%M}{with_} staat klaar aan tafel {r.choice(['één', 'twee'])}. "
            + r.choice(["Instappen graag. Handen wassen niet vergeten.", "Wilt u niet meer instappen zonder handen te wassen?",
                        "Let op: de maaltijd vertrekt zo. Handen wassen en aan tafel."]))
    voice = await speak(text, settings.announcer_voice, settings_=audio.announcer_settings())
    gong = snd.from_pcm(audio.station_gong())
    return snd.chain(gong, voice), {"kicker": "Omroep", "title": "Aan tafel!", "sticker": "🍽️",
                                    "blocks": [{"type": "text", "text": text}], "keep_seconds": 600}


# --- event moments: return a package (or None) when something happens
async def b_bui(c: dict):
    rs = c["rain"]
    if not rs.get("rain"):
        return None
    kind = "een flinke bui" if rs["peak"] >= 4 else ("regen" if rs["peak"] >= 1 else "lichte regen")
    text = (f"Attentie. Er nadert een bui. Verwachte aankomst: {rs['start']:%H:%M}. "
            f"De bui heeft {kind} aan boord en vertrekt naar verwachting rond {rs['end']:%H:%M}. "
            + _rnd(c, f"bui{rs['start']:%H%M}").choice(["Haal de was even binnen.", "Fietsers: regenjas aan.",
                                                        "Neem een paraplu mee als u naar buiten gaat."]))
    voice = await speak(text, settings.announcer_voice, settings_=audio.announcer_settings())
    return snd.chain(snd.get("regen"), voice), {
        "kicker": "Buienomroep", "title": f"Bui om {rs['start']:%H:%M}", "sticker": "🌧️",
        "blocks": [{"type": "text", "text": text}], "keep_seconds": 900}


def _num(n: int) -> str:
    from .nlnum import words
    return "één" if n == 1 else words(n)


def _stand(m: dict) -> str:
    return f"{m['home']} {_num(m['home_score'])}, {m['away']} {_num(m['away_score'])}"


async def football_flash(m: dict, goal: dict | None, final: bool, c: dict) -> tuple[np.ndarray, dict]:
    r = random.Random(f"{m['id']}:{m['home_score']}:{m['away_score']}:{final}")
    us_score, them_score = (m["home_score"], m["away_score"]) if m["we_home"] else (m["away_score"], m["home_score"])
    place = m["venue"] or ("thuis" if m["we_home"] else "uit")
    if final:
        res = ("wint" if us_score > them_score else "verliest" if us_score < them_score else "speelt gelijk")
        text = (f"{r.choice(['Ja,', 'Nou,'])} het is afgelopen in {place}. {m['us']} {res}: {_stand(m)}. "
                + ("Wat een middag, hoor." if us_score > them_score else "Maar goed, volgende week weer een kans hè."
                   if us_score < them_score else "Daar moeten we het mee doen, hoor."))
        sound, title = snd.get("fluit"), f"Einde: {m['home']} {m['home_score']}-{m['away_score']} {m['away']}"
    elif goal and goal["ours"]:
        who = goal["player"] + (" uit een strafschop" if goal["penalty"] else "")
        minute = goal["minute"].split("'")[0].split("+")[0].strip()
        opener = r.choice([f"Goal in {place}!", "Ja, ja, ja! Daar is ie!", "En hij zit!"])
        scorer = f"{who} maakt het" if goal["player"] else "Raak"
        when = f", in de {minute}ste minuut" if minute.isdigit() else ""
        text = f"{opener} {scorer}{when}. Het staat nu {_stand(m)}."
        sound, title = snd.get("goal"), f"GOAL {m['us']}! {m['home_score']}-{m['away_score']}"
    else:
        who = goal["player"] if goal and goal["player"] else m["them"]
        text = (f"{r.choice(['Nou,', 'Ja,'])} tegenvaller in {place}. {who} scoort voor {m['them']}. "
                f"{_stand(m)}, hè.")
        sound, title = snd.get("publiek")[: snd.RATE * 2], f"{m['home']} {m['home_score']}-{m['away_score']} {m['away']}"
    voice = await speak(text, settings.voice_reporter)
    return snd.chain(sound, snd.under(voice, snd.get("publiek"), gain=0.25, lead=0.2, tail=0.5)), {
        "kicker": "Langs de lijn", "title": title, "sticker": "⚽",
        "blocks": [{"type": "text", "text": text}], "keep_seconds": 900}


MOMENTS: dict[str, Moment] = {m.name: m for m in [
    Moment("ochtend", "Ochtendbericht", "📻", b_ochtend, example="08:00|werkdagen"),
    Moment("school", "Schoenen aan", "⭐", b_school, example="08:15|schooldagen"),
    Moment("filmpje", "Filmpjestijd", "📺", b_filmpje, example="16:30|dagelijks"),
    Moment("schermtijd", "Scherm uit", "🔌", b_schermtijd, example="17:30|dagelijks"),
    Moment("bedtijd", "Bedtijd", "🌙", b_bedtijd, example="19:15|dagelijks"),
    Moment("afval", "Afval (Langs de lijn)", "🗑️", b_afval, example="19:30|dagelijks"),
    Moment("beursflits", "Beursflits", "🚴", b_beursflits, example="17:45|werkdagen"),
    Moment("eten", "Aan tafel (omroep)", "🍽️", b_eten),
    Moment("bui", "Buienomroep", "🌧️", b_bui, event=True),
    Moment("voetbal", "Voetbal (Langs de lijn)", "⚽", None, event=True),  # see _football()
]}


# ------------------------------------------------------------------ configuration
def configured() -> list[tuple[Moment, dt.time | None, str]]:
    out = []
    for part in settings.moments.split(","):
        bits = [b.strip() for b in part.split("|")]
        if not bits[0] or bits[0].lower() not in MOMENTS:
            continue
        m = MOMENTS[bits[0].lower()]
        at = None
        if len(bits) > 1 and bits[1]:
            try:
                h, _, mi = bits[1].replace(".", ":").partition(":")
                at = dt.time(int(h), int(mi or 0))
            except ValueError:
                log.warning("moment %s: bad time %r", m.name, bits[1])
                continue
        out.append((m, at, (bits[2] if len(bits) > 2 else "dagelijks").lower()))
    return out


def _days_ok_sync(days: str, d: dt.date) -> bool | None:
    """True/False, or None when it depends on school holidays (async)."""
    if days in ("", "dagelijks", "elke dag", "altijd"):
        return True
    if days in ("werkdagen", "ma-vr", "doordeweeks"):
        return d.weekday() < 5
    if days == "weekend":
        return d.weekday() >= 5
    if days == "schooldagen":
        return None
    wanted = {SHORT[w[:2]] for w in days.replace(",", " ").split() if w[:2] in SHORT}
    return d.weekday() in wanted if wanted else True


async def days_ok(days: str, d: dt.date) -> bool:
    ok = _days_ok_sync(days, d)
    if ok is None:
        return (await src.school_day(d))[0]
    return ok


# ------------------------------------------------------------------ state
_ready: dict[str, Package] = {}
_done: dict[str, str] = {}  # key -> date (so the file can be pruned)
_football: dict = {}        # match id -> {"home": n, "away": n, "final": bool}
_last_bui = 0.0


def _load():
    global _done, _football
    try:
        d = json.loads(STATE.read_text())
        _done, _football = d.get("done", {}), d.get("football", {})
    except Exception:
        pass


def _save():
    today = src.real_now().date().isoformat()
    for k in [k for k, v in _done.items() if v < today]:
        _done.pop(k)
    STATE.write_text(json.dumps({"done": _done, "football": dict(list(_football.items())[-5:])}))


_load()


def _queue(name: str, sound: np.ndarray, card: dict, due: dt.datetime, until: dt.datetime) -> Package:
    m = MOMENTS[name]
    card = {"moment": name, **card}
    card.setdefault("sticker", m.emoji)
    pkg = Package(name, snd.pcm(sound), card, due, until)
    _ready[f"{name}:{due:%Y%m%d%H%M%S}"] = pkg
    log.info("moment %s ready for %s (%.1f s)", name, f"{due:%H:%M}", len(pkg.pcm) / 32000)
    return pkg


async def build(name: str) -> tuple[np.ndarray, dict] | None:
    c = await context()
    if name == "voetbal":
        m = await src.football_today()
        if not m:
            m = {"id": "demo", "home": settings.football_team or "Thuisploeg", "away": "Tegenstander",
                 "home_score": 1, "away_score": 0, "we_home": True, "us": settings.football_team or "Thuisploeg",
                 "them": "Tegenstander", "venue": "", "goals": []}
        goal = (m["goals"] or [{"minute": "23'", "player": "", "ours": True, "penalty": False}])[-1]
        return await football_flash(m, goal, False, c)
    res = await MOMENTS[name].build(c)
    if res is None and name == "afval":  # on request: also when nothing is collected tomorrow
        c["waste_tomorrow"] = c["waste_tomorrow"] or ["GFT-bak"]
        res = await b_afval(c)
    return res


async def play_now(name: str) -> Package | None:
    """Build a moment right away (panel button, Home Assistant)."""
    if name not in MOMENTS:
        return None
    res = await build(name)
    if not res:
        return None
    n = src.now()
    return _queue(name, res[0], res[1], n - dt.timedelta(seconds=1), n + LATE)


async def _timed(n: dt.datetime):
    for m, at, days in configured():
        if m.event or at is None:
            continue
        due = dt.datetime.combine(n.date(), at, n.tzinfo)
        key = f"{m.name}:{due:%Y%m%d%H%M}"
        if key in _done or not (due - PREP <= n < due + LATE):
            continue
        _done[key] = n.date().isoformat()
        _save()
        if not await days_ok(days, n.date()):
            continue
        c = await context()
        c["now"] = due  # the moment talks about its own time ('kwart over acht')
        try:
            res = await m.build(c)
        except Exception:
            log.exception("moment %s", m.name)
            continue
        if res:
            _queue(m.name, res[0], res[1], due, due + LATE)


def _awake_hours(n: dt.datetime) -> bool:
    from .chime import quiet
    return not quiet(n)


async def _bui(n: dt.datetime):
    global _last_bui
    if not _awake_hours(n) or n.hour < 7 or time.time() - _last_bui < 90 * 60:
        return
    pts = await src.rain()
    rs = src.rain_summary(pts) if pts else {"rain": False}
    if not rs.get("rain") or rs["peak"] < 0.3:
        return
    lead = (rs["start"] - n).total_seconds() / 60
    key = f"bui:{rs['start']:%Y%m%d%H}"
    if not (4 <= lead <= 40) or key in _done:
        return
    _done[key] = n.date().isoformat()
    _last_bui = time.time()
    _save()
    c = await context()
    if (res := await b_bui(c)):
        _queue("bui", res[0], res[1], n, n + dt.timedelta(minutes=15))


async def _voetbal(n: dt.datetime):
    m = await src.football_today()
    if not m:
        return
    live = m["state"] == "in" or (m["state"] == "pre" and m["start"] - n < dt.timedelta(minutes=10))
    if live:
        m = await src.football_today(live=True) or m
    seen = _football.get(m["id"], {"home": 0, "away": 0, "final": False})
    changed = (m["home_score"], m["away_score"]) != (seen["home"], seen["away"])
    final = m["state"] == "post" and not seen["final"]
    if not (changed or final):
        return
    diff = m["home_score"] + m["away_score"] - seen["home"] - seen["away"]
    new_goals = m["goals"][-diff:] if diff > 0 else []
    _football[m["id"]] = {"home": m["home_score"], "away": m["away_score"], "final": m["state"] == "post"}
    _save()
    if not _awake_hours(n) or (m["state"] == "post" and n - m["start"] > dt.timedelta(hours=3)):
        return  # at night, or a result we only learn about much later
    if diff <= 0 and not final:
        return  # a goal taken back (VAR): just remember the new score
    c = await context()
    if changed and m["state"] != "post":
        goal = new_goals[-1] if new_goals else None
        res = await football_flash(m, goal, False, c)
    else:
        res = await football_flash(m, None, True, c)
    _queue("voetbal", res[0], res[1], n, n + dt.timedelta(minutes=8))


async def tick():
    """Every minute from the hub's background loop."""
    n = src.now()
    for k in [k for k, p in _ready.items() if n > p.until]:
        _ready.pop(k)
    names = {m.name for m, _, _ in configured()}
    await _timed(n)
    for name, fn in (("bui", _bui), ("voetbal", _voetbal)):
        if name in names:
            try:
                await fn(n)
            except Exception:
                log.exception("moment %s", name)


def take(device_id: str) -> list[Package]:
    """Packages this display hasn't played yet and that are due now."""
    n = src.now()
    out = []
    for p in sorted(_ready.values(), key=lambda p: p.due):
        if p.due <= n <= p.until and device_id not in p.delivered:
            p.delivered.add(device_id)
            out.append(p)
    return out


def next_due(t: dt.datetime) -> dt.datetime | None:
    """The next timed moment after t (today or tomorrow), so battery displays wake for it."""
    best = None
    for day in (t.date(), t.date() + dt.timedelta(days=1)):
        for m, at, days in configured():
            if m.event or at is None or _days_ok_sync(days, day) is False:
                continue
            due = dt.datetime.combine(day, at, t.tzinfo)
            if due > t and (best is None or due < best):
                best = due
    return best


def live_match() -> bool:
    m = src.peek("football")
    return bool(m) and m.get("state") == "in"


def describe() -> list[dict]:
    """For the panel: every moment, whether and when it is on."""
    conf = {m.name: (at, days) for m, at, days in configured()}
    custom = snd.custom_names()
    out = []
    for m in MOMENTS.values():
        on = m.name in conf
        at, days = conf.get(m.name, (None, ""))
        when = ("bij " + ("buien" if m.name == "bui" else "doelpunten") if m.event
                else f"{at:%H:%M} {days}" if at else "op verzoek")
        out.append({"name": m.name, "title": m.title, "emoji": m.emoji, "on": on or m.name == "eten",
                    "when": when if on or m.name == "eten" else f"uit (bijv. {m.name}|{m.example})" if m.example
                    else "uit", "custom": custom})
    return out
