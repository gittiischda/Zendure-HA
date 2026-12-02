"""scripts/wk_release: checks and zip layout in a throwaway repository, dry run only (nothing is published)."""

import json
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "wk_release"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "fork"
    comp = r / "custom_components" / "zendure_ha"
    comp.mkdir(parents=True)
    (comp / "manifest.json").write_text(json.dumps({"domain": "zendure_ha", "version": "2.0.0-wk1"}))
    (comp / "__init__.py").write_text("X = 1\n")
    (r / "hacs.json").write_text(json.dumps({"zip_release": True, "filename": "zendure_ha.zip"}))
    (r / ".gitignore").write_text("/dist/\n__pycache__\n")
    (r / "scripts").mkdir()
    shutil.copy(SCRIPT, r / "scripts" / "wk_release")
    git(r, "init", "-q")
    git(r, "-c", "user.name=t", "-c", "user.email=t@t", "add", ".")
    git(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    (comp / "__pycache__").mkdir()
    (comp / "__pycache__" / "x.pyc").write_text("compiled")  # untracked: must stay out of the zip
    return r


def run(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "scripts/wk_release", *args], cwd=repo, capture_output=True, text=True, check=False)


def test_dry_run_builds_the_hacs_zip_and_publishes_nothing(repo: Path) -> None:
    p = run(repo, "2.0.0-wk1")
    assert p.returncode == 0, p.stderr
    assert "dry run, nothing published" in p.stdout and "--prerelease --latest=false" in p.stdout
    with zipfile.ZipFile(repo / "dist" / "zendure_ha.zip") as z:
        names = z.namelist()
        assert sorted(names) == ["__init__.py", "manifest.json"]  # integration files at the root, nothing compiled
        assert json.loads(z.read("manifest.json"))["version"] == "2.0.0-wk1"
    assert git(repo, "tag", "-l") == ""  # no tag in dry run
    notes = (repo / "dist" / "release-notes.md").read_text()
    assert "SHA-256" in notes and "Pre-release" in notes


@pytest.mark.parametrize("version", ["2.0.0", "2.0.0-wk", "v2.0.0-wk1", "2.0-wk1", ""])
def test_bad_version_names_are_refused(repo: Path, version: str) -> None:
    p = run(repo, version)
    assert p.returncode == 2 and "must look like" in p.stderr


def test_manifest_must_already_carry_the_version(repo: Path) -> None:
    p = run(repo, "2.0.0-wk2")
    assert p.returncode == 2 and "bump it in a commit first" in p.stderr
    assert not (repo / "dist" / "zendure_ha.zip").exists()


def test_uncommitted_changes_are_refused(repo: Path) -> None:
    (repo / "custom_components" / "zendure_ha" / "__init__.py").write_text("X = 2\n")
    p = run(repo, "2.0.0-wk1")
    assert p.returncode == 2 and "uncommitted" in p.stderr


def test_existing_tag_is_refused(repo: Path) -> None:
    git(repo, "tag", "2.0.0-wk1")
    p = run(repo, "2.0.0-wk1")
    assert p.returncode == 2 and "exists locally" in p.stderr


def test_hacs_json_without_zip_release_is_refused(repo: Path) -> None:
    (repo / "hacs.json").write_text(json.dumps({"zip_release": False, "filename": "zendure_ha.zip"}))
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "no zip")
    p = run(repo, "2.0.0-wk1")
    assert p.returncode == 2 and "zip_release" in p.stderr
