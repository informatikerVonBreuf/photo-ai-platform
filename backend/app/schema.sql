CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE IF NOT EXISTS libraries (
    id TEXT PRIMARY KEY DEFAULT gen_random_uuid()::text,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'READY',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS libraries_created_idx
    ON libraries (created_at DESC);

CREATE TABLE IF NOT EXISTS shootings (
    id TEXT PRIMARY KEY DEFAULT gen_random_uuid()::text,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    library_id TEXT,
    status TEXT NOT NULL DEFAULT 'READY',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS shootings_library_idx
    ON shootings (library_id, created_at DESC);

CREATE TABLE IF NOT EXISTS photos (
    id TEXT PRIMARY KEY DEFAULT gen_random_uuid()::text,
    shooting_id TEXT REFERENCES shootings(id) ON DELETE SET NULL,
    library_id TEXT,
    original_filename TEXT NOT NULL,
    storage_key TEXT NOT NULL,
    url TEXT NOT NULL,
    content_type TEXT NOT NULL,
    byte_size BIGINT NOT NULL CHECK (byte_size >= 0),
    sha256 CHAR(64) NOT NULL UNIQUE,
    width INTEGER CHECK (width IS NULL OR width > 0),
    height INTEGER CHECK (height IS NULL OR height > 0),
    caption TEXT NOT NULL DEFAULT '',
    tags TEXT[] NOT NULL DEFAULT '{}',
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    status TEXT NOT NULL DEFAULT 'STORED',
    embedding_model TEXT,
    embedding_revision TEXT,
    search_document TSVECTOR NOT NULL DEFAULT ''::tsvector,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Machine-generated description, kept apart from the user's caption/tags so
-- that an enrichment run never overwrites manual edits.
ALTER TABLE photos ADD COLUMN IF NOT EXISTS ai_caption TEXT NOT NULL DEFAULT '';
ALTER TABLE photos ADD COLUMN IF NOT EXISTS ai_tags TEXT[] NOT NULL DEFAULT '{}';
ALTER TABLE photos ADD COLUMN IF NOT EXISTS enrichment JSONB NOT NULL DEFAULT '{}'::jsonb;

-- Capture metadata read from EXIF at ingest (local wall-clock time, GPS) and
-- the offline place hierarchy of the GPS fix (backend/app/geo.py). Queries
-- such as "Noël 2023 à Lyon" filter on these columns (ADR 0004).
ALTER TABLE photos ADD COLUMN IF NOT EXISTS taken_at TIMESTAMP;
ALTER TABLE photos ADD COLUMN IF NOT EXISTS utc_offset_minutes INTEGER;
ALTER TABLE photos ADD COLUMN IF NOT EXISTS latitude DOUBLE PRECISION;
ALTER TABLE photos ADD COLUMN IF NOT EXISTS longitude DOUBLE PRECISION;
ALTER TABLE photos ADD COLUMN IF NOT EXISTS camera TEXT NOT NULL DEFAULT '';
ALTER TABLE photos ADD COLUMN IF NOT EXISTS country_code TEXT;
ALTER TABLE photos ADD COLUMN IF NOT EXISTS place_label TEXT NOT NULL DEFAULT '';
ALTER TABLE photos ADD COLUMN IF NOT EXISTS place_keys TEXT[] NOT NULL DEFAULT '{}';
ALTER TABLE photos ADD COLUMN IF NOT EXISTS nearby_place_keys TEXT[] NOT NULL DEFAULT '{}';
ALTER TABLE photos ADD COLUMN IF NOT EXISTS metadata_indexed_at TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS photos_taken_at_idx ON photos (taken_at);
CREATE INDEX IF NOT EXISTS photos_place_keys_idx ON photos USING GIN (place_keys);

-- Names of the places present in the library (all languages GeoNames and
-- CLDR know), used to recognise "Nankin" or "Chine" in a query.
CREATE TABLE IF NOT EXISTS places (
    key TEXT PRIMARY KEY,
    level TEXT NOT NULL,
    name TEXT NOT NULL,
    aliases TEXT[] NOT NULL DEFAULT '{}',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE OR REPLACE FUNCTION update_photo_search_document()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    NEW.search_document := to_tsvector(
        'simple',
        coalesce(NEW.original_filename, '') || ' ' ||
        coalesce(NEW.caption, '') || ' ' ||
        coalesce(array_to_string(NEW.tags, ' '), '') || ' ' ||
        coalesce(NEW.ai_caption, '') || ' ' ||
        coalesce(array_to_string(NEW.ai_tags, ' '), '')
    );
    NEW.updated_at := now();
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS photos_search_document_trigger ON photos;
CREATE TRIGGER photos_search_document_trigger
BEFORE INSERT OR UPDATE OF original_filename, caption, tags, ai_caption, ai_tags
ON photos
FOR EACH ROW
EXECUTE FUNCTION update_photo_search_document();

CREATE INDEX IF NOT EXISTS photos_search_document_idx
    ON photos USING GIN (search_document);
CREATE INDEX IF NOT EXISTS photos_filename_trgm_idx
    ON photos USING GIN (original_filename gin_trgm_ops);
CREATE INDEX IF NOT EXISTS photos_scope_idx
    ON photos (library_id, shooting_id, created_at DESC);
CREATE INDEX IF NOT EXISTS photos_status_idx
    ON photos (status, created_at);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY DEFAULT gen_random_uuid()::text,
    job_type TEXT NOT NULL,
    dedupe_key TEXT,
    status TEXT NOT NULL DEFAULT 'PENDING',
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    progress DOUBLE PRECISION NOT NULL DEFAULT 0
        CHECK (progress >= 0 AND progress <= 1),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    message TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS jobs_active_dedupe_idx
    ON jobs (job_type, dedupe_key)
    WHERE dedupe_key IS NOT NULL AND status IN ('PENDING', 'RUNNING');
CREATE INDEX IF NOT EXISTS jobs_pending_idx
    ON jobs (status, created_at);

CREATE TABLE IF NOT EXISTS clusters (
    id TEXT PRIMARY KEY DEFAULT gen_random_uuid()::text,
    shooting_id TEXT REFERENCES shootings(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS cluster_photos (
    cluster_id TEXT NOT NULL REFERENCES clusters(id) ON DELETE CASCADE,
    photo_id TEXT NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
    confidence DOUBLE PRECISION,
    assignment_source TEXT NOT NULL DEFAULT 'algorithm',
    PRIMARY KEY (cluster_id, photo_id)
);

CREATE TABLE IF NOT EXISTS feedback (
    id TEXT PRIMARY KEY DEFAULT gen_random_uuid()::text,
    feature TEXT NOT NULL,
    rating INTEGER NOT NULL CHECK (rating BETWEEN 0 AND 5),
    comment TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS feedback_created_idx ON feedback (created_at DESC);
