"""Fresh, nonproduction inputs; no shipped cohort or oracle bytes are read."""

from pathlib import Path
from typing import Literal

from genesis_med.data_audit.synthetic import (
    CohortData,
    CohortRecipe,
    CorpusConfig,
    TaskSnapshot,
    cohort_files,
    generate_cohort,
    seal_cohort,
)
from genesis_med.schemas import ArtifactRef, canonical_json

type AuditFault = Literal["none", "labels", "duplicates", "confound", "null"]


def fresh_corpus(root: Path, fault: AuditFault = "none") -> Path:
    """Use a supported dev ID within a distinct root, snapshot, seed and namespace."""
    from hashlib import sha256

    config = CorpusConfig(n_discovery=32, n_holdout=24, n_genes=80)
    effects = (0.0,) * 80 if fault == "null" else (2.0,) * 8 + (-2.0,) * 8 + (0.0,) * 64
    discovery = generate_cohort(CohortRecipe(
        "dev-01", "discovery", 230701, effects, confounded=fault == "confound"), config)
    match fault:
        case "labels":
            records = discovery.enrollment.records
            discovery = discovery.model_copy(update={"enrollment":
                discovery.enrollment.model_copy(update={"records": (
                    records[0].model_copy(update={"phenotype": "asthma"}), *records[1:])})})
        case "duplicates":
            samples = discovery.manifest.samples
            duplicate = samples[1].model_copy(update={"subject_id": samples[0].subject_id})
            manifest = discovery.manifest.model_dump(exclude={"manifest_sha256"})
            manifest["samples"] = (samples[0], duplicate, *samples[2:])
            records = discovery.enrollment.records
            discovery = CohortData.model_validate(discovery.model_dump() | {
                "manifest": manifest, "enrollment": {"records": (
                    records[0], records[1].model_copy(update={"donor_id": samples[0].subject_id}),
                    *records[2:])}})
        case "none" | "confound" | "null":
            pass
    discovery = seal_cohort(discovery)
    validation = generate_cohort(CohortRecipe("dev-01", "validation", 230702, effects), config)
    refs = []
    for directory, cohort in ((root / "data/synthetic/dev/dev-01", discovery),
                              (root / "data/holdout_locked/dev-01", validation)):
        directory.mkdir(parents=True)
        for name, payload in cohort_files(cohort):
            path = directory / name
            path.write_bytes(payload)
            refs.append(ArtifactRef(path=path.relative_to(root).as_posix(),
                                    sha256=sha256(payload).hexdigest()))
    files = tuple(sorted(refs, key=lambda ref: ref.path))
    digest = sha256(canonical_json({"version": "synthetic.v1", "task_id": "dev-01",
                                  "files": [ref.model_dump(mode="json") for ref in files]}))
    snapshot = TaskSnapshot(task_id="dev-01", files=files, snapshot_sha=digest.hexdigest())
    (root / "data/synthetic/dev/dev-01/snapshot.json").write_text(
        snapshot.model_dump_json(), encoding="utf-8")
    config_dir = root / "configs"
    config_dir.mkdir()
    (config_dir / "score.yaml").write_bytes(Path("configs/score.yaml").read_bytes())
    return root
