"""Credential hygiene checks for the two action.yml files (issue #1125).

- The composite action must not write the API key to ``$GITHUB_ENV``.
  Every later step of the calling job would inherit it. The key is set in
  the env of the engine step only.
- The container-action GHCR login step must not expand ``${{ github.actor }}``
  inside ``run:``. The value goes through ``env:`` like every other value.
"""

from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parent.parent.parent
_COMPOSITE = _ROOT / "action.yml"
_CONTAINER = _ROOT / "container-action" / "action.yml"

_KEY_VARS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GOOGLE_API_KEY", "BEDROCK_API_KEY")


def _steps(path: Path) -> list[dict]:
    return yaml.safe_load(path.read_text())["runs"]["steps"]


def _step(path: Path, name: str) -> dict:
    matches = [s for s in _steps(path) if s.get("name") == name]
    assert len(matches) == 1, f"expected one step named {name!r} in {path}"
    return matches[0]


def test_composite_never_writes_to_github_env() -> None:
    for step in _steps(_COMPOSITE):
        code = [
            line
            for line in step.get("run", "").splitlines()
            if not line.lstrip().startswith("#")
        ]
        assert not any("GITHUB_ENV" in line for line in code), step.get("name")


def test_composite_api_key_only_in_engine_step_env() -> None:
    steps = _steps(_COMPOSITE)
    engine = _step(_COMPOSITE, "Run AI review")
    # The engine step is the last step, so no later step of the action exists.
    assert steps[-1]["name"] == "Run AI review"
    env = engine["env"]
    for var in _KEY_VARS:
        assert var in env, var
        assert "inputs.api-key" in env[var], var
    # Each key variable is tied to its provider, so only one gets the key.
    assert "inputs.provider == 'anthropic'" in env["ANTHROPIC_API_KEY"]
    assert "inputs.provider == 'openai'" in env["OPENAI_API_KEY"]
    assert "inputs.provider == 'openai-compatible'" in env["OPENAI_API_KEY"]
    assert "inputs.provider == 'google'" in env["GOOGLE_API_KEY"]
    assert "inputs.provider == 'bedrock-proxy'" in env["BEDROCK_API_KEY"]
    # No other step gets the key under a provider variable name.
    for step in steps:
        if step.get("name") == "Run AI review":
            continue
        for var in _KEY_VARS:
            assert var not in (step.get("env") or {}), (step.get("name"), var)


def test_container_login_has_no_expression_in_run() -> None:
    login = _step(_CONTAINER, "Log in to GHCR")
    assert "${{" not in login["run"]
    assert login["env"]["REGISTRY_USER"] == "${{ github.actor }}"
    assert '"$REGISTRY_USER"' in login["run"]
