-- Run as doadmin, connected to teh reference database, after reference-setup.sql.
-- doadmin creates PostGIS because atlas_api can't. atlas_api runs the migration and loads.

CREATE EXTENSION IF NOT EXISTS postgis;

GRANT CREATE ON DATABASE reference TO atlas_api;
GRANT CREATE ON SCHEMA public TO atlas_api;