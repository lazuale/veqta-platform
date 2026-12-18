-- Run once as dedicated cluster administrator, via its private socket.
-- psql variables runtime_password and migrator_password supplied via environment.
\getenv runtime_password VEQTA_RUNTIME_PASSWORD
\getenv migrator_password VEQTA_MIGRATOR_PASSWORD
CREATE ROLE veqta_n09_migrator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT PASSWORD :'migrator_password';
CREATE ROLE veqta_n09_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT PASSWORD :'runtime_password';
CREATE DATABASE veqta_dev_n09 OWNER veqta_n09_migrator;
REVOKE ALL ON DATABASE veqta_dev_n09 FROM PUBLIC;
GRANT CONNECT ON DATABASE veqta_dev_n09 TO veqta_n09_runtime;
\connect veqta_dev_n09
ALTER SCHEMA public OWNER TO veqta_n09_migrator;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO veqta_n09_runtime;
ALTER DEFAULT PRIVILEGES FOR ROLE veqta_n09_migrator REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
