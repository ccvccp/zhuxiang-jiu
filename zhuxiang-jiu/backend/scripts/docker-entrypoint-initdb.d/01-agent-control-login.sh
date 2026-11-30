#!/bin/sh
set -eu

: "${AGENT_CONTROL_SERVICE_PASSWORD:?set AGENT_CONTROL_SERVICE_PASSWORD}"

# PostgreSQL runs this directory only for a new, empty data volume. The password
# is passed as a psql variable so it is never embedded in this script or SQL.
psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  --set=service_password="$AGENT_CONTROL_SERVICE_PASSWORD" <<'SQL'
SELECT 'CREATE ROLE agent_control_service LOGIN'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='agent_control_service') \gexec
ALTER ROLE agent_control_service LOGIN
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION INHERIT;
ALTER ROLE agent_control_service PASSWORD :'service_password';
SQL
