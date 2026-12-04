"""ProteoBench-side helper. Runs in the Python environment where `proteobench` is installed.

The orchestrator calls it as a subprocess, so ProteoRunners and ProteoBench keep separate
environments. It never takes a GitHub token: modules are created with ``token=None`` and
nothing here can open a pull request.

    python pb_helper.py plan  --out plan.json [--module ID ...] [--no-releases]
    python pb_helper.py check --module ID --format "DIA-NN" --results DIR --out check.json [--expect JSON]
"""

from __future__ import annotations

import argparse
import contextlib
import inspect
import json
import pathlib
import sys
import warnings
from collections import defaultdict

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from mapping import UPLOAD_FILES, parse_tolerance_ppm  # noqa: E402  (stdlib-only module)

N_BASELINES = 3
# Headline metrics per module family, and which direction is worse (for the plausibility warning).
METRICS = {
    "quant": (("nr_feature", "lower"), ("median_abs_epsilon_global", "higher")),
    "entrapment": (("nr_id_features", "lower"), ("combined_FDP", "higher"), ("paired_FDP", "higher"),
                   ("lower_bound_FDP", "higher")),
}
METRIC_COLS = tuple(sorted({c for family in METRICS.values() for c, _ in family}))


def _family(module_id: str) -> str:
    return "entrapment" if module_id.startswith("entrapment_") else "quant"


def _jsonable(v):
    try:
        import numpy as np

        if isinstance(v, np.generic):
            return v.item()
    except ImportError:
        pass
    if isinstance(v, float) and v != v:  # NaN
        return None
    return v


def _module_class(module_id: str):
    from proteobench.utils.server_io import MODULE_CLASSES

    for cls in MODULE_CLASSES.values():
        if getattr(cls, "module_id", None) == module_id:
            return cls
    raise SystemExit(f"unknown module id {module_id}")


def _params_json(module_id: str) -> str:
    import proteobench

    base = pathlib.Path(proteobench.__file__).parent / "io" / "params" / "json"
    if module_id.startswith("entrapment_"):
        return str(base / "Entrapment" / "entrapment_DIA_ion.json")
    if "_DDA_ion" in module_id:
        return str(base / "Quant" / "quant_lfq_DDA_ion.json")
    if "_DIA_ion" in module_id:
        return str(base / "Quant" / "quant_lfq_DIA_ion.json")
    raise SystemExit(f"no parameter JSON known for {module_id}")


# --------------------------------------------------------------------------- plan


def cmd_plan(args) -> None:
    from proteobench.recommend import _param_labels, module_label, recommend, shuffle, supported_tools
    from proteobench.recommend.__main__ import _load_all
    from proteobench.recommend.releases import fetch_release_versions

    warnings.simplefilter("ignore")
    with contextlib.redirect_stdout(sys.stderr):  # the GitHub loader prints clone progress
        data = _load_all()
    modules = args.module or list(data)
    tools = {t for m in modules for t in supported_tools(m)}
    releases = {} if args.no_releases else fetch_release_versions(tools)
    param_keys = set(_param_labels())

    recs = []
    for module_id in modules:
        recs += recommend(data.get(module_id), module_id, all_modules=data, release_versions=releases)
    recs = shuffle(recs, seed=0)  # deterministic order; the orchestrator sorts by weight anyway

    for r in recs:
        r["module_label"] = module_label(r["module_id"])
        df = data.get(r["module_id"])
        r["baselines"], r["versions_here"] = [], []
        if df is None or "software_name" not in df or not r.get("tool"):
            continue
        same = df[df["software_name"] == r["tool"]]
        if "software_version" in same:
            r["versions_here"] = sorted({str(v) for v in same["software_version"].dropna()})
        for _, row in same.tail(N_BASELINES).iloc[::-1].iterrows():  # newest last in the repo
            r["baselines"].append(
                {
                    "id": _jsonable(row.get("id")),
                    "software_version": _jsonable(row.get("software_version")),
                    "params": {k: _jsonable(row[k]) for k in param_keys if k in row.index},
                    "metrics": {k: _jsonable(row[k]) for k in METRIC_COLS if k in row.index},
                }
            )
    out = {"releases": {k: list(v) for k, v in releases.items()}, "recommendations": recs}
    pathlib.Path(args.out).write_text(json.dumps(out, indent=2, default=str))
    print(f"{len(recs)} suggestions written to {args.out}", file=sys.stderr)


# --------------------------------------------------------------------------- check


def _find(results: pathlib.Path, globs: list[str]) -> list[str]:
    for g in globs:
        hits = sorted(p for p in results.glob(g) if p.is_file())
        if hits:
            return [str(hits[0])]
    return []


def _same_value(param: str, expected, got) -> bool:
    if "tolerance" in param:
        a, b = parse_tolerance_ppm(expected), parse_tolerance_ppm(got)
        return a is not None and b is not None and abs(a - b) < 1e-6
    try:
        return abs(float(expected) - float(got)) < 1e-9
    except (TypeError, ValueError):
        return str(expected).strip().lower() == str(got).strip().lower()


def cmd_check(args) -> None:
    import pandas as pd

    warnings.simplefilter("ignore")
    report = {"ok": False, "problems": [], "warnings": [], "files": {}}
    results = pathlib.Path(args.results)
    spec = UPLOAD_FILES.get(args.format)
    if spec is None:
        report["problems"].append(f"no upload-file rule for format {args.format!r}")
        return _write(args.out, report)

    for role in ("datapoint", "params", "secondary"):
        if role in spec:
            report["files"][role] = _find(results, spec[role])
    if args.format == "MetaMorpheus":  # two params files: settings TOML + version summary
        report["files"]["params"] = [f for g in spec["params"] for f in _find(results, [g])]
    if not report["files"].get("datapoint"):
        report["problems"].append(f"no datapoint file ({' or '.join(spec['datapoint'])}) under {results}")
    if not report["files"].get("params"):
        report["problems"].append(f"no parameter file ({' or '.join(spec['params'])}) under {results}")
    if report["problems"]:
        return _write(args.out, report)

    cls = _module_class(args.module)
    module = cls(token=None)  # no token: this process cannot submit anything

    # 1. Parameters, exactly as the web app's upload tab reads them.
    try:
        kwargs = {"json_file": _params_json(args.module)} if "json_file" in inspect.signature(
            module.load_params_file
        ).parameters else {}
        params = module.load_params_file(report["files"]["params"], args.format, **kwargs)
        parsed = {k: _jsonable(v) for k, v in vars(params).items()}
        report["params_parsed"] = parsed
    except Exception as e:  # noqa: BLE001 - any parser failure is a finding, not a crash
        report["problems"].append(f"ProteoBench could not parse the parameter file: {e!r}")
        return _write(args.out, report)

    expect = json.loads(args.expect) if args.expect else {}
    for key, value in expect.items():
        got = parsed.get(key)
        if got is None:
            report["warnings"].append(f"parameter {key} is not in the parsed parameters, so the change is unverified")
        elif not _same_value(key, value, got):
            report["problems"].append(f"{key}: the job asked for {value!r} but the tool reports {got!r}")

    # 2. Benchmark, as the upload tab does, against the public datapoints.
    with contextlib.redirect_stdout(sys.stderr):
        all_dp = module.obtain_all_data_points(all_datapoints=None)
    user_input = defaultdict(lambda: "", {k: v for k, v in parsed.items() if v not in (None, "")})
    user_input["comments_for_plotting"] = "autopilot local check"
    accepted = inspect.signature(module.benchmarking).parameters
    bench_kwargs = {}
    if report["files"].get("secondary") and "input_file_secondary" in accepted:
        bench_kwargs["input_file_secondary"] = report["files"]["secondary"][0]
    try:
        _, dps, _ = module.benchmarking(
            report["files"]["datapoint"][0], args.format, user_input, all_dp.copy(), **bench_kwargs
        )
    except Exception as e:  # noqa: BLE001
        report["problems"].append(f"ProteoBench could not benchmark the result file: {e!r}")
        return _write(args.out, report)

    if "old_new" in dps and not (dps["old_new"] == "new").any():
        report["problems"].append("an identical result (same intermediate hash) is already in ProteoBench")
        return _write(args.out, report)

    if hasattr(module, "filter_data_point"):
        flat = module.filter_data_point(dps.copy())
        dps = flat if isinstance(flat, pd.DataFrame) else dps
    row = dps[dps["old_new"] == "new"].iloc[0] if "old_new" in dps else dps.iloc[-1]
    report["datapoint"] = {
        k: _jsonable(row.get(k))
        for k in ("id", "intermediate_hash", "software_version", "reported_fdr_parsed_from_input", *METRIC_COLS)
        if k in row
    }

    # 3. Plausibility against earlier submissions of the same tool in this module.
    is_old = dps["old_new"] == "old" if "old_new" in dps else dps.index != dps.index[-1]
    old = dps[is_old & (dps["software_name"] == parsed.get("software_name"))]
    cmp = {"same_tool_submissions": int(len(old))}
    for col, worse_if in METRICS[_family(args.module)]:
        if col in old and col in row and pd.notna(row[col]):
            ref = pd.to_numeric(old[col], errors="coerce").median()
            if pd.notna(ref) and ref:
                ratio = float(row[col]) / float(ref)
                cmp[col] = {"this_run": _jsonable(row[col]), "median_same_tool": float(ref), "ratio": round(ratio, 3)}
                if (worse_if == "lower" and ratio < 0.5) or (worse_if == "higher" and ratio > 2.0):
                    report["warnings"].append(
                        f"{col} is {ratio:.2f}x the median of earlier {parsed.get('software_name')} runs here; "
                        "check that the job ran on the right files with sensible settings"
                    )
    if _family(args.module) == "entrapment":
        reported = pd.to_numeric(pd.Series([row.get("reported_fdr_parsed_from_input")]), errors="coerce").iloc[0]
        fdp = pd.to_numeric(pd.Series([row.get("combined_FDP")]), errors="coerce").iloc[0]
        if pd.notna(reported) and pd.notna(fdp) and reported > 0 and fdp > 2 * reported:
            report["warnings"].append(
                f"combined FDP {fdp:.3f} is more than twice the reported FDR {reported:.3f}: the tool's FDR "
                "control looks optimistic on this run (a finding worth reporting, not necessarily a mistake)"
            )
    report["comparison"] = cmp
    report["ok"] = not report["problems"]
    _write(args.out, report)


def _write(path, report) -> None:
    pathlib.Path(path).write_text(json.dumps(report, indent=2, default=str))


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    pp = sub.add_parser("plan")
    pp.add_argument("--out", required=True)
    pp.add_argument("--module", action="append")
    pp.add_argument("--no-releases", action="store_true")
    pc = sub.add_parser("check")
    pc.add_argument("--module", required=True)
    pc.add_argument("--format", required=True, help="ProteoBench input format, e.g. 'DIA-NN'")
    pc.add_argument("--results", required=True, help="the job's output folder")
    pc.add_argument("--out", required=True)
    pc.add_argument("--expect", help="JSON {proteobench_param: value} the run should report")
    args = p.parse_args(argv)
    {"plan": cmd_plan, "check": cmd_check}[args.cmd](args)


if __name__ == "__main__":
    main()
