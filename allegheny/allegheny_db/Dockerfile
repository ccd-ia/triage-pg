# Allegheny County (Pittsburgh) food facility inspections database: PostgreSQL 16.
# Ships the whole 2014-2025 WPRDC archive (124,674 inspections, 405,474 violations,
# 32,245 facilities), xz-compressed (8.2 MB), so the image runs with no download.
# README.md and download.sh record how the files were fetched; data/SHA256SUMS holds the
# checksums of the uncompressed CSVs. The base image already has xzcat.

FROM postgres:16

COPY --chown=postgres:postgres \
    data/inspections.csv.xz data/violations.csv.xz data/facilities.csv.xz /data/

# Init scripts run in order at first start: raw (text) -> clean (typed) -> ontology.
COPY 01_create_raw.sql      /docker-entrypoint-initdb.d/
COPY 02_create_clean.sql    /docker-entrypoint-initdb.d/
COPY 03_create_ontology.sql /docker-entrypoint-initdb.d/

RUN chown postgres:postgres /docker-entrypoint-initdb.d/*.sql
