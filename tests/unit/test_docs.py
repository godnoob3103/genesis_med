import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

REQUIRED_SECTIONS: dict[str, tuple[str, ...]] = {
    "README.md": (
        "## 1. Windows Setup",
        "## 2. Windows Holdout Isolation Provisioning (Administrator)",
        "## 3. Ordinary Tests & Code Checks",
        "## 4. Local Web Demo",
        "## 5. Bounded Smoke Gate",
        "## 6. Full Benchmark & Custodian Scoring",
        "## 7. Real GEO Cross-Cohort Reproduction",
    ),
    "docs/AGENT_CARD.md": (
        "## System Role",
        "## Hard No",
        "## Tag a Human",
        "## Self-Authored Usage Sources",
        "## Known Weaknesses",
    ),
    "docs/V1_V2.md": ("## V1", "## V2"),
    "docs/PROCESS.md": ("## 1.", "## 2."),
    "docs/FAILURE_ANALYSIS.md": ("## 1.", "## 6."),
    "docs/STATUS.md": ("## Verified Working", "## Explicitly Unrun"),
}


def validate_documentation_pack(repo_root: Path) -> dict[str, str]:
    """Validate required Task 25 documentation files, headings, and unrun disclosures."""
    texts: dict[str, str] = {}
    for rel, headings in REQUIRED_SECTIONS.items():
        path = repo_root / rel
        assert path.is_file(), f"Missing required documentation file: {rel}"
        content = path.read_text(encoding="utf-8")
        assert content.strip(), f"Empty documentation file: {rel}"
        for heading in headings:
            assert heading in content, f"Missing heading '{heading}' in {rel}"
        texts[rel] = content

    hard_no_match = re.search(
        r"(?ms)^## Hard No\s+(.*?)(?=^## |\Z)", texts["docs/AGENT_CARD.md"]
    )
    assert hard_no_match is not None and hard_no_match.group(1).strip(), (
        "AGENT_CARD.md ## Hard No section must be present and non-empty"
    )
    hard_no_lower = hard_no_match.group(1).lower()
    for token in ("diagnose", "prescribe", "ehr"):
        assert token in hard_no_lower, f"Missing '{token}' in ## Hard No"

    for honest_file in ("README.md", "docs/STATUS.md"):
        upper = texts[honest_file].upper()
        assert "UNRUN" in upper, f"Expected explicit UNRUN disclosure in {honest_file}"
    for missing_artifact in ("User Study", "Video", "Submission Report"):
        assert missing_artifact.lower() in texts["docs/STATUS.md"].lower(), (
            f"Missing '{missing_artifact}' status disclosure in docs/STATUS.md"
        )
    return texts


def test_required_documentation_files_headings_and_links() -> None:
    texts = validate_documentation_pack(ROOT)
    readme = texts["README.md"]
    for link in re.findall(r"\[[^\]]+\]\(([^)#]+)\)", readme):
        if link.startswith(("http://", "https://")):
            continue
        assert (ROOT / link).exists(), f"Broken README link: {link}"


def test_deleting_hard_no_section_fails_documentation_check(tmp_path: Path) -> None:
    for rel in REQUIRED_SECTIONS:
        dst = tmp_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, dst)

    card_path = tmp_path / "docs/AGENT_CARD.md"
    stripped = re.sub(
        r"(?ms)^## Hard No\s+.*?(?=^## |\Z)", "", card_path.read_text(encoding="utf-8")
    )
    card_path.write_text(stripped, encoding="utf-8")

    with pytest.raises(AssertionError, match="Hard No"):
        validate_documentation_pack(tmp_path)


def test_readme_commands_resolve_and_help_exits_zero() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    modules = sorted(set(re.findall(r"python\s+-m\s+([A-Za-z0-9_.]+)", readme)))
    assert modules, "Expected Python CLI modules in README.md"
    for module in modules:
        assert importlib.util.find_spec(module) is not None, f"Missing Python module: {module}"
        proc = subprocess.run(
            [sys.executable, "-B", "-m", module, "--help"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert proc.returncode == 0, f"{module} --help failed: {proc.stderr}"

    scripts = sorted(set(re.findall(r"scripts[\\/]([A-Za-z0-9_.-]+\.ps1)", readme)))
    assert scripts, "Expected PowerShell scripts in README.md"
    help_flag_by_script = {
        "check.ps1": "-Help",
        "run_smoke_gate.ps1": "-Help",
        "run_scoring.ps1": "-Help",
        "run_benchmark.ps1": "--help",
    }
    for name in scripts:
        script_path = ROOT / "scripts" / name
        assert script_path.is_file(), f"Missing README script: scripts/{name}"
        if name in help_flag_by_script:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(script_path),
                    help_flag_by_script[name],
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            assert proc.returncode == 0, f"scripts/{name} help failed: {proc.stderr}"
