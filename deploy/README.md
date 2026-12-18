# Deployment role bootstrap

PostgreSQL uses three roles:

- `sales_init`: container/bootstrap superuser only (`deploy/postgres-init.sh`).
- `sales_migrate`: Alembic/DDL role that owns tables, functions, and indexes.
- `sales_app`: Web/Worker runtime role with DML only, no `CREATEDB`, no
  `BYPASSRLS`, no schema `CREATE`, and no object ownership.

`migrations/versions/0007_iteration1_hardening.py` adds the audit immutability
triggers; `ai_sales/cli.py migrate` runs Alembic with `SALES_MIGRATE_DB_URL`
and then grants the runtime role DML on business tables and only
`SELECT, INSERT` on `audit_log`. Web and worker processes validate at startup
that their actual PostgreSQL role has no DDL/owner/BYPASSRLS privileges and
fail fast otherwise.
