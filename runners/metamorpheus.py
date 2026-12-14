"""MetaMorpheus runner.

Runs inside the smithchemwisc/metamorpheus docker image (pulled by setup.nf).
That image's ENTRYPOINT is already `dotnet /MetaMorpheus/CMD.dll`, so the
docker command only needs the usual CMD.dll arguments appended.

Supported search_params keys:
  fdr_psm (→ QValueThreshold), match_between_runs (→ MatchBetweenRuns),
  normalize (→ Normalize), precursor_mass_tolerance_ppm,
  fragment_mass_tolerance_ppm, missed_cleavages, min_peptide_length,
  max_peptide_length, fixed_mods, variable_mods, max_mods_per_peptide,
  min_charge, max_charge
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from .base import DDA, ENZYME_MAP, MOD_REGISTRY, BaseRunner, infer_condition

# MetaMorpheus mod category + name pairs for the ListOfMods fields
_MM_MOD_CATEGORY_FIXED    = "Common Fixed"
_MM_MOD_CATEGORY_VARIABLE = "Common Variable"

# Newer MetaMorpheus builds (e.g. smithchemwisc/metamorpheus:latest at
# 1.0.0+ce01ed5a) embed mzLib's protease list in Proteomics.dll and ship no
# ProteolyticDigestion/proteases.tsv, so the custom row can't be appended.
# That embedded list already has the proline-restricted variants, under new
# names (verified in the image: "trypsin|P" = K[P]|,R[P]|,
# "chymotrypsin|P" = F[P]|,W[P]|,Y[P]|,L[P]|).
_MM_EMBEDDED_PROTEASE_NAMES = {
    "trypsin (don't cleave before proline)":      "trypsin|P",
    "chymotrypsin (don't cleave before proline)": "chymotrypsin|P",
}

_VERSION_LINE_RE = re.compile(r"^MetaMorpheus: version .*$", re.MULTILINE)
_mm_release_version_cache: dict[str, str | None] = {}


def _mm_release_version(image: str) -> str | None:
    """The real build the given image was compiled from.

    GlobalVariables.SetMetaMorpheusVersion() prints "Not a release version."
    whenever the assembly's AssemblyVersion is the unstamped default
    (1.0.0.0) -- true for this image, since it isn't built via the official
    tagged-release pipeline. `CMD.dll --version` separately reports an
    informational version that does carry the git commit it was built from
    (e.g. "1.0.0+<sha>"), which is what we substitute in its place. Cached
    per image since it never changes across jobs in a run.
    """
    if image not in _mm_release_version_cache:
        version = None
        try:
            r = subprocess.run(
                ["docker", "run", "--rm", image, "--version"],
                capture_output=True, text=True, timeout=60, check=False,
            )
            m = re.search(r"^CMD\s+(\S+)", r.stdout, re.MULTILINE)
            version = m.group(1) if m else None
        except (subprocess.SubprocessError, OSError):
            pass
        _mm_release_version_cache[image] = version
    return _mm_release_version_cache[image]


def _mm_mods_string(mod_names: list[str], registry_key: str, category: str) -> str:
    """Build the tab-separated mods string MetaMorpheus expects.

    Format: "Category<TAB>ModName<TAB><TAB>Category<TAB>ModName..."
    """
    parts = []
    for name in mod_names:
        if name in MOD_REGISTRY and registry_key in MOD_REGISTRY[name]:
            parts.append(f"{category}\t{MOD_REGISTRY[name][registry_key]}")
    return "\t\t".join(parts)


class MetaMorpheusRunner(BaseRunner):
    SUPPORTED_ACQUISITIONS = (DDA,)

    @property
    def tool_name(self) -> str:
        return "metamorpheus"

    def preflight_check(self) -> list[str]:
        errors = super().preflight_check()
        errors += self.docker_preflight()
        return errors

    def map_params(self) -> dict:
        sp = self.search_params
        enzyme_key  = sp.get("enzyme", "trypsin")
        enzyme_info = ENZYME_MAP.get(enzyme_key, ENZYME_MAP["trypsin"])

        fixed_mods = _mm_mods_string(
            sp.get("fixed_mods", []), "metamorpheus_fixed", _MM_MOD_CATEGORY_FIXED
        )
        var_mods = _mm_mods_string(
            sp.get("variable_mods", []), "metamorpheus_variable", _MM_MOD_CATEGORY_VARIABLE
        )

        return {
            "enzyme":             enzyme_info["metamorpheus"],
            "missed_cleavages":   sp.get("missed_cleavages", 2),
            "min_peptide_length": sp.get("min_peptide_length", 7),
            "max_peptide_length": sp.get("max_peptide_length", 30),
            "precursor_tol_ppm":  sp.get("precursor_mass_tolerance_ppm", 20),
            "fragment_tol_ppm":   sp.get("fragment_mass_tolerance_ppm", 20),
            "fixed_mods":         fixed_mods,
            "var_mods":           var_mods,
            "max_mods":           sp.get("max_mods_per_peptide", 3),
            "fdr":                sp.get("fdr_psm", 0.01),
            "mbr":                sp.get("match_between_runs", False),
            "min_charge":         sp.get("min_charge", 1),
            "max_charge":         sp.get("max_charge", 4),
            "threads":            self.global_cfg.get("threads_per_job", 16),
        }

    def _write_search_task(
        self, output_dir: Path, normalize: bool, embedded_proteases: bool = False
    ) -> Path:
        p = self.map_params()
        if embedded_proteases:
            p["enzyme"] = _MM_EMBEDDED_PROTEASE_NAMES.get(p["enzyme"], p["enzyme"])

        # MetaMorpheus has no automatic mass calibration inside the search task
        # (calibration is a separate task type), so tolerance 0 = "automatic"
        # falls back to its own defaults: omit the line and MetaMorpheus fills it in.
        tol_lines = "\n".join(
            line for line, is_auto in (
                (f'ProductMassTolerance = "±{p["fragment_tol_ppm"]:.4f} PPM"', self.auto_tolerance("fragment")),
                (f'PrecursorMassTolerance = "±{p["precursor_tol_ppm"]:.4f} PPM"', self.auto_tolerance("precursor")),
            ) if not is_auto
        )
        # QuantifyPpmTol drives the quantification window, not the search; keep the
        # runner default there rather than dropping it.
        quantify_ppm_tol = 20.0 if self.auto_tolerance("precursor") else float(p["precursor_tol_ppm"])

        toml_content = f"""\
TaskType = "Search"

[SearchParameters]
DoParsimony = true
NoOneHitWonders = false
ModPeptidesAreDifferent = false
Normalize = {str(normalize).lower()}
QuantifyPpmTol = {quantify_ppm_tol}
MatchBetweenRuns = {str(p['mbr']).lower()}
DoLabelFreeQuantification = true
WriteMzId = true
WritePepXml = false
WriteDecoys = true
WriteContaminants = true
MassDiffAcceptorType = "OneMM"
WritePrunedDatabase = false
KeepAllUniprotMods = true
DoLocalizationAnalysis = true
DoHistogramAnalysis = false
SearchTarget = true
DecoyType = "Reverse"
MaxFragmentSize = 30000.0
SearchType = "Classic"

[CommonParameters]
MaxThreadsToUsePerFile = {p['threads']}
ListOfModsFixed = "{p['fixed_mods']}"
ListOfModsVariable = "{p['var_mods']}"
DoPrecursorDeconvolution = true
UseProvidedPrecursorInfo = false
TotalPartitions = 1
{tol_lines}
QValueThreshold = {p['fdr']}
PepQValueThreshold = 1.0
ReportAllAmbiguity = true
TrimMs1Peaks = false
TrimMsMsPeaks = true

[CommonParameters.PrecursorDeconvolutionParameters]
DeconvolutionType = "ClassicDeconvolution"
MinAssumedChargeState = {p['min_charge']}
MaxAssumedChargeState = {p['max_charge']}
Polarity = "Positive"
AverageResidueModel = "Averagine"

[CommonParameters.ProductDeconvolutionParameters]
DeconvolutionType = "ClassicDeconvolution"
MinAssumedChargeState = {p['min_charge']}
MaxAssumedChargeState = {p['max_charge']}
Polarity = "Positive"
AverageResidueModel = "Averagine"

[CommonParameters.DigestionParams]
MaxMissedCleavages = {p['missed_cleavages']}
MinPeptideLength = {p['min_peptide_length']}
MaxPeptideLength = {p['max_peptide_length']}
MaxModificationIsoforms = 1024
MaxModsForPeptide = {p['max_mods']}
Protease = "{p['enzyme']}"
SearchModeType = "Full"
FragmentationTerminus = "Both"
"""
        task_path = output_dir / "SearchTask.toml"
        task_path.write_text(toml_content)
        return task_path

    def _mm_settings_dir(self) -> Path:
        # ponytail: -u <host uid> can't write the image's baked-in /MetaMorpheus
        # dir (settings.toml, CustomAminoAcids, ...) at startup. --mmsettings
        # points MetaMorpheus at a writable dir instead. MetaMorpheus normally
        # self-populates it (copies the built-in Data/Mods/etc.) on first use,
        # but only if the dir doesn't already exist -- and Docker would create
        # an empty one as root on first mount. So seed it ourselves, once,
        # as our own uid; shared across runs so it only happens once total.
        d = Path(self.global_cfg["output_dir"]) / ".metamorpheus_data"
        if not (d / "Data" / "Crosslinkers.tsv").exists():
            d.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                [
                    "docker", "run", "--rm", "-u", f"{os.getuid()}:{os.getgid()}",
                    "--entrypoint", "sh",
                    "-v", f"{d}:{d}",
                    self.docker_image(),
                    "-c", f"cp -r /MetaMorpheus/. {d}/",
                ],
                check=True,
            )
        self._ensure_custom_trypsin_protease(d)
        self._ensure_thermo_licence_accepted(d)
        return d

    def _ensure_thermo_licence_accepted(self, mm_settings_dir: Path) -> None:
        # ponytail: for .raw inputs, MetaMorpheus otherwise blocks on an
        # interactive Thermo RawFileReader licence prompt on stdin -- which a
        # Nextflow-launched subprocess has no reliable way to answer. Writing
        # its own settings.toml with the accepted flag skips the prompt
        # entirely (verified empirically), no piped "y" needed.
        settings_toml = mm_settings_dir / "settings.toml"
        if not settings_toml.exists():
            settings_toml.write_text(
                "WriteExcelCompatibleTSVs = false\n"
                "UserHasAgreedToThermoRawFileReaderLicence = true\n"
            )

    def _ensure_custom_trypsin_protease(self, mm_settings_dir: Path) -> None:
        # ponytail: this MetaMorpheus build's built-in "trypsin" cuts before
        # proline too (no restriction) -- there's no restricted variant
        # shipped under any name. Append one directly to its own (old,
        # 10-column) proteases.tsv format, verified empirically against the
        # running image. Idempotent: skipped once the row is present.
        proteases_tsv = mm_settings_dir / "ProteolyticDigestion" / "proteases.tsv"
        if not proteases_tsv.exists():
            return  # embedded protease list: see _MM_EMBEDDED_PROTEASE_NAMES
        name = "trypsin (don't cleave before proline)"
        content = proteases_tsv.read_text()
        if name in content:
            return
        row = f'{name}\t"K[P]|,R[P]|"\t\t\tfull\tMS:1001313\tTrypsin\t(?<=[KR])(?!P)\t\t\n'
        proteases_tsv.write_text(content.rstrip("\n") + "\n" + row)

    def _docker_host_dirs(self) -> list[str]:
        return sorted(set(super()._docker_host_dirs()) | {str(self._mm_settings_dir())})

    def post_run_hook(
        self, input_files: list[Path], output_dir: Path, success: bool, error_msg: str
    ) -> tuple[bool, str]:
        self.remove_staged_inputs(output_dir)
        if success:
            version = _mm_release_version(self.docker_image())
            if version:
                for results_txt in output_dir.rglob("results.txt"):
                    text = results_txt.read_text()
                    patched = _VERSION_LINE_RE.sub(f"MetaMorpheus: version {version}", text, count=1)
                    if patched != text:
                        results_txt.write_text(patched)
        return success, error_msg

    def _write_experimental_design(self, input_files: list[Path]) -> bool:
        """Write MetaMorpheus's ExperimentalDesign.tsv next to the (staged) spectra files.

        Required for label-free normalization (search_params.normalize=true);
        without it MetaMorpheus silently skips quantification entirely, so
        AllQuantifiedPeaks.tsv never gets written at all. Condition is parsed
        from the "Condition_X" filename convention shared by every dataset in
        this pipeline (see infer_condition). Each file is treated as its own
        biological replicate within its condition, since nothing in these
        filenames reliably distinguishes true biological vs. technical
        replicates beyond that.

        Returns False (caller should fall back to Normalize=false) if any
        file's condition can't be determined.
        """
        conditions = [infer_condition(f.name) for f in input_files]
        if any(c is None for c in conditions):
            return False

        counters: dict[str, int] = {}
        rows = ["FileName\tCondition\tBiorep\tFraction\tTechrep"]
        for f, cond in zip(input_files, conditions):
            counters[cond] = counters.get(cond, 0) + 1
            rows.append(f"{f.name}\t{cond}\t{counters[cond]}\t1\t1")

        design_path = input_files[0].parent / "ExperimentalDesign.tsv"
        design_path.write_text("\n".join(rows) + "\n")
        return True

    def build_command(self, input_files: list[Path], fasta: Path, output_dir: Path) -> list[str]:
        # ExperimentalDesign.tsv must sit next to the spectra files; stage links
        # in the output folder so the dataset folder is never written to.
        if input_files:
            input_files = self.stage_inputs(input_files, output_dir)
        wants_normalize = self.search_params.get("normalize", True)
        normalize = wants_normalize and (
            not input_files or self._write_experimental_design(input_files)
        )
        mm_settings_dir = self._mm_settings_dir()
        embedded_proteases = not (mm_settings_dir / "ProteolyticDigestion" / "proteases.tsv").exists()
        task_path = self._write_search_task(
            output_dir, normalize=normalize, embedded_proteases=embedded_proteases
        )
        cmd = self.docker_run_prefix(self.docker_image())
        cmd += [
            "-t", str(task_path),
            "-d", str(fasta),
            "-s", *[str(f) for f in input_files],
            "-o", str(output_dir),
            "--mmsettings", str(mm_settings_dir),
        ]
        return cmd
