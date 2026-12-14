"""Load Devan Ponce's "Prairie" show (2026-12-12 -> 2027-02-12) into the CMS.

Renames the placeholder exhibition (slug devan-ponce, titled "Coming Soon")
to "Prairie" and attaches its 13 works in catalog order. Materials are tags,
reused when one has the exact name. Idempotent: artworks are matched by slug and
updated in place, so re-running after a price or title fix is safe.

Dimensions and photos are not known yet; add them when they are.

Run from cms/:
    DATABASE_URL=... uv run python ingest_devan_prairie.py [--dry-run]
"""

from __future__ import annotations

import sys
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import engine
from app.models import Artist, Artwork, ArtworkTag, Exhibition, ExhibitionArtwork, Tag

EXHIBITION_SLUG = "devan-ponce"
SHOW_TITLE = "Prairie"
ARTIST_SLUG = "devan-ponce"
YEAR = datetime(2026, 1, 1)  # catalog shows the year only

# (slug, title, price, materials) in catalog order.
WORKS: list[tuple[str, str, str, list[str]]] = [
    ("coastal-prairie-bluff", "Coastal Prairie Bluff", "$8,200", ["Stainless steel", "Porcelain"]),
    ("prairie", "Prairie", "$1,800", ["Stainless steel", "Porcelain"]),
    ("tide-table", "Tide Table", "$3,800", ["Glass", "Ceramic"]),
    ("geometric-flower-bench", "Geometric Flower Bench", "$7,600", ["Maple"]),
    ("trophy-cascade", "Trophy Cascade", "$400", ["Ceramic"]),
    ("flag", "Flag", "$420", ["Wood", "Porcelain"]),
    ("ladybug", "Ladybug", "$150", ["Porcelain", "Maple"]),
    ("spotted-cucumber-beetle", "Spotted Cucumber Beetle", "$150", ["Porcelain", "Maple"]),
    ("shallow-blue", "Shallow Blue", "$400", ["Porcelain"]),
    ("big-blue", "Big Blue", "$600", ["Porcelain"]),
    ("long-blue", "Long Blue", "$400", ["Porcelain"]),
    ("small-white", "Small White", "$350", ["Porcelain"]),
    ("big-white", "Big White", "$400", ["Porcelain"]),
]

SLUG_PREFIX = "devan-ponce-"  # artwork slugs are global; keep these distinct


def get_tag(db: Session, name: str, tenant_id: int | None) -> Tag:
    # Exact-name match: the catalog prints tag names as-is, so "glass" won't do for "Glass".
    tag = db.execute(select(Tag).where(Tag.name == name)).scalars().first()
    if tag:
        return tag
    slug = name.lower().replace(" ", "-")
    if db.execute(select(Tag).where(Tag.slug == slug)).scalars().first():
        slug = f"{slug}_1"
    tag = Tag(name=name, slug=slug, tenant_id=tenant_id)
    db.add(tag)
    db.flush()
    print(f"  new tag {name!r} ({slug})")
    return tag


def main(dry_run: bool) -> None:
    with Session(engine) as db:
        ex = db.execute(select(Exhibition).where(Exhibition.slug == EXHIBITION_SLUG)).scalars().one()
        artist = db.execute(select(Artist).where(Artist.slug == ARTIST_SLUG)).scalars().one()
        tenant_id = ex.tenant_id

        print(f"exhibition {ex.id}: {ex.title!r} -> {SHOW_TITLE!r}")
        ex.title = SHOW_TITLE
        ex.listing_title = SHOW_TITLE

        db.query(ExhibitionArtwork).filter(ExhibitionArtwork.exhibition_id == ex.id).delete()

        for order, (slug, title, price, materials) in enumerate(WORKS):
            slug = SLUG_PREFIX + slug
            aw = db.execute(select(Artwork).where(Artwork.slug == slug)).scalars().first()
            verb = "update" if aw else "create"
            if aw is None:
                aw = Artwork(slug=slug, tenant_id=tenant_id)
                db.add(aw)
            aw.title = title
            aw.price = price
            aw.date = YEAR
            aw.artists = [artist]
            aw.tags = [get_tag(db, m, tenant_id) for m in materials]
            db.flush()
            for i, tag in enumerate(aw.tags):  # keep materials in the order given
                db.query(ArtworkTag).filter_by(artwork_id=aw.id, tag_id=tag.id).update({"sort_order": i})
            db.add(ExhibitionArtwork(exhibition_id=ex.id, artwork_id=aw.id, sort_order=order))
            print(f"  {order + 1:>2}. {verb} {title} | {price} | {', '.join(materials)}")

        if dry_run:
            db.rollback()
            print("DRY RUN: rolled back")
        else:
            db.commit()
            print("COMMIT_OK")


if __name__ == "__main__":
    main(dry_run="--dry-run" in sys.argv)
