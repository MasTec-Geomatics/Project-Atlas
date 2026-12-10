"""Exclude source modification timestamps from retrieval fingerprints.

Revision ID: 53cae0c14fb7
Revises: 2d738f74cc39
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "53cae0c14fb7"
down_revision: str | Sequence[str] | None = "2d738f74cc39"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Only convert signatures that can still be verified against the current source rows.
# An unmatched signature might refer to different retrieval settings.
SIGNATURES = """
CREATE TEMP TABLE source_signature_translation ON COMMIT DROP AS
WITH pairs AS (
    SELECT layer, state FROM public.load_runs WHERE source_signature IS NOT NULL
    UNION
    SELECT layer, state FROM public.source_checks WHERE source_signature IS NOT NULL
)
SELECT p.layer, p.state,
    string_agg(encode(sha256(convert_to((
        s.settings || jsonb_build_array(extract(epoch FROM s.updated_at))
    )::text, 'UTF8')), 'hex'), ',' ORDER BY s.id) AS legacy,
    string_agg(encode(sha256(convert_to(s.settings::text, 'UTF8')), 'hex'),
               ',' ORDER BY s.id) AS retrieval
FROM pairs AS p
JOIN LATERAL (
    SELECT s.id, s.updated_at, jsonb_build_array(
        s.id, s.download_url, s.access_type, s.format, s.source_layer,
        s.file_name, s.keep, s.clip_to_state
    ) AS settings
    FROM public.sources AS s
    WHERE s.layer = p.layer AND s.is_enabled
      AND s.state IS NOT DISTINCT FROM (
          SELECT candidate.state FROM public.sources AS candidate
          WHERE candidate.layer = p.layer AND candidate.state = p.state AND candidate.is_enabled
          LIMIT 1
      )
) AS s ON true
GROUP BY p.layer, p.state
"""


def translate(original: str, replacement: str) -> None:
    op.execute(SIGNATURES)
    signature = sa.table(
        "source_signature_translation",
        sa.column("layer"),
        sa.column("state"),
        sa.column("legacy"),
        sa.column("retrieval"),
    )
    for name in ("load_runs", "source_checks"):
        records = sa.table(
            name,
            sa.column("layer"),
            sa.column("state"),
            sa.column("source_signature"),
            schema="public",
        )
        op.execute(
            records.update()
            .where(
                records.c.layer == signature.c.layer,
                records.c.state == signature.c.state,
                records.c.source_signature == signature.c[original],
            )
            .values(source_signature=signature.c[replacement])
        )
    op.execute("DROP TABLE source_signature_translation")


def upgrade() -> None:
    translate("legacy", "retrieval")


def downgrade() -> None:
    translate("retrieval", "legacy")
