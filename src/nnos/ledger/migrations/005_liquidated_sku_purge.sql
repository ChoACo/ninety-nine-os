-- Explicit operator purges may remove events for liquidated SKUs as well as drafts.
-- All other states (notably SOLD) retain the append-only audit invariant.
DROP TRIGGER IF EXISTS trg_sku_events_immutable_delete;

CREATE TRIGGER trg_sku_events_immutable_delete
BEFORE DELETE ON sku_events
WHEN EXISTS (
    SELECT 1
    FROM skus
    WHERE sku_id = OLD.sku_id
      AND state NOT IN ('SOURCED', 'PHOTOGRAPHED', 'ANALYZED', 'LIQUIDATED')
)
BEGIN
    SELECT RAISE(ABORT, 'sku_events table is append-only immutable');
END;
