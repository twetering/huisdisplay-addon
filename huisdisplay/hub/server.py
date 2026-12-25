"""Hub HTTP server.

Device API
  GET  /api/frame?page=&nav=prev|next|ok   -> raw frame (headers describe it)
  POST /api/voice                          -> raw PCM in, answer frame out
  GET  /api/firmware.bin                   -> OTA image (version in X-Firmware)
Automation API (from Home Assistant)
  POST /api/card      {card JSON}          -> show a card on all displays
  POST /api/page      {"page": "afval"}    -> switch page
Developer
  GET  /                                   -> previews of every page
  GET  /preview/{page}.png
"""

from __future__ import annotations

import asyncio
import collections
import datetime as dt
import hashlib
import html
import ipaddress
import logging
import os
import time
from dataclasses import dataclass, field

from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse

from . import audio, chime, dinner, kerst, moments, pages, perf, power, sounds, sources, strava
from .card import paginate, render_card

# Heavy imports happen here, before the server accepts requests: imported lazily they
# froze the event loop (the anthropic SDK takes ~6 s to import on a HA Green).
try:
    from . import assistant as _assistant  # noqa: F401
except ImportError as e:  # optional: voice works only with its dependencies installed
    logging.getLogger("hub.server").warning("assistant unavailable: %s", e)
import chess  # noqa: E402,F401  (schaak page)
import numpy  # noqa: E402,F401  (audio, art)
from .config import settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("hub")
# httpx logs full URLs at INFO, including the secret calendar address: keep it quiet.
logging.getLogger("httpx").setLevel(logging.WARNING)
app = FastAPI(title="Huisdisplay hub")

CARD_TTL = 300  # seconds an answer stays on screen before going back to "Nu"


@dataclass
class Device:
    id: str
    page: str = "home"
    card: dict | None = None
    card_screen: int = 0
    card_until: float = 0
    battery: int | None = None
    usb: bool = True
    fw: str = ""
    last_seen: float = 0
    ip: str = ""
    host: str = ""
    chimed: set = field(default_factory=set)  # events this display already chimed for
    pending_chime: str | None = None          # asked for by a pushed card
    pending_audio: bytes | None = None        # intercom message or announcement, sent with the next frame
    history: list = field(default_factory=list)  # recent assistant turns for follow-up questions
    missed: int = 0                           # button presses the display had to merge (from X-Timing)
    heap_kb: int = 0                          # free heap on the display (from X-Timing)
    power_detail: str = ""                    # charger pins, USB host, battery mV (firmware >= 0.1.7)
    drain: power.DrainGuard = field(default_factory=power.DrainGuard)
    force_battery: bool = False               # says USB, but the battery drains: tell it to sleep
    last_nav: float = 0                       # last button press (battery: back to 'Nu' after a while)


devices: dict[str, Device] = {}


def device_from(req: Request) -> Device:
    did = req.headers.get("X-Device", "preview")
    d = devices.setdefault(did, Device(did))
    b = req.headers.get("X-Battery", "")
    if b:
        try:
            d.battery = int(b.split(",")[0])
        except ValueError:
            pass
    says_usb = req.headers.get("X-Power", "usb") == "usb"
    d.power_detail = req.headers.get("X-Power-Detail", "")
    pins = power.detail_power(d.power_detail)
    if pins is not None:  # firmware >= 0.1.7 sends its raw pins: trust those over its own verdict
        on_battery = not pins
        d.drain.update(False, None, False)
    else:
        charger = "chrg=1" in d.power_detail
        on_battery = d.drain.update(says_usb, d.battery if "X-Battery" in req.headers else None, charger)
    if on_battery and says_usb and not d.force_battery:
        log.warning("display %s says USB but its battery drains (%s): treating it as battery", d.id, d.power_detail)
        perf.note("power", f"zegt USB maar accu loopt leeg ({d.power_detail or 'oude firmware'})")
    d.force_battery = on_battery and says_usb
    d.usb = not on_battery
    d.fw = req.headers.get("X-Fw", d.fw)
    d.last_seen = time.time()
    if (tm := req.headers.get("X-Timing")):
        perf.record_device(d.page, tm)
        parts = tm.split(",")
        d.missed = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        d.heap_kb = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
    d.ip = req.client.host if req.client else ""
    if d.id not in ("preview", "test"):
        d.host = req.headers.get("host", "")  # how the display reaches us: also the LAN address for links
    return d


# Who may see previews and push cards: this machine, and Home Assistant itself
# (core + ingress live on the Supervisor network). Displays only need /api/frame,
# /api/voice and /api/firmware.bin.
_TRUSTED = [ipaddress.ip_network(n) for n in ("127.0.0.0/8", "::1/128", "172.30.32.0/23")]


def trusted(req: Request) -> bool:
    try:
        ip = ipaddress.ip_address(req.client.host if req.client else "")
    except ValueError:
        return False
    return any(ip in n for n in _TRUSTED)


def forbidden() -> Response:
    return HTMLResponse("<p style='font:16px system-ui;margin:40px'>Open het Huisdisplay via Home Assistant "
                        "(zijbalk → Huisdisplay).</p>", status_code=403)


def online(d: Device) -> bool:
    return time.time() - d.last_seen < (180 if d.usb else 1900)  # one missed poll is fine


def real_devices() -> list[Device]:
    return [d for d in devices.values() if d.id not in ("preview", "test")]


async def _publish_to_ha():
    """Mirror the display's state into Home Assistant entities (only when running as the add-on)."""
    devs = sorted(real_devices(), key=lambda d: d.last_seen, reverse=True)
    if not devs or not os.environ.get("SUPERVISOR_TOKEN"):
        return
    d = devs[0]
    seen = dt.datetime.fromtimestamp(d.last_seen, dt.timezone.utc).isoformat()
    ents = {
        "binary_sensor.huisdisplay_online": ("on" if online(d) else "off",
                                             {"device_class": "connectivity", "friendly_name": "Huisdisplay online"}),
        "sensor.huisdisplay_battery": (d.battery if d.battery is not None else "unknown",
                                       {"device_class": "battery", "unit_of_measurement": "%", "state_class": "measurement",
                                        "friendly_name": "Huisdisplay batterij"}),
        "sensor.huisdisplay_last_seen": (seen, {"device_class": "timestamp", "friendly_name": "Huisdisplay laatst gezien"}),
        "sensor.huisdisplay_page": (d.page, {"friendly_name": "Huisdisplay pagina", "icon": "mdi:tablet"}),
        "sensor.huisdisplay_firmware": (d.fw or "unknown", {"friendly_name": "Huisdisplay firmware", "icon": "mdi:chip",
                                                             "power": "usb" if d.usb else "accu",
                                                             "power_detail": d.power_detail}),
        "sensor.huisdisplay_render": _perf_entity(),
    }
    for eid, (state, attrs) in ents.items():
        await sources._client.post(f"{settings.ha_url}/api/states/{eid}", headers=sources._ha_headers(),
                                   json={"state": state, "attributes": attrs})


def _perf_entity():
    """Slowest page render (p95, ms) with per-page details as attributes."""
    snap = perf.snapshot()
    worst = max((r["p95_ms"] for r in snap["render"].values()), default=0)
    attrs = {"friendly_name": "Huisdisplay traagste pagina", "unit_of_measurement": "ms", "icon": "mdi:timer-sand",
             "state_class": "measurement", "memory_mb": snap["memory_mb"], "loop_blocked_max_ms": snap["loop_lag_max_ms"]}
    for page, r in snap["render"].items():
        attrs[f"{page}_ms"] = r["p95_ms"]
    for page, r in snap["device"].items():
        attrs[f"display_{page}_ms"] = r["p95_ms"]
    return worst, attrs


_last_ns_check = 0.0


async def _announcer():
    """Weekday mornings: fetch NS departures every minute, whatever page the display shows,
    and queue an announcement for each display. USB displays pick it up within 10 s."""
    global _last_ns_check
    if not audio.in_window(sources.now()) or time.time() - _last_ns_check < settings.announce_interval * 60 - 5:
        return
    _last_ns_check = time.time()
    await sources.trains()  # refreshes the 60 s cache
    for d in real_devices():
        if d.pending_audio is None and (ann := await audio.train_announcement(d)):
            show_card(d, ann[1])
            d.pending_audio = ann[0]
            log.info("announcement queued for %s: %s", d.id, ann[1]["title"])


async def _warm():
    await sources.warm(pages.current_mode())


async def _background():
    """Every minute: NS announcer (mornings) and mirror the display into HA.
    Every 5 minutes: warm the rain cache (it drives the page order) and the dinner suggestion."""
    tick = 0
    while True:
        jobs = (_warm, _announcer, moments.tick, _publish_to_ha) + ((dinner.ensure,) if tick % 5 == 0 else ())
        for job in jobs:
            try:
                r = job()
                if asyncio.iscoroutine(r):
                    await r
            except Exception:
                log.exception("background job %s", getattr(job, "__name__", job))
        tick += 1
        await asyncio.sleep(60)


async def handle_message(msg) -> int:
    """A message from Home Assistant (add-on stdin, or POST /api/say):
    "text"  or  {"say": "...", "from": "zolder", "card": {...}, "page": "...", "chime": "ding"}."""
    if isinstance(msg, str):
        msg = {"say": msg}
    targets = real_devices() or list(devices.values())
    if msg.get("moment"):
        pkg = await moments.play_now(str(msg["moment"]).lower())
        if not pkg:
            return 0
        log.info("moment %s on request", pkg.name)
        return len(targets)
    if msg.get("demo") == "omroep":
        pcm, card = await audio.demo_announcement()
        for d in targets:
            show_card(d, card)
            d.pending_audio = pcm
        return len(targets)
    if msg.get("page"):
        for d in targets:
            d.page, d.card = msg["page"], None
    if msg.get("card"):
        for d in targets:
            show_card(d, msg["card"])
    text = (msg.get("say") or "").strip()
    if text:
        sender = (msg.get("from") or "").strip()
        pcm = await audio.tts(text, msg.get("voice"))
        card = {"kicker": f"Intercom{' · ' + sender if sender else ''}", "title": text, "sticker": "📢",
                "blocks": [], "keep_seconds": 180}
        if len(text) > 60:  # long message: short title, full text below
            card["title"], card["blocks"] = f"Bericht{' van ' + sender if sender else ''}", [{"type": "text", "text": text}]
        for d in targets:
            show_card(d, card)
            d.pending_chime = msg.get("chime", "ding")
            d.pending_audio = pcm
        log.info("intercom to %d display(s): %s", len(targets), text[:60])
    elif msg.get("chime"):
        for d in targets:
            d.pending_chime = msg["chime"]
    return len(targets)


async def _stdin_reader():
    """hassio.addon_stdin delivers one JSON value per line on stdin."""
    import json
    import sys
    loop = asyncio.get_running_loop()
    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            return  # stdin closed
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            msg = line
        try:
            await handle_message(msg)
        except Exception:
            log.exception("stdin message failed")


@app.on_event("startup")
async def _startup():
    asyncio.create_task(_background())
    asyncio.create_task(perf.watchdog())
    if os.environ.get("SUPERVISOR_TOKEN"):
        asyncio.create_task(_stdin_reader())


@app.post("/api/jingle")
async def api_jingle(req: Request):
    """Upload your own announcement jingle (16-bit WAV) from the panel."""
    if not trusted(req):
        return forbidden()
    data = await req.body()
    name = req.query_params.get("name", "")
    if name and name not in sounds.NAMES:
        return Response("Onbekend geluid", status_code=400)
    target = (settings.data_dir / "sounds" / f"{name}.wav") if name else settings.data_dir / "jingle.wav"
    target.parent.mkdir(parents=True, exist_ok=True)
    if not data:
        target.unlink(missing_ok=True)
        return {"ok": True, "jingle": "standaard"}
    if len(data) > 3_000_000 or data[:4] != b"RIFF":
        return Response("Alleen WAV-bestanden tot 3 MB", status_code=400)
    tmp = settings.data_dir / "jingle.tmp.wav"
    tmp.write_bytes(data)
    if not audio._load_wav(tmp):
        tmp.unlink()
        return Response("Dit WAV-bestand kan ik niet lezen (16-bit PCM nodig)", status_code=400)
    tmp.replace(target)
    return {"ok": True, "jingle": "eigen"}


@app.get("/momenten")
async def momenten_page(req: Request):
    if not trusted(req):
        return forbidden()
    from . import moments_page
    return HTMLResponse(moments_page.html())


@app.get("/api/moments")
async def api_moments(req: Request):
    if not trusted(req):
        return forbidden()
    c = moments.conf()
    try:
        voices = await audio.voices()
    except Exception:
        voices = []
    names = {v["id"]: v["name"] for v in voices}
    roles = [{"id": k, "label": f"{label}: {names.get(getattr(settings, attr), getattr(settings, attr))}"}
             for k, (label, attr) in moments.ROLES.items()]
    spec = {n: {"title": sp["title"], "emoji": sp["emoji"], "event": sp.get("event", False),
                "texts": sp["texts"], "tunes": sp["tunes"]} for n, sp in moments.SPEC.items()}
    return {"conf": c, "spec": spec, "roles": roles, "voices": voices, "sounds": sounds.available()}


@app.post("/api/moments")
async def api_moments_save(req: Request, body: dict):
    if not trusted(req):
        return forbidden()
    return {"ok": True, "conf": moments.save_conf(body)}


@app.post("/api/moments/preview")
async def api_moments_preview(req: Request, body: dict):
    """Build a moment with the (unsaved) settings and return it as WAV, for the browser."""
    if not trusted(req):
        return forbidden()
    import urllib.parse
    name = str(body.get("name", ""))
    if name not in moments.SPEC:
        return Response("Onbekend moment", status_code=400)
    res = await moments.build(name, moments.validate(body.get("conf") or {}), demo=True)
    if not res:
        return Response("Niets te melden (bijv. geen koersen ingesteld).", status_code=404)
    card = res[1]
    text = next((b["text"] for b in card.get("blocks", []) if b.get("type") == "text"), card.get("title", ""))
    return Response(sounds.to_wav(res[0]), media_type="audio/wav",
                    headers={"X-Text": urllib.parse.quote(text), "Cache-Control": "no-store"})


@app.post("/api/moments/play")
async def api_moments_play(req: Request, body: dict):
    """Send a moment (with the settings on screen) to the displays now."""
    if not trusted(req):
        return forbidden()
    name = str(body.get("name", ""))
    if name not in moments.SPEC:
        return Response("Onbekend moment", status_code=400)
    pkg = await moments.play_now(name, moments.validate(body["conf"]) if body.get("conf") else None)
    if not pkg:
        return Response("Niets te melden (bijv. geen koersen ingesteld).", status_code=404)
    return {"ok": True, "seconds": round(len(pkg.pcm) / 32000, 1)}


@app.get("/api/sounds/{name}.wav")
async def api_sound_get(req: Request, name: str, v: int = 0):
    if not trusted(req):
        return forbidden()
    x = sounds.get(name, v)
    if not len(x):
        return Response(status_code=404)
    return Response(sounds.to_wav(x), media_type="audio/wav", headers={"Cache-Control": "no-store"})


@app.post("/api/sounds/{name}")
async def api_sound_put(req: Request, name: str, variant: int = 0):
    """Store a sound (16-bit WAV, converted by the settings screen). variant=1 adds name-2.wav, ..."""
    if not trusted(req):
        return forbidden()
    if not sounds.SAFE.match(name):
        return Response("Naam: alleen kleine letters, cijfers en _", status_code=400)
    data = await req.body()
    if len(data) > 3_000_000 or data[:4] != b"RIFF":
        return Response("Alleen WAV tot 3 MB", status_code=400)
    d = settings.data_dir / "sounds"
    d.mkdir(parents=True, exist_ok=True)
    target = d / f"{name}.wav"
    if variant and target.exists():
        i = 2
        while (d / f"{name}-{i}.wav").exists():
            i += 1
        target = d / f"{name}-{i}.wav"
    tmp = d / "upload.tmp"
    tmp.write_bytes(data)
    if not audio._load_wav(tmp):
        tmp.unlink()
        return Response("Dit WAV-bestand kan ik niet lezen (16-bit PCM nodig)", status_code=400)
    tmp.replace(target)
    return {"ok": True, "file": target.name}


@app.delete("/api/sounds/{name}")
async def api_sound_delete(req: Request, name: str):
    if not trusted(req):
        return forbidden()
    if not sounds.SAFE.match(name):
        return Response(status_code=400)
    d = settings.data_dir / "sounds"
    for f in list(d.glob(f"{name}.wav")) + list(d.glob(f"{name}-*.wav")):
        f.unlink()
    return {"ok": True}


@app.post("/api/say")
async def api_say(req: Request, body: dict):
    if not trusted(req):
        return forbidden()
    return {"ok": True, "devices": await handle_message(body)}


def firmware_version() -> str:
    f = settings.firmware_dir / "version.txt"
    return f.read_text().strip() if f.exists() else ""


RENDER_WAIT = 2.5  # seconds a page may wait for data that was never fetched


async def render_for(d: Device, page: str):
    ctx = pages.Ctx(battery=d.battery, usb=d.usb, page=page)
    if page == "answer" and d.card:
        c = render_card(d.card, d.card_screen, lambda cv: pages.header(cv, ctx, d.card.get("header", "Antwoord")))
        remaining = max(10, int(d.card_until - time.time()))
        return c, remaining
    fn = pages.PAGES.get(page, pages.page_home)
    sources.deadline.set(time.monotonic() + RENDER_WAIT)  # sources not ready by then: placeholder
    t0 = time.perf_counter()
    try:
        return await fn(ctx)
    except Exception as e:  # never leave the panel on a stack trace
        log.exception("page %s failed", page)
        perf.note("error", f"{page}: {e}"[:120])
        return await pages.page_message(ctx, pages.TITLES.get(page, page), f"Deze pagina gaf een fout: {e}")
    finally:
        perf.record_render(page, (time.perf_counter() - t0) * 1000)


def navigate(d: Device, nav: str):
    if d.page == "answer":
        if d.card and time.time() > d.card_until:
            d.page, d.card = "home", None
        elif nav == "ok" and d.card:
            n = len(paginate(d.card))
            if d.card_screen < n - 1:
                d.card_screen += 1
                d.card_until = time.time() + CARD_TTL
            else:
                d.page, d.card = "home", None
            return
        elif nav in ("next", "prev"):
            d.page, d.card = "home", None
            return
    order = pages.rotation()
    if d.page not in order and d.page != "answer":
        d.page = "home"
    if nav in ("next", "prev"):
        i = order.index(d.page) if d.page in order else 0
        d.page = order[(i + (1 if nav == "next" else -1)) % len(order)]
    elif nav == "ok":
        if d.page == "home" and pages.current_mode() == "koken" and (today := dinner.today()):
            show_card(d, today["card"])  # OK in cooking mode opens tonight's recipe
            return
        sources.invalidate("")  # OK on a normal page = refresh everything now
        d.page = d.page if d.page in order else "home"


def frame_response(canvas, next_s: int, d: Device, page: str, inm: str | None = None, extra: bytes = b"",
                   extra_headers: dict | None = None) -> Response:
    data = canvas.to_4bpp() if canvas.gray else canvas.to_1bpp()
    etag = '"' + hashlib.sha1(data).hexdigest()[:16] + '"'
    headers = {
        "X-Format": "4bpp" if canvas.gray else "1bpp",
        "X-Next": str(max(5, next_s or 60)),
        "X-Page": page,
        "ETag": etag,
        "Cache-Control": "no-store",
    }
    fw = firmware_version()
    if fw:
        headers["X-Firmware"] = fw
    if settings.hub_redirect:
        headers["X-Hub-Url"] = settings.hub_redirect
    if extra_headers:
        headers.update(extra_headers)
    if inm and inm == etag and not extra:
        return Response(status_code=304, headers=headers)
    return Response(content=data + extra, media_type="application/octet-stream", headers=headers)


@app.get("/api/perf")
async def api_perf(req: Request):
    """Render and display timings per page, event-loop blocking, memory (JSON)."""
    if not trusted(req):
        return forbidden()
    snap = perf.snapshot()
    snap["devices"] = {d.id: {"heap_kb": d.heap_kb, "missed": d.missed, "page": d.page} for d in real_devices()}
    return snap


async def kerst_frame(d: Device, nav: str, inm: str | None) -> Response | None:
    """The Christmas presents take over: every button opens them. None = back to normal handling."""
    stay, slot = kerst.step(nav, not d.usb, inm)
    if not stay or not (slot or kerst.sticky()):
        return None
    c, _ = await render_for(d, "kerst")
    stage = kerst.state()["stage"]
    wait = kerst.OPEN_S if stage == "opening" else 10 if d.usb else power.battery_wait(sources.now())
    extra = {"X-Refresh": "full"}
    sound = await asyncio.to_thread(kerst.audio, slot) if slot else b""
    if sound:
        extra["X-Audio-Bytes"] = str(len(sound))
    if d.force_battery:
        extra["X-Power-Mode"] = "battery"
    resp = frame_response(c, wait, d, "kerst", None if (nav or slot) else inm, extra=sound, extra_headers=extra)
    kerst.sent(resp.headers["ETag"], wait)
    if slot:
        log.info("kerst: %s (nav=%s)", stage, nav or "-")
    return resp


@app.get("/api/frame")
async def api_frame(req: Request, page: str = "home", nav: str = "", n: int = 1):
    d = device_from(req)
    if page in ("listening", "thinking"):
        c, n = await render_for(d, page)
        return frame_response(c, 60, d, d.page)
    if page and page not in ("answer",) and not nav and d.page != "answer":
        d.page = page if page in pages.PAGES else d.page
    if d.page == "answer" and d.card and time.time() > d.card_until:
        d.page, d.card = "home", None
    real = d.id not in ("preview", "test")
    if real and (kerst.starts() or kerst.unopened() or (kerst.active() and page == "kerst" and d.page != "answer")):
        d.page, d.card = "kerst", None  # presents at 10:00 (also right after a hub restart)
    if real and d.page == "kerst" and (kerst.active() or kerst.starts()):
        if (resp := await kerst_frame(d, nav, req.headers.get("If-None-Match"))):
            return resp
    if nav:
        d.last_nav = time.time()
    elif not d.usb and d.page not in ("answer", "home") and time.time() - d.last_nav > power.HOME_AFTER_S:
        d.page = "home"  # battery, nobody pressed a button for a while: show what matters now
    if nav:
        for _ in range(max(1, min(n, 12)) if nav in ("next", "prev") else 1):
            navigate(d, nav)  # several presses while the display was busy arrive as one request
    if real:
        for pkg in moments.take(d.id):
            show_card(d, pkg.card)
            d.pending_audio = (d.pending_audio or b"") + pkg.pcm
    c, n = await render_for(d, d.page)
    if nav == "ok" and d.page != "answer":
        n = 4  # OK = refresh: data comes in the background, look again shortly
    elif real and d.usb:
        n = min(n, 10)  # check often on USB: intercom messages arrive within seconds (unchanged = 304)
    elif not d.usb:  # battery: wake only when there is something worth showing (power.py)
        wait = power.battery_wait(sources.now(), pages.raining_soon())
        n = min(n, wait) if d.page == "answer" else wait
    extra = {}
    if real and (ch := await chime.decide(d)):
        extra["X-Chime"] = ch
    sound = b""
    if real and d.pending_audio:
        sound, d.pending_audio = d.pending_audio, None
        extra["X-Audio-Bytes"] = str(len(sound))
    inm = None if (nav or extra) else req.headers.get("If-None-Match")
    if d.force_battery:
        extra["X-Power-Mode"] = "battery"
    return frame_response(c, n, d, d.page, inm, extra=sound, extra_headers=extra or None)


@app.post("/api/voice")
async def api_voice(req: Request):
    d = device_from(req)
    pcm = await req.body()
    if d.page == "kerst" and kerst.unopened():
        return await kerst_frame(d, "ok", None)  # OK held a bit too long: that also opens the presents
    # Anyone on the wifi can reach this endpoint: cap the cost of a runaway client.
    now = time.time()
    while _voice_times and now - _voice_times[0] > 600:
        _voice_times.popleft()
    if len(_voice_times) >= 20:
        log.warning("voice rate limit hit from %s", d.ip)
        show_card(d, {"title": "Even pauze", "sticker": "⏳",
                      "blocks": [{"type": "text", "text": "Al heel veel vragen gesteld. Probeer het over een paar minuten weer."}],
                      "keep_seconds": 60})
        c, n = await render_for(d, d.page)
        return frame_response(c, n, d, d.page, extra=b"")
    _voice_times.append(now)
    from . import assistant  # imported lazily: optional dependencies
    card, audio = await assistant.handle_voice(pcm, req.headers.get("X-Audio", ""), d)
    dinner.remember(card)
    show_card(d, card)
    c, n = await render_for(d, d.page)
    extra_headers = {"X-Audio-Bytes": str(len(audio))} if audio else None
    return frame_response(c, n, d, d.page, extra=audio or b"", extra_headers=extra_headers)


_voice_times: collections.deque = collections.deque()


def show_card(d: Device, card: dict):
    if card.get("chime") in ("ding", "alert", "party", "soft"):
        d.pending_chime = card["chime"]
    if card.get("page") in pages.PAGES:
        d.page, d.card = card["page"], None
        return
    d.card = card
    d.card_screen = 0
    d.card_until = time.time() + card.get("keep_seconds", CARD_TTL)
    d.page = "answer"


@app.post("/api/card")
async def api_card(req: Request, card: dict):
    if not trusted(req):
        return forbidden()
    for d in real_devices() or devices.values():
        show_card(d, card)
    return {"ok": True, "devices": len(devices)}


@app.post("/api/page")
async def api_page(req: Request, body: dict):
    if not trusted(req):
        return forbidden()
    for d in devices.values():
        d.page, d.card = body.get("page", "home"), None
    return {"ok": True}


def lan_base(req: Request) -> str:
    """The hub's address as the display uses it (ingress requests come in on an internal one)."""
    host = next((d.host for d in real_devices() if getattr(d, "host", "")), "") or req.headers.get("host", "")
    return f"http://{host}" if host else ""


@app.get("/strava", response_class=HTMLResponse)
async def strava_page(req: Request):
    host = req.url.hostname or "localhost"
    if not strava.configured():
        body = ("<p>Maak een app op <a href='https://www.strava.com/settings/api'>strava.com/settings/api</a> "
                f"(Authorization Callback Domain: <code>{html.escape(host)}</code>) en vul "
                "<code>strava_client_id</code> en <code>strava_client_secret</code> in bij de add-on-instellingen.</p>")
    else:
        url = strava.authorize_url(str(req.url_for("strava_callback")))
        state = "Gekoppeld. Opnieuw koppelen kan altijd." if strava.connected() else "Nog niet gekoppeld."
        body = (f"<p>{state}</p><p><a class=btn href='{html.escape(url)}'>Koppel met Strava</a></p>"
                f"<p class=muted>Lukt het niet (<i>redirect_uri invalid</i>)? Zet in je Strava-app bij "
                f"<a href='https://www.strava.com/settings/api'>strava.com/settings/api</a> het "
                f"<b>Authorization Callback Domain</b> op <code>{html.escape(host)}</code>.</p>")
    return f"""<!doctype html><meta name=viewport content='width=device-width'><title>Strava</title>
<style>body{{font:16px/1.5 system-ui;margin:40px auto;max-width:560px;padding:0 16px}}.btn{{display:inline-block;background:#fc4c02;color:#fff;
padding:10px 16px;border-radius:8px;text-decoration:none;font-weight:600}}.muted{{color:#666;font-size:14px}}code{{background:#eee;padding:1px 5px;border-radius:4px}}</style>
<h2>Strava koppelen</h2>{body}"""


@app.get("/strava/callback", response_class=HTMLResponse)
async def strava_callback(code: str = "", state: str = "", error: str = ""):
    if error or not code:
        return f"<p>Niet gekoppeld: {html.escape(error or 'geen code')}</p>"
    try:
        who = await strava.finish_login(code, state)
    except Exception as e:
        log.warning("strava login failed: %s", e)
        return f"<p>Koppelen mislukt: {html.escape(str(e))}</p>"
    sources.invalidate("strava")
    return f"<!doctype html><style>body{{font:16px system-ui;margin:40px}}</style><h2>Gekoppeld met Strava</h2><p>Hoi {html.escape(who)}! De pagina Sport staat nu op het display.</p>"


@app.get("/api/firmware.bin")
async def api_firmware():
    f = settings.firmware_dir / "firmware.bin"
    if not f.exists():
        return Response(status_code=404)
    return Response(content=f.read_bytes(), media_type="application/octet-stream")


@app.get("/api/devices")
async def api_devices(req: Request):
    if not trusted(req):
        return forbidden()
    return [{"id": d.id, "page": d.page, "battery": d.battery, "usb": d.usb, "fw": d.fw, "ip": d.ip,
             "online": online(d), "seen_s_ago": round(time.time() - d.last_seen)} for d in real_devices()]


@app.get("/preview/{page}.png")
async def preview(req: Request, page: str, screen: int = 0, battery: int = 80, usb: bool = True, at: str = "",
                  day: str = "", card: str = ""):
    """Preview a page; ?at=07:30 (and ?day=2026-11-28) pretend it's another time; ?card= a demo card."""
    if not trusted(req):
        return forbidden()
    if at or day:
        n = sources.real_now()
        if day:
            n = n.replace(year=int(day[:4]), month=int(day[5:7]), day=int(day[8:10]))
        if at:
            n = n.replace(hour=int(at[:2]), minute=int(at[3:5]))
        sources.set_now(n)
    d = Device("preview", battery=battery, usb=usb)
    if page == "answer":
        d.card = DEMO_CARDS.get(card, _demo_card)
        d.card_screen = screen
        d.card_until = time.time() + 60
    c, _ = await render_for(d, page)
    return Response(content=c.preview_png(2), media_type="image/png")


def _ago(t: float) -> str:
    s = int(time.time() - t)
    return f"{s} s" if s < 90 else f"{s // 60} min" if s < 5400 else f"{s // 3600} u"


SOURCE_NAMES = {"ha:states": "Home Assistant", "ha:forecast:hourly": "Weer (uur)", "ha:forecast:daily": "Weer (dag)",
                "rain": "Buienradar", "trains": "NS", "waste": "Afvalkalender", "calendar": "Google Agenda",
                "ha:shopping": "Boodschappenlijst", "ha:reminders": "Herinneringen", "strava": "Strava",
                "ha:location": "Locatie (HA)"}


@app.get("/", response_class=HTMLResponse)
async def index(req: Request):
    """Control panel: shown in the Home Assistant sidebar through ingress (relative URLs!)."""
    if not trusted(req):
        return forbidden()
    t = int(time.time())
    img = lambda q, cap, cls="": (f"<figure class='{cls}'><img loading=lazy src='preview/{q}&t={t}' alt=''>"
                                  f"<figcaption>{html.escape(cap)}</figcaption></figure>")
    devs = real_devices()
    dev_rows = "".join(
        f"<tr><td><span class='dot {'ok' if online(d) else 'bad'}'></span>{'online' if online(d) else 'offline'}</td>"
        f"<td>{d.battery if d.battery is not None else '–'}%{' ⚡' if d.usb else ''}</td><td>{html.escape(d.fw or '–')}</td>"
        f"<td>{html.escape(pages.TITLES.get(d.page, d.page))}</td><td>{_ago(d.last_seen)} geleden</td>"
        f"<td class=muted>{html.escape(d.ip)}</td></tr>" for d in devs) or \
        "<tr><td colspan=6 class=muted>Nog geen display gezien sinds de start van de hub.</td></tr>"
    src_rows = "".join(
        f"<tr><td><span class='dot {'ok' if h['ok'] else 'bad'}'></span>{html.escape(SOURCE_NAMES.get(k, k))}</td>"
        f"<td>{_ago(h['t'])} geleden</td><td class=muted>{html.escape(h['error'])}</td></tr>"
        for k, h in sorted(sources.health.items(), key=lambda kv: (kv[1]['ok'], SOURCE_NAMES.get(kv[0], kv[0]))))
    snap = perf.snapshot()
    ms = lambda v, warn: f"<b style='color:var(--bad)'>{v} ms</b>" if v > warn else f"{v} ms"
    perf_rows = "".join(
        f"<tr><td>{html.escape(pages.TITLES.get(pg, pg))}</td><td>{ms(r['p95_ms'], 300)}</td><td class=muted>max {r['max_ms']} ms</td>"
        f"<td>{ms(snap['device'][pg]['p95_ms'], 4000) if pg in snap['device'] else '–'}</td>"
        f"<td class=muted>{r['slow']}× traag · {r['n']}×</td></tr>"
        for pg, r in sorted(snap["render"].items(), key=lambda kv: -kv[1]["p95_ms"]))
    ev_rows = "".join(f"<tr><td class=muted>{_ago(e['t'])} geleden</td><td>{html.escape(e['text'])}</td></tr>"
                      for e in reversed(snap["events"][-8:]))
    perf_html = (f"<h2>Snelheid</h2><div class=panel><table><tr class=muted><td>pagina</td><td>hub (p95)</td><td></td>"
                 f"<td>display (p95)</td><td></td></tr>{perf_rows or '<tr><td class=muted>Nog niets gemeten.</td></tr>'}</table>"
                 f"<p class=muted>Geheugen hub {snap['memory_mb']} MB · event loop max {snap['loop_lag_max_ms']} ms geblokkeerd"
                 f"{' · display ' + str(devs[0].heap_kb) + ' kB vrij' if devs and devs[0].heap_kb else ''}"
                 f"{' · ' + str(devs[0].missed) + ' knopdrukken samengevoegd' if devs and devs[0].missed else ''}</p>"
                 f"{'<table>' + ev_rows + '</table>' if ev_rows else ''}</div>")
    order = pages.rotation()
    day_imgs = "".join(img(f"home.png?at={a}", f"{lbl} · {a}") for a, lbl in
                       (("07:30", "Ochtend"), ("11:00", "Dag"), ("17:30", "Koken"), ("21:00", "Avond")))
    page_imgs = "".join(img(f"{p}.png?", pages.TITLES.get(p, p)) for p in order if p != "home")
    card_imgs = "".join(img(f"answer.png?card={k}", v.get("kicker") or v["title"]) for k, v in DEMO_CARDS.items())
    voice_imgs = img("listening.png?", "Ik luister") + img("thinking.png?", "Even denken")
    strava_state = "gekoppeld" if strava.connected() else ("klaar om te koppelen" if strava.configured() else "niet ingesteld")
    lan = lan_base(req)
    strava_link = f"<a href='{html.escape(lan)}/strava' target=_blank rel=noopener>Strava koppelen ↗</a>" if lan else ""
    return f"""<!doctype html><html lang=nl><meta charset=utf-8><meta name=viewport content='width=device-width'>
<meta http-equiv=refresh content=120><title>Huisdisplay</title>
<style>
:root{{--bg:#f4f5f2;--card:#fff;--ink:#16181a;--muted:#6a6f6b;--line:#dfe2dc;--ok:#2e7d32;--bad:#c62828;--paper:#e6e6df}}
@media (prefers-color-scheme:dark){{:root{{--bg:#111312;--card:#1b1d1c;--ink:#ecedea;--muted:#9aa09b;--line:#2c302d;--ok:#66bb6a;--bad:#ef5350}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font:14px/1.45 system-ui,-apple-system,sans-serif;padding:20px max(16px,env(safe-area-inset-left))}}
h1{{font-size:22px;margin:0 0 2px}}h2{{font-size:13px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);margin:28px 0 10px}}
.muted{{color:var(--muted)}}.top{{display:flex;justify-content:space-between;align-items:baseline;flex-wrap:wrap;gap:8px}}
.panel{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:6px 14px;overflow-x:auto}}
table{{border-collapse:collapse;width:100%}}td{{padding:8px 10px 8px 0;border-bottom:1px solid var(--line);white-space:nowrap}}tr:last-child td{{border:0}}
.dot{{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:8px}}.ok{{background:var(--ok)}}.bad{{background:var(--bad)}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:14px}}
figure{{margin:0}}img{{width:100%;aspect-ratio:4/3;display:block;background:var(--paper);border-radius:8px;border:1px solid var(--line);mix-blend-mode:normal}}
figcaption{{font-size:12px;color:var(--muted);margin-top:4px}}.cols{{display:grid;grid-template-columns:1fr 1fr;gap:14px}}
@media (max-width:760px){{.cols{{grid-template-columns:1fr}}}}a{{color:inherit}}
.chip{{padding:6px 11px;border:1px solid var(--line);border-radius:999px;background:var(--card);color:var(--ink);font:inherit;font-size:13px;cursor:pointer}}
.chip:hover,button:focus-visible{{border-color:var(--ink)}}
</style>
<div class=top><div><h1>Huisdisplay</h1><span class=muted>Hub {html.escape(firmware_version() and 'met firmware ' + firmware_version())} · modus {html.escape(pages.current_mode())} · Strava {strava_state}</span></div>
<div class=muted>{strava_link}</div></div>
{INTERCOM_HTML}
{moments_html()}
<div class=cols>
<div><h2>Display</h2><div class=panel><table>{dev_rows}</table></div></div>
<div><h2>Bronnen</h2><div class=panel><table>{src_rows or "<tr><td class=muted>Nog niets opgehaald.</td></tr>"}</table></div></div>
</div>
{perf_html}
<h2>Nu, door de dag</h2><div class=grid>{day_imgs}</div>
<h2>Pagina's (in de volgorde van nu)</h2><div class=grid>{page_imgs}</div>
<h2>Kaartjes</h2><div class=grid>{card_imgs}</div>
<h2>Spraak</h2><div class=grid>{voice_imgs}</div>
<p class=muted style='margin-top:24px'>Previews tonen live data. Deze pagina ververst elke twee minuten.</p>"""


INTERCOM_CHIPS = ("Het eten is klaar!", "Bedtijd, Thomas!", "Kom je even naar beneden?", "Tanden poetsen!")
def moments_html() -> str:
    """Panel: the audio moments at a glance, with a link to their settings screen."""
    rows = "".join(
        f"<tr><td>{m['emoji']} {html.escape(m['title'])}</td><td class=muted>{html.escape(m['when'])}</td></tr>"
        for m in moments.describe())
    return f"""<h2>Momenten</h2><div class=panel style='padding:14px'><table>{rows}</table>
<p style='margin:12px 0 0'><a href='momenten' style='display:inline-block;padding:8px 16px;border-radius:8px;background:var(--ink);color:var(--bg);text-decoration:none;font-weight:600'>Momenten instellen →</a>
<span class=muted style='margin-left:10px'>tijden, stemmen, teksten, prompts en geluiden</span></p></div>"""


INTERCOM_HTML = ("""<h2>Intercom</h2><div class=panel style='padding:14px'>
<form id=say style='display:flex;gap:8px;flex-wrap:wrap'>
<input id=say_text placeholder='Wat moet het display zeggen?' required style='flex:3 1 260px;padding:9px 11px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--ink);font:inherit'>
<input id=say_from placeholder='van (bijv. zolder)' style='flex:1 1 120px;padding:9px 11px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--ink);font:inherit'>
<button style='padding:9px 16px;border:0;border-radius:8px;background:var(--ink);color:var(--bg);font:inherit;font-weight:600;cursor:pointer'>Zeg het</button></form>
<div style='display:flex;gap:6px;flex-wrap:wrap;margin-top:10px'>
""" + "".join(f"<button class=chip data-say='{html.escape(t)}'>{html.escape(t)}</button>" for t in INTERCOM_CHIPS) + """
<button class=chip data-demo=omroep>🚆 Voorbeeld omroep</button>
<label class=chip style='cursor:pointer'>🎵 Eigen omroepdeuntje (WAV)<input id=jingle type=file accept='.wav,audio/wav' hidden></label></div>
<div id=say_msg class=muted style='margin-top:8px;min-height:1.2em'></div></div>
<script>
const post = async (body) => {
  const m = document.getElementById('say_msg'); m.textContent = 'Versturen…';
  try { const r = await fetch('api/say', {method:'POST', headers:{'content-type':'application/json'}, body: JSON.stringify(body)});
        m.textContent = r.ok ? 'Verstuurd. Op USB hoor je het binnen 10 seconden.' : 'Lukte niet (' + r.status + ')'; }
  catch (e) { m.textContent = 'Lukte niet: ' + e; }
};
document.getElementById('say').addEventListener('submit', e => { e.preventDefault();
  post({say: document.getElementById('say_text').value, from: document.getElementById('say_from').value});
  document.getElementById('say_text').value = ''; });
document.getElementById('jingle').addEventListener('change', async e => {
  const f = e.target.files[0]; if (!f) return;
  const m = document.getElementById('say_msg'); m.textContent = 'Uploaden…';
  const r = await fetch('api/jingle', {method:'POST', body: f});
  m.textContent = r.ok ? 'Deuntje opgeslagen. Druk op Voorbeeld omroep om het te horen.' : await r.text(); });
document.querySelectorAll('button.chip').forEach(b => b.addEventListener('click', () =>
  post(b.dataset.demo ? {demo: b.dataset.demo} : {say: b.dataset.say, from: document.getElementById('say_from').value})));
</script>
""")


_demo_card = {
    "query": "welke wijn past bij paddenstoelenrisotto?",
    "kicker": "Wijn",
    "title": "Een aardse rode of een romige witte",
    "accent": "aardse",
    "blocks": [{"type": "rows", "rows": [
        {"label": "Pinot Noir", "value": "aards, zachte tannine"},
        {"label": "Chardonnay", "value": "rijk, past bij de boter"},
        {"label": "Nebbiolo", "value": "houdt van paddenstoelen"}]}],
    "footer": "Tip: schenk de Pinot licht gekoeld, 14°",
}

# Examples of every block type, for the control panel.
DEMO_CARDS = {
    "wijn": _demo_card,
    "sint": {"query": "hoe lang nog tot pakjesavond?", "kicker": "Sinterklaas", "title": "Nog 9 nachtjes slapen", "sticker": "🎁",
             "blocks": [{"type": "countdown", "number": 9, "unit": "nachtjes", "label": "tot pakjesavond, vrijdag 5 december"},
                        {"type": "text", "text": "Vanavond je schoen zetten? Vergeet de wortel niet 🥕"}]},
    "dino": {"query": "wat is de grootste dinosaurus?", "kicker": "Dino's", "title": "Argentinosaurus was de reus",
             "accent": "Argentinosaurus", "sticker": "🦕",
             "blocks": [{"type": "bars", "bars": [{"label": "Argentinosaurus", "value": 35, "display": "35 m"},
                                                  {"label": "Diplodocus", "value": 26, "display": "26 m"},
                                                  {"label": "T. rex", "value": 12, "display": "12 m"},
                                                  {"label": "Bus", "value": 12, "display": "12 m"}]}]},
    "spreuk": {"kicker": "Spreuk van de dag", "title": "Over doorzetten",
               "blocks": [{"type": "quote", "text": "Ik heb het nog nooit gedaan, dus ik denk dat ik het wel kan.", "by": "Pippi Langkous"},
                          {"type": "progress", "number": 90, "label": "Jaar voorbij"}]},
    "dieren": {"query": "welk dier is het snelst?", "kicker": "Dieren", "title": "De slechtvalk wint", "sticker": "🏆",
               "blocks": [{"type": "emoji_row", "emojis": [{"emoji": "🦅", "label": "slechtvalk", "value": "390 km/u"},
                                                           {"emoji": "🐆", "label": "jachtluipaard", "value": "110"},
                                                           {"emoji": "🐎", "label": "paard", "value": "88"},
                                                           {"emoji": "🐢", "label": "schildpad", "value": "0,3"}]}]},
}


def main():
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
