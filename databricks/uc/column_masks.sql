-- Unity Catalog column masks for PII protection (feature M11).
-- Applied on Day 7 when the Databricks workspace exists.

-- Mask MMSI for observer-role users (regulators get pseudonymised identifiers).
CREATE OR REPLACE FUNCTION tideline.core.mask_mmsi(mmsi INT)
RETURN CASE
    WHEN is_member('tideline_observers') THEN NULL
    ELSE mmsi
END;

ALTER TABLE tideline.core.vessels
ALTER COLUMN mmsi SET MASK tideline.core.mask_mmsi;

-- Mask vessel name for observers.
CREATE OR REPLACE FUNCTION tideline.core.mask_vessel_name(name STRING)
RETURN CASE
    WHEN is_member('tideline_observers') THEN CONCAT('VESSEL-', SUBSTR(SHA2(name, 256), 1, 8))
    ELSE name
END;

ALTER TABLE tideline.core.vessels
ALTER COLUMN name SET MASK tideline.core.mask_vessel_name;
