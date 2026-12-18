"""Tests for ai_pr_review.pricing."""

from pathlib import Path

import pytest

from ai_pr_review.config import ReviewConfig
from ai_pr_review.pricing import (
    ModelRates,
    TokenEntry,
    _row_cost,
    compute_totals,
    emit_token_table,
    format_cost,
    load_pricing,
    model_pricing,
    parse_token_log_entry,
    token_cost_units,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_REAL_PRICING_FILE = _REPO_ROOT / "config" / "model-pricing.json"

_SAMPLE_PRICING = [
    {
        "patterns": ["claude-sonnet-4-6"],
        "display_name": "Sonnet 4.6",
        "input_rate": 3000000,
        "output_rate": 15000000,
        "cache_write_rate": 3750000,
        "cache_read_rate": 300000,
    }
]


def test_format_cost_zero() -> None:
    assert format_cost(0) == "$0.0000"


def test_format_cost_negative() -> None:
    """#1055: a negative amount keeps its magnitude and shows the sign first."""
    assert format_cost(-3070) == "-$0.3070"
    assert format_cost(-7200) == "-$0.7200"
    assert format_cost(-10000) == "-$1.0000"
    assert format_cost(-1) == "-$0.0001"


def test_format_cost_nonzero() -> None:
    # 10000 units = $1.0000
    assert format_cost(10000) == "$1.0000"


def test_format_cost_partial() -> None:
    assert format_cost(1) == "$0.0001"


def test_model_pricing_match() -> None:
    rates = model_pricing("claude-sonnet-4-6", _SAMPLE_PRICING)
    assert rates.display_name == "Sonnet 4.6"
    assert rates.input_rate == 3000000


def test_shipped_pricing_prices_gpt_6_3_astra() -> None:
    """gpt-6.3-astra needs its own row: no other row matches it, so it would price at zero."""
    import json
    from pathlib import Path

    data = json.loads((Path(__file__).parents[2] / "config" / "model-pricing.json").read_text())
    for model_id in (
        "gpt-6.3-astra", "gpt-6.3-astra-2026-12-01", "openai/gpt-6.3-astra",
        "openai.gpt-6.3-astra", "openai:gpt-6.3-astra", "us.openai.gpt-6.3-astra-2026-12-01",
    ):
        rates = model_pricing(model_id, data)
        assert rates.display_name == "GPT-6.3 Astra", model_id
        assert rates.input_rate == 8000000
        assert rates.output_rate == 40000000
        assert rates.cache_read_rate == 400000
    # A sibling variant is a different model with its own price. It must stay unpriced, so
    # `unpriced_models()` reports it, and a glued prefix is not this model either.
    for other in ("gpt-6.3-astra-pro", "gpt-6.3-astra-mini", "openai/gpt-6.3-astra-nano", "chatgpt-6.3-astra"):
        assert model_pricing(other, data).input_rate == 0, other
    # The older Astra row keeps its own rates.
    assert model_pricing("gpt-6-astra", data).input_rate == 10000000


def test_model_pricing_unknown_returns_zeros() -> None:
    rates = model_pricing("unknown-model-xyz", _SAMPLE_PRICING)
    assert rates.input_rate == 0
    assert rates.output_rate == 0


# --- token_cost_units (#848 item 5: single source of truth for the
# input/output/cache-terms arithmetic, shared by _row_cost and
# review.cost_ceiling's pre-flight estimators) ---

_RATES = ModelRates(
    display_name="Test Model",
    input_rate=100_000_000,   # 1 cost unit per input token
    output_rate=200_000_000,  # 2 cost units per output token
    cache_write_rate=50_000_000,   # 0.5 cost units per cache-write token
    cache_read_rate=10_000_000,    # 0.1 cost units per cache-read token
)
_UNKNOWN_RATES = ModelRates(display_name="Unknown", input_rate=0, output_rate=0)


def test_token_cost_units_known_rates() -> None:
    assert token_cost_units(_RATES, input_tokens=100, output_tokens=50) == 100 + 50 * 2


def test_token_cost_units_zero_rates_returns_none() -> None:
    assert token_cost_units(_UNKNOWN_RATES, input_tokens=100, output_tokens=50) is None


def test_token_cost_units_applies_cache_terms() -> None:
    # 100*1 + 50*2 + 40*0.5 + 200*0.1 = 100 + 100 + 20 + 20 = 240
    cost = token_cost_units(
        _RATES,
        input_tokens=100,
        output_tokens=50,
        cache_creation_tokens=40,
        cache_read_tokens=200,
    )
    assert cost == 240


def test_token_cost_units_cache_terms_default_to_zero() -> None:
    with_defaults = token_cost_units(_RATES, input_tokens=10, output_tokens=10)
    explicit_zero = token_cost_units(
        _RATES, input_tokens=10, output_tokens=10,
        cache_creation_tokens=0, cache_read_tokens=0,
    )
    assert with_defaults == explicit_zero


def test_row_cost_delegates_to_token_cost_units() -> None:
    """Regression guard for the _row_cost -> token_cost_units refactor: the
    token-table's row cost must stay numerically identical."""
    entry = TokenEntry(
        agent="code-reviewer", model="claude-sonnet-4-6",
        input_tokens=1000, output_tokens=500,
        cache_creation_tokens=200, cache_read_tokens=300,
    )
    rates = model_pricing("claude-sonnet-4-6", _SAMPLE_PRICING)
    assert _row_cost(entry, rates) == token_cost_units(
        rates,
        input_tokens=entry.input_tokens,
        output_tokens=entry.output_tokens,
        cache_creation_tokens=entry.cache_creation_tokens,
        cache_read_tokens=entry.cache_read_tokens,
    )


def test_emit_token_table_no_cache() -> None:
    log = [
        TokenEntry(agent="code-reviewer", model="claude-sonnet-4-6", input_tokens=1000, output_tokens=500),
    ]
    table = emit_token_table(log, _SAMPLE_PRICING)
    assert "| Agent |" in table
    assert "code-reviewer" in table
    assert "Sonnet 4.6" in table
    # 6-column: no Cache Write / Cache Read columns
    assert "Cache Write" not in table


def test_emit_token_table_with_cache() -> None:
    log = [
        TokenEntry(
            agent="security-reviewer",
            model="claude-sonnet-4-6",
            input_tokens=1000,
            output_tokens=500,
            cache_creation_tokens=200,
            cache_read_tokens=50,
        ),
    ]
    table = emit_token_table(log, _SAMPLE_PRICING)
    assert "Cache Write" in table
    assert "Cache Read" in table


def test_emit_token_table_total_row() -> None:
    log = [
        TokenEntry(agent="a1", model="claude-sonnet-4-6", input_tokens=100, output_tokens=50),
        TokenEntry(agent="a2", model="claude-sonnet-4-6", input_tokens=200, output_tokens=100),
    ]
    table = emit_token_table(log, _SAMPLE_PRICING)
    assert "**Total**" in table


def test_parse_token_log_entry() -> None:
    entry = "code-reviewer: model=claude-sonnet-4-6 input=1000 output=500 cache_creation=100 cache_read=50"
    te = parse_token_log_entry(entry)
    assert te is not None
    assert te.agent == "code-reviewer"
    assert te.model == "claude-sonnet-4-6"
    assert te.input_tokens == 1000
    assert te.output_tokens == 500
    assert te.cache_creation_tokens == 100
    assert te.cache_read_tokens == 50


def test_emit_token_table_max_output_tokens_shown() -> None:
    log = [
        TokenEntry(
            agent="code-reviewer",
            model="claude-sonnet-4-6",
            input_tokens=1000,
            output_tokens=1234,
            max_output_tokens=16384,
        ),
    ]
    table = emit_token_table(log, _SAMPLE_PRICING)
    assert "1234 / 16384" in table
    # Total row must use raw integer, not the formatted "N / cap" string
    total_line = next(line for line in table.splitlines() if "**Total**" in line)
    assert "**1234**" in total_line
    assert "16384" not in total_line


def test_emit_token_table_max_output_tokens_zero_omitted() -> None:
    log = [
        TokenEntry(
            agent="code-reviewer",
            model="claude-sonnet-4-6",
            input_tokens=1000,
            output_tokens=500,
            max_output_tokens=0,
        ),
    ]
    table = emit_token_table(log, _SAMPLE_PRICING)
    assert " / " not in table


def test_emit_token_table_context_enrichment_row() -> None:
    log = [
        TokenEntry(agent="a", model="claude-sonnet-4-6", input_tokens=100, output_tokens=50),
    ]
    table = emit_token_table(log, _SAMPLE_PRICING, context_tokens=2048)
    assert "Context enrichment" in table
    assert "2048" in table
    assert "*(context)*" in table


def test_emit_token_table_context_enrichment_zero_omitted() -> None:
    log = [
        TokenEntry(agent="a", model="claude-sonnet-4-6", input_tokens=100, output_tokens=50),
    ]
    table = emit_token_table(log, _SAMPLE_PRICING, context_tokens=0)
    assert "Context enrichment" not in table


def test_emit_token_table_sarif_row() -> None:
    log = [
        TokenEntry(agent="a", model="claude-sonnet-4-6", input_tokens=100, output_tokens=50),
    ]
    table = emit_token_table(log, _SAMPLE_PRICING, sarif_elapsed_s=0.34)
    assert "SARIF ingestion" in table
    assert "0.34s" in table
    assert "*(timing)*" in table


def test_emit_token_table_sarif_none_omitted() -> None:
    log = [
        TokenEntry(agent="a", model="claude-sonnet-4-6", input_tokens=100, output_tokens=50),
    ]
    table = emit_token_table(log, _SAMPLE_PRICING, sarif_elapsed_s=None)
    assert "SARIF ingestion" not in table


def test_emit_token_table_baseline_6col_unchanged() -> None:
    """Default params produce byte-for-byte identical 6-col output (story 4-3 guardrail)."""
    log = [
        TokenEntry(agent="code-reviewer", model="claude-sonnet-4-6", input_tokens=1000, output_tokens=500),
    ]
    expected = (
        "| Agent | Model | Input | Output | Total | Est. Cost |\n"
        "|-------|-------|------:|-------:|------:|----------:|\n"
        "| code-reviewer | Sonnet 4.6 | 1000 | 500 | 1500 | $0.0105 |\n"
        "| **Total** | | **1000** | **500** | **1500** | **$0.0105** |"
    )
    assert emit_token_table(log, _SAMPLE_PRICING) == expected


def test_emit_token_table_baseline_8col_unchanged() -> None:
    """Default params produce byte-for-byte identical 8-col output (story 4-3 guardrail)."""
    log = [
        TokenEntry(
            agent="security-reviewer",
            model="claude-sonnet-4-6",
            input_tokens=1000,
            output_tokens=500,
            cache_creation_tokens=200,
            cache_read_tokens=50,
        ),
    ]
    expected = (
        "| Agent | Model | Input | Output | Cache Write | Cache Read | Total | Est. Cost |\n"
        "|-------|-------|------:|-------:|------------:|-----------:|------:|----------:|\n"
        "| security-reviewer | Sonnet 4.6 | 1000 | 500 | 200 | 50 | 1750 | $0.0112 |\n"
        "| **Total** | | **1000** | **500** | **200** | **50** | **1750** | **$0.0112** |"
    )
    assert emit_token_table(log, _SAMPLE_PRICING) == expected


# ---------------------------------------------------------------------------
# compute_totals() — #758 anti-drift guard: the compact review-comment line
# and the full table's Total row must always agree, since both derive from
# this one function rather than two independently-maintained accumulators.
# ---------------------------------------------------------------------------


def test_compute_totals_matches_table_total_row_6col() -> None:
    log = [
        TokenEntry(agent="code-reviewer", model="claude-sonnet-4-6", input_tokens=1000, output_tokens=500),
    ]
    totals = compute_totals(log, _SAMPLE_PRICING)
    table = emit_token_table(log, _SAMPLE_PRICING)
    total_line = [ln for ln in table.splitlines() if "**Total**" in ln][0]

    assert f"**{totals.input_tokens}**" in total_line
    assert f"**{totals.output_tokens}**" in total_line
    assert f"**{totals.grand_total}**" in total_line
    total_cost_str = format_cost(totals.cost_units) + ("+" if totals.any_unknown else "")
    assert f"**{total_cost_str}**" in total_line


def test_compute_totals_matches_table_total_row_8col() -> None:
    log = [
        TokenEntry(
            agent="security-reviewer",
            model="claude-sonnet-4-6",
            input_tokens=1000,
            output_tokens=500,
            cache_creation_tokens=200,
            cache_read_tokens=50,
        ),
    ]
    totals = compute_totals(log, _SAMPLE_PRICING)
    table = emit_token_table(log, _SAMPLE_PRICING)
    total_line = [ln for ln in table.splitlines() if "**Total**" in ln][0]

    assert f"**{totals.input_tokens}**" in total_line
    assert f"**{totals.output_tokens}**" in total_line
    assert f"**{totals.cache_creation_tokens}**" in total_line
    assert f"**{totals.cache_read_tokens}**" in total_line
    assert f"**{totals.grand_total}**" in total_line
    total_cost_str = format_cost(totals.cost_units) + ("+" if totals.any_unknown else "")
    assert f"**{total_cost_str}**" in total_line


def test_compute_totals_agent_count_excludes_judge_pass() -> None:
    log = [
        TokenEntry(agent="code-reviewer", model="claude-sonnet-4-6", input_tokens=100, output_tokens=50),
        TokenEntry(agent="security-reviewer", model="claude-sonnet-4-6", input_tokens=100, output_tokens=50),
        TokenEntry(agent="judge-pass", model="claude-sonnet-4-6", input_tokens=100, output_tokens=50),
    ]
    totals = compute_totals(log, _SAMPLE_PRICING)
    assert totals.agent_count == 2
    # Tokens/cost still include the judge-pass row.
    assert totals.input_tokens == 300


def test_compute_totals_models_first_seen_order_unique() -> None:
    log = [
        TokenEntry(agent="a", model="claude-sonnet-4-6", input_tokens=10, output_tokens=5),
        TokenEntry(agent="b", model="claude-sonnet-4-6", input_tokens=10, output_tokens=5),
        TokenEntry(agent="c", model="claude-opus-9", input_tokens=10, output_tokens=5),
    ]
    totals = compute_totals(log, _SAMPLE_PRICING)
    assert totals.models == ("Sonnet 4.6", "claude-opus-9")


def test_compute_totals_any_unknown_true_for_unpriced_model() -> None:
    log = [
        TokenEntry(agent="a", model="some-unpriced-model", input_tokens=10, output_tokens=5),
    ]
    totals = compute_totals(log, _SAMPLE_PRICING)
    assert totals.any_unknown is True


def test_compute_totals_empty_log() -> None:
    totals = compute_totals([], _SAMPLE_PRICING)
    assert totals.grand_total == 0
    assert totals.agent_count == 0
    assert totals.models == ()
    assert totals.any_unknown is False


def test_emit_token_table_supplementary_rows_8col_column_count() -> None:
    log = [
        TokenEntry(
            agent="a",
            model="claude-sonnet-4-6",
            input_tokens=100,
            output_tokens=50,
            cache_creation_tokens=10,
            cache_read_tokens=5,
        ),
    ]
    table = emit_token_table(log, _SAMPLE_PRICING, context_tokens=512, sarif_elapsed_s=0.5)
    lines = table.splitlines()
    header_pipes = lines[0].count("|")
    for line in lines[4:]:  # supplementary rows after Total
        assert line.count("|") == header_pipes, f"Column mismatch in supplementary row: {line!r}"


def test_emit_token_table_max_output_tokens_8col_total_row() -> None:
    log = [
        TokenEntry(
            agent="a",
            model="claude-sonnet-4-6",
            input_tokens=1000,
            output_tokens=1234,
            cache_creation_tokens=200,
            cache_read_tokens=50,
            max_output_tokens=16384,
        ),
    ]
    table = emit_token_table(log, _SAMPLE_PRICING)
    assert "1234 / 16384" in table
    total_line = [ln for ln in table.splitlines() if "**Total**" in ln][0]
    assert "1234 / 16384" not in total_line
    assert "**1234**" in total_line


def test_emit_token_table_sarif_zero_elapsed_shown() -> None:
    """sarif_elapsed_s=0.0 is not None — row must appear."""
    log = [
        TokenEntry(agent="a", model="claude-sonnet-4-6", input_tokens=100, output_tokens=50),
    ]
    table = emit_token_table(log, _SAMPLE_PRICING, sarif_elapsed_s=0.0)
    assert "SARIF ingestion" in table
    assert "0.00s" in table


def test_emit_token_table_sarif_nan_omitted() -> None:
    """sarif_elapsed_s=float('nan') must not produce a row (non-finite guard)."""
    log = [
        TokenEntry(agent="a", model="claude-sonnet-4-6", input_tokens=100, output_tokens=50),
    ]
    table = emit_token_table(log, _SAMPLE_PRICING, sarif_elapsed_s=float("nan"))
    assert "SARIF ingestion" not in table
    assert "nan" not in table


# ---------------------------------------------------------------------------
# Default-model / pricing-table parity
#
# model_pricing() matches model IDs against regex patterns in
# config/model-pricing.json. A provider default swapped in config.py without
# a matching pricing entry silently falls through to zero rates, rendering
# "n/a" in every token-cost table. These tests load the real pricing file and
# cross-check it against the real resolved provider defaults so a future
# default-model bump can't reintroduce that silent failure.
# ---------------------------------------------------------------------------

def test_anthropic_standard_default_has_pricing_entry() -> None:
    pricing_data = load_pricing(str(_REAL_PRICING_FILE))
    cfg = ReviewConfig(provider="anthropic").resolve_models()
    rates = model_pricing(cfg.model_standard, pricing_data)
    assert rates.input_rate > 0, (
        f"No pricing entry matches the resolved anthropic standard default "
        f"{cfg.model_standard!r}; the token-cost table would show 'n/a'."
    )
    assert rates.output_rate > 0


def test_anthropic_premium_default_has_pricing_entry() -> None:
    pricing_data = load_pricing(str(_REAL_PRICING_FILE))
    cfg = ReviewConfig(provider="anthropic").resolve_models()
    rates = model_pricing(cfg.model_premium, pricing_data)
    assert rates.input_rate > 0
    assert rates.output_rate > 0


def test_bedrock_proxy_standard_default_has_pricing_entry() -> None:
    """Regression lock: the bedrock-proxy standard default must also resolve to a real rate."""
    pricing_data = load_pricing(str(_REAL_PRICING_FILE))
    cfg = ReviewConfig(provider="bedrock-proxy").resolve_models()
    rates = model_pricing(cfg.model_standard, pricing_data)
    assert rates.input_rate > 0, (
        f"No pricing entry matches the resolved bedrock-proxy standard default "
        f"{cfg.model_standard!r}; the token-cost table would show 'n/a'."
    )
    assert rates.output_rate > 0


@pytest.mark.parametrize("provider", ["openai", "google", "bedrock-proxy"])
def test_other_provider_defaults_have_pricing_entries(provider: str) -> None:
    """An unpriced default is excluded from the AI_MAX_COST_USD pre-flight total
    (review/cost_ceiling.py), so a default with no pricing row silently turns
    the ceiling off for that agent. Every provider default must be priced."""
    pricing_data = load_pricing(str(_REAL_PRICING_FILE))
    cfg = ReviewConfig(provider=provider).resolve_models()
    for model_id in (cfg.model_standard, cfg.model_premium):
        rates = model_pricing(model_id, pricing_data)
        assert rates.input_rate > 0, f"no pricing entry for {provider} default {model_id!r}"
        assert rates.output_rate > 0


@pytest.mark.parametrize(
    ("model_id", "display_name", "input_rate", "output_rate"),
    [
        ("gpt-6-luna", "GPT-6 Luna", 100000, 500000),
        ("gpt-6-sol", "GPT-6 Sol", 2000000, 10000000),
        ("gpt-6.1-sol", "GPT-6.1 Sol", 2000000, 10000000),
        ("gpt-6-astra", "GPT-6 Astra", 10000000, 50000000),
        ("gpt-5.6-luna", "GPT-5.6 Luna", 200000, 1200000),
        ("gpt-5.6-terra", "GPT-5.6 Terra", 2000000, 12000000),
        ("gpt-5.6-sol", "GPT-5.6 Sol", 4000000, 20000000),
        # Priced at the 2027-01-01 rate, not the intro rate, so the cost
        # ceiling never under-estimates.
        ("gemini-3.8-flash", "Gemini 3.8 Flash", 1500000, 7500000),
        ("gemini-3.5-flash-lite", "Gemini 3.5 Flash Lite", 300000, 2500000),
    ],
)
def test_new_provider_rows_priced_and_labeled(
    model_id: str, display_name: str, input_rate: int, output_rate: int
) -> None:
    """Each new row must win over its neighbors (for example, gpt-5.6-luna must
    not fall through to the GPT-5 row, and gemini-3.5-flash-lite must not be
    caught by a Flash row)."""
    pricing_data = load_pricing(str(_REAL_PRICING_FILE))
    rates = model_pricing(model_id, pricing_data)
    assert rates.display_name == display_name
    assert rates.input_rate == input_rate
    assert rates.output_rate == output_rate


def test_opus_5_5_priced_separately_from_opus_5() -> None:
    """Regression lock: claude-opus-5-5 must NOT fall through to the "claude-opus-5"
    pattern (a bare substring/prefix match would price it at Opus 5's higher rate --
    $5/$25 instead of the real $4/$20 -- silently overstating every Opus 5.5 review's
    cost by 25%)."""
    pricing_data = load_pricing(str(_REAL_PRICING_FILE))
    opus_5_5 = model_pricing("claude-opus-5-5", pricing_data)
    opus_5 = model_pricing("claude-opus-5", pricing_data)
    assert opus_5_5.display_name == "Opus 5.5"
    assert opus_5_5.input_rate == 4000000
    assert opus_5_5.output_rate == 20000000
    assert opus_5.display_name == "Opus 5"
    assert opus_5.input_rate == 5000000
    assert opus_5.output_rate == 25000000


def test_opus_5_5_priced_separately_with_provider_prefix() -> None:
    """Regression lock: the anchored Opus 5 pattern must not eat a provider-prefixed
    Opus 5.5 id either."""
    pricing_data = load_pricing(str(_REAL_PRICING_FILE))
    rates = model_pricing("global.anthropic.claude-opus-5-5", pricing_data)
    assert rates.display_name == "Opus 5.5"
    assert rates.input_rate == 4000000


def test_opus_5_5_anchor_does_not_match_hypothetical_sibling() -> None:
    """Regression lock (review-caught): the new Opus 5.5 patterns must themselves
    be anchored -- an unanchored "claude-opus-5-5" would also match a hypothetical
    future "claude-opus-5-50"-style id and mis-price it as Opus 5.5, the exact
    failure mode this PR fixes for the Opus 5 row, just left open one row down.
    It falls through to the Opus 5 row instead (the same multi-digit-suffix
    tolerance that keeps a dated Opus 5 snapshot priced -- see the next test),
    which is the important thing: NOT Opus 5.5's lower rate."""
    pricing_data = load_pricing(str(_REAL_PRICING_FILE))
    rates = model_pricing("claude-opus-5-50", pricing_data)
    assert rates.display_name != "Opus 5.5"


def test_opus_5_dated_snapshot_still_priced_as_opus_5() -> None:
    """Regression lock (review-caught): the Opus 5 anchor excludes only a single
    trailing version digit (e.g. "-9"), not a dated-snapshot-style multi-digit
    suffix ("-20260915", Anthropic's own model-naming convention) -- a stricter
    anchor would silently drop pricing entirely for anyone pinning a dated Opus 5
    snapshot via AI_MODEL_STANDARD/AI_MODEL_PREMIUM."""
    pricing_data = load_pricing(str(_REAL_PRICING_FILE))
    rates = model_pricing("claude-opus-5-20260915", pricing_data)
    assert rates.display_name == "Opus 5"
    assert rates.input_rate == 5000000


def test_emit_token_table_sarif_inf_omitted() -> None:
    """sarif_elapsed_s=float('inf') must not produce a row (non-finite guard)."""
    log = [
        TokenEntry(agent="a", model="claude-sonnet-4-6", input_tokens=100, output_tokens=50),
    ]
    table = emit_token_table(log, _SAMPLE_PRICING, sarif_elapsed_s=float("inf"))
    assert "SARIF ingestion" not in table
    assert "inf" not in table


def test_emit_token_table_supplementary_rows_not_in_total_cost() -> None:
    log = [
        TokenEntry(agent="a1", model="claude-sonnet-4-6", input_tokens=100, output_tokens=50),
        TokenEntry(agent="a2", model="claude-sonnet-4-6", input_tokens=200, output_tokens=100),
    ]
    base_table = emit_token_table(log, _SAMPLE_PRICING)
    augmented_table = emit_token_table(
        log, _SAMPLE_PRICING, context_tokens=500, sarif_elapsed_s=1.5
    )
    # Extract Total row from each; cost should be identical
    base_total_line = next(ln for ln in base_table.splitlines() if "**Total**" in ln)
    aug_total_line = next(ln for ln in augmented_table.splitlines() if "**Total**" in ln)
    assert base_total_line == aug_total_line
    # Raw token totals unchanged
    assert "**150**" in aug_total_line  # total_out = 150
    assert "**300**" in aug_total_line  # total_in = 300


# ---------------------------------------------------------------------------
# E4.S3: effective_max_tokens in _build_token_table_accordion
# ---------------------------------------------------------------------------

def test_build_token_table_accordion_effective_max_tokens(tmp_path: object) -> None:
    """effective_max_tokens overrides the roster default in the output cap column."""
    from pathlib import Path
    from unittest.mock import patch as _patch

    from ai_pr_review.agents.dispatch import AgentResult, TokenUsage

    ar = AgentResult(
        name="code-reviewer",
        output="findings output",
        token_log=TokenUsage(
            input=100, output=80, cache_creation=0, cache_read=0, model="claude-sonnet-4-6"
        ),
        truncated=False,
        elapsed_ms=1000,
        context_tokens_used=0,
    )

    # Patch load_pricing at its source module; script_dir is arbitrary (pricing file not read)
    import ai_pr_review.review.reporting as _reporting
    with _patch("ai_pr_review.pricing.load_pricing", return_value=_SAMPLE_PRICING):
        result = _reporting.build_token_table_accordion(
            [ar],
            None,
            Path("."),
            effective_max_tokens=4096,
        )
    # The output cell should render "80 / 4096" not "80 / 16384" (roster default)
    assert "80 / 4096" in result
    assert "80 / 16384" not in result


def test_build_token_table_accordion_falls_back_to_roster_default() -> None:
    """When effective_max_tokens=0, the roster default is used."""
    from pathlib import Path
    from unittest.mock import patch as _patch

    from ai_pr_review.agents.dispatch import AgentResult, TokenUsage
    from ai_pr_review.agents.roster import AGENTS

    roster_cap = next(s.max_output_tokens for s in AGENTS if s.name == "code-reviewer")

    ar = AgentResult(
        name="code-reviewer",
        output="findings output",
        token_log=TokenUsage(
            input=100, output=80, cache_creation=0, cache_read=0, model="claude-sonnet-4-6"
        ),
        truncated=False,
        elapsed_ms=1000,
        context_tokens_used=0,
    )

    import ai_pr_review.review.reporting as _reporting
    with _patch("ai_pr_review.pricing.load_pricing", return_value=_SAMPLE_PRICING):
        result = _reporting.build_token_table_accordion([ar], None, Path("."), effective_max_tokens=0)
    assert f"80 / {roster_cap}" in result


def test_sonnet_5_5_priced_and_labeled_separately_from_sonnet_5() -> None:
    """Regression lock: an unanchored "claude-sonnet-5" pattern also matches
    claude-sonnet-5-5, so it would be labeled "Sonnet 5" in the token table (same
    rates today, but any future price difference would be silently wrong)."""
    pricing_data = load_pricing(str(_REAL_PRICING_FILE))
    sonnet_5_5 = model_pricing("claude-sonnet-5-5", pricing_data)
    sonnet_5 = model_pricing("claude-sonnet-5", pricing_data)
    assert sonnet_5_5.display_name == "Sonnet 5.5"
    assert sonnet_5_5.input_rate == 2000000
    assert sonnet_5_5.output_rate == 10000000
    # Anthropic's pricing page: a Sonnet 5.5 cache hit is $0.10 per million
    # tokens (0.05x the input price), half of Sonnet 5's $0.20.
    assert sonnet_5_5.cache_read_rate == 100000
    assert sonnet_5.cache_read_rate == 200000
    assert sonnet_5.display_name == "Sonnet 5"


def test_sonnet_5_5_priced_separately_with_provider_prefix() -> None:
    pricing_data = load_pricing(str(_REAL_PRICING_FILE))
    assert model_pricing("us.anthropic.claude-sonnet-5-5", pricing_data).display_name == "Sonnet 5.5"
    assert model_pricing("us.anthropic.claude-sonnet-5", pricing_data).display_name == "Sonnet 5"


def test_sonnet_5_5_anchor_does_not_match_hypothetical_sibling() -> None:
    """The Sonnet 5.5 patterns must be anchored like the Opus 5.5 ones, so a future
    "claude-sonnet-5-50"-style id is not mis-priced as Sonnet 5.5."""
    pricing_data = load_pricing(str(_REAL_PRICING_FILE))
    assert model_pricing("claude-sonnet-5-50", pricing_data).display_name != "Sonnet 5.5"


def test_sonnet_5_dated_snapshot_still_priced_as_sonnet_5() -> None:
    pricing_data = load_pricing(str(_REAL_PRICING_FILE))
    assert model_pricing("claude-sonnet-5-20260601", pricing_data).display_name == "Sonnet 5"


# --- Opus 5.5, Sonnet 5.5, Haiku 5.5: golden prices from Anthropic's pricing page
# (https://platform.claude.com/docs/en/about-claude/pricing, fetched 2026-10-08).
# Cost units are $0.0001, so $1.00 is 10_000 units. ---

_MILLION = 1_000_000


def _real_rates(model_id: str) -> ModelRates:
    return model_pricing(model_id, load_pricing(str(_REAL_PRICING_FILE)))


def test_opus_5_5_golden_prices() -> None:
    rates = _real_rates("claude-opus-5-5")
    # $4 in, $20 out per million tokens.
    assert token_cost_units(rates, input_tokens=_MILLION, output_tokens=0) == 40_000
    assert token_cost_units(rates, input_tokens=0, output_tokens=_MILLION) == 200_000
    # $5 5-minute cache write, $0.20 cache hit.
    assert token_cost_units(
        rates, input_tokens=0, output_tokens=0, cache_creation_tokens=_MILLION,
    ) == 50_000
    assert token_cost_units(
        rates, input_tokens=0, output_tokens=0, cache_read_tokens=_MILLION,
    ) == 2_000


def test_sonnet_5_5_golden_prices() -> None:
    rates = _real_rates("claude-sonnet-5-5")
    # $2 in, $10 out, $2.50 cache write, $0.10 cache hit per million tokens.
    assert token_cost_units(rates, input_tokens=_MILLION, output_tokens=0) == 20_000
    assert token_cost_units(rates, input_tokens=0, output_tokens=_MILLION) == 100_000
    assert token_cost_units(
        rates, input_tokens=0, output_tokens=0, cache_creation_tokens=_MILLION,
    ) == 25_000
    assert token_cost_units(
        rates, input_tokens=0, output_tokens=0, cache_read_tokens=_MILLION,
    ) == 1_000


def test_sonnet_5_5_has_no_long_prompt_tier() -> None:
    """Only Haiku 5.5 is priced by prompt length. A 2M-token Sonnet 5.5 call
    costs exactly twice a 1M-token one."""
    rates = _real_rates("claude-sonnet-5-5")
    assert rates.long_prompt is None
    one = token_cost_units(rates, input_tokens=_MILLION, output_tokens=0)
    two = token_cost_units(rates, input_tokens=2 * _MILLION, output_tokens=0)
    assert one is not None and two == 2 * one


def test_haiku_5_5_priced_and_labeled() -> None:
    pricing_data = load_pricing(str(_REAL_PRICING_FILE))
    for model_id in (
        "claude-haiku-5-5",
        "claude-haiku-5.5",
        "anthropic.claude-haiku-5-5",
        "us.anthropic.claude-haiku-5-5",
        "claude-haiku-5-5-20261001",
    ):
        assert model_pricing(model_id, pricing_data).display_name == "Haiku 5.5", model_id


def test_haiku_5_5_anchor_does_not_match_hypothetical_sibling() -> None:
    """Same anchoring as the Sonnet and Opus 5.5 rows: "claude-haiku-5-59" must
    stay unpriced, not silently priced as Haiku 5.5."""
    rates = _real_rates("claude-haiku-5-59")
    assert rates.display_name != "Haiku 5.5"
    assert token_cost_units(rates, input_tokens=1, output_tokens=1) is None


def test_haiku_4_5_still_priced_as_haiku_4_5() -> None:
    rates = _real_rates("claude-haiku-4-5")
    assert rates.display_name == "Haiku 4.5"
    assert rates.input_rate == 1_000_000
    assert rates.long_prompt is None


def test_haiku_5_5_short_prompt_golden_prices() -> None:
    """Prompt up to 100,000 tokens: $0.10 in, $0.50 out, $0.125 cache write,
    $0.01 cache hit per million tokens."""
    rates = _real_rates("claude-haiku-5-5")
    # 100,000 input tokens is NOT over the threshold: $0.01 in plus
    # 100,000 output tokens at $0.50 per million = $0.05.
    assert token_cost_units(rates, input_tokens=100_000, output_tokens=100_000) == 100 + 500
    assert token_cost_units(
        rates, input_tokens=0, output_tokens=0, cache_creation_tokens=80_000,
    ) == 100
    assert token_cost_units(
        rates, input_tokens=0, output_tokens=0, cache_read_tokens=50_000,
    ) == 5


def test_haiku_5_5_long_prompt_golden_prices() -> None:
    """Prompt over 100,000 tokens: $0.50 in, $2.50 out, $0.625 cache write,
    $0.05 cache hit per million tokens. The output rate also rises."""
    rates = _real_rates("claude-haiku-5-5")
    # 200,000 in at $0.50/M = $0.10 (1,000 units), 100,000 out at $2.50/M =
    # $0.25 (2,500 units).
    assert token_cost_units(rates, input_tokens=200_000, output_tokens=100_000) == 1_000 + 2_500
    # 200,000 cache-read tokens at $0.05/M = $0.01 (100 units).
    assert token_cost_units(
        rates, input_tokens=0, output_tokens=0, cache_read_tokens=200_000,
    ) == 100


def test_haiku_5_5_tier_boundary_is_strictly_over_100k() -> None:
    rates = _real_rates("claude-haiku-5-5")
    at_threshold = token_cost_units(rates, input_tokens=100_000, output_tokens=100_000)
    just_over = token_cost_units(rates, input_tokens=100_001, output_tokens=100_000)
    assert at_threshold == 600
    # 100,001 in at $0.50/M floors to 500 units, plus 100,000 out at $2.50/M.
    assert just_over == 500 + 2_500


def test_haiku_5_5_cached_tokens_count_toward_the_tier() -> None:
    """Cached tokens are part of the prompt, so 60,000 input plus 60,000 cache
    read is a 120,000-token prompt and uses the long-prompt rates."""
    rates = _real_rates("claude-haiku-5-5")
    cost = token_cost_units(
        rates, input_tokens=60_000, output_tokens=0, cache_read_tokens=60_000,
    )
    # 60,000 in at $0.50/M = 300 units, 60,000 cache read at $0.05/M = 30 units.
    assert cost == 300 + 30


def test_token_row_applies_the_tier_per_call() -> None:
    """A token-log row is one call, so _row_cost uses that call's own size."""
    rates = _real_rates("claude-haiku-5-5")
    small = TokenEntry(agent="a", model="claude-haiku-5-5", input_tokens=90_000, output_tokens=1_000)
    big = TokenEntry(agent="b", model="claude-haiku-5-5", input_tokens=150_000, output_tokens=1_000)
    assert _row_cost(small, rates) == token_cost_units(rates, input_tokens=90_000, output_tokens=1_000)
    assert _row_cost(big, rates) == token_cost_units(rates, input_tokens=150_000, output_tokens=1_000)
    # Two 90,000-token calls are each under the threshold, so the log total is
    # twice one row, not a long-prompt charge on a summed 180,000.
    totals = compute_totals([small, small], load_pricing(str(_REAL_PRICING_FILE)))
    assert totals.cost_units == 2 * (_row_cost(small, rates) or 0)


def test_unpriced_model_still_returns_none() -> None:
    """The fail-closed signal the eval spend guard depends on: a model with no
    pricing row has zero rates and token_cost_units returns None."""
    assert token_cost_units(_real_rates("claude-haiku-9-9"), input_tokens=1, output_tokens=1) is None


@pytest.mark.parametrize(
    "bad_tier",
    [
        "not an object",
        {"threshold": 0, "input_rate": 500000, "output_rate": 2500000},
        {"threshold": 100000, "input_rate": 0, "output_rate": 2500000},
        {"threshold": 100000, "input_rate": 500000, "output_rate": 0},
        {"input_rate": 500000, "output_rate": 2500000},
        {},
    ],
)
def test_malformed_long_prompt_tier_makes_the_model_unpriced(
    bad_tier: object, capsys: pytest.CaptureFixture[str],
) -> None:
    """A present-but-unusable long_prompt tier must not fall back to the base
    rates, which would under-count a model that is dearer for long prompts."""
    data: list[dict[str, object]] = [
        {
            "patterns": ["claude-test-tier"],
            "display_name": "Test Tier",
            "input_rate": 100000,
            "output_rate": 500000,
            "long_prompt": bad_tier,
        }
    ]
    rates = model_pricing("claude-test-tier", data)
    assert token_cost_units(rates, input_tokens=1, output_tokens=1) is None
    assert "malformed long_prompt" in capsys.readouterr().err


def test_entry_without_long_prompt_key_is_unchanged() -> None:
    rates = model_pricing("claude-sonnet-4-6", _SAMPLE_PRICING)
    assert rates.long_prompt is None
    assert token_cost_units(rates, input_tokens=_MILLION, output_tokens=0) == 30_000


def test_pricing_file_golden_snapshot_matches_the_official_page() -> None:
    """One table that mirrors the published page for the three models this repo
    uses by default or evaluates. If Anthropic changes a price, update the page
    snapshot here and the JSON together. The check reads dollars per million
    tokens from the JSON rates (rate / 1,000,000)."""
    expected = {
        # model id: (input, output, cache write 5m, cache hit)
        "claude-opus-5-5": (4.0, 20.0, 5.0, 0.20),
        "claude-sonnet-5-5": (2.0, 10.0, 2.50, 0.10),
        "claude-haiku-5-5": (0.10, 0.50, 0.125, 0.01),
    }
    for model_id, (inp, out, cw, cr) in expected.items():
        rates = _real_rates(model_id)
        assert rates.input_rate / _MILLION == pytest.approx(inp), model_id
        assert rates.output_rate / _MILLION == pytest.approx(out), model_id
        assert rates.cache_write_rate / _MILLION == pytest.approx(cw), model_id
        assert rates.cache_read_rate / _MILLION == pytest.approx(cr), model_id
    long_prompt = _real_rates("claude-haiku-5-5").long_prompt
    assert long_prompt is not None
    assert long_prompt.threshold == 100_000
    assert long_prompt.input_rate / _MILLION == pytest.approx(0.50)
    assert long_prompt.output_rate / _MILLION == pytest.approx(2.50)
    assert long_prompt.cache_write_rate / _MILLION == pytest.approx(0.625)
    assert long_prompt.cache_read_rate / _MILLION == pytest.approx(0.05)


def test_model_pricing_reads_context_window() -> None:
    """#1056: an optional context_window comes through, absent means 0."""
    data = [
        {"patterns": ["with-window"], "display_name": "W", "input_rate": 1,
         "output_rate": 1, "context_window": 1_000_000},
        {"patterns": ["no-window"], "display_name": "N", "input_rate": 1, "output_rate": 1},
    ]
    from ai_pr_review.pricing import model_pricing

    assert model_pricing("with-window", data).context_window == 1_000_000
    assert model_pricing("no-window", data).context_window == 0
    assert model_pricing("unknown", data).context_window == 0


def test_bundled_pricing_has_verified_context_windows() -> None:
    """The three Claude 5.5 models list a 1M token window (Anthropic models overview)."""
    from pathlib import Path

    from ai_pr_review.pricing import load_pricing, model_pricing

    path = Path(__file__).resolve().parents[2] / "config" / "model-pricing.json"
    data = load_pricing(str(path))
    for model in ("claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5"):
        assert model_pricing(model, data).context_window == 1_000_000, model
