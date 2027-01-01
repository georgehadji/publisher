-- The worker puts the book's title in the manuscript it ingests.
--
-- It knows an upload only by its CAS path, whose file name is the SHA-256 of
-- the bytes, and ingest used that name as the title: the hash reached the PDF,
-- the EPUB, the ONIX record and the running heads. 003 gave the worker no grant
-- on titles because nothing read them. Row-level security still applies.
GRANT SELECT ON titles TO publisher_worker;
