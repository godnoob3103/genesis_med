import hashlib
import platform
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from genesis_med.evidence import EvidenceError
from genesis_med.evidence.store import EvidenceStore
from genesis_med.schemas import canonical_json
from genesis_med.validator.policy import load_output, public_bytes, public_content, public_path


@dataclass(frozen=True, slots=True)
class BundleReceipt:
    path: Path
    sha256: str
    release_sha256: str
    member_count: int


def build_bundle(
    store: EvidenceStore, run_id: str, destination: Path | None = None,
) -> BundleReceipt:
    snapshot = store.snapshot(run_id)
    release = snapshot.release
    if release is None:
        raise EvidenceError("release-missing", run_id)
    digest = hashlib.sha256(canonical_json(snapshot.model_dump(
        mode="json", exclude={"release"}))).hexdigest()
    if digest != release.snapshot_sha256 or release.policy_sha256 != snapshot.run.policy.sha256:
        raise EvidenceError("release-binding-mismatch", run_id)
    root = snapshot.run.workspace.resolve()
    destination = (destination or root / "reproducibility.zip").absolute()
    if not destination.is_relative_to(root) or destination.suffix != ".zip":
        raise EvidenceError("bundle-destination", str(destination))
    destination = public_path(root, destination.relative_to(root).as_posix())
    files = [snapshot.run.policy, *snapshot.run.manifests]
    for tool in snapshot.tools:
        load_output(root, tool)
        files.extend((tool.code, tool.log, tool.output, *tool.resources))
    members = {f"files/{ref.path.replace(chr(92), '/')}": public_bytes(root, ref) for ref in files}
    members["snapshot.json"] = public_content(canonical_json(snapshot.model_dump(mode="json")))
    members["release.json"] = canonical_json(release.model_dump(mode="json"))
    members["plan.json"] = canonical_json(snapshot.run.plan.model_dump(mode="json"))
    members["environment.json"] = canonical_json({"python": platform.python_version(),
        "platform": platform.platform(), "packages": {name: version(name)
            for name in ("genesis-med", "pydantic")}})
    usage = {"input_tokens": sum(t.input_tokens for t in snapshot.tools),
             "output_tokens": sum(t.output_tokens for t in snapshot.tools),
             "total_tokens": sum(t.input_tokens + t.output_tokens for t in snapshot.tools),
             "tool_calls": len(snapshot.tools),
             "elapsed_seconds": sum(t.elapsed_seconds for t in snapshot.tools)}
    members["manifest.json"] = canonical_json({"format": "genesis-med.bundle.v1",
        "run_id": run_id, "namespace": snapshot.run.namespace, "usage": usage,
        "release_sha256": release.decision.release_sha256,
        "snapshot_sha256": release.snapshot_sha256, "policy_sha256": release.policy_sha256,
        "members": [{"path": name, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
                    for name, data in sorted(members.items())]})
    with destination.open("xb") as output:
        try:
            with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
                for name, data in sorted(members.items()):
                    info = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                    info.compress_type, info.external_attr = ZIP_DEFLATED, 0o100644 << 16
                    archive.writestr(info, data)
        except (OSError, ValueError):
            destination.unlink(missing_ok=True)
            raise
    return BundleReceipt(
        path=destination, sha256=hashlib.sha256(destination.read_bytes()).hexdigest(),
        release_sha256=release.decision.release_sha256, member_count=len(members))
