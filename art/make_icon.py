"""Draws launcher.ico: two cards. python art/make_icon.py (needs Pillow)"""
import os

from PIL import Image, ImageDraw

N = 1024
BACK, CARD, SHADOW = "#2c7a6c", "#ffffff", "#a9cfc7"


def card(color, angle, x):
    image = Image.new("RGBA", (N, N))
    ImageDraw.Draw(image).rounded_rectangle([N * .30, N * .20, N * .70, N * .80], N * .05, color)
    return image.rotate(angle, Image.BICUBIC, translate=(round(N * x), 0))


icon = Image.new("RGBA", (N, N))
ImageDraw.Draw(icon).rounded_rectangle([0, 0, N - 1, N - 1], N * .16, BACK)
icon.alpha_composite(card(SHADOW, 14, -.12))
gap = card(BACK, -10, .09).resize((round(N * 1.12),) * 2)       # keeps the two apart
icon.alpha_composite(gap.crop((round(N * .06), round(N * .06), round(N * 1.06), round(N * 1.06))))
icon.alpha_composite(card(CARD, -10, .09))
icon.resize((256, 256), Image.LANCZOS).save(os.path.join(os.path.dirname(os.path.abspath(__file__)), "launcher.ico"),
                                            sizes=[(n, n) for n in (16, 20, 24, 32, 40, 48, 64, 128, 256)])
