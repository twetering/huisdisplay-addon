"""Jingles and beds for the audio moments.

Every sound has a name ('ster', 'speeldoos', 'goal', ...). By default it is a small
tune of our own, synthesised here. Put your own 16-bit WAV at
/share/huisdisplay/sounds/<name>.wav (or upload it in the panel) to replace it.

All sounds are float32 arrays at 16 kHz in -1..1; `pcm()` turns a mix into the
bytes the firmware plays. The firmware stops after 60 s, so keep moments shorter.
"""

from __future__ import annotations

import logging
import math
import re
from functools import lru_cache
from pathlib import Path

import numpy as np

from .config import settings

log = logging.getLogger("hub.sounds")
RATE = 16000

NAMES = {  # built-in slots -> what they are for (shown in the settings screen)
    "ochtend": "ochtendbericht", "ster": "naar school", "tv": "filmpjestijd", "uit": "schermtijd voorbij",
    "speeldoos": "bedtijd (onder de stem)", "piep": "afval aan de straat", "gong": "omroep-gong (eten)", "regen": "bui op komst",
    "sport": "Langs de lijn-tune", "goal": "doelpunt", "fluitconcert": "tegendoelpunt", "fluit": "eindsignaal",
    "publiek": "publiek (onder de verslaggever)", "flits": "flits-tune (beurs)",
    "motor": "motor/heli (onder de flits)", "flits_uit": "flits-afsluiter",
}
SAFE = re.compile(r"^[a-z0-9_]{1,24}$")


def sound_dirs() -> list[Path]:
    return [settings.data_dir / "sounds", Path("/share/huisdisplay/sounds")]


def _files(name: str) -> list[Path]:
    """Your WAVs for a slot: name.wav plus variants name-2.wav, name-3.wav ..."""
    out = []
    for d in sound_dirs():
        if d.exists():
            out += sorted(f for f in d.glob(f"{name}*.wav") if f.stem == name or re.fullmatch(rf"{name}-\d+", f.stem))
    return out


@lru_cache(maxsize=64)
def _load(path: str, mtime: float) -> np.ndarray | None:
    from .audio import _load_wav
    b = _load_wav(Path(path))
    return np.frombuffer(b, "<i2").astype(np.float32) / 32768 if b else None


def custom_names() -> set[str]:
    return {f.stem.split("-")[0] for d in sound_dirs() if d.exists() for f in d.glob("*.wav")}


def available() -> dict[str, dict]:
    """Every slot: built-in or your own, with how many variants you uploaded."""
    out = {n: {"desc": w, "builtin": True, "files": []} for n, w in NAMES.items()}
    for n in sorted(custom_names()):
        out.setdefault(n, {"desc": "eigen geluid", "builtin": False, "files": []})
        out[n]["files"] = [f.name for f in _files(n)]
    return out


# ------------------------------------------------------------------ synth building blocks
def _t(secs: float) -> np.ndarray:
    return np.arange(int(RATE * secs)) / RATE


def _hz(midi: float) -> float:
    return 440.0 * 2 ** ((midi - 69) / 12)


def _env(n: int, attack: float = 0.004, decay: float = 0.0, release: float = 0.02) -> np.ndarray:
    t = np.arange(n) / RATE
    e = np.minimum(t / attack, 1) if attack else np.ones(n)
    if decay:
        e = e * np.exp(-t * decay)
    r = int(RATE * release)
    if r and n > r:
        e[-r:] *= np.linspace(1, 0, r)
    return e


def _osc(freq: float, secs: float, kind: str = "square", duty: float = 0.5) -> np.ndarray:
    t = _t(secs)
    ph = (freq * t) % 1.0
    if kind == "square":
        return np.where(ph < duty, 1.0, -1.0) * 0.6
    if kind == "tri":
        return (4 * np.abs(ph - 0.5) - 1)
    if kind == "saw":
        return (2 * ph - 1) * 0.6
    if kind == "bell":  # sine with inharmonic partials
        return (np.sin(2 * math.pi * freq * t) + 0.4 * np.sin(2 * math.pi * freq * 2.76 * t)
                + 0.15 * np.sin(2 * math.pi * freq * 5.4 * t))
    return np.sin(2 * math.pi * freq * t)


def _note(midi: float | None, secs: float, kind: str = "square", amp: float = 0.25,
          decay: float = 0.0, duty: float = 0.5, attack: float = 0.004) -> np.ndarray:
    if midi is None:
        return np.zeros(int(RATE * secs))
    w = _osc(_hz(midi), secs, kind, duty)
    return w * _env(len(w), attack, decay) * amp


def _seq(notes: list[tuple[float | None, float]], beat: float, **kw) -> np.ndarray:
    return np.concatenate([_note(m, d * beat, **kw) for m, d in notes])


def _mix(*tracks: np.ndarray) -> np.ndarray:
    n = max(len(t) for t in tracks)
    out = np.zeros(n, np.float32)
    for t in tracks:
        out[:len(t)] += t
    return out


def _noise(secs: float, seed: int = 1) -> np.ndarray:
    return np.random.default_rng(seed).standard_normal(int(RATE * secs)).astype(np.float32)


def _lowpass(x: np.ndarray, a: float) -> np.ndarray:
    """One-pole low-pass, vectorised via an exponential kernel (a: 0..1, small = darker)."""
    k = a * (1 - a) ** np.arange(int(min(len(x), 6 / max(a, 1e-3))))
    return np.convolve(x, k)[:len(x)].astype(np.float32)


# ------------------------------------------------------------------ the default tunes (all our own)
def _ochtend() -> np.ndarray:
    """Radio-style morning sting: rising bell triad over a soft pad."""
    bells = _seq([(72, 1), (76, 1), (79, 1), (84, 3)], 0.16, kind="bell", amp=0.22, decay=3.0)
    pad = _mix(*(_note(m, 1.6, "tri", 0.05, attack=0.3) for m in (60, 64, 67)))
    return _mix(bells, pad)


def _ster() -> np.ndarray:
    """Power-up chiptune: a fast, bouncing arpeggio over an octave bass (an original tune)."""
    lead = [(72, 1), (76, 1), (79, 1), (84, 1), (79, 1), (76, 1)] * 2 + \
           [(74, 1), (77, 1), (81, 1), (86, 1), (81, 1), (77, 1)] + \
           [(76, 1), (79, 1), (83, 1), (88, 2), (None, 1), (88, 1), (91, 3)]
    beat = 0.075
    melody = _seq(lead, beat, kind="square", amp=0.16, duty=0.25)
    bass_n = [(48, 3), (60, 3)] * 2 + [(50, 3), (62, 3)] + [(52, 3), (64, 3), (55, 4)]
    bass = _seq(bass_n, beat, kind="tri", amp=0.32)
    return _mix(melody, bass)


def _tv() -> np.ndarray:
    """'TV on': a happy little fanfare that climbs and sparkles."""
    fan = _seq([(67, 1), (72, 1), (76, 1), (79, 2), (76, 1), (79, 4)], 0.11, kind="saw", amp=0.14, decay=1.5)
    sparkle = _seq([(None, 6), (91, 1), (96, 1), (100, 1), (103, 3)], 0.07, kind="bell", amp=0.1, decay=6)
    bass = _seq([(48, 4), (55, 6)], 0.11, kind="tri", amp=0.3)
    return _mix(fan, sparkle, bass)


def _uit() -> np.ndarray:
    """'Screen off': a descending power-down sweep and a soft thud."""
    t = _t(1.1)
    f = 900 * np.exp(-t * 2.6) + 60
    sweep = np.where((np.cumsum(f) / RATE) % 1 < 0.5, 1.0, -1.0) * 0.12 * np.linspace(1, 0.2, len(t))
    thud = _note(36, 0.35, "sine", 0.5, decay=9)
    return np.concatenate([sweep, thud])


def _speeldoos() -> np.ndarray:
    """Music box lullaby (an original melody in 3/4)."""
    mel = [(79, 1), (76, 1), (77, 1), (79, 2), (72, 1), (74, 1), (76, 1), (77, 1), (76, 3),
           (74, 1), (72, 1), (71, 1), (72, 3)]
    beat = 0.32
    m = _seq(mel, beat, kind="bell", amp=0.18, decay=2.2)
    acc = _seq([(60, 3), (55, 3), (57, 3), (53, 3), (55, 3), (48, 3)], beat, kind="bell", amp=0.07, decay=2.5)
    return _mix(m, acc)


def _regen() -> np.ndarray:
    """Raindrops (pitched plinks) over a distant rumble."""
    rng = np.random.default_rng(7)
    secs = 2.6
    out = np.zeros(int(RATE * secs), np.float32)
    for _ in range(26):
        at = int(rng.uniform(0, secs - 0.2) * RATE)
        drop = _note(rng.uniform(84, 100), 0.12, "sine", rng.uniform(0.05, 0.14), decay=40)
        out[at:at + len(drop)] += drop
    rumble = _lowpass(_noise(secs, 3), 0.01) * 1.6
    rumble *= np.sin(np.linspace(0, math.pi, len(rumble))) ** 2
    return _mix(out, rumble)


def _sport() -> np.ndarray:
    """Sports-radio sting: brassy rising stabs and a drum roll."""
    brass = _seq([(60, 1), (None, 0.5), (60, 0.5), (65, 1), (69, 1), (72, 3)], 0.13, kind="saw", amp=0.16, decay=1.2)
    brass2 = _seq([(64, 1), (None, 0.5), (64, 0.5), (69, 1), (72, 1), (76, 3)], 0.13, kind="saw", amp=0.1, decay=1.2)
    roll = _noise(0.9, 5) * 0.05 * np.abs(np.sin(np.linspace(0, 34 * math.pi, int(RATE * 0.9))))
    return _mix(brass, brass2, roll)


def _goal() -> np.ndarray:
    """Stadium horn plus a swell of crowd."""
    horn = _mix(_note(57, 1.4, "saw", 0.12, attack=0.05), _note(64, 1.4, "saw", 0.08, attack=0.05))
    return _mix(horn, _publiek(2.2, swell=True))


def _fluit() -> np.ndarray:
    """Referee whistle: three blasts, the last one long."""
    def blast(secs):
        t = _t(secs)
        f = 2900 + 120 * np.sin(2 * math.pi * 32 * t)  # the pea's trill
        w = np.sin(2 * math.pi * np.cumsum(f) / RATE) * 0.22
        return w * _env(len(w), 0.01, 0, 0.03)
    gap = np.zeros(int(RATE * 0.18))
    return np.concatenate([blast(0.25), gap, blast(0.25), gap, blast(0.9)])


def _publiek(secs: float = 6.0, swell: bool = False) -> np.ndarray:
    """Crowd murmur: band-limited noise with slow waves of loudness."""
    x = _lowpass(_noise(secs, 11), 0.18) - _lowpass(_noise(secs, 11), 0.02)
    t = _t(secs)
    lvl = 0.5 + 0.25 * np.sin(2 * math.pi * 0.31 * t) + 0.15 * np.sin(2 * math.pi * 0.77 * t)
    if swell:
        lvl = lvl * np.minimum(t / 0.4, 1) * np.exp(-t * 0.6) * 2.2
    return (x * lvl * 0.5).astype(np.float32)


def _flits() -> np.ndarray:
    """News-flash sting: a whoosh into four fast stabs."""
    t = _t(0.6)
    whoosh = _lowpass(_noise(0.6, 4), 0.05) * np.linspace(0, 1.4, len(t))
    stabs = _seq([(74, 0.5), (None, 0.25), (74, 0.5), (None, 0.25), (77, 0.5), (81, 2)], 0.12,
                 kind="square", amp=0.15, duty=0.3, decay=2.5)
    return np.concatenate([whoosh, _mix(stabs, _note(50, 0.8, "tri", 0.3, decay=3))])


def _motor(secs: float = 8.0) -> np.ndarray:
    """A motorbike idling alongside the race (bed under the flash)."""
    t = _t(secs)
    f = 38 + 4 * np.sin(2 * math.pi * 0.2 * t)
    ph = np.cumsum(f) / RATE
    w = np.where(ph % 1 < 0.2, 1.0, -0.25) * 0.15
    return _lowpass(w.astype(np.float32), 0.08) * 2.5 + _lowpass(_noise(secs, 9), 0.05) * 0.2


def _fluitconcert() -> np.ndarray:
    """A whistling crowd: many detuned whistles over the murmur."""
    rng = np.random.default_rng(13)
    secs = 2.4
    t = _t(secs)
    w = sum(np.sin(2 * math.pi * np.cumsum(rng.uniform(1800, 3200) + 200 * np.sin(2 * math.pi * rng.uniform(3, 9) * t)) / RATE)
            * rng.uniform(0.02, 0.06) for _ in range(9))
    return _mix(w * np.sin(np.linspace(0, math.pi, len(t))), _publiek(secs))


def _piep() -> np.ndarray:
    """A bin lorry reversing: three beeps, then a hydraulic hiss."""
    beep = _note(83, 0.32, "square", 0.22, duty=0.5, attack=0.005)
    gap = np.zeros(int(RATE * 0.22))
    hiss = _lowpass(_noise(0.7, 17), 0.5) * np.linspace(0.25, 0, int(RATE * 0.7))
    return np.concatenate([beep, gap, beep, gap, beep, np.zeros(int(RATE * 0.12)), hiss])


def _flits_uit() -> np.ndarray:
    return _seq([(81, 0.5), (77, 0.5), (74, 2)], 0.12, kind="square", amp=0.15, duty=0.3, decay=2.5)


_DEFAULTS = {"ochtend": _ochtend, "ster": _ster, "tv": _tv, "uit": _uit, "speeldoos": _speeldoos,
             "regen": _regen, "sport": _sport, "goal": _goal, "fluit": _fluit, "publiek": _publiek,
             "flits": _flits, "motor": _motor, "fluitconcert": _fluitconcert, "flits_uit": _flits_uit, "piep": _piep}


@lru_cache(maxsize=32)
def _default(name: str) -> np.ndarray:
    x = _DEFAULTS[name]()
    peak = float(np.max(np.abs(x))) or 1.0
    return (x / peak * 0.7).astype(np.float32)


def get(name: str, pick: int = 0) -> np.ndarray:
    """Your own WAV if you uploaded one (variants rotate with `pick`, e.g. the day), else our tune.
    An unknown or empty name gives silence."""
    files = _files(name) if name and SAFE.match(name) else []
    if files:
        f = files[pick % len(files)]
        x = _load(str(f), f.stat().st_mtime)
        if x is not None:
            return x
    if name == "gong":
        from .audio import station_gong
        return from_pcm(station_gong())
    if name in _DEFAULTS:
        return _default(name)
    return np.zeros(0, np.float32)


def galm(x: np.ndarray, amount: float, secs: float = 1.6) -> np.ndarray:
    """Hall reverb (station concourse): convolve with decaying, darkened noise."""
    if amount <= 0 or not len(x):
        return x
    n = int(RATE * secs)
    ir = _lowpass(_noise(secs, 21), 0.35) * np.exp(-np.arange(n) / RATE * 4.2)
    ir[: int(RATE * 0.012)] = 0  # pre-delay
    ir /= np.sqrt(np.sum(ir ** 2)) or 1
    size = len(x) + n
    nfft = 1 << (size - 1).bit_length()
    wet = np.fft.irfft(np.fft.rfft(x, nfft) * np.fft.rfft(ir, nfft), nfft)[:size].astype(np.float32)
    dry = np.concatenate([x, np.zeros(n, np.float32)])
    wet *= (np.max(np.abs(dry)) / (np.max(np.abs(wet)) or 1))
    out = dry * (1 - amount * 0.35) + wet * amount
    end = len(out)
    while end > len(x) and abs(out[end - 1]) < 1e-3:  # trim the silent tail
        end -= 1
    return out[:end + int(RATE * 0.05)]


# ------------------------------------------------------------------ mixing
def from_pcm(b: bytes | None) -> np.ndarray:
    return np.frombuffer(b or b"", "<i2").astype(np.float32) / 32768


def silence(secs: float) -> np.ndarray:
    return np.zeros(int(RATE * secs), np.float32)


def fade(x: np.ndarray, out: float = 0.4, inn: float = 0.0) -> np.ndarray:
    x = x.copy()
    o, i = int(RATE * out), int(RATE * inn)
    if o and len(x) > o:
        x[-o:] *= np.linspace(1, 0, o)
    if i and len(x) > i:
        x[:i] *= np.linspace(0, 1, i)
    return x


def under(voice: np.ndarray, bed: np.ndarray, gain: float = 0.18, lead: float = 0.6, tail: float = 0.8) -> np.ndarray:
    """Voice over a looped bed: the bed starts `lead` s early and fades out `tail` s after."""
    n = int(RATE * lead) + len(voice) + int(RATE * tail)
    if len(bed) == 0:
        return np.concatenate([silence(lead), voice, silence(tail)])
    reps = int(np.ceil(n / len(bed)))
    b = np.tile(bed, reps)[:n] * gain
    b = fade(b, out=tail, inn=0.3)
    out = b.copy()
    s = int(RATE * lead)
    out[s:s + len(voice)] += voice
    return out


def chain(*parts: np.ndarray, gap: float = 0.12) -> np.ndarray:
    g = silence(gap)
    seq = []
    for p in parts:
        if len(p):
            seq += [p, g]
    return np.concatenate(seq[:-1]) if seq else silence(0.1)


def to_wav(x: np.ndarray) -> bytes:
    import io
    import wave
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm(x))
    return b.getvalue()


def pcm(x: np.ndarray, max_secs: float = 55) -> bytes:
    if len(x) > int(RATE * max_secs):  # cut, with a short fade instead of a click
        x = fade(x[:int(RATE * max_secs)], out=0.8)
    peak = float(np.max(np.abs(x))) if len(x) else 0
    if peak > 0.99:
        x = x / peak * 0.99
    return (x * 32767).astype("<i2").tobytes()
