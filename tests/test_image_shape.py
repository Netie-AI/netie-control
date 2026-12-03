"""The Control image runs as the NAS uid, bakes no env or keys, and CI cannot publish it.

Static checks on Dockerfile, .dockerignore and the image-smoke job. The live proof
(build, uid, healthy, hardened run) is the image-smoke CI job; this file keeps its
shape from drifting. Shape copied from Cortex tests/packaging/test_image_runtime.py.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "Dockerfile"
DOCKERIGNORE = ROOT / ".dockerignore"
CI = ROOT / ".github" / "workflows" / "ci.yml"

REQUIRED_IGNORES = (
    ".git",
    ".github",
    ".venv",
    "**/__pycache__",
    "**/*.pyc",
    "**/.pytest_cache",
    "**/.ruff_cache",
    "dist",
    "build",
    "**/*.egg-info",
    ".env",
    ".env.*",
    "**/.env*",
    "**/*.pem",
    "**/*.key",
    "secrets",
    "tests",
    "docs",
    "_desk_probe.py",
    "netie_control/_imprint.json",
)


def _instructions() -> list[str]:
    """Dockerfile instructions with backslash continuations joined, comments dropped."""
    out: list[str] = []
    buf = ""
    for raw in DOCKERFILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not buf and (not line or line.startswith("#")):
            continue
        if line.endswith("\\"):
            buf += line[:-1] + " "
            continue
        out.append(buf + line)
        buf = ""
    if buf:
        out.append(buf)
    return out


def _starting(word: str) -> list[str]:
    return [i for i in _instructions() if i.split(maxsplit=1)[0].upper() == word]


def test_image_is_multi_stage_uid_1200() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "AS build" in text and "AS runtime" in text
    base = [a for a in _starting("ARG") if a.startswith("ARG BASE_IMAGE=")]
    assert len(base) == 1 and "@sha256:" in base[0], base
    froms = _starting("FROM")
    assert froms == ["FROM ${BASE_IMAGE} AS build", "FROM ${BASE_IMAGE} AS runtime"], froms
    assert "ARG APP_UID=1200" in text
    assert "ARG APP_GID=1200" in text
    assert _starting("USER") == ["USER ${APP_UID}:${APP_GID}"]


def test_healthcheck_hits_healthz_and_plane_4() -> None:
    checks = _starting("HEALTHCHECK")
    assert len(checks) == 1, checks
    assert "127.0.0.1:8040/healthz" in checks[0]
    assert "plane" in checks[0]
    assert "curl" not in DOCKERFILE.read_text(encoding="utf-8")


def test_image_bakes_no_env_or_keys() -> None:
    for line in _starting("COPY") + _starting("ADD"):
        for bad in (".env", "secrets", ".pem", ".key"):
            assert bad not in line, line
    for line in _starting("ENV"):
        upper = line.upper()
        for bad in ("KEY", "TOKEN", "SECRET", "PASSWORD"):
            assert bad not in upper, line
        assert not re.search(r"NETIE_\w*_URL", upper), line


def test_dockerignore_excludes_secrets_and_git() -> None:
    lines = DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
    for needle in REQUIRED_IGNORES:
        assert needle in lines, needle


def _job(workflow: str, name: str) -> str:
    lines = workflow.splitlines()
    start = next(i for i, line in enumerate(lines) if line == f"  {name}:")
    end = len(lines)
    for j in range(start + 1, len(lines)):
        line = lines[j]
        if (
            line.startswith("  ")
            and not line.startswith("   ")
            and line.endswith(":")
            and not line.startswith("  #")
        ):
            end = j
            break
    return "\n".join(lines[start:end])


def test_image_smoke_job_cannot_publish() -> None:
    workflow = CI.read_text(encoding="utf-8")
    smoke = _job(workflow, "image-smoke")
    assert "needs: [lint-test, wheel]" in smoke
    assert "contents: read" in smoke
    assert '!= "1200"' in smoke
    assert "Health.Status" in smoke
    assert "-p 127.0.0.1:18040:8040" in smoke
    assert "--read-only --tmpfs /tmp --cap-drop ALL" in smoke
    assert "no-new-privileges" in smoke
    assert "if: always()" in smoke
    assert "docker push" not in smoke
    assert "docker login" not in smoke
    assert "packages: write" not in smoke
    # Any -p must bind loopback; a bare host port would face the network.
    for m in re.finditer(r"-p\s+(\S+)", smoke):
        assert m.group(1).startswith("127.0.0.1:"), m.group(0)
    # Nothing in the whole workflow may publish an image (ticket 1.2 owns that).
    assert "docker push" not in workflow
    assert "packages: write" not in workflow
