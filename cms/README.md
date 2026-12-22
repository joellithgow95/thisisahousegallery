# This is a House Gallery — FastAPI Headless CMS

A self-hosted, headless content platform for
[thisisahousegallery.com](https://thisisahousegallery.com). It serves multiple
artist frontends from one content API. See the design spec at
[`../../docs/headless-cms-design.md`](../../docs/headless-cms-design.md) in the
repo root.

This is the headless CMS implementing the design spec — content models with
the multi-tenant seam and the public read-only `/v1` API.

## Getting started

### 1. Install dependencies

```bash
uv sync
```

### 2. Apply migrations

```bash
uv run alembic upgrade head
```

### 3. Run the dev server

```bash
uv run uvicorn app.main:app --reload
```

- Interactive API docs (Swagger) at http://localhost:8000/docs
- SQLAdmin admin at http://localhost:8000/admin
- Health check at http://localhost:8000/healthz

## API

Public read-only v1 routes (also visible in `/docs` Swagger):

```
GET /v1/site-settings          Site title, tagline, nav, contact, socials
GET /v1/exhibitions            List of exhibitions
GET /v1/exhibitions/{slug}     Exhibition detail (artists/artworks/photos)
GET /v1/artists                List of artists
GET /v1/artists/{slug}         Artist detail (+ artworks)
GET /v1/artworks               List (optional ?artist=&tag=&exhibition= filters)
GET /v1/artworks/{slug}        Artwork detail (artists/images/tags)
GET /v1/images/{image_id}      Image detail (+ rendition URLs)
GET /v1/tags                   List of tags
```

Use `env -u PYTHONPATH uv run ...` (or the project `.venv/Scripts/python.exe`)
if your shell's `PYTHONPATH` points at another venv.

## Environment

Copy `.env.example` to `.env` and adjust as needed.

## Database and backups

The database is a single SQLite file. Its home is the `housegallery-cms` S3
bucket, under `litestream/` ([Litestream](https://litestream.io)); a machine
only holds a working copy while the CMS runs. To make changes:

```bash
cp .env.example .env     # then fill in the AWS key (from the password manager)
docker compose up --build
# admin: http://localhost:8000/admin   API: http://localhost:8000/v1
docker compose down      # final sync to S3
```

On start, `docker-entrypoint.sh` restores the latest copy from S3 into
`./data/cms.db` and runs the migrations; while running, every change streams
back to S3. Rules:

- **One copy at a time.** Two machines running the CMS at once would each
  overwrite the other's changes.
- **S3 wins.** A `./data/cms.db` left from an earlier run is set aside as
  `cms.db.prev-<time>` and replaced, since someone may have edited elsewhere.
  Delete old `.prev` files when you like.
- **Always `docker compose down`**, not just closing the terminal, so the last
  changes reach S3.

Scripts run inside the running container, so their writes are replicated too.
Put photos in `./photos` (or set `PHOTOS_DIR`):

```bash
docker compose exec cms python -m scripts.ingest_images ingest --src /photos --credit "This is a House Gallery"
docker compose exec cms python -m scripts.ingest_images link-artwork <artwork-slug> --image-ids <id>
```

Then rebuild the site against it: `PUBLIC_CMS_API_URL=http://localhost:8000/v1 npm run build` in `www/`.

To pull a copy without running the CMS (for an archive, or to inspect):
`docker compose run --rm --entrypoint litestream cms restore -o /data/snapshot.db /data/cms.db`.

### Moving data off the old Postgres

One-off, run on the machine that holds the Postgres container:

```bash
uv sync --extra migrate
uv run alembic upgrade head            # creates an empty cms.db
uv run python -m scripts.copy_postgres_to_sqlite \
    postgresql+psycopg://cms:cms@localhost:5432/cms sqlite:///./cms.db
```

It refuses a non-empty target and compares row counts at the end.

Then seed the bucket from it: `mkdir -p data && mv cms.db data/` and
`docker compose up --build`. With no replica in S3 yet, the first start
uploads the local file. After that, stop editing the old Postgres.
