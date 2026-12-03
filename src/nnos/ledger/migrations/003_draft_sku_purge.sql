-- Draft SKUs may be fully removed before publication so their source folder can
-- be imported again. All non-draft SKU events remain append-only immutable.
DROP TRIGGER IF EXISTS trg_sku_events_immutable_delete;

CREATE TRIGGER trg_sku_events_immutable_delete
BEFORE DELETE ON sku_events
WHEN EXISTS (
    SELECT 1
    FROM skus
    WHERE sku_id = OLD.sku_id
      AND state NOT IN ('SOURCED', 'PHOTOGRAPHED', 'ANALYZED')
)
BEGIN
    SELECT RAISE(ABORT, 'sku_events table is append-only immutable');
END;
