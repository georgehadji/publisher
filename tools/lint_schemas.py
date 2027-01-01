#!/usr/bin/env python3
"""
Lint schemas — enforce invariants per BUILD_PLAN.md.

F3.1 (finding 10): No free-text string fields in structure-route schemas.
Only an explicit allowlist of provenance fields is permitted.

Usage: python tools/lint_schemas.py
"""

import json
import sys
from pathlib import Path

# Schemas that sit on a structure route (must have no free-text fields)
STRUCTURE_ROUTE_SCHEMAS = [
    "schemas/classification/classification.schema.json",
    "schemas/layout-review/layout-review.schema.json",   # the Compositor's verdicts
]

# Allowlisted field names that may be string-typed in structure-route schemas.
# These are provenance fields that *our code* writes, not the model.
ALLOWLIST = {
    "sourceRef",
    "schema",
    # modelInfo provenance
    "modelId",
    "promptVersion",
    "schemaVersion",
    "cacheHit",
    "costUsd",
    # layout-review/1 proposals (K3): a hash id and a node address copied from the
    # pagemap, both written by layout_review_stage, never by the model.
    "id",
    "docxId",
}


def allows_free_text(schema: dict | bool, root: dict, seen: tuple[str, ...] = ()) -> bool:
    """Whether a value of this schema may be a string nobody listed.

    Each keyword only narrows, so one that rules free text out is enough. An
    empty schema rules out nothing. `seen`: the `$ref`s being followed.
    """
    if isinstance(schema, bool):
        return schema
    if "enum" in schema or "const" in schema:
        return False
    types = schema.get("type", "string")
    if "string" not in ([types] if isinstance(types, str) else types):
        return False
    ref = schema.get("$ref")
    if ref is not None and ref not in seen and not allows_free_text(_resolve(ref, root), root, (*seen, ref)):
        return False
    return (all(allows_free_text(s, root, seen) for s in schema.get("allOf", []))
            and all(any(allows_free_text(s, root, seen) for s in schema[k])
                    for k in ("anyOf", "oneOf") if k in schema))


def _resolve(ref: str, root: dict) -> dict | bool:
    """A `$ref` within the schema. One to another file counts as open: this
    lint does not read that file, so it cannot vouch for it."""
    if not ref.startswith("#"):
        return True
    node = root
    for part in ref[1:].strip("/").split("/") if ref != "#" else []:
        node = node[part.replace("~1", "/").replace("~0", "~")]
    return node


def find_string_fields(schema: dict | bool, path: str = "#", root: dict | None = None) -> list[str]:
    """Every place in a JSON Schema (recursive) where free text may stand."""
    if not isinstance(schema, dict):
        return []
    root = schema if root is None else root
    fields: list[str] = []

    def value(sub: dict | bool, sub_path: str) -> None:
        """A subschema that a value in the document is checked against."""
        if allows_free_text(sub, root):
            fields.append(f"{sub_path} (allows free text)")
        fields.extend(find_string_fields(sub, sub_path, root))

    for name, sub in schema.get("properties", {}).items():
        if name in ALLOWLIST:
            fields.extend(find_string_fields(sub, f"{path}.properties.{name}", root))
        else:
            value(sub, f"{path}.properties.{name}")
    for pattern, sub in schema.get("patternProperties", {}).items():
        value(sub, f"{path}.patternProperties[{pattern}]")
    for i, sub in enumerate(schema.get("prefixItems", [])):
        value(sub, f"{path}.prefixItems[{i}]")
    for keyword in ("items", "contains", "additionalProperties", "propertyNames"):
        if keyword in schema:
            value(schema[keyword], f"{path}.{keyword}")

    # These describe the same value as `schema`, which was judged with them.
    for name, sub in schema.get("$defs", {}).items():
        fields.extend(find_string_fields(sub, f"{path}.$defs.{name}", root))
    for keyword in ("oneOf", "anyOf", "allOf"):
        for i, sub in enumerate(schema.get(keyword, [])):
            fields.extend(find_string_fields(sub, f"{path}.{keyword}[{i}]", root))
    for keyword in ("not", "if", "then", "else"):
        fields.extend(find_string_fields(schema.get(keyword, False), f"{path}.{keyword}", root))

    return fields


def main():
    repo_root = Path(__file__).resolve().parent.parent
    violations: list[str] = []
    
    for rel_path in STRUCTURE_ROUTE_SCHEMAS:
        schema_path = repo_root / rel_path
        if not schema_path.exists():
            violations.append(f"MISSING: {rel_path} (not found)")
            continue
        
        try:
            schema = json.loads(schema_path.read_bytes())
        except json.JSONDecodeError as e:
            violations.append(f"INVALID: {rel_path}: {e}")
            continue
        
        string_fields = find_string_fields(schema)
        for field in string_fields:
            violations.append(f"FREE_TEXT: {rel_path}: {field}")
    
    if violations:
        print(f"Schema lint FAILED: {len(violations)} violation(s)")
        for v in violations:
            print(f"  {v}")
        print()
        print("Note: free-text fields in structure-route schemas are banned by")
        print("BUILD_PLAN.md §3.16. Use services/alttext for text-generating routes.")
        return 1
    else:
        print("Schema lint PASSED — no free-text violations")
        return 0


if __name__ == "__main__":
    sys.exit(main())
