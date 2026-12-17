"""Croakaboo's own world: the lily-pond village (art style "lilypond").

Every set is drawn here in one colour family (teal water, warm orange roofs, cream paths, lavender distance) and in the
light of the story (LIGHTS). The set ids stay the ones the scripts use, so any episode can be drawn in this world: the
outdoor sets are corners of the village, the indoor ones are rooms inside a mushroom house. Places a story really needs
as themselves (beach, space, savanna, ...) keep their usual drawing and only take the light.
Shapes have soft outlines in their own colour; only the characters have the dark line, so they stay the clearest thing.
"""
from __future__ import annotations

import math
import random
import re
import zlib

from PIL import Image, ImageChops, ImageDraw, ImageFilter

from .common import darken, lighten

TEAL, DEEP, ORANGE, CREAM = (120, 196, 190), (52, 134, 138), (240, 138, 70), (250, 232, 200)
LAVENDER, PLUM, YELLOW, WOOD = (186, 176, 216), (126, 104, 168), (255, 204, 92), (176, 124, 84)
REED, MOSS, SAND = (122, 160, 98), (156, 184, 116), (238, 212, 166)

# sky top/bottom, tint over everything, lit windows and lanterns?, overlay particles
LIGHTS = {
    "morning": {"sky": ((190, 222, 222), (255, 240, 200)), "tint": (255, 250, 236), "lit": False, "overlay": "clouds"},
    "day": {"sky": ((150, 214, 226), (240, 248, 232)), "tint": (255, 252, 244), "lit": False, "overlay": "clouds"},
    "golden": {"sky": ((246, 196, 168), (255, 238, 206)), "tint": (255, 244, 226), "lit": True, "overlay": "leaves"},
    "rain": {"sky": ((138, 162, 188), (204, 218, 224)), "tint": (222, 232, 244), "lit": True, "overlay": "rain"},
    "evening": {"sky": ((92, 80, 148), (206, 160, 196)), "tint": (206, 196, 236), "lit": True, "overlay": "sparkles"},
}
OUTDOOR = {"meadow", "village", "garden", "playground", "farm", "road", "forest", "jungle", "night"}
INDOOR = {"storybook", "classroom", "bedroom", "kitchen", "lab"}
SETS = OUTDOOR | INDOOR | {"stage"}


def light_for(script: dict) -> str:
    """One light per story: dusk for bedtime, rain when the story has rain, else morning, day or golden by its title."""
    text = " ".join(str(sc.get("text", "")) for g in script.get("segments") or [] for sc in g.get("scenes") or []).lower()
    topic = str(script.get("topic") or script.get("title_idea") or "")
    if script.get("category") == "bedtime" or re.search(r"\b(bedtime|goodnight|lullaby|moon)\b", topic.lower()):
        return "evening"
    if len(re.findall(r"\b(rain|rainy|raining|storm|stormy|thunder|puddles?)\b", text + " " + topic.lower())) >= 2:
        return "rain"
    return ("morning", "day", "golden")[zlib.crc32(topic.encode()) % 3]


class _Pen:
    """Draws in fractions of the picture (x of W, y and sizes of H) on a doubled canvas, for smooth edges."""

    def __init__(self, W: int, H: int, lit: bool, seed: str):
        self.s = 2 if H <= 1300 else 1
        self.W, self.H = W * self.s, H * self.s
        self.img = Image.new("RGB", (self.W, self.H), CREAM)
        self.d = ImageDraw.Draw(self.img)
        self.lit, self.rnd = lit, random.Random(seed)
        self.lw = max(2, int(self.H * .0035))
        self.glows: list[tuple[float, float, float]] = []

    def grad(self, top, bot, y0, y1):
        a, b = int(y0 * self.H), int(y1 * self.H)
        for y in range(a, b):
            k = (y - a) / max(1, b - a)
            self.d.line([(0, y), (self.W, y)], fill=tuple(int(p + (q - p) * k) for p, q in zip(top, bot)))

    def ell(self, x, y, rx, ry, fill, line=True):
        cx, cy = x * self.W, y * self.H
        rx, ry = rx * self.H, ry * self.H
        self.d.ellipse([cx - rx, cy - ry, cx + rx, cy + ry], fill=fill, outline=darken(fill, .22) if line else None, width=self.lw)

    def box(self, x, y, w, h, fill, r=.01, line=True):
        """x = centre, y = bottom."""
        cx, b = x * self.W, y * self.H
        self.d.rounded_rectangle([cx - w * self.H / 2, b - h * self.H, cx + w * self.H / 2, b], int(r * self.H), fill=fill,
                                 outline=darken(fill, .22) if line else None, width=self.lw)

    def ridge(self, base, amp, freq, phase, fill, line=False):
        pts = [(x, (base + math.sin(x / self.W * math.pi * freq + phase) * amp + math.sin(x / self.W * 9 + phase * 2) * amp * .25) * self.H)
               for x in range(0, self.W + 12, 12)]
        self.d.polygon([(0, self.H), *pts, (self.W, self.H)], fill=fill)
        if line:
            self.d.line(pts, fill=darken(fill, .16), width=self.lw, joint="curve")

    def stroke(self, pts, fill, w):
        p = [(x * self.W, y * self.H) for x, y in pts]
        self.d.line(p, fill=fill, width=max(2, int(w * self.H)), joint="curve")

    def done(self, W, H):
        img = self.img
        if self.glows:                                           # warm light around windows and lanterns
            m = Image.new("L", (self.W // 4, self.H // 4), 0)
            md = ImageDraw.Draw(m)
            for x, y, r in self.glows:
                md.ellipse([(x * self.W - r * self.H) / 4, (y * self.H - r * self.H) / 4, (x * self.W + r * self.H) / 4,
                            (y * self.H + r * self.H) / 4], fill=120)
            m = m.filter(ImageFilter.GaussianBlur(self.H * .02 / 4 * 2)).resize(img.size)
            img.paste((255, 226, 150), (0, 0), m)
        return img.resize((W, H), Image.LANCZOS)


# ---------------------------------------------------------------- things in the village
def _mushroom(p: _Pen, x, base, s, cap, house=True):
    """A toadstool; with a door, a window and a little chimney when somebody lives in it."""
    stem = (252, 240, 216)
    if house:
        p.box(x + s * .13, base - s * .78, s * .09, s * .2, lighten(WOOD, .15), .006)
    w = .52 if house else .26
    p.box(x, base, s * w, s * .6, stem, s * .12)
    cx, cy, rx, ry = x * p.W, (base - s * .5) * p.H, s * .52 * p.H, s * .5 * p.H
    p.d.pieslice([cx - rx, cy - ry, cx + rx, cy + ry], 180, 360, fill=cap, outline=darken(cap, .22), width=p.lw)
    p.d.ellipse([cx - rx, cy - ry * .2, cx + rx, cy + ry * .2], fill=lighten(cap, .42), outline=darken(cap, .22), width=p.lw)
    p.d.rectangle([cx - s * w * .46 * p.H, cy, cx + s * w * .46 * p.H, cy + ry * .24], fill=stem)
    for dx, dy, r in ((-.28, .2, .055), (-.06, .34, .075), (.2, .24, .06), (.35, .1, .035), (-.4, .08, .03)):
        p.ell(x + dx * s * p.H / p.W, base - s * (.5 + dy), r * s, r * s * .8, lighten(cap, .62), line=False)
    if house:
        door = DEEP if cap != DEEP else ORANGE
        p.box(x - s * .05, base, s * .17, s * .3, door, s * .08)
        p.ell(x - s * .015, base - s * .13, s * .012, s * .012, YELLOW, line=False)
        wx = x + s * .095
        p.ell(wx, base - s * .25, s * .06, s * .06, (255, 226, 140) if p.lit else (196, 226, 226))
        p.stroke([(wx, base - s * .31), (wx, base - s * .19)], (252, 246, 230), s * .012)
        if p.lit:
            p.glows.append((wx, base - s * .25, s * .12))


def _cattail(p: _Pen, x, base, h, lean=0.0):
    tip = (x + lean, base - h)
    p.stroke([(x, base), (x + lean * .4, base - h * .55), tip], darken(REED, .08), .006)
    p.stroke([(x, base), (x - .012 + lean, base - h * .6)], REED, .009)
    p.stroke([(x, base), (x + .016 + lean, base - h * .48)], lighten(REED, .12), .009)
    p.stroke([(tip[0], tip[1] + .075), (tip[0], tip[1] + .012)], (150, 96, 66), .024)


def _pad(p: _Pen, x, y, r, flower=False):
    fill = (134, 178, 118)
    cx, cy = x * p.W, y * p.H
    b = [cx - r * p.H, cy - r * .36 * p.H, cx + r * p.H, cy + r * .36 * p.H]
    p.d.pieslice(b, 20, 340, fill=fill, outline=darken(fill, .2), width=p.lw)
    if flower:
        for a in range(-2, 3):
            p.ell(x + a * r * .13 * p.H / p.W, y - r * .28 + abs(a) * r * .07, r * .13, r * .24, (255, 206, 214) if a % 2 else (255, 226, 228))
        p.ell(x, y - r * .18, r * .1, r * .08, YELLOW, line=False)


def _lantern(p: _Pen, x, y, r):
    p.ell(x, y, r * .8, r, (255, 214, 120) if p.lit else (250, 190, 120))
    p.box(x, y - r * .84, r * .7, r * .26, WOOD, .003)
    p.box(x, y + r * 1.1, r * .7, r * .26, WOOD, .003)
    if p.lit:
        p.glows.append((x, y, r * 2.6))


def _lantern_string(p: _Pen, x0, y0, x1, y1, n, sag=.06):
    pts = [(x0 + (x1 - x0) * k / 24, y0 + (y1 - y0) * k / 24 + math.sin(k / 24 * math.pi) * sag) for k in range(25)]
    p.stroke(pts, darken(WOOD, .2), .004)
    for i in range(1, n + 1):
        x, y = pts[round(24 * i / (n + 1))]
        _lantern(p, x, y + .035, .026)


def _willow(p: _Pen, x, base, h, side=1):
    """A weeping willow framing the picture from one side: a soft crown and long strands of leaves."""
    p.stroke([(x, base), (x + .008 * side, base - h * .5), (x + .02 * side, base - h * .9)], darken(WOOD, .1), .05)
    for layer, (n, ln, col) in enumerate(((11, .62, darken(MOSS, .1)), (10, .46, MOSS), (9, .3, lighten(MOSS, .14)))):
        for i in range(n):
            k = i / (n - 1)
            x0 = x + (.02 + (k - .25) * .2) * side
            y0 = base - h * (1.06 - (k - .3) ** 2 * .35)
            sway = (.012 + .02 * k) * side
            long = h * ln * (.8 + .25 * math.sin(i * 2.4 + layer))
            pts = [(x0 + sway * (j / 6) ** 1.5, y0 + long * j / 6) for j in range(7)]
            p.stroke(pts, col, .02)
            for px, py in pts[1:]:
                p.ell(px, py, .015, .024, col, line=False)
    p.ell(x + .03 * side, base - h * 1.07, .17, .085, MOSS, line=False)
    p.ell(x + .05 * side, base - h * 1.1, .12, .055, lighten(MOSS, .14), line=False)


def _bridge(p: _Pen, x0, x1, y, rise):
    for off, col, w in ((0, WOOD, .03), (-.06, lighten(WOOD, .16), .012)):
        p.stroke([(x0 + (x1 - x0) * k / 20, y + off - math.sin(k / 20 * math.pi) * rise) for k in range(21)], col, w)
    for k in range(0, 21, 4):
        xx, yy = x0 + (x1 - x0) * k / 20, y - math.sin(k / 20 * math.pi) * rise
        p.stroke([(xx, yy), (xx, yy - .065)], lighten(WOOD, .16), .012)


def _outdoor(p: _Pen, sid: str, sky):
    r = p.rnd
    p.grad(*sky, 0, .62)
    far = tuple((a + b) // 2 for a, b in zip(LAVENDER, sky[1]))
    p.ridge(.5, .035, 2.2, r.random() * 6, far)
    p.ridge(.56, .025, 3.1, r.random() * 6, tuple((a * 2 + b) // 3 for a, b in zip((164, 186, 168), sky[1])))
    woods = sid in ("forest", "jungle")
    if woods:                                                    # tall toadstools instead of trees
        for x, s, c in ((.06, .5, PLUM), (.2, .34, ORANGE), (.36, .25, LAVENDER), (.66, .28, ORANGE), (.82, .4, PLUM), (.95, .52, DEEP)):
            _mushroom(p, x, .66, s, lighten(c, .12), house=False)
    else:
        homes = {"village": ((.1, .4, ORANGE), (.3, .3, PLUM), (.48, .24, DEEP), (.66, .28, ORANGE), (.82, .34, PLUM)),
                 "farm": ((.25, .4, (206, 92, 76)), (.45, .24, YELLOW), (.88, .3, ORANGE)),
                 "garden": ((.27, .34, PLUM), (.84, .26, ORANGE)),
                 "playground": ((.25, .3, DEEP), (.42, .22, ORANGE)),
                 "road": ((.25, .34, ORANGE), (.42, .24, PLUM), (.84, .3, DEEP)),
                 "night": ((.25, .34, PLUM), (.41, .24, ORANGE), (.88, .32, DEEP))}.get(sid, ((.24, .34, ORANGE), (.41, .24, PLUM), (.86, .32, DEEP)))
        for x, s, c in homes:
            _mushroom(p, x, .645 + r.uniform(-.008, .01), s, c)
    p.ridge(.635, .008, 2.5, 1.0, MOSS, True)
    if not woods:                                                # the pond
        water = tuple((a * 3 + b) // 4 for a, b in zip((150, 212, 204), sky[1]))
        pts = [(x, (.672 + math.sin(x / p.W * 5 + 1) * .006) * p.H) for x in range(0, p.W + 12, 12)]
        p.d.polygon([*pts, (p.W, .85 * p.H), (0, .85 * p.H)], fill=water)
        p.d.line(pts, fill=darken(water, .16), width=p.lw, joint="curve")
        for _ in range(16):
            x, y = r.random(), r.uniform(.69, .8)
            p.stroke([(x, y), (x + r.uniform(.02, .06), y)], lighten(water, .45), .004)
        for x, y, rr, fl in ((.07, .755, .05, False), (.25, .715, .04, True), (.43, .77, .055, False), (.57, .71, .035, False),
                             (.73, .765, .055, True), (.93, .72, .042, False)):
            _pad(p, x + r.uniform(-.02, .02), y, rr, fl)
        if sid in ("village", "road"):
            _bridge(p, .5, .68, .72, .06)
    p.ridge(.815, .008, 1.6, .4, SAND, True)                      # the bank the friends stand on
    for _ in range(26):
        x, y = r.random(), r.uniform(.85, .985)
        p.ell(x, y, r.uniform(.008, .02), r.uniform(.004, .008), darken(SAND, r.uniform(.04, .1)), line=False)
    if sid == "farm":
        for k in range(17):
            p.box(k / 16, .835, .018, .085, lighten(WOOD, .3), .006)
        p.stroke([(0, .785), (1, .785)], lighten(WOOD, .3), .014)
    if sid == "garden":
        for k, x in enumerate((.04, .1, .17, .83, .9, .96)):
            p.stroke([(x, .88), (x, .8)], REED, .008)
            for a in range(5):
                p.ell(x + math.cos(a * 1.257) * .011, .79 + math.sin(a * 1.257) * .02, .016, .016, (ORANGE, (255, 206, 214), LAVENDER)[k % 3], line=False)
            p.ell(x, .79, .012, .012, YELLOW, line=False)
    if sid == "playground":                                      # a toadstool slide
        _mushroom(p, .8, .84, .46, PLUM, house=False)
        slide = [(.8 + .15 * (k / 12), .6 + .235 * math.sin(k / 12 * math.pi / 2)) for k in range(13)]
        p.stroke(slide, darken(ORANGE, .2), .058)
        p.stroke(slide, ORANGE, .046)
        p.stroke([(x, y - .006) for x, y in slide], lighten(ORANGE, .3), .016)
    if not woods:
        _willow(p, -.005 if sid != "village" else 1.005, .84, .78, 1 if sid != "village" else -1)
        _lantern_string(p, .08 if sid != "village" else .56, .2, .42 if sid != "village" else .95, .17, 4)
    else:
        for x in (.14, .5, .77):
            p.stroke([(x, 0), (x + .004, .1)], darken(REED, .2), .004)
            _lantern(p, x + .004, .13, .03)
    for x, h, ln in ((.012, .33, .008), (.045, .25, -.006), (.955, .27, .006), (.988, .36, -.008)):
        _cattail(p, x, .99, h, ln)


def _room(p: _Pen, sid: str, sky):
    """Inside a mushroom house: round walls, curved beams, a round window onto the pond."""
    r = p.rnd
    wall = {"storybook": (246, 214, 176), "classroom": (206, 228, 216), "bedroom": (200, 188, 226), "kitchen": (250, 222, 186),
            "lab": (196, 222, 226)}[sid]
    p.grad(lighten(wall, .25), wall, 0, .8)
    floor = {"bedroom": (166, 136, 176)}.get(sid, (202, 152, 110))
    for k in range(7):                                           # gills of the mushroom roof
        x = k / 6
        p.stroke([(x, 0), (.5 + (x - .5) * 1.1, .1)], darken(wall, .12), .008)
    p.stroke([(k / 20, .1 + math.sin(k / 20 * math.pi) * -.05) for k in range(21)], lighten(WOOD, .12), .03)
    for x in (.0, 1.0):
        p.stroke([(x, .0), (x + (.018 if x == 0 else -.018), .4), (x, .82)], lighten(WOOD, .05), .06)
    p.d.rectangle([0, .8 * p.H, p.W, p.H], fill=floor)
    for k in range(1, 5):
        p.stroke([(0, .8 + k * .042), (1, .8 + k * .042)], darken(floor, .07), .003)
    p.stroke([(0, .8), (1, .8)], darken(floor, .25), .01)
    # round window: the village outside
    wx, wy, wr = .55, .36, .2
    view = _Pen(400, 400, p.lit, "window")
    view.grad(*sky, 0, 1)
    view.ridge(.62, .04, 2, 1, LAVENDER)
    _mushroom(view, .34, .8, .42, ORANGE)
    _mushroom(view, .72, .78, .3, PLUM)
    view.ridge(.78, .012, 2, 0, MOSS)
    view.d.rectangle([0, .85 * view.H, view.W, view.H], fill=(150, 212, 204))
    _pad(view, .4, .91, .07, True)
    d = int(wr * 2 * p.H)
    m = Image.new("L", (d, d), 0)
    ImageDraw.Draw(m).ellipse([0, 0, d - 1, d - 1], fill=255)
    at = (int(wx * p.W - d / 2), int(wy * p.H - d / 2))
    p.img.paste(view.done(400, 400).resize((d, d), Image.LANCZOS), at, m)
    b = [at[0], at[1], at[0] + d, at[1] + d]
    p.d.ellipse(b, outline=WOOD, width=int(.022 * p.H))
    p.d.line([(b[0] + d / 2, b[1]), (b[0] + d / 2, b[3])], fill=WOOD, width=int(.01 * p.H))
    p.d.line([(b[0], b[1] + d / 2), (b[2], b[1] + d / 2)], fill=WOOD, width=int(.01 * p.H))
    cols = [(224, 122, 84), (94, 162, 160), (246, 200, 110), (150, 130, 188), (148, 178, 120)]
    if sid in ("storybook", "classroom"):                        # books on shelves that follow the round wall
        for row in range(3):
            y = .3 + row * .17
            x0, x1 = .07 - row * .008, .33 + row * .012
            p.stroke([(x0 - .01, y + .006), ((x0 + x1) / 2, y + .016), (x1 + .01, y + .006)], WOOD, .018)
            x = x0
            while x < x1 - .012:
                w, h = r.uniform(.022, .04), r.uniform(.075, .115)
                if r.random() < .16:
                    p.ell(x + .013, y - .022, .022, .022, r.choice(cols))
                    x += .028
                    continue
                p.box(x + w * p.H / p.W / 2, y, w, h, lighten(r.choice(cols), .12), .004)
                x += w * p.H / p.W + .0015
    if sid == "classroom":
        p.box(.86, .56, .4, .3, (84, 132, 116), .02)
        p.stroke([(.77, .33), (.95, .33)], (240, 244, 232), .006)
    if sid == "bedroom":
        p.box(.2, .83, .56, .2, lighten(WOOD, .1), .04)
        p.box(.2, .74, .52, .13, (150, 170, 212), .05)
        p.ell(.09, .62, .075, .04, (252, 246, 236))
    if sid == "kitchen":
        p.box(.2, .82, .62, .25, lighten(WOOD, .22), .02)
        p.box(.2, .59, .66, .03, WOOD, .01)
        for x, c in ((.09, ORANGE), (.16, DEEP), (.24, YELLOW), (.31, PLUM)):
            p.box(x, .56, .05, .07, lighten(c, .15), .012)
    if sid == "lab":
        p.box(.2, .82, .62, .22, lighten(WOOD, .22), .02)
        for x, c in ((.09, ORANGE), (.2, (120, 196, 190)), (.31, PLUM)):
            p.box(x, .55, .025, .07, (236, 246, 246), .004)
            p.ell(x, .57, .042, .042, lighten(c, .2))
    rug = (240, 178, 120) if sid != "bedroom" else (190, 160, 206)
    p.ell(.5, .93, .62, .06, rug)
    p.ell(.5, .93, .5, .044, lighten(rug, .25), line=False)
    for x, y in ((.4, .17), (.74, .17), (.9, .2)):
        p.stroke([(x, .05), (x, y - .03)], darken(WOOD, .2), .004)
        _lantern(p, x, y, .03)


def _stage(p: _Pen, sky):
    """The song stage: a giant lily pad on the pond under strings of lanterns, always at dusk."""
    p.lit = True
    top, bot = LIGHTS["evening"]["sky"]
    p.grad(top, bot, 0, .62)
    for _ in range(50):
        p.ell(p.rnd.random(), p.rnd.uniform(0, .4), .002, .002, (255, 244, 214), line=False)
    p.ridge(.52, .03, 2.4, 2, (150, 130, 186))
    for x, s, c in ((.07, .34, ORANGE), (.22, .24, PLUM), (.8, .24, DEEP), (.94, .36, ORANGE)):
        _mushroom(p, x, .64, s, c)
    p.ridge(.63, .006, 2, 1, (116, 138, 126))
    water = (116, 150, 178)
    p.d.rectangle([0, .655 * p.H, p.W, p.H], fill=water)
    for _ in range(26):
        x, y = p.rnd.random(), p.rnd.uniform(.67, .97)
        p.stroke([(x, y), (x + .04, y)], lighten(water, .28), .004)
    p.ell(.5, .905, .86, .15, (104, 158, 112))
    p.ell(.5, .89, .83, .135, (146, 194, 130))
    for k in range(-5, 6):
        p.stroke([(.5, .865), (.5 + k * .078, .99 - abs(k) * .014)], (128, 178, 116), .006)
    for x, rr in ((.05, .06), (.95, .06)):
        _pad(p, x, .76, rr, True)
    _lantern_string(p, -.02, .1, .5, .1, 6, .1)
    _lantern_string(p, .5, .1, 1.02, .1, 6, .1)
    for x, h, ln in ((.012, .42, .008), (.045, .32, -.006), (.955, .34, .006), (.988, .44, -.008)):
        _cattail(p, x, 1.0, h, ln)


def draw(sid: str, W: int, H: int, light: str) -> Image.Image:
    """One set of the village in the story's light."""
    L = LIGHTS["evening" if sid == "night" else light]
    p = _Pen(W, H, L["lit"], sid)
    (_stage(p, L["sky"]) if sid == "stage" else (_room if sid in INDOOR else _outdoor)(p, sid, L["sky"]))
    img = p.done(W, H)
    tint = L["tint"] if sid != "stage" else (246, 238, 250)
    if sid in INDOOR:                                            # lamplight inside: half the outdoor tint
        tint = tuple((255 + v) // 2 for v in tint)
    return ImageChops.multiply(img, Image.new("RGB", (W, H), tint))


def overlay_kind(sid: str, light: str, usual: str | None) -> str | None:
    if sid in INDOOR:
        return "sparkles" if sid == "storybook" else None
    if sid == "stage":
        return "sparkles"
    return LIGHTS["evening" if sid == "night" else light]["overlay"] if sid in OUTDOOR else usual
