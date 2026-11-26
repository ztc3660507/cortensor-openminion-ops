import os
import subprocess

import pytest

from release_ledger.git_evidence import GitEvidence, git_env
from release_ledger.sample import create_sample


@pytest.fixture(autouse=True)
def isolated_provider_config(monkeypatch):
    for name in list(os.environ):
        if name.startswith("LEDGER_"):
            monkeypatch.delenv(name)


@pytest.fixture
def sample_repo(tmp_path):
    root, base, head = create_sample(tmp_path / "fixture")
    return GitEvidence(root), base, head


@pytest.fixture
def git(sample_repo):
    repo, _, _ = sample_repo

    def execute(*args, input_text=None):
        result = subprocess.run(
            [repo.git, "-C", str(repo.root), "-c", "user.name=Ledger Tests",
             "-c", "user.email=test@example.invalid", "-c", "core.autocrlf=false",
             "-c", "commit.gpgsign=false", *args],
            env=git_env(), input=input_text, capture_output=True, check=True,
            encoding="utf-8", timeout=10,
        )
        return result.stdout.strip()

    return execute
