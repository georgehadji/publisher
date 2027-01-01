"""An edited vendor profile or house design must not be answered from the cache."""

import copy

import pytest

import profiles
import stages  # noqa: F401 -- registers every stage
import templates
from publisher_exec import _cache_key_for
from publisher_stages import get_registry

# idml registers only on request, so each test asks for it.
TAKES_A_PROFILE = sorted({d.name for d in get_registry().all() if "profile_name" in d.inputs} | {"idml"})


@pytest.mark.parametrize("name", TAKES_A_PROFILE)
def test_a_profile_edit_changes_the_key(name, monkeypatch):
    stages.import_idml_if_requested(True)
    decl, inputs = get_registry().get(name), {"profile_name": "Generic 6x9"}
    before = _cache_key_for(name, decl, inputs)
    edited = copy.deepcopy(profiles.resolve_profile("Generic 6x9"))
    edited["bleed"]["all"] = 99
    monkeypatch.setattr(profiles, "resolve_profile", lambda _name=None: edited)
    assert _cache_key_for(name, decl, inputs) != before


TAKES_A_DESIGN = sorted({d.name for d in get_registry().all() if "designspec_path" in d.inputs} | {"idml"})


@pytest.mark.parametrize("supplied", [False, True])
@pytest.mark.parametrize("name", TAKES_A_DESIGN)
def test_a_house_design_edit_changes_the_key(name, supplied, tmp_path, monkeypatch):
    """Also with a design supplied: what it leaves out comes from the house design."""
    stages.import_idml_if_requested(True)
    inputs = {}
    if supplied:
        spec = tmp_path / "spec.json"
        spec.write_text('{"schema": "designspec/1", "name": "Mine"}', encoding="utf-8")
        inputs = {"designspec_path": str(spec)}
    decl = get_registry().get(name)
    before = _cache_key_for(name, decl, inputs)
    monkeypatch.setitem(templates.HOUSE_DESIGNSPEC["margins"], "top", 99)
    assert _cache_key_for(name, decl, inputs) != before
