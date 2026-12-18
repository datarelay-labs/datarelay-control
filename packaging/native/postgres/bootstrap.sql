-- Run only on the freshly provisioned dedicated cluster, as its administrator.
-- psql variable app_password is supplied through protected input, never argv.
\set ON_ERROR_STOP on
CREATE ROLE datarelay_control LOGIN PASSWORD :'app_password'
    NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE DATABASE datarelay_control OWNER datarelay_control ENCODING 'UTF8' TEMPLATE template0;
\connect datarelay_control
CREATE EXTENSION pg_stat_statements;
