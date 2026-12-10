"""WEZEST 10 CORE 앱 아이콘을 만든다 (icon-192 / icon-512 / apple-touch-icon 180)."""
import math
import os

from PIL import Image, ImageDraw, ImageFilter, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
FONT_BOLD = "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"
FONT_REG = "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"

BURGUNDY_TOP = (198, 68, 50)
BURGUNDY_BOTTOM = (143, 40, 30)
CREAM = (251, 247, 240)
GOLD = (231, 201, 138)


def lerp(a, b, t):
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def background(size):
    """위가 조금 밝은 버건디 세로 그라데이션 + 가운데 크림빛 번짐."""
    img = Image.new("RGB", (size, size), BURGUNDY_BOTTOM)
    d = ImageDraw.Draw(img)
    for y in range(size):
        d.line([(0, y), (size, y)], fill=lerp(BURGUNDY_TOP, BURGUNDY_BOTTOM, y / (size - 1)))

    # 가운데를 살짝 밝히는 부드러운 빛
    glow = Image.new("L", (size, size), 0)
    gd = ImageDraw.Draw(glow)
    r = int(size * 0.42)
    gd.ellipse([size // 2 - r, int(size * 0.34) - r, size // 2 + r, int(size * 0.34) + r], fill=70)
    glow = glow.filter(ImageFilter.GaussianBlur(size * 0.09))
    light = Image.new("RGB", (size, size), (255, 233, 208))
    img = Image.composite(light, img, glow.point(lambda v: v // 2))

    # 테두리 가까이에 가는 금색 원 (마스크로 잘려도 자연스럽게)
    ring = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    rd = ImageDraw.Draw(ring)
    pad = size * 0.055
    rd.ellipse([pad, pad, size - pad, size - pad], outline=GOLD + (70,), width=max(2, size // 190))
    img = Image.alpha_composite(img.convert("RGBA"), ring).convert("RGB")
    return img


def tracked_text(draw, xy, text, font, fill, tracking):
    """글자 사이를 띄워 그린다. 가운데 정렬을 위해 폭을 먼저 잰다."""
    widths = [draw.textlength(ch, font=font) for ch in text]
    total = sum(widths) + tracking * (len(text) - 1)
    x, y = xy
    x -= total / 2
    for ch, w in zip(text, widths):
        draw.text((x, y), ch, font=font, fill=fill)
        x += w + tracking
    return total


def build(size):
    scale = 4
    s = size * scale
    img = background(s)
    d = ImageDraw.Draw(img)

    f_top = ImageFont.truetype(FONT_BOLD, int(s * 0.105))
    f_num = ImageFont.truetype(FONT_BOLD, int(s * 0.375))
    f_bot = ImageFont.truetype(FONT_BOLD, int(s * 0.088))

    # WEZEST
    tracked_text(d, (s / 2, s * 0.235), "WEZEST", f_top, GOLD, s * 0.028)

    # 10 (살짝 위로 올려 시각적 중심을 맞춘다)
    num = "10"
    w = d.textlength(num, font=f_num)
    num_y = s * 0.315
    # 그림자 한 겹
    d.text(((s - w) / 2 + s * 0.006, num_y + s * 0.010), num, font=f_num, fill=(90, 22, 16))
    d.text(((s - w) / 2, num_y), num, font=f_num, fill=CREAM)

    # 금색 실선
    line_w = s * 0.22
    ly = s * 0.745
    d.line([(s / 2 - line_w / 2, ly), (s / 2 + line_w / 2, ly)], fill=GOLD + (200,) if False else GOLD,
           width=max(2, int(s * 0.008)))

    # CORE
    tracked_text(d, (s / 2, s * 0.775), "CORE", f_bot, CREAM, s * 0.045)

    img = img.resize((size, size), Image.LANCZOS)
    return img


def main():
    for size, name in ((512, "icon-512.png"), (192, "icon-192.png"), (180, "apple-touch-icon.png")):
        icon = build(size).convert("RGB")
        icon.save(os.path.join(HERE, name), "PNG", optimize=True)
        print("saved", name, icon.size)


if __name__ == "__main__":
    main()
