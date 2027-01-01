# Defect fix plan — from the 2026-12-31 defect hunt

**Status:** plan, 2026-12-31, against `af47a53`. H0 decisions 1–4 accepted 2026-12-31. H1, H2, H3, H8, H9, H10, H11, H12 and H13 are in review; nothing has landed.
**Owns:** workstreams **H1–H13** and defects **DH1–DH44**.
**Follows:** the defect hunt report, kept beside the repository in
`../Publisher-defect-hunt/report.md`. Its defects 1 to 43 are DH1–DH43 here, because `D1`–`D10`
already mean the engineering doctrine (`BUILD_PLAN.md` §1). DH44 was found while writing this plan.

29 defects already have a tested fix in `../Publisher-defect-hunt/fixes.patch`. H1–H4 land that
patch in four reviewable parts, and H3 adds DH44. H5–H13 fix the other 14 and complete DH23, which
the patch fixes only in part.

---

## H0 — Decisions

The recommended answers to 1–4 were accepted on 2026-12-31. Question 5 asked for
a fact, not a choice, and was answered on 2027-01-02. The order in section 2 stands.

1. **Where does a book's language come from (DH30)?** *Recommended:* an optional `language` on the
   title. When it is absent, a mostly Greek text is `el-GR`; otherwise the language Word recorded for
   most of the text (`w:lang`); otherwise the book declares none. `rendering.book_identity` already
   accepts "not declared" and then uses no hyphenation dictionary. The script check comes before
   `w:lang` because Word records the author's keyboard or template, and a Greek manuscript often
   says `en-US`.
2. **Which headings open a chapter (DH32)?** *Recommended:* the shallowest heading level used at
   least twice. A level used once is usually the book's title. Deeper levels become `heading`
   blocks, which the schema and every renderer already support. Existing books can change structure,
   so H10 measures this on real manuscripts before it merges.
3. **What happens to an equation in a heading or caption (DH33)?** *Recommended:* ingest refuses the
   manuscript and names the heading. Refusing is what ingest does for any other text it would lose.
   Supporting it properly is H12 step 2, to be built when a real manuscript needs it.
4. **How do pictures travel with the InDesign file (DH35)?** *Recommended:* embedded in the IDML. The
   deliverable stays one file and `idml/1` keeps its meaning. The alternative is a zip with a
   `Links/` folder, which keeps pictures editable but changes what the API delivers.
5. **Is the Temporal path in use anywhere (DH34)?** If it is, H6 comes first, before H1, and the two
   secrets must be replaced. *Answer:* no, it has never run with real keys, so no secret has to be
   replaced.

---

## 1. Paradigms and patterns per module

`ARCHITECTURE_SCORE_10_PLAN.md` §1 already chose a paradigm for each module, and this plan keeps
those choices. Most defects are a place where the code left its own paradigm, so the fix is to
return to it. A new pattern appears only where the table says **new**.

| Module | Paradigm (kept) | Pattern each fix uses | Defects |
|---|---|---|---|
| `services/ingest` | Functional core: pure functions over immutable data | One traversal shared by every reader · ordered rules for language · fold with a stack for nested lists | DH7, DH8, DH30, DH31, DH32, DH33, DH36, DH40 |
| `services/structure` | Functional core; the override log is data | A typed refusal (`InapplicableOverride`) instead of a crash · a paragraph and its notes edited as one unit | DH9, DH37 |
| `services/prepress` | Functional core | One formula, corrected at its owner | DH12 |
| `services/onix`, `services/idml` | Pure writers; the stage supplies their inputs | Measured input instead of an estimate · Parameter Object for pictures | DH35, DH38 |
| `profiles/`, `templates/` | Read-only reference data | Declared dependency: the content hash joins the cache key through `cache_salt` | DH10, **DH44** |
| `stages/*.py` | Imperative shell over a functional core | Declaration as data (inputs, versions, salts) · CSS page selectors kept in one table | DH1, DH2, DH4, DH5, DH6, DH18, DH19, DH42 |
| `platform/exec`, `cache`, `sandbox` | Interpreter over a plan; middleware; ports | Unchanged. Each fix corrects the middleware or adapter that owns the guarantee | DH24, DH26, DH27 |
| `worker.py` | Imperative shell | **New: fencing token** (`Lease` value object) and one guarded state transition | DH3, DH13, DH23, DH25 |
| `platform/orchestration`, `worker_temporal.py` | Adapter over the same executor | **New: secret by reference**; dependencies injected into the activity's constructor | DH16, DH17, DH34 |
| `packages/api` | Fail-closed middleware chain over a repository | Validation at the edge by JSON Schema · one error boundary · bounded cache of verified callers | DH14, DH15, DH20, DH21, DH28, DH29, DH39, DH41 |
| `packages/web` | Server actions over the API | Validation at the trust boundary | DH22 |
| `tools/` | Gates proven able to fail | Read syntax trees, not text · one failing example per rule | DH11, DH43 |

**Why the two new patterns are needed.** Four separate `UPDATE builds` statements assume the worker
still owns the build, and nothing checks that. The Temporal payload carries two secrets because a
worker's dependencies travel as data. Neither problem can be fixed by a local guard.

**What this plan does not add.** No dependency injection framework, no repository layer in Python, no
event bus, no plugin system for chapter rules, no feature flags, and no new dependency. It adds no
setting that softens text integrity, preflight or composition.

---

## 2. Order

```
H1 gates and platform
 └─> H2 worker and title
      ├─> H3 print output
      │    ├─> H9 small corrections ─> H13 InDesign pictures
      │    └─> H10 chapters ─> H11 lists ─> H12 equations
      ├─> H5 lease ─> H6 Temporal secrets
      └─> H8 language and author

H4 API and web ─> H7 API edge
```

- **H1 comes first** because DH11 makes the version-bump check see every stage; today it misses five. Every later
  workstream relies on that check.
- **H2 must land before H3.** H3 makes running heads print, and until H2 lands the head on every
  left-hand page is the file's hash.
- **H10, H11 and H12 run in sequence.** They all change `docx_to_ast.py` and `ingest`'s output.
- H4 is independent of the pipeline.

One pull request per workstream. Each one raises `@stage(version=)` on every stage whose module it
touches; the numbers in the patch assume it lands whole, so take the next free number instead. The
split was tried on clean copies: the parts add up to the whole patch, H1 and H2 pass their tests in
order, and only `stages/ingest_stage.py` carries a version that both H2 and H3 must raise.

---

## 3. Landing the patch

### H1 — Gates and platform · DH11, DH24, DH26, DH27

| | |
|---|---|
| Files | `tools/lint_stage_versions.py`, `platform/exec`, `platform/cache`, `platform/sandbox`, `tests/test_stage_version_lint.py`, `platform/exec/py/tests/test_middleware.py` |
| Design | The lint reads `@stage(...)` with `ast`. `deadline_mw` runs the stage in a daemon thread. `put()` replaces an entry whose file is gone. A sandbox timeout ends the whole process group. |
| Tests to add | Cache: an entry with a missing blob is repaired, for both stores (`platform/cache/py/tests/`, a new folder, and `tests/integration/test_worker_durability.py` for Postgres). Sandbox: no child survives a timeout (`platform/sandbox/py/tests/test_sandbox_port.py`, Linux only). |

### H2 — Worker and book identity · DH3, DH13, DH16, DH17, DH23 (part), DH25

| | |
|---|---|
| Files | `worker.py`, `worker_temporal.py`, `temporal_runtime.py`, `tracer_bullet.py`, `stages/ingest_stage.py`, `platform/db/migrations/008_worker_reads_titles.sql` |
| Design | The title is an optional root input of `ingest`, so it is also part of the cache key. The worker supplies it; the stage never reads the database. |
| Deploy | **Run migration 008 before starting the new worker.** Without it the worker's role may not read `titles`, and every build fails. |
| Tests to add | A crashing stage gives up after three attempts (`platform/orchestration/py/tests/`), and a second start attaches to the running workflow (`tests/test_worker_temporal_failure.py`); both carry the marker `requires_temporal`. A lost connection does not end the worker, and the worker's own role can read the title (`tests/integration/test_worker_durability.py`). |

### H3 — Print output · DH1, DH2, DH4–DH10, DH12, DH18, DH19, DH44

| | |
|---|---|
| Files | `stages/rendering.py`, `stages/typst_stages.py`, the stage modules that take a profile, `profiles/__init__.py`, `templates/__init__.py`, `docx_rich.py`, `docx_to_ast.py`, `override_ops.py`, `geometry.py` |
| Design | See below for DH44, which is not in the patch. |
| Tests | In the patch. They measure pages as weasyprint lays them out, because the old tests compared stylesheet text that looked correct and was discarded by the engine. |

**DH44 — an edited house design keeps serving old output.** With no design supplied, which is every
worker build, the cache key does not contain the house design. `design-compile`,
`design-compile-typst` and `epub` were confirmed: the key is the same before and after an edit.
This is DH10 again for `templates/`, so it takes the same fix:

```python
# templates/__init__.py
def design_salt(inputs: dict) -> str:
    return json.dumps(complete_designspec(None), sort_keys=True)
```

It applies to a supplied design too, because `complete_designspec` fills what that design leaves out
from the house design and the schema defaults.

A stage that needs several salts joins them in its declaration. The executor stays unaware of
profiles and templates, because `platform` must not import them. Extend
`tests/test_profile_cache_key.py` to every stage that declares `designspec_path`.

**One guard worth adding.** weasyprint logs each rule it discards. Treat "Unsupported @page
selector" as an `ENGINE_BUG` in `paginate`. That would have caught DH1 on its first build.

### H4 — API and web · DH14, DH15, DH20, DH21, DH22, DH28, DH29

| | |
|---|---|
| Files | `packages/api/src/plugins.ts`, `routes/builds.ts`, `routes/manuscripts.ts`, `packages/web/src/review/session.ts` |
| Design | The stored idempotency key is a hash of caller, method, address and header. Admission counts and inserts under one advisory lock. |
| Deploy | Stored keys from before the change no longer match. A request retried across the deployment can run twice, so deploy when no uploads are running. |
| Tests to add | `test_api_hardening.py`: a 429 is not replayed; simultaneous requests respect the limit; simultaneous uploads keep their own bytes; a client that leaves early returns its connection; the event stream carries CORS headers. Web: `safeNext` refuses tab and line breaks (`session.test.ts`). |

---

## 4. Completing the rest

### H5 — One owner per build · DH23 (complete)

**Problem.** `_renew_lease`, `_fail`, and the two "completed" updates (`worker.py:605`,
`worker_temporal.py:253`) name only the build. A worker whose lease expired can still change a build
that another worker is running.

**Design: fencing token.** `builds.attempt` already goes up by one on every claim, so it identifies
the owner. No migration is needed.

```python
@dataclass(frozen=True)
class Lease:
    build_id: str
    attempt: int          # _claim_build returns the row before its own increment: + 1


class LeaseLost(Exception):
    """Another worker owns this build now. Not a failure: record nothing."""


def _update_owned(conn, lease: Lease, assignments: str, params: tuple) -> None:
    """The only way to change a build this worker claimed."""
    with conn.cursor() as cur:
        cur.execute(f"UPDATE builds SET {assignments} "
                    "WHERE id = %s AND attempt = %s AND status = 'running'",
                    (*params, lease.build_id, lease.attempt))
        if cur.rowcount == 0:
            raise LeaseLost(lease)
```

`assignments` is always a literal in the code, never input.

**Steps**
1. Add `Lease`, `LeaseLost` and `_update_owned` to `worker.py`. Route all four updates through it, in
   both workers. The dead-letter update stays in `_claim_build`, which holds the row lock.
2. In the per-stage callback, renew the lease **first and in the same transaction** as the stage and
   artifact rows. The renewal takes the row lock, so a late worker cannot replace the new owner's
   rows. `_record_stage` and `_record_artifact` therefore stop committing on their own.
3. `run_build` catches `LeaseLost`, rolls back, logs one line and returns. The heartbeat thread stops
   on it. `_run_build_via_temporal` stops waiting; the workflow keeps running for its new owner.
4. While there, let `_record_stage`'s `ON CONFLICT` update `stage_version`, which goes stale today.

**Tests** (`test_worker_durability.py`): a late worker cannot fail, complete, renew or record stages
for a build with a higher attempt. `test_unexpected_exception_records_failed_then_reraises` calls
`run_build` on a queued row, so it must claim the build first.

### H6 — Temporal secrets and shutdown · DH34

**Problem.** The database address with its password, and the OpenRouter key, are stored in readable
form in workflow history. The compose file publishes the Temporal web page on port 8233.

**Design: secret by reference.** History holds the *name* of an input. The value comes from the
environment of the process that runs the stage. Dependencies enter through the constructor, which is
Temporal's own way to give an activity its resources.

```python
CREDENTIAL_ENV = {"openrouter-credential/1": "OPENROUTER_API_KEY"}   # schema ID -> variable

class StageActivities:
    def __init__(self, database_url: str): ...
    @activity.defn(name="run_stage_activity")      # the name running today
    async def run_stage(self, payload: StageActivityInput) -> StageActivityOutput: ...
```

**Steps**
1. Remove `database_url` from `BuildWorkflowInput` and `StageActivityInput`.
2. Before starting the workflow, move each input whose declared schema is in `CREDENTIAL_ENV` out of
   `initial_inputs` and into a list of names. `plan()` runs first, with the real presence of the key,
   so which stages run does not change.
3. The activity reads the value for each listed name. A missing variable is a `StageError` that names
   the variable.
4. `docker-compose.yml`: give `worker-temporal-render` a `DATABASE_URL`, rewrite the comment above it
   that says it has none on purpose, and publish 8233 on `127.0.0.1` only.
5. Make the `role=worker` process stop when asked. It sets a flag that nothing reads
   (`worker_temporal.py:302`). This is suspected, not confirmed: reproduce it first.

**Tests:** serialise the workflow input built from a known key and password, and assert that neither
appears in it. This needs no Temporal server, so it runs in the default suite.

**Three things only the owner can do.** Before the switch, let running workflows finish, because the
workflow's inputs change. After it, replace the OpenRouter key and the database password, because old
history still holds them. Then delete that old history.

### H7 — The API's edge · DH39, DH41

**DH41 — validate at the boundary.** Give `POST /v1/builds` a body schema like the one in
`routes/titles.ts`: `documentId` and `profileIds` (at least one) required, `mode` one of `proof` or
`final` (`ARCHITECTURE.md` and `manifest/1` both define these two). The API does not check profile
names. The profile list belongs to the pipeline, and the worker already refuses an unknown one. Add
one `setErrorHandler`: validation errors return 400, anything unexpected is logged and returns 500
without its message.

**DH39 — limit guesses, not users.** The limiter counts by tenant, so a caller who never becomes a
tenant is never counted, and each guess costs about 270 ms of password hashing. Two parts, both in
the auth hook:

1. A small cache of verified callers: hash of the token to `Principal`, for 60 seconds, at most 1,000
   entries. The key also includes a hash of the configured token lists, so a changed list takes effect
   at once.
2. A token not in the cache passes a limiter keyed on IP address before any hashing. Use
   `createRateLimit()` from the installed `@fastify/rate-limit` 10.3.

The cache also removes the hashing cost from ordinary requests. Fastify's `trustProxy` must be
configurable, off by default. Behind a proxy without it, all callers share one address.

**Tests:** repeated wrong tokens end in 429 while a known caller still gets 200; removing a token
from the configuration refuses it immediately; each malformed body returns 400.

### H8 — Book language and author · DH30

**Design: ordered rules in the core, facts supplied by the shell.**

```python
def book_language(declared: str | None, text: str, word_language: str | None) -> str | None:
    if declared:
        return declared
    if _mostly_greek(text):
        return "el-GR"
    return word_language          # None: not declared, so no hyphenation dictionary
```

**Steps**
1. Migration 009: `titles.language`, nullable, with a check that matches the pattern in
   `ast.schema.json`. `POST /v1/titles` accepts it.
2. `ingest` takes `language` and `author` as optional root inputs beside `title`. The worker reads
   all three from the same row. `titles.author` is stored today and never reaches the book.
3. `docx_to_ast` loses its `el-GR` default. A small reader returns the `w:lang` that covers most text.
4. Consumers: EPUB already writes `und` when none is declared. ONIX must leave the element out instead
   of claiming English, and must write the three-letter code the standard requires.

**Tests:** one per rule, including a Greek manuscript whose Word file says `en-US`. Rebuild the Greek
corpus and confirm that its language does not change.

### H9 — Small corrections · DH37, DH38, DH40, DH42, DH43

| Defect | Change | Test |
|---|---|---|
| DH37 delete leaves the footnote | `_op_delete` also removes the notes directly after a text block. `rendering._render_content` already defines those as the block's own notes. | `services/structure/tests`: the note goes with its paragraph; the previous paragraph's own note stays |
| DH38 invented page count | `onix` takes `pagemap/1` as an input, as `idml` does, and writes the measured count. Remove `_page_count`. With no pages measured, leave `Extent` out. | `services/onix/tests`: count equals the page map; absent when unmeasured |
| DH40 table row in a content control | Give `block_children` the tags it should yield, and use it for rows and cells too. One traversal then handles content controls everywhere. | `test_docx_rich.py`: a wrapped row and a wrapped cell |
| DH42 another build's id in the report | Remove `buildId` from the package manifest. A cached output must depend only on its inputs, and the database already links the artifact to its build. | `stages/tests`: two builds give the same bytes |
| DH43 two lints with gaps | One helper decides whether a schema allows free text: it reads type lists, follows `$ref`, and treats an empty schema as open. The tenant pattern ignores case and accepts `SET SESSION`. | `tests/meta/test_gates_can_fail.py`: one failing example per gap |

`onix` will now wait for pagination, which is correct: it reports a measured value. The ONIX file
probably fails official validation for other reasons too. That needs EDItEUR's schema, which is a
download to approve, and is a separate piece of work.

### H10 — Chapter structure · DH32, DH36

**Design: measure, then decide.** `Block` gains `level: int | None`, from its `Heading N` style. Two
pure functions take the whole list of blocks, so the rule is one readable function and not a
condition inside the loop:

```python
def chapter_level(blocks: Sequence[Block]) -> int | None:
    """The shallowest heading level used at least twice; else the shallowest used."""
```

- A heading deeper than `chapter_level` becomes a `heading` block with its level.
- Headings merge into one title only when their levels are equal. The three-line display title that
  the merge exists for still works, and bibliography entries styled `Heading 1` and `Heading 3` stay
  separate.
- Upper-case lines with no style keep today's behaviour.
- DH36: a section also counts as body when its paragraphs together are long enough, not only when one
  of them reaches 300 characters. The threshold comes from the measurement below.

**Steps**
1. Before changing code, write a script that prints each manuscript's chapters, sections and matter,
   and save its output for the whole corpus and the real manuscripts.
2. Make the change and compare. Every difference must be an improvement that a person has read.
3. Confirm that accepted reviewer changes still find their targets when an affected book is ingested
   again. Report any that do not.

**As built.** The level count leaves out part titles ("Part One", "ΜΕΡΟΣ Α΄"), the contents page,
back-matter titles and citations styled as headings; counting them collapsed whole books into one or
two chapters. A part's name still joins its first chapter's title, as before. A heading's level is
counted from the chapter's, so the first level below a chapter is always 2. For DH36 only paragraphs
that end like sentences count, and they must reach 1,500 characters together.

- **Measured:** the seven corpus manuscripts come out unchanged, and every accepted change still finds
  its target. A real manuscript of 1.7 million characters and 17 chapters was compared on 2027-01-02
  and also comes out unchanged, with all 3,782 edit targets. It is not in the repository. One EMF
  picture, which ingest refuses with and without H10, was replaced by a blank image in the copy.
- **Known limit:** parts named only by theme ("The Sea") look like chapters with sections, so their
  chapters become headings. A reviewer can `promote` them.
- **After ingesting an affected book again:** changes accepted on a chapter that is now a heading, or
  whose title lost a merged line, are reported as orphaned. They are never applied elsewhere.

**Stop condition:** if one rule cannot serve every manuscript, keep the present default and let the
reviewer correct levels with the existing `promote` and `demote` operations.

### H11 — Word lists · DH31

The schema has a `list` node and the shared HTML renderer already draws it, so most of the work is in
ingest.

1. **First, stop the silence.** Count dropped list markers and return a `Diagnostic`, exactly as
   `drawings-dropped` does. This is a small change that can land at any time.
2. **Read the numbering.** New `services/ingest/publisher_ingest/numbering.py`: a pure reader of
   `numbering.xml` that gives, for a paragraph, a frozen `ListLevel(list_id, depth, ordered, start)`.
   Numbering can come from the paragraph or from its style.
3. **Build the lists.** Fold over the blocks with a stack. Adjacent paragraphs of one `list_id` make
   one list; a greater depth nests. A paragraph in a list is never a heading candidate.
4. **Render.** `rendering.py` must write the `start` value, which it ignores today. Letters and Roman
   numerals need an optional `numberFormat` in `ast.schema.json`; commit the generated files with it.

**As built.**

- **Headings.** A list item is a heading in two cases only: it has a `Heading N` style, or it stands
  alone at its level of its list. Books with numbered chapter titles and no styles look like the second.
  The plan's "never a heading candidate" would have lost those chapters.
- **Numbers.** An item's number is the one Word prints, so an interrupted list continues with `start`,
  and an empty numbered line leaves its gap. `start` may now be 0, as in Word.
- **The warning** is `list-numbers-lost`. It counts numbers on headings, which the book does not print,
  and items whose marker is not a plain number ("1.1", "Article 1").
- **weasyprint** ignores `start` and `type` on a list, so print also states them as CSS. The InDesign
  story gets InDesign's own numbering, because pandoc puts it only in the names of styles.
- **Deleting** the only paragraph of an item deletes the item.
- **Not read:** lists inside footnotes and endnotes.
- **Not verified:** Microsoft Word was not available, so the test manuscripts are written as Word's XML.
  Whether Word shows Greek letters for a Greek list stored as `lowerLetter` must be checked; the book
  prints Latin letters.

**Tests:** the marker is not text, so the integrity gate must pass unchanged. Cover nesting, a list
interrupted by a paragraph and continued, a list in a table cell, and a footnote in an item. Check
CSS, Typst, EPUB and IDML. Reviewer operations on a list item must work or refuse, never crash.

### H12 — Equations in headings and captions · DH33

1. **Refuse.** `docx_to_ast` raises `IngestError` naming the heading or caption, and suggests typing
   the equation as text or moving it to the paragraph below.
   **As built.** Only chapter titles and figure captions are refused, because only they are plain
   strings. A heading inside a chapter, and a title in the front or back matter, keep their equation.
   A line of capitals around an equation, with no heading style, is a paragraph scored for review: in a
   book of mathematics it is as likely a formula as a title, and refusing the book for it would be wrong.
2. **Support, only when a real manuscript needs it.** Add optional `titleContent` and
   `captionContent`, inline nodes beside the plain string. The string remains the source for the
   contents list, running heads, ONIX and `retitle`; the renderers prefer the inline form in the
   heading itself. The change is additive, so existing documents stay valid. `retitle` removes
   `titleContent`, because it replaces the whole title.

### H13 — Pictures in the InDesign file · DH35

The story links to `media/<hash>`, which is not in the package. The stage reads each picture from the
CAS and passes the writer a `{hash: bytes}` mapping. The writer embeds them, so it stays free of I/O.
`validate_idml` gains one rule: every image is embedded or the package is invalid.

**As built.** The size is the printed book's: a pixel is 0.75 pt, and no picture is wider than the text
or taller than 85% of the page. pandoc gave every picture the same ids, so a book with two pictures
did not even pass `validate_idml`; each now has its own. A figure's line has automatic leading, because
with the body's fixed leading a picture covers the text above it. The writer stated line spacing as an
attribute, which the format does not have, so every style now states it as a property. An SVG is refused
with a message. The alternative text is not carried.

**This cannot be accepted from tests alone.** Open the result in InDesign, or at least with
`scribus_opens` under the `external` marker, before calling it done. *Done on 2027-01-02:* a sample
with three captioned pictures was opened in InDesign and everything was in order. It had no lists.

---

## 5. Acceptance

A workstream is done when all of these hold:

1. Its reproduction fails on the old code and passes on the new code, as a permanent test. Eleven
   patched defects still need one: DH15, DH16, DH17, DH20, DH21, DH22, DH24, DH25, DH27, DH28, DH29.
2. `./scripts/test.ps1` is green, and so are the gates listed in `CLAUDE.md` under "Reproduce CI
   locally". The hunt measured 2,145 tests passing before the patch and 2,165 after.
3. The Postgres integration tests pass. H2 and H6 also need `-m requires_temporal`, which CI does not
   run.
4. After H3, one real book is built through `worker.py` and its pages are looked at: margins, running
   heads, page numbers, chapter openings.

**Local blocker.** weasyprint does not load on the development computer at present, because a libvips
update of 2026-11-27 put a conflicting `libffi-8.dll` on the path. Fix that first, or run the suite in
the worker image.

## 6. Release

- **Order:** migrations, then workers, then the API. H8's API change needs migration 009.
- **Every book is rebuilt once**, because stage versions go up. Page counts will change after H3, H10
  and H11, and the spine width depends on the page count. Do not mix a new interior with an old cover.
- **Reference images** for the CSS renderer change with H3. Approve the new ones by eye.
- **Going back** is safe for the pipeline: the old stage versions still match their old cache entries.
  Migrations 008 and 009 only add, so they can stay.

## 7. Where each defect is handled

| Workstream | Defects |
|---|---|
| H1 | DH11, DH24, DH26, DH27 |
| H2 | DH3, DH13, DH16, DH17, DH25 |
| H3 | DH1, DH2, DH4, DH5, DH6, DH7, DH8, DH9, DH10, DH12, DH18, DH19, DH44 |
| H4 | DH14, DH15, DH20, DH21, DH22, DH28, DH29 |
| H5 | DH23 (its first part lands in H2) |
| H6 | DH34 |
| H7 | DH39, DH41 |
| H8 | DH30 |
| H9 | DH37, DH38, DH40, DH42, DH43 |
| H10 | DH32, DH36 |
| H11 | DH31 |
| H12 | DH33 |
| H13 | DH35 |

Not planned here: the suspected items in the report's section 4. Each needs a reproduction before it
earns a fix. The one exception is the Temporal shutdown in H6, because that code is being changed
anyway.
