-- Patch store, initial schema.
--
-- Lives on Gundi's existing PostgreSQL instance (decided 2026-11-22), in its
-- own schema so it can sit in a dedicated database or beside other tables.
-- Plain PostgreSQL: no PostGIS and no other extension, because that instance
-- has none. Pixels and patches are addressed by integer grid row and column.
-- Polygons (AOIs, patch hulls) are stored as GeoJSON and never queried
-- spatially by the database.
--
-- Every object is named with its schema, so the file creates nothing outside
-- gnw_patches however it is run. It is a versioned migration, not a
-- re-runnable script: run it once, in one transaction.
--
-- There are no grants. The role that runs the migrations owns these objects
-- and is the role the action runner connects as. If those roles are ever
-- split, the runtime role needs its privileges granted in a later migration.
--
-- Design: "GNW Event Lifecycle: Specification and Implementation Plan".

CREATE SCHEMA IF NOT EXISTS gnw_patches;

CREATE TABLE gnw_patches.aoi (
    aoi_id         uuid PRIMARY KEY,
    connection_id  uuid NOT NULL UNIQUE,          -- the Gundi integration
    geojson        jsonb NOT NULL,                -- resolved from the share link
    geostore_id    text,
    resolved_at    timestamptz NOT NULL
);

CREATE TABLE gnw_patches.watched_tile (
    dataset          text NOT NULL,
    tile_id          text NOT NULL,               -- GNW tile name, e.g. 10N_010E
    watermark_date   date,                        -- newest alert date processed
    drivers_version  text,                        -- last drivers version applied
    curated_at       timestamptz,
    PRIMARY KEY (dataset, tile_id)
);

-- Which tiles each AOI needs; a tile is curated while any AOI watches it.
CREATE TABLE gnw_patches.aoi_tile (
    aoi_id   uuid NOT NULL REFERENCES gnw_patches.aoi ON DELETE CASCADE,
    dataset  text NOT NULL,
    tile_id  text NOT NULL,
    PRIMARY KEY (aoi_id, dataset, tile_id),
    FOREIGN KEY (dataset, tile_id) REFERENCES gnw_patches.watched_tile
);
CREATE INDEX aoi_tile_tile_ix ON gnw_patches.aoi_tile (dataset, tile_id);

CREATE SEQUENCE gnw_patches.patch_created_order_seq;

CREATE TABLE gnw_patches.patch (
    patch_id         uuid PRIMARY KEY,            -- minted at creation, never derived
    dataset          text NOT NULL,
    tile_id          text NOT NULL,               -- tile of the seed pixel
    status           text NOT NULL
                     CHECK (status IN ('open', 'closed', 'merged', 'withdrawn')),
    merged_into      uuid REFERENCES gnw_patches.patch,
    created_order    bigint NOT NULL UNIQUE       -- merge survivor = lowest
                     DEFAULT nextval('gnw_patches.patch_created_order_seq'),
    created_at       timestamptz NOT NULL DEFAULT now(),
    first_alert      date NOT NULL,
    last_alert       date NOT NULL,
    seed_row         int NOT NULL,
    seed_col         int NOT NULL,
    min_row          int NOT NULL,                -- bounding box, in grid cells
    max_row          int NOT NULL,
    min_col          int NOT NULL,
    max_col          int NOT NULL,
    pixel_count      int NOT NULL CHECK (pixel_count >= 0),
    area_m2          double precision NOT NULL CHECK (area_m2 >= 0),  -- latitude-corrected
    max_confidence   smallint NOT NULL,
    hull             jsonb,                       -- GeoJSON Polygon
    driver           text,
    driver_share     real CHECK (driver_share BETWEEN 0 AND 1),
    driver_coverage  boolean NOT NULL DEFAULT false,  -- inside the drivers extent
    drivers_version  text,
    driver_source    text,                        -- 'gnw' now; 'olmoearth' later
    version          int NOT NULL DEFAULT 1 CHECK (version >= 1),
    UNIQUE (dataset, patch_id),                   -- target of the pixel and change keys
    CHECK ((status = 'merged') = (merged_into IS NOT NULL)),
    CHECK (merged_into <> patch_id),
    CHECK (min_row <= max_row AND min_col <= max_col),
    CHECK (first_alert <= last_alert)
);
-- Patches whose bounding box overlaps a batch's box. A btree bounds only one
-- of the four sides and scans the rest; GiST on the built-in box type bounds
-- all four. Query with the same expression and the && operator. Not partial:
-- the curator needs closed patches too, while their pixels are kept.
CREATE INDEX patch_box_ix ON gnw_patches.patch
    USING gist (box(point(min_col, min_row), point(max_col, max_row)));
CREATE INDEX patch_close_ix ON gnw_patches.patch (dataset, last_alert)
    WHERE status = 'open';

-- Compacted away after close. alert_date is part of the key on purpose: a
-- cell disturbed again long after its patch closed holds one pixel in the
-- closed patch and another in a newer one.
-- A lookup by box on this key is bounded by rows only and filters columns.
CREATE TABLE gnw_patches.patch_pixel (
    dataset       text NOT NULL,
    cell_row      int NOT NULL,
    cell_col      int NOT NULL,
    alert_date    date NOT NULL,
    confidence    smallint NOT NULL,
    driver_class  smallint,
    patch_id      uuid NOT NULL,
    PRIMARY KEY (dataset, cell_row, cell_col, alert_date),
    FOREIGN KEY (dataset, patch_id) REFERENCES gnw_patches.patch (dataset, patch_id)
);
CREATE INDEX patch_pixel_patch_ix ON gnw_patches.patch_pixel (patch_id);

-- Change feed. seq has no gaps and is visible in order: see append_patch_change.
CREATE TABLE gnw_patches.patch_change_head (
    dataset   text PRIMARY KEY,
    last_seq  bigint NOT NULL DEFAULT 0 CHECK (last_seq >= 0)
);

CREATE TABLE gnw_patches.patch_change (
    dataset        text NOT NULL,
    seq            bigint NOT NULL,
    patch_id       uuid NOT NULL,
    patch_version  int NOT NULL,
    kinds          text[] NOT NULL
                   CHECK (cardinality(kinds) > 0 AND kinds <@ ARRAY[
                       'created', 'grown', 'shrunk', 'confidence_changed',
                       'driver_assigned', 'merged', 'withdrawn', 'closed']),
    payload        jsonb NOT NULL DEFAULT '{}',
    created_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (dataset, seq),
    -- A patch's change goes in its own dataset's feed.
    FOREIGN KEY (dataset, patch_id) REFERENCES gnw_patches.patch (dataset, patch_id),
    -- One change per version of a patch, so a batch applied twice fails
    -- instead of announcing the same change twice.
    UNIQUE (patch_id, patch_version)
);

-- Append one change and return its seq.
--
-- A sequence would leave gaps on rollback and can expose seq n+1 before n
-- commits, so a consumer reading "everything after my cursor" could skip n
-- for good. Here every append locks the dataset's head row and holds the lock
-- until commit: numbers are handed out one transaction at a time, a rollback
-- returns its number, and seq order is commit order.
-- Writers for one dataset therefore queue here. Append last and commit
-- promptly. A writer that appends and then waits for a row another queued
-- writer holds will deadlock; PostgreSQL aborts one of them, which leaves no
-- gap, and that writer must retry.
CREATE FUNCTION gnw_patches.append_patch_change(
    p_dataset text, p_patch_id uuid, p_patch_version int, p_kinds text[],
    p_payload jsonb DEFAULT '{}'
) RETURNS bigint
LANGUAGE plpgsql
SET search_path = gnw_patches, pg_temp
AS $$
DECLARE
    v_seq bigint;
BEGIN
    INSERT INTO gnw_patches.patch_change_head AS h (dataset, last_seq)
    VALUES (p_dataset, 1)
    ON CONFLICT (dataset) DO UPDATE SET last_seq = h.last_seq + 1
    RETURNING last_seq INTO v_seq;

    INSERT INTO gnw_patches.patch_change
        (dataset, seq, patch_id, patch_version, kinds, payload)
    VALUES (p_dataset, v_seq, p_patch_id, p_patch_version, p_kinds, p_payload);
    RETURN v_seq;
END;
$$;

-- The patches inside each AOI now. A patch that leaves an AOI loses its row
-- here, so this table alone cannot say who must hear about a change: a
-- connection must also be shown changes to patches it has a delivery for.
CREATE TABLE gnw_patches.aoi_patch (
    aoi_id          uuid NOT NULL REFERENCES gnw_patches.aoi ON DELETE CASCADE,
    patch_id        uuid NOT NULL REFERENCES gnw_patches.patch,
    in_aoi_area_m2  double precision NOT NULL CHECK (in_aoi_area_m2 >= 0),
    PRIMARY KEY (aoi_id, patch_id)
);
CREATE INDEX aoi_patch_patch_ix ON gnw_patches.aoi_patch (patch_id);

-- What each connection has sent. These rows deliberately outlive the
-- connection's AOI: they hold the only record of which Gundi event stands
-- for which patch, so a connection whose AOI is removed and set up again
-- updates its old events instead of creating duplicates.
CREATE TABLE gnw_patches.delivery (
    connection_id      uuid NOT NULL,
    patch_id           uuid NOT NULL REFERENCES gnw_patches.patch,
    gundi_event_id     uuid NOT NULL UNIQUE,      -- returned by the create; key for updates
    delivered_version  int NOT NULL,
    er_status          text NOT NULL CHECK (er_status IN ('active', 'resolved')),
    delivered_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (connection_id, patch_id)
);

-- How far each connection has read each feed. A cursor goes when the
-- connection's AOI goes, so an AOI set up again reads its feed from the start
-- rather than from a position that belonged to the old AOI.
CREATE TABLE gnw_patches.delivery_cursor (
    connection_id  uuid NOT NULL
                   REFERENCES gnw_patches.aoi (connection_id) ON DELETE CASCADE,
    dataset        text NOT NULL,
    last_seq       bigint NOT NULL DEFAULT 0 CHECK (last_seq >= 0),
    PRIMARY KEY (connection_id, dataset)
);
