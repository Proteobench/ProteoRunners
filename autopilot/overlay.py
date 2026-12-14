"""Local setup the fixer agent adds: dataset entries and tool version entries.

Kept in <state_dir>/local_setup.yaml, layered over your ProteoRunners config.yaml at
job time. Your config.yaml is never edited; to make a fix permanent there (for manual
runs too), copy the entry over.

    versions:
      alphadia:
        - {id: "2.7.0", image: "mannlabs/alphadia:2.7.0", enabled: true}
    datasets:
      Entrapment_DIA:
        path: /mnt/thestral/.../raws/DIA
        fasta: /srv/proteobench/autopilot/fasta/Entrapment_DIA/....fasta
        acquisition: DIA
        format: raw
        instrument: Astral
"""

from __future__ import annotations

from pathlib import Path

import yaml


class LocalSetup:
    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict:
        data = (yaml.safe_load(self.path.read_text()) if self.path.exists() else None) or {}
        data.setdefault("versions", {})
        data.setdefault("datasets", {})
        return data

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(yaml.safe_dump(data, sort_keys=False))
        tmp.replace(self.path)

    def add_version(self, runner: str, entry: dict) -> None:
        data = self.load()
        entries = [e for e in data["versions"].get(runner, []) if str(e.get("id")) != str(entry["id"])]
        data["versions"][runner] = entries + [{**entry, "enabled": True}]
        self._save(data)

    def add_dataset(self, name: str, entry: dict) -> None:
        data = self.load()
        data["datasets"][name] = entry
        self._save(data)
