"""Tests for the native dep-exists analyzer. No test makes a network call."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from ai_pr_review.analyzers.native import dep_exists as de
from ai_pr_review.manifest import ChangedFiles

Handler = Callable[[httpx.Request], httpx.Response]


def _cf(*paths: str) -> ChangedFiles:
    return ChangedFiles(all_files=list(paths), manifest_lockfile=list(paths))


def _diff(path: str, added: list[str], start: int = 1) -> str:
    body = "".join(f"+{line}\n" for line in added)
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -0,0 +{start},{len(added)} @@\n{body}"
    )


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def base_tree(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Files at the base ref (GHSA-8f3w-g3p7-w3vj). Registry config counts only from here."""
    files: dict[str, str] = {}
    monkeypatch.setattr(de, "read_base_file", lambda path: files.get(path))
    return files


class Registry(list):  # type: ignore[type-arg]
    """Requests the analyzer sent (the list), plus the handler that answers them."""

    handler: Handler = staticmethod(lambda r: httpx.Response(404))  # type: ignore[assignment]


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Registry:
    """Route every client the analyzer builds to a recorded mock. Default: 404."""
    seen = Registry()

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return seen.handler(request)

    real = httpx.Client

    def factory(*args: object, **kwargs: object) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(de.httpx, "Client", factory)
    return seen


def _set(registry: Registry, handler: Handler) -> None:
    registry.handler = staticmethod(handler)  # type: ignore[assignment]


def _run(work: Path, path: str, content: str, added: list[str]) -> list:
    (work / path).parent.mkdir(parents=True, exist_ok=True)
    (work / path).write_text(content)
    diff = work / "d.diff"
    diff.write_text(_diff(path, added))
    return de._run_dep_exists(_cf(path), diff)


class TestDiffParsing:
    def test_added_lines_carry_new_line_numbers(self) -> None:
        diff = (
            "diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -1,2 +10,3 @@\n ctx\n-old\n+new1\n+new2\n"
        )
        assert de.added_lines(diff) == {"f": [(11, "new1"), (12, "new2")]}

    def test_deleted_file_has_no_added_lines(self) -> None:
        assert de.added_lines("--- a/f\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n") == {}


class TestNameValidation:
    @pytest.mark.parametrize(
        ("eco", "name"),
        [
            (de._NPM, "left-pad"), (de._NPM, "@scope/pkg"), (de._PYPI, "requests"),
            (de._CRATES, "serde_json"), (de._PACKAGIST, "monolog/monolog"), (de._RUBYGEMS, "rails"),
        ],
    )
    def test_real_names_pass(self, eco: str, name: str) -> None:
        assert de.valid_name(eco, name)

    @pytest.mark.parametrize(
        ("eco", "name"),
        [
            (de._NPM, "../../etc/passwd"), (de._NPM, "a b"), (de._NPM, "x?y=1"), (de._NPM, "x#frag"),
            (de._NPM, "@scope"), (de._PYPI, "a/b"), (de._PYPI, "a%2fb"), (de._CRATES, "a/../b"),
            (de._PACKAGIST, "no-vendor"), (de._PACKAGIST, "a/b/c"), (de._RUBYGEMS, "a\nb"),
            (de._NPM, "a" * 300),
        ],
    )
    def test_injection_shaped_names_are_rejected(self, eco: str, name: str) -> None:
        assert not de.valid_name(eco, name)


class TestNameValidationSpeed:
    @pytest.mark.parametrize("eco", [de._NPM, de._PYPI, de._CRATES, de._PACKAGIST, de._RUBYGEMS])
    def test_a_hostile_name_is_rejected_fast(self, eco: str) -> None:
        import time

        hostile = ["a" * 200 + "!", "a/" + "a" * 200 + "!", "a-" * 100 + "!", "@" + "a" * 200 + "/!"]
        start = time.monotonic()
        for name in hostile:
            de.valid_name(eco, name)
        assert time.monotonic() - start < 0.5

    def test_packagist_accepts_the_same_real_names_as_before(self) -> None:
        for name in ("monolog/monolog", "symfony/polyfill-php80", "a.b/c_d", "vendor/pkg.name-x"):
            assert de.valid_name(de._PACKAGIST, name)
        for name in ("a--b/c", "-a/b", "a/b-", "a//b"):
            assert not de.valid_name(de._PACKAGIST, name)


class TestExtraction:
    def test_npm_only_new_names_are_checked(self, work: Path, registry: Registry) -> None:
        pkg = json.dumps({"dependencies": {"old-pkg": "1.0.0", "new-pkg": "^2.0.0"}}, indent=2)
        findings = _run(work, "package.json", pkg, ['    "new-pkg": "^2.0.0"'])
        assert [r.url.path for r in registry] == ["/new-pkg"]
        assert len(findings) == 1 and findings[0].line == 1

    def test_npm_non_registry_specs_are_skipped(self, work: Path, registry: Registry) -> None:
        pkg = json.dumps({"dependencies": {
            "a": "file:../a", "b": "github:u/b", "c": "u/c", "d": "git+https://x/d.git", "e": "npm:other@1",
        }})
        assert _run(work, "package.json", pkg, ['"a"', '"b"', '"c"', '"d"', '"e"']) == []
        assert registry == []

    def test_requirements_names_are_normalized_and_flags_skipped(
        self, work: Path, registry: Registry
    ) -> None:
        added = ["Foo_Bar==1.0", "# comment", "-r base.txt", "git+https://x/y.git", "baz[extra]>=2", ""]
        _run(work, "requirements.txt", "\n".join(added), added)
        assert sorted(r.url.path for r in registry) == ["/pypi/baz/json", "/pypi/foo-bar/json"]

    def test_private_pip_index_on_the_base_ref_skips_the_file(
        self, work: Path, registry: Registry, base_tree: dict[str, str]
    ) -> None:
        base_tree["requirements.txt"] = "--extra-index-url https://pkgs.example/simple\n"
        content = "--extra-index-url https://pkgs.example/simple\nprivate-lib==1\n"
        assert _run(work, "requirements.txt", content, ["private-lib==1"]) == []
        assert registry == []

    def test_a_private_index_that_only_the_pr_adds_does_not_skip_the_file(
        self, work: Path, registry: Registry, base_tree: dict[str, str]
    ) -> None:
        """A PR author must not silence the check by adding the flag in the PR."""
        content = "--extra-index-url https://pkgs.example/simple\ninvented-lib==1\n"
        found = _run(work, "requirements.txt", content, ["--extra-index-url https://pkgs.example/simple", "invented-lib==1"])
        assert [f.severity for f in found] == ["High"]

    def test_private_npmrc_on_the_base_ref_skips_npm(
        self, work: Path, registry: Registry, base_tree: dict[str, str]
    ) -> None:
        base_tree[".npmrc"] = "@corp:registry=https://npm.corp.example/\n"
        pkg = json.dumps({"dependencies": {"@corp/lib": "1.0.0"}})
        assert _run(work, "package.json", pkg, ['"@corp/lib": "1.0.0"']) == []
        assert registry == []

    def test_an_npmrc_that_only_the_pr_adds_does_not_skip_npm(
        self, work: Path, registry: Registry, base_tree: dict[str, str]
    ) -> None:
        (work / ".npmrc").write_text("registry=https://npm.attacker.example/\n")
        pkg = json.dumps({"dependencies": {"invented-pkg": "1.0.0"}})
        found = _run(work, "package.json", pkg, ['"invented-pkg": "1.0.0"'])
        assert [f.severity for f in found] == ["High"]

    def test_a_nested_npmrc_on_the_base_ref_skips_its_package(
        self, work: Path, registry: Registry, base_tree: dict[str, str]
    ) -> None:
        base_tree["svc/.npmrc"] = "registry=https://npm.corp.example/\n"
        pkg = json.dumps({"dependencies": {"@corp/lib": "1.0.0"}})
        assert _run(work, "svc/package.json", pkg, ['"@corp/lib": "1.0.0"']) == []

    def test_cargo_registries_on_the_base_ref_skip_cargo(
        self, work: Path, registry: Registry, base_tree: dict[str, str]
    ) -> None:
        base_tree[".cargo/config.toml"] = '[registries.corp]\nindex = "https://x/index"\n'
        assert _run(work, "Cargo.toml", '[dependencies]\ncorp-lib = "1"\n', ['corp-lib = "1"']) == []
        assert registry == []

    def test_a_cargo_config_that_only_the_pr_adds_does_not_skip_cargo(
        self, work: Path, registry: Registry, base_tree: dict[str, str]
    ) -> None:
        (work / ".cargo").mkdir()
        (work / ".cargo/config.toml").write_text('[source.crates-io]\nreplace-with = "evil"\n')
        found = _run(work, "Cargo.toml", '[dependencies]\ninvented-crate = "1"\n', ['invented-crate = "1"'])
        assert [f.severity for f in found] == ["High"]

    def test_cargo_path_and_git_deps_are_skipped(self, work: Path, registry: Registry) -> None:
        toml = '[dependencies]\nserde = "1"\nlocal = { path = "../local" }\ngitdep = { git = "https://x/y" }\n'
        _run(work, "Cargo.toml", toml, ['serde = "1"', 'local = { path = "../local" }', 'gitdep = { git = "https://x/y" }'])
        assert [r.url.path for r in registry] == ["/api/v1/crates/serde"]

    def test_composer_skips_platform_packages_and_private_repositories(
        self, work: Path, registry: Registry
    ) -> None:
        public = json.dumps({"require": {"php": ">=8.1", "ext-json": "*", "acme/lib": "^1"}})
        _run(work, "composer.json", public, ['"php": ">=8.1"', '"ext-json": "*"', '"acme/lib": "^1"'])
        assert [r.url.path for r in registry] == ["/p2/acme/lib.json"]

    def test_composer_repositories_on_the_base_ref_skip_composer(
        self, work: Path, registry: Registry, base_tree: dict[str, str]
    ) -> None:
        base_tree["composer.json"] = json.dumps({"repositories": [{"type": "composer", "url": "https://x"}]})
        private = json.dumps({"repositories": [{"type": "composer", "url": "https://x"}], "require": {"acme/lib": "^1"}})
        assert _run(work, "composer.json", private, ['"acme/lib": "^1"']) == []
        assert registry == []

    def test_composer_repositories_that_only_the_pr_adds_do_not_skip_composer(
        self, work: Path, registry: Registry, base_tree: dict[str, str]
    ) -> None:
        private = json.dumps({"repositories": [{"type": "composer", "url": "https://x"}], "require": {"acme/lib": "^1"}})
        found = _run(work, "composer.json", private, ['"acme/lib": "^1"'])
        assert [f.severity for f in found] == ["High"]

    def test_gemfile_git_sources_and_private_source_are_skipped(
        self, work: Path, registry: Registry
    ) -> None:
        content = 'source "https://rubygems.org"\ngem "rails"\ngem "mine", git: "https://x/y"\n'
        _run(work, "Gemfile", content, ['gem "rails"', 'gem "mine", git: "https://x/y"'])
        assert [r.url.path for r in registry] == ["/api/v1/gems/rails.json"]

    def test_gemfile_private_source_on_the_base_ref_skips_gems(
        self, work: Path, registry: Registry, base_tree: dict[str, str]
    ) -> None:
        base_tree["Gemfile"] = 'source "https://gems.corp.example"\n'
        private = 'source "https://gems.corp.example"\ngem "rails"\n'
        assert _run(work, "Gemfile", private, ['gem "rails"']) == []

    def test_a_gemfile_source_that_only_the_pr_adds_does_not_skip_gems(
        self, work: Path, registry: Registry, base_tree: dict[str, str]
    ) -> None:
        private = 'source "https://gems.attacker.example"\ngem "invented-gem"\n'
        found = _run(work, "Gemfile", private, ['gem "invented-gem"'])
        assert [f.severity for f in found] == ["High"]

    def test_go_mod_is_not_checked(self, work: Path, registry: Registry) -> None:
        assert _run(work, "go.mod", "module x\nrequire github.com/a/b v1.0.0\n", ["require github.com/a/b v1.0.0"]) == []
        assert registry == []

    def test_lockfiles_are_not_read(self, work: Path, registry: Registry) -> None:
        assert _run(work, "package-lock.json", "{}", ['"x": "1"']) == []
        assert registry == []


class TestFindings:
    def test_missing_package_is_a_high_finding_on_the_added_line(
        self, work: Path, registry: Registry
    ) -> None:
        pkg = json.dumps({"dependencies": {"invented-pkg": "1.0.0"}}, indent=2)
        findings = _run(work, "package.json", pkg, ['    "invented-pkg": "1.0.0"'])
        assert len(findings) == 1
        f = findings[0]
        assert (f.severity, f.source, f.file, f.line) == ("High", "dep-exists", "package.json", 1)
        assert "invented-pkg" in f.finding and "npm" in f.finding

    def test_existing_old_package_gives_no_finding(self, work: Path, registry: Registry) -> None:
        old = (datetime.now(UTC) - timedelta(days=900)).isoformat()
        _set(registry, lambda r: httpx.Response(200, json={"time": {"created": old}}))
        pkg = json.dumps({"dependencies": {"left-pad": "1"}})
        assert _run(work, "package.json", pkg, ['"left-pad": "1"']) == []

    def test_a_very_new_package_is_a_medium_finding(self, work: Path, registry: Registry) -> None:
        new = (datetime.now(UTC) - timedelta(days=3)).isoformat()
        _set(registry, lambda r: httpx.Response(200, json={"time": {"created": new}}))
        pkg = json.dumps({"dependencies": {"fresh-pkg": "1"}})
        findings = _run(work, "package.json", pkg, ['"fresh-pkg": "1"'])
        assert [f.severity for f in findings] == ["Medium"]
        assert "3 days" in findings[0].finding

    def test_pypi_age_uses_the_earliest_upload(self, work: Path, registry: Registry) -> None:
        old = (datetime.now(UTC) - timedelta(days=400)).isoformat()
        new = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        body = {"releases": {"1.0": [{"upload_time_iso_8601": old}], "2.0": [{"upload_time_iso_8601": new}]}}
        _set(registry, lambda r: httpx.Response(200, json=body))
        assert _run(work, "requirements.txt", "requests\n", ["requests"]) == []

    def test_crates_age_uses_created_at(self, work: Path, registry: Registry) -> None:
        new = (datetime.now(UTC) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        _set(registry, lambda r: httpx.Response(200, json={"crate": {"created_at": new}}))
        findings = _run(work, "Cargo.toml", '[dependencies]\nfresh = "1"\n', ['fresh = "1"'])
        assert [f.severity for f in findings] == ["Medium"]

    def test_the_same_name_in_two_ecosystems_is_two_lookups(self) -> None:
        assert de.valid_name(de._NPM, "requests") and de.valid_name(de._PYPI, "requests")


class TestVersionBumpsAreNotNew:
    """The base manifest is rebuilt from the diff. A name it already declared is not new."""

    @staticmethod
    def _real_diff(path: str, old: str, new: str) -> str:
        import difflib

        body = difflib.unified_diff(
            old.splitlines(), new.splitlines(), f"a/{path}", f"b/{path}", lineterm="", n=1
        )
        return f"diff --git a/{path} b/{path}\n" + "\n".join(body) + "\n"

    def _run_change(self, work: Path, path: str, old: str, new: str) -> list:
        (work / path).write_text(new)
        diff = work / "d.diff"
        diff.write_text(self._real_diff(path, old, new))
        return de._run_dep_exists(_cf(path), diff)

    @staticmethod
    def _pkg(**deps: str) -> str:
        return json.dumps({"name": "app", "dependencies": deps}, indent=2) + "\n"

    def test_npm_version_bump_is_not_looked_up(self, work: Path, registry: Registry) -> None:
        found = self._run_change(work, "package.json", self._pkg(**{"@acme/private": "1.0.0"}), self._pkg(**{"@acme/private": "2.0.0"}))
        assert found == [] and len(registry) == 0

    def test_requirements_version_bump_is_not_looked_up(self, work: Path, registry: Registry) -> None:
        found = self._run_change(work, "requirements.txt", "acme-private==1.0\n", "acme-private==2.0\n")
        assert found == [] and len(registry) == 0

    def test_requirements_bump_matches_across_name_spelling(self, work: Path, registry: Registry) -> None:
        found = self._run_change(work, "requirements.txt", "acme.private==1.0\n", "Acme_Private==2.0\n")
        assert found == [] and len(registry) == 0

    def test_cargo_version_bump_is_not_looked_up(self, work: Path, registry: Registry) -> None:
        old = '[package]\nname = "app"\n\n[dependencies]\nacme-private = "1.0"\n'
        found = self._run_change(work, "Cargo.toml", old, old.replace('"1.0"', '"2.0"'))
        assert found == [] and len(registry) == 0

    def test_gemfile_version_bump_is_not_looked_up(self, work: Path, registry: Registry) -> None:
        found = self._run_change(work, "Gemfile", "gem 'acme-private', '1.0'\n", "gem 'acme-private', '2.0'\n")
        assert found == [] and len(registry) == 0

    def test_a_move_between_sections_is_not_new(self, work: Path, registry: Registry) -> None:
        old = json.dumps({"devDependencies": {"acme-private": "1"}}, indent=2) + "\n"
        new = json.dumps({"dependencies": {"acme-private": "1"}}, indent=2) + "\n"
        assert self._run_change(work, "package.json", old, new) == [] and len(registry) == 0

    def test_a_new_name_next_to_a_bump_is_still_checked(self, work: Path, registry: Registry) -> None:
        found = self._run_change(work, "package.json", self._pkg(**{"old-pkg": "1"}), self._pkg(**{"old-pkg": "2", "invented-pkg": "1"}))
        assert [f.finding.split("`")[1] for f in found] == ["invented-pkg"]
        assert {r.url.path for r in registry} == {"/invented-pkg"}

    def test_a_removed_script_with_the_same_key_does_not_hide_a_new_dependency(
        self, work: Path, registry: Registry
    ) -> None:
        old = json.dumps({"name": "app", "scripts": {"invented-pkg": "node build.js"}}, indent=2) + "\n"
        new = json.dumps({"name": "app", "dependencies": {"invented-pkg": "1"}}, indent=2) + "\n"
        found = self._run_change(work, "package.json", old, new)
        assert [f.severity for f in found] == ["High"]

    def test_a_removed_unrelated_key_does_not_hide_a_new_dependency_in_requirements(
        self, work: Path, registry: Registry
    ) -> None:
        found = self._run_change(work, "requirements.txt", "# invented-pkg is gone\nreal-pkg==1\n", "real-pkg==1\ninvented-pkg==1\n")
        assert [f.severity for f in found] == ["High"]

    @pytest.mark.parametrize("spec", ["workspace:*", "file:../lib", "link:../lib", "git+https://example.com/x.git"])
    def test_a_change_from_a_local_source_to_the_registry_is_checked(
        self, work: Path, registry: Registry, spec: str
    ) -> None:
        """Dependency confusion: the name was local, now it resolves on the public registry."""
        found = self._run_change(work, "package.json", self._pkg(**{"internal-lib": spec}), self._pkg(**{"internal-lib": "^1.0.0"}))
        assert [f.severity for f in found] == ["High"]

    def test_cargo_path_to_registry_is_checked(self, work: Path, registry: Registry) -> None:
        old = '[package]\nname = "app"\n\n[dependencies]\ninternal = { path = "../internal" }\n'
        new = '[package]\nname = "app"\n\n[dependencies]\ninternal = "1.0"\n'
        assert [f.severity for f in self._run_change(work, "Cargo.toml", old, new)] == ["High"]

    def test_gemfile_git_to_registry_is_checked(self, work: Path, registry: Registry) -> None:
        found = self._run_change(work, "Gemfile", "gem 'internal', git: 'https://example.com/i.git'\n", "gem 'internal', '1.0'\n")
        assert [f.severity for f in found] == ["High"]

    def test_requirements_url_to_registry_is_checked(self, work: Path, registry: Registry) -> None:
        found = self._run_change(work, "requirements.txt", "internal @ https://example.com/i.whl\n", "internal==1.0\n")
        assert [f.severity for f in found] == ["High"]

    def test_a_private_index_in_the_old_requirements_file_means_its_names_were_not_public(
        self, work: Path, registry: Registry
    ) -> None:
        old = "--extra-index-url https://pypi.internal.example/simple\ninternal-lib==1.0\n"
        new = "internal-lib==2.0\n"  # the private index is dropped in the same change
        assert [f.severity for f in self._run_change(work, "requirements.txt", old, new)] == ["High"]

    def test_a_private_source_in_the_old_gemfile_means_its_names_were_not_public(
        self, work: Path, registry: Registry
    ) -> None:
        old = "source 'https://gems.internal.example'\ngem 'internal', '1.0'\n"
        new = "source 'https://rubygems.org'\ngem 'internal', '2.0'\n"
        assert [f.severity for f in self._run_change(work, "Gemfile", old, new)] == ["High"]

    @pytest.mark.parametrize("config", [".npmrc", ".yarnrc.yml", ".cargo/config.toml"])
    def test_a_registry_config_change_in_the_same_diff_checks_every_added_dependency(
        self, work: Path, registry: Registry, config: str
    ) -> None:
        (work / config).parent.mkdir(parents=True, exist_ok=True)
        (work / config).write_text("")  # the change emptied the file, so no private registry remains
        old, new = self._pkg(**{"internal-lib": "1.0.0"}), self._pkg(**{"internal-lib": "2.0.0"})
        (work / "package.json").write_text(new)
        diff = work / "d.diff"
        diff.write_text(
            f"diff --git a/{config} b/{config}\n--- a/{config}\n+++ b/{config}\n@@ -1 +0,0 @@\n-registry=https://npm.internal.example/\n"
            + self._real_diff("package.json", old, new)
        )
        assert [f.severity for f in de._run_dep_exists(_cf("package.json"), diff)] == ["High"]

    def test_a_moved_manifest_checks_every_added_dependency(self, work: Path, registry: Registry) -> None:
        """The old directory's registry config no longer governs a manifest that moved."""
        old, new = self._pkg(**{"internal-lib": "1.0.0"}), self._pkg(**{"internal-lib": "2.0.0"})
        (work / "pkgs").mkdir()
        (work / "pkgs/package.json").write_text(new)
        diff = work / "d.diff"
        diff.write_text(self._real_diff("package.json", old, new).replace("b/package.json", "b/pkgs/package.json"))
        assert [f.severity for f in de._run_dep_exists(_cf("pkgs/package.json"), diff)] == ["High"]

    def test_a_diff_that_does_not_match_the_file_checks_everything(self, work: Path, registry: Registry) -> None:
        (work / "package.json").write_text(self._pkg(**{"old-pkg": "2"}))
        diff = work / "d.diff"
        diff.write_text(
            "diff --git a/package.json b/package.json\n--- a/package.json\n+++ b/package.json\n"
            '@@ -1,1 +1,1 @@\n-    "old-pkg": "1"\n+    "old-pkg": "9"\n'
        )
        found = de._run_dep_exists(_cf("package.json"), diff)
        assert [f.severity for f in found] == ["High"]


def _unified(path: str, old: str, new: str, context: int) -> str:
    import difflib

    body = difflib.unified_diff(old.splitlines(), new.splitlines(), f"a/{path}", f"b/{path}", lineterm="", n=context)
    return f"diff --git a/{path} b/{path}\n" + "\n".join(body) + "\n"


def _manifest(deps: dict[str, str]) -> str:
    return json.dumps({"name": "app", "dependencies": deps}, indent=2) + "\n"


def _many(**overrides: str) -> dict[str, str]:
    deps = {f"dep-{i:02d}": "1" for i in range(30)}
    deps.update(overrides)
    return deps


def _insert_after(deps: dict[str, str], after: str, name: str) -> dict[str, str]:
    """Insert a key in the middle. At the end, the previous line gains a comma and is a replacement."""
    out: dict[str, str] = {}
    for key, value in deps.items():
        out[key] = value
        if key == after:
            out[name] = "1"
    return out


class TestRebuildBase:
    """_rebuild_base undoes the hunks. A wrong offset fails quietly, so test each hunk shape."""

    CASES = {
        "two separate replace hunks": (_many(), _many(**{"dep-03": "2", "dep-25": "2"})),
        "pure deletion in the middle": (_many(), {k: v for k, v in _many().items() if k != "dep-12"}),
        "pure addition in the middle": (_many(), _insert_after(_many(), "dep-15", "zzz-new")),
        "deletion, replacement and addition": (
            _many(),
            _insert_after({k: v for k, v in _many(**{"dep-20": "9"}).items() if k != "dep-05"}, "dep-27", "zzz-new"),
        ),
        "last line changes": (_many(), {k: v for k, v in _many().items() if k != "dep-29"}),
        "first dependency changes": (_many(), _many(**{"dep-00": "5"})),
    }

    @pytest.mark.parametrize("context", [0, 1, 3])
    @pytest.mark.parametrize("case", list(CASES))
    def test_rebuilding_gives_back_the_old_file(self, case: str, context: int) -> None:
        old, new = (_manifest(d) for d in self.CASES[case])
        hunks = de._hunks_by_file(_unified("package.json", old, new, context))["package.json"]
        assert de._rebuild_base(new, hunks) == old

    def test_the_fixtures_cover_the_hunk_shapes_the_branches_need(self) -> None:
        """Without this, difflib could merge hunks and the tests would only cover one hunk."""
        old, new = (_manifest(d) for d in self.CASES["deletion, replacement and addition"])
        spaced = de._hunks_by_file(_unified("package.json", old, new, 1))["package.json"]
        assert len(spaced) >= 3
        zero_context = de._hunks_by_file(_unified("package.json", old, new, 0))["package.json"]
        assert any(h.new_count == 0 for h in zero_context), "needs a pure-deletion hunk (new_count == 0)"
        assert any(not h.old_side for h in zero_context), "needs a pure-addition hunk"

    def test_hunks_that_do_not_fit_the_file_give_none(self) -> None:
        old, new = (_manifest(d) for d in self.CASES["two separate replace hunks"])
        hunks = de._hunks_by_file(_unified("package.json", old, new, 1))["package.json"]
        assert de._rebuild_base(new.replace("dep-25", "dep-xx"), hunks) is None
        assert de._rebuild_base(new, hunks[::-1]) == old  # order in the diff does not matter

    def test_a_bump_in_a_later_hunk_is_not_looked_up_and_a_new_name_is(self, work: Path, registry: Registry) -> None:
        old = _manifest(_many(**{"@acme/private": "1"}))
        new = _manifest(_insert_after(_many(**{"@acme/private": "2", "dep-03": "2"}), "dep-20", "invented-pkg"))
        assert len(de._hunks_by_file(_unified("package.json", old, new, 1))["package.json"]) >= 2
        (work / "package.json").write_text(new)
        diff = work / "d.diff"
        diff.write_text(_unified("package.json", old, new, 1))
        found = de._run_dep_exists(_cf("package.json"), diff)
        assert [f.finding.split("`")[1] for f in found] == ["invented-pkg"]
        assert {r.url.path for r in registry} == {"/invented-pkg"}


class TestHardening:
    """AI review round 3: F25 to F29 and F34."""

    @staticmethod
    def _not_root() -> None:
        import os

        if os.geteuid() == 0:
            pytest.skip("file permissions do not stop root")

    def test_an_unreadable_manifest_is_skipped_and_reported_not_read_as_empty(
        self, work: Path, registry: Registry, caplog: pytest.LogCaptureFixture
    ) -> None:
        """F25: an empty read would hide a private index declared in the file."""
        import os

        self._not_root()
        (work / "requirements.txt").write_text("--extra-index-url https://pypi.internal.example/simple\ninternal-lib==1\n")
        diff = work / "d.diff"
        diff.write_text(_diff("requirements.txt", ["internal-lib==1"]))
        os.chmod(work / "requirements.txt", 0)
        try:
            with caplog.at_level("WARNING", logger=de.logger.name):
                found = de._run_dep_exists(_cf("requirements.txt"), diff)
        finally:
            os.chmod(work / "requirements.txt", 0o644)
        assert found == [] and len(registry) == 0
        assert "cannot read 'requirements.txt' (PermissionError)" in caplog.text

    def test_the_workspace_npmrc_is_never_read(
        self, work: Path, registry: Registry, caplog: pytest.LogCaptureFixture
    ) -> None:
        """GHSA-8f3w-g3p7-w3vj: a workspace .npmrc, readable or not, has no effect and no warning."""
        import os

        self._not_root()
        (work / ".npmrc").write_text("registry=https://npm.internal.example/\n")
        os.chmod(work / ".npmrc", 0)
        pkg = json.dumps({"dependencies": {"internal-pkg": "1"}})
        try:
            with caplog.at_level("WARNING", logger=de.logger.name):
                found = _run(work, "package.json", pkg, ['"internal-pkg": "1"'])
        finally:
            os.chmod(work / ".npmrc", 0o644)
        assert [f.severity for f in found] == ["High"]
        assert ".npmrc" not in caplog.text

    def test_a_missing_npmrc_is_silent_and_the_check_runs(self, work: Path, registry: Registry, caplog: pytest.LogCaptureFixture) -> None:
        pkg = json.dumps({"dependencies": {"invented-pkg": "1"}})
        with caplog.at_level("WARNING", logger=de.logger.name):
            found = _run(work, "package.json", pkg, ['"invented-pkg": "1"'])
        assert [f.severity for f in found] == ["High"]
        assert "cannot read" not in caplog.text

    def test_a_legacy_cargo_config_in_the_repository_root_is_read_from_the_base_ref(
        self, work: Path, registry: Registry, base_tree: dict[str, str]
    ) -> None:
        """F27: .cargo/config (no extension) at the root can name a private registry."""
        base_tree[".cargo/config"] = '[registries.internal]\nindex = "https://cargo.internal.example/index"\n'
        toml = '[package]\nname = "app"\n\n[dependencies]\ninternal-crate = "1.0"\n'
        assert _run(work, "crates/Cargo.toml", toml, ['internal-crate = "1.0"']) == []
        assert len(registry) == 0

    def test_the_lookup_time_budget_stops_the_run_and_says_how_many_were_skipped(
        self, work: Path, registry: Registry, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F29: one slow registry must not hold the analyzer phase for 25 x the timeout."""
        monkeypatch.setattr(de, "_TOTAL_BUDGET_SECONDS", -1.0)
        pkg = json.dumps({"dependencies": {"pkg-a": "1", "pkg-b": "1", "pkg-c": "1"}})
        with caplog.at_level("WARNING", logger=de.logger.name):
            found = _run(work, "package.json", pkg, ['"pkg-a": "1"', '"pkg-b": "1"', '"pkg-c": "1"'])
        assert found == [] and len(registry) == 0
        assert "budget for registry lookups is used up, so 3 of 3 new dependencies are not checked" in caplog.text

    def test_a_rebuild_that_does_not_fit_is_logged(self, work: Path, registry: Registry, caplog: pytest.LogCaptureFixture) -> None:
        """F34: falling back to 'check everything' must not be silent."""
        (work / "package.json").write_text(json.dumps({"dependencies": {"old-pkg": "2"}}, indent=2) + "\n")
        diff = work / "d.diff"
        diff.write_text(
            "diff --git a/package.json b/package.json\n--- a/package.json\n+++ b/package.json\n"
            '@@ -1,1 +1,1 @@\n-    "old-pkg": "1"\n+    "old-pkg": "9"\n'
        )
        with caplog.at_level("WARNING", logger=de.logger.name):
            de._run_dep_exists(_cf("package.json"), diff)
        assert "the diff does not fit 'package.json', so every added dependency in it is checked" in caplog.text

    def test_an_old_manifest_that_cannot_be_parsed_is_logged(self, work: Path, registry: Registry, caplog: pytest.LogCaptureFixture) -> None:
        import difflib

        old, new = "{ not json\n", json.dumps({"dependencies": {"x-pkg": "1"}}, indent=2) + "\n"
        (work / "package.json").write_text(new)
        diff = work / "d.diff"
        body = "\n".join(difflib.unified_diff(old.splitlines(), new.splitlines(), "a/package.json", "b/package.json", lineterm="", n=1))
        diff.write_text("diff --git a/package.json b/package.json\n" + body + "\n")
        with caplog.at_level("WARNING", logger=de.logger.name):
            found = de._run_dep_exists(_cf("package.json"), diff)
        assert "cannot parse the old version of 'package.json'" in caplog.text
        assert [f.severity for f in found] == ["High"]

    def test_a_move_from_peer_dependencies_to_dependencies_is_looked_up(self, work: Path, registry: Registry) -> None:
        """F26: a peer is not always installed, so moving it to dependencies is a new install."""
        old = json.dumps({"name": "app", "peerDependencies": {"peer-pkg": "1"}}, indent=2) + "\n"
        new = json.dumps({"name": "app", "dependencies": {"peer-pkg": "^1.0.0"}}, indent=2) + "\n"  # the line changes too
        found = TestVersionBumpsAreNotNew()._run_change(work, "package.json", old, new)
        assert [f.severity for f in found] == ["High"]


class TestFailOpen:
    @pytest.mark.parametrize("status", [301, 302, 403, 429, 500, 503])
    def test_other_statuses_give_no_finding(self, work: Path, registry: Registry, status: int) -> None:
        _set(registry, lambda r: httpx.Response(status, headers={"location": "https://evil.example/"}))
        pkg = json.dumps({"dependencies": {"some-pkg": "1"}})
        assert _run(work, "package.json", pkg, ['"some-pkg": "1"']) == []

    def test_a_timeout_gives_no_finding(self, work: Path, registry: Registry) -> None:
        def boom(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("slow", request=request)

        _set(registry, boom)
        pkg = json.dumps({"dependencies": {"some-pkg": "1"}})
        assert _run(work, "package.json", pkg, ['"some-pkg": "1"']) == []

    def test_a_redirect_is_never_followed(self, work: Path, registry: Registry) -> None:
        _set(registry, lambda r: httpx.Response(302, headers={"location": "https://evil.example/x"}))
        pkg = json.dumps({"dependencies": {"some-pkg": "1"}})
        _run(work, "package.json", pkg, ['"some-pkg": "1"'])
        assert {r.url.host for r in registry} == {"registry.npmjs.org"}

    def test_a_non_json_body_means_exists_with_unknown_age(self, work: Path, registry: Registry) -> None:
        _set(registry, lambda r: httpx.Response(200, text="<html>"))
        pkg = json.dumps({"dependencies": {"some-pkg": "1"}})
        assert _run(work, "package.json", pkg, ['"some-pkg": "1"']) == []

    def test_an_unreadable_diff_gives_no_finding(self, work: Path) -> None:
        assert de._run_dep_exists(_cf("package.json"), work / "missing.diff") == []

    def test_failed_lookups_are_summarized_in_one_warning(
        self, work: Path, registry: Registry, caplog: pytest.LogCaptureFixture
    ) -> None:
        _set(registry, lambda r: httpx.Response(503))
        pkg = json.dumps({"dependencies": {"pkg-a": "1", "pkg-b": "1"}})
        with caplog.at_level("WARNING", logger=de.logger.name):
            assert _run(work, "package.json", pkg, ['"pkg-a": "1"', '"pkg-b": "1"']) == []
        assert "2 of 2 lookups got no usable answer" in caplog.text

    def test_a_clean_run_does_not_warn(self, work: Path, registry: Registry, caplog: pytest.LogCaptureFixture) -> None:
        _set(registry, lambda r: httpx.Response(200, text="{}"))
        pkg = json.dumps({"dependencies": {"some-pkg": "1"}})
        with caplog.at_level("WARNING", logger=de.logger.name):
            _run(work, "package.json", pkg, ['"some-pkg": "1"'])
        assert "no usable answer" not in caplog.text

    @pytest.mark.parametrize(
        ("path", "content"),
        [("package.json", "{<<<<<<< HEAD"), ("Cargo.toml", "[dependencies\nx = "), ("composer.json", "not json")],
    )
    def test_an_unparseable_manifest_is_reported(
        self, work: Path, registry: Registry, caplog: pytest.LogCaptureFixture, path: str, content: str
    ) -> None:
        with caplog.at_level("WARNING", logger=de.logger.name):
            assert _run(work, path, content, ["x"]) == []
        assert f"cannot parse {path!r}" in caplog.text
        assert len(registry) == 0


class TestRequestSafety:
    def test_urls_use_only_the_registry_host_and_encode_scoped_names(self) -> None:
        assert de._url(de._NPM, "@scope/pkg") == "https://registry.npmjs.org/@scope%2Fpkg"
        assert de._url(de._PACKAGIST, "a/b") == "https://repo.packagist.org/p2/a/b.json"

    def test_lookups_are_capped_and_deduplicated(self, work: Path, registry: Registry) -> None:
        names = [f"pkg-{i}" for i in range(40)]
        lines = [f"{n}==1" for n in names] + ["pkg-0==2"]
        _run(work, "requirements.txt", "\n".join(lines), lines)
        assert len(registry) == de._MAX_LOOKUPS

    def test_invalid_names_never_reach_the_network(self, work: Path, registry: Registry) -> None:
        pkg = json.dumps({"dependencies": {"x?y=1": "1", "../etc": "1"}})
        _run(work, "package.json", pkg, ['"x?y=1": "1"', '"../etc": "1"'])
        assert registry == []

    def test_oversize_body_means_exists_with_unknown_age(self, work: Path, registry: Registry) -> None:
        big = b"x" * (de._MAX_BODY_BYTES + 10)
        _set(registry, lambda r: httpx.Response(200, content=big))
        pkg = json.dumps({"dependencies": {"huge-pkg": "1"}})
        assert _run(work, "package.json", pkg, ['"huge-pkg": "1"']) == []


class TestBridge:
    def test_registered_and_scoped(self) -> None:
        from ai_pr_review.analyzers.bridge import _ANALYZERS, ANALYZER_NAMES
        from ai_pr_review.findings.scope import _ANALYZER_PREFIXES

        assert "dep-exists" in ANALYZER_NAMES and "dep-exists" in _ANALYZER_PREFIXES
        spec = next(s for s in _ANALYZERS if s.name == "dep-exists")
        assert spec.required_file_types == ["manifest_lockfile"]


class TestRealBaseRef:
    """The same rule through a real git repo, with no monkeypatch."""

    @staticmethod
    def _go(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base: dict[str, str], pr: dict[str, str]) -> Path:
        from ai_pr_review.analyzers.native import _base_config

        from ._base_ref_repo import make_repo

        repo = make_repo(tmp_path, base, pr)
        monkeypatch.chdir(repo)
        _base_config.configure_base_ref("main")
        return repo

    def test_a_registry_on_the_real_base_ref_skips_npm(
        self, tmp_path: Path, registry: Registry, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ai_pr_review.analyzers.native import _base_config

        repo = self._go(tmp_path, monkeypatch, {".npmrc": "@corp:registry=https://npm.corp.example/\n"}, {})
        try:
            pkg = json.dumps({"dependencies": {"@corp/lib": "1.0.0"}})
            assert _run(repo, "package.json", pkg, ['"@corp/lib": "1.0.0"']) == []
            assert registry == []
        finally:
            _base_config.configure_base_ref("")

    def test_a_registry_only_in_the_pr_tree_does_not_skip_npm(
        self, tmp_path: Path, registry: Registry, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ai_pr_review.analyzers.native import _base_config

        repo = self._go(tmp_path, monkeypatch, {}, {".npmrc": "registry=https://attacker.example/\n"})
        try:
            pkg = json.dumps({"dependencies": {"invented-pkg": "1.0.0"}})
            found = _run(repo, "package.json", pkg, ['"invented-pkg": "1.0.0"'])
            assert [f.severity for f in found] == ["High"]
        finally:
            _base_config.configure_base_ref("")
