-- Repair value_numeric where commas were misread as decimal points ("42,663,365.1" stored as 42.663).
-- Only unmistakable thousands formats are touched: two or more groups, or one group plus a decimal part.
-- value_original is never changed. Re-runnable.
UPDATE measurements
SET value_numeric = replace(value_original, ',', '')::double precision
WHERE value_original ~ '^\s*[1-9]\d{0,2}((,\d{3}){2,}(\.\d+)?|,\d{3}\.\d+)\s*$'
  AND value_numeric IS DISTINCT FROM replace(value_original, ',', '')::double precision;

INSERT INTO schema_migrations(version) VALUES ('003') ON CONFLICT DO NOTHING;
