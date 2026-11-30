-- Creates the dedicated test database used by the pytest harness (ADR-0007, D9).
-- Runs only when the Docker volume is initialised for the first time.
CREATE DATABASE investai_test;
