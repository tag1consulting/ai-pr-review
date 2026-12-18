# syntax=docker/dockerfile:1.29@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
#
# Multi-stage build.
#
# Binary tools with official images are pulled directly via COPY --from=<image>
# rather than curl+sha256+unzip. Docker resolves the correct arch-specific
# layer automatically; no per-arch SHA bookkeeping required.
#
# Tools without official images (gh CLI) or that are Python/PHP packages
# (semgrep, checkov, phpcs, phpstan) still use the builder stage.
#
# Stage layout:
#   shellcheck, trufflehog, golangci-lint, hadolint, kube-linter, tflint,
#   ruff          — named single-binary stages; COPY --from pulls the binary
#   builder       — pip (semgrep, checkov) + composer (phpcs, phpstan) +
#                   gh CLI (no official image)
#   final         — slim runtime; assembles binaries from all prior stages

# ==============================================================================
# Single-binary tool stages
# ==============================================================================

# hadolint ignore=DL3029
FROM koalaman/shellcheck:v0.12.0@sha256:58f379f5dc85dd049c9795f66706745f7cf9c8638f5149f4a5b87c0d42de4149 AS shellcheck
# hadolint ignore=DL3029
FROM trufflesecurity/trufflehog:3.100.1@sha256:9c7a8325d43a4af2960d3f21d61a08981d8a1bf0542e007efa2e47097e386452 AS trufflehog
# hadolint ignore=DL3029
FROM golangci/golangci-lint:v2.16.0@sha256:8e228091f8898f4c47250baee41ec2a45efe3a4e8d34872a3d041b05ce86ff93 AS golangci-lint
# hadolint ignore=DL3029
FROM hadolint/hadolint:v2.17.0@sha256:fcfb13bca1f605f3eb57d6afe57feb3451d1d4cbdfee1d3bdeeb3e7275b0f569 AS hadolint
# hadolint ignore=DL3029
FROM ghcr.io/stackrox/kube-linter:v0.8.3@sha256:f2bfce7879206d32f69ab6572c376f916643f54ca291ac38cf7d01ef591ff3f9 AS kube-linter
# hadolint ignore=DL3029
FROM ghcr.io/terraform-linters/tflint:v0.66.0@sha256:65b9944a9274c4989492c1d79998c2801664bf8a55fddb4bd3a9e6d73a006ddc AS tflint
# hadolint ignore=DL3029
FROM ghcr.io/astral-sh/ruff:0.17.7@sha256:4f73d03f5f22c169f1f2231c6e57f2122e2cd3d7079d2dcd373dd56ee8601e99 AS ruff

# ==============================================================================
# Builder stage — pip packages, composer packages, gh CLI, semgrep rulesets
# ==============================================================================
FROM ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd AS builder

ARG TARGETARCH

# Python minor version shipped by the base image. Declared once and propagated
# to dist-packages COPY paths below so a future base-image bump is a one-line
# change. Ubuntu 26.04 ships Python 3.14.
ARG PYTHON_VERSION=3.14

ARG GH_VERSION=2.91.0
ARG GH_SHA256_AMD64=304a0d2460f4a8847d2f192bad4e2a32cd9420d28716e7ae32198181b65b5f9c
ARG GH_SHA256_ARM64=ccbed39c472d3dc1c501d1e164a9cffd934c5f6fce1012811a1a59d24cb7d7c6

ARG SEMGREP_VERSION=1.161.0
ARG CHECKOV_VERSION=3.3.30
# Exact pin: 2.x downloads parsers on first use, so the version decides which
# parser files the build fetches (see scripts/bake_tree_sitter_parsers.py).
ARG TREE_SITTER_LANGUAGE_PACK_VERSION=2.2.0

ARG PHPCS_VERSION=4.0.4
ARG DRUPAL_CODER_VERSION=9.0.0
ARG PHPSTAN_VERSION=2.1.51
ARG PHPSTAN_DRUPAL_VERSION=2.0.15
# composer.phar is single-file (PHP, arch-independent). Pin to an exact version
# and verify its SHA-256 against Composer's published checksum.
# To update: pick a version from https://getcomposer.org/download/, then
#   curl -fsSL https://getcomposer.org/download/<version>/composer.phar.sha256sum
ARG COMPOSER_VERSION=2.10.1
ARG COMPOSER_SHA256=345b9c6a98da5c30dcbd4b0d99fc8710bf0ae98a3898eea18f7b2ad9dec93f06

ENV DEBIAN_FRONTEND=noninteractive

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# build-essential and python3-dev are required so pip can fall back to building
# C extensions from sdist when a transitive dep ships no wheel for the running
# Python (e.g. ruamel.yaml.clib<0.2.15 has no cp314 wheel; checkov's resolver
# may pin one of those older versions). These tools live only in the builder
# stage; the final stage is unaffected since it COPYs only dist-packages.
# hadolint ignore=DL3008
RUN apt-get update -qq && \
    apt-get install -y -qq --no-install-recommends \
      build-essential \
      ca-certificates \
      curl \
      git \
      php-cli \
      php-xml \
      php-mbstring \
      php-zip \
      python3 \
      python3-dev \
      python3-pip \
      ripgrep \
      unzip \
      zstd \
    && rm -rf /var/lib/apt/lists/*

# gh CLI — no official Docker image; curl install retained
RUN case "${TARGETARCH}" in \
      amd64) SHA="${GH_SHA256_AMD64}" ;; \
      arm64) SHA="${GH_SHA256_ARM64}" ;; \
      *) echo "unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac && \
    curl -fsSL -o /tmp/gh.tar.gz \
      "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_${TARGETARCH}.tar.gz" && \
    echo "${SHA}  /tmp/gh.tar.gz" | sha256sum -c - && \
    tar -xz --strip-components=2 -C /usr/local/bin -f /tmp/gh.tar.gz \
        "gh_${GH_VERSION}_linux_${TARGETARCH}/bin/gh" && \
    chmod +x /usr/local/bin/gh && \
    rm /tmp/gh.tar.gz

# semgrep, checkov, and the ai_pr_review Python engine via pip.
# --break-system-packages required on Ubuntu 26.04 (PEP 668). Installs land in
# /usr/local/lib/python${PYTHON_VERSION}/dist-packages plus /usr/local/bin entry
# points; both are COPYied into the final stage below alongside semgrep/checkov.
# --ignore-installed avoids "Cannot uninstall packaging" when checkov's
# transitive deps overlap with apt-installed Debian packages that have no pip
# RECORD file (a 26.04 / pip 25.1 quirk; harmless because the user-site install
# under /usr/local takes precedence over /usr/lib at runtime).
COPY ai_pr_review/ /opt/ai-pr-review/ai_pr_review/
COPY pyproject.toml /opt/ai-pr-review/pyproject.toml
RUN pip3 install --no-cache-dir --break-system-packages --ignore-installed \
      "semgrep==${SEMGREP_VERSION}" \
      "checkov==${CHECKOV_VERSION}" \
      "tree-sitter-language-pack==${TREE_SITTER_LANGUAGE_PACK_VERSION}" \
      "/opt/ai-pr-review[context]"

# tree-sitter-language-pack 2.x ships no parsers and downloads each one from
# GitHub releases on first use. Fetch every parser the engine uses now, compare
# each with the SHA-256 values committed in config/tree-sitter-parsers.lock.json
# (one set per platform), and fail the build on any gap or difference. The final stage
# loads them from /opt/tree-sitter-parsers and never downloads at review time.
COPY scripts/bake_tree_sitter_parsers.py /opt/bake/scripts/bake_tree_sitter_parsers.py
COPY config/tree-sitter-parsers.lock.json /opt/bake/config/tree-sitter-parsers.lock.json
RUN PYTHONPATH=/opt/ai-pr-review python3 /opt/bake/scripts/bake_tree_sitter_parsers.py /opt/tree-sitter-parsers && \
    chmod -R a-w /opt/tree-sitter-parsers && \
    rm -rf /opt/bake

# NOTE: semgrep registry rulesets are NOT baked into the image. The
# Semgrep-maintained rules (e.g. p/ci, p/security-audit) are licensed under the
# Semgrep Rules License v1.0, which restricts internal/non-competing/non-SaaS
# use and is not freely redistributable inside this tool's image. Instead,
# the native semgrep analyzer falls back to `--config=auto`, which fetches
# rules at runtime (the user fetches them, mirroring the composite-action
# model). This keeps the distributed image free of use-restricted rule content.
# See memory-bank/license-audit-2026-06-01.md.

# phpcs with Drupal coding standards + phpstan with phpstan-drupal.
# composer.phar itself is only needed at build time, so it stays in the builder
# stage. The resulting /opt/composer vendor tree is COPYied to the final stage
# and the phpcs/phpstan symlinks are recreated there.
RUN curl -fsSL -o /usr/local/bin/composer \
      "https://getcomposer.org/download/${COMPOSER_VERSION}/composer.phar" && \
    echo "${COMPOSER_SHA256}  /usr/local/bin/composer" | sha256sum -c - && \
    chmod +x /usr/local/bin/composer && \
    COMPOSER_HOME=/opt/composer COMPOSER_ALLOW_SUPERUSER=1 \
      composer global config allow-plugins.dealerdirect/phpcodesniffer-composer-installer true && \
    COMPOSER_HOME=/opt/composer COMPOSER_ALLOW_SUPERUSER=1 \
      composer global require --no-interaction \
      "squizlabs/php_codesniffer:${PHPCS_VERSION}" \
      "drupal/coder:${DRUPAL_CODER_VERSION}" \
      "phpstan/phpstan:${PHPSTAN_VERSION}" \
      "mglaman/phpstan-drupal:${PHPSTAN_DRUPAL_VERSION}"

# ==============================================================================
# Final stage
# ==============================================================================
FROM ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd

# ARG must be re-declared in this stage; multi-stage Dockerfiles do not share
# ARG scope. Default must match the builder stage above.
ARG PYTHON_VERSION=3.14

ENV DEBIAN_FRONTEND=noninteractive

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# Runtime-only dependencies.
#
# curl is required at runtime — the Python engine uses httpx which may invoke
# curl for some network operations; several analyzer tools also use it.
#
# git is required at runtime — the Python engine invokes git against the
# mounted workspace for diff computation and branch operations.
# hadolint ignore=DL3008
RUN apt-get update -qq && \
    apt-get install -y -qq --no-install-recommends \
      bash \
      ca-certificates \
      curl \
      git \
      jq \
      php-cli \
      php-xml \
      php-mbstring \
      python3 \
      ripgrep \
    && rm -rf /var/lib/apt/lists/*

# Binaries from single-binary tool stages
COPY --from=shellcheck   /bin/shellcheck          /usr/local/bin/shellcheck
COPY --from=trufflehog   /usr/bin/trufflehog      /usr/local/bin/trufflehog
COPY --from=golangci-lint /usr/bin/golangci-lint  /usr/local/bin/golangci-lint
COPY --from=hadolint     /bin/hadolint            /usr/local/bin/hadolint
COPY --from=kube-linter  /kube-linter             /usr/local/bin/kube-linter
COPY --from=tflint       /usr/local/bin/tflint    /usr/local/bin/tflint
COPY --from=ruff         /ruff                    /usr/local/bin/ruff

# gh CLI + pip dist-packages (semgrep, checkov + transitive deps) from builder.
#
# /usr/local/bin is copied wholesale because pip-installed tools bring a web
# of companion entry points (semgrep shells out to pysemgrep; checkov pulls
# in cloudsplaining, detect-secrets, policy_sentry, etc). Enumerating them
# individually is fragile — pip package updates silently add new ones.
# Copying the whole dir is simpler and correct; composer.phar is removed
# below since it's build-time-only. The single-binary tools copied above are
# overwritten here — that's fine, same binaries.
#
# /usr/local/lib/python${PYTHON_VERSION}/dist-packages carries the actual Python
# code for semgrep, checkov and their transitive dependencies.
COPY --from=builder /usr/local/bin                          /usr/local/bin
COPY --from=builder /usr/local/lib/python${PYTHON_VERSION}/dist-packages /usr/local/lib/python${PYTHON_VERSION}/dist-packages

# Composer is build-time-only; drop its phar from the final image.
RUN rm -f /usr/local/bin/composer

# Copy the composer vendor tree and recreate the phpcs/phpstan bin symlinks.
COPY --from=builder /opt/composer /opt/composer

# Parsers baked in the builder stage (see the bake step above).
COPY --from=builder /opt/tree-sitter-parsers /opt/tree-sitter-parsers
RUN ln -s /opt/composer/vendor/bin/phpcs   /usr/local/bin/phpcs && \
    ln -s /opt/composer/vendor/bin/phpstan /usr/local/bin/phpstan

# Asset directories are copied LAST so source-only changes don't invalidate
# any of the heavy layers above.
COPY config/            /opt/ai-pr-review/config/
COPY prompts/           /opt/ai-pr-review/prompts/
COPY language-profiles/ /opt/ai-pr-review/language-profiles/
# Third-party license texts for the bundled analyzers (shellcheck, semgrep,
# trufflehog, etc.). Required for redistribution of these tools inside the image.
COPY THIRD-PARTY-LICENSES/ /opt/ai-pr-review/THIRD-PARTY-LICENSES/
# Python engine source (pip-installed from builder via dist-packages COPY above).
COPY ai_pr_review/      /opt/ai-pr-review/ai_pr_review/
COPY pyproject.toml     /opt/ai-pr-review/pyproject.toml

# Run as non-root
RUN groupadd -r app --gid 1001 && \
    useradd -r -g app --uid 1001 -d /home/app -m app && \
    chown -R app:app /opt/ai-pr-review

# Allow git to operate on /workspace regardless of the host uid that owns it.
# Needed when the mounted workspace uid differs from the container's app uid
# (1001), which is common on self-hosted runners and local dev.
RUN git config --system --add safe.directory /workspace

USER 1001:1001

WORKDIR /workspace

# Point the Python engine at the asset directories (prompts/, language-profiles/,
# config/) copied to /opt/ai-pr-review. Without this var, runtime.py falls back
# to a dist-packages path that does not contain these directories.
ENV AI_PR_REVIEW_SCRIPT_DIR=/opt/ai-pr-review

# WORKDIR is the PR's checked-out tree. Without this var, `python3 -m` puts that
# directory first on sys.path, so a file in the PR such as ai_pr_review/__main__.py
# or yaml.py would run instead of the installed code, with the review's secrets in
# the environment. The checkout is data, never code.
ENV PYTHONSAFEPATH=1

# Load tree-sitter parsers from the image and never download one at review time.
# The job holds the provider API keys and the VCS token. The pack does not check
# a file again when it loads it from LIBS_DIR, so the build step checks each one.
# A parser that is missing from LIBS_DIR makes the pack try the manifest URL
# below, which does not exist, so the load fails at once and the engine skips
# that language (fail-soft) instead of fetching code.
ENV TREE_SITTER_LANGUAGE_PACK_LIBS_DIR=/opt/tree-sitter-parsers
ENV TREE_SITTER_LANGUAGE_PACK_MANIFEST_URL=file:///nonexistent/tree-sitter-language-pack-manifest.json

ENTRYPOINT ["python3", "-m", "ai_pr_review", "review"]
