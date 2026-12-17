from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter

S = 1024
MARGIN = 48
RADIUS = 230


def _vertical_gradient(
    size: tuple[int, int], top: tuple[int, int, int], bottom: tuple[int, int, int]
) -> Image.Image:
    w, h = size
    img = Image.new("RGBA", size)
    pix = img.load()
    for y in range(h):
        t = y / max(1, h - 1)
        c = (
            int(top[0] + (bottom[0] - top[0]) * t),
            int(top[1] + (bottom[1] - top[1]) * t),
            int(top[2] + (bottom[2] - top[2]) * t),
            255,
        )
        for x in range(w):
            pix[x, y] = c
    return img


def main() -> None:
    out_dir = Path(__file__).resolve().parent.parent / "packaging"
    out_dir.mkdir(parents=True, exist_ok=True)

    bg = _vertical_gradient((S, S), (28, 42, 72), (8, 13, 24))
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (MARGIN, MARGIN, S - MARGIN, S - MARGIN), RADIUS, fill=255
    )
    icon = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    icon.paste(bg, (0, 0), mask)

    # Halo cian sutil detrás del lente.
    halo = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(halo).ellipse((240, 240, 784, 784), fill=(72, 224, 255, 115))
    halo = halo.filter(ImageFilter.GaussianBlur(95))
    icon.alpha_composite(halo)

    draw = ImageDraw.Draw(icon)
    white = (245, 250, 255, 255)
    cyan = (86, 230, 255, 255)

    # Cuerpo de cámara minimalista.
    draw.rounded_rectangle((210, 320, 814, 750), radius=96, outline=white, width=44)
    # Visor superior.
    draw.rounded_rectangle((360, 228, 575, 326), radius=42, fill=white)
    # Lente exterior e interior.
    draw.ellipse((372, 396, 652, 676), outline=white, width=44)
    draw.ellipse((456, 480, 568, 592), fill=cyan)
    # Punto de escucha activo.
    draw.ellipse((700, 196, 824, 320), fill=(15, 22, 36, 255))
    draw.ellipse((724, 220, 800, 296), fill=cyan)

    # Borde cristalino sutil.
    border = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(border).rounded_rectangle(
        (MARGIN, MARGIN, S - MARGIN, S - MARGIN),
        RADIUS,
        outline=(255, 255, 255, 70),
        width=8,
    )
    icon.alpha_composite(border)

    icon_512 = icon.resize((512, 512), Image.Resampling.LANCZOS)
    icon_512.save(out_dir / "icon.png")
    icon_512.save(
        out_dir / "icon.ico",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    print(f"Iconos generados en: {out_dir}")


if __name__ == "__main__":
    main()
