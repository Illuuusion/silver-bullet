"""Docker context policy verified with synthetic files, never private checkout data."""

import ast
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_runtime_has_no_research_imports() -> None:
    for path in (ROOT / "backend/src/app").rglob("*.py"):
        if "dev" in path.parts or path.name == "experimental_creative.py":
            continue
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules = [node.module or "", *[alias.name for alias in node.names]]
            assert all(
                "experimental_creative" not in module
                and module != "evaluation"
                and not module.startswith("evaluation.")
                for module in modules
            ), path.relative_to(ROOT)


def test_context_policies_are_consistent() -> None:
    policy = (ROOT / ".dockerignore").read_text()
    assert (ROOT / "backend/.dockerignore").read_text() == policy
    assert (ROOT / "apps/web/.dockerignore").read_text() == policy


@pytest.mark.parametrize("scope", [".", "backend", "apps/web"])
def test_docker_excludes_synthetic_research_and_credentials(scope: str, tmp_path: Path) -> None:
    if os.environ.get("RUN_DOCKER_PACKAGING") != "1":
        pytest.skip("set RUN_DOCKER_PACKAGING=1 for synthetic Docker context verification")
    context = tmp_path / "context"
    context.mkdir()
    shutil.copyfile(ROOT / scope / ".dockerignore", context / ".dockerignore")
    allowed = (
        "backend/src/app/main.py",
        "backend/src/app/infrastructure/token_vault.py",
        "backend/src/app/infrastructure/fixture_recommendations.py",
        "backend/alembic/versions/0055_reel_recommendations.py",
        "backend/pyproject.toml",
        "backend/uv.lock",
        "apps/web/public/icon.svg",
        "apps/web/app/page.tsx",
        "apps/web/package.json",
        "apps/web/package-lock.json",
    )
    excluded = (
        ".env",
        "backend/.env.production",
        "apps/web/.env.local",
        ".git/config",
        "backend/.venv/private",
        ".idea/private",
        ".aws/credentials",
        "backend/.cache/private",
        "apps/web/node_modules/private",
        "apps/web/.next/private",
        "backend/.demo-media/private.mp4",
        "backend/evaluation/stage19/raw/response.bin",
        "docs/evidence/research.json",
        "backend/src/app/recommendations/experimental_creative.py",
        "backend/src/app/infrastructure/ollama_recommendations.py",
        "backend/tests/test_research.py",
        "private-media/private.mp4",
        "vault/private.json",
        "secrets/private.json",
        "private.pem",
        "db.dump",
    )
    # The same recursive rules must work under every supported context root.
    for relative in (*allowed, *excluded):
        path = context / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic sentinel only")
    (context / "Dockerfile").write_text("FROM scratch\nCOPY . /\n")
    output = tmp_path / "output"
    result = subprocess.run(
        [
            "docker",
            "build",
            "--network=none",
            "--pull=false",
            "--no-cache",
            "--output",
            f"type=local,dest={output}",
            str(context),
        ],
        check=False,
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert all((output / path).is_file() for path in allowed)
    assert all(not (output / path).exists() for path in excluded)
