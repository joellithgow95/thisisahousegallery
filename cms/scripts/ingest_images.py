#!/usr/bin/env python
"""Ingest images: process, store, and create DB records.

Reuses the CMS imaging pipeline (app.imaging), storage abstraction
(app.storage), and ORM models (app.models) — no HTTP API dependency.

Usage:
    cd cms/

    # Phase 1: Ingest — process images and create DB records
    uv run python -m scripts.ingest_images ingest \
        --src ./joey-photos/ \
        --credit "Photo by Joey"

    # Phase 2: Link — associate ingested images with content
    uv run python -m scripts.ingest_images link-exhibition "artist-name" \
        --image-ids 1,2,3 --category showcard

    uv run python -m scripts.ingest_images link-artwork "artwork-slug" \
        --image-ids 4,5 --caption "Detail view"
"""

from __future__ import annotations

import hashlib
import io
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import click
from PIL import Image as PILImage
from PIL import ImageOps
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import engine
from app.imaging import GeneratedRendition, generate_renditions, rendition_rel_path
from app.models import Image, Rendition
from app.storage import Storage, get_storage


_HEIC_EXTENSIONS = {".heic", ".heif"}
_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".tiff", ".tif"} | _HEIC_EXTENSIONS

# MIME types for storage backends that need them (notably S3)
_MIME_MAP = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".tiff": "image/tiff",
    ".tif": "image/tiff",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _detect_images(src: Path) -> list[Path]:
    """Return all image files under *src*, sorted alphabetically."""
    return sorted(
        p for p in src.rglob("*")
        if p.suffix.lower() in _IMAGE_EXTENSIONS and p.is_file()
    )


def _title_from_filename(path: Path) -> str:
    """Derive a human-readable title from a filename.

    Converts ``01_installation_view.jpg`` → ``01 Installation View``.
    """
    stem = path.stem
    # Replace common separators with spaces, collapse runs
    name = stem.replace("_", " ").replace("-", " ").replace(".", " ")
    name = " ".join(name.split())
    return name


def _original_rel_path(name: str, data: bytes) -> str:
    """Compute the relative storage key for an original image.

    Scheme: ``originals/YYYY/basename-<content hash>.ext``. Cameras reuse names
    like IMG_0002.JPG, so the name alone would overwrite another show's photo.
    """
    year = datetime.now(timezone.utc).strftime("%Y")
    path = Path(name)
    digest = hashlib.sha256(data).hexdigest()[:10]
    return f"{settings.media_originals_dir}/{year}/{path.stem}-{digest}{path.suffix.lower()}"


def _content_type(path: Path) -> str:
    return _MIME_MAP.get(path.suffix.lower(), "application/octet-stream")


@dataclass
class PreparedImage:
    rel_path: str
    data: bytes
    width: int
    height: int
    renditions: list[GeneratedRendition]


def _heic_to_jpeg(data: bytes) -> bytes:
    """Convert HEIC to JPEG, which every browser and editor can open."""
    with PILImage.open(io.BytesIO(data)) as im:
        upright = ImageOps.exif_transpose(im).convert("RGB")
        buf = io.BytesIO()
        upright.save(buf, format="JPEG", quality=95, icc_profile=im.info.get("icc_profile"))
    return buf.getvalue()


def prepare_image(path: Path, storage: Storage) -> PreparedImage:
    """Decode a file and build its renditions. Touches neither storage nor DB."""
    data = path.read_bytes()
    name = path.name
    # Hash the source file, not the JPEG: re-encoding may differ between versions.
    source = data
    if path.suffix.lower() in _HEIC_EXTENSIONS:
        data = _heic_to_jpeg(data)
        name = f"{path.stem}.jpg"
    with PILImage.open(io.BytesIO(data)) as im:
        width, height = ImageOps.exif_transpose(im).size
    return PreparedImage(
        rel_path=_original_rel_path(name, source),
        data=data,
        width=width,
        height=height,
        renditions=generate_renditions(data, storage),
    )


def store_image(
    db: Session, storage: Storage, item: PreparedImage, *, title: str, alt: str, credit: str
) -> tuple[Image, bool]:
    """Save a prepared image and its rows; return (image, created).

    The key contains a content hash, so a re-run finds the existing row.
    """
    existing = db.execute(
        select(Image).where(Image.file_path == item.rel_path)
    ).scalars().first()
    if existing:
        return existing, False

    storage.put(item.rel_path, item.data, content_type=_content_type(Path(item.rel_path)))
    img = Image(
        title=title, alt=alt, credit=credit, description="",
        file_path=item.rel_path, width=item.width, height=item.height,
        file_size=len(item.data),
    )
    db.add(img)
    db.flush()  # get img.id
    for rr in item.renditions:
        if rr.error:
            continue
        r_rel = rendition_rel_path(img.id, rr.key)
        storage.put(r_rel, rr.data, content_type="image/webp")
        db.add(Rendition(
            image_id=img.id, filter_spec=rr.filter_spec, file_path=r_rel,
            width=rr.width, height=rr.height, file_size=len(rr.data),
        ))
    return img, True


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


@click.group()
def cli():
    """House Gallery image ingestion tools."""


# ==============================
# ingest
# ==============================


@cli.command()
@click.option("--src", required=True,
              type=click.Path(exists=True, file_okay=False, path_type=Path),
              help="Directory of images to ingest")
@click.option("--credit", default="",
              help="Default photo credit for all images")
@click.option("--alt", default="",
              help="Default alt text for all images")
@click.option("--title-from-filename/--no-title-from-filename",
              default=True,
              help="Derive title from filename (strip ext, replace _ with space)")
@click.option("--dry-run", is_flag=True,
              help="Preview what would be ingested without writing")
@click.option("--batch-size", type=int, default=25,
              help="Images per DB commit (0 = single commit at end)")
def ingest(src, credit, alt, title_from_filename, dry_run, batch_size):
    """Ingest images from SRC directory into the CMS."""
    files = _detect_images(src)
    if not files:
        click.echo("No image files found.", err=True)
        sys.exit(1)

    storage = get_storage()
    total = len(files)
    click.echo(f"Found {total} image(s) to ingest")
    click.echo(f"  storage backend : {type(storage).__name__}")
    click.echo(f"  media root      : {settings.media_root}")
    if batch_size > 0:
        click.echo(f"  batch commit    : every {batch_size} images")
    else:
        click.echo("  batch commit    : disabled (single commit at end)")
    click.echo("")

    results: list[dict] = []
    def prepare(path: Path) -> PreparedImage | Exception:
        try:
            return prepare_image(path, storage)
        except Exception as exc:  # noqa: BLE001 - report, don't crash the batch
            return exc

    # Work in chunks so only a few decoded photos are in memory at once.
    workers = 4
    with Session(engine) as db, ThreadPoolExecutor(workers) as pool:
        prepared = (
            pair
            for start in range(0, total, workers)
            for pair in zip(
                files[start:start + workers],
                pool.map(prepare, files[start:start + workers]),
            )
        )
        for idx, (filepath, item) in enumerate(prepared, start=1):
            click.echo(f"  [{idx:>{len(str(total))}}/{total}] {filepath.name} ...",
                       nl=False)
            if isinstance(item, Exception):
                click.echo(f"  SKIP (decode failed: {item})")
                continue
            for rr in item.renditions:
                if rr.error:
                    click.echo(f"\n           WARN  {rr.key}: {rr.error}")

            title = (_title_from_filename(filepath)
                     if title_from_filename else filepath.stem)
            image_id = None
            if dry_run:
                click.echo("  OK (dry-run)")
            else:
                try:
                    img, created = store_image(
                        db, storage, item, title=title, alt=alt or title, credit=credit
                    )
                except Exception:
                    # Stop here: a half-written
                    # image must not be committed by a later batch.
                    db.rollback()
                    raise
                image_id = img.id
                click.echo(f"  {'done' if created else 'already ingested'}  id={img.id}")

            results.append({
                "id": image_id,
                "file": filepath.name,
                "title": title,
                "width": item.width,
                "height": item.height,
                "file_size": len(item.data),
                "storage_path": item.rel_path,
                "renditions": sum(1 for r in item.renditions if not r.error),
            })

            # --- Periodic commit ---
            if not dry_run and batch_size > 0 and idx % batch_size == 0:
                db.commit()
                click.echo(f"           committed {idx}/{total}")

        # --- Final commit ---
        if not dry_run and results:
            db.commit()

    # --- Manifest ---
    click.echo("")
    click.echo("─" * 100)
    click.echo(f"{'ID':>6} | {'Title':48} | {'W':5} | {'H':5} | {'Size':9} | Rends")
    click.echo("─" * 100)
    for r in results:
        rid = str(r["id"]) if r["id"] is not None else "—"
        click.echo(
            f"{rid:>6} | {r['title'][:48]:48} | "
            f"{r['width']:5} | {r['height']:5} | "
            f"{r['file_size']:>9} | {r['renditions']}"
        )
    click.echo("─" * 100)
    click.echo(f"{len(results)} image(s) processed ({'dry-run' if dry_run else 'ingested'})")


# ==============================
# link-exhibition
# ==============================


@cli.command()
@click.argument("slug")
@click.option("--image-ids", required=True,
              help="Comma-separated list of image IDs")
@click.option("--category",
              type=click.Choice(
                  ["showcard", "installation", "opening_reception", "in_progress"]
              ),
              default="installation",
              help="Exhibition photo category")
def link_exhibition(slug, image_ids, category):
    """Link ingested images to an exhibition as ExhibitionPhoto rows."""
    ids = [int(x.strip()) for x in image_ids.split(",")]

    from sqlalchemy import func, select

    from app.models import Exhibition, ExhibitionPhoto, Image

    with Session(engine) as db:
        exhibition = db.execute(
            select(Exhibition).where(Exhibition.slug == slug)
        ).scalars().first()

        if exhibition is None:
            click.echo(f"Exhibition '{slug}' not found.", err=True)
            sys.exit(1)

        # Determine next sort_order
        max_order = db.execute(
            select(func.coalesce(func.max(ExhibitionPhoto.sort_order), -1))
            .where(ExhibitionPhoto.exhibition_id == exhibition.id)
        ).scalar()

        added = 0
        skipped = 0
        for i, img_id in enumerate(ids, start=1):
            img = db.get(Image, img_id)
            if img is None:
                click.echo(f"  SKIP: Image {img_id} not found")
                skipped += 1
                continue

            exists = db.execute(
                select(ExhibitionPhoto).where(
                    ExhibitionPhoto.exhibition_id == exhibition.id,
                    ExhibitionPhoto.image_id == img_id,
                )
            ).first()
            if exists:
                click.echo(f"  SKIP: Image {img_id} already linked")
                skipped += 1
                continue

            db.add(ExhibitionPhoto(
                exhibition_id=exhibition.id,
                image_id=img_id,
                category=category,
                sort_order=max_order + i,
            ))
            added += 1

        db.commit()
        click.echo(f"Linked {added} image(s) to exhibition '{slug}' as {category}")
        if skipped:
            click.echo(f"  skipped: {skipped}")


# ==============================
# link-artwork
# ==============================


@cli.command()
@click.argument("slug")
@click.option("--image-ids", required=True,
              help="Comma-separated list of image IDs")
@click.option("--caption", default="",
              help="Caption for the artwork image")
def link_artwork(slug, image_ids, caption):
    """Link ingested images to an artwork as ArtworkImage rows."""
    ids = [int(x.strip()) for x in image_ids.split(",")]

    from sqlalchemy import func, select

    from app.models import Artwork, ArtworkImage, Image

    with Session(engine) as db:
        artwork = db.execute(
            select(Artwork).where(Artwork.slug == slug)
        ).scalars().first()

        if artwork is None:
            click.echo(f"Artwork '{slug}' not found.", err=True)
            sys.exit(1)

        max_order = db.execute(
            select(func.coalesce(func.max(ArtworkImage.sort_order), -1))
            .where(ArtworkImage.artwork_id == artwork.id)
        ).scalar()

        added = 0
        skipped = 0
        for i, img_id in enumerate(ids, start=1):
            img = db.get(Image, img_id)
            if img is None:
                click.echo(f"  SKIP: Image {img_id} not found")
                skipped += 1
                continue

            exists = db.execute(
                select(ArtworkImage).where(
                    ArtworkImage.artwork_id == artwork.id,
                    ArtworkImage.image_id == img_id,
                )
            ).first()
            if exists:
                click.echo(f"  SKIP: Image {img_id} already linked")
                skipped += 1
                continue

            db.add(ArtworkImage(
                artwork_id=artwork.id,
                image_id=img_id,
                caption=caption,
                sort_order=max_order + i,
            ))
            added += 1

        db.commit()
        click.echo(f"Linked {added} image(s) to artwork '{slug}'")
        if skipped:
            click.echo(f"  skipped: {skipped}")


if __name__ == "__main__":
    cli()