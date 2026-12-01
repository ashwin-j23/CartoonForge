"""Croakaboo brand kit (Dec 2026): a frog-pond world. Banner, profile picture and video watermark, for the English
channel and the dubbed one ("World": a globe + WORLD badge). Everything that must be seen on a phone sits in YouTube's
banner safe area (1546x423 in the middle); the friends, the sun and the pond fill the TV/desktop edges.

`python -m app.render.brandkit OUT_DIR` writes both kits.
"""
from __future__ import annotations

import argparse
import math
import random
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

from .branding import (BH, BLUE, BW, CORAL, GREEN, NAVY_DEEP, ORANGE, PINK, PURPLE, SAFE, WHITE, YELLOW, _cloud,
                       _ribbon, _rays, _setup, _shadow, _star, logo)
from .characters import sprite
from .common import font

TEAL, TEAL_DEEP = (64, 206, 214), (24, 150, 178)
PAD, PAD_DARK = (96, 196, 84), (58, 150, 64)
TAGLINE = "Songs • Stories • Giggles for little ones!"
WORLD_TAG = "Cartoons in Español · Português · Bahasa · Hindi"


def _grad(w, h, stops):
    """Vertical gradient through (position 0..1, colour) stops."""
    im = Image.new("RGB", (1, h))
    px = im.load()
    for y in range(h):
        t = y / max(1, h - 1)
        for (a, ca), (b, cb) in zip(stops, stops[1:]):
            if a <= t <= b:
                k = (t - a) / max(1e-6, b - a)
                px[0, y] = tuple(int(ca[i] + (cb[i] - ca[i]) * k) for i in range(3))
                break
    return im.resize((w, h)).convert("RGBA")


def _lily_pad(w: int, rot: float = 0.0, flower: bool = False) -> Image.Image:
    """A round lily pad seen at an angle (squashed ellipse) with its notch and veins; optional pink flower."""
    h = int(w * .42)
    im = Image.new("RGBA", (w + 8, h + 8 + (w // 3 if flower else 0)), (0, 0, 0, 0))
    oy = w // 3 if flower else 0
    d = ImageDraw.Draw(im)
    d.ellipse([4, oy + 8, w + 4, oy + h + 8], fill=PAD_DARK + (255,))
    d.ellipse([4, oy + 4, w + 4, oy + h + 2], fill=PAD + (255,))
    cx, cy = w / 2 + 4, oy + h / 2 + 3
    a0 = math.radians(-70 + rot)
    d.polygon([(cx, cy), (cx + w * .6 * math.cos(a0 - .22), cy + h * .6 * math.sin(a0 - .22)),
               (cx + w * .6 * math.cos(a0 + .22), cy + h * .6 * math.sin(a0 + .22))], fill=(0, 0, 0, 0))
    for k in range(7):
        a = a0 + .5 + k * .78
        d.line([cx, cy, cx + w * .42 * math.cos(a), cy + h * .42 * math.sin(a)], fill=PAD_DARK + (160,), width=max(2, w // 80))
    if flower:
        fx, fy, r = cx + w * .18, oy + h * .25, w * .13
        for k in range(8):
            a = k * math.pi / 4
            d.ellipse([fx + math.cos(a) * r * .8 - r * .55, fy - r * .5 + math.sin(a) * r * .45 - r * .55,
                       fx + math.cos(a) * r * .8 + r * .55, fy - r * .5 + math.sin(a) * r * .45 + r * .55],
                      fill=PINK + (255,), outline=WHITE + (200,))
        d.ellipse([fx - r * .4, fy - r * .9, fx + r * .4, fy - r * .1], fill=YELLOW + (255,))
    return im


def _globe(size: int) -> Image.Image:
    """A friendly cartoon globe: ocean, three green continents, a shine and a soft outline."""
    s = size * 2
    im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.ellipse([0, 0, s - 1, s - 1], fill=WHITE + (255,))
    d.ellipse([s * .03, s * .03, s * .97, s * .97], fill=(52, 160, 255, 255))
    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).ellipse([s * .03, s * .03, s * .97, s * .97], fill=255)
    land = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    ld = ImageDraw.Draw(land)
    for blobs in (((.18, .22, .30), (.30, .34, .18), (.22, .46, .14)),            # the Americas
                  ((.56, .20, .20), (.66, .34, .16), (.58, .52, .17), (.62, .66, .12)),  # Europe + Africa
                  ((.80, .30, .16), (.86, .46, .10))):                           # Asia edge
        for x, y, r in blobs:
            ld.ellipse([s * (x - r / 2), s * (y - r / 2), s * (x + r / 2), s * (y + r / 2)], fill=(92, 204, 96, 255))
    im.paste(land, (0, 0), Image.composite(land, Image.new("RGBA", (s, s)), mask))
    shine = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    ImageDraw.Draw(shine).ellipse([s * .16, s * .1, s * .52, s * .36], fill=(255, 255, 255, 90))
    im.alpha_composite(shine.filter(ImageFilter.GaussianBlur(s // 40)))
    return im.resize((size, size), Image.LANCZOS)


def _pill(text: str, size: int, fill=CORAL) -> Image.Image:
    f = font(size)
    tw = int(f.getlength(text))
    h = int(size * 1.55)
    w = tw + h
    im = Image.new("RGBA", (w + 12, h + 14), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([6, 10, w + 6, h + 10], h // 2, fill=NAVY_DEEP + (110,))
    d.rounded_rectangle([6, 4, w + 6, h + 4], h // 2, fill=fill + (255,), outline=WHITE + (255,), width=max(4, size // 8))
    d.text((6 + (w - tw) / 2, 4 + (h - size) / 2 - size * .08), text, font=f, fill=WHITE)
    return im


def _stand(canvas, sp, x, ground, shadow=70):
    canvas.alpha_composite(_shadow(int(sp.width * .8), 30, shadow), (int(x - sp.width * .4), ground - 16))
    canvas.alpha_composite(sp, (int(x - sp.width / 2), ground - sp.height))


def banner(out: Path, world: bool = False) -> Path:
    """2560x1440 channel art. Phone view = the middle band: logo, tagline and Hoppy; TV/desktop = the whole pond."""
    _setup()
    rnd = random.Random(42 if not world else 43)
    c = _grad(BW, BH, [(0, (22, 112, 222)), (.45, (90, 190, 255)), (.70, (196, 238, 255)), (.74, TEAL),
                       (1, TEAL_DEEP)])
    cx, cy = BW // 2, 700
    rays = Image.new("RGBA", (BW, BH), (0, 0, 0, 0))
    _rays(ImageDraw.Draw(rays), cx, cy, 32, 30, BW * 1.2)
    c.alpha_composite(rays.filter(ImageFilter.GaussianBlur(5)))
    glow = Image.new("RGBA", (BW, BH), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse([cx - 720, cy - 420, cx + 720, cy + 420], fill=(255, 250, 220, 150))
    c.alpha_composite(glow.filter(ImageFilter.GaussianBlur(110)))
    for x, y, w, seed in ((40, 120, 360, 1), (560, 300, 260, 2), (1960, 110, 380, 3), (2260, 360, 260, 4)):
        c.alpha_composite(_cloud(w, seed), (x, y))
    # the pond: ripples, lily pads, bubbles (bottom: TV/desktop only)
    d = ImageDraw.Draw(c)
    for k in range(14):
        y = 1080 + k * 26
        for _ in range(6):
            x = rnd.uniform(0, BW)
            w = rnd.uniform(80, 220)
            d.arc([x - w, y - 10, x + w, y + 10], 200, 340, fill=(255, 255, 255, 70), width=4)
    for x, y, w, fl in ((140, 1120, 300, True), (520, 1250, 240, False), (1000, 1180, 260, False),
                        (1560, 1240, 280, True), (2030, 1150, 250, False), (2380, 1260, 300, True)):
        pad = _lily_pad(w, rnd.uniform(-30, 30), fl)
        c.alpha_composite(pad, (x - pad.width // 2, y - pad.height // 2))
    for _ in range(26):
        x, y, r = rnd.uniform(0, BW), rnd.uniform(1020, BH - 30), rnd.uniform(6, 16)
        d.ellipse([x - r, y - r, x + r, y + r], outline=(255, 255, 255, 170), width=3)
        d.ellipse([x - r * .45, y - r * .55, x - r * .05, y - r * .15], fill=(255, 255, 255, 170))
    # reeds at the water line, behind the friends
    for x0 in (60, 300, 2230, 2470):
        for k in range(5):
            x = x0 + k * 22
            h = rnd.uniform(160, 260)
            d.line([x, 1060, x + rnd.uniform(-12, 12), 1060 - h], fill=(70, 160, 70, 255), width=9)
            d.ellipse([x - 12, 1060 - h - 52, x + 12, 1060 - h + 6], fill=(150, 100, 60, 255))
    # the friends (outside the safe area: TV + desktop), Sunny high in the sky
    ground = 1070
    sun = sprite("sunny", 300, 1, "open", "happy", "down")
    c.alpha_composite(sun, (2210, 70))
    _stand(c, sprite("pip", 250, 1, "open", "excited", "up"), 190, ground)
    _stand(c, sprite("mimi", 290, 1, "open", "excited", "wave"), 400, ground + 6)
    _stand(c, sprite("bo", 310, 1, "open", "excited", "wave").transpose(Image.FLIP_LEFT_RIGHT), 2160, ground + 4)
    _stand(c, sprite("zuzu", 270, 1, "open", "excited", "up").transpose(Image.FLIP_LEFT_RIGHT), 2390, ground)
    nana = sprite("nana", 200, 1, "open", "happy", "wave")
    seat = _cloud(290, 11)
    c.alpha_composite(nana, (60 + (seat.width - nana.width) // 2, 330))
    c.alpha_composite(seat, (60, 330 + nana.height - int(seat.height * .45)))
    # Hoppy: the hero, jumping off his lily pad, inside the phone-safe band (left part)
    hx = SAFE[0] + 190
    pad = _lily_pad(330, 10, False)
    c.alpha_composite(pad, (hx - pad.width // 2, SAFE[3] - 70))
    hp = sprite("hoppy", 400, 2, "open", "excited", "up")
    c.alpha_composite(_shadow(int(hp.width * .55), 30, 90), (int(hx - hp.width * .27), SAFE[3] - 40))
    c.alpha_composite(hp, (int(hx - hp.width / 2), SAFE[1] - 20))
    for k, (dx, dy) in enumerate(((-150, 330), (150, 310), (-120, 360))):                   # jump lines
        ImageDraw.Draw(c).arc([hx + dx - 40, SAFE[1] + dy - 20, hx + dx + 40, SAFE[1] + dy + 20], 20, 160,
                              fill=WHITE + (220,), width=8)
    # the logo + tagline: right of Hoppy, in the safe band
    lx = SAFE[0] + 430 + (SAFE[2] - SAFE[0] - 430) // 2
    if world:
        gl = _globe(250)
        c.alpha_composite(gl, (SAFE[2] - gl.width + 110, SAFE[1] - 150))
    lg = logo(1120)
    tag = _ribbon(WORLD_TAG if world else TAGLINE, 42)
    room = SAFE[3] - SAFE[1] - tag.height - (64 if world else 10)
    if lg.height > room:
        lg = lg.resize((int(lg.width * room / lg.height), room), Image.LANCZOS)
    top = SAFE[1] + (6 if world else max(10, (room - lg.height) // 2 + 10))
    c.alpha_composite(lg, (lx - lg.width // 2, top))
    if world:
        wp = _pill("WORLD", 54, BLUE)
        c.alpha_composite(wp, (lx - wp.width // 2, top + lg.height - 34))
    c.alpha_composite(tag, (lx - tag.width // 2, SAFE[3] - tag.height + 6))
    for x, y, s, col in ((SAFE[0] + 470, SAFE[1] + 40, 46, YELLOW), (SAFE[2] - 60, SAFE[3] - 120, 40, WHITE),
                         (lx - 520, SAFE[3] - 60, 30, PINK), (lx + 430, SAFE[1] + 20, 34, WHITE),
                         (1180, 300, 28, WHITE), (1420, 260, 36, YELLOW)):
        c.alpha_composite(_star(s, col), (x - s // 2, y - s // 2))
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    c.convert("RGB").save(out, "PNG", optimize=True)
    return out


def avatar(out: Path, size: int = 800, world: bool = False) -> Path:
    """Hoppy's big happy face on a warm sunburst inside a rainbow ring: reads at 40 px in comments and search."""
    _setup()
    s = size * 2
    im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    bg = Image.radial_gradient("L").resize((s, s))
    warm = Image.composite(Image.new("RGB", (s, s), (255, 128, 40)), Image.new("RGB", (s, s), (255, 232, 96)), bg)
    disc = Image.new("L", (s, s), 0)
    ImageDraw.Draw(disc).ellipse([0, 0, s - 1, s - 1], fill=255)
    im.paste(warm.convert("RGBA"), (0, 0), disc)
    rays = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    _rays(ImageDraw.Draw(rays), s / 2, s * .5, 18, 40, s)
    im.alpha_composite(Image.composite(rays.filter(ImageFilter.GaussianBlur(4)), Image.new("RGBA", (s, s)), disc))
    full = sprite("hoppy", int(s * 1.5), 2, "open", "excited", "down")
    bb = full.getbbox()
    head = full.crop((bb[0], bb[1], bb[2], bb[1] + int((bb[3] - bb[1]) * .62)))      # head + scarf: the face, big
    hw = int(s * .72)
    head = head.resize((hw, int(head.height * hw / head.width)), Image.LANCZOS)
    layer = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    sh = Image.new("RGBA", head.size, (0, 0, 0, 0))
    sh.paste(NAVY_DEEP + (130,), (0, 0), head.getchannel("A"))
    y = int(s * .17)
    layer.alpha_composite(sh.filter(ImageFilter.GaussianBlur(s // 60)), ((s - hw) // 2, y + s // 50))
    layer.alpha_composite(head, ((s - hw) // 2, y))
    im.alpha_composite(Image.composite(layer, Image.new("RGBA", (s, s)), disc))
    ring = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    rd = ImageDraw.Draw(ring)
    cols = [CORAL, ORANGE, YELLOW, GREEN, BLUE, PURPLE, PINK]
    wd = int(s * .045)
    for k in range(72):                                                   # a rainbow ring, colour by colour
        a0, a1 = k * 5, k * 5 + 5.6
        rd.arc([wd // 2, wd // 2, s - wd // 2, s - wd // 2], a0, a1, fill=cols[(k // 3) % len(cols)] + (255,), width=wd)
    rd.ellipse([wd, wd, s - wd, s - wd], outline=WHITE + (255,), width=int(s * .014))
    im.alpha_composite(ring)
    for x, yy, z in ((.2, .2, .07), (.82, .24, .055)):
        st = _star(int(s * z), WHITE)
        im.alpha_composite(st, (int(s * x - st.width / 2), int(s * yy - st.height / 2)))
    if world:
        gl = _globe(int(s * .34))
        im.alpha_composite(gl, (int(s * .64), int(s * .62)))
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    im.resize((size, size), Image.LANCZOS).save(out, "PNG", optimize=True)
    return out


def watermark(avatar_png: Path, out: Path, size: int = 150) -> Path:
    """The video watermark: the profile picture as a round badge (transparent outside)."""
    a = Image.open(avatar_png).convert("RGBA").resize((size, size), Image.LANCZOS)
    out = Path(out)
    a.save(out, "PNG", optimize=True)
    return out


def kit(out_dir: Path) -> list[Path]:
    d = Path(out_dir)
    files = []
    for world, tag in ((False, "croakaboo"), (True, "croakaboo-world")):
        files.append(banner(d / f"{tag}-banner-2560x1440.png", world))
        av = avatar(d / f"{tag}-profile-800x800.png", world=world)
        files += [av, watermark(av, d / f"{tag}-watermark-150x150.png")]
    return files


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("out_dir")
    for f in kit(Path(ap.parse_args().out_dir)):
        print(f)
