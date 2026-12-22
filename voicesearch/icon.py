"""Draws the app and tray icons in code, so there are no image files to keep in sync."""

from PIL import Image, ImageDraw

BLUE = (47, 111, 222, 255)
GREY = (120, 120, 128, 255)
RED = (217, 48, 37, 255)
WHITE = (255, 255, 255, 255)
BARS = (0.35, 0.65, 1.0, 0.75, 0.45)  # sound-wave bar heights


def draw(size: int = 256, state: str = "app") -> Image.Image:
    """state: 'app' (blue), 'recording' (blue + red dot) or 'paused' (grey)."""
    s = size * 4  # draw large, then shrink for smooth edges
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = s * 0.06
    d.rounded_rectangle((pad, pad, s - pad, s - pad), radius=s * 0.22,
                        fill=GREY if state == "paused" else BLUE)

    bar_w = s * 0.085
    gap = s * 0.05
    total = len(BARS) * bar_w + (len(BARS) - 1) * gap
    x = (s - total) / 2
    max_h = s * 0.5
    for h in BARS:
        bh = max_h * h
        y0 = (s - bh) / 2
        d.rounded_rectangle((x, y0, x + bar_w, y0 + bh), radius=bar_w / 2, fill=WHITE)
        x += bar_w + gap

    if state == "recording":
        r = s * 0.16
        cx, cy = s - pad - r * 0.9, pad + r * 0.9
        d.ellipse((cx - r - s * 0.03, cy - r - s * 0.03, cx + r + s * 0.03, cy + r + s * 0.03),
                  fill=WHITE)
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=RED)
    return img.resize((size, size), Image.LANCZOS)


def save_app_icons(folder) -> None:
    """Writes icon.png (macOS/Linux) and icon.ico (Windows) for the app build."""
    from pathlib import Path
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    big = draw(1024)
    big.save(folder / "icon.png")
    big.save(folder / "icon.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64),
                                         (128, 128), (256, 256)])


if __name__ == "__main__":
    import sys
    save_app_icons(sys.argv[1] if len(sys.argv) > 1 else "assets")
