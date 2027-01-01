---
name: publisher-services
description: "Map of the `services/` folder — the domain logic each stage calls into: ingest (DOCX→AST), structure (rules + LLM inference + override layer), prepress (geometry, fontvault, ghostscript, preflight), cover (art brief, model policy, image-gen port, judge), epub, idml, onix, alttext, and the agent layer. Use this whenever a task touches DOCX parsing, structure inference or classification, override/rebase logic, LLM routing, PDF/X conversion, preflight rules, book geometry, font licensing, cover art generation, or the EPUB/IDML/ONIX writers. Read before editing anything under services/."
---

# `services/` — the domain logic

Stages (`stages/`) are thin declarations. **The real work is here.** Each subfolder is an
installable Python distribution (`publisher-<name>`) with its own `pyproject.toml`. Six of
the nine have co-located `tests/`, plus `epub/tests/test_epub_writer.py`; **`alttext` and
`onix` have none** — their writers are exercised from `services/idml/tests/test_outputs.py`,
which sys.path-inserts them.

**U3 rule:** every `services/*` package must declare in its own `pyproject.toml` any
`publisher_*` package it imports. `tools/lint_service_deps.py` enforces it in CI. Without
that, cross-package imports resolve only because `Dockerfile.worker` puts everything on one
PYTHONPATH — so a packaging change breaks production silently instead of CI loudly.

## The folders

| Folder | Distribution | Called by |
|---|---|---|
| `ingest/` | `publisher-ingest` | `ingest` stage |
| `structure/` | `publisher-structure` | `ast-assemble`, `resolve`, review UI |
| `prepress/` | `publisher-prepress` | `design-compile`, `finish`, `finish-gs`, `preflight`, `cover` |
| `cover/` | `publisher-cover` | `cover-brief`, `cover-art`, `cover-judge` |
| `epub/` | `publisher-epub` | `epub` stage (E7.2 — always-on) |
| `idml/` | `publisher-idml` | `idml` stage (opt-in, `PUBLISHER_EMIT_IDML`) |
| `onix/` | `publisher-onix` | `onix` stage (E7.2 — always-on) |
| `alttext/` | `publisher-alttext` | `ManuscriptDoctor` → `manuscript-advisory` stage (E7.2). `AltTextService` (figure alt-text) and `BacklistTriage` (standalone backlist audit, not per-build) remain uncalled by design — see Files below |
| `agents/` | `publisher-agents` | runs at gate boundaries, never inside a stage |

## Files

### `ingest/` — the front door
| File | What it does |
|---|---|
| `publisher_ingest/__init__.py` | Re-exports `docx_to_ast`, `IngestError`. |
| `publisher_ingest/docx_to_ast.py` | Real `.docx` → `ast/1`. H12: an equation in a chapter title or a caption is refused (`_refuse_equation`). H10: `chapter_level` picks the `Heading N` level that opens chapters (the shallowest used twice; parts, contents, back matter and styled citations not counted), and deeper ones become `heading` nodes. W9: bold resolves through character and paragraph styles (`_style_bold`); a prose caption under a figure moves into it (`_attach_captions`); `drawings_dropped(path)` counts the shapes, VML pictures and OLE objects it cannot keep; `docx_rich.sym_char` reads `w:sym` (Symbol/Wingdings tables, unmapped is refused); Word endnotes become `endnote` nodes. **Carries its own post-condition**: `_assert_no_text_lost` proves every non-empty DOCX block appears in the emitted AST. **Its source list comes from `docx_rich.source_texts` (a raw scan of every `w:t`), never from the walk that builds the AST** — fed by the walk, it missed five silent losses (`w:ins`, `w:sdt`, nested tables, text boxes, endnotes) found by `corpus/word/`. A new Word container must be taught to the walk (`TRANSPARENT`/`HIDDEN`), not to the oracle. SmartArt text is in a separate data part (`diagram_texts`, read by both). **Headings** come from four signals: upper-case, a `Heading N` style, a fully bold line with a typed section number (depth 1 = chapter, deeper = `heading` node), or bold + a known section name (`NAMED_SECTION`, matched accent-folded via `_fold`). Styles lie: the first real book's only `Heading` styles were on bibliography entries, so nothing after back matter opens a chapter. The pipeline's `ast-assemble` gate cannot cover this — by the time it runs the DOCX is gone, and ingestion is precisely the step that can drop text. Legacy binary `.doc` is not supported; convert with LibreOffice first. |
| `publisher_ingest/docx_rich.py` | The run/table/image/footnote walk `docx_to_ast` uses (XML, not python-docx, which skips runs inside `w:hyperlink` and exposes no drawings or footnote references). `source_texts` is the source side of ingest's no-loss check. |
| `publisher_ingest/language.py` | The book's language when none is declared: `el-GR` if most letters are Greek, else the `w:lang` on most of the text (run, character style, paragraph style, document defaults), else none. Pure rules in `book_language`; `word_language` reads the DOCX. |
| `publisher_ingest/omml.py` | Word's equations (`m:oMath`) → the AST's MathML: one MathML element per OMML structure, a run's characters as `mn`/`mi`/`mo` tokens. Glyphs Word keeps in properties (brackets, an n-ary's operator, accents; Word's defaults when absent) become `mo`. Anything it does not know, and `m:phant`, is refused by name. `docx_rich.equation_mathml` holds each equation to its own `m:t` characters (counted, not ordered: a root's degree moves); in a paragraph's source text an equation is one `EQUATION` (U+FFFC) on both sides of the no-loss check, and a displayed one (`m:oMathPara`) is lifted out as an `equation` block. |
| `publisher_ingest/ole_math.py` | Legacy OLE equations (Equation 3.0, MathType; ProgID `Equation.3`/`DSMT*`): nothing reads MTEF here. `strip_math_copy` counts them and writes a copy without OMML; the **ingest stage** runs LibreOffice on it (`_ole_equations`, services run no binaries); `mathml_from_odt` returns each formula in document order as compact, allowlisted MathML (`semantics`/`annotation` removed, `mathsize` dropped). `docx_rich.OleQueue` hands them to the walk, in `docx_to_ast(ole_mathml=)`; an equation in a text box or a note, or a count mismatch, is refused. **Not checked against the source**: the object holds a picture, not text, so a reviewer compares the MathML with it. |
| `publisher_ingest/numbering.py` | (DH31) Word's automatic numbers and bullets: `list_levels` reads `numbering.xml` and the styles and gives each paragraph its marker; `fold_lists` makes the nested `list` nodes. Pure. A list item is a heading only with a `Heading N` style or alone at its level of its list (`docx_to_ast._lists`). |
| `tests/test_docx_to_ast.py` | Each rule tested here, if broken, silently loses or mangles author text. |

### `structure/` — rules first, LLM only for the ambiguous
| File | What it does |
|---|---|
| `publisher_structure/__init__.py` | Re-exports the rules, inference and overrides surface. |
| `publisher_structure/rules.py` | Deterministic first pass over typescript HTML: `parse_html`, `classify_blocks`, `find_low_confidence`, `build_ast_draft`, `compute_text_integrity`. Signals are heading tags, class names, font size/weight, centering, all-caps, numbering, ornament glyphs. |
| `publisher_structure/classify_contract.py` | What a classification model is asked and may answer (W3), all derived from `classification.schema.json`: the strict `response_format`, `system_prompt(route, version)` (changing it means bumping the route's `prompt_version`), and `classification_document`, which rejects a reply outside the schema or naming refs that were not sent. Used by `inference.py`, `structure-infer` and `structure-propose`. |
| `publisher_structure/inference.py` | `InferenceGateway`, `InferenceRequest/Result`, `ModelTier`, `RouteConfig`, `load_routes_from_policy()`. Cascade: rules → cheap model → expensive model. **Every LLM call is frozen into a CAS artifact as data. No LLM output ever enters a deterministic stage (D9).** Routes come from `platform/routing/policy.yaml`, not from code. **E6.1:** the gateway takes a required `provider: InferenceProvider` (a `Protocol`) by constructor injection — no more `simulate: bool`. `OpenRouterProvider` (real network client, ships here) is what production code constructs; the fabricating one moved to `services/structure/tests/fabricating_provider.py` and is excluded from every Docker build context (`.dockerignore`), not just env-var-gated. **E6.2:** wired as `stages/structure_infer_stage.py`'s `structure-infer` stage — guarded-reachable (its `api_key` root input is only supplied when `OPENROUTER_API_KEY` is configured), needs `infra/llm-egress/`'s allowlist proxy for the worker to actually reach OpenRouter. |
| `publisher_structure/overrides.py` | `OverrideOp`, `OverrideSet`, `apply_overrides`, `rebase_overrides`. Human decisions live *beside* the derived AST, never mutating it. Addressed by `sourceRef`; on re-ingest rebase by exact sourceRef → content-hash → fuzzy text → orphan. |
| `publisher_structure/override_ops.py` | One transform per `overrides/1` op (`_TRANSFORMS`); every op the schema declares is implemented, so `UNIMPLEMENTED_OPS` is empty. A result the AST schema rejects, or an op that matches a node but cannot act on it, raises `InapplicableOverride` — reported by `resolve` as a warning, never fatal (the log is append-only). An op that matches nothing returns the document unchanged, the same object: that is how `apply_overrides` reports an orphan. `insert` adds breaks only, never text. |
| `publisher_structure/mathml.py` | Presentation MathML as the AST carries it (`ast.schema.json` `mathml`): `parse` (element/attribute allowlist, compact, no invisible operators, no DOCTYPE), `render` (re-serializes for a page; renderers never copy the stored string) and `math_text`, **the one definition of an equation's text** -- `text_stream.ast_text` calls it; `extract_text_from_html` and the EPUB's `spine_text` agree with it only because `parse` refuses whitespace between elements and text nothing prints (`mphantom`, `annotation`). |
| `tests/test_rules.py`, `tests/test_inference.py`, `tests/test_overrides.py`, `tests/test_mathml.py` | One per module. |

### `prepress/` — print compliance
| File | What it does |
|---|---|
| `publisher_prepress/preflight.py` | The preflight rule engine — the hard gate between build and delivery. Every check maps to a vendor profile requirement; a `severity=error` check blocks delivery. |
| `publisher_prepress/geometry.py` | Pure, deterministic book geometry: `spine_width`, `cover_dimensions`, `TrimSize`, `BleedBox`, bleed/trim/marks/gutter curve. |
| `publisher_prepress/ghostscript.py` | **Real Ghostscript invocation** — `find_binary`, `to_pdfx`, `to_proof`, `GhostscriptError`. One implementation shared by `finish` and `finish-gs` so press conversion cannot drift into two. Before this existed both stages merely *detected* `gs` on PATH and passed the file through unconverted. `to_pdfx` also refuses a press file that lost its text (`_assert_text_kept`: under half the input's Tj/TJ operators, counted in Python in seconds -- Ghostscript's txtwrite took 558 s a file): Ghostscript silently renders every page as a picture when PDF/X-1a meets transparency, which one alpha-channel figure caused for a whole real book. It drops link annotations (`-dPreserveAnnots=false`), which PDF/X forbids. `GS_TIMEOUT_S` = 2400 (press 430 s, proof up to 1258 s under contention, on 805 pages). `render_pages` rasterizes pages to grayscale PNG bytes (byte-stable), for the nightly raster-diff and the agents' `crop` tool. |
| `publisher_prepress/margins.py` | `inside_margins` / `measure_inside_margins` / `required_inside_margin` (W6): the bound-edge margin each page actually prints with, read from poppler's `pdftotext -bbox` word boxes against the trim box. Also owns `PDFTOTEXT_TIMEOUT_S`. |
| `publisher_prepress/spacing.py` | `scan_spacing` / `measure_spacing` (§2.1): hyphen stacks and rivers from `pdftotext -bbox-layout` word boxes, lines regrouped by baseline because poppler cuts a printed line at a wide gap. Returns `{"unmeasured": why}` without poppler's pdftotext (xpdf's has no `-bbox-layout`) — preflight warns, never passes, on that. |
| `publisher_prepress/fontvault.py` | House faces: **GFS Didot** (OFL, default), **Minion Pro**, **PN Katsoulidis** (commercial: PRINT_PDF only, supplied via `PUBLISHER_FONT_DIRS`, never committed). `font_faces(families)` resolves files (name ID 1, RIBBI only) for `paginate`, which pins them with `@font-face`, embeds full fonts, and FAILS (INFRA) on a family not installed -- no silent substitution. `font_files(families)` gives the same files keyed by (family, style), for `paginate-typst` (copies them into a pinned `--font-path`) and `epub` (embeds the ones licensed `EPUB_EMBED`). `fontset_hash` is the cache-key salt over their bytes. `validate_font_use`, `FontLicenseViolation`. `design-compile` refuses to emit a spec referencing a font whose `allowedUses` do not cover the target output — enforced in the domain layer, not the UI. |
| `tests/test_preflight.py`, `tests/test_geometry.py`, `tests/test_ghostscript.py`, `tests/test_fontvault.py`, `tests/test_profiles.py` | `test_ghostscript.py` specifically guards against a false "press-ready" claim. |

### `cover/` — art without prose contamination
| File | What it does |
|---|---|
| `publisher_cover/__init__.py` | Package surface. |
| `publisher_cover/brief.py` | `ArtBrief`, `SourceRef`, `render_prompt`, `dialect_for_model`. Two tiers on purpose: the **brief** is semantic (one cached, human-editable LLM call; free text confined to `concept`/`subject`); the **prompt** is a deterministic render of brief × model dialect, versioned like a stage — so adding a model costs zero extra LLM calls. Enums mirror `schemas/cover/art-brief.schema.json`. |
| `publisher_cover/art_policy.py` | `load_catalogue`, `capability_index`, `resolve_tier_panel`. The dispatch unit is **(model_id, provider_slug)**, never a bare model id — capability varies by provider. `provider.allow_fallbacks` is always false: a silent failover returns different pixels under an unchanged cache key. |
| `publisher_cover/model_catalogue.yaml` | Pinned model catalogue (data). |
| `publisher_cover/art_policy_tiers.yaml` | Tiered dispatch panels (data). |
| `publisher_cover/sync_catalogue.py` | Scheduled job that refreshes the catalogue from OpenRouter into pinned YAML — review the diff as a PR. **Model discovery must never be a request-time lookup**; that would make the effective model a runtime choice while `model_id` in the cache key stays constant. Run: `python -m publisher_cover.sync_catalogue`. |
| `publisher_cover/image_gen_port.py` | `ImageGenPort`, `ImageGenRequest`, `OpenRouterImageGenAdapter`, `FakeImageGenAdapter`. Calls `POST /api/v1/images`, not `chat/completions`. Reads `media_type` from the response rather than assuming PNG. |
| `publisher_cover/judge.py` | Deterministic gates first (thumbnail legibility is pure arithmetic and the highest-value check in the feature), vision panel second, ranking only. Gate functions take pre-computed raster metrics, so this package needs no image library. |
| `tests/test_brief.py`, `tests/test_art_policy.py`, `tests/test_image_gen_port.py`, `tests/test_judge.py` | `test_art_policy.py` runs against the real pinned catalogue. |

### Secondary outputs
| File | What it does |
|---|---|
| `epub/publisher_epub/__init__.py` | EPUB 3 **packager**: `EPUB3Writer(sections, metadata=, media=)` takes content documents already rendered by `stages/rendering.py`'s `ast_to_epub_sections` — it renders nothing itself (its old private renderer lost 24% of a real book). Refuses ill-formed XHTML, unsupplied or non-core images (`EPUBError`); stored-first mimetype, fixed zip timestamps (same book → same bytes). `spine_text(path)` reads a package back in reading order minus generated note calls — the `epub` stage's integrity check. Gate: EPUBCheck (clean on the real book, 5.4.0) **and** ACE by DAISY. **W10:** passes DAISY ACE 1.4.6 (CI-gated: no serious/critical findings) -- the OPF `<package>` carries `xml:lang`, the metadata an `schema:accessibilitySummary`, the nav `role="doc-toc"`. |
| `idml/publisher_idml/__init__.py` | IDML writer — a ZIP of XML (stories, spreads, master spreads, styles, resources), generatable without InDesign. Gate: opens clean in InDesign, Affinity, Scribus. |
| `idml/publisher_idml/scribus_check.py` | `scribus_opens(idml)`: opens the package in headless Scribus as an independent reader. A dev check (Scribus is not in the worker image); callers skip without it, and a pass is evidence, not proof, of what InDesign will do. |
| `onix/publisher_onix/__init__.py` | ONIX 3.0 metadata XML for vendors, retailers, libraries. |
| `idml/tests/test_outputs.py` | Covers the secondary-output writers. |

### `alttext/` and `agents/`
| File | What it does |
|---|---|
| `alttext/publisher_alttext/__init__.py` | Alt-text generation for figures. It lives in its own service so the no-prose invariant stays absolute elsewhere — but note it has **no schema of its own**: the approved free-text field is `altText` in `schemas/ast/ast.schema.json` (maxLength 2048). |
| `alttext/publisher_alttext/doctor.py` | Manuscript Doctor: pre-ingest advisory analysis over typescript HTML. Advisory text only — it cannot change a build. |
| `agents/publisher_agents/__init__.py` | Re-exports the runtime types and the three agents. |
| `agents/publisher_agents/runtime.py` | `AgentRuntime` (W5: an injected `AgentProvider`, a real tool loop -- calls dispatched through the role's `ToolSurface`, answer checked against the caller's schema, turns/tokens/cost enforced per turn; `bound` artifacts injected by the runtime, never chosen by the model), `AgentRole`, `AgentCall`, `AgentResult`, `TaskBudget`, `ToolRegistry`, `ToolSpec`, `ToolImage` (a tool result the model sees as an image). Model arguments are filtered to a tool's declared parameters, so a bound one cannot be overridden. `crop` renders a page or a pt region of the bound press PDF at `CROP_DPI`. **The agent action space is the override log + DesignSpec patches only — never the AST, the PDF, or the preflight verdict.** Every action is attributable and reversible (`actor="agent:compositor@v7"`). Agents run at gate boundaries, never inside deterministic stages. |
| `agents/publisher_agents/structure_wrangler.py` | Reviews `structure-propose`'s proposals (W5) with `query_nodes`; answers a `keep` list enumerating only the ids it was given, so it can drop or reorder, never add or edit. Called by `structure-propose` when the `api_key` root input is present. Gate: human review UI. |
| `agents/publisher_agents/openrouter.py` | `OpenRouterAgentProvider` -- chat/completions with tools, strict answer schema, the route's provider/reasoning pins; HTTP and reply guard are `publisher_structure`'s `OpenRouterProvider.chat`. |
| `agents/publisher_agents/compositor.py` | `verify(findings, press_pdf)` (W11): crops each page preflight warned on from the bound press PDF and answers one closed verdict per finding — confirmed, not-a-defect, needs-human; its answer schema enumerates the finding ids it was given. Called by the `layout-review` stage. DesignSpec patches (AGENT_DESIGN.md §1.2's full loop) are not built: they need an accept path and a per-build re-render. |
| `agents/publisher_agents/preflight_explainer.py` | Explains preflight findings in natural language. Read-only, so no gate needed. |
| `agents/tests/test_agents.py` | Runtime + tool-surface tests. |

## Rules that bite

- **No prose into closed-enum schemas.** `tools/lint_schemas.py` fails CI on free-text fields
  — but read its actual scope before relying on it: `STRUCTURE_ROUTE_SCHEMAS` is a one-entry
  list (`schemas/classification/classification.schema.json`), and `ALLOWLIST` is a set of
  provenance *field names* (`sourceRef`, `schema`, `modelId`, `promptVersion`, …). There is no
  alttext entry — alt-text is "excepted" only because the lint never looks outside classification.
- **No LLM output in a deterministic stage.** It is frozen into a CAS artifact first.
- **Declare cross-package deps** in the service's own `pyproject.toml` (U3).
- **Model slugs are pinned, never aliased.** See `platform/routing/policy.yaml`.

## Related

`stages/` (who calls these) · `schemas/` (the contracts they produce) · `profiles/` (what
preflight measures against) · `docs/LLM_STRATEGY.md` · `docs/AGENT_DESIGN.md` ·
`docs/COVER_DESIGN.md` · `docs/BUILD_PLAN.md` §3.10–§3.18.
