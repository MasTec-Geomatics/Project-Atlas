set dotenv-load

# Testcontainers starts the test databases through Podman's API socket. Ryuk, its
# clean-up container, doesn't work with rootless Podman, so it's off; each test run
# removes its own containers when it ends.
export DOCKER_HOST := "unix://" + env_var("XDG_RUNTIME_DIR") + "/podman/podman.sock"
export TESTCONTAINERS_RYUK_DISABLED := "true"

# List the available recipes
default:
    @just --list

# Start the local PostgreSQL pod (credentials Secret first)
db-up:
    podman kube play deploy/local/postgis-secret.yaml
    podman kube play deploy/local/postgis.yaml

# Stop the local PostgreSQL pod (data is kept)
db-down:
    podman kube down deploy/local/postgis.yaml

# Delete the local PostgreSQL pod, its data, and its credentials
[confirm("Delete the local database and all its data?")]
db-delete:
    podman kube down --force deploy/local/postgis.yaml
    podman secret rm postgres-credentials

# Create the reference roles and database (safe to rerun)
db-reference:
    podman exec -i postgres-postgis psql -U atlas -d postgres < deploy/local/reference-setup.sql

# Set up the reference database on the DigitalOcean cluster as doadmin, using the local pod's psql (safe to rerun)
# The password goes into psql's environment by name only, so it never appears in the process list.
db-reference-do:
    podman cp "$REFERENCE_DATABASE_SSLROOTCERT" postgres-postgis:/tmp/do-ca.crt
    PGPASSWORD="$DOADMIN_PASSWORD" podman exec -i -e PGPASSWORD postgres-postgis psql --set ON_ERROR_STOP=1 "host=$REFERENCE_DATABASE_HOST port=$REFERENCE_DATABASE_PORT user=doadmin dbname=defaultdb sslmode=verify-full sslrootcert=/tmp/do-ca.crt" < deploy/local/reference-setup.sql
    PGPASSWORD="$DOADMIN_PASSWORD" podman exec -i -e PGPASSWORD postgres-postgis psql --set ON_ERROR_STOP=1 "host=$REFERENCE_DATABASE_HOST port=$REFERENCE_DATABASE_PORT user=doadmin dbname=reference sslmode=verify-full sslrootcert=/tmp/do-ca.crt" < deploy/digitalocean/reference-api-user.sql

# Apply atlas database migrations
db-migrate:
    cd api && uv run alembic upgrade head

# Apply reference database migrations
db-migrate-reference:
    cd api && uv run alembic -n reference upgrade head

# Run PyTest in api
api-test:
    cd api && uv run pytest

# Run the API with auto-reload
api-dev:
    cd api && uv run fastapi dev

# Run ruff and mypy in api
api-check:
    cd api && uv run ruff check .
    cd api && uv run ruff format --check .
    cd api && uv run mypy

# Run mypy in api
api-mypy:
    cd api && uv run mypy

# Fix lint issues and format code in api
api-fix:
    cd api && uv run ruff check --fix .
    cd api && uv run ruff format .

# Run the WEB server (Dev)
web-dev:
    cd web && bun run dev

# Generate types for web
orval:
    cd web && bun run api:generate

# Web lint
web-lint:
    cd web && bun run lint:fix && bun run lint:css

# Web formate
web-fmt:
    cd web && bun run fmt:fix

# Web test
web-test:
    cd web && bun run test

# pre-commit
pre-commit: api-mypy api-fix orval web-lint web-fmt api-test web-test
