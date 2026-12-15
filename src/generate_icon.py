"""The app icon: a rocket lifting off a runway, on the GUI's own background.

    python src/generate_icon.py      writes assets/launcher.ico (+ launcher.png preview)

build.bat runs this before PyInstaller, so the exe gets the icon. gui.py also uses
render() for the system tray icon, so every place the app shows up looks the same.

Design (matches ui/style.css):
    background  the window gradient  #0a1628 -> #1a2a3f -> #2d1b45 (135 deg)
    rocket      white body, fins and nose in the Add app button cyan #4CC2FF
    runway      grey, with amber edge lights; the flame uses the same amber
    edge        a faint cyan border, like the cards and buttons

16 and 24 px get a simpler drawing (no nose colour, solid runway edges), so the icon
stays readable in the system tray.
"""
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
ICO_PATH = ROOT / "assets" / "launcher.ico"
PNG_PATH = ROOT / "assets" / "launcher.png"
SIZES = (16, 24, 32, 48, 64, 128, 256)

BG_STOPS = ((0.0, (10, 22, 40)), (0.25, (26, 42, 63)), (0.75, (45, 27, 69)), (1.0, (31, 37, 50)))
CYAN = (76, 194, 255)          # #4CC2FF
AMBER = (255, 184, 77)
FLAME_CORE = (255, 232, 178)
WHITE = (234, 243, 250)
WINDOW = (26, 42, 63)
RUNWAY = (88, 108, 132)


def _gradient(size, stops):
    """Diagonal (135 deg, top-left to bottom-right) multi-stop gradient."""
    small = 64   # build small, then scale: smooth and fast
    img = Image.new("RGB", (small, small))
    px = img.load()
    for y in range(small):
        for x in range(small):
            t = (x + y) / (2 * (small - 1))
            for (t0, c0), (t1, c1) in zip(stops, stops[1:]):
                if t <= t1:
                    f = (t - t0) / (t1 - t0) if t1 > t0 else 0
                    px[x, y] = tuple(round(a + (b - a) * f) for a, b in zip(c0, c1))
                    break
    return img.resize((size, size), Image.BICUBIC)


def _curve(p0, p1, p2, p3, steps=40):
    """Points along a cubic Bezier curve."""
    points = []
    for i in range(steps + 1):
        t = i / steps
        k = ((1 - t) ** 3, 3 * (1 - t) ** 2 * t, 3 * (1 - t) * t * t, t ** 3)
        points.append(tuple(sum(w * p[axis] for w, p in zip(k, (p0, p1, p2, p3)))
                            for axis in (0, 1)))
    return points


def _draw_runway(d, s, tiny):
    """Runway in perspective, from the middle of the icon to its bottom edge."""
    c, top, bottom = s / 2, s * (0.62 if tiny else 0.60), s
    near_top, near_bottom = s * (0.15 if tiny else 0.13), s * (0.50 if tiny else 0.42)

    def half_width(y):
        return near_top + (near_bottom - near_top) * (y - top) / (bottom - top)

    d.polygon([(c - near_top, top), (c + near_top, top),
               (c + near_bottom, bottom), (c - near_bottom, bottom)], fill=RUNWAY)
    if tiny:
        for side in (-1, 1):   # separate lights would blur: solid amber edges instead
            d.line([(c + side * near_top, top), (c + side * near_bottom, bottom)],
                   fill=AMBER, width=round(s * 0.07))
        return

    y0, y1 = s * 0.84, s * 0.93   # centre line
    d.polygon([(c - half_width(y0) * 0.12, y0), (c + half_width(y0) * 0.12, y0),
               (c + half_width(y1) * 0.12, y1), (c - half_width(y1) * 0.12, y1)], fill=WHITE)
    for f in (0.08, 0.38, 0.72):  # edge lights, bigger when closer
        y, r = top + (bottom - top) * f, s * (0.014 + 0.016 * f)
        for side in (-1, 1):
            x = c + side * (half_width(y) + s * 0.045)
            d.ellipse((x - r, y - r, x + r, y + r), fill=AMBER)


def _draw_rocket(d, s, tiny):
    """Rocket pointing up. Its own units: 100 = rocket height, (0, 0) = middle."""
    unit = s * (0.70 if tiny else 0.50) / 100
    cx, cy = s / 2, s * (0.45 if tiny else 0.43)
    w = 25 if tiny else 19        # body width

    def shape(points, fill, mirror=True):
        """Draw the left half given by `points` together with its mirror image."""
        if mirror:
            points = points + [(-x, y) for x, y in reversed(points)]
        d.polygon([(cx + x * unit, cy + y * unit) for x, y in points], fill=fill)

    shape(_curve((-w * 0.62, 26), (-w * 0.75, 44), (-4, 50), (0, 60 if tiny else 66)), AMBER)
    if not tiny:
        shape(_curve((-w * 0.3, 26), (-w * 0.35, 38), (-2, 42), (0, 50)), FLAME_CORE)

    fin = [(-w * 0.8, -4), (-w * 1.95, 20), (-w * 1.95, 36), (-w * 0.6, 24)]
    shape(fin, CYAN, mirror=False)
    shape([(-x, y) for x, y in fin], CYAN, mirror=False)

    body = _curve((0, -58), (-w * 0.75, -42), (-w * 1.25, -8), (-w * 0.7, 28))
    shape(body, WHITE)
    if not tiny:
        shape([p for p in body if p[1] <= -30], CYAN)   # nose

    r, y = (8.5, -12) if tiny else (7, -10)             # window
    d.ellipse((cx - r * unit, cy + (y - r) * unit, cx + r * unit, cy + (y + r) * unit),
              fill=WINDOW)


def render(size):
    """The icon as an RGBA image of size x size pixels."""
    tiny = size <= 24                     # 16/24 px: simpler and bigger, no border
    s = max(size * 8, 512)                # draw large, then downscale (anti-aliasing)
    margin = 0 if tiny else round(s * 0.04)
    radius = round(s * (0.18 if tiny else 0.22))
    box = (margin, margin, s - 1 - margin, s - 1 - margin)

    # Rounded square with the window's gradient
    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).rounded_rectangle(box, radius=radius, fill=255)
    clear = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    icon = clear.copy()
    icon.paste(_gradient(s, BG_STOPS), (0, 0), mask)

    art = clear.copy()
    d = ImageDraw.Draw(art)
    _draw_runway(d, s, tiny)
    _draw_rocket(d, s, tiny)
    icon.alpha_composite(Image.composite(art, clear, mask))   # clip to the rounded square

    if not tiny:
        # Faint cyan edge, like the cards and buttons
        edge = clear.copy()
        ImageDraw.Draw(edge).rounded_rectangle(
            box, radius=radius, outline=CYAN + (90,), width=max(2, round(s * 0.012)))
        icon.alpha_composite(edge)

    return icon.resize((size, size), Image.LANCZOS)


def write_icon():
    images = [render(n) for n in SIZES]
    ICO_PATH.parent.mkdir(parents=True, exist_ok=True)
    images[-1].save(ICO_PATH, format="ICO", sizes=[(n, n) for n in SIZES],
                    append_images=images[:-1])
    images[-1].save(PNG_PATH)
    print(f"Created {ICO_PATH}")


if __name__ == "__main__":
    write_icon()
