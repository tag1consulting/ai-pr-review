"""Native Python implementation of the eslint analyzer.

Replaces analyzers/run-eslint.sh. Resolves the eslint binary from $PATH
only, and converts ESLint's JSON output to Finding instances.

Trust boundary (GHSA-8f3w-g3p7-w3vj): eslint never loads a config from the
pull request tree. An eslint config file can be a JavaScript module, and
eslint runs it. The config comes from the base ref only, and only in a data
form (`.eslintrc.json`, `.eslintrc.yaml`, `.eslintrc.yml`, `.eslintrc`, or
the `eslintConfig` key of `package.json`). A JavaScript config form on the
base ref (`eslint.config.*`, `.eslintrc.js`, `.eslintrc.cjs`) is not used,
because it would still run code, and eslint is skipped. The data is checked
against a small allowlist and turned into a flat config that this module
writes itself, in a temp directory outside the workspace. eslint then runs
with `--no-config-lookup` and `-c` set to that file. A config that names
code to load (`extends`, `plugins`, `parser`, `processor`) cannot be used,
and eslint is skipped with one log line.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from pathlib import Path
from typing import Any

import yaml

from ai_pr_review.analyzers._env import tool_env
from ai_pr_review.analyzers.native import _base_config
from ai_pr_review.analyzers.native._cli_runner import run_cli_json_analyzer
from ai_pr_review.analyzers.native._paths import strip_workspace_prefix
from ai_pr_review.findings.models import Finding
from ai_pr_review.manifest import ChangedFiles

logger = logging.getLogger(__name__)

_CONFIDENCE = 90
_SOURCE = "eslint"
_TIMEOUT_SECS = 120

_JS_TS_EXTENSIONS = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"})

# Config forms that are JavaScript. eslint runs them, so they are never used.
_ESLINT_JS_CONFIG_NAMES = (
    "eslint.config.js", "eslint.config.mjs", "eslint.config.cjs",
    "eslint.config.ts", "eslint.config.mts", "eslint.config.cts",
    ".eslintrc.js", ".eslintrc.cjs",
)
# Data config forms, in eslint's own legacy lookup order. package.json comes last.
_ESLINT_DATA_CONFIG_NAMES = (".eslintrc.yaml", ".eslintrc.yml", ".eslintrc.json", ".eslintrc")

# Keys that name code for eslint to load. A config with one of them is not used.
_CODE_KEYS = frozenset({"extends", "plugins", "parser", "processor"})
# Keys that are kept. `env` and `root` are accepted and not applied.
_TOP_KEYS = frozenset({"rules", "globals", "parserOptions", "ignorePatterns", "overrides", "env", "root"})
_OVERRIDE_KEYS = frozenset({"files", "excludedFiles", "rules", "globals", "parserOptions", "env"})
_SEVERITIES = frozenset({0, 1, 2, "off", "warn", "error"})
_GLOBAL_VALUES = {
    True: "writable", "writable": "writable", "writeable": "writable",
    False: "readonly", "readonly": "readonly", "readable": "readonly", "off": "off",
}


class _Unusable(ValueError):
    """The base-ref eslint config cannot be used safely."""


def _find_eslint_bin() -> list[str] | None:
    """Return the eslint command as a list, or None if not found.

    Deliberately resolves only via $PATH (shutil.which). The workspace is
    untrusted PR content in the container-action path, so this must never
    resolve a path relative to the working directory — not directly (e.g.
    ./node_modules/.bin/eslint) and not via `npx eslint`, which itself
    checks node_modules/.bin/eslint before consulting the registry and so
    is equally exploitable unless every invocation pins an exact version
    (which would add a network dependency this analyzer doesn't otherwise
    have). A checked-in executable in the analyzed tree would otherwise run
    with the review container's secrets (#738).
    """
    eslint_path = shutil.which("eslint")
    if eslint_path:
        return [eslint_path]
    return None


def _str_list(value: Any, where: str) -> list[str]:
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, list) or not all(isinstance(i, str) and i for i in items):
        raise _Unusable(f"{where} is not a list of strings")
    return list(items)


def _rules(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _Unusable(f"{where} is not a mapping")
    rules: dict[str, Any] = {}
    for name, setting in value.items():
        if not isinstance(name, str) or "/" in name:
            # A plugin rule. No plugin is loaded, so eslint would fail on it.
            continue
        # YAML 1.1 reads an unquoted `off` as False, and PyYAML follows it. A
        # base-ref `.eslintrc.yml` with `no-console: off` then arrives here as
        # False, so it is read back as the severity the author wrote.
        if setting is False:
            setting = "off"
        elif isinstance(setting, list) and setting and setting[0] is False:
            setting = ["off", *setting[1:]]
        level = setting[0] if isinstance(setting, list) and setting else setting
        if isinstance(level, bool) or not isinstance(level, (int, str)) or level not in _SEVERITIES:
            raise _Unusable(f"{where}.{name} has no valid severity")
        rules[name] = setting
    return rules


def _language_options(block: dict[str, Any], where: str) -> dict[str, Any]:
    options: dict[str, Any] = {}
    globals_ = block.get("globals")
    if globals_ is not None:
        if not isinstance(globals_, dict):
            raise _Unusable(f"{where}.globals is not a mapping")
        mapped: dict[str, str] = {}
        for name, value in globals_.items():
            if not isinstance(name, str) or not isinstance(value, (str, bool)) or value not in _GLOBAL_VALUES:
                raise _Unusable(f"{where}.globals.{name} has no valid value")
            mapped[name] = _GLOBAL_VALUES[value]
        options["globals"] = mapped
    parser_options = block.get("parserOptions")
    if parser_options is not None:
        if not isinstance(parser_options, dict):
            raise _Unusable(f"{where}.parserOptions is not a mapping")
        version = parser_options.get("ecmaVersion")
        if isinstance(version, int) and not isinstance(version, bool) or version == "latest":
            options["ecmaVersion"] = version
        source_type = parser_options.get("sourceType")
        if source_type in ("script", "module", "commonjs"):
            options["sourceType"] = source_type
        features = parser_options.get("ecmaFeatures")
        if isinstance(features, dict) and all(isinstance(v, bool) for v in features.values()):
            options["parserOptions"] = {"ecmaFeatures": {str(k): v for k, v in features.items()}}
    return options


def _flat_block(block: dict[str, Any], where: str, allowed: frozenset[str]) -> dict[str, Any]:
    code_keys = sorted(_CODE_KEYS & set(block))
    if code_keys:
        raise _Unusable(f"{where} sets {', '.join(code_keys)}, which loads code")
    unknown = sorted(str(k) for k in set(block) - allowed)
    if unknown:
        raise _Unusable(f"{where} sets {', '.join(unknown)}, which is not supported")
    flat: dict[str, Any] = {}
    if "rules" in block:
        flat["rules"] = _rules(block["rules"], f"{where}.rules")
    options = _language_options(block, where)
    if options:
        flat["languageOptions"] = options
    return flat


def _to_flat_config(legacy: Any) -> list[dict[str, Any]]:
    """Turn the allowlisted subset of a legacy eslint config into a flat config list.

    Raises _Unusable when the config holds anything outside the subset.
    """
    if not isinstance(legacy, dict):
        raise _Unusable("the config is not a mapping")
    flat: list[dict[str, Any]] = []
    if "ignorePatterns" in legacy:
        flat.append({"ignores": _str_list(legacy["ignorePatterns"], "ignorePatterns")})
    flat.append(_flat_block(legacy, "config", _TOP_KEYS))
    overrides = legacy.get("overrides", [])
    if not isinstance(overrides, list):
        raise _Unusable("overrides is not a list")
    for i, override in enumerate(overrides):
        where = f"overrides[{i}]"
        if not isinstance(override, dict) or "files" not in override:
            raise _Unusable(f"{where} has no files")
        block = _flat_block(override, where, _OVERRIDE_KEYS)
        block["files"] = _str_list(override["files"], f"{where}.files")
        if "excludedFiles" in override:
            block["ignores"] = _str_list(override["excludedFiles"], f"{where}.excludedFiles")
        flat.append(block)
    return flat


def _read_base_legacy_config() -> tuple[str, Any] | None:
    """Return (name, parsed data) of the base-ref eslint config, or None when there is none.

    Raises _Unusable when the config on the base ref is a JavaScript form or cannot be parsed.
    """
    for name in _ESLINT_JS_CONFIG_NAMES:
        if _base_config.read_base_file(name) is not None:
            raise _Unusable(f"{name} is JavaScript, which eslint would run")
    for name in _ESLINT_DATA_CONFIG_NAMES:
        text = _base_config.read_base_file(name)
        if text is None:
            continue
        try:
            # YAML 1.2 is close to a superset of JSON, so one parser reads every data form.
            return name, yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise _Unusable(f"{name} could not be parsed: {exc}") from exc
    text = _base_config.read_base_file("package.json")
    if text is not None:
        try:
            package = json.loads(text)
        except ValueError as exc:
            raise _Unusable(f"package.json could not be parsed: {exc}") from exc
        if isinstance(package, dict) and "eslintConfig" in package:
            return "package.json", package["eslintConfig"]
    return None


def _trusted_eslint_config() -> Path | None:
    """Write the trusted flat config built from the base-ref config. None means skip eslint.

    Logs one line that says why when it returns None.
    """
    try:
        found = _read_base_legacy_config()
        if found is None:
            logger.warning("[ai-pr-review] WARNING: no eslint config on the base ref; skipping eslint.")
            return None
        name, legacy = found
        flat = _to_flat_config(legacy)
    except _Unusable as exc:
        logger.warning("[ai-pr-review] WARNING: eslint: the base-ref config cannot be used safely (%s); skipping eslint.", exc)
        return None
    # The module is written here, never read from the repo. The config goes in as a
    # JSON string literal that JSON.parse reads, so no repo text is parsed as code.
    payload = json.dumps(json.dumps(flat, ensure_ascii=True), ensure_ascii=True)
    source = f"// Generated by ai-pr-review from {json.dumps(name)} on the base ref.\nexport default JSON.parse({payload});\n"
    try:
        return _base_config.materialize("eslint", "eslint.config.mjs", source)
    except OSError as exc:
        logger.warning("[ai-pr-review] WARNING: could not write the trusted eslint config: %s; skipping eslint.", exc)
        return None


def _supports_no_warn_ignored(eslint_cmd: list[str]) -> bool:
    """Return True if the eslint binary accepts --no-warn-ignored."""
    try:
        result = subprocess.run(
            [*eslint_cmd, "--no-warn-ignored", "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            env=tool_env(),
        )
        return result.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def _run_eslint(changed_files: ChangedFiles, diff_file: Path) -> list[Finding]:
    """Run eslint on changed JS/TS files and return Finding instances."""
    target_files = [
        f for f in changed_files.js_ts
        if Path(f).suffix in _JS_TS_EXTENSIONS and Path(f).is_file()
    ]
    if not target_files:
        return []

    eslint_cmd = _find_eslint_bin()
    if eslint_cmd is None:
        logger.warning(
            "[ai-pr-review] WARNING: eslint not found on PATH; skipping."
        )
        return []

    config_path = _trusted_eslint_config()
    if config_path is None:
        return []

    extra_flags: list[str] = []
    if _supports_no_warn_ignored(eslint_cmd):
        extra_flags.append("--no-warn-ignored")

    return run_cli_json_analyzer(
        tool="eslint",
        command=[
            *eslint_cmd, "--no-config-lookup", "-c", str(config_path),
            "--format", "json", *extra_flags, "--", *target_files,
        ],
        timeout_secs=_TIMEOUT_SECS,
        # eslint 8 reads `-c` as a legacy config unless flat config is turned on.
        env=tool_env(extra={"ESLINT_USE_FLAT_CONFIG": "true"}),
        # eslint's own exit codes: 0 = clean, 1 = lint issues found (not
        # fatal), 2 = fatal error (broken config or missing plugin). The
        # runner's default success set ({0, 1}) already treats 2 as failure;
        # this hook only swaps in eslint's more specific message for it.
        on_bad_returncode=_eslint_bad_returncode,
        extract_items=_eslint_items,
        build_finding=_eslint_finding,
    )


def _eslint_bad_returncode(result: subprocess.CompletedProcess[str]) -> None:
    logger.warning(
        "[ai-pr-review] WARNING: eslint exited with fatal error (exit 2); "
        "broken config or missing plugin. stderr: %s",
        result.stderr[:200],
    )


def _eslint_items(data: Any) -> list[tuple[str, dict[str, Any]]] | None:
    if not isinstance(data, list):
        logger.warning("[ai-pr-review] WARNING: eslint produced unexpected output structure; skipping.")
        return None

    items: list[tuple[str, dict[str, Any]]] = []
    for file_entry in data:
        if not isinstance(file_entry, dict):
            continue
        file_path = file_entry.get("filePath") or ""
        rel_path = strip_workspace_prefix(file_path)
        messages = file_entry.get("messages") or []
        if not isinstance(messages, list):
            continue
        for msg in messages:
            if isinstance(msg, dict):
                items.append((rel_path, msg))
    return items


# ESLint rules that only report formatting. The plugin prefixes cover the stylistic and
# prettier plugins. Rules that find defects (no-eval, no-undef, security/*) are not listed.
_STYLE_RULES = frozenset({
    "indent", "semi", "semi-spacing", "quotes", "quote-props", "comma-dangle", "comma-spacing",
    "comma-style", "eol-last", "no-trailing-spaces", "no-multiple-empty-lines", "no-multi-spaces",
    "no-extra-semi", "space-before-blocks", "space-before-function-paren", "space-infix-ops",
    "space-in-parens", "space-unary-ops", "keyword-spacing", "brace-style", "object-curly-spacing",
    "array-bracket-spacing", "key-spacing", "padded-blocks", "arrow-spacing", "func-call-spacing",
    "linebreak-style", "operator-linebreak", "spaced-comment", "max-len", "block-spacing",
    "computed-property-spacing", "template-curly-spacing", "wrap-iife", "dot-location",
})
_STYLE_RULE_PREFIXES = ("@stylistic/", "prettier/")


def _is_style_rule(rule_id: str) -> bool:
    return rule_id in _STYLE_RULES or rule_id.startswith(_STYLE_RULE_PREFIXES)


def _eslint_finding(item: tuple[str, dict[str, Any]]) -> Finding | None:
    rel_path, msg = item
    rule_id = msg.get("ruleId")
    if not rule_id:
        return None
    message = msg.get("message") or ""
    severity_code = msg.get("severity") or 1
    line = msg.get("line") or 1
    severity = "High" if severity_code == 2 else "Medium"
    remediation = f"See https://eslint.org/docs/rules/{rule_id}"

    return Finding(
        severity=severity,  # type: ignore[arg-type]
        confidence=_CONFIDENCE,
        source=_SOURCE,
        file=rel_path,
        line=line,
        finding=f"{rule_id}: {message}",
        remediation=remediation,
        category="lint",
        style_only=_is_style_rule(str(rule_id)),
    )
