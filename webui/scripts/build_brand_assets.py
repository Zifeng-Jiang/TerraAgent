#!/usr/bin/env python3
"""Build TerraAgent brand assets to match terraagent webui layout conventions."""

from __future__ import annotations

from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
SRC_LOGO = ROOT / "TerraAgent_logo.png"
SRC_PAGE = ROOT / "TerraAgent_logo_page.png"
OUT = Path(__file__).resolve().parents[1] / "public"
BRAND = OUT / "brand"

# terraagent sidebar logo canvas
SIDEBAR_W, SIDEBAR_H = 400, 75
# terraagent tab icons
FAVICON_SIZE = 32
ICON_W, ICON_H = 73, 75
APPLE_TOUCH = 180
# Left portion of the full logo used as the page/favicon icon source.
ICON_LEFT_RATIO = 0.38


def _crop_alpha(im: Image.Image, pad: int = 4) -> Image.Image:
    im = im.convert("RGBA")
    bbox = im.getchannel("A").getbbox()
    if not bbox:
        return im
    return im.crop(
        (
            max(0, bbox[0] - pad),
            max(0, bbox[1] - pad),
            min(im.width, bbox[2] + pad),
            min(im.height, bbox[3] + pad),
        )
    )


def _crop_alpha_tight(im: Image.Image, threshold: int = 12, pad: int = 4) -> Image.Image:
    """Crop to opaque pixels only, ignoring faint glow halos."""
    im = im.convert("RGBA")
    alpha = im.getchannel("A")
    mask = alpha.point(lambda value: 255 if value > threshold else 0)
    bbox = mask.getbbox()
    if not bbox:
        return _crop_alpha(im, pad=pad)
    return im.crop(
        (
            max(0, bbox[0] - pad),
            max(0, bbox[1] - pad),
            min(im.width, bbox[2] + pad),
            min(im.height, bbox[3] + pad),
        )
    )


def _derive_page_icon(full_logo: Image.Image) -> Image.Image:
    """Extract the left globe icon from a horizontal logo."""
    icon_w = max(1, int(full_logo.width * ICON_LEFT_RATIO))
    icon = full_logo.crop((0, 0, icon_w, full_logo.height))
    return _crop_alpha_tight(icon)


def _fit_in_box(im: Image.Image, size: tuple[int, int]) -> Image.Image:
    """Scale *im* to fit inside *size* (same strategy as terraagent_logo.png)."""
    w, h = size
    fitted = im.copy()
    fitted.thumbnail((w, h), Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    canvas.paste(fitted, ((w - fitted.width) // 2, (h - fitted.height) // 2), fitted)
    return canvas


def _fill_square(im: Image.Image, size: int) -> Image.Image:
    """Fill a square tab icon (cover crop, same visual weight as terraagent favicon)."""
    im = _crop_alpha_tight(im)
    w, h = im.size
    scale = max(size / w, size / h)
    nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
    resized = im.resize((nw, nh), Image.Resampling.LANCZOS)
    left = (nw - size) // 2
    top = (nh - size) // 2
    return resized.crop((left, top, left + size, top + size))


def _load_page_source(logo_src: Image.Image) -> Image.Image:
    if SRC_PAGE.exists():
        return _crop_alpha_tight(Image.open(SRC_PAGE))
    page_src = _derive_page_icon(logo_src)
    page_src.save(SRC_PAGE, optimize=True)
    print(f"generated page icon source -> {SRC_PAGE}")
    return page_src


def main() -> None:
    BRAND.mkdir(parents=True, exist_ok=True)

    logo_src = _crop_alpha_tight(Image.open(SRC_LOGO))
    sidebar = _fit_in_box(logo_src, (SIDEBAR_W, SIDEBAR_H))
    sidebar.save(BRAND / "terraagent_logo.png", optimize=True)
    sidebar.save(BRAND / "terraagent_logo.webp", format="WEBP", quality=90)

    page_src = _load_page_source(logo_src)
    favicon = _fill_square(page_src, FAVICON_SIZE)
    favicon.save(BRAND / "terraagent_favicon_32.png", optimize=True)
    # Browsers (especially Chrome) handle PNG favicons more reliably than ICO alone.
    favicon.save(OUT / "favicon.png", optimize=True)
    _fit_in_box(page_src, (ICON_W, ICON_H)).save(BRAND / "terraagent_icon.png", optimize=True)
    _fill_square(page_src, APPLE_TOUCH).save(BRAND / "terraagent_apple_touch.png", optimize=True)

    ico_sizes = [16, 32, 48]
    ico_images = [_fill_square(page_src, s) for s in ico_sizes]
    ico_images[0].save(
        OUT / "favicon.ico",
        format="ICO",
        sizes=[(s, s) for s in ico_sizes],
        append_images=ico_images[1:],
    )

    print(f"brand assets -> {BRAND}")
    print(f"favicon.ico / favicon.png -> {OUT}")


if __name__ == "__main__":
    main()
