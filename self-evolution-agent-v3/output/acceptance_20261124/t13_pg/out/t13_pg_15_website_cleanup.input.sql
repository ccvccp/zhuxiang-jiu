BEGIN;
DELETE FROM gate.gate_verdict WHERE verdict_id='V-WEB-TEST-0001';
DELETE FROM gate.change_spec WHERE change_spec_id='CS-WEB-2026-001';
DELETE FROM gate.hypothesis WHERE hypothesis_id='H-WEB-2026-001';
DELETE FROM gate.defect_event WHERE event_id='DE-WEB-2026-001';
COMMIT;