"""Load the December 2026 Google Drive photos and catalogs into the CMS.

Fills the gaps found when the live site was compared with the gallery's Drive
"Exhibitions" folder. Kept as a record. Idempotent: photos are matched by
content, works by slug, so re-running adds nothing.

Deliberately not loaded:
  - Club Weapon's catalog: a copy of A Freak Relevant's with the names swapped.
  - Setup shots and screenshots in Tablets' "Dumpbox" folder.

Run from cms/, with SRC the unzipped "Exhibitions" folder:
    DATABASE_URL=... uv run python ingest_drive_2026_12.py SRC
"""

from __future__ import annotations

import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import engine
from app.models import (
    Artist, Artwork, ArtworkImage, ArtworkTag, Exhibition, ExhibitionArtwork,
    ExhibitionPhoto, Image, Tag,
)
from app.storage import get_storage
from scripts.ingest_images import prepare_image, store_image

PRAIRIE = "15. Prairie"
ATOW = "13. ATOW (NJV + DC)"
TTT_OPENING = (
    "3. T T T/Shared folders/Tablets Tables and Tombstones - Opening Photos - Dumpbox"
)

# (exhibition slug, category, folder, filename regex)
PHOTOS = [
    ("devan-ponce", "showcard", f"{PRAIRIE}/Promotional Materials", r"PRAIRIEFINALDIGITAL\.jpg"),
    ("devan-ponce", "showcard", f"{PRAIRIE}/Promotional Materials", r"PRAIRIEFINALBACKDIGI\.jpg"),
    ("devan-ponce", "installation", f"{PRAIRIE}/Show Documentation", r"(Pinstall.*|Plampsnight)\.jpg"),
    ("devan-ponce", "opening_reception", f"{PRAIRIE}/Opening Night", r"pon\d+\.jpg"),
    ("after-market-techniques-of-worship", "installation", f"{ATOW}/ShowDocumentation", r"install\d.*\.jpg"),
    ("after-market-techniques-of-worship", "opening_reception", f"{ATOW}/openingphotos", r".*\.jpg"),
    ("flicker-show", "opening_reception", "9. FLICKR Show/Opening night", r".*\.jpg"),
    ("tablets-tables-and-tombstones", "opening_reception", TTT_OPENING,
     r"(2023111[12]_\d+\.jpg|IMG_(256[789]|257[0-5]|474[2-9]|4750|9888)\.heic)"),
]

PHOTO_CREDIT = "Photo by Joseph Blake."
SHOWCARD_CREDIT = "Graphic by Joseph Blake."

# Photos of each Prairie work: (artwork slug, filenames). These replace the
# phone shots taken as stand-ins for the printed catalog.
PRAIRIE_WORKS = [
    ("coastal-prairie-bluff", ["Pbigone2", "Pbigone", "Pbigone3", "Pbigone4"]),
    ("prairie", ["Pvent1", "Pvent2"]),
    ("tide-table", ["Ptables1", "Ptables2", "Ptables3", "Ptables4"]),
    ("geometric-flower-bench", ["Pbench1"]),
    ("trophy-cascade", ["Ptrophy1"]),
    ("flag", ["Pflag"]),
    ("ladybug", ["Pbugs1"]),
    ("spotted-cucumber-beetle", ["Pbugs1"]),
    ("shallow-blue", ["Psmallblue"]),
    ("big-blue", ["Pwideblue"]),
    ("long-blue", ["Ptallblue"]),
    ("small-white", ["Pwhite"]),
    ("big-white", ["pwhite2"]),
]

LEEDBACK_TEXT = (
    "<p>Leedback Foops stages the collaborative efforts of Liam Herb and Milo "
    "Moyer-Battick (L&amp;M). A shared vision of absurdist play, and flirtations with "
    "indulgence and innocence form the backdrop of this audio/visual exhibition. The "
    "present mediums are not comfortable staying in their respective lanes, and instead "
    "bleed into each other, reflecting an appreciation of Fluxus artists. Music can be "
    "played through the structure of a painting, and a painting can contain a phone "
    "number to be called or not called by the audience. These collaborations are not "
    "deconstructive, but generative and improvisational in nature.</p>"
)

# Catalog order: (existing title or new, year, size, price, materials)
LEEDBACK = [
    ("Speaker Painting (Serving Ideas for Cold Soups)", 2024, '48"h x 30"w', "$800", []),
    ("Wall mounted glass speaker", 2024, "Dimensions vary", "$300", ["Tempered glass", "steel", "electronics"]),
    ("Ester", 2024, '30"h x 24"w', "$300", ["acrylic on canvas"]),
    ("Speaker Painting (Zagnut)", 2024, '48"h x 36"w', "$800", []),
    ("Hi Sweetie, it's Mom", 2024, '9.5"h x 48"w', "$300", []),
    ("Hanging glass speaker", 2023, "Dimensions vary", "$300", []),
    ("Mail stamps spmats Liam", 2024, '51"h x 47"w', "$500", []),
]

# The catalog leaves sizes as "??" and gives no years or prices.
JUNE_BELL = [
    ("Goodbye Bell", ["Bronze", "Liver of Sulfur Patina"]),
    ("Privacy Bell (Solitude)", ["Bronze", "Liver of Sulfur Patina"]),
    ("Limerence Bell", ["Bronze", "Lamp Black & Bismuth Patina"]),
    ("Sensitive Skin Bell", ["Bronze", "Bismuth", "Ferric Nitrate", "Iron Oxide", "Red Patina"]),
    ("Fancy Pants Bell", ["Bronze", "Bismuth", "Cupric Nitrate", "Red Patina"]),
    ("Wedding Bell", ["Bronze", "Bismuth Patina"]),
    ("Heaven Bell", ["Bronze", "Bismuth Patina"]),
    ("Buddy Bell", ["Bronze", "Liver of Sulfur"]),
    ("Indecision Bell", ["Bronze", "Bismuth", "Lamp Black Patina"]),
    ("Go, Go, Go (Business Bell)", ["Bronze", "Cupric Nitrate"]),
    ("Grief Bell", ["Cast Iron"]),
    ("Control Center (Big Head)", ["Paper Mache"]),
    ("Window In", ["Walnut", "Graphite on Paper"]),
]


# In the database since the Wagtail import, but never linked to their show.
# Tajo McBurnie's piece keeps its "{unknown title}" until someone finds it.
CLUB_WEAPON = [
    "p-data-block-key-o2tj0-smoke-p-137",
    "p-data-block-key-wyfjo-unknown-title-p-138",
]


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def natural(path: Path) -> list:
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", path.name.lower())]


def one(db: Session, model, slug: str):
    return db.execute(select(model).where(model.slug == slug)).scalars().one()


def next_order(db: Session, column, *where) -> int:
    return db.execute(select(func.coalesce(func.max(column), -1)).where(*where)).scalar() + 1


def get_tag(db: Session, name: str, tenant_id: int | None) -> Tag:
    tag = db.execute(select(Tag).where(Tag.name == name)).scalars().first()
    if tag is None:
        slug = slugify(name)
        if db.execute(select(Tag).where(Tag.slug == slug)).scalars().first():
            slug = f"{slug}_1"
        tag = Tag(name=name, slug=slug, tenant_id=tenant_id)
        db.add(tag)
        db.flush()
    return tag


def ingest(db: Session, files: list[tuple[Path, str]]) -> dict[Path, Image]:
    """Store each (file, alt text); return the Image for each file."""
    storage = get_storage()
    out: dict[Path, Image] = {}
    size = 6  # photos decoded at once
    with ThreadPoolExecutor(size) as pool:
        for i in range(0, len(files), size):
            chunk = files[i:i + size]
            for (path, alt), item in zip(chunk, pool.map(lambda f: prepare_image(f[0], storage), chunk)):
                out[path], _ = store_image(db, storage, item, title=path.stem, alt=alt, credit="")
            print(f"  photos {min(i + size, len(files))}/{len(files)}", flush=True)
    return out


def load_photos(db: Session, src: Path) -> None:
    label = {"showcard": "Showcard for", "installation": "Installation view of",
             "opening_reception": "Opening reception of"}
    plan = []  # (exhibition, category, path)
    for slug, category, folder, pattern in PHOTOS:
        found = sorted(
            (p for p in (src / folder).iterdir() if re.fullmatch(pattern, p.name, re.I)), key=natural
        )
        if not found:
            raise SystemExit(f"no photos match {folder}/{pattern}")
        ex = one(db, Exhibition, slug)
        plan += [(ex, category, p) for p in found]

    works = []  # (artwork, path)
    for slug, names in PRAIRIE_WORKS:
        aw = one(db, Artwork, f"devan-ponce-{slug}")
        works += [(aw, src / PRAIRIE / "Show Documentation" / f"{n}.jpg") for n in names]

    alts = {p: f"{label[c]} {ex.title}" for ex, c, p in plan}
    for aw, p in works:
        alts[p] = f"{alts[p]} and {aw.title}" if p in alts else aw.title
    images = ingest(db, list(alts.items()))

    showcards = {p for _, category, p in plan if category == "showcard"}
    for path, img in images.items():
        img.credit = SHOWCARD_CREDIT if path in showcards else PHOTO_CREDIT

    for ex, category, path in plan:
        img = images[path]
        linked = db.execute(select(ExhibitionPhoto.id).where(
            ExhibitionPhoto.exhibition_id == ex.id, ExhibitionPhoto.image_id == img.id)).first()
        if not linked:
            order = next_order(db, ExhibitionPhoto.sort_order, ExhibitionPhoto.exhibition_id == ex.id)
            db.add(ExhibitionPhoto(exhibition_id=ex.id, image_id=img.id, category=category, sort_order=order))
            db.flush()
    for aw in {aw for aw, _ in works}:
        for link in db.execute(
            select(ArtworkImage).join(Image, Image.id == ArtworkImage.image_id)
            .where(ArtworkImage.artwork_id == aw.id,
                   Image.file_path.like("originals/2026/devan-ponce-%"))
        ).scalars():
            db.delete(link)
    db.flush()
    for aw, path in works:
        img = images[path]
        linked = db.execute(select(ArtworkImage.id).where(
            ArtworkImage.artwork_id == aw.id, ArtworkImage.image_id == img.id)).first()
        if not linked:
            order = next_order(db, ArtworkImage.sort_order, ArtworkImage.artwork_id == aw.id)
            db.add(ArtworkImage(artwork_id=aw.id, image_id=img.id, sort_order=order))
            db.flush()


def link_work(db: Session, ex: Exhibition, aw: Artwork, order: int) -> None:
    linked = db.execute(select(ExhibitionArtwork.id).where(
        ExhibitionArtwork.exhibition_id == ex.id, ExhibitionArtwork.artwork_id == aw.id)).first()
    if not linked:
        db.add(ExhibitionArtwork(exhibition_id=ex.id, artwork_id=aw.id, sort_order=order))


def set_materials(db: Session, aw: Artwork, names: list[str]) -> None:
    if db.execute(select(ArtworkTag.id).where(ArtworkTag.artwork_id == aw.id)).first():
        return
    for i, name in enumerate(names):
        db.add(ArtworkTag(artwork_id=aw.id, tag_id=get_tag(db, name, aw.tenant_id).id, sort_order=i))


def new_work(db: Session, ex: Exhibition, artists: list[Artist], title: str) -> Artwork:
    slug = f"{ex.slug}-{slugify(title)}"
    aw = db.execute(select(Artwork).where(Artwork.slug == slug)).scalars().first()
    if aw is None:
        aw = Artwork(slug=slug, title=title, tenant_id=ex.tenant_id, artists=artists)
        db.add(aw)
        db.flush()
    return aw


def load_works(db: Session) -> None:
    ex = one(db, Exhibition, "leedback-foops")
    ex.listing_summary = ex.listing_summary or LEEDBACK_TEXT
    artists = list(ex.artists)
    names = {a.name for a in artists}
    for order, (title, year, size, price, materials) in enumerate(LEEDBACK):
        # Older works keep their title wrapped in a <p> from the Wagtail import.
        aw = next((a for a in db.execute(select(Artwork).where(
            Artwork.title.like(f"%>{title}</p>"))).scalars() if {x.name for x in a.artists} & names), None)
        aw = aw or new_work(db, ex, artists, title)
        aw.date, aw.size, aw.price = datetime(year, 1, 1), size, price
        set_materials(db, aw, materials)
        link_work(db, ex, aw, order)

    ex = one(db, Exhibition, "club-weapon")
    for order, slug in enumerate(CLUB_WEAPON):
        link_work(db, ex, one(db, Artwork, slug), order)

    ex = one(db, Exhibition, "june-bell")
    for order, (title, materials) in enumerate(JUNE_BELL):
        aw = new_work(db, ex, list(ex.artists), title)
        set_materials(db, aw, materials)
        link_work(db, ex, aw, order)


def main(src: Path) -> None:
    with Session(engine) as db:
        one(db, Exhibition, "devan-ponce").listing_summary = "<p>A solo show by Devan Ponce</p>"
        load_works(db)
        load_photos(db, src)
        db.commit()
    print("COMMIT_OK")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
