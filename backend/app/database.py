from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from .query_concepts import LEXICAL_STOP_WORDS, expanded_lexical_query


class Database:
    def __init__(
        self,
        dsn: str,
        schema_path: Path | None = None,
        min_size: int = 1,
        max_size: int = 10,
    ) -> None:
        self.schema_path = schema_path or Path(__file__).with_name("schema.sql")
        self.pool = ConnectionPool(
            conninfo=dsn,
            min_size=min_size,
            max_size=max_size,
            open=False,
            kwargs={"row_factory": dict_row},
        )

    def open(self) -> None:
        self.pool.open(wait=True, timeout=15)
        schema = self.schema_path.read_text(encoding="utf-8")
        with self.pool.connection() as connection:
            connection.execute(schema)

    def close(self) -> None:
        self.pool.close()

    def ping(self) -> bool:
        with self.pool.connection() as connection:
            return connection.execute("SELECT 1 AS ok").fetchone()["ok"] == 1

    def upsert_photo(
        self,
        *,
        shooting_id: str | None,
        library_id: str | None,
        original_filename: str,
        storage_key: str,
        url: str,
        content_type: str,
        byte_size: int,
        sha256: str,
        width: int,
        height: int,
    ) -> dict[str, Any]:
        query = """
            INSERT INTO photos (
                shooting_id, library_id, original_filename, storage_key, url,
                content_type, byte_size, sha256, width, height
            )
            VALUES (
                %(shooting_id)s, %(library_id)s, %(original_filename)s,
                %(storage_key)s, %(url)s, %(content_type)s, %(byte_size)s,
                %(sha256)s, %(width)s, %(height)s
            )
            ON CONFLICT (sha256) DO UPDATE SET
                shooting_id = coalesce(EXCLUDED.shooting_id, photos.shooting_id),
                library_id = coalesce(EXCLUDED.library_id, photos.library_id),
                original_filename = EXCLUDED.original_filename,
                storage_key = EXCLUDED.storage_key,
                url = EXCLUDED.url,
                content_type = EXCLUDED.content_type,
                byte_size = EXCLUDED.byte_size,
                width = EXCLUDED.width,
                height = EXCLUDED.height,
                status = CASE
                    WHEN coalesce(EXCLUDED.shooting_id, photos.shooting_id)
                             IS DISTINCT FROM photos.shooting_id
                      OR coalesce(EXCLUDED.library_id, photos.library_id)
                             IS DISTINCT FROM photos.library_id
                    THEN 'STORED'
                    ELSE photos.status
                END,
                embedding_model = CASE
                    WHEN coalesce(EXCLUDED.shooting_id, photos.shooting_id)
                             IS DISTINCT FROM photos.shooting_id
                      OR coalesce(EXCLUDED.library_id, photos.library_id)
                             IS DISTINCT FROM photos.library_id
                    THEN NULL
                    ELSE photos.embedding_model
                END,
                embedding_revision = CASE
                    WHEN coalesce(EXCLUDED.shooting_id, photos.shooting_id)
                             IS DISTINCT FROM photos.shooting_id
                      OR coalesce(EXCLUDED.library_id, photos.library_id)
                             IS DISTINCT FROM photos.library_id
                    THEN NULL
                    ELSE photos.embedding_revision
                END,
                updated_at = now()
            RETURNING *
        """
        values = {
            "shooting_id": shooting_id,
            "library_id": library_id,
            "original_filename": original_filename,
            "storage_key": storage_key,
            "url": url,
            "content_type": content_type,
            "byte_size": byte_size,
            "sha256": sha256,
            "width": width,
            "height": height,
        }
        with self.pool.connection() as connection:
            return dict(connection.execute(query, values).fetchone())

    def create_ingest_job(self, photo: dict[str, Any]) -> dict[str, Any]:
        query = """
            INSERT INTO jobs (job_type, dedupe_key, payload)
            VALUES ('INGEST_PHOTO', %(dedupe_key)s, %(payload)s)
            ON CONFLICT (job_type, dedupe_key)
                WHERE dedupe_key IS NOT NULL
                  AND status IN ('PENDING', 'RUNNING')
            DO UPDATE SET updated_at = jobs.updated_at
            RETURNING *
        """
        payload = {
            "photo_id": photo["id"],
            "storage_key": photo["storage_key"],
            "content_type": photo["content_type"],
        }
        with self.pool.connection() as connection:
            row = connection.execute(
                query,
                {
                    "dedupe_key": photo["id"],
                    "payload": Jsonb(payload),
                },
            ).fetchone()
            return dict(row)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.pool.connection() as connection:
            row = connection.execute(
                "SELECT * FROM jobs WHERE id = %s",
                (job_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_photo(self, photo_id: str) -> dict[str, Any] | None:
        with self.pool.connection() as connection:
            row = connection.execute(
                "SELECT * FROM photos WHERE id = %s",
                (photo_id,),
            ).fetchone()
            return dict(row) if row else None

    @staticmethod
    def _mark_photo_for_job(
        connection: Any,
        job: dict[str, Any] | None,
        status: str,
    ) -> None:
        if not job or job.get("job_type") != "INGEST_PHOTO":
            return
        photo_id = job.get("payload", {}).get("photo_id")
        if photo_id:
            connection.execute(
                "UPDATE photos SET status = %s, updated_at = now() WHERE id = %s",
                (status, str(photo_id)),
            )

    def claim_job(
        self,
        job_id: str,
        job_types: list[str] | None = None,
    ) -> dict[str, Any] | None:
        query = """
            UPDATE jobs
            SET status = 'RUNNING',
                attempts = attempts + 1,
                started_at = coalesce(started_at, now()),
                updated_at = now(),
                message = 'Traitement en cours'
            WHERE id = %(job_id)s
              AND status = 'PENDING'
              AND (
                    CAST(%(job_types)s AS TEXT[]) IS NULL
                    OR job_type = ANY(%(job_types)s)
                  )
            RETURNING *
        """
        with self.pool.connection() as connection:
            with connection.transaction():
                row = connection.execute(
                    query,
                    {"job_id": job_id, "job_types": job_types},
                ).fetchone()
                job = dict(row) if row else None
                self._mark_photo_for_job(connection, job, "INDEXING")
                return job

    def claim_next_job(
        self,
        job_types: list[str] | None = None,
    ) -> dict[str, Any] | None:
        # Each worker only claims the job types it can run; otherwise the
        # offline embedding worker would fail cloud enrichment jobs.
        query = """
            WITH candidate AS (
                SELECT id
                FROM jobs
                WHERE status = 'PENDING'
                  AND (
                        CAST(%(job_types)s AS TEXT[]) IS NULL
                        OR job_type = ANY(%(job_types)s)
                      )
                ORDER BY created_at
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            UPDATE jobs
            SET status = 'RUNNING',
                attempts = attempts + 1,
                started_at = coalesce(started_at, now()),
                updated_at = now(),
                message = 'Traitement en cours'
            WHERE id = (SELECT id FROM candidate)
            RETURNING *
        """
        with self.pool.connection() as connection:
            with connection.transaction():
                row = connection.execute(
                    query,
                    {"job_types": job_types},
                ).fetchone()
                job = dict(row) if row else None
                self._mark_photo_for_job(connection, job, "INDEXING")
                return job

    def create_enrich_job(self, photo_id: str) -> dict[str, Any]:
        query = """
            INSERT INTO jobs (job_type, dedupe_key, payload)
            VALUES ('ENRICH_PHOTO', %(dedupe_key)s, %(payload)s)
            ON CONFLICT (job_type, dedupe_key)
                WHERE dedupe_key IS NOT NULL
                  AND status IN ('PENDING', 'RUNNING')
            DO UPDATE SET updated_at = jobs.updated_at
            RETURNING *
        """
        with self.pool.connection() as connection:
            row = connection.execute(
                query,
                {
                    "dedupe_key": str(photo_id),
                    "payload": Jsonb({"photo_id": str(photo_id)}),
                },
            ).fetchone()
            return dict(row)

    def create_photo_job(self, job_type: str, photo_id: str) -> dict[str, Any]:
        """Create (or reuse while pending) a per-photo job of any type."""
        query = """
            INSERT INTO jobs (job_type, dedupe_key, payload)
            VALUES (%(job_type)s, %(dedupe_key)s, %(payload)s)
            ON CONFLICT (job_type, dedupe_key)
                WHERE dedupe_key IS NOT NULL
                  AND status IN ('PENDING', 'RUNNING')
            DO UPDATE SET updated_at = jobs.updated_at
            RETURNING *
        """
        with self.pool.connection() as connection:
            row = connection.execute(
                query,
                {
                    "job_type": job_type,
                    "dedupe_key": str(photo_id),
                    "payload": Jsonb({"photo_id": str(photo_id)}),
                },
            ).fetchone()
            return dict(row)

    def complete_job(self, job_id: str, message: str) -> None:
        with self.pool.connection() as connection:
            connection.execute(
                """
                UPDATE jobs
                SET status = 'DONE',
                    progress = 1,
                    message = %s,
                    finished_at = now(),
                    updated_at = now()
                WHERE id = %s
                """,
                (message, job_id),
            )

    def photos_for_image_reindex(
        self, *, exclude_model: str | None, limit: int = 100_000
    ) -> list[dict[str, Any]]:
        """Photos whose image vector was not produced by ``exclude_model``."""
        with self.pool.connection() as connection:
            rows = connection.execute(
                """
                SELECT id, storage_key, content_type FROM photos
                WHERE %(model)s::text IS NULL
                   OR embedding_model IS DISTINCT FROM %(model)s::text
                ORDER BY created_at
                LIMIT %(limit)s
                """,
                {"model": exclude_model, "limit": limit},
            ).fetchall()
        return [{**dict(row), "id": str(row["id"])} for row in rows]

    def photo_ids_with_descriptions(
        self, *, limit: int = 1000, library_id: str | None = None
    ) -> list[str]:
        """Photos that have text worth indexing in the caption channel."""
        with self.pool.connection() as connection:
            rows = connection.execute(
                """
                SELECT id FROM photos
                WHERE (ai_caption <> '' OR caption <> ''
                       OR cardinality(ai_tags) > 0 OR cardinality(tags) > 0)
                  AND (%(library_id)s::text IS NULL OR library_id = %(library_id)s::text)
                ORDER BY created_at
                LIMIT %(limit)s
                """,
                {"library_id": library_id, "limit": limit},
            ).fetchall()
        return [str(row["id"]) for row in rows]

    def complete_enrich_job(
        self,
        job_id: str,
        photo_id: str,
        *,
        ai_caption: str,
        ai_tags: list[str],
        enrichment: dict[str, Any],
        message: str = "Photo enrichie",
    ) -> None:
        with self.pool.connection() as connection:
            with connection.transaction():
                connection.execute(
                    """
                    UPDATE photos
                    SET ai_caption = %s,
                        ai_tags = %s,
                        enrichment = %s,
                        updated_at = now()
                    WHERE id = %s
                    """,
                    (ai_caption, ai_tags, Jsonb(enrichment), photo_id),
                )
                connection.execute(
                    """
                    UPDATE jobs
                    SET status = 'DONE',
                        progress = 1,
                        message = %s,
                        finished_at = now(),
                        updated_at = now()
                    WHERE id = %s
                    """,
                    (message[:1000], job_id),
                )

    def photos_needing_enrichment(
        self,
        *,
        limit: int,
        library_id: str | None = None,
        force: bool = False,
    ) -> list[str]:
        with self.pool.connection() as connection:
            rows = connection.execute(
                """
                SELECT p.id
                FROM photos p
                WHERE (
                        %(force)s
                        OR coalesce(p.enrichment->>'status', '') <> 'done'
                      )
                  AND (
                        CAST(%(library_id)s AS TEXT) IS NULL
                        OR p.library_id = %(library_id)s
                      )
                  AND NOT EXISTS (
                        SELECT 1 FROM jobs j
                        WHERE j.job_type = 'ENRICH_PHOTO'
                          AND j.dedupe_key = p.id
                          AND j.status IN ('PENDING', 'RUNNING')
                      )
                ORDER BY p.created_at
                LIMIT %(limit)s
                """,
                {"force": force, "library_id": library_id, "limit": limit},
            ).fetchall()
            return [str(row["id"]) for row in rows]

    def enrichment_status(self) -> dict[str, Any]:
        with self.pool.connection() as connection:
            photos = connection.execute(
                """
                SELECT coalesce(enrichment->>'status', 'missing') AS status,
                       count(*)::integer AS count,
                       coalesce(sum((enrichment->'usage'->>'total_tokens')::bigint), 0)
                           AS total_tokens
                FROM photos
                GROUP BY 1
                """
            ).fetchall()
            jobs = connection.execute(
                """
                SELECT status, count(*)::integer AS count
                FROM jobs
                WHERE job_type = 'ENRICH_PHOTO'
                GROUP BY status
                """
            ).fetchall()
        return {
            "photos": {str(row["status"]): int(row["count"]) for row in photos},
            "total_tokens": sum(int(row["total_tokens"]) for row in photos),
            "jobs": {str(row["status"]): int(row["count"]) for row in jobs},
        }

    def complete_ingest_job(
        self,
        job_id: str,
        photo_id: str,
        *,
        embedding_model: str,
        embedding_revision: str | None,
    ) -> None:
        with self.pool.connection() as connection:
            with connection.transaction():
                connection.execute(
                    """
                    UPDATE photos
                    SET status = 'INDEXED',
                        embedding_model = %s,
                        embedding_revision = %s,
                        updated_at = now()
                    WHERE id = %s
                    """,
                    (embedding_model, embedding_revision, photo_id),
                )
                connection.execute(
                    """
                    UPDATE jobs
                    SET status = 'DONE',
                        progress = 1,
                        message = 'Photo indexee',
                        finished_at = now(),
                        updated_at = now()
                    WHERE id = %s
                    """,
                    (job_id,),
                )

    def retry_or_fail_job(
        self,
        job_id: str,
        message: str,
        *,
        max_attempts: int,
    ) -> str:
        with self.pool.connection() as connection:
            with connection.transaction():
                row = connection.execute(
                    """
                    UPDATE jobs
                    SET status = CASE
                        WHEN attempts < %(max_attempts)s
                            THEN 'PENDING'
                            ELSE 'FAILED'
                        END,
                        message = %(message)s,
                        finished_at = CASE
                            WHEN attempts < %(max_attempts)s
                            THEN NULL
                            ELSE now()
                        END,
                        updated_at = now()
                    WHERE id = %(job_id)s
                    RETURNING *
                    """,
                    {
                        "max_attempts": max_attempts,
                        "message": message[:1000],
                        "job_id": job_id,
                    },
                ).fetchone()
                job = dict(row) if row else None
                if job is None:
                    return "MISSING"
                photo_status = "STORED" if job["status"] == "PENDING" else "FAILED"
                self._mark_photo_for_job(connection, job, photo_status)
                return str(job["status"])

    def create_library(self, *, name: str, description: str) -> dict[str, Any]:
        with self.pool.connection() as connection:
            row = connection.execute(
                """
                INSERT INTO libraries (name, description)
                VALUES (%s, %s)
                RETURNING *
                """,
                (name, description),
            ).fetchone()
            return dict(row)

    def list_libraries(self) -> list[dict[str, Any]]:
        with self.pool.connection() as connection:
            rows = connection.execute(
                """
                SELECT
                    l.*,
                    count(DISTINCT p.id)::integer AS photo_count,
                    count(DISTINCT s.id)::integer AS shooting_count
                FROM libraries l
                LEFT JOIN photos p ON p.library_id = l.id
                LEFT JOIN shootings s ON s.library_id = l.id
                GROUP BY l.id
                ORDER BY l.created_at DESC
                """
            ).fetchall()
            return [dict(row) for row in rows]

    def library_exists(self, library_id: str) -> bool:
        with self.pool.connection() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM libraries WHERE id = %s",
                    (library_id,),
                ).fetchone()
                is not None
            )

    def delete_library(self, library_id: str) -> bool:
        with self.pool.connection() as connection:
            with connection.transaction():
                connection.execute(
                    "UPDATE photos SET library_id = NULL WHERE library_id = %s",
                    (library_id,),
                )
                connection.execute(
                    "UPDATE shootings SET library_id = NULL WHERE library_id = %s",
                    (library_id,),
                )
                result = connection.execute(
                    "DELETE FROM libraries WHERE id = %s",
                    (library_id,),
                )
                return result.rowcount > 0

    def list_photos(
        self,
        *,
        library_id: str | None = None,
        shooting_id: str | None = None,
        status: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        with self.pool.connection() as connection:
            rows = connection.execute(
                """
                SELECT
                    p.id,
                    p.url,
                    p.original_filename,
                    p.content_type,
                    p.byte_size,
                    p.width,
                    p.height,
                    p.caption,
                    p.tags,
                    p.ai_caption,
                    p.ai_tags,
                    p.enrichment->>'status' AS enrichment_status,
                    p.metadata,
                    p.status,
                    p.embedding_model,
                    p.embedding_revision,
                    p.library_id,
                    p.shooting_id,
                    p.created_at,
                    p.updated_at,
                    l.name AS library_name,
                    s.name AS shooting_name,
                    latest_job.id AS job_id,
                    latest_job.status AS job_status,
                    latest_job.progress AS job_progress,
                    latest_job.message AS job_message
                FROM photos p
                LEFT JOIN libraries l ON l.id = p.library_id
                LEFT JOIN shootings s ON s.id = p.shooting_id
                LEFT JOIN LATERAL (
                    SELECT j.id, j.status, j.progress, j.message
                    FROM jobs j
                    WHERE j.job_type = 'INGEST_PHOTO'
                      AND j.payload ->> 'photo_id' = p.id
                    ORDER BY j.created_at DESC
                    LIMIT 1
                ) latest_job ON true
                WHERE (
                        CAST(%(library_id)s AS TEXT) IS NULL
                        OR p.library_id = %(library_id)s
                      )
                  AND (
                        CAST(%(shooting_id)s AS TEXT) IS NULL
                        OR p.shooting_id = %(shooting_id)s
                      )
                  AND (
                        CAST(%(status)s AS TEXT) IS NULL
                        OR p.status = %(status)s
                      )
                ORDER BY p.created_at DESC
                LIMIT %(limit)s
                OFFSET %(offset)s
                """,
                {
                    "library_id": library_id,
                    "shooting_id": shooting_id,
                    "status": status,
                    "limit": limit,
                    "offset": offset,
                },
            ).fetchall()
            return [dict(row) for row in rows]

    def filter_photos(
        self,
        *,
        library_id: str,
        shooting_ids: list[str],
        tags: list[str],
        created_from: Any | None,
        created_to: Any | None,
        orientation: str,
        max_width: int | None,
        max_height: int | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Return catalog photos matching explicit metadata filters."""
        with self.pool.connection() as connection:
            rows = connection.execute(
                """
                SELECT
                    p.id, p.url, p.original_filename, p.content_type,
                    p.byte_size, p.width, p.height, p.caption, p.tags,
                    p.metadata, p.status, p.library_id, p.shooting_id,
                    p.created_at, p.updated_at,
                    l.name AS library_name,
                    s.name AS shooting_name
                FROM photos p
                LEFT JOIN libraries l ON l.id = p.library_id
                LEFT JOIN shootings s ON s.id = p.shooting_id
                WHERE p.library_id = %(library_id)s
                  AND (
                        cardinality(CAST(%(shooting_ids)s AS TEXT[])) = 0
                        OR p.shooting_id = ANY(%(shooting_ids)s)
                      )
                  AND (
                        cardinality(CAST(%(tags)s AS TEXT[])) = 0
                        OR p.tags @> %(tags)s
                      )
                  AND (
                        CAST(%(created_from)s AS TIMESTAMPTZ) IS NULL
                        OR p.created_at >= %(created_from)s
                      )
                  AND (
                        CAST(%(created_to)s AS TIMESTAMPTZ) IS NULL
                        OR p.created_at <= %(created_to)s
                      )
                  AND (
                        %(orientation)s = 'any'
                        OR (%(orientation)s = 'portrait' AND p.height > p.width)
                        OR (%(orientation)s = 'landscape' AND p.width > p.height)
                        OR (%(orientation)s = 'square' AND p.width = p.height)
                      )
                  AND (
                        CAST(%(max_width)s AS INTEGER) IS NULL
                        OR p.width <= %(max_width)s
                      )
                  AND (
                        CAST(%(max_height)s AS INTEGER) IS NULL
                        OR p.height <= %(max_height)s
                      )
                ORDER BY p.created_at DESC
                LIMIT %(limit)s
                """,
                {
                    "library_id": library_id,
                    "shooting_ids": shooting_ids,
                    "tags": tags,
                    "created_from": created_from,
                    "created_to": created_to,
                    "orientation": orientation,
                    "max_width": max_width,
                    "max_height": max_height,
                    "limit": limit,
                },
            ).fetchall()
            return [dict(row) for row in rows]

    def update_photo_metadata(
        self,
        photo_id: str,
        *,
        caption: str | None,
        tags: list[str] | None,
    ) -> dict[str, Any] | None:
        with self.pool.connection() as connection:
            row = connection.execute(
                """
                UPDATE photos
                SET caption = coalesce(%(caption)s, caption),
                    tags = coalesce(%(tags)s, tags),
                    updated_at = now()
                WHERE id = %(photo_id)s
                RETURNING id, url, original_filename, caption, tags,
                          library_id, shooting_id, status, updated_at
                """,
                {
                    "photo_id": photo_id,
                    "caption": caption,
                    "tags": tags,
                },
            ).fetchone()
            return dict(row) if row else None

    def assign_photos_to_library(
        self,
        photo_ids: list[str],
        *,
        library_id: str | None,
    ) -> list[dict[str, Any]]:
        if not photo_ids:
            return []

        with self.pool.connection() as connection:
            rows = connection.execute(
                """
                UPDATE photos
                SET library_id = %(library_id)s,
                    status = CASE
                        WHEN library_id IS DISTINCT FROM %(library_id)s
                        THEN 'STORED'
                        ELSE status
                    END,
                    embedding_model = CASE
                        WHEN library_id IS DISTINCT FROM %(library_id)s
                        THEN NULL
                        ELSE embedding_model
                    END,
                    embedding_revision = CASE
                        WHEN library_id IS DISTINCT FROM %(library_id)s
                        THEN NULL
                        ELSE embedding_revision
                    END,
                    updated_at = now()
                WHERE id = ANY(%(photo_ids)s)
                RETURNING *
                """,
                {
                    "photo_ids": photo_ids,
                    "library_id": library_id,
                },
            ).fetchall()
            return [dict(row) for row in rows]

    def assign_photos_to_shooting(
        self,
        photo_ids: list[str],
        *,
        shooting_id: str,
    ) -> list[dict[str, Any]]:
        """Assign photos to a shooting and refresh vector payloads through ingestion."""
        with self.pool.connection() as connection:
            rows = connection.execute(
                """
                UPDATE photos p
                SET shooting_id = %(shooting_id)s,
                    library_id = COALESCE(s.library_id, p.library_id),
                    status = 'STORED',
                    embedding_model = NULL,
                    embedding_revision = NULL,
                    updated_at = now()
                FROM shootings s
                WHERE s.id = %(shooting_id)s
                  AND p.id = ANY(%(photo_ids)s)
                RETURNING p.*
                """,
                {"shooting_id": shooting_id, "photo_ids": photo_ids},
            ).fetchall()
            return [dict(row) for row in rows]

    def list_library_photo_files(self, library_id: str) -> list[dict[str, Any]]:
        with self.pool.connection() as connection:
            rows = connection.execute(
                """
                SELECT id, storage_key
                FROM photos
                WHERE library_id = %s
                """,
                (library_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def list_unassigned_photo_files(self) -> list[dict[str, Any]]:
        with self.pool.connection() as connection:
            rows = connection.execute(
                """
                SELECT id, storage_key
                FROM photos
                WHERE library_id IS NULL
                """
            ).fetchall()
            return [dict(row) for row in rows]

    def delete_photos(self, photo_ids: list[str]) -> list[dict[str, Any]]:
        if not photo_ids:
            return []

        with self.pool.connection() as connection:
            with connection.transaction():
                connection.execute(
                    """
                    DELETE FROM jobs
                    WHERE job_type = 'INGEST_PHOTO'
                      AND payload ->> 'photo_id' = ANY(%s)
                    """,
                    (photo_ids,),
                )
                rows = connection.execute(
                    """
                    DELETE FROM photos
                    WHERE id = ANY(%s)
                    RETURNING id, storage_key
                    """,
                    (photo_ids,),
                ).fetchall()
                return [dict(row) for row in rows]

    def index_status(self) -> dict[str, int]:
        with self.pool.connection() as connection:
            rows = connection.execute(
                """
                SELECT status, count(*)::integer AS count
                FROM photos
                GROUP BY status
                """
            ).fetchall()
            counts = {str(row["status"]): int(row["count"]) for row in rows}
            counts["TOTAL"] = sum(counts.values())
            return counts

    def create_feedback(self, *, feature: str, rating: int, comment: str) -> dict[str, Any]:
        with self.pool.connection() as connection:
            row = connection.execute(
                """
                INSERT INTO feedback (feature, rating, comment)
                VALUES (%s, %s, %s)
                RETURNING id, feature, rating, comment, created_at
                """,
                (feature, rating, comment),
            ).fetchone()
            return dict(row)

    def create_shooting(
        self,
        *,
        name: str,
        description: str,
        library_id: str | None,
    ) -> dict[str, Any]:
        with self.pool.connection() as connection:
            row = connection.execute(
                """
                INSERT INTO shootings (name, description, library_id)
                VALUES (%s, %s, %s)
                RETURNING *
                """,
                (name, description, library_id),
            ).fetchone()
            return dict(row)

    def list_shootings(self) -> list[dict[str, Any]]:
        with self.pool.connection() as connection:
            rows = connection.execute(
                """
                SELECT s.*, count(p.id)::integer AS photo_count
                FROM shootings s
                LEFT JOIN photos p ON p.shooting_id = s.id
                GROUP BY s.id
                ORDER BY s.created_at DESC
                """
            ).fetchall()
            return [dict(row) for row in rows]

    def delete_shooting(self, shooting_id: str) -> list[dict[str, Any]] | None:
        with self.pool.connection() as connection:
            with connection.transaction():
                exists = connection.execute(
                    "SELECT 1 FROM shootings WHERE id = %s",
                    (shooting_id,),
                ).fetchone()
                if exists is None:
                    return None
                photos = connection.execute(
                    """
                    UPDATE photos
                    SET shooting_id = NULL, status = 'STORED',
                        embedding_model = NULL, embedding_revision = NULL,
                        updated_at = now()
                    WHERE shooting_id = %s
                    RETURNING *
                    """,
                    (shooting_id,),
                ).fetchall()
                connection.execute("DELETE FROM shootings WHERE id = %s", (shooting_id,))
                return [dict(row) for row in photos]

    def shooting_exists(self, shooting_id: str) -> bool:
        with self.pool.connection() as connection:
            return connection.execute(
                "SELECT 1 FROM shootings WHERE id = %s",
                (shooting_id,),
            ).fetchone() is not None

    def list_cluster_candidates(
        self,
        shooting_id: str,
        *,
        limit: int = 2000,
    ) -> list[dict[str, Any]]:
        """Return indexed photos eligible for clustering in one shooting."""
        with self.pool.connection() as connection:
            rows = connection.execute(
                """
                SELECT id, url, original_filename, content_type, width, height,
                       caption, tags, metadata, library_id, shooting_id
                FROM photos
                WHERE shooting_id = %s AND status = 'INDEXED'
                ORDER BY created_at, id
                LIMIT %s
                """,
                (shooting_id, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def replace_clusters(
        self,
        shooting_id: str,
        clusters: list[dict[str, Any]],
    ) -> None:
        """Atomically replace the computed clustering for a shooting."""
        with self.pool.connection() as connection:
            with connection.transaction():
                connection.execute("DELETE FROM clusters WHERE shooting_id = %s", (shooting_id,))
                for cluster in clusters:
                    row = connection.execute(
                        """
                        INSERT INTO clusters (shooting_id, label, description, metadata)
                        VALUES (%s, %s, %s, %s)
                        RETURNING id
                        """,
                        (
                            shooting_id,
                            cluster["label"],
                            cluster.get("description", ""),
                            Jsonb({
                                "algorithm": "category_mutual_knn",
                                "confidence": cluster.get("confidence"),
                            }),
                        ),
                    ).fetchone()
                    cluster_id = str(row["id"])
                    for photo in cluster["photos"]:
                        connection.execute(
                            """
                            INSERT INTO cluster_photos
                                (cluster_id, photo_id, confidence, assignment_source)
                            VALUES (%s, %s, %s, 'algorithm')
                            """,
                            (cluster_id, str(photo["id"]), cluster.get("confidence")),
                        )

    def get_cluster_result(self, shooting_id: str) -> list[dict[str, Any]]:
        with self.pool.connection() as connection:
            rows = connection.execute(
                """
                SELECT c.id AS cluster_id, c.label, c.description, c.metadata,
                       p.id, p.url, p.original_filename, p.content_type,
                       p.width, p.height, p.caption, p.tags, p.library_id,
                       p.shooting_id, cp.confidence
                FROM clusters c
                LEFT JOIN cluster_photos cp ON cp.cluster_id = c.id
                LEFT JOIN photos p ON p.id = cp.photo_id
                WHERE c.shooting_id = %s
                ORDER BY c.created_at, c.id, p.created_at, p.id
                """,
                (shooting_id,),
            ).fetchall()
        grouped: dict[str, dict[str, Any]] = {}
        for row in rows:
            cluster_id = str(row["cluster_id"])
            cluster = grouped.setdefault(cluster_id, {
                "id": cluster_id,
                "theme": row["label"],
                "label": row["label"],
                "description": row["description"],
                "confidence": (row["metadata"] or {}).get("confidence"),
                "photos": [],
            })
            if row["id"] is not None:
                photo = dict(row)
                for key in ("cluster_id", "label", "description"):
                    photo.pop(key, None)
                photo.pop("metadata", None)
                cluster["photos"].append(photo)
        for cluster in grouped.values():
            cluster["count"] = len(cluster["photos"])
        return list(grouped.values())

    def update_cluster(
        self,
        shooting_id: str,
        cluster_id: str,
        *,
        label: str | None,
        description: str | None,
    ) -> dict[str, Any] | None:
        with self.pool.connection() as connection:
            row = connection.execute(
                """
                UPDATE clusters
                SET label = COALESCE(%s, label),
                    description = COALESCE(%s, description),
                    updated_at = now()
                WHERE id = %s AND shooting_id = %s
                RETURNING id, shooting_id, label, description, metadata
                """,
                (label, description, cluster_id, shooting_id),
            ).fetchone()
            return dict(row) if row else None

    def lexical_search(
        self,
        query: str,
        *,
        limit: int,
        library_id: str | None = None,
        shooting_id: str | None = None,
    ) -> list[dict[str, Any]]:
        expanded_query = expanded_lexical_query(query)
        sql = """
            WITH terms AS (
                SELECT DISTINCT term
                FROM unnest(
                    tsvector_to_array(to_tsvector('simple', %(query)s))
                ) AS query_terms(term)
                WHERE length(term) >= 2
                  AND term <> ALL(CAST(%(stopwords)s AS TEXT[]))
            ),
            search_query AS (
                SELECT CASE
                    WHEN count(*) = 0 THEN NULL
                    ELSE to_tsquery(
                        'simple',
                        string_agg(quote_literal(term), ' | ')
                    )
                END AS value
                FROM terms
            )
            SELECT
                p.id,
                p.url,
                p.original_filename,
                p.caption,
                p.tags,
                p.ai_caption,
                p.ai_tags,
                p.library_id,
                p.shooting_id,
                ts_rank_cd(p.search_document, sq.value) AS raw_score,
                (
                    SELECT count(*)
                    FROM terms
                    WHERE term = ANY(tsvector_to_array(p.search_document))
                ) AS matched_term_count,
                (SELECT count(*) FROM terms) AS query_term_count
            FROM photos p
            CROSS JOIN search_query sq
            WHERE sq.value IS NOT NULL
              AND p.search_document @@ sq.value
              AND p.status = 'INDEXED'
              AND (
                    CAST(%(library_id)s AS TEXT) IS NULL
                    OR p.library_id = %(library_id)s
                  )
              AND (
                    CAST(%(shooting_id)s AS TEXT) IS NULL
                    OR p.shooting_id = %(shooting_id)s
                  )
            ORDER BY raw_score DESC, p.created_at DESC
            LIMIT %(limit)s
        """
        with self.pool.connection() as connection:
            rows = connection.execute(
                sql,
                {
                    "query": expanded_query,
                    "stopwords": list(LEXICAL_STOP_WORDS),
                    "library_id": library_id,
                    "shooting_id": shooting_id,
                    "limit": limit,
                },
            ).fetchall()
            return [dict(row) for row in rows]

    def get_photos(self, photo_ids: list[str]) -> dict[str, dict[str, Any]]:
        if not photo_ids:
            return {}
        with self.pool.connection() as connection:
            rows = connection.execute(
                """
                SELECT id, url, storage_key, content_type, original_filename,
                       caption, tags, ai_caption, ai_tags, library_id,
                       shooting_id, taken_at, place_label
                FROM photos
                WHERE id = ANY(%s)
                """,
                (photo_ids,),
            ).fetchall()
            return {str(row["id"]): dict(row) for row in rows}

    # ------------------------------------------------------ capture metadata

    def update_photo_capture(
        self,
        photo_id: str,
        *,
        capture: dict[str, Any],
        location: dict[str, Any] | None,
        place_keys: list[str],
        nearby_place_keys: list[str],
        place_label: str,
    ) -> None:
        camera = " ".join(
            part for part in (capture.get("camera_make"), capture.get("camera_model")) if part
        )
        taken_at = capture.get("taken_at")
        if isinstance(taken_at, str):
            taken_at = datetime.fromisoformat(taken_at)
        with self.pool.connection() as connection:
            connection.execute(
                """
                UPDATE photos
                SET taken_at = %(taken_at)s,
                    utc_offset_minutes = %(offset)s,
                    latitude = %(latitude)s,
                    longitude = %(longitude)s,
                    camera = %(camera)s,
                    country_code = %(country)s,
                    place_label = %(label)s,
                    place_keys = %(keys)s,
                    nearby_place_keys = %(nearby)s,
                    metadata = metadata || %(extra)s,
                    metadata_indexed_at = now()
                WHERE id = %(id)s
                """,
                {
                    "id": photo_id,
                    "taken_at": taken_at,
                    "offset": capture.get("utc_offset_minutes"),
                    "latitude": capture.get("latitude"),
                    "longitude": capture.get("longitude"),
                    "camera": camera,
                    "country": (location or {}).get("country_code"),
                    "label": place_label,
                    "keys": place_keys,
                    "nearby": nearby_place_keys,
                    "extra": Jsonb({"capture": capture, "location": location}),
                },
            )

    def missing_place_keys(self, keys: list[str]) -> list[str]:
        if not keys:
            return []
        with self.pool.connection() as connection:
            rows = connection.execute(
                "SELECT key FROM places WHERE key = ANY(%s)", (keys,)
            ).fetchall()
        known = {row["key"] for row in rows}
        return [key for key in dict.fromkeys(keys) if key not in known]

    def upsert_places(self, places: list[dict[str, Any]]) -> None:
        if not places:
            return
        with self.pool.connection() as connection:
            for place in places:
                connection.execute(
                    """
                    INSERT INTO places (key, level, name, aliases)
                    VALUES (%(key)s, %(level)s, %(name)s, %(aliases)s)
                    ON CONFLICT (key) DO UPDATE
                    SET level = EXCLUDED.level, name = EXCLUDED.name,
                        aliases = EXCLUDED.aliases, updated_at = now()
                    """,
                    place,
                )

    def place_rows(self) -> list[dict[str, Any]]:
        with self.pool.connection() as connection:
            rows = connection.execute(
                "SELECT key, level, name, aliases FROM places"
            ).fetchall()
        return [dict(row) for row in rows]

    def places_version(self) -> tuple[int, str]:
        with self.pool.connection() as connection:
            row = connection.execute(
                "SELECT count(*) AS n, coalesce(max(updated_at)::text, '') AS last FROM places"
            ).fetchone()
        return int(row["n"]), str(row["last"])

    def metadata_candidates(
        self, *, library_id: str | None = None, shooting_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Capture date and places of every photo in scope (for filters)."""
        with self.pool.connection() as connection:
            rows = connection.execute(
                """
                SELECT id, taken_at, country_code, place_keys, nearby_place_keys,
                       place_label
                FROM photos
                WHERE (%(library_id)s::text IS NULL OR library_id = %(library_id)s::text)
                  AND (%(shooting_id)s::text IS NULL OR shooting_id = %(shooting_id)s::text)
                """,
                {"library_id": library_id, "shooting_id": shooting_id},
            ).fetchall()
        return [{**dict(row), "id": str(row["id"])} for row in rows]

    def photo_ids_for_metadata(self, *, only_missing: bool, limit: int = 100_000) -> list[str]:
        with self.pool.connection() as connection:
            rows = connection.execute(
                """
                SELECT id FROM photos
                WHERE NOT %(only_missing)s OR metadata_indexed_at IS NULL
                ORDER BY created_at
                LIMIT %(limit)s
                """,
                {"only_missing": only_missing, "limit": limit},
            ).fetchall()
        return [str(row["id"]) for row in rows]
