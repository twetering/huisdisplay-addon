"""Audio moments: short radio items that the display plays at set times or when
something happens, each with a recognisable tune.

Everything is set in the panel's settings screen (/momenten): per moment on/off, time,
days, voice, tune(s), volume, hall reverb and the text, or for the radio items the
instruction to Claude. That is stored in /data/moments.json. The add-on option
`moments` (`name|HH:MM|days, ...`) only seeds the first configuration.

What stays the same and what changes:
  - The kids' moments are one short line in the announcer's voice ("Thoooomas...
    filmpjestijd!"), after their own tune. Same every day (and the speech is cached),
    unless you write several lines: then each day picks another.
  - The radio items (ochtendbericht, beursflits) are written fresh by Claude from
    today's facts, with a template as fallback.
  - bui and voetbal follow the data: a shower (at most once a day) and goals.

Timed moments are built a few minutes ahead and handed to each display on its first
request after the time; battery displays wake for them.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import json
import logging
import random
import re
from collections import defaultdict
from dataclasses import dataclass, field

import numpy as np

from . import audio, fun
from . import sounds as snd
from . import sources as src
from .config import settings

log = logging.getLogger("hub.moments")
CONF_FILE = settings.data_dir / "moments.json"
STATE_FILE = settings.data_dir / "moments_state.json"
PREP = dt.timedelta(minutes=3)    # build this long before the moment
LATE = dt.timedelta(minutes=10)   # still play it this long after (display asleep, hub restart)
DAYNAMES = ["maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag"]
SHORT = {"ma": 0, "di": 1, "wo": 2, "do": 3, "vr": 4, "za": 5, "zo": 6}
MONTHS = ["januari", "februari", "maart", "april", "mei", "juni", "juli", "augustus",
          "september", "oktober", "november", "december"]

# Voice roles point at the add-on's voice options; a moment can also use any ElevenLabs voice id.
ROLES = {"omroeper": ("Omroeper", "announcer_voice"), "studio": ("Studio", "voice_studio"),
         "verslaggever": ("Verslaggever", "voice_reporter"), "flits": ("Flits", "voice_flits"),
         "kinderstem": ("Kinderstem", "voice_kids")}

PROMPT_OCHTEND = (
    "Je bent de presentator van de huisradio van een Nederlands gezin. Schrijf het ochtendbericht: "
    "maximaal 35 woorden, droog en warm, spreektaal. Begin met de dag, dan het weer en wat dat betekent "
    "(jas, paraplu), dan alleen het belangrijkste agendapunt. Afval alleen als het vandaag aan de straat moet. "
    "Varieer elke dag de openingszin. Alleen de tekst die voorgelezen wordt: geen kopjes, emoji of aanhalingstekens.")
PROMPT_FLITS = (
    "Je bent de verslaggever op de motor in een radio-tourflits, maar je verslaat de beurs alsof het een "
    "wielerkoers is: aandelen zijn renners (demarreren, kopgroep, lossen, op kop sleuren, het peloton). "
    "Maximaal 30 woorden, opgewonden spreektaal, begin met 'Ja,' of 'Nou,'. Noem alleen de twee grootste "
    "uitschieters met hun procent ('plus 3,2 procent'). Bij weinig beweging: een rustige etappe. "
    "Geen advies om te kopen of te verkopen. Alleen de tekst die voorgelezen wordt.")

HELP_KIDS = ("{naam_lang} = de naam lang uitgerekt, {naam}, {tijd} = kwart over acht, {dag}, "
             "{aftellen} = Nog 3 nachtjes tot Kerst. Meerdere regels: elke dag een andere.")

# Per moment: defaults for the settings screen. texts: key -> (label, default, help).
SPEC: dict[str, dict] = {
    "ochtend": {"title": "Ochtendbericht", "emoji": "📻", "time": "08:00", "days": "werkdagen", "voice": "studio",
                "texts": {"prompt": ("Opdracht aan Claude", PROMPT_OCHTEND,
                                     "Claude krijgt er automatisch het weer, de agenda, afval en aftellen bij.")},
                "tunes": {"tune": ("Tune", "ochtend")}, "volume": 0.8, "galm": 0.0},
    "school": {"title": "Naar school", "emoji": "⭐", "time": "08:15", "days": "schooldagen", "voice": "omroeper",
               "texts": {"text": ("Tekst", "{naam_lang}... schoenen aan, jas aan!", HELP_KIDS)},
               "tunes": {"tune": ("Tune", "ster")}, "volume": 0.9, "galm": 0.35},
    "filmpje": {"title": "Filmpjestijd", "emoji": "📺", "time": "16:30", "days": "dagelijks", "voice": "omroeper",
                "texts": {"text": ("Tekst", "{naam_lang}... filmpjestijd!", HELP_KIDS)},
                "tunes": {"tune": ("Tune", "tv")}, "volume": 0.9, "galm": 0.35},
    "schermtijd": {"title": "Schermtijd voorbij", "emoji": "🔌", "time": "17:30", "days": "dagelijks",
                   "voice": "omroeper", "texts": {"text": ("Tekst", "{naam_lang}... schermtijd voorbij!", HELP_KIDS)},
                   "tunes": {"tune": ("Tune", "uit")}, "volume": 0.9, "galm": 0.35},
    "bedtijd": {"title": "Bedtijd", "emoji": "🌙", "time": "19:15", "days": "dagelijks", "voice": "omroeper",
                "texts": {"text": ("Tekst", "{naam_lang}... bedtijd!", HELP_KIDS)},
                "tunes": {"tune": ("Muziek onder de stem", "speeldoos")}, "volume": 0.8, "galm": 0.45},
    "beursflits": {"title": "Beursflits", "emoji": "🚴", "time": "17:45", "days": "werkdagen", "voice": "flits",
                   "texts": {"prompt": ("Opdracht aan Claude", PROMPT_FLITS,
                                        "Claude krijgt de koersen van je aandelen (optie stocks) erbij.")},
                   "tunes": {"tune": ("Tune", "flits"), "bed": ("Onder de stem", "motor"),
                             "outro": ("Afsluiter", "flits_uit")}, "volume": 0.8, "galm": 0.0},
    "eten": {"title": "Aan tafel", "emoji": "🍽️", "time": "", "days": "", "voice": "omroeper",
             "texts": {"text": ("Tekst", "Attentie. De maaltijd van {tijd}{gerecht} staat klaar aan tafel. "
                                "Instappen graag, en handen wassen niet vergeten.",
                                "{tijd}, {gerecht} = ', met vandaag pasta pesto,' (als het avondeten bekend is), {naam}.")},
             "tunes": {"tune": ("Tune", "gong")}, "volume": 0.9, "galm": 0.25},
    "papa": {"title": "Afval aan de straat", "emoji": "🗑️", "time": "08:05", "days": "dagelijks", "voice": "omroeper",
             "texts": {"text": ("Tekst", "Papa! {afval} {moet} aan de straat!",
                                "{afval} = GFT / papier / restafval / PMD (twee soorten op één dag: 'GFT en papier'), "
                                "{moet} = moet / moeten. Speelt alleen op ophaaldagen."),
                       "soorten": ("Welke soorten", "GFT, papier, restafval, PMD",
                                   "Komma-gescheiden. Mogelijk: GFT, papier, restafval, PMD, snoeiafval, kerstbomen.")},
             "tunes": {"tune": ("Tune", "piep")}, "volume": 0.9, "galm": 0.2},
    "bui": {"title": "Bui op komst", "emoji": "🌧️", "time": "", "days": "", "voice": "omroeper", "event": True,
            "texts": {"text": ("Tekst", "Attentie. Er nadert een bui. Verwachte aankomst: {start}. "
                               "Vertrek naar verwachting rond {eind}.",
                               "{start}, {eind}, {soort} = lichte regen / regen / een flinke bui. Hooguit één keer per dag.")},
            "tunes": {"tune": ("Tune", "regen")}, "volume": 0.8, "galm": 0.25},
    "voetbal": {"title": "Voetbal", "emoji": "⚽", "time": "", "days": "", "voice": "verslaggever", "event": True,
                "texts": {"goal": ("Bij een doelpunt", "Goal in {plaats}! {wie}, {wanneer}. {stand}.",
                                   "{plaats}, {wie} = speler (of club), {wanneer} = in de 23ste minuut, {stand}, {wij}, {zij}."),
                          "tegen": ("Bij een tegendoelpunt", "Nou. {zij} scoort in {plaats}. {stand}, hè.", ""),
                          "einde": ("Einde wedstrijd", "Afgelopen in {plaats}. {uitslag}: {stand}.",
                                    "{uitslag} = Ajax wint / Ajax verliest / Gelijkspel.")},
                "tunes": {"goal": ("Tune bij doelpunt", "goal"), "tegen": ("Tune bij tegendoelpunt", "fluitconcert"),
                          "einde": ("Tune bij einde", "fluit"), "bed": ("Onder de stem", "publiek")},
                "volume": 0.8, "galm": 0.0},
}


# ------------------------------------------------------------------ configuration
def _seed_from_option() -> dict[str, tuple[bool, str, str]]:
    """name -> (on, time, days) from the add-on option `moments`."""
    out = {}
    for part in settings.moments.split(","):
        bits = [b.strip() for b in part.split("|")]
        if bits[0].lower() in SPEC:
            out[bits[0].lower()] = (True, bits[1] if len(bits) > 1 else "", bits[2].lower() if len(bits) > 2 else "")
    return out


def defaults() -> dict:
    seed = _seed_from_option()
    ms = {}
    for name, sp in SPEC.items():
        on, t, days = seed.get(name, (name == "eten", "", ""))
        ms[name] = {"on": on, "time": t or sp["time"], "days": days or sp["days"], "voice": sp["voice"],
                    "texts": {k: v[1] for k, v in sp["texts"].items()},
                    "tunes": {k: v[1] for k, v in sp["tunes"].items()},
                    "volume": sp["volume"], "galm": sp["galm"]}
    return {"paused": False, "name": settings.kid_name, "team": settings.football_team,
            "region": settings.school_region, "max_seconds": 20, "moments": ms}


def _merge(base: dict, over: dict) -> dict:
    """`over` on top of `base`, only for keys `base` knows (old or unknown keys are dropped)."""
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if k not in out:
            continue
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out[k], dict) else v
    return out


_conf_cache: tuple[float, dict] | None = None


def conf() -> dict:
    """The current configuration: defaults, overlaid with what you saved in the settings screen."""
    global _conf_cache
    mtime = CONF_FILE.stat().st_mtime if CONF_FILE.exists() else 0.0
    if _conf_cache and _conf_cache[0] == mtime:
        return _conf_cache[1]
    saved = {}
    if mtime:
        try:
            saved = json.loads(CONF_FILE.read_text())
        except Exception as e:
            log.warning("moments.json unreadable: %s", e)
    c = _merge(defaults(), saved)
    _conf_cache = (mtime, c)
    return c


def validate(new: dict) -> dict:
    c = _merge(defaults(), new)
    c["paused"] = bool(c.get("paused"))
    c["max_seconds"] = max(5, min(45, int(float(c.get("max_seconds") or 20))))
    c["region"] = c.get("region") if c.get("region") in ("noord", "midden", "zuid") else "midden"
    for name, m in c["moments"].items():
        m["on"] = bool(m.get("on"))
        m["volume"] = max(0.1, min(1.0, float(m.get("volume") or 0.8)))
        m["galm"] = max(0.0, min(0.8, float(m.get("galm") or 0)))
        t = str(m.get("time") or "").strip().replace(".", ":")
        if t:
            try:
                h, _, mi = t.partition(":")
                t = f"{int(h):02d}:{int(mi or 0):02d}"
            except ValueError:
                t = SPEC[name]["time"]
        m["time"] = t
        for k in list(m["tunes"]):
            if m["tunes"][k] and not snd.SAFE.match(str(m["tunes"][k])):
                m["tunes"][k] = SPEC[name]["tunes"][k][1]
    return c


def save_conf(new: dict) -> dict:
    """Validate and store what the settings screen sends."""
    CONF_FILE.write_text(json.dumps(validate(new), ensure_ascii=False, indent=1))
    return conf()


def mconf(name: str, c: dict | None = None) -> dict:
    return (c or conf())["moments"][name]


def voice_id(v: str) -> str:
    return getattr(settings, ROLES[v][1]) if v in ROLES else v


def configured(c: dict | None = None) -> list[tuple[str, dt.time | None, str]]:
    """Moments that are on: (name, time or None, days)."""
    c = c or conf()
    if c.get("paused"):
        return []
    out = []
    for name, m in c["moments"].items():
        if not m.get("on") or name not in SPEC:
            continue
        at = None
        if m.get("time") and not SPEC[name].get("event"):
            try:
                h, _, mi = m["time"].partition(":")
                at = dt.time(int(h), int(mi))
            except ValueError:
                continue
        out.append((name, at, (m.get("days") or "dagelijks").lower()))
    return out


# ------------------------------------------------------------------ helpers
def klok(t: dt.datetime | dt.time) -> str:
    """The time the way you say it: 'kwart over acht', 'half vijf'."""
    h, m = t.hour, t.minute
    names = ["twaalf", "één", "twee", "drie", "vier", "vijf", "zes", "zeven", "acht", "negen", "tien", "elf"]
    cur, nxt = names[h % 12], names[(h + 1) % 12]
    return {0: f"{cur} uur", 15: f"kwart over {cur}", 30: f"half {nxt}", 45: f"kwart voor {nxt}"}.get(m, f"{t:%H:%M}")


def stretch(name: str) -> str:
    """'Thomas' -> 'Thoooomas': calling someone from the bottom of the stairs."""
    m = re.search(r"[aeiouyAEIOUY]+", name or "")
    if not m:
        return name
    return name[:m.end()] + m.group()[-1] * 3 + name[m.end():]


def pick_line(text: str, seed: str) -> str:
    """Several lines = alternatives: one per day."""
    lines = [x.strip() for x in (text or "").splitlines() if x.strip()]
    return random.Random(seed).choice(lines) if lines else ""


def fill(template: str, values: dict) -> str:
    try:
        out = template.format_map(defaultdict(str, values))
    except (ValueError, IndexError):  # a stray { or } in a text you typed
        out = template
    out = re.sub(r"\s+([,.!?])", r"\1", out)
    return re.sub(r"\s{2,}", " ", out).replace(",,", ",").strip()


def _pct(v: float) -> str:
    s = f"{abs(v):.1f}".replace(".", ",").replace(",0", "")
    return f"{'plus' if v >= 0 else 'min'} {s} procent"


def _clean(text: str) -> str:
    """Drop stage directions (*motor ronkt*, (lacht)) and quotes: only what is read aloud."""
    text = re.sub(r"\*[^*]*\*|\([^)]*\)|\[[^\]]*\]", " ", text)
    return re.sub(r"\s+", " ", text.replace('"', "").replace("“", "").replace("”", "")).strip()


async def claude(instructions: str, facts: str, fallback: str, max_tokens: int = 2000) -> str:
    """A short Dutch text written by Claude from today's facts, or the fallback."""
    if not settings.anthropic_api_key or not instructions.strip():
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
        return _clean(text) or fallback
    except Exception as e:
        log.warning("claude text: %s", e)
        return fallback


async def speak(text: str, m: dict, cache: bool = False) -> np.ndarray:
    v = m.get("voice") or "omroeper"
    kw = {"settings_": audio.announcer_settings()} if v == "omroeper" else {}
    return snd.from_pcm(await audio.tts(text, voice_id(v), max_chars=700, cache=cache, **kw))


def _kid(c: dict) -> str:
    name = c.get("name") or ""
    if not name and settings.birthdays:  # the youngest in the birthday list
        try:
            name = max((p.split("|") for p in settings.birthdays.split(",") if "|" in p),
                       key=lambda p: p[1].strip())[0].strip()
        except Exception:
            name = ""
    return name


async def context(c: dict | None = None) -> dict:
    """Everything a moment might talk about, from the caches (fetched if missing)."""
    c = c or conf()
    n = src.now()
    today = n.date()
    daily, rain, waste, cal = await asyncio.gather(
        src.ha_forecast("daily"), src.rain(), src.waste(), src.calendar(3), return_exceptions=True)
    ok = lambda v, d: d if isinstance(v, Exception) or v is None else v  # noqa: E731
    daily, rain, waste, cal = ok(daily, []), ok(rain, []), ok(waste, []), ok(cal, [])
    w = daily[0] if daily else {}
    try:
        school = await src.school_day(today)
    except Exception:
        school = (today.weekday() < 5, "")
    from . import dinner
    din = dinner.today()
    name = _kid(c)
    countdown = ""
    for cd in fun.all_countdowns(today):
        if 0 < cd.nights <= 14:
            what = f"{cd.name} jarig is" if cd.birthday else cd.name
            countdown = f"Nog {cd.nights} {'nachtje' if cd.nights == 1 else 'nachtjes'} tot {what}."
            break
    return {
        "now": n, "naam": name, "naam_lang": stretch(name), "dag": DAYNAMES[n.weekday()],
        "datum": f"{n.day} {MONTHS[n.month - 1]}", "tijd": klok(n), "aftellen": countdown,
        "gerecht": f", met vandaag {din['title'].lower()}," if din and din.get("title") else "",
        "cond": w.get("condition", ""), "high": w.get("temperature"), "low": w.get("templow"),
        "precip_prob": w.get("precipitation_probability"),
        "rain": src.rain_summary(rain) if rain else {"rain": False},
        "events_today": [e for e in cal if e["start"].date() == today],
        "waste_today": [x["name"] for x in waste if x["date"] == today],
        "school_today": school,
    }


def _weather_line(x: dict) -> str:
    from .pages import COND_NL
    parts = []
    if x["cond"]:
        parts.append(COND_NL.get(x["cond"], x["cond"]))
    if x["low"] is not None and x["high"] is not None:
        parts.append(f"{round(x['low'])} tot {round(x['high'])} graden")
    return ", ".join(parts)


def _seed(x: dict, name: str) -> str:
    return f"{name}:{x['now']:%Y-%m-%d}"


def _day(x: dict) -> int:
    return x["now"].toordinal()


# ------------------------------------------------------------------ the moments
async def b_line(name: str, x: dict, m: dict):
    """school / filmpje / schermtijd / eten: tune, then one line (with hall reverb)."""
    text = fill(pick_line(m["texts"]["text"], _seed(x, name)), x)
    if not text:
        return None
    voice = snd.galm(await speak(text, m, cache="{tijd}" not in m["texts"]["text"]), m["galm"])
    tune = snd.get(m["tunes"]["tune"], _day(x))
    sp = SPEC[name]
    return snd.chain(tune, voice, gap=0.08), {"kicker": sp["title"], "title": text, "sticker": sp["emoji"],
                                              "blocks": [], "keep_seconds": 600}


async def b_bedtijd(x: dict, m: dict):
    text = fill(pick_line(m["texts"]["text"], _seed(x, "bedtijd")), x)
    voice = snd.galm(await speak(text, m, cache="{aftellen}" not in m["texts"]["text"]), m["galm"])
    box = snd.get(m["tunes"]["tune"], _day(x))
    return snd.under(voice, box, gain=0.35, lead=2.0, tail=1.8), {
        "kicker": "Bedtijd", "title": text, "sticker": "🌙", "blocks": [], "keep_seconds": 900}


async def b_ochtend(x: dict, m: dict):
    agenda = "; ".join(e["title"] if e["allday"] else f"{e['start']:%H:%M} {e['title']}"
                       for e in x["events_today"][:4]) or "niets bijzonders"
    prob = f", kans op neerslag {x['precip_prob']} procent" if x["precip_prob"] else ""
    school = "ja" if x["school_today"][0] else f"nee ({x['school_today'][1]})"
    facts = (f"Dag: {x['dag']} {x['datum']}. Weer vandaag: {_weather_line(x) or 'onbekend'}{prob}. "
             f"Buien komende 2 uur: {x['rain'].get('headline', 'droog')}. Agenda vandaag: {agenda}. "
             f"Afval vandaag aan de straat: {', '.join(x['waste_today']) or 'nee'}. School vandaag: {school}. "
             f"Aftellen: {x['aftellen'] or '-'}")
    fallback = f"Goedemorgen. Het is {x['dag']} {x['datum']}. Vandaag {_weather_line(x) or 'weer onbekend'}."
    text = await claude(m["texts"]["prompt"], facts, fallback)
    voice = snd.galm(await speak(text, m), m["galm"])
    j = snd.get(m["tunes"]["tune"], _day(x))
    return snd.chain(j, voice, snd.fade(j[: int(snd.RATE * 1.5)], out=0.8)), {
        "kicker": "Ochtendbericht", "title": f"{x['dag'].capitalize()} {x['datum']}", "sticker": "📻",
        "blocks": [{"type": "text", "text": text}], "keep_seconds": 900}


async def b_beursflits(x: dict, m: dict):
    stocks = await src.stocks()
    if not stocks:
        return None
    mv = sorted(stocks, key=lambda s: s["change_pct"], reverse=True)
    facts = "Koersen vandaag (dagverandering, maandverandering): " + "; ".join(
        f"{s['name']} {s['change_pct']:+.1f}% vandaag, {s['month_pct']:+.1f}% deze maand" for s in mv)
    fallback = (f"Ja, vooraan rijdt {mv[0]['name']}, {_pct(mv[0]['change_pct'])}. "
                f"Achteraan moet {mv[-1]['name']} lossen: {_pct(mv[-1]['change_pct'])}.")
    text = await claude(m["texts"]["prompt"], facts, fallback)
    voice = snd.galm(await speak(text, m), m["galm"])
    t, d = m["tunes"], _day(x)
    return snd.chain(snd.get(t["tune"], d), snd.under(voice, snd.get(t["bed"], d), gain=0.3, lead=0.4, tail=0.5),
                     snd.get(t["outro"], d), gap=0.05), {
        "kicker": "Beursflits", "title": f"{mv[0]['name']} {mv[0]['change_pct']:+.1f}%", "sticker": "🚴",
        "blocks": [{"type": "text", "text": text}], "keep_seconds": 900}


async def b_bui(x: dict, m: dict):
    rs = x["rain"]
    if not rs.get("rain"):
        return None
    soort = "een flinke bui" if rs["peak"] >= 4 else ("regen" if rs["peak"] >= 1 else "lichte regen")
    text = fill(pick_line(m["texts"]["text"], _seed(x, "bui")),
                {**x, "start": f"{rs['start']:%H:%M}", "eind": f"{rs['end']:%H:%M}", "soort": soort})
    voice = snd.galm(await speak(text, m), m["galm"])
    return snd.chain(snd.get(m["tunes"]["tune"], _day(x)), voice), {
        "kicker": "Buienomroep", "title": f"Bui om {rs['start']:%H:%M}", "sticker": "🌧️",
        "blocks": [{"type": "text", "text": text}], "keep_seconds": 900}


WASTE_SPOKEN = {"gft": "GFT", "pmd": "PMD"}  # the rest is said in lower case: papier, restafval


async def b_papa(x: dict, m: dict, demo: bool = False):
    """On collection days: which bin goes out, only for the kinds you picked."""
    wanted = {w.strip().lower() for w in m["texts"].get("soorten", "").split(",") if w.strip()}
    kinds = [w for w in x["waste_today"] if w.lower() in wanted]
    if not kinds and demo:
        kinds = ["gft"] if "gft" in wanted or not wanted else [sorted(wanted)[0]]
    if not kinds:
        return None
    said = [WASTE_SPOKEN.get(k.lower(), k.lower()) for k in kinds]
    afval = said[0] if len(said) == 1 else ", ".join(said[:-1]) + " en " + said[-1]
    text = fill(pick_line(m["texts"]["text"], _seed(x, "papa")),
                {**x, "afval": afval, "moet": "moet" if len(said) == 1 else "moeten"})
    text = text[:1].upper() + text[1:]
    voice = snd.galm(await speak(text, m, cache=True), m["galm"])
    return snd.chain(snd.get(m["tunes"]["tune"], _day(x)), voice, gap=0.08), {
        "kicker": "Afval", "title": text, "sticker": "🗑️", "blocks": [], "keep_seconds": 1800}


def _num(n: int) -> str:
    from .nlnum import words
    return "één" if n == 1 else words(n)


async def b_voetbal(x: dict, m: dict, match: dict, goal: dict | None, final: bool):
    us_s, them_s = ((match["home_score"], match["away_score"]) if match["we_home"]
                    else (match["away_score"], match["home_score"]))
    stand = f"{match['home']} {_num(match['home_score'])}, {match['away']} {_num(match['away_score'])}"
    uitslag = f"{match['us']} wint" if us_s > them_s else f"{match['us']} verliest" if us_s < them_s else "Gelijkspel"
    minute = (goal or {}).get("minute", "").split("'")[0].split("+")[0].strip()
    who = (goal or {}).get("player") or match["us"]
    vals = {**x, "plaats": match["venue"] or ("thuis" if match["we_home"] else "uit"), "stand": stand,
            "wij": match["us"], "zij": match["them"], "uitslag": uitslag,
            "wie": who + (" uit een strafschop" if (goal or {}).get("penalty") else ""),
            "wanneer": f"in de {minute}ste minuut" if minute.isdigit() else "zojuist"}
    kind = "einde" if final else "goal" if goal is None or goal.get("ours") else "tegen"
    seed = f"{match['id']}:{match['home_score']}:{match['away_score']}:{final}"
    text = fill(pick_line(m["texts"][kind], seed), vals)
    voice = snd.galm(await speak(text, m), m["galm"])
    t, d = m["tunes"], _day(x)
    title = f"{match['home']} {match['home_score']}-{match['away_score']} {match['away']}"
    return snd.chain(snd.get(t[kind], d), snd.under(voice, snd.get(t["bed"], d), gain=0.3, lead=0.2, tail=0.4),
                     gap=0.05), {
        "kicker": "Langs de lijn", "title": ("GOAL! " if kind == "goal" else "Einde: " if final else "") + title,
        "sticker": "⚽", "blocks": [{"type": "text", "text": text}], "keep_seconds": 900}


DEMO_MATCH = {"id": "demo", "home": "Thuisploeg", "away": "Tegenstander", "home_score": 1, "away_score": 0,
              "we_home": True, "us": "Thuisploeg", "them": "Tegenstander", "venue": "Amsterdam",
              "goals": [{"minute": "23'", "player": "", "ours": True, "penalty": False}]}


def _limit(sound: np.ndarray, m: dict, c: dict) -> np.ndarray:
    sound = sound * m["volume"]
    cap = int(snd.RATE * c["max_seconds"])
    return snd.fade(sound[:cap], out=0.6) if len(sound) > cap else sound


async def build(name: str, c: dict | None = None, at: dt.datetime | None = None,
                demo: bool = False) -> tuple[np.ndarray, dict] | None:
    """Build a moment's sound and card. `demo`: also when there is nothing to report
    (a test from the settings screen)."""
    c = c or conf()
    m = mconf(name, c)
    x = await context(c)
    if at:
        x["now"], x["tijd"] = at, klok(at)
    if name in ("school", "filmpje", "schermtijd", "eten"):
        res = await b_line(name, x, m)
    elif name == "bedtijd":
        res = await b_bedtijd(x, m)
    elif name == "papa":
        res = await b_papa(x, m, demo)
    elif name == "ochtend":
        res = await b_ochtend(x, m)
    elif name == "beursflits":
        res = await b_beursflits(x, m)
    elif name == "bui":
        if demo and not x["rain"].get("rain"):
            n = x["now"]
            x["rain"] = {"rain": True, "start": n + dt.timedelta(minutes=20), "end": n + dt.timedelta(minutes=50),
                         "peak": 2}
        res = await b_bui(x, m)
    elif name == "voetbal":
        team = c.get("team") or "Thuisploeg"
        match = await src.football_today() or {**DEMO_MATCH, "us": team, "home": team}
        res = await b_voetbal(x, m, match, (match.get("goals") or [None])[-1], False)
    else:
        return None
    return (_limit(res[0], m, c), res[1]) if res else None


# ------------------------------------------------------------------ scheduling and delivery
@dataclass
class Package:
    name: str
    pcm: bytes
    card: dict
    due: dt.datetime
    until: dt.datetime
    delivered: set = field(default_factory=set)


_ready: dict[str, Package] = {}
_state: dict = {"done": {}, "football": {}}


def _load_state():
    try:
        _state.update(json.loads(STATE_FILE.read_text()))
    except Exception:
        pass


def _save_state():
    today = src.real_now().date().isoformat()
    _state["done"] = {k: v for k, v in _state["done"].items() if v >= today}
    _state["football"] = dict(list(_state["football"].items())[-5:])
    STATE_FILE.write_text(json.dumps(_state))


_load_state()


def _queue(name: str, sound: np.ndarray, card: dict, due: dt.datetime, until: dt.datetime) -> Package:
    pkg = Package(name, snd.pcm(sound), {"moment": name, **card}, due, until)
    _ready[f"{name}:{due:%Y%m%d%H%M%S}"] = pkg
    log.info("moment %s ready for %s (%.1f s)", name, f"{due:%H:%M}", len(pkg.pcm) / 32000)
    return pkg


async def play_now(name: str, c: dict | None = None) -> Package | None:
    """Build a moment right away and send it to the displays (settings screen, Home Assistant)."""
    if name not in SPEC:
        return None
    res = await build(name, c, demo=True)
    if not res:
        return None
    n = src.now()
    return _queue(name, res[0], res[1], n - dt.timedelta(seconds=1), n + LATE)


def _days_ok_sync(days: str, d: dt.date) -> bool | None:
    """True/False, or None when it depends on school holidays (async)."""
    if days in ("", "dagelijks", "elke dag", "altijd"):
        return True
    if days in ("werkdagen", "ma-vr", "doordeweeks"):
        return d.weekday() < 5
    if days == "weekend":
        return d.weekday() >= 5
    if days == "schooldagen":
        return None if d.weekday() < 5 else False
    wanted = {SHORT[w[:2]] for w in days.replace(",", " ").split() if w[:2] in SHORT}
    return d.weekday() in wanted if wanted else True


async def days_ok(days: str, d: dt.date) -> bool:
    ok = _days_ok_sync(days, d)
    return (await src.school_day(d))[0] if ok is None else ok


async def _timed(n: dt.datetime):
    for name, at, days in configured():
        if at is None:
            continue
        due = dt.datetime.combine(n.date(), at, n.tzinfo)
        key = f"{name}:{due:%Y%m%d%H%M}"
        if key in _state["done"] or not (due - PREP <= n < due + LATE):
            continue
        _state["done"][key] = n.date().isoformat()
        _save_state()
        if not await days_ok(days, n.date()):
            continue
        try:
            res = await build(name, at=due)
        except Exception:
            log.exception("moment %s", name)
            continue
        if res:
            _queue(name, res[0], res[1], due, due + LATE)


def _quiet(n: dt.datetime) -> bool:
    from .chime import quiet
    return quiet(n)


async def _bui(n: dt.datetime):
    key = f"bui:{n:%Y%m%d}"
    if key in _state["done"] or _quiet(n) or n.hour < 7:
        return  # at most once a day, never at night
    pts = await src.rain()
    rs = src.rain_summary(pts) if pts else {"rain": False}
    if not rs.get("rain") or rs["peak"] < 0.3 or not (4 <= (rs["start"] - n).total_seconds() / 60 <= 40):
        return
    _state["done"][key] = n.date().isoformat()
    _save_state()
    if (res := await build("bui")):
        _queue("bui", res[0], res[1], n, n + dt.timedelta(minutes=15))


async def _voetbal(n: dt.datetime):
    match = await src.football_today()
    if not match:
        return
    if match["state"] == "in" or (match["state"] == "pre" and match["start"] - n < dt.timedelta(minutes=10)):
        match = await src.football_today(live=True) or match
    seen = _state["football"].get(match["id"], {"home": 0, "away": 0, "final": False})
    diff = match["home_score"] + match["away_score"] - seen["home"] - seen["away"]
    final = match["state"] == "post" and not seen["final"]
    if not (diff or final):
        return
    _state["football"][match["id"]] = {"home": match["home_score"], "away": match["away_score"],
                                       "final": match["state"] == "post"}
    _save_state()
    if _quiet(n) or (match["state"] == "post" and n - match["start"] > dt.timedelta(hours=3)):
        return  # at night, or a result we only learn about much later
    if diff <= 0 and not final:
        return  # a goal taken back (VAR): just remember the new score
    c = conf()
    m = mconf("voetbal", c)
    x = await context(c)
    goal = None if final else (match["goals"][-diff:] or [None])[-1]
    sound, card = await b_voetbal(x, m, match, goal, final)
    _queue("voetbal", _limit(sound, m, c), card, n, n + dt.timedelta(minutes=8))


async def tick():
    """Every minute from the hub's background loop."""
    n = src.now()
    for k in [k for k, p in _ready.items() if n > p.until]:
        _ready.pop(k)
    names = {name for name, _, _ in configured()}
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
        for _, at, days in configured():
            if at is None or _days_ok_sync(days, day) is False:
                continue
            due = dt.datetime.combine(day, at, t.tzinfo)
            if due > t and (best is None or due < best):
                best = due
    return best


def live_match() -> bool:
    m = src.peek(f"football:{src._team()}")
    return bool(m) and m.get("state") == "in" and "voetbal" in {n for n, _, _ in configured()}


def describe() -> list[dict]:
    """For the main panel: every moment and when it plays."""
    c = conf()
    out = []
    for name, sp in SPEC.items():
        m = c["moments"][name]
        when = ("bij een bui (max. 1× per dag)" if name == "bui" else "bij doelpunten" if name == "voetbal"
                else f"{m['time']} op ophaaldagen" if name == "papa" and m["time"]
                else "op verzoek" if not m["time"] else f"{m['time']} {m['days']}")
        out.append({"name": name, "title": sp["title"], "emoji": sp["emoji"],
                    "on": bool(m["on"]) and not c["paused"], "when": when if m["on"] else "uit"})
    return out
