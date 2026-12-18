#!/bin/sh
# First-boot PostgreSQL role bootstrap for Docker Compose.
#
# Creates two least-privilege login roles:
#   sales_migrate - owns DDL-created tables and runs Alembic migrations.
#   sales_app     - runtime Web/Worker role; no CREATEDB/CREATEROLE/BYPASSRLS,
#                   no schema CREATE, never owns tables/functions.
# The container superuser (POSTGRES_USER) is only used for initialisation and
# is not referenced by any application connection string.
set -eu

psql -v ON_ERROR_STOP=1 \
  --username "$POSTGRES_USER" \
  --dbname "$POSTGRES_DB" \
  --set=migrate_password="$SALES_MIGRATE_DB_PASSWORD" \
  --set=app_password="$SALES_DB_PASSWORD" <<'EOSQL'
REVOKE ALL ON DATABASE sales FROM PUBLIC;
CREATE ROLE sales_migrate LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE
  PASSWORD :'migrate_password';
CREATE ROLE sales_app LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE
  PASSWORD :'app_password';
GRANT CONNECT, CREATE ON DATABASE sales TO sales_migrate;
GRANT CONNECT ON DATABASE sales TO sales_app;
ALTER SCHEMA public OWNER TO sales_migrate;
GRANT USAGE ON SCHEMA public TO sales_app;
EOSQL
