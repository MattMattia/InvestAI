-- Enable TimescaleDB on fresh Docker volumes (L-09, T-2.1.4).
-- Runs only when the volume is initialised for the first time, after 01-create-test-db.sql.
CREATE EXTENSION IF NOT EXISTS timescaledb;
\connect investai_test
CREATE EXTENSION IF NOT EXISTS timescaledb;
