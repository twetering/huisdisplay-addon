"""Christmas morning 2026: two presents on the display, opened with any button.

  wait      before START
  wrapped   at START the display shows two wrapped presents, with the arrival sound
  opening   a button was pressed: lids fly off (short), followed within seconds by
  open      the gift: 100 euro each, to invest for Christmas 2050

The stage is stored on disk, so an add-on restart doesn't spoil the surprise.
Sounds are your own WAVs (data/sounds/kerst_*.wav); without them, synth bells play.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import random
import time

import numpy as np

from . import sounds as snd
from . import sources as src
from .config import settings
from .render import BLACK, H, W, WHITE, Canvas, font

DAY = dt.date(2026, 12, 25)
START = dt.time(10, 0)
FILE = settings.data_dir / "kerst.json"
SOUND = {"wrapped": "kerst_aankomst", "opening": "kerst_openen", "open": "kerst_cadeau"}
OPEN_S = 5           # the opening picture stays this long (plus its sound)
CALM_S = 45          # just opened: ignore eager extra presses this long
SHOW_S = 2 * 3600    # the gift stays on screen this long, unless someone pages on
EARLY_S = 120        # a battery display that asks this much too early was woken by a button

_s: dict | None = None


def state() -> dict:
    global _s
    if _s is None:
        try:
            _s = json.loads(FILE.read_text())
        except (OSError, ValueError):
            _s = {}
        _s = {"stage": "wait", "at": 0, "etag": "", "next_at": 0, **_s}
    return _s


def _set(**kw):
    s = state()
    s.update(kw)
    try:
        FILE.write_text(json.dumps(s))
    except OSError:
        pass


def active() -> bool:
    return src.now().date() == DAY and state()["stage"] != "wait"


def starts() -> bool:
    n = src.now()
    return n.date() == DAY and n.time() >= START and state()["stage"] == "wait"


def unopened() -> bool:
    """Presents still to be opened: nothing else may take the screen."""
    return active() and state()["stage"] in ("wrapped", "opening")


def sticky() -> bool:
    return unopened() or (active() and time.time() - state()["at"] < SHOW_S)


def step(nav: str, battery: bool, inm: str | None) -> tuple[bool, str | None]:
    """Advance on a request from the display. Returns (stay on this page, sound slot)."""
    s, now = state(), time.time()
    stage = s["stage"]
    if stage == "wait":
        new = "wrapped"
    elif stage == "wrapped":
        # A short OK press that wakes the display arrives without nav: recognise it by its timing.
        seen = bool(inm) and inm == s["etag"]
        if nav or (battery and seen and now < s["next_at"] - EARLY_S):
            new = "opening"
        elif seen:
            return True, None
        else:
            new = "wrapped"  # the display never got the picture: send it again, with sound
    elif stage == "opening":
        new = "open"
    else:
        if not nav or now - s["at"] < CALM_S:
            return True, None
        if nav != "ok":
            return False, None
        new = "wrapped"  # OK: once more, for whoever missed it
    _set(stage=new, at=now, etag="")
    return True, SOUND[new]


def sent(etag: str, next_s: int):
    """Remember what the display has now and when it will ask again by itself."""
    _set(etag=etag, next_at=time.time() + next_s)


def audio(slot: str) -> bytes:
    x = snd.get(slot)
    return snd.pcm(x if len(x) else _bells(slot))


def _bells(slot: str) -> np.ndarray:
    """Without your own WAVs: Jingle Bells (1857, public domain) on bells."""
    if slot == SOUND["opening"]:
        return snd._seq([(m, 1) for m in range(60, 85, 2)], 0.12, kind="bell", amp=0.2, decay=3)
    tune = [(76, 1), (76, 1), (76, 2), (76, 1), (76, 1), (76, 2), (76, 1), (79, 1), (72, 1.5), (74, .5), (76, 4)]
    return snd.galm(snd._seq(tune, 0.24, kind="bell", amp=0.25, decay=2), 0.3)


# ------------------------------------------------------------------ drawing
def _names() -> tuple[str, str]:
    return settings.kid_name or "Jou", "Mama"


def _mid(c: Canvas, x: float, y: float, s: str, f, fill=BLACK):
    c.text((x, y), s, f, fill, anchor="ma")


def _snow(c: Canvas, n: int, y1: int, seed: int = 25):
    rng = random.Random(seed)
    for _ in range(n):
        x, y, r = rng.randrange(W), rng.randrange(y1), rng.choice((1, 1, 1, 2, 2, 3))
        c.d.ellipse((x - r, y - r, x + r, y + r), fill=WHITE)


def _bow(c: Canvas, x: int, y: int, s: float = 1.0):
    for sx in (-1, 1):
        pts = [(x, y), (x + sx * 34 * s, y - 24 * s), (x + sx * 40 * s, y - 2 * s), (x + sx * 30 * s, y + 7 * s)]
        c.d.polygon(pts, fill=WHITE)
        c.d.line(pts + [pts[0]], fill=BLACK, width=4, joint="curve")
    c.d.ellipse((x - 9 * s, y - 10 * s, x + 9 * s, y + 8 * s), fill=BLACK, outline=WHITE, width=2)


def _wrap(c: Canvas, x0: int, y0: int, x1: int, y1: int, dots: bool):
    """Wrapping paper: polka dots on white, or diagonal stripes."""
    c.rect(x0, y0, x1, y1, fill=WHITE, outline=BLACK, w=3)
    if dots:
        for j, y in enumerate(range(y0 + 12, y1 - 6, 16)):
            for x in range(x0 + 12 + (j % 2) * 9, x1 - 6, 18):
                c.d.ellipse((x - 3, y - 3, x + 3, y + 3), fill=BLACK)
    else:
        c.pattern(x0 + 3, y0 + 3, x1 - 3, y1 - 3, 9)


def _tag(c: Canvas, cx: int, cy: int, name: str):
    f = font(27, "serif")
    w = max(84, c.width(name, f) + 26)
    c.rect(cx - w // 2, cy - 19, cx + w // 2, cy + 19, fill=WHITE, outline=BLACK, w=3, r=8)
    c.text((cx, cy), name, f, BLACK, anchor="mm")


def _present(c: Canvas, cx: int, base: int, name: str, dots: bool):
    _wrap(c, cx - 66, base - 96, cx + 66, base, dots)
    c.rect(cx - 10, base - 96, cx + 10, base, fill=BLACK, outline=WHITE, w=2)
    _wrap(c, cx - 74, base - 118, cx + 74, base - 92, dots)
    c.rect(cx - 10, base - 118, cx + 10, base - 92, fill=BLACK, outline=WHITE, w=2)
    _bow(c, cx, base - 124)
    _tag(c, cx, base - 44, name)


def draw_wrapped() -> Canvas:
    c = Canvas(BLACK)
    _snow(c, 90, 230)
    c.d.ellipse((-140, 214, 300, 420), fill=WHITE)
    c.d.ellipse((130, 208, 560, 430), fill=WHITE)
    c.d.rectangle((0, 252, W, H), fill=WHITE)
    f = font(46, "serif")
    w = c.width("Vrolijk kerstfeest!", f)
    c.d.rectangle((200 - w // 2 - 8, 8, 200 + w // 2 + 8, 60), fill=BLACK)  # no snow behind the title
    _mid(c, 200, 4, "Vrolijk kerstfeest!", f, WHITE)
    a, b = _names()
    _present(c, 106, 252, a, True)
    _present(c, 294, 252, b, False)
    _mid(c, 200, 264, "Druk op de knop!", font(24, "sans", "Bold"))
    return c


def draw_opening() -> Canvas:
    c = Canvas()
    cx, cy = 200, 128
    for i in range(0, 32, 2):  # rays
        a0, a1 = i * math.pi / 16, (i + 1) * math.pi / 16
        c.d.polygon([(cx, cy), (cx + 400 * math.cos(a0), cy + 400 * math.sin(a0)),
                     (cx + 400 * math.cos(a1), cy + 400 * math.sin(a1))], fill=BLACK)
    a, b = _names()
    for x, name, dots, tilt in ((96, a, True, -1), (304, b, False, 1)):
        _wrap(c, x - 62, 206, x + 62, 292, dots)
        _tag(c, x, 250, name)
        lid = [(x - 66, 172 + tilt * 16), (x + 66, 172 - tilt * 16), (x + 70, 194 - tilt * 16), (x - 62, 194 + tilt * 16)]
        c.d.polygon(lid, fill=WHITE)
        c.d.line(lid + [lid[0]], fill=BLACK, width=4)
    c.d.ellipse((66, 38, 334, 158), fill=WHITE, outline=BLACK, width=5)
    c.text((200, 98), "Ho ho ho!", font(62, "serif"), BLACK, anchor="mm")
    return c


def draw_open() -> Canvas:
    c = Canvas(BLACK)
    _snow(c, 110, H)
    c.d.rectangle((50, 6, 350, 50), fill=BLACK)
    _mid(c, 200, 3, "Ho ho ho, hoera!", font(40, "serif"), WHITE)
    years = 2050 - DAY.year
    for cx, name in zip((102, 298), _names()):
        c.rect(cx - 94, 56, cx + 94, 238, fill=WHITE, outline=WHITE, r=10)
        c.rect(cx - 88, 62, cx + 88, 232, outline=BLACK, w=2, r=7)
        _mid(c, cx, 66, f"Voor {name}", font(28, "serif"))
        _mid(c, cx, 92, "€ 100", font(62, "sans", "Bold"))
        _mid(c, cx, 168, "om te investeren in", font(16, "sans", "SemiBold"))
        _mid(c, cx, 189, "Kerstmis 2050", font(28, "serif"))
    c.d.rectangle((0, 246, W, H), fill=WHITE)
    _mid(c, 200, 249, f"Nog {years} jaar geduld. Wat is het dan waard?", font(17, "sans", "Bold"))
    _mid(c, 200, 274, f"Rekenvoorbeeld: 5% per jaar = € {100 * 1.05 ** years:.0f}, 7% = € {100 * 1.07 ** years:.0f}",
         font(14, "sans", "Medium"))
    return c


DRAW = {"wait": draw_wrapped, "wrapped": draw_wrapped, "opening": draw_opening, "open": draw_open}


async def page_kerst(ctx):
    return DRAW[state()["stage"]](), 1800
