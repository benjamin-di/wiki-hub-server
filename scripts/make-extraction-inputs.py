"""Generate a synthetic OCR overload and a normal scanned PDF."""

import argparse
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


def page(width, height, size):
    image = Image.new("L", (width, height), 255)
    draw = ImageDraw.Draw(image)
    font_path = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    face = ImageFont.truetype(str(font_path), size) if font_path.exists() else ImageFont.load_default(size)
    lines = ("Synthetic workshop schedule opens at 09:30", "Invoice 4471 total 123.40 paid in full",
             "The quick brown fox jumps over the lazy dog")
    for number, y in enumerate(range(size, height - 2 * size, int(size * 1.6))):
        draw.text((size, y), lines[number % len(lines)], fill=0, font=face)
    return image


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    output = parser.parse_args().output
    output.mkdir(parents=True, exist_ok=True)
    overload = page(14000, 14000, 160)
    overload.save(output / "overload.pdf", resolution=300)
    overload.close()
    pages = [page(2480, 3508, 48) for _ in range(3)]
    pages[0].save(output / "control.pdf", save_all=True, append_images=pages[1:], resolution=300)
    for image in pages:
        image.close()
    print({path.name: path.stat().st_size for path in sorted(output.glob("*.pdf"))})


if __name__ == "__main__":
    main()
