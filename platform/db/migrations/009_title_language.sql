-- A title may declare its book's language (docs/DEFECT_FIX_PLAN.md H8, DH30).
--
-- Every uploaded book was declared Greek. NULL means not declared: ingest then
-- works the language out from the manuscript. The pattern is ast/1's
-- `metadata.language` (tests/test_single_source.py keeps the two the same).
-- Table grants (003, 008) already cover the column.
ALTER TABLE titles ADD COLUMN IF NOT EXISTS language TEXT
    CONSTRAINT titles_language_check CHECK (language ~ '^[a-z]{2,3}(-[A-Z]{2})?$');
