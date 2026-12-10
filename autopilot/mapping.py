"""Translate ProteoBench recommender suggestions into ProteoRunners job specs.

Everything here is deterministic. The agent only steps in where a suggestion
leaves a real choice open (which value is "higher", a tool flag ProteoRunners
does not model, a free-text field such as variable modifications).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field

# ProteoBench module id -> ProteoRunners dataset name. Matched on the download
# URL in the module docs (docs/modules/**) and nextflow/datasets_catalog.yaml.
MODULE_TO_DATASET = {
    "quant_lfq_DDA_ion_QExactive": "HYE_DDA_Orbitrap",
    "quant_lfq_DDA_ion_Astral": "HYE_DDA_Astral",
    "quant_lfq_DIA_ion_Astral": "HYE_Astral",
    "quant_lfq_DIA_ion_lowinput": "HYE_Astral_Single_Cell",
    "quant_lfq_DIA_ion_Astral_lowinput": "HYE_Astral_lowinput",
    "quant_lfq_DIA_ion_timsTOF_lowinput": "HYE_timsTOF_lowinput",
    "quant_lfq_DIA_ion_AIF": "HYE_AIF",
    "quant_lfq_DIA_ion_diaPASEF": "HYE_diaPASEF",
    "quant_lfq_DIA_ion_plasma": "PYE_diaPASEF",
    "entrapment_DIA_ion_Astral": "Entrapment_DIA",
    # No ProteoRunners dataset yet: quant_lfq_DIA_ion_ZenoTOF, quant_lfq_DDA_peptidoform, denovo_DDA_HCD.
}

# ProteoRunners dataset -> stem of the FASTA its ProteoBench module prescribes (FASTA links in
# docs/modules/**; the plasma module also uses the HYE FASTA). register_dataset refuses any other.
DATASET_FASTA = {
    **{d: "ProteoBenchFASTA_MixedSpecies_HYE" for d in (
        "HYE_DDA_Orbitrap", "HYE_DDA_Astral", "HYE_Astral", "HYE_Astral_lowinput", "HYE_timsTOF_lowinput",
        "HYE_AIF", "HYE_diaPASEF", "PYE_diaPASEF")},
    "HYE_Astral_Single_Cell": "ProteoBenchFASTA_MixedSpecies_HY",
    "Entrapment_DIA": "ProteoBenchFASTA_Entrapment_Human_with_contaminants_entrapment_pep",
}

# ProteoBench software_name -> ProteoRunners runner key.
TOOL_TO_RUNNER = {
    "DIA-NN": "diann",
    "AlphaDIA": "alphadia",
    "Sage": "sage",
    "MaxQuant": "maxquant",
    "FragPipe": "fragpipe",
    "FragPipe (DIA-NN quant)": "fragpipe",
    "MetaMorpheus": "metamorpheus",
}

# What ProteoBench reads on upload, per ProteoBench input format. The first
# matching glob wins; order matters (DIA-NN 2.x writes parquet, 1.x tsv).
# Mirrors [upload_info] in proteobench/io/parsing/io_parse_settings and
# KEEP_BASENAMES in nextflow/filter_outputs.py.
UPLOAD_FILES = {
    "DIA-NN": {"datapoint": ["**/report.parquet", "**/report.tsv"], "params": ["**/report.log.txt"]},
    "AlphaDIA": {
        "datapoint": ["**/precursors.parquet", "**/precursors.tsv"],
        "secondary": ["**/precursor.matrix.tsv"],  # AlphaDIA 1.x only
        "params": ["**/log.txt"],
    },
    "Sage": {"datapoint": ["**/lfq.tsv"], "params": ["**/results.json"]},
    "MaxQuant": {"datapoint": ["**/evidence.txt"], "params": ["**/mqpar.xml"]},
    "FragPipe": {"datapoint": ["**/combined_ion.tsv"], "params": ["**/fragpipe.workflow"]},
    "FragPipe (DIA-NN quant)": {
        "datapoint": ["**/report.parquet", "**/report.tsv"],
        "params": ["**/fragpipe.workflow"],
    },
    "MetaMorpheus": {"datapoint": ["**/AllQuantifiedPeaks.tsv"], "params": ["**/SearchTask.toml", "**/results.txt"]},
}

# ProteoBench parameter key -> ProteoRunners search_params key. Keys not listed
# here have no ProteoRunners equivalent; the agent has to use extra_args
# (a tool-specific flag) or report that the suggestion cannot be run.
PARAM_TO_SEARCH_PARAM = {
    "precursor_mass_tolerance": "precursor_mass_tolerance_ppm",
    "fragment_mass_tolerance": "fragment_mass_tolerance_ppm",
    "allowed_miscleavages": "missed_cleavages",
    "min_peptide_length": "min_peptide_length",
    "max_peptide_length": "max_peptide_length",
    "min_precursor_charge": "min_charge",
    "max_precursor_charge": "max_charge",
    "max_mods": "max_mods_per_peptide",
    "variable_mods": "variable_mods",
    "fixed_mods": "fixed_mods",
    "enable_match_between_runs": "match_between_runs",
    "enzyme": "enzyme",
    "ident_fdr_psm": "fdr_psm",
    "ident_fdr_peptide": "fdr_peptide",
    "ident_fdr_protein": "fdr_protein",
    "abundance_normalization_ions": "normalize",
}
# ProteoBench keeps m/z windows as two scalars, ProteoRunners as one [min, max] pair.
RANGE_PARAMS = {
    "min_precursor_mz": ("precursor_mz_range", 0),
    "max_precursor_mz": ("precursor_mz_range", 1),
    "min_fragment_mz": ("fragment_mz_range", 0),
    "max_fragment_mz": ("fragment_mz_range", 1),
}

DIRECTIONS = {"higher", "lower", "on", "off", "different"}

# ProteoRunners' enzyme names (runners/base.py ENZYME_MAP). Kept here because this module
# must import without ProteoRunners (pb_helper.py runs in the ProteoBench environment).
RUNNER_ENZYMES = ("trypsin", "trypsin/p", "lysc", "gluc", "chymotrypsin", "aspn", "argc", "non-specific", "no-cleave")
_ENZYME_ALIASES = {"lys-c": "lysc", "glu-c": "gluc", "asp-n": "aspn", "arg-c": "argc", "unspecific": "non-specific",
                   "nonspecific": "non-specific", "unspecific cleavage": "non-specific", "no cleavage": "no-cleave"}

_VERSION_PATTERNS = [
    # "{tool} {v} was released after ..." / "{tool} {v} is the newest release ..." /
    # "{tool} {v} has submissions in ..." (see _tool_recs in proteobench/recommend/__init__.py)
    re.compile(r"^(?P<tool>.+?) (?P<v>v?\d+(?:[._]\d+)*)\s+(?:was released|is the newest release|has submissions in)"),
]
_TOL_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*(ppm|da|th|mmu)?", re.IGNORECASE)


@dataclass
class JobSpec:
    """One runnable job derived from one suggestion."""

    rec: dict
    module_id: str
    dataset: str
    tool: str  # ProteoBench software_name
    runner: str  # ProteoRunners tool key
    target_version: str | None = None  # wanted tool version, when the suggestion names one
    search_param: str | None = None  # ProteoRunners key the suggestion is about, if any
    baseline: dict = field(default_factory=dict)  # draft search_params from an existing submission
    notes: list = field(default_factory=list)

    @property
    def key(self) -> str:
        """Stable id for the ledger: the same suggestion always maps to the same key."""
        r = self.rec
        ident = [r.get("kind"), self.module_id, self.tool, r.get("parameter"), r.get("direction"), self.target_version]
        return hashlib.sha1(json.dumps(ident).encode()).hexdigest()[:12]

    def to_dict(self) -> dict:
        d = asdict(self)
        d["key"] = self.key
        return d


def target_version(rec: dict) -> str | None:
    """The version a new_release / new_version suggestion asks for, if it names one."""
    if rec.get("version"):  # once the recommender emits it (see ProteoBench patch)
        return str(rec["version"]).lstrip("vV")
    if rec.get("kind") not in {"new_release", "new_version"}:
        return None
    for pat in _VERSION_PATTERNS:
        m = pat.match(rec.get("text", ""))
        if m and m.group("tool") == rec.get("tool"):
            return m.group("v").lstrip("vV")
    return None


def parse_tolerance_ppm(value) -> float | None:
    """'[-10 ppm, 10 ppm]', '10 ppm', '10.0' -> 10.0. Dalton values -> None (no ppm equivalent)."""
    if value is None:
        return None
    hits = _TOL_RE.findall(str(value))
    if not hits:
        return None
    nums = [(abs(float(n)), (u or "ppm").lower()) for n, u in hits]
    if any(u != "ppm" for _, u in nums):
        return None
    return max(n for n, _ in nums)


def _as_bool(v):
    s = str(v).strip().lower()
    if s in {"true", "1", "yes", "on"}:
        return True
    if s in {"false", "0", "no", "off"}:
        return False
    return None


def _as_number(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return int(f) if f.is_integer() else f


def baseline_search_params(datapoint_params: dict) -> tuple[dict, list[str]]:
    """Translate one existing submission's ProteoBench parameters into ProteoRunners search_params.

    Returns the params it could translate and a list of notes about what it could not,
    so the agent knows where the job will differ from the submission it copies.
    """
    out: dict = {}
    notes: list[str] = []
    for pb_key, value in datapoint_params.items():
        if value is None or str(value).strip().lower() in {"", "nan", "none"}:
            continue
        if pb_key in RANGE_PARAMS:
            sp_key, idx = RANGE_PARAMS[pb_key]
            num = _as_number(value)
            if num is not None:
                out.setdefault(sp_key, [None, None])[idx] = float(num)
            continue
        sp_key = PARAM_TO_SEARCH_PARAM.get(pb_key)
        if sp_key is None:
            continue
        if sp_key.endswith("_tolerance_ppm"):
            ppm = parse_tolerance_ppm(value)
            if ppm is None:
                notes.append(f"{pb_key}={value!r} is not in ppm; left at the ProteoRunners default.")
            else:
                out[sp_key] = ppm
        elif sp_key == "match_between_runs":
            b = _as_bool(value)
            if b is not None:
                out[sp_key] = b
        elif sp_key == "enzyme":
            name = str(value).strip().lower()
            name = _ENZYME_ALIASES.get(name, name)
            if name in RUNNER_ENZYMES:
                out[sp_key] = name
            else:
                notes.append(f"enzyme={value!r} is not one of ProteoRunners' enzymes {RUNNER_ENZYMES}; pick the closest.")
        elif sp_key in {"variable_mods", "fixed_mods"}:
            # Free text in tool-specific spelling: the agent maps it to ProteoRunners' vocabulary.
            notes.append(f"{pb_key}={value!r} needs translating to ProteoRunners' vocabulary by hand.")
        elif sp_key == "normalize":
            b = _as_bool(value)
            if b is not None:
                out[sp_key] = b
        else:
            num = _as_number(value)
            if num is not None:
                out[sp_key] = num
    for rng in ("precursor_mz_range", "fragment_mz_range"):
        if rng in out and None in out[rng]:
            notes.append(f"Only one bound of {rng} was known; dropped it.")
            del out[rng]
    return out, notes


def to_job(rec: dict, available_runners: set[str], baselines: list[dict] | None = None) -> tuple[JobSpec | None, str]:
    """Map one suggestion to a JobSpec, or return (None, reason) when it is not runnable here."""
    module_id, tool = rec.get("module_id"), rec.get("tool")
    if rec.get("kind") not in {"missing_tool", "thin_tool", "new_release", "new_version", "vary_parameter"}:
        return None, f"unknown suggestion kind {rec.get('kind')!r}"
    if module_id not in MODULE_TO_DATASET:
        return None, f"no ProteoRunners dataset for module {module_id}"
    if tool not in TOOL_TO_RUNNER:
        return None, f"no ProteoRunners runner for {tool}"
    runner = TOOL_TO_RUNNER[tool]
    if runner not in available_runners:
        return None, (f"{runner} is not in selection.runners, or has no '{runner}' section under tools: in your "
                      "ProteoRunners config.yaml")
    if rec.get("direction") and rec["direction"] not in DIRECTIONS:
        return None, f"unknown direction {rec['direction']!r}"

    spec = JobSpec(
        rec=rec,
        module_id=module_id,
        dataset=MODULE_TO_DATASET[module_id],
        tool=tool,
        runner=runner,
        target_version=target_version(rec),
    )
    param = rec.get("parameter")
    if param:
        if param in PARAM_TO_SEARCH_PARAM:
            spec.search_param = PARAM_TO_SEARCH_PARAM[param]
        elif param in RANGE_PARAMS:
            spec.search_param = RANGE_PARAMS[param][0]
        else:
            spec.notes.append(
                f"ProteoRunners does not model {param!r}; it can only be changed through extra_args "
                f"with a {tool} flag, if {tool} has one."
            )
    if baselines:
        params, notes = baseline_search_params(baselines[0].get("params", {}))
        spec.baseline = params
        spec.notes += notes
    return spec, ""
