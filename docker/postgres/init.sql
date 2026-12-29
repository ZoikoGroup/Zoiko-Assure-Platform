-- The database of the local Docker stack (docker-compose.yml, docs/docker.md).
--
-- The postgres image runs this file once, as the superuser over its local socket, when the data volume is new. It is the
-- counterpart of .github/scripts/ci_postgres_bootstrap.sql. Never run it on another server.
--
-- The owner password comes from the environment: it is on no command line, and psql does not echo it.
\set ON_ERROR_STOP on
\getenv owner_password ZA_DB_OWNER_PASSWORD

-- Owner/migration role, least privilege as the backend's checks require (DAT-REQ-004/027, SEC-REQ-023). It does the
-- schema work through `python -m app.migrate upgrade`, which also creates the runtime role assure_app.
CREATE ROLE assure WITH LOGIN NOSUPERUSER NOCREATEDB CREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'owner_password';

-- Not `assure`, the name of the canonical local database: the two can then not be taken for each other in a log, a backup
-- or a restore.
CREATE DATABASE assure_docker OWNER assure;

-- Recorded as a development database from the start. Only a superuser can write this, and the API, the migrations and the
-- operator commands refuse to work on it with the settings of another environment (backend/app/environment.py). The health
-- check asks for it, so a server whose set-up stopped half-way never counts as healthy: keep it last.
ALTER DATABASE assure_docker SET zoiko_assure.environment = 'development';
