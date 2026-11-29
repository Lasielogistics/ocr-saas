-- Other documents the terminal keeps for the same gate move, besides the main ticket.
-- YTI (Lynx) lists e.g. "CTR EIR" (printed at the out-gate, the main ticket) and "CTR PKUP"
-- (pickup slip, printed when the truck arrived). Each: [{type, label, created, html, png, pdf}].
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 031_eir_extra_docs.sql
ALTER TABLE eir_tickets ADD COLUMN IF NOT EXISTS extra_docs jsonb NOT NULL DEFAULT '[]'::jsonb;
