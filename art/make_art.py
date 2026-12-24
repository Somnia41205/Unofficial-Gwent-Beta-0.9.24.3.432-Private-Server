"""Draws the launcher's pictures: python art/make_art.py  (needs numpy and Pillow)

background.jpg and emblem.png are bundled with the launcher, launcher.ico is its icon. Everything is
drawn here from scratch; nothing comes from the game.
"""
import math
import os
import random

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
W, H = 2120, 1360           # twice the size of the window
SS = 2                      # supersampling of the cards
GOLD = (214, 176, 104)


def noise(w, h, cell, seed):
    """Smooth noise, 0..1."""
    rng = np.random.default_rng(seed)
    small = Image.fromarray((rng.random((h // cell + 3, w // cell + 3)) * 255).astype("uint8"))
    big = small.resize(((w // cell + 3) * cell, (h // cell + 3) * cell), Image.BICUBIC).crop((cell, cell, cell + w, cell + h))
    return np.asarray(big, "float32") / 255


def glow(w, h, cx, cy, rx, ry, power=2.0):
    y, x = np.mgrid[0:h, 0:w].astype("float32")
    d = np.sqrt(((x - cx) / rx) ** 2 + ((y - cy) / ry) ** 2)
    return np.clip(1 - d, 0, 1) ** power


def blob(size, draw, blur=0):
    m = Image.new("L", size, 0)
    draw(ImageDraw.Draw(m))
    return m.filter(ImageFilter.GaussianBlur(blur)) if blur else m


# ---- the emblems: shapes in a square of 1 x 1, drawn white on black
def poly(d, s, pts, fill=255):
    d.polygon([(x * s, y * s) for x, y in pts], fill=fill)


def slash(d, s, x0, y0, x1, y1, w):
    """A claw mark: thin at both ends."""
    n, pts, back = 24, [], []
    for i in range(n + 1):
        t = i / n
        bend = 0.05 * math.sin(math.pi * t)
        x, y = x0 + (x1 - x0) * t + bend, y0 + (y1 - y0) * t
        r = w * math.sin(math.pi * t) ** 0.8 / 2
        pts.append((x - r, y - r * .35))
        back.append((x + r, y + r * .35))
    poly(d, s, pts + back[::-1])


def claws(d, s):
    slash(d, s, .30, .16, .20, .80, .10)
    slash(d, s, .50, .08, .42, .92, .13)
    slash(d, s, .72, .16, .64, .84, .10)


def sun(d, s):
    for i in range(16):
        a = i * math.pi / 8
        r = .47 if i % 2 == 0 else .36
        w = .075 if i % 2 == 0 else .05
        tip = (.5 + r * math.cos(a), .5 + r * math.sin(a))
        poly(d, s, [tip] + [(.5 + .24 * math.cos(a + k), .5 + .24 * math.sin(a + k)) for k in (w * 3, -w * 3)])
    d.ellipse([.27 * s, .27 * s, .73 * s, .73 * s], fill=0)
    d.ellipse([.31 * s, .31 * s, .69 * s, .69 * s], fill=255)


def crown(d, s, top=.24, base=.74):
    poly(d, s, [(.12, top + .10), (.29, .52), (.5, top - .04), (.71, .52), (.88, top + .10), (.80, base - .06), (.20, base - .06)])
    d.rectangle([.20 * s, (base - .02) * s, .80 * s, (base + .06) * s], fill=255)
    for x, y in ((.12, top + .06), (.5, top - .08), (.88, top + .06)):
        d.ellipse([(x - .05) * s, (y - .05) * s, (x + .05) * s, (y + .05) * s], fill=255)


def axes(d, s):
    for sign in (1, -1):
        m = lambda x, y: (.5 + sign * (x - .5), y)
        poly(d, s, [m(.17, .90), m(.22, .95), m(.80, .17), m(.75, .12)])        # the handle
        edge = [m(.64 + .335 * math.cos(a), .30 + .30 * math.sin(a)) for a in np.linspace(-1.75, .62, 18)]
        poly(d, s, edge + [m(.80, .33), m(.71, .295), m(.655, .23), m(.62, .13)])


def leaf_arrow(d, s):
    poly(d, s, [(.47, .20), (.53, .20), (.53, .94), (.47, .94)])
    poly(d, s, [(.5, .02), (.62, .24), (.5, .19), (.38, .24)])
    for y, k in ((.36, .30), (.52, .34), (.68, .30)):
        for sign in (1, -1):
            pts = []
            for i in range(13):
                t = i / 12
                pts.append((.5 + sign * (.03 + k * t), y + .10 - .20 * t - .07 * math.sin(math.pi * t)))
            for i in range(12, -1, -1):
                t = i / 12
                pts.append((.5 + sign * (.03 + k * t), y + .10 - .20 * t + .07 * math.sin(math.pi * t)))
            poly(d, s, pts)


FACTIONS = [((126, 30, 24), claws, "8"), ((34, 60, 104), crown, "10"), ((28, 30, 34), sun, "7"),
            ((92, 48, 104), axes, "6"), ((40, 88, 44), leaf_arrow, "9")]


def card(color, emblem, number, w=430, h=640):
    """One card with its frame, as RGBA."""
    w, h = w * SS, h * SS
    r, y = 26 * SS, np.linspace(0, 1, h, dtype="float32")[:, None]
    base = np.array(color, "float32")
    light = .55 + .75 * glow(w, h, w * .5, h * .42, w * .75, h * .6, 1.4) + .25 * (noise(w, h, 90 * SS, number.__hash__() % 97) - .5) \
        + .10 * (noise(w, h, 12 * SS, 5) - .5)
    rgb = base[None, None, :] * light[..., None] * (1.12 - .45 * y[..., None])
    img = Image.fromarray(np.clip(rgb, 0, 255).astype("uint8")).convert("RGBA")
    # the emblem with a glow behind it
    size = int(w * .70)
    mark = blob((size, size), lambda d: emblem(d, size))
    place = ((w - size) // 2, int(h * .27))
    for blur, tint, alpha in ((34 * SS, (255, 214, 140), 110), (0, (238, 206, 146), 235)):
        m = Image.new("L", (w, h), 0)
        m.paste(mark, place)
        if blur:
            m = m.filter(ImageFilter.GaussianBlur(blur))
        img.paste(Image.new("RGBA", (w, h), tint + (255,)), (0, 0), m.point(lambda v, a=alpha: v * a // 255))
    shade = Image.new("L", (w, h), 0)       # light from above on the emblem
    shade.paste(mark, place)
    ramp = Image.fromarray((np.repeat(np.clip((y - .3) * 1.9, 0, 1), w, 1) * 120).astype("uint8"))
    img.paste(Image.new("RGBA", (w, h), (92, 58, 22, 255)), (0, 0), ImageChops.multiply(shade, ramp))
    d = ImageDraw.Draw(img)
    # frames
    for inset, width, tone in ((0, 9, (58, 42, 22)), (9, 5, GOLD), (22, 2, (150, 116, 62))):
        i = inset * SS
        d.rounded_rectangle([i, i, w - 1 - i, h - 1 - i], r - i // 2, outline=tone, width=width * SS)
    for cx, cy in ((w * .5, 24 * SS), (w * .5, h - 24 * SS)):
        q = 13 * SS
        d.polygon([(cx - q, cy), (cx, cy - q * .7), (cx + q, cy), (cx, cy + q * .7)], fill=GOLD)
    # the strength in its banner
    bx, bw = 34 * SS, 92 * SS
    d.polygon([(bx, 12 * SS), (bx + bw, 12 * SS), (bx + bw, 150 * SS), (bx + bw / 2, 180 * SS), (bx, 150 * SS)], fill=(30, 22, 15), outline=GOLD, width=4 * SS)
    f = ImageFont.truetype("palab.ttf", 74 * SS)
    d.text((bx + bw / 2, 82 * SS), number, font=f, fill=(244, 226, 184), anchor="mm")
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1], r, fill=255)
    img.putalpha(mask)
    return img


def background():
    # the table: dark wood, lit from the upper right
    grain = noise(W, H, 6, 1) * .35 + np.repeat(noise(W, 8, 5, 2)[:1], H, 0) * .25
    planks = noise(W * 2, H, 300, 3)[:, ::2] * .5
    wood = .55 + .30 * planks + .22 * grain
    light = .20 + 1.05 * glow(W, H, W * .62, H * .30, W * .72, H * 1.05, 1.3)
    rgb = np.array([70, 48, 33], "float32")[None, None, :] * (wood * light)[..., None]
    rgb += np.array([18, 21, 28], "float32")[None, None, :] * (1 - light[..., None]).clip(0, 1) * .55
    img = Image.fromarray(np.clip(rgb, 0, 255).astype("uint8"))
    for y in (H * .20, H * .47, H * .76):       # gaps between the planks
        line = blob((W, H), lambda d, y=y: d.line([(0, y), (W, y + 26)], fill=190, width=5), 2)
        img.paste((8, 6, 5), (0, 0), line)
    # the fan of cards
    pivot = (W * .60, H * 1.27)
    spread = [-33, -16.5, 0, 16.5, 33]
    for (color, emblem, number), a in zip(FACTIONS, spread):
        c = card(color, emblem, number)
        half = c.height * 2 + c.width           # turned around a point below the card
        big = Image.new("RGBA", (half * 2, half * 2), (0, 0, 0, 0))
        big.paste(c, (half - c.width // 2, half - int(c.height * 1.75)))
        turned = big.rotate(-a, Image.BICUBIC).resize((big.width // SS, big.height // SS), Image.LANCZOS)
        x, y = int(pivot[0] - turned.width / 2), int(pivot[1] - turned.height / 2)
        alpha = Image.new("L", (W, H), 0)
        alpha.paste(turned.getchannel("A"), (x, y))
        shadow = Image.new("L", (W, H), 0)
        shadow.paste(alpha, (-16, 22))
        shadow = shadow.filter(ImageFilter.GaussianBlur(26))
        img.paste((0, 0, 0), (0, 0), shadow.point(lambda v: v * 200 // 255))
        layer = Image.new("RGB", (W, H))
        layer.paste(turned.convert("RGB"), (x, y))
        img.paste(layer, (0, 0), alpha)
    out = np.asarray(img, "float32")
    # light over everything, dust, dark edges and a dark left side for the text
    out *= (.46 + .80 * glow(W, H, W * .60, H * .38, W * .70, H * 1.0, 1.2))[..., None]
    out += np.array([255, 190, 110], "float32")[None, None, :] * (.075 * glow(W, H, W * .66, -H * .05, W * .7, H * .95, 1.6))[..., None]
    dust = Image.new("L", (W, H), 0)
    d, rnd = ImageDraw.Draw(dust), random.Random(4)
    for _ in range(170):
        x, y, r = rnd.gauss(W * .60, W * .24), rnd.uniform(0, H * .9), rnd.choice((1.5, 2, 2.5, 4))
        d.ellipse([x - r, y - r, x + r, y + r], fill=rnd.randint(40, 170))
    out += np.array([255, 205, 140], "float32")[None, None, :] * (np.asarray(dust.filter(ImageFilter.GaussianBlur(1.6)), "float32") / 255 * .55)[..., None]
    x = np.linspace(0, 1, W, dtype="float32")[None, :, None]
    out *= np.clip(.42 + 1.25 * x, 0, 1)
    y = np.linspace(0, 1, H, dtype="float32")[:, None, None]
    out *= 1 - .50 * np.clip((y - .66) / .34, 0, 1) ** 1.3
    out += (np.random.default_rng(9).random((H, W, 1)) - .5) * 5      # against banding
    return Image.fromarray(np.clip(out, 0, 255).astype("uint8"))


def emblem(size=512):
    """The launcher's sign: a golden crown on a dark card."""
    s, k = size * 4, size * 4 / 512
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    shape = blob((s, s), lambda d: d.rounded_rectangle([72 * k, 14 * k, s - 72 * k, s - 14 * k], 46 * k, fill=255))
    y = np.linspace(0, 1, s, dtype="float32")[:, None]
    fill = np.array([64, 26, 20], "float32")[None, None, :] * (.62 + .95 * glow(s, s, s * .5, s * .42, s * .5, s * .55, 1.3))[..., None]
    img.paste(Image.fromarray(np.clip(fill, 0, 255).astype("uint8")).convert("RGBA"), (0, 0), shape)
    d = ImageDraw.Draw(img)
    gold = Image.fromarray(np.clip(np.array([250, 216, 140], "float32")[None, None, :] * (1.06 - .48 * y[..., None]) * np.ones((s, s, 1), "float32"), 0, 255).astype("uint8")).convert("RGBA")
    lines = blob((s, s), lambda d: (d.rounded_rectangle([72 * k, 14 * k, s - 72 * k, s - 14 * k], 46 * k, outline=255, width=int(20 * k)),
                                    d.rounded_rectangle([106 * k, 48 * k, s - 106 * k, s - 48 * k], 26 * k, outline=150, width=int(5 * k))))
    img.paste(gold, (0, 0), lines)
    q = int(s * .52)
    mark = blob((q, q), lambda d: crown(d, q))
    m = Image.new("L", (s, s), 0)
    m.paste(mark, ((s - q) // 2, int(s * .24)))
    dark = ImageChops.offset(m, 0, int(7 * k)).filter(ImageFilter.GaussianBlur(6 * k))
    img.paste((0, 0, 0, 255), (0, 0), ImageChops.multiply(dark, shape))
    img.paste(gold, (0, 0), m)
    return img.resize((size, size), Image.LANCZOS)


if __name__ == "__main__":
    background().save(os.path.join(HERE, "background.jpg"), quality=88)
    sign = emblem()
    sign.resize((256, 256), Image.LANCZOS).save(os.path.join(HERE, "emblem.png"))
    sign.save(os.path.join(HERE, "launcher.ico"), sizes=[(n, n) for n in (16, 20, 24, 32, 40, 48, 64, 128, 256)])
