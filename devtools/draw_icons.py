"""Draw the app's icons from the logo: `python devtools/draw_icons.py`.

The ten rounded bars are the ones in `chrome.html`. Big icons sit on a dark tile. The small ones
(window, taskbar, next to the clock) are the bars alone, larger and slimmer, in a blue that reads on
light and dark.
"""

import math
from pathlib import Path

from PIL import Image, ImageDraw

ASSETS = Path(__file__).resolve().parent.parent / "musai" / "web" / "assets"
TILE, ON_TILE, ALONE = "#1C1D1F", "#8FB9F0", "#5C94E6"
SHARP = 8  # drawn this many times larger, then reduced


def bars(size: int, share: float, color: str, corner: float | None = None, thick: float = 7.2) -> Image.Image:
    """The logo, `share` of the icon wide. `corner` puts it on the tile: 0 is a full square."""
    big = size * SHARP
    icon = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    draw = ImageDraw.Draw(icon)
    if corner is not None:
        draw.rounded_rectangle((0, 0, big - 1, big - 1), corner * big, fill=TILE)
    unit, middle = big * share / 39, big / 2  # the logo is 39 units wide on its 40-unit board
    wide, reach = thick * unit, (19.5 - thick / 2) * unit
    for step in range(10):
        turn = math.radians(step * 36)
        x, y = middle + reach * math.sin(turn), middle - reach * math.cos(turn)
        draw.line((middle, middle, x, y), fill=color, width=round(wide))
        draw.ellipse((x - wide / 2, y - wide / 2, x + wide / 2, y + wide / 2), fill=color)
    return icon.reduce(SHARP)


def main() -> None:
    for size in (192, 512):  # phones cut their own corners
        bars(size, .62, ON_TILE, 0).convert("RGB").save(ASSETS / f"app-icon-{size}.png", optimize=True)
    small = [bars(size, 1, ALONE, thick=thick) for size, thick in ((16, 5), (20, 5.2), (24, 5.6), (32, 6.2), (40, 6.8))]
    large = [bars(size, .7, ON_TILE, .22) for size in (48, 64, 128, 256)]
    frames = [*small, *large]
    frames[-1].save(ASSETS / "app-icon.ico", sizes=[frame.size for frame in frames], append_images=frames[:-1])
    bars(64, 1, ALONE, thick=5.6).save(ASSETS / "tray-icon.png", optimize=True)


if __name__ == "__main__":
    main()
