#!/usr/bin/env python3
"""Convert JPG/JPEG/PNG images to WebP and/or AVIF, then move them into an output folder.

The original source images are never modified or deleted. Converted files are written
to a temporary location first and only moved into the output folder once the save has
succeeded, so a failed conversion never leaves a broken file behind.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator

from PIL import Image, ImageOps, features

LOG = logging.getLogger("convert_images")

SOURCE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
DEFAULT_OUT = "img/new"


@dataclass
class Stats:
    """Aggregate counters for the final summary table."""

    converted: int = 0
    skipped: int = 0
    failed: int = 0
    bytes_before: int = 0
    bytes_after: int = 0
    failures: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# AVIF backend detection
# --------------------------------------------------------------------------- #
def detect_avif_backend() -> str | None:
    """Return ``"native"``, ``"plugin"`` or ``None`` if AVIF is unavailable.

    Pillow 11.3+ ships native AVIF support. Older Pillow versions need the
    ``pillow-avif-plugin`` package, which registers the AVIF codec on import.
    """

    if features.check("avif") and "AVIF" in Image.registered_extensions().values():
        return "native"

    try:
        import pillow_avif  # noqa: F401  (import side effect registers AVIF)

        if "AVIF" in Image.registered_extensions().values():
            return "plugin"
    except ImportError:
        pass

    return None


def require_avif_backend() -> str:
    """Return the AVIF backend or exit with the exact pip command to fix it."""

    backend = detect_avif_backend()
    if backend is not None:
        return backend

    LOG.error(
        "No AVIF encoder found. Install one of:\n"
        "  pip install --upgrade Pillow>=11.3   (native AVIF)\n"
        "  pip install pillow-avif-plugin       (fallback plugin)"
    )
    sys.exit(2)


# --------------------------------------------------------------------------- #
# File discovery
# --------------------------------------------------------------------------- #
def iter_source_files(input_path: Path, recursive: bool) -> Iterator[Path]:
    """Yield source image files (case-insensitive extensions)."""

    if input_path.is_file():
        if input_path.suffix.lower() in SOURCE_EXTENSIONS:
            yield input_path
        return

    pattern = "**/*" if recursive else "*"
    for entry in sorted(input_path.glob(pattern)):
        if entry.is_file() and entry.suffix.lower() in SOURCE_EXTENSIONS:
            yield entry


# --------------------------------------------------------------------------- #
# Image processing
# --------------------------------------------------------------------------- #
def load_image(path: Path) -> Image.Image:
    """Open an image, apply EXIF orientation and normalise the colour mode."""

    with Image.open(path) as src:
        img = ImageOps.exif_transpose(src)

    has_alpha = img.mode in ("RGBA", "LA") or (
        img.mode == "P" and "transparency" in img.info
    )
    if has_alpha:
        img = img.convert("RGBA")
    elif img.mode != "RGB":
        img = img.convert("RGB")

    return img


def resize_image(img: Image.Image, max_width: int) -> Image.Image:
    """Downscale to ``max_width`` keeping aspect ratio. Never upscales."""

    if img.width <= max_width:
        return img

    new_height = round(img.height * max_width / img.width)
    return img.resize((max_width, new_height), Image.LANCZOS)


def save_image(img: Image.Image, dest: Path, fmt: str, quality: int) -> None:
    """Save ``img`` to ``dest`` in the given format with tuned settings."""

    fmt = fmt.upper()
    if fmt == "WEBP":
        img.save(dest, "WEBP", quality=quality, method=6)
    elif fmt == "AVIF":
        img.save(dest, "AVIF", quality=quality, speed=6)
    else:  # pragma: no cover - guarded by argparse choices
        raise ValueError(f"Unsupported format: {fmt}")


# --------------------------------------------------------------------------- #
# Per-file conversion
# --------------------------------------------------------------------------- #
def convert_one(
    src: Path,
    out_dir: Path,
    formats: list[str],
    quality: dict[str, int],
    max_width: int,
    overwrite: bool,
    dry_run: bool,
) -> tuple[int, int] | None:
    """Convert a single source file. Returns ``(before, after)`` bytes or ``None`` if skipped."""

    before = src.stat().st_size
    base = src.stem

    for fmt in formats:
        final = out_dir / f"{base}.{fmt.lower()}"
        if final.exists() and not overwrite:
            LOG.info("SKIP  %s (already exists)", final.name)
            return None

    if dry_run:
        for fmt in formats:
            final = out_dir / f"{base}.{fmt.lower()}"
            LOG.info("PLAN  %s -> %s", src, final)
        return before, 0

    img = resize_image(load_image(src), max_width)

    after_total = 0
    for fmt in formats:
        final = out_dir / f"{base}.{fmt.lower()}"
        tmp_path: Path | None = None
        try:
            fd, tmp_name = tempfile.mkstemp(
                dir=out_dir, prefix=f".{base}.", suffix=f".{fmt.lower()}.tmp"
            )
            os.close(fd)
            tmp_path = Path(tmp_name)
            save_image(img, tmp_path, fmt, quality[fmt.upper()])
            os.replace(tmp_path, final)
            tmp_path = None
            after_total += final.stat().st_size
            LOG.info(
                "OK    %s -> %s (%d bytes)",
                src.name,
                final.name,
                final.stat().st_size,
            )
        except Exception as exc:  # noqa: BLE001 - one bad file must not stop the batch
            LOG.error("FAIL  %s [%s]: %s", src.name, fmt, exc)
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    return before, after_total


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Convert JPG/JPEG/PNG images to WebP and/or AVIF.",
    )
    parser.add_argument("input", type=Path, help="Source file or folder")
    parser.add_argument(
        "--formats",
        nargs="+",
        choices=["webp", "avif"],
        default=["webp", "avif"],
        help="Output formats (default: both)",
    )
    parser.add_argument("--quality-webp", type=int, default=80)
    parser.add_argument("--quality-avif", type=int, default=55)
    parser.add_argument("--max-width", type=int, default=1600)
    parser.add_argument("--out", type=Path, default=Path(DEFAULT_OUT))
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing output files (default: skip)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned conversions without changing anything",
    )
    parser.add_argument("--recursive", action="store_true")
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = build_parser().parse_args(argv)

    formats = [f.lower() for f in args.formats]
    quality = {"WEBP": args.quality_webp, "AVIF": args.quality_avif}

    if "avif" in formats:
        backend = require_avif_backend()
        LOG.debug("AVIF backend: %s", backend)

    if not args.input.exists():
        LOG.error("Input path does not exist: %s", args.input)
        return 1

    out_dir: Path = args.out
    if not args.dry_run:
        out_dir.mkdir(parents=True, exist_ok=True)

    stats = Stats()
    seen_bases: set[str] = set()

    for src in iter_source_files(args.input, args.recursive):
        base_key = src.stem.lower()
        if base_key in seen_bases:
            LOG.warning(
                "SKIP  %s (base name '%s' already used by another source)",
                src.name,
                src.stem,
            )
            stats.skipped += 1
            continue
        seen_bases.add(base_key)

        try:
            result = convert_one(
                src,
                out_dir,
                formats,
                quality,
                args.max_width,
                args.overwrite,
                args.dry_run,
            )
        except Exception:  # noqa: BLE001 - keep processing the rest of the batch
            stats.failed += 1
            stats.failures.append(src.name)
            continue

        if result is None:
            stats.skipped += 1
            continue

        before, after = result
        stats.converted += 1
        if args.dry_run:
            continue

        stats.bytes_before += before
        stats.bytes_after += after
        saved = 0.0 if before == 0 else (before - after) / before * 100
        LOG.info(
            "      %s: %d -> %d bytes (%.1f%% saved)",
            src.name,
            before,
            after,
            saved,
        )

    print_summary(stats, args.dry_run)
    return 1 if stats.failed else 0


def print_summary(stats: Stats, dry_run: bool) -> None:
    """Print the final summary table."""

    if dry_run:
        LOG.info(
            "Dry run complete: %d planned, %d skipped, %d failed",
            stats.converted or 0,
            stats.skipped,
            stats.failed,
        )
        return

    saved = 0.0 if stats.bytes_before == 0 else (
        (stats.bytes_before - stats.bytes_after) / stats.bytes_before * 100
    )
    LOG.info(
        "\n"
        "Summary\n"
        "  converted : %d\n"
        "  skipped   : %d\n"
        "  failed    : %d\n"
        "  before    : %d bytes\n"
        "  after     : %d bytes\n"
        "  saved     : %.1f%%",
        stats.converted,
        stats.skipped,
        stats.failed,
        stats.bytes_before,
        stats.bytes_after,
        saved,
    )
    if stats.failures:
        LOG.info("  failed files: %s", ", ".join(stats.failures))


if __name__ == "__main__":
    raise SystemExit(main())