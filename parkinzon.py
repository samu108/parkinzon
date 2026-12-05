#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Parkinson-egérszűrő
===================

Kiszűri a kéz remegését (tremor) az egérmozgásból, a szándékos mozgást viszont
átengedi. Windowson külső csomag nélkül fut, Linuxon az 'evdev' csomag kell hozzá
(sudo apt install python3-evdev) és root jog (sudo), macOS-en a pyobjc-framework-Quartz
csomag (pip3 install pyobjc-framework-Quartz) és egyszeri engedély a Rendszerbeállításokban.

Működés röviden
---------------
A Parkinson-kór tipikus remegése 3-7 Hz körüli (leggyakrabban 4-6 Hz). A
szándékos kézmozgás ennél jóval lassabb, főleg 0-2 Hz. A program elfogja a
valódi egérmozgást (alacsony szintű Windows egér-hook), kicseréli a gyors
remegő összetevőt egy 4. rendű Bessel aluláteresztő szűrővel (nincs túllövés,
a kurzor nem fut át a célon), és a megtisztított pozícióba teszi a kurzort.

  * Nagyon gyors, nagy mozgásnál a szűrő automatikusan "kinyílik", hogy ne
    legyen késés (a remegés ilyenkor elhanyagolható a mozgáshoz képest).
  * Álló helyzetben egy apró holtsáv (hiszterézis) megakadályozza a pixelenkénti
    villogást.
  * A kattintás mindig oda esik, ahol a (szűrt) kurzor áll.

Gyorsbillentyűk (futás közben)
------------------------------
  Ctrl+Alt+F    szűrő be/ki (Windowson magas hang = be, mély = ki; Linuxon értesítés)
  Ctrl+Alt+Fel  erősebb szűrés (stabilabb, kicsit lassabb kurzor)   [Linuxon/Macen: Ctrl+Alt(Option)+E]
  Ctrl+Alt+Le   gyengébb szűrés (gyorsabb kurzor, kevesebb simítás) [Linuxon/Macen: Ctrl+Alt(Option)+G]
  Ctrl+Alt+Q    kilépés

Használat
---------
  python parkinson_eger_szuro.py                  indítás (mentett beállítással)
  Linuxon:  sudo python3 parkinson_eger_szuro.py  (root kell az egér átvételéhez)
  macOS-en: python3 parkinson_eger_szuro.py       (előtte: Rendszerbeállítások -> Adatvédelem és
            biztonság -> Kisegítő lehetőségek + Bevitel figyelése: engedélyezd a Terminált)
  python parkinson_eger_szuro.py --kalibralas     a saját remegés megmérése, majd
                                                  automatikus beállítás
  python parkinson_eger_szuro.py --erosseg eros   enyhe | kozepes | eros
  python parkinson_eger_szuro.py --teszt          önellenőrzés (bármely rendszeren)
  python parkinson_eger_szuro.py --alaphelyzet    mentett beállítások törlése

Ha a kurzor valamiért "beragadna": Ctrl+Alt+F (kikapcsolás) vagy Ctrl+Alt+Q,
a konzolablakban Ctrl+C, vagy egyszerűen zárja be az ablakot.

Megjegyzés: ez egy segédeszköz, nem orvosi eszköz, a kezelést nem helyettesíti.
"""

from __future__ import annotations

import argparse
import glob
import json
import math
import os
import selectors
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, fields

APP_NAME = "ParkinsonEgerSzuro"
IS_WIN = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")
IS_MAC = sys.platform == "darwin"

TICK_HZ = 250.0                  # a szűrő fix mintavételi frekvenciája
TICK = 1.0 / TICK_HZ

# 4. rendű Bessel szűrő két másodrendű szakaszának jósági tényezője.
# (Nincs túllövés ~1%, jó csillapítás a 4-6 Hz-es tartományban.)
BESSEL4_Q = (0.5219, 0.8055)


# ---------------------------------------------------------------------------
#  Beállítások
# ---------------------------------------------------------------------------

@dataclass
class Config:
    # A szűrő sarokfrekvenciája Hz-ben. Kisebb = erősebb szűrés, több késés.
    # 2.6 Hz körül a 5 Hz-es remegés kb. 24 dB-lel (~16x) gyengül.
    fp: float = 2.9
    # Gyors mozgásnál a szűrő megnyitása
    gyorsitas: bool = True
    gyorsitas_kuszob: float = 1300.0  # px/s e fölött kezd nyílni (átlagos célzás ez alatt marad)
    gyorsitas_nyereseg: float = 0.004  # Hz / (px/s)
    max_fp: float = 8.0
    # Holtsáv pixelben (az egész pixelre kerekítés villogása ellen)
    holtsav_px: float = 0.8
    # Hangjelzés be/kikapcsoláskor
    hang: bool = True
    # Utoljára mért remegési frekvencia (csak tájékoztató)
    mert_tremor_hz: float = 0.0


PRESETS = {
    "enyhe": 3.8,
    "kozepes": 2.9,
    "eros": 2.2,
}

FP_MIN, FP_MAX = 1.0, 6.0


def config_path() -> str:
    home = os.path.expanduser("~")
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user and sudo_user != "root":
        home = os.path.expanduser("~" + sudo_user)     # sudo alatt a valódi felhasználó mappája
    base = os.environ.get("APPDATA") or os.path.join(home, ".config")
    folder = os.path.join(base, APP_NAME)
    os.makedirs(folder, exist_ok=True)
    try:
        if sudo_user and os.environ.get("SUDO_UID"):
            os.chown(folder, int(os.environ["SUDO_UID"]), int(os.environ.get("SUDO_GID", "-1")))
    except (OSError, ValueError):
        pass
    return os.path.join(folder, "config.json")


def load_config() -> Config:
    cfg = Config()
    try:
        with open(config_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        names = {x.name for x in fields(Config)}
        for k, v in data.items():
            if k in names and isinstance(v, type(getattr(cfg, k))):
                setattr(cfg, k, v)
            elif k in names and isinstance(getattr(cfg, k), float) and isinstance(v, int):
                setattr(cfg, k, float(v))
    except (OSError, ValueError):
        pass
    cfg.fp = min(FP_MAX, max(FP_MIN, cfg.fp))
    return cfg


def save_config(cfg: Config) -> None:
    try:
        with open(config_path(), "w", encoding="utf-8") as f:
            json.dump(asdict(cfg), f, indent=2, ensure_ascii=False)
    except OSError:
        pass


# ---------------------------------------------------------------------------
#  Jelfeldolgozás (platformfüggetlen, ez a program lelke)
# ---------------------------------------------------------------------------

class _SVF:
    """Másodrendű aluláteresztő (TPT állapotváltozós szűrő).

    A állapotai fizikai mennyiségek (pozíció, sebesség jellegű), ezért a
    sarokfrekvencia menet közbeni változtatása nem okoz ugrást a kimeneten
    (a klasszikus biquad ezzel szemben nagy abszolút koordinátánál ugrana).
    """

    __slots__ = ("k", "ic1", "ic2")

    def __init__(self, q: float):
        self.k = 1.0 / q
        self.ic1 = 0.0
        self.ic2 = 0.0

    def reset(self, x: float) -> None:
        self.ic1 = 0.0
        self.ic2 = x

    def process(self, x: float, g: float) -> float:
        k = self.k
        a1 = 1.0 / (1.0 + g * (g + k))
        a2 = g * a1
        a3 = g * a2
        v3 = x - self.ic2
        v1 = a1 * self.ic1 + a2 * v3
        v2 = self.ic2 + a2 * self.ic1 + a3 * v3
        self.ic1 = 2.0 * v1 - self.ic1
        self.ic2 = 2.0 * v2 - self.ic2
        return v2


def filter_gain(freq: float, fp: float) -> float:
    """A szűrő erősítése (amplitúdóarány) adott frekvencián. 1 = átengedi."""
    m = 1.0
    r = freq / fp
    for q in BESSEL4_Q:
        m *= 1.0 / math.sqrt((1.0 - r * r) ** 2 + (r / q) ** 2)
    return m


class TremorFilter:
    """Kétdimenziós remegésszűrő változó lépésközzel."""

    def __init__(self, cfg: Config, scale: float = 1.0):
        self.cfg = cfg
        self.scale = scale      # bemeneti egység -> képpont (Linuxon: egér-lépés -> px)
        self.fp = cfg.fp
        self._sx = [_SVF(q) for q in BESSEL4_Q]
        self._sy = [_SVF(q) for q in BESSEL4_Q]
        self.speed = 0.0
        self.x = 0.0
        self.y = 0.0
        self.cur_fp = cfg.fp

    def reset(self, x: float, y: float) -> None:
        for s in self._sx:
            s.reset(x)
        for s in self._sy:
            s.reset(y)
        self.x, self.y = float(x), float(y)
        self.speed = 0.0
        self.cur_fp = self.fp

    def update(self, x: float, y: float, dt: float):
        dt = min(0.05, max(0.0005, dt))
        fp = self.fp
        if self.cfg.gyorsitas:
            boost = max(0.0, self.speed - self.cfg.gyorsitas_kuszob) * self.cfg.gyorsitas_nyereseg
            fp = min(self.cfg.max_fp, fp + boost)
        fp = min(fp, 0.4 / dt)
        self.cur_fp = fp
        g = math.tan(math.pi * fp * dt)

        ox, oy = x, y
        for s in self._sx:
            ox = s.process(ox, g)
        for s in self._sy:
            oy = s.process(oy, g)

        # A kimenet sebessége (ez már remegésmentes), kis simítással.
        inst = math.hypot(ox - self.x, oy - self.y) / dt * self.scale
        a = 1.0 - math.exp(-2.0 * math.pi * 3.0 * dt)
        self.speed += a * (inst - self.speed)
        self.x, self.y = ox, oy
        return ox, oy


def analyze_tremor(ts, xs, ys, fmin=2.5, fmax=9.0, step=0.1):
    """Remegés keresése a mért kurzorpozíciókban.

    ts: időbélyegek (s), xs/ys: pozíciók (px). Visszatérés: dict.
    """
    n = len(ts)
    if n < 100:
        return {"talalt": False, "ok": "kevés minta"}
    # Lassú összetevő (szándékos sodródás) kivonása mozgóátlaggal (~0.6 s).
    t0 = ts[0]
    t = [v - t0 for v in ts]
    dur = t[-1]
    if dur < 3.0:
        return {"talalt": False, "ok": "túl rövid mérés"}
    win = max(5, int(n * 0.6 / dur)) | 1
    half = win // 2

    def detrend(v):
        cs = [0.0]
        for a in v:
            cs.append(cs[-1] + a)
        out = []
        for i in range(n):
            lo, hi = max(0, i - half), min(n, i + half + 1)
            out.append(v[i] - (cs[hi] - cs[lo]) / (hi - lo))
        return out

    dx, dy = detrend(xs), detrend(ys)
    # Hann-ablak
    w = [0.5 - 0.5 * math.cos(2 * math.pi * i / (n - 1)) for i in range(n)]
    sw = sum(w)

    freqs = []
    f = fmin
    while f <= fmax + 1e-9:
        freqs.append(round(f, 3))
        f += step
    amps = []
    for f in freqs:
        om = 2 * math.pi * f
        tot = 0.0
        for d in (dx, dy):
            re = im = 0.0
            for i in range(n):
                v = w[i] * d[i]
                ang = om * t[i]
                re += v * math.cos(ang)
                im += v * math.sin(ang)
            tot += (2.0 * re / sw) ** 2 + (2.0 * im / sw) ** 2
        amps.append(math.sqrt(tot))

    peak_i = max(range(len(freqs)), key=lambda i: amps[i])
    peak_f, peak_a = freqs[peak_i], amps[peak_i]
    srt = sorted(amps)
    median = srt[len(srt) // 2] or 1e-9
    ratio = peak_a / median
    found = (3.0 <= peak_f <= 8.0) and ratio >= 3.0 and peak_a >= 0.25
    return {
        "talalt": found,
        "frekvencia": peak_f,
        "amplitudo_px": peak_a,
        "kiemelkedes": ratio,
    }


def recommend_fp(freq: float, amp_px: float, target_px: float = 0.6) -> float:
    """Olyan sarokfrekvencia, amellyel a maradék remegés kb. target_px alá esik."""
    need = target_px / max(amp_px, 1e-6)
    if need >= 1.0:
        return FP_MAX if FP_MAX < 3.8 else 3.8
    lo, hi = FP_MIN, FP_MAX
    for _ in range(60):
        mid = (lo + hi) / 2
        if filter_gain(freq, mid) > need:
            hi = mid
        else:
            lo = mid
    return round(min(3.8, max(FP_MIN, lo)), 2)


# ---------------------------------------------------------------------------
#  Önteszt (szintetikus remegés + szándékos mozgás)
# ---------------------------------------------------------------------------

def _min_jerk(t, t0, dur, dist):
    tau = min(1.0, max(0.0, (t - t0) / dur))
    return dist * (10 * tau ** 3 - 15 * tau ** 4 + 6 * tau ** 5)


def selftest() -> int:
    import random

    rnd = random.Random(7)
    ok_all = True

    def check(name, cond, info=""):
        nonlocal ok_all
        ok_all &= bool(cond)
        print(f"  [{'OK ' if cond else 'HIBA'}] {name} {info}")

    print("Önteszt: a szűrő viselkedése szintetikus adatokon")

    def run(fp, sig_fn, secs, jitter=0.0, boost=True):
        cfg = Config(fp=fp, gyorsitas=boost)
        flt = TremorFilter(cfg)
        x0, y0 = sig_fn(0.0)
        flt.reset(x0, y0)
        t = 0.0
        out = []
        while t < secs:
            dt = TICK * (1 + rnd.uniform(-jitter, jitter))
            t += dt
            x, y = sig_fn(t)
            fx, fy = flt.update(x, y, dt)
            out.append((t, x, y, fx, fy))
        return out

    # 1) Nyugalmi remegés: 5 Hz, 10 px amplitúdó
    for name, fp in PRESETS.items():
        out = run(fp, lambda t: (500 + 10 * math.sin(2 * math.pi * 5 * t),
                                 400 + 7 * math.sin(2 * math.pi * 5 * t + 1)), 6.0, 0.15)
        tail = [o for o in out if o[0] > 3.0]
        amp = max(math.hypot(o[3] - 500, o[4] - 400) for o in tail)
        ref = max(math.hypot(o[1] - 500, o[2] - 400) for o in tail)
        db = 20 * math.log10(ref / max(amp, 1e-9))
        print(f"  {name:8s} fp={fp:.1f} Hz: 5 Hz remegés {ref:.1f} px -> {amp:.2f} px ({db:.0f} dB)")
        check(f"remegés csillapítása ({name})", db >= (10 if name == 'enyhe' else 16))

    # 2) Lassú szándékos mozgás remegéssel: 300 px 0.8 s alatt
    def move(t):
        tr = 8 * math.sin(2 * math.pi * 5.2 * t)
        return 200 + _min_jerk(t, 0.5, 0.8, 300) + tr, 300 + 0.6 * tr

    clean = lambda t: (200 + _min_jerk(t, 0.5, 0.8, 300), 300 + 0.0 * t)
    out = run(2.9, move, 4.0, 0.0)
    ref = run(2.9, clean, 4.0, 0.0)
    fin = out[-1]
    check("a kurzor célba ér", abs(fin[3] - 500) < 1.0 and abs(fin[4] - 300) < 1.0,
          f"(végpont {fin[3]:.1f}, {fin[4]:.1f})")
    over = max(o[3] for o in out) - 500
    check("nincs érdemi túllövés", over < 6.0, f"({over:.1f} px)")
    # Késés: mikor éri el a szűrt jel a félutat a tiszta (remegésmentes) mozgáshoz képest?
    t_true = next(o[0] for o in ref if o[1] >= 350)
    t_filt = next(o[0] for o in out if o[3] >= 350)
    print(f"  késés a mozgás közepén: {(t_filt - t_true) * 1000:.0f} ms")
    check("a késés elfogadható", (t_filt - t_true) < 0.30)
    # Maradék remegés a mozgás közben: a remegéses és a tiszta mozgás szűrt kimenetének különbsége
    resid = max(math.hypot(a[3] - b[3], a[4] - b[4]) for a, b in zip(out, ref) if a[0] > 0.8)
    rawwob = max(math.hypot(a[1] - b[1], a[2] - b[2]) for a, b in zip(out, ref) if a[0] > 0.8)
    check("mozgás közben a remegés kiszűrődik", resid < rawwob / 6, f"({rawwob:.1f} px -> {resid:.2f} px)")

    # 3) Gyors átmozdulás: a gyorsítás csökkenti a késést
    flick = lambda t: (100 + _min_jerk(t, 0.3, 0.18, 900), 500.0)
    def flick_lag(boost):
        o = run(2.9, flick, 1.5, 0.0, boost)
        tt = next(v[0] for v in o if v[1] >= 550)
        tf = next(v[0] for v in o if v[3] >= 550)
        return (tf - tt) * 1000
    l_off, l_on = flick_lag(False), flick_lag(True)
    print(f"  gyors mozdulat késése: {l_off:.0f} ms (gyorsítás nélkül) -> {l_on:.0f} ms (gyorsítással)")
    check("gyors mozgásnál kisebb a késés", l_on < l_off * 0.8)
    o = run(2.9, flick, 1.5, 0.0, True)
    check("gyors mozdulat végén nincs nagy túllövés", max(v[3] for v in o) - 1000 < 25)

    # 4) Álló helyzet, nincs elsodródás
    out = run(2.9, lambda t: (640.0, 360.0), 3.0, 0.2)
    check("álló kézzel nincs elsodródás", abs(out[-1][3] - 640) < 1e-6 and abs(out[-1][4] - 360) < 1e-6)

    # 5) Nagy abszolút koordináta, hirtelen sarokfrekvencia-változás: nincs ugrás
    flt = TremorFilter(Config(fp=2.9))
    flt.reset(3800, 2100)
    prev = None
    worst = 0.0
    for i in range(500):
        flt.speed = 0.0 if i < 250 else 3000.0   # kényszerített gyorsítás
        fx, fy = flt.update(3800, 2100, TICK)
        worst = max(worst, abs(fx - 3800), abs(fy - 2100))
    check("a paraméter-váltás nem okoz kurzorugrást", worst < 0.01, f"(max eltérés {worst:.5f} px)")

    # 6) Remegés-elemző
    ts, xs, ys = [], [], []
    t = 0.0
    while t < 10.0:
        t += 0.005 * (1 + rnd.uniform(-0.2, 0.2))
        n = rnd.gauss(0, 0.15)
        ts.append(t)
        xs.append(round(800 + 3.0 * math.sin(2 * math.pi * 5.3 * t) + 20 * math.sin(0.3 * t) + n))
        ys.append(round(500 + 2.0 * math.sin(2 * math.pi * 5.3 * t + 0.7) + n))
    res = analyze_tremor(ts, xs, ys)
    check("remegés felismerése", res["talalt"] and abs(res["frekvencia"] - 5.3) <= 0.3,
          f"({res.get('frekvencia')} Hz, {res.get('amplitudo_px', 0):.1f} px)")
    fp = recommend_fp(res["frekvencia"], res["amplitudo_px"])
    print(f"  javasolt sarokfrekvencia: {fp} Hz")
    # Remegésmentes mérés: nem szabad hamis találat
    ys2 = [round(500 + rnd.gauss(0, 0.3)) for _ in ts]
    xs2 = [round(800 + 20 * math.sin(0.3 * t)) for t in ts]
    res2 = analyze_tremor(ts, xs2, ys2)
    check("remegésmentes mérésnél nincs téves riasztás", not res2["talalt"])

    # 6b) Relatív (Linux) szűrőmag: 125 Hz-es egérlépésekből, 250 Hz-es szűréssel
    core = RelFilterCore(Config(fp=2.9))
    t, last_pos, ex_err = 0.0, (0, 0), 0.0
    next_ev = 0.0
    worst_out = 0.0
    while t < 6.0:
        t += TICK
        if t >= next_ev:
            next_ev += 0.008
            px = round(10 * math.sin(2 * math.pi * 5 * t))
            py = round(6 * math.sin(2 * math.pi * 5 * t + 1))
            core.feed(True, px - last_pos[0])
            core.feed(False, py - last_pos[1])
            last_pos = (px, py)
        core.tick(TICK)
        if t > 3.0:
            worst_out = max(worst_out, math.hypot(core.ex, core.ey))
    check("Linux-mag: a remegés kiszűrődik (10 px -> ?)", worst_out < 2.0, f"({worst_out:.2f} lépés)")
    core2 = RelFilterCore(Config(fp=2.9))
    for i in range(125):
        core2.feed(True, 4)
        for _ in range(2):
            core2.tick(TICK)
    for _ in range(500):
        core2.tick(TICK)
    check("Linux-mag: a tényleges mozgás pontosan megérkezik", core2.ex == 500 and core2.ey == 0,
          f"(kimenet {core2.ex}, elvárt 500)")
    core2.set_enabled(False)
    core2.set_enabled(True)
    check("Linux-mag: újrakapcsolás után tiszta lap", core2.ex == 0 and core2.rx == 0.0)

    # 7) Analitikus és szimulált csillapítás egyezik
    print("  Csillapítás 5 Hz-nél: " + ", ".join(
        f"{k}: {20 * math.log10(filter_gain(5.0, v)):.0f} dB" for k, v in PRESETS.items()))

    print("\nEREDMÉNY:", "minden teszt rendben" if ok_all else "VAN HIBÁS TESZT")
    return 0 if ok_all else 1


# ---------------------------------------------------------------------------
#  Windows-specifikus rész
# ---------------------------------------------------------------------------

if IS_WIN:
    import ctypes
    import threading
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    winmm = ctypes.WinDLL("winmm")

    LRESULT = ctypes.c_ssize_t
    HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

    class MSLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("pt", wintypes.POINT),
            ("mouseData", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    WH_MOUSE_LL = 14
    WM_MOUSEMOVE = 0x0200
    WM_HOTKEY = 0x0312
    LLMHF_INJECTED = 0x01
    LLMHF_LOWER_IL_INJECTED = 0x02
    PM_REMOVE = 0x0001
    QS_ALLINPUT = 0x04FF
    MOD_ALT, MOD_CONTROL, MOD_NOREPEAT = 0x0001, 0x0002, 0x4000
    SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77
    SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79

    user32.SetWindowsHookExW.argtypes = (ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD)
    user32.SetWindowsHookExW.restype = wintypes.HHOOK
    user32.CallNextHookEx.argtypes = (wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
    user32.CallNextHookEx.restype = LRESULT
    user32.UnhookWindowsHookEx.argtypes = (wintypes.HHOOK,)
    user32.UnhookWindowsHookEx.restype = wintypes.BOOL
    user32.GetCursorPos.argtypes = (ctypes.POINTER(wintypes.POINT),)
    user32.GetCursorPos.restype = wintypes.BOOL
    user32.SetCursorPos.argtypes = (ctypes.c_int, ctypes.c_int)
    user32.SetCursorPos.restype = wintypes.BOOL
    user32.RegisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT)
    user32.RegisterHotKey.restype = wintypes.BOOL
    user32.UnregisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int)
    user32.UnregisterHotKey.restype = wintypes.BOOL
    user32.PeekMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT,
                                    wintypes.UINT, wintypes.UINT)
    user32.PeekMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = (ctypes.POINTER(wintypes.MSG),)
    user32.DispatchMessageW.argtypes = (ctypes.POINTER(wintypes.MSG),)
    user32.DispatchMessageW.restype = LRESULT
    user32.MsgWaitForMultipleObjects.argtypes = (wintypes.DWORD, ctypes.c_void_p, wintypes.BOOL,
                                                 wintypes.DWORD, wintypes.DWORD)
    user32.MsgWaitForMultipleObjects.restype = wintypes.DWORD
    user32.GetSystemMetrics.argtypes = (ctypes.c_int,)
    user32.GetSystemMetrics.restype = ctypes.c_int
    kernel32.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    def _set_dpi_aware() -> None:
        """Fizikai pixelkoordináták kellenek, különben skálázásnál elcsúszik a kurzor."""
        try:
            user32.SetProcessDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
            if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):  # per-monitor v2
                return
        except (AttributeError, OSError):
            pass
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
            return
        except (AttributeError, OSError):
            pass
        try:
            user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass

    def _cursor():
        p = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(p))
        return p.x, p.y

    def _beep(freq: int, ms: int = 90) -> None:
        def _b():
            try:
                import winsound
                winsound.Beep(freq, ms)
            except Exception:
                pass
        threading.Thread(target=_b, daemon=True).start()

    class MouseTremorApp:
        HK_TOGGLE, HK_STRONGER, HK_WEAKER, HK_QUIT = 1, 2, 3, 4
        RESYNC_PX = 4

        def __init__(self, cfg: Config):
            self.cfg = cfg
            self.filter = TremorFilter(cfg)
            self.enabled = True
            self.running = True
            self.raw_x = self.raw_y = 0.0
            self.set_x = self.set_y = 0
            self._errors = 0
            self._hook = None
            self._proc = HOOKPROC(self._hook_proc)   # referencia megtartása (GC ellen)
            self._update_bounds()

        # -- segédek ---------------------------------------------------------
        def _update_bounds(self):
            self.vx0 = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
            self.vy0 = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
            self.vx1 = self.vx0 + user32.GetSystemMetrics(SM_CXVIRTUALSCREEN) - 1
            self.vy1 = self.vy0 + user32.GetSystemMetrics(SM_CYVIRTUALSCREEN) - 1

        def _sync_to_cursor(self):
            x, y = _cursor()
            self.raw_x, self.raw_y = float(x), float(y)
            self.set_x, self.set_y = x, y
            self.filter.reset(x, y)

        def _say(self, text: str):
            print(text, flush=True)

        def _beep(self, f):
            if self.cfg.hang:
                _beep(f)

        # -- egér-hook ----------------------------------------------------------
        def _hook_proc(self, n_code, w_param, l_param):
            try:
                if n_code == 0 and w_param == WM_MOUSEMOVE and self.enabled:
                    info = ctypes.cast(l_param, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                    if not (info.flags & (LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED)):
                        # A rendszer a pt-t a kurzor aktuális helye + elmozdulás
                        # alapján számolja, így a különbség a valódi elmozdulás.
                        cx, cy = _cursor()
                        self.raw_x += info.pt.x - cx
                        self.raw_y += info.pt.y - cy
                        self.raw_x = min(self.vx1, max(self.vx0, self.raw_x))
                        self.raw_y = min(self.vy1, max(self.vy0, self.raw_y))
                        return 1   # az eredeti, remegős mozgást elnyeljük
            except Exception:
                self._errors += 1
                if self._errors > 20:      # biztonsági kapcsoló: inkább kikapcsol
                    self.enabled = False
            return user32.CallNextHookEx(self._hook, n_code, w_param, l_param)

        # -- szűrés lépésenként (250 Hz) --------------------------------------
        def _step(self, dt: float):
            if not self.enabled:
                return
            cx, cy = _cursor()
            if abs(cx - self.set_x) > self.RESYNC_PX or abs(cy - self.set_y) > self.RESYNC_PX:
                # Valaki más (program, kijelzőváltás, képernyőszél) mozgatta a kurzort.
                self._update_bounds()
                self._sync_to_cursor()
                return
            fx, fy = self.filter.update(self.raw_x, self.raw_y, dt)
            h = self.cfg.holtsav_px
            nx = self.set_x if abs(fx - self.set_x) <= h else int(round(fx))
            ny = self.set_y if abs(fy - self.set_y) <= h else int(round(fy))
            if nx != self.set_x or ny != self.set_y:
                user32.SetCursorPos(nx, ny)
                self.set_x, self.set_y = nx, ny

        # -- gyorsbillentyűk -----------------------------------------------------
        def _register_hotkeys(self):
            mod = MOD_CONTROL | MOD_ALT | MOD_NOREPEAT
            keys = [(self.HK_TOGGLE, 0x46, "Ctrl+Alt+F"), (self.HK_STRONGER, 0x26, "Ctrl+Alt+Fel"),
                    (self.HK_WEAKER, 0x28, "Ctrl+Alt+Le"), (self.HK_QUIT, 0x51, "Ctrl+Alt+Q")]
            for hid, vk, name in keys:
                if not user32.RegisterHotKey(None, hid, mod, vk):
                    self._say(f"  Figyelem: a(z) {name} billentyűt már használja másik program.")

        def _on_hotkey(self, hid: int):
            if hid == self.HK_TOGGLE:
                self.enabled = not self.enabled
                if self.enabled:
                    self._sync_to_cursor()
                self._say("Szűrő: " + ("BE" if self.enabled else "KI"))
                self._beep(880 if self.enabled else 440)
            elif hid in (self.HK_STRONGER, self.HK_WEAKER):
                f = 0.9 if hid == self.HK_STRONGER else 1.1
                self.cfg.fp = round(min(FP_MAX, max(FP_MIN, self.cfg.fp * f)), 2)
                self.filter.fp = self.cfg.fp
                at = 20 * math.log10(filter_gain(5.0, self.cfg.fp))
                self._say(f"Sarokfrekvencia: {self.cfg.fp:.2f} Hz  (5 Hz-es remegés csillapítása: {at:.0f} dB)")
                self._beep(660 if hid == self.HK_STRONGER else 760)
            elif hid == self.HK_QUIT:
                self.running = False

        # -- fő ciklus ---------------------------------------------------------
        def run(self):
            _set_dpi_aware()
            winmm.timeBeginPeriod(1)
            try:
                self._update_bounds()
                self._sync_to_cursor()
                hmod = kernel32.GetModuleHandleW(None)
                self._hook = user32.SetWindowsHookExW(WH_MOUSE_LL, self._proc, hmod, 0)
                if not self._hook:
                    raise OSError(f"Nem sikerült az egér-hook telepítése (hibakód: {ctypes.get_last_error()}).")
                self._register_hotkeys()
                self._say(f"Remegésszűrő fut. Sarokfrekvencia: {self.cfg.fp:.2f} Hz  "
                          f"(5 Hz-es remegés csillapítása: {20 * math.log10(filter_gain(5.0, self.cfg.fp)):.0f} dB)")
                self._say("  Ctrl+Alt+F: be/ki | Ctrl+Alt+Fel/Le: erősebb/gyengébb | Ctrl+Alt+Q: kilépés")
                self._beep(880)

                msg = wintypes.MSG()
                nxt = last = time.perf_counter()
                while self.running:
                    now = time.perf_counter()
                    wait_ms = max(0, int(math.ceil((nxt - now) * 1000.0)))
                    user32.MsgWaitForMultipleObjects(0, None, False, wait_ms, QS_ALLINPUT)
                    while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                        if msg.message == WM_HOTKEY:
                            self._on_hotkey(int(msg.wParam))
                        else:
                            user32.TranslateMessage(ctypes.byref(msg))
                            user32.DispatchMessageW(ctypes.byref(msg))
                    now = time.perf_counter()
                    if now >= nxt:
                        self._step(now - last)
                        last = now
                        nxt += TICK
                        if nxt < now - 0.05:       # ha le voltunk maradva, nem pótolunk
                            nxt = now + TICK
            finally:
                for hid in (self.HK_TOGGLE, self.HK_STRONGER, self.HK_WEAKER, self.HK_QUIT):
                    user32.UnregisterHotKey(None, hid)
                if self._hook:
                    user32.UnhookWindowsHookEx(self._hook)
                winmm.timeEndPeriod(1)
                save_config(self.cfg)
                self._say("Leállítva, az egér újra normálisan működik.")

    # -- kalibráció ------------------------------------------------------------
    def calibrate(cfg: Config, seconds: float = 12.0) -> None:
        _set_dpi_aware()
        winmm.timeBeginPeriod(1)
        try:
            print("\nKALIBRÁLÁS - a saját remegés megmérése")
            print("Fogja meg az egeret úgy, ahogy szokta, és tartsa NYUGODTAN a kezét,")
            print(f"nem kell szándékosan mozgatni. A mérés {seconds:.0f} másodpercig tart.")
            for i in (3, 2, 1):
                print(f"  indul: {i}", flush=True)
                time.sleep(1)
            print("  MÉRÉS... (tartsa nyugodtan az egeret)", flush=True)
            _beep(880, 120)
            ts, xs, ys = [], [], []
            t0 = time.perf_counter()
            nxt = t0
            while True:
                now = time.perf_counter()
                if now - t0 >= seconds:
                    break
                x, y = _cursor()
                ts.append(now)
                xs.append(float(x))
                ys.append(float(y))
                nxt += 0.005
                time.sleep(max(0.0, nxt - time.perf_counter()))
            _beep(660, 200)
            print("  Kiértékelés...", flush=True)
            res = analyze_tremor(ts, xs, ys)
            if res.get("talalt"):
                f, a = res["frekvencia"], res["amplitudo_px"]
                fp = recommend_fp(f, a)
                cfg.fp = fp
                cfg.mert_tremor_hz = f
                save_config(cfg)
                print(f"\n  Mért remegés: {f:.1f} Hz, kb. {a:.1f} pixel kitérés.")
                print(f"  Beállított sarokfrekvencia: {fp:.2f} Hz "
                      f"(a remegés ~{20 * math.log10(filter_gain(f, fp)):.0f} dB-lel gyengül). Elmentve.")
            else:
                print("\n  Nem találtam határozott remegést ebben a mérésben")
                print(f"  ({res.get('ok', 'a kitérés túl kicsi vagy nem szabályos')}).")
                print("  A jelenlegi beállítás megmarad. Ha remeg a keze, próbálja újra úgy, hogy az")
                print("  egér alatt van a keze, és tartsa nyugodtan a kezét.")
        finally:
            winmm.timeEndPeriod(1)


# ---------------------------------------------------------------------------
#  Linux-specifikus rész (evdev + uinput)
# ---------------------------------------------------------------------------

VIRT_NAME = "Parkinson-szuro virtualis eger"


class RelFilterCore:
    """Relatív (egér-lépés alapú) szűrőmag. Nem függ az operációs rendszertől,
    ezért tesztelhető. A nyers mozgást összegzi, a szűrt pozíció és az eddig
    kiadott pozíció különbségét adja ki egész lépésekben."""

    def __init__(self, cfg: Config, scale: float = 1.0):
        self.cfg = cfg
        self.filter = TremorFilter(cfg, scale)
        self.enabled = True
        self.reset()

    def reset(self) -> None:
        self.rx = self.ry = 0.0
        self.ex = self.ey = 0
        self.filter.reset(0.0, 0.0)

    def set_enabled(self, on: bool) -> None:
        if on and not self.enabled:
            self.reset()
        self.enabled = on

    def feed(self, is_x: bool, value: int) -> None:
        if is_x:
            self.rx += value
        else:
            self.ry += value

    def tick(self, dt: float):
        fx, fy = self.filter.update(self.rx, self.ry, dt)
        h = self.cfg.holtsav_px
        dx = 0 if abs(fx - self.ex) <= h else int(round(fx - self.ex))
        dy = 0 if abs(fy - self.ey) <= h else int(round(fy - self.ey))
        self.ex += dx
        self.ey += dy
        return dx, dy


def _linux_notify(cfg: Config, text: str) -> None:
    print(text, flush=True)
    if not cfg.hang:
        return
    try:
        sys.stdout.write("\a")
        sys.stdout.flush()
        cmd = ["notify-send", "-t", "1200", "Parkinson-egérszűrő", text]
        sudo_uid = os.environ.get("SUDO_UID")
        if os.geteuid() == 0 and sudo_uid:
            cmd = ["sudo", "-u", "#" + sudo_uid, "env",
                   f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{sudo_uid}/bus"] + cmd
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _import_evdev():
    try:
        import evdev
        return evdev
    except ImportError:
        print("Hiányzik az 'evdev' csomag. Telepítés:\n"
              "  sudo apt install python3-evdev\n"
              "vagy:\n"
              "  sudo pip3 install evdev --break-system-packages")
        return None


def _find_devices(evdev, paths=None):
    ec = evdev.ecodes
    mice, keyboards, denied = [], [], 0
    # Közvetlenül a /dev/input-ot nézzük, mert az evdev.list_devices() egyes verziói
    # kihagyják az olvashatatlan eszközöket, így a jogosultsági hiba rejtve maradna.
    candidates = paths or sorted(glob.glob("/dev/input/event*")) or evdev.list_devices()
    for path in candidates:
        try:
            dev = evdev.InputDevice(path)
        except PermissionError:
            denied += 1
            continue
        except OSError:
            continue
        if VIRT_NAME in dev.name:
            dev.close()
            continue
        caps = dev.capabilities()
        keys = caps.get(ec.EV_KEY, [])
        rels = caps.get(ec.EV_REL, [])
        if ec.REL_X in rels and ec.REL_Y in rels and ec.BTN_LEFT in keys:
            mice.append(dev)
        elif ec.KEY_LEFTCTRL in keys and ec.KEY_F in keys and not paths:
            keyboards.append(dev)
        else:
            dev.close()
    return mice, keyboards, denied


class LinuxMouseApp:
    def __init__(self, cfg: Config, paths=None, scale: float = 1.0):
        self.cfg = cfg
        self.paths = paths
        self.core = RelFilterCore(cfg, scale)
        self.running = True
        self.mods = set()

    def _make_uinput(self, evdev, mice):
        ec = evdev.ecodes
        try:
            return evdev.UInput.from_device(*mice, name=VIRT_NAME)
        except Exception:
            rel = [ec.REL_X, ec.REL_Y, ec.REL_WHEEL, ec.REL_HWHEEL]
            for name in ("REL_WHEEL_HI_RES", "REL_HWHEEL_HI_RES"):
                if hasattr(ec, name):
                    rel.append(getattr(ec, name))
            keys = [ec.BTN_LEFT, ec.BTN_RIGHT, ec.BTN_MIDDLE, ec.BTN_SIDE, ec.BTN_EXTRA]
            return evdev.UInput({ec.EV_KEY: keys, ec.EV_REL: rel}, name=VIRT_NAME)

    def _handle_mouse(self, events, ui, ec):
        wrote = False
        for ev in events:
            if ev.type == ec.EV_SYN:
                if wrote:
                    ui.syn()
                    wrote = False
                continue
            if ev.type == ec.EV_REL and ev.code in (ec.REL_X, ec.REL_Y) and self.core.enabled:
                self.core.feed(ev.code == ec.REL_X, ev.value)
                continue
            ui.write(ev.type, ev.code, ev.value)
            wrote = True
        if wrote:
            ui.syn()

    def _handle_keys(self, events, ec):
        ctrl = {ec.KEY_LEFTCTRL, ec.KEY_RIGHTCTRL}
        alt = {ec.KEY_LEFTALT, ec.KEY_RIGHTALT}
        for ev in events:
            if ev.type != ec.EV_KEY:
                continue
            if ev.code in ctrl | alt:
                (self.mods.add if ev.value else self.mods.discard)(ev.code)
                continue
            if ev.value != 1 or not (self.mods & ctrl) or not (self.mods & alt):
                continue
            if ev.code == ec.KEY_F:
                self.core.set_enabled(not self.core.enabled)
                _linux_notify(self.cfg, "Szűrő: " + ("BE" if self.core.enabled else "KI"))
            elif ev.code in (ec.KEY_E, ec.KEY_G):
                f = 0.9 if ev.code == ec.KEY_E else 1.1
                self.cfg.fp = round(min(FP_MAX, max(FP_MIN, self.cfg.fp * f)), 2)
                self.core.filter.fp = self.cfg.fp
                at = 20 * math.log10(filter_gain(5.0, self.cfg.fp))
                _linux_notify(self.cfg, f"Sarokfrekvencia: {self.cfg.fp:.2f} Hz (5 Hz-es remegés: {at:.0f} dB)")
            elif ev.code == ec.KEY_Q:
                self.running = False

    def run(self) -> int:
        evdev = _import_evdev()
        if evdev is None:
            return 1
        ec = evdev.ecodes
        mice, keyboards, denied = _find_devices(evdev, self.paths)
        if not mice:
            if denied or os.geteuid() != 0:
                print("Nincs jogosultság az egér eszközökhöz. Indítsd így:\n"
                      f"  sudo python3 {os.path.basename(sys.argv[0])}\n"
                      "(VS Code futtatógombjával nem megy, mert az nem root.)")
            else:
                print("Nem találtam egeret. Megadhatod kézzel: --eszkoz /dev/input/eventN")
            return 1
        if not os.path.exists("/dev/uinput"):
            print("Nincs /dev/uinput. Próbáld: sudo modprobe uinput")
            return 1

        ui = None
        grabbed = []
        sel = selectors.DefaultSelector()
        try:
            try:
                ui = self._make_uinput(evdev, mice)
            except PermissionError:
                print("A /dev/uinput eléréséhez root kell. Indítsd így:\n"
                      f"  sudo python3 {os.path.basename(sys.argv[0])}")
                return 1
            time.sleep(0.6)    # hagyjuk, hogy az asztal felismerje a virtuális egeret, mielőtt átvesszük a valódit
            for d in mice:
                try:
                    d.grab()
                    grabbed.append(d)
                except OSError as e:
                    print(f"Nem sikerült kizárólagosan átvenni: {d.name} ({e}) - kihagyva.")
            if not grabbed:
                print("Egyetlen egeret sem sikerült átvenni (talán másik program fogja).")
                return 1
            for d in grabbed + keyboards:
                sel.register(d.fd, selectors.EVENT_READ, d)

            print("Remegésszűrő fut ({}).".format(", ".join(d.name for d in grabbed)))
            print(f"  Sarokfrekvencia: {self.cfg.fp:.2f} Hz "
                  f"(5 Hz-es remegés csillapítása: {20 * math.log10(filter_gain(5.0, self.cfg.fp)):.0f} dB)")
            print("  Ctrl+Alt+F: be/ki | Ctrl+Alt+E / Ctrl+Alt+G: erősebb / gyengébb | "
                  "Ctrl+Alt+Q vagy Ctrl+C: kilépés", flush=True)

            nxt = last = time.perf_counter()
            while self.running:
                timeout = max(0.0, nxt - time.perf_counter())
                for key, _ in sel.select(timeout):
                    dev = key.data
                    try:
                        events = list(dev.read())
                    except BlockingIOError:
                        continue
                    except OSError:
                        sel.unregister(dev.fd)           # pl. kihúzták az egeret
                        if dev in grabbed:
                            grabbed.remove(dev)
                        if not grabbed:
                            print("Az egér eltűnt, leállok.")
                            self.running = False
                        continue
                    if dev in grabbed:
                        self._handle_mouse(events, ui, ec)
                    else:
                        self._handle_keys(events, ec)
                now = time.perf_counter()
                if now >= nxt:
                    dt = now - last
                    last = now
                    nxt += TICK
                    if nxt < now - 0.05:
                        nxt = now + TICK
                    if self.core.enabled:
                        dx, dy = self.core.tick(dt)
                        if dx or dy:
                            if dx:
                                ui.write(ec.EV_REL, ec.REL_X, dx)
                            if dy:
                                ui.write(ec.EV_REL, ec.REL_Y, dy)
                            ui.syn()
            return 0
        finally:
            for d in grabbed:
                try:
                    d.ungrab()
                except OSError:
                    pass
            if ui is not None:
                try:
                    ui.close()
                except Exception:
                    pass
            sel.close()
            save_config(self.cfg)
            print("Leállítva, az egér újra normálisan működik.")


def calibrate_linux(cfg: Config, paths=None, seconds: float = 12.0) -> None:
    evdev = _import_evdev()
    if evdev is None:
        return
    ec = evdev.ecodes
    mice, _, denied = _find_devices(evdev, paths)
    if not mice:
        print("Nem érhető el egér" + (" - sudo-val indítsd." if (denied or os.geteuid() != 0) else "."))
        return
    print("\nKALIBRÁLÁS - a saját remegés megmérése")
    print("Fogja meg az egeret úgy, ahogy szokta, és tartsa NYUGODTAN a kezét.")
    print(f"A mérés {seconds:.0f} másodpercig tart.")
    for i in (3, 2, 1):
        print(f"  indul: {i}", flush=True)
        time.sleep(1)
    print("  MÉRÉS... (tartsa nyugodtan az egeret)", flush=True)
    sel = selectors.DefaultSelector()
    for d in mice:
        sel.register(d.fd, selectors.EVENT_READ, d)
    x = y = 0.0
    ts, xs, ys = [], [], []
    t0 = time.perf_counter()
    nxt = t0
    try:
        while time.perf_counter() - t0 < seconds:
            for key, _ in sel.select(max(0.0, nxt - time.perf_counter())):
                try:
                    for ev in key.data.read():
                        if ev.type == ec.EV_REL and ev.code == ec.REL_X:
                            x += ev.value
                        elif ev.type == ec.EV_REL and ev.code == ec.REL_Y:
                            y += ev.value
                except (BlockingIOError, OSError):
                    pass
            now = time.perf_counter()
            if now >= nxt:
                ts.append(now)
                xs.append(x)
                ys.append(y)
                nxt += 0.005
    finally:
        sel.close()
        for d in mice:
            d.close()
    print("  Kiértékelés...", flush=True)
    res = analyze_tremor(ts, xs, ys)
    if res.get("talalt"):
        f, a = res["frekvencia"], res["amplitudo_px"]
        fp = recommend_fp(f, a)
        cfg.fp = fp
        cfg.mert_tremor_hz = f
        save_config(cfg)
        print(f"\n  Mért remegés: {f:.1f} Hz, kb. {a:.1f} egér-lépés kitérés.")
        print(f"  Beállított sarokfrekvencia: {fp:.2f} Hz "
              f"(a remegés ~{20 * math.log10(filter_gain(f, fp)):.0f} dB-lel gyengül). Elmentve.")
    else:
        print("\n  Nem találtam határozott remegést ebben a mérésben.")
        print("  A jelenlegi beállítás megmarad. Próbáld újra, és mozgasd minél kevésbé az egeret.")



# ---------------------------------------------------------------------------
#  macOS-specifikus rész (Quartz eseménycsapda)
# ---------------------------------------------------------------------------

MAC_MAGIC = 0x50415244          # a saját, szintetikus eseményeink jelölése


def _import_quartz():
    try:
        import Quartz
        return Quartz
    except ImportError:
        print("Hiányzik a 'pyobjc-framework-Quartz' csomag. Telepítés a Terminálban:\n"
              "  pip3 install pyobjc-framework-Quartz")
        return None


def _qc(Q, name, default):
    return getattr(Q, name, default)


def _mac_cursor(Q):
    p = Q.CGEventGetLocation(Q.CGEventCreate(None))
    return p.x, p.y


def _mac_notify(cfg: Config, text: str, sound: str = "Tink") -> None:
    print(text, flush=True)
    if not cfg.hang:
        return
    try:
        subprocess.Popen(["afplay", f"/System/Library/Sounds/{sound}.aiff"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        safe = text.replace('"', "'").replace("\\", "")
        subprocess.Popen(["osascript", "-e",
                          f'display notification "{safe}" with title "Parkinson-egérszűrő"'],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _mac_permission_help() -> None:
    print("Az egér elfogásához a macOS engedélye kell. Egyszeri beállítás:\n"
          "  1. Rendszerbeállítások -> Adatvédelem és biztonság -> Kisegítő lehetőségek\n"
          "     -> kapcsold be a Terminált (ha onnan indítod; VS Code-ból indítva a VS Code-ot).\n"
          "  2. Ugyanitt a 'Bevitel figyelése' (Input Monitoring) alatt is kapcsold be.\n"
          "  3. Zárd be és nyisd meg újra a Terminált, majd indítsd újra a programot.")


class MacMouseApp:
    # ANSI billentyűkódok: F, E, G, Q
    KEY_F, KEY_E, KEY_G, KEY_Q = 3, 14, 5, 12

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.filter = TremorFilter(cfg)
        self.enabled = True
        self.running = True
        self.Q = None
        self.tap = None
        self.raw_x = self.raw_y = 0.0
        self.set_x = self.set_y = 0
        self.buttons = []          # lenyomott gombok sorrendben: 'L', 'R', 'O'
        self.bad = 0
        self.resyncs = []
        self._errors = 0

    # -- segédek -------------------------------------------------------------
    def _bounds(self):
        Q = self.Q
        x0 = y0 = 0.0
        x1 = y1 = 0.0
        try:
            res = Q.CGGetActiveDisplayList(16, None, None)
            ids = res[1]
            rects = [Q.CGDisplayBounds(i) for i in ids]
            x0 = min(r.origin.x for r in rects)
            y0 = min(r.origin.y for r in rects)
            x1 = max(r.origin.x + r.size.width for r in rects) - 1
            y1 = max(r.origin.y + r.size.height for r in rects) - 1
        except Exception:
            r = Q.CGDisplayBounds(Q.CGMainDisplayID())
            x0, y0 = r.origin.x, r.origin.y
            x1, y1 = x0 + r.size.width - 1, y0 + r.size.height - 1
        self.vx0, self.vy0, self.vx1, self.vy1 = x0, y0, x1, y1

    def _sync(self):
        x, y = _mac_cursor(self.Q)
        self.raw_x, self.raw_y = x, y
        self.set_x, self.set_y = int(round(x)), int(round(y))
        self.filter.reset(x, y)
        self.bad = 0

    def _say(self, text, sound="Tink"):
        _mac_notify(self.cfg, text, sound)

    # -- eseménycsapda -----------------------------------------------------
    def _callback(self, proxy, etype, event, refcon):
        Q = self.Q
        try:
            if etype in (0xFFFFFFFE, 0xFFFFFFFF, -2, -1):       # a rendszer letiltotta a csapdát
                Q.CGEventTapEnable(self.tap, True)
                return event
            if etype in (5, 6, 7, 27):                          # egér mozgás / húzás
                if Q.CGEventGetIntegerValueField(event, _qc(Q, "kCGEventSourceUserData", 42)) == MAC_MAGIC:
                    return event                                # a saját eseményünk, átengedjük
                if not self.enabled:
                    return event
                dx = Q.CGEventGetDoubleValueField(event, _qc(Q, "kCGMouseEventDeltaX", 4))
                dy = Q.CGEventGetDoubleValueField(event, _qc(Q, "kCGMouseEventDeltaY", 5))
                self.raw_x = min(self.vx1, max(self.vx0, self.raw_x + dx))
                self.raw_y = min(self.vy1, max(self.vy0, self.raw_y + dy))
                return None                                     # az eredeti remegős mozgást eldobjuk
            if etype in (1, 3, 25):
                self.buttons.append({1: "L", 3: "R", 25: "O"}[etype])
            elif etype in (2, 4, 26):
                b = {2: "L", 4: "R", 26: "O"}[etype]
                if b in self.buttons:
                    self.buttons.remove(b)
            elif etype == 10:                                   # billentyű lenyomás
                flags = Q.CGEventGetFlags(event)
                ctrl = _qc(Q, "kCGEventFlagMaskControl", 0x40000)
                alt = _qc(Q, "kCGEventFlagMaskAlternate", 0x80000)
                cmd = _qc(Q, "kCGEventFlagMaskCommand", 0x100000)
                if (flags & ctrl) and (flags & alt) and not (flags & cmd):
                    key = Q.CGEventGetIntegerValueField(event, _qc(Q, "kCGKeyboardEventKeycode", 9))
                    if key in (self.KEY_F, self.KEY_E, self.KEY_G, self.KEY_Q):
                        rep = Q.CGEventGetIntegerValueField(event, _qc(Q, "kCGKeyboardEventAutorepeat", 8))
                        if not rep:
                            self._hotkey(key)
                        return None                             # ne gépelődjön be (pl. Option+F = ƒ)
        except Exception:
            self._errors += 1
            if self._errors > 20:                               # biztonsági kapcsoló
                self.enabled = False
        return event

    def _hotkey(self, key):
        if key == self.KEY_F:
            self.enabled = not self.enabled
            if self.enabled:
                self._sync()
            self._say("Szűrő: " + ("BE" if self.enabled else "KI"), "Glass" if self.enabled else "Basso")
        elif key in (self.KEY_E, self.KEY_G):
            f = 0.9 if key == self.KEY_E else 1.1
            self.cfg.fp = round(min(FP_MAX, max(FP_MIN, self.cfg.fp * f)), 2)
            self.filter.fp = self.cfg.fp
            at = 20 * math.log10(filter_gain(5.0, self.cfg.fp))
            self._say(f"Sarokfrekvencia: {self.cfg.fp:.2f} Hz (5 Hz-es remegés: {at:.0f} dB)")
        elif key == self.KEY_Q:
            self.running = False

    # -- szintetikus mozgás --------------------------------------------------
    def _post(self, nx, ny):
        Q = self.Q
        if "L" in self.buttons:
            etype, btn = 6, 0
        elif "R" in self.buttons:
            etype, btn = 7, 1
        elif "O" in self.buttons:
            etype, btn = 27, 2
        else:
            etype, btn = 5, 0
        ev = Q.CGEventCreateMouseEvent(None, etype, (nx, ny), btn)
        Q.CGEventSetIntegerValueField(ev, _qc(Q, "kCGEventSourceUserData", 42), MAC_MAGIC)
        Q.CGEventSetIntegerValueField(ev, _qc(Q, "kCGMouseEventDeltaX", 4), int(nx - self.set_x))
        Q.CGEventSetIntegerValueField(ev, _qc(Q, "kCGMouseEventDeltaY", 5), int(ny - self.set_y))
        Q.CGEventPost(_qc(Q, "kCGHIDEventTap", 0), ev)
        self.set_x, self.set_y = nx, ny

    def _resync(self, now):
        self._sync()
        self.resyncs = [t for t in self.resyncs if now - t < 5.0] + [now]
        if len(self.resyncs) >= 6:
            # A kurzor nem követi, amit küldünk: ez a módszer ezen a gépen nem működik.
            # Inkább kikapcsolunk, hogy az egér használható maradjon.
            self.enabled = False
            self._say("A szűrő automatikusan kikapcsolt: a rendszer nem követi a szűrt mozgást. "
                      "Az egér normálisan működik tovább.", "Basso")

    def _step(self, dt, now):
        if not self.enabled:
            return
        cx, cy = _mac_cursor(self.Q)
        mism = max(abs(cx - self.set_x), abs(cy - self.set_y))
        if mism > 60:
            self._resync(now)           # valaki más mozgatta a kurzort
            return
        if mism > 4 + 3.0 * self.filter.speed * TICK:
            self.bad += 1
            if self.bad > 15:
                self._resync(now)
                return
        else:
            self.bad = 0
        fx, fy = self.filter.update(self.raw_x, self.raw_y, dt)
        h = self.cfg.holtsav_px
        nx = self.set_x if abs(fx - self.set_x) <= h else int(round(fx))
        ny = self.set_y if abs(fy - self.set_y) <= h else int(round(fy))
        if nx != self.set_x or ny != self.set_y:
            self._post(nx, ny)

    # -- fő ciklus ---------------------------------------------------------
    def run(self) -> int:
        Q = _import_quartz()
        if Q is None:
            return 1
        self.Q = Q
        self._bounds()
        self._sync()
        mask = 0
        for t in (1, 2, 3, 4, 5, 6, 7, 10, 25, 26, 27):
            mask |= Q.CGEventMaskBit(t)
        self.tap = Q.CGEventTapCreate(_qc(Q, "kCGHIDEventTap", 0), _qc(Q, "kCGHeadInsertEventTap", 0),
                                      _qc(Q, "kCGEventTapOptionDefault", 0), mask, self._callback, None)
        if self.tap is None:
            _mac_permission_help()
            return 1
        src = Q.CFMachPortCreateRunLoopSource(None, self.tap, 0)
        loop = Q.CFRunLoopGetCurrent()
        Q.CFRunLoopAddSource(loop, src, Q.kCFRunLoopCommonModes)
        Q.CGEventTapEnable(self.tap, True)
        try:
            print("Remegésszűrő fut.")
            print(f"  Sarokfrekvencia: {self.cfg.fp:.2f} Hz "
                  f"(5 Hz-es remegés csillapítása: {20 * math.log10(filter_gain(5.0, self.cfg.fp)):.0f} dB)")
            print("  Ctrl+Option+F: be/ki | Ctrl+Option+E / G: erősebb / gyengébb | "
                  "Ctrl+Option+Q vagy Ctrl+C: kilépés")
            print("  (A szűrés a trackpadre is vonatkozik.)", flush=True)
            _mac_notify(self.cfg, "Remegésszűrő bekapcsolva", "Glass")
            nxt = last = time.perf_counter()
            while self.running:
                now = time.perf_counter()
                Q.CFRunLoopRunInMode(Q.kCFRunLoopDefaultMode, max(0.0005, nxt - now), False)
                now = time.perf_counter()
                if now >= nxt:
                    self._step(now - last, now)
                    last = now
                    nxt += TICK
                    if nxt < now - 0.05:
                        nxt = now + TICK
            return 0
        finally:
            try:
                Q.CGEventTapEnable(self.tap, False)
                Q.CFRunLoopRemoveSource(loop, src, Q.kCFRunLoopCommonModes)
                Q.CFMachPortInvalidate(self.tap)
            except Exception:
                pass
            save_config(self.cfg)
            print("Leállítva, az egér újra normálisan működik.")


def calibrate_mac(cfg: Config, seconds: float = 12.0) -> None:
    Q = _import_quartz()
    if Q is None:
        return
    print("\nKALIBRÁLÁS - a saját remegés megmérése")
    print("Fogja meg az egeret úgy, ahogy szokta, és tartsa NYUGODTAN a kezét.")
    print(f"A mérés {seconds:.0f} másodpercig tart.")
    for i in (3, 2, 1):
        print(f"  indul: {i}", flush=True)
        time.sleep(1)
    print("  MÉRÉS... (tartsa nyugodtan az egeret)", flush=True)
    ts, xs, ys = [], [], []
    t0 = nxt = time.perf_counter()
    while time.perf_counter() - t0 < seconds:
        x, y = _mac_cursor(Q)
        ts.append(time.perf_counter())
        xs.append(x)
        ys.append(y)
        nxt += 0.005
        time.sleep(max(0.0, nxt - time.perf_counter()))
    print("  Kiértékelés...", flush=True)
    res = analyze_tremor(ts, xs, ys)
    if res.get("talalt"):
        f, a = res["frekvencia"], res["amplitudo_px"]
        fp = recommend_fp(f, a)
        cfg.fp = fp
        cfg.mert_tremor_hz = f
        save_config(cfg)
        print(f"\n  Mért remegés: {f:.1f} Hz, kb. {a:.1f} pont kitérés.")
        print(f"  Beállított sarokfrekvencia: {fp:.2f} Hz "
              f"(a remegés ~{20 * math.log10(filter_gain(f, fp)):.0f} dB-lel gyengül). Elmentve.")
    else:
        print("\n  Nem találtam határozott remegést ebben a mérésben.")
        print("  A jelenlegi beállítás megmarad. Próbáld újra, és tartsd nyugodtan a kezed.")



# ---------------------------------------------------------------------------
#  Belépési pont
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Parkinson-egérszűrő: a kéz remegését szűri, a szándékos mozgást nem.")
    ap.add_argument("--erosseg", choices=list(PRESETS), help="szűrés erőssége: enyhe | kozepes | eros")
    ap.add_argument("--fp", type=float, help="sarokfrekvencia Hz-ben (kisebb = erősebb szűrés)")
    ap.add_argument("--kalibralas", action="store_true", help="a saját remegés megmérése és beállítása")
    ap.add_argument("--nincs-gyorsitas", action="store_true", help="a gyors mozgásnál nyíló szűrő kikapcsolása")
    ap.add_argument("--nincs-hang", action="store_true", help="hangjelzések kikapcsolása")
    ap.add_argument("--eszkoz", action="append", metavar="/dev/input/eventN",
                    help="(Linux) egér eszköz kézi megadása, többször is használható")
    ap.add_argument("--skala", type=float, default=1.0,
                    help="(Linux) egy egér-lépés hány képpont (a gyors mozgás érzékeléséhez), alap: 1.0")
    ap.add_argument("--teszt", action="store_true", help="önellenőrzés szintetikus adatokon")
    ap.add_argument("--alaphelyzet", action="store_true", help="mentett beállítások törlése")
    args = ap.parse_args(argv)

    if args.teszt:
        return selftest()

    if args.alaphelyzet:
        try:
            os.remove(config_path())
            print("A mentett beállítások törölve.")
        except OSError:
            print("Nincs mentett beállítás.")
        return 0

    if not (IS_WIN or IS_LINUX or IS_MAC):
        print("Ez a program Windowson, Linuxon és macOS-en működik. "
              "A --teszt kapcsoló bármely rendszeren futtatható.")
        return 2

    cfg = load_config()
    if args.erosseg:
        cfg.fp = PRESETS[args.erosseg]
    if args.fp:
        cfg.fp = min(FP_MAX, max(FP_MIN, args.fp))
    if args.nincs_gyorsitas:
        cfg.gyorsitas = False
    if args.nincs_hang:
        cfg.hang = False

    try:
        if IS_LINUX:
            if os.geteuid() != 0:
                print("Figyelem: root jog nélkül az egér átvétele nem fog menni.\n"
                      f"Indítsd így:  sudo python3 {os.path.basename(sys.argv[0])}\n")
            if args.kalibralas:
                calibrate_linux(cfg, args.eszkoz)
                if input("\nElindítsam most a szűrőt? [I/n] ").strip().lower() in ("n", "nem"):
                    return 0
            return LinuxMouseApp(cfg, args.eszkoz, args.skala).run()
        if IS_MAC:
            if args.kalibralas:
                calibrate_mac(cfg)
                if input("\nElindítsam most a szűrőt? [I/n] ").strip().lower() in ("n", "nem"):
                    return 0
            return MacMouseApp(cfg).run()
        if args.kalibralas:
            calibrate(cfg)
            if input("\nElindítsam most a szűrőt? [I/n] ").strip().lower() in ("n", "nem"):
                return 0
        MouseTremorApp(cfg).run()
    except KeyboardInterrupt:
        pass
    except OSError as e:
        print("Hiba:", e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
