"""Table models for the reference database.

Only the tables Atlas itself manages are models: the sources, load and check records, and
raster files. Layer tables are created by loads, not models (ADR 0018).

Every module must be imported here. Alembic only sees tables whose module has been
imported, and autogenerate would write a ``drop_table`` for any it can't see. See
ADR 0017.

Attributes:
    metadata: The ``MetaData`` holding every reference table.
"""

from src.core.database import ReferenceBase
from src.reference.models import public, storage

__all__ = ["metadata", "public", "storage"]

metadata = ReferenceBase.metadata
