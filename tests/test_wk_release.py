"""scripts/wk_release in a throwaway repository with a local bare remote and a stub gh (nothing reaches GitHub)."""

import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "wk_release"
ID = ["-c", "user.name=t", "-c", "user.email=t@t"]


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *ID, *args], cwd=repo, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    remote = tmp_path / "gittiischda" / "Zendure-HA.git"
    remote.parent.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    r = tmp_path / "fork"
    comp = r / "custom_components" / "zendure_ha"
    comp.mkdir(parents=True)
    (comp / "manifest.json").write_text(json.dumps({"domain": "zendure_ha", "version": "2.0.0-wk1"}))
    (comp / "__init__.py").write_text("X = 1\n")
    (r / "hacs.json").write_text(json.dumps({"zip_release": True, "filename": "zendure_ha.zip"}))
    (r / ".gitignore").write_text("/dist/\n__pycache__\n")
    (r / "scripts").mkdir()
    shutil.copy(SCRIPT, r / "scripts" / "wk_release")
    git(r, "init", "-q", "-b", "wk/v2")
    git(r, "add", ".")
    git(r, "commit", "-q", "-m", "init")
    git(r, "remote", "add", "fork", str(remote))
    git(r, "push", "-q", "fork", "wk/v2")
    (comp / "__pycache__").mkdir()
    (comp / "__pycache__" / "x.pyc").write_text("compiled")  # untracked: must stay out of the zip
    # stub gh: records its argv instead of talking to GitHub
    stub = tmp_path / "bin"
    stub.mkdir()
    (stub / "gh").write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{tmp_path}/gh_argv"\n')
    (stub / "gh").chmod(0o755)
    return r


def run(repo: Path, *args: str, remote_url: str | None = "default") -> subprocess.CompletedProcess:
    allowed = str(repo.parent / "gittiischda" / "Zendure-HA.git") if remote_url == "default" else remote_url
    env = {**os.environ, "PATH": f"{repo.parent / 'bin'}{os.pathsep}{os.environ['PATH']}", "GIT_AUTHOR_NAME": "t",
           "GIT_ALLOW_PROTOCOL": "file",  # tests never reach GitHub: a github.com fetch fails at once
           **({"WK_REMOTE_URL": allowed} if allowed else {}),
           "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    return subprocess.run(["bash", "scripts/wk_release", *args], cwd=repo, capture_output=True, text=True, check=False, env=env)


def remote_tags(repo: Path) -> str:
    return git(repo, "ls-remote", "--tags", "fork")


def test_dry_run_builds_the_hacs_zip_and_publishes_nothing(repo: Path) -> None:
    p = run(repo, "2.0.0-wk1")
    assert p.returncode == 0, p.stderr
    assert "dry run, nothing published" in p.stdout and "--prerelease --latest=false" in p.stdout
    with zipfile.ZipFile(repo / "dist" / "zendure_ha.zip") as z:
        assert sorted(z.namelist()) == ["__init__.py", "manifest.json"]  # integration files at the root, nothing compiled
        assert json.loads(z.read("manifest.json"))["version"] == "2.0.0-wk1"
    assert git(repo, "tag", "-l") == "" and remote_tags(repo) == ""
    assert not (repo.parent / "gh_argv").exists()
    notes = (repo / "dist" / "release-notes.md").read_text()
    assert "SHA-256" in notes and "Pre-release" in notes and "wk/v2" in notes


def test_publish_tags_pushes_and_releases_as_a_prerelease(repo: Path) -> None:
    p = run(repo, "2.0.0-wk1", "--publish")
    assert p.returncode == 0, p.stderr
    head = git(repo, "rev-parse", "HEAD").strip()
    assert git(repo, "rev-list", "-n", "1", "2.0.0-wk1").strip() == head
    assert "refs/tags/2.0.0-wk1" in remote_tags(repo)
    argv = (repo.parent / "gh_argv").read_text().splitlines()
    assert argv[:4] == ["release", "create", "2.0.0-wk1", "dist/zendure_ha.zip"]
    assert "--prerelease" in argv and "--latest=false" in argv and "--verify-tag" in argv  # never latest, never an update offer
    assert argv[argv.index("-R") + 1] == "gittiischda/Zendure-HA"


def test_an_unpushed_commit_is_refused(repo: Path) -> None:
    (repo / "custom_components" / "zendure_ha" / "__init__.py").write_text("X = 2\n")
    git(repo, "commit", "-qam", "not reviewed")
    p = run(repo, "2.0.0-wk1", "--publish")
    assert p.returncode == 2 and "not the tip of fork/wk/v2" in p.stderr
    assert remote_tags(repo) == "" and not (repo.parent / "gh_argv").exists()


def test_a_remote_of_another_repository_is_refused(repo: Path) -> None:
    other = repo.parent / "someone" / "Zendure-HA.git"
    other.parent.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", str(other)], check=True)
    git(repo, "remote", "set-url", "fork", str(other))
    p = run(repo, "2.0.0-wk1", "--publish")
    assert p.returncode == 2 and "not the GitHub repository gittiischda/Zendure-HA" in p.stderr


def test_a_local_path_ending_like_the_fork_is_refused_without_the_test_override(repo: Path) -> None:
    # the path ends in gittiischda/Zendure-HA, but it is not GitHub: only the explicit test override accepts it
    p = run(repo, "2.0.0-wk1", "--publish", remote_url=None)
    assert p.returncode == 2 and "not the GitHub repository" in p.stderr
    assert remote_tags(repo) == "" and not (repo.parent / "gh_argv").exists()


@pytest.mark.parametrize("url", ["https://github.com/gittiischda/Zendure-HA.git", "git@github.com:gittiischda/Zendure-HA.git",
                                 "ssh://git@github.com/gittiischda/Zendure-HA.git", "https://github.com/GITTIISCHDA/zendure-ha",
                                 "https://github.com/gittiischda/Zendure-HA.GIT",
                                 "https://github.com/gittiischda/Zendure-HA.git/", "https://github.com/gittiischda/Zendure-HA.git//"])
def test_the_github_urls_of_the_fork_pass_the_remote_check(repo: Path, url: str) -> None:
    git(repo, "remote", "set-url", "fork", url)
    git(repo, "remote", "set-url", "--push", "fork", url)
    p = run(repo, "2.0.0-wk1", remote_url=None)
    assert p.returncode == 2 and "cannot fetch wk/v2" in p.stderr  # past the remote check; the fetch is blocked in tests
    assert "not the GitHub repository" not in p.stderr


@pytest.mark.parametrize("url", ["https://evilgithub.com/gittiischda/Zendure-HA.git", "https://github.com.evil.com/gittiischda/Zendure-HA",
                                 "https://github.com@evil.com/gittiischda/Zendure-HA", "git@evil.com:gittiischda/Zendure-HA.git",
                                 "https://github.com/someone/gittiischda/Zendure-HA"])
def test_a_foreign_host_with_the_right_path_is_refused(repo: Path, url: str) -> None:
    git(repo, "remote", "set-url", "fork", url)
    p = run(repo, "2.0.0-wk1", remote_url=None)
    assert p.returncode == 2 and "not the GitHub repository" in p.stderr


def test_a_push_url_elsewhere_is_refused(repo: Path) -> None:
    # fetch URL is the (test-accepted) fork, but the tag would be pushed somewhere else
    other = repo.parent / "evil" / "Zendure-HA.git"
    other.parent.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", str(other)], check=True)
    git(repo, "remote", "set-url", "--push", "fork", str(other))
    p = run(repo, "2.0.0-wk1", "--publish")
    assert p.returncode == 2 and "push URL" in p.stderr
    assert git(repo, "ls-remote", "--tags", str(other)) == "" and not (repo.parent / "gh_argv").exists()


def test_a_second_push_url_elsewhere_is_refused(repo: Path) -> None:
    # two push URLs: the first is the accepted fork, the second sends the tag elsewhere; the check runs over --all
    other = repo.parent / "evil2" / "Zendure-HA.git"
    other.parent.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", str(other)], check=True)
    git(repo, "remote", "set-url", "--add", "--push", "fork", str(repo.parent / "gittiischda" / "Zendure-HA.git"))
    git(repo, "remote", "set-url", "--add", "--push", "fork", str(other))
    assert len(git(repo, "remote", "get-url", "--push", "--all", "fork").split()) == 2
    p = run(repo, "2.0.0-wk1", "--publish")
    assert p.returncode == 2 and "push URL" in p.stderr
    assert git(repo, "ls-remote", "--tags", str(other)) == "" and not (repo.parent / "gh_argv").exists()


def test_release_yml_does_not_run_on_a_published_release() -> None:
    import yaml  # noqa: PLC0415

    wf = yaml.safe_load((SCRIPT.parents[1] / ".github" / "workflows" / "release.yml").read_text())
    on = wf.get("on", wf.get(True))  # YAML 1.1 reads the bare key on as True
    assert set(on) == {"workflow_dispatch"}, on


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
    git(repo, "push", "-q", "fork", "refs/tags/2.0.0-wk1")
    git(repo, "tag", "-d", "2.0.0-wk1")
    p = run(repo, "2.0.0-wk1")
    assert p.returncode == 2 and "exists on fork" in p.stderr


def test_hacs_json_without_zip_release_is_refused(repo: Path) -> None:
    (repo / "hacs.json").write_text(json.dumps({"zip_release": False, "filename": "zendure_ha.zip"}))
    git(repo, "commit", "-qam", "no zip")
    git(repo, "push", "-q", "fork", "wk/v2")
    p = run(repo, "2.0.0-wk1")
    assert p.returncode == 2 and "zip_release" in p.stderr
