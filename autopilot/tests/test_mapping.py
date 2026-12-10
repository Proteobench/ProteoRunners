"""Mapping from recommender suggestions to ProteoRunners jobs.

sample_recs.json was produced by proteobench.recommend.recommend() on small synthetic
datapoint tables, so the texts are the recommender's real wording.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mapping import (  # noqa: E402
    MODULE_TO_DATASET,
    baseline_search_params,
    parse_tolerance_ppm,
    target_version,
    to_job,
)

RECS = json.loads((Path(__file__).parent / "sample_recs.json").read_text())
ALL_RUNNERS = {"diann", "alphadia", "sage", "maxquant", "fragpipe", "metamorpheus"}


def test_every_suggestion_maps_or_says_why():
    for rec in RECS:
        spec, why = to_job(rec, ALL_RUNNERS)
        assert (spec is None) == bool(why), rec


def test_commercial_tools_are_skipped():
    for rec in RECS:
        if rec["tool"] in {"Spectronaut", "PEAKS", "MSAID"}:
            spec, why = to_job(rec, ALL_RUNNERS)
            assert spec is None and "no ProteoRunners runner" in why


def test_disabled_runner_is_skipped():
    rec = next(r for r in RECS if r["tool"] == "DIA-NN")
    spec, why = to_job(rec, {"sage"})
    assert spec is None and "selection.runners" in why


@pytest.mark.parametrize(
    "fragment, version",
    [
        ("DIA-NN 2.0.2 was released after 1.9.2", "2.0.2"),
        ("DIA-NN 2.3.2 is the newest release, but", "2.3.2"),
        ("AlphaDIA 2.0.1 is the newest release, but", "2.0.1"),
    ],
)
def test_target_version_from_recommender_text(fragment, version):
    rec = next(r for r in RECS if r["kind"] == "new_release" and r["text"].startswith(fragment))
    assert target_version(rec) == version


def test_target_version_prefers_explicit_field():
    assert target_version({"kind": "new_release", "tool": "Sage", "text": "", "version": "v0.15.0"}) == "0.15.0"


def test_only_one_version_has_no_target():
    rec = next(r for r in RECS if r["kind"] == "new_version")
    assert target_version(rec) is None


def test_vary_parameter_maps_to_search_param():
    rec = next(r for r in RECS if r["kind"] == "vary_parameter" and r["parameter"] == "fragment_mass_tolerance")
    spec, _ = to_job(rec, ALL_RUNNERS)
    assert spec.search_param == "fragment_mass_tolerance_ppm"
    assert spec.dataset == MODULE_TO_DATASET[rec["module_id"]]


def test_unmodelled_parameter_is_noted():
    rec = {"kind": "vary_parameter", "module_id": "quant_lfq_DIA_ion_Astral", "tool": "DIA-NN",
           "parameter": "scan_window", "direction": "higher", "text": "", "weight": 1}
    spec, _ = to_job(rec, ALL_RUNNERS)
    assert spec.search_param is None and any("extra_args" in n for n in spec.notes)


@pytest.mark.parametrize(
    "value, ppm",
    [("[-10 ppm, 10 ppm]", 10.0), ("20 ppm", 20.0), ("15", 15.0), ("0.02 Da", None), (None, None), ("[-5ppm,5ppm]", 5.0)],
)
def test_parse_tolerance(value, ppm):
    assert parse_tolerance_ppm(value) == ppm


def test_baseline_translation():
    params, notes = baseline_search_params({
        "fragment_mass_tolerance": "[-15 ppm, 15 ppm]",
        "precursor_mass_tolerance": "0.5 Da",
        "allowed_miscleavages": 2.0,
        "enable_match_between_runs": "True",
        "min_precursor_mz": 380, "max_precursor_mz": 980,
        "min_fragment_mz": 150,
        "variable_mods": "Oxidation (M)",
        "semi_enzymatic": False,
        "enzyme": "Trypsin/P",
    })
    assert params == {
        "fragment_mass_tolerance_ppm": 15.0,
        "missed_cleavages": 2,
        "match_between_runs": True,
        "precursor_mz_range": [380.0, 980.0],
        "enzyme": "trypsin/p",
    }
    assert any("0.5 Da" in n for n in notes)
    assert any("variable_mods" in n for n in notes)
    assert any("fragment_mz_range" in n for n in notes)


def test_key_is_stable_and_distinct():
    keys = [to_job(r, ALL_RUNNERS)[0].key for r in RECS if to_job(r, ALL_RUNNERS)[0]]
    again = [to_job(r, ALL_RUNNERS)[0].key for r in RECS if to_job(r, ALL_RUNNERS)[0]]
    assert keys == again
    idents = {(r["kind"], r["module_id"], r["tool"], r["parameter"], r["direction"], target_version(r))
              for r in RECS if to_job(r, ALL_RUNNERS)[0]}
    assert len(set(keys)) == len(idents)


def test_enzyme_translation():
    assert baseline_search_params({"enzyme": "no-cleave"})[0] == {"enzyme": "no-cleave"}
    assert baseline_search_params({"enzyme": "Lys-C"})[0] == {"enzyme": "lysc"}
    params, notes = baseline_search_params({"enzyme": "Trypsin (semi)"})
    assert params == {} and "closest" in notes[0]
