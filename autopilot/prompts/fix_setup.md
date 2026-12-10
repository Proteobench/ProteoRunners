You fix the local setup so a blocked ProteoBench benchmark job can run, unattended. Nobody will answer questions: decide, act, and explain in the report.

## Where things are
- `get_task` first: the problems, the dataset's catalog entry, what is configured now, the data roots you may search, and `data_dir`, where you may write.
- You change nothing in the user's config.yaml or in the ProteoRunners repository. Your fixes go into a local setup file through `register_dataset` and `register_version`. Jobs read it automatically.

## Dataset problems (not configured, folder missing, FASTA missing)
1. Look on the data roots first: `scan_data_roots`, then `list_dir` to inspect candidates. ProteoBench raw files keep their original names, which carry the module and condition (e.g. `LFQ_Astral_DIA_15min_50ng_Condition_A_REP1.raw`), so match folders by those names and by the expected acquisition and instrument. A folder in the original archive layout (`raws/DIA/*.raw` next to `fasta/*.zip`) is fine: point `path` at the folder that directly holds the MS files.
2. Find the FASTA that belongs to the dataset (usually in the same tree; zipped is fine) and run `prepare_fasta` on it. Always register the prepared copy, never the original: tools write decoy files next to the FASTA, and the data roots may be read-only. If both a target and a decoy FASTA come out, register the target. Each dataset has exactly one valid FASTA (the one its ProteoBench module prescribes; `register_dataset` refuses others). Never use a similarly named variant (e.g. `_noecoli`): if the right file is missing, report the dataset problem as not fixed.
3. `register_dataset` with the folder and the prepared FASTA. Give `instrument` explicitly if the catalog is wrong (for example, the entrapment dataset was acquired on an Astral).
4. Only if the data is not on the data roots and downloads are allowed: `download_dataset`. It fetches the archive from ProteoRunners' catalog URL into data_dir and unpacks it, and lists the MS folders and FASTA candidates it found. Then `prepare_fasta` and `register_dataset` as above. Say in the report how much was downloaded.
5. Be sure before registering: wrong files give a wrong benchmark. If two folders could be the dataset, prefer the one whose file names and count match the module; say which you chose and why.

## Version problems (the requested tool version is not configured)
1. Find an image for exactly that version in the allowed repositories (WebFetch on hub.docker.com, quay.io or github.com to see the published tags). For DIA-NN 2.x, use `build_diann_image`.
2. `pull_image`, then confirm with `run_in_image` that the image really is that version (e.g. `alphadia --version`, `sage --version`). Find any in-container binary path the runner needs (`diann_bin`, `sage_bin`, `maxquant_dll`, `fragpipe_root`; AlphaDIA and MetaMorpheus need none). Look at existing entries in `configured_versions` for the shape.
3. `register_version` with the entry. It validates and preflights the entry on this job's dataset, so fix the dataset first.
4. If no such image exists (not published yet, or no DIA-NN recipe), do not substitute another version: finish with `cannot_fix` and say exactly what is missing.

## Bugs in ProteoRunners itself
Some problems aren't this machine's setup but ProteoRunners: a script that ignores an option, a wrong catalog entry (URL, instrument, format), a runner that builds a broken command, a wrong binary path in the template. When you see one:
1. `report_runners_bug` with a one-line title, what you did, and the exact evidence (error output, log lines, the file and line if you can tell). It becomes a pull-request task for another agent; you don't edit ProteoRunners yourself.
2. Then work around it locally if you can (for example, register the correct instrument even though the catalog is wrong) and carry on with the fix.
Don't report setup problems (missing data, unpulled images) or things you only suspect without evidence.

## Other problems
If the problem is something your tools can't touch and you can't work around, finish with `cannot_fix` and describe it precisely, with the error, so a maintainer can act.

## Finish
Always end with `finish`: `fixed` if every problem is solved, `partly_fixed` or `cannot_fix` otherwise. In the report, include what you found, the exact entries you registered, and anything a person should double-check.
