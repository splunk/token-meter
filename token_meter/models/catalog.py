"""Bounded built-in model catalog, provider aliases, and dated price data."""

import re


MODEL_PRICE_FIELDS = ("input", "output", "cache_write", "cache_read")
MODEL_PROVIDER_IDS = ("anthropic", "openai", "cursor", "opencode", "google", "xai")
LEGACY_PROVIDER_TO_MODEL_PROVIDER = {
    "claude": "anthropic",
    "codex": "openai",
    "cursor": "cursor",
    "opencode": "opencode",
    "grok": "xai",
}
MODEL_PROVIDER_TO_SETTINGS_PROVIDER = {
    **{
        model_provider: legacy_provider
        for legacy_provider, model_provider in LEGACY_PROVIDER_TO_MODEL_PROVIDER.items()
    },
    # Google has no legacy runtime alias; its settings namespace is its own id.
    "google": "google",
}
MODEL_PRICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/+-]{0,159}$")
BUILTIN_PRICE_REVIEWED_ON = "2026-12-23"
BUILTIN_PRICE_SOURCES = (
    {
        "provider": "anthropic",
        "label": "Anthropic API pricing",
        "url": "https://platform.claude.com/docs/en/about-claude/pricing",
    },
    {
        "provider": "openai",
        "label": "OpenAI model pricing",
        "url": "https://developers.openai.com/api/docs/models/compare",
    },
    {
        "provider": "cursor",
        "label": "Grok Build (Cursor) Models & Pricing",
        "url": "https://docs.grok.com/build/agents-window/models-and-pricing",
    },
    # Gemini rows were checked against this page on 2026-10-22.
    {
        "provider": "google",
        "label": "Gemini Developer API pricing",
        "url": "https://ai.google.dev/gemini-api/docs/pricing",
    },
    # xAI rows were checked against this page on 2026-11-03.
    {
        "provider": "xai",
        "label": "xAI API models",
        "url": "https://docs.x.ai/docs/models",
    },
)


ANTHROPIC_PRICE = {
    # Opus 5.6 and Sonnet 5.6 from the pricing page, checked 2026-12-23: cache hits are 0.05x input.
    "claude-opus-5-6": {
        "input": 4.0, "output": 20.0, "cache_write": 5.0, "cache_read": 0.20,
    },
    "claude-sonnet-5-6": {
        "input": 2.0, "output": 10.0, "cache_write": 2.50, "cache_read": 0.10,
    },
    # Cache reads fell from $0.20 to $0.10 on 2026-10-07 (release notes); the
    # launch rate lives in BUILTIN_MODEL_PRICE_HISTORY.
    "claude-sonnet-5-5": {
        "input": 2.0, "output": 10.0, "cache_write": 2.50, "cache_read": 0.10,
    },
    "claude-opus-5-5": {
        "input": 4.0, "output": 20.0, "cache_write": 5.0, "cache_read": 0.20,
    },
    "claude-mythos-5": {
        "input": 10.0, "output": 50.0, "cache_write": 12.50, "cache_read": 1.0,
    },
    "claude-opus-5": {
        "input": 5.0, "output": 25.0, "cache_write": 6.25, "cache_read": 0.50,
    },
    "claude-opus-4-8": {
        "input": 5.0, "output": 25.0, "cache_write": 6.25, "cache_read": 0.50,
    },
    "claude-opus-4-7": {
        "input": 5.0, "output": 25.0, "cache_write": 6.25, "cache_read": 0.50,
    },
    "claude-opus-4-6": {
        "input": 5.0, "output": 25.0, "cache_write": 6.25, "cache_read": 0.50,
    },
    "claude-opus-4-5": {
        "input": 5.0, "output": 25.0, "cache_write": 6.25, "cache_read": 0.50,
    },
    "claude-fable-5": {
        "input": 10.0, "output": 50.0, "cache_write": 12.50, "cache_read": 1.0,
    },
    "claude-fable-5-1": {
        "input": 10.0, "output": 50.0, "cache_write": 12.50, "cache_read": 0.25,
    },
    "claude-mythos-5-1": {
        "input": 10.0, "output": 50.0, "cache_write": 12.50, "cache_read": 0.25,
    },
    # Fable 5.2 and Mythos 5.2 pricing page, checked 2026-11-11: cache hits are 0.025x input.
    "claude-fable-5-2": {
        "input": 8.0, "output": 40.0, "cache_write": 10.0, "cache_read": 0.20,
    },
    "claude-mythos-5-2": {
        "input": 8.0, "output": 40.0, "cache_write": 10.0, "cache_read": 0.20,
    },
    # Current published standard pricing is $2 input / $10 output per 1M tokens.
    "claude-sonnet-5": {
        "input": 2.0, "output": 10.0, "cache_write": 2.50, "cache_read": 0.20,
    },
    "claude-sonnet-4-6": {
        "input": 3.0, "output": 15.0, "cache_write": 3.75, "cache_read": 0.30,
    },
    "claude-sonnet-4-5": {
        "input": 3.0, "output": 15.0, "cache_write": 3.75, "cache_read": 0.30,
    },
    # Prompts above CLAUDE_HAIKU_55_LONG_CONTEXT_TOKENS bill at 5x every rate.
    "claude-haiku-5-5": {
        "input": 0.10, "output": 0.50, "cache_write": 0.125, "cache_read": 0.01,
    },
    "claude-haiku-4-5": {
        "input": 1.0, "output": 5.0, "cache_write": 1.25, "cache_read": 0.10,
    },
    # Retired from the first-party API; retained for historical and cloud traces.
    "claude-haiku-3-5": {
        "input": 0.80, "output": 4.0, "cache_write": 1.0, "cache_read": 0.08,
    },
}

# Public OpenAI API pricing, per 1M tokens. Codex subscription accounting can
# differ by plan, so the UI labels OpenAI/Codex costs as API-rate estimates.
OPENAI_PRICE = {
    # GPT-6.3 Astra rates from developers.openai.com/api/docs/pricing, 2026-12-14.
    "gpt-6.3-astra": {
        "input": 8.0, "output": 40.0, "cache_write": 10.0, "cache_read": 0.40,
    },
    # GPT-6.2 rates from developers.openai.com/api/docs/pricing, 2026-11-20.
    "gpt-6.2-astra": {
        "input": 8.0, "output": 40.0, "cache_write": 10.0, "cache_read": 0.40,
    },
    "gpt-6.2-sol": {
        "input": 2.0, "output": 10.0, "cache_write": 2.50, "cache_read": 0.10,
    },
    # GPT-6 Astra pricing from the official OpenAI model catalog.
    "gpt-6-astra": {
        "input": 10.0, "output": 50.0, "cache_write": 12.50, "cache_read": 1.0,
    },
    # GPT-6.1 Sol rates supplied in the pricing table on 2026-10-05.
    "gpt-6.1-sol": {
        "input": 2.0, "output": 10.0, "cache_write": 2.50, "cache_read": 0.10,
    },
    # GPT-6.1 Terra rates from developers.openai.com/api/docs/pricing, 2026-11-03.
    "gpt-6.1-terra": {
        "input": 1.0, "output": 5.0, "cache_write": 1.25, "cache_read": 0.05,
    },
    "gpt-6-sol": {
        "input": 2.0, "output": 10.0, "cache_write": 2.50, "cache_read": 0.20,
    },
    "gpt-6-luna": {
        "input": 0.10, "output": 0.50, "cache_write": 0.125, "cache_read": 0.01,
    },
    # Fast inference rates supplied on 2026-10-05; separate rows allow overrides.
    # GPT-6.3 Astra Fast rates are from the 2026-12-14 OpenAI pricing page.
    "gpt-6.3-astra-fast": {
        "input": 16.0, "output": 80.0, "cache_write": 20.0, "cache_read": 0.80,
    },
    # GPT-6.2 Fast rates are from the 2026-11-20 OpenAI pricing page.
    "gpt-6.2-astra-fast": {
        "input": 16.0, "output": 80.0, "cache_write": 20.0, "cache_read": 0.80,
    },
    "gpt-6.2-sol-fast": {
        "input": 4.0, "output": 20.0, "cache_write": 5.0, "cache_read": 0.20,
    },
    "gpt-6-astra-fast": {
        "input": 20.0, "output": 100.0, "cache_write": 25.0, "cache_read": 2.0,
    },
    "gpt-6.1-sol-fast": {
        "input": 4.0, "output": 20.0, "cache_write": 5.0, "cache_read": 0.20,
    },
    # Terra Fast is from the 2026-11-03 OpenAI pricing page.
    "gpt-6.1-terra-fast": {
        "input": 2.0, "output": 10.0, "cache_write": 2.50, "cache_read": 0.10,
    },
    "gpt-6-luna-fast": {
        "input": 0.20, "output": 1.0, "cache_write": 0.25, "cache_read": 0.02,
    },
    # The unsuffixed alias uses Sol. Its promotion ran through 2026-11-30 and is kept in
    # BUILTIN_MODEL_PRICE_HISTORY. These are the rates after it, read 2026-12-29 on
    # https://developers.openai.com/api/docs/models/gpt-5.6-sol
    "gpt-5.6": {
        "input": 5.0, "output": 30.0, "cache_write": 6.25, "cache_read": 0.50,
    },
    "gpt-5.6-sol": {
        "input": 5.0, "output": 30.0, "cache_write": 6.25, "cache_read": 0.50,
    },
    "gpt-5.6-terra": {
        "input": 2.0, "output": 12.0, "cache_write": 2.50, "cache_read": 0.20,
    },
    "gpt-5.6-luna": {
        "input": 0.20, "output": 1.20, "cache_write": 0.25, "cache_read": 0.02,
    },
    "gpt-5.5": {
        "input": 5.0, "output": 30.0, "cache_write": 0.0, "cache_read": 0.50,
    },
    "gpt-5.4": {
        "input": 2.50, "output": 15.0, "cache_write": 0.0, "cache_read": 0.25,
    },
    "gpt-5.4-mini": {
        "input": 0.75, "output": 4.50, "cache_write": 0.0, "cache_read": 0.075,
    },
    "gpt-5.3-codex": {
        "input": 1.75, "output": 14.0, "cache_write": 0.0, "cache_read": 0.175,
    },
}

OPENAI_FAST_MODEL_IDS = (
    "gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6-astra", "gpt-6.1-sol", "gpt-6.1-terra",
    "gpt-6-luna",
)

CURSOR_PRICE = {
    "composer-2.5-standard": {
        "input": 0.50, "output": 2.50, "cache_write": 0.0, "cache_read": 0.20,
    },
    "composer-2.5-fast": {
        "input": 3.0, "output": 15.0, "cache_write": 0.0, "cache_read": 0.50,
    },
    "grok-4.6-standard": {
        "input": 2.0, "output": 6.0, "cache_write": 0.0, "cache_read": 0.50,
    },
    "grok-4.6-fast": {
        "input": 4.0, "output": 12.0, "cache_write": 0.0, "cache_read": 1.0,
    },
    "grok-4.5-standard": {
        "input": 2.0, "output": 6.0, "cache_write": 0.0, "cache_read": 0.50,
    },
    "grok-4.5-fast": {
        "input": 4.0, "output": 18.0, "cache_write": 0.0, "cache_read": 1.0,
    },
    "grok-4.7-standard": {
        "input": 2.0, "output": 6.0, "cache_write": 0.0, "cache_read": 0.50,
    },
    "grok-4.7-fast": {
        "input": 4.0, "output": 12.0, "cache_write": 0.0, "cache_read": 1.0,
    },
    "grok-4.7-500k-standard": {
        "input": 4.0, "output": 12.0, "cache_write": 0.0, "cache_read": 1.0,
    },
    "grok-4.7-500k-fast": {
        "input": 6.0, "output": 18.0, "cache_write": 0.0, "cache_read": 1.50,
    },
    # Cursor is now Grok Build. It bills third-party models at the model's API list price. Teams and
    # Enterprise plans add a $0.25 per 1M token rate to some models, which is not modeled.
    "claude-opus-5-5": {
        "input": 4.0, "output": 20.0, "cache_write": 5.0, "cache_read": 0.20,
    },
    # Grok Build's pricing page no longer lists this model (read 2026-12-29), so this is OpenAI's
    # list price under the rule above. The promotion is kept in BUILTIN_MODEL_PRICE_HISTORY.
    "gpt-5.6-sol": {
        "input": 5.0, "output": 30.0, "cache_write": 6.25, "cache_read": 0.50,
    },
}

# Gemini context caching has no per-token write charge; storage is billed per
# hour and is not modeled. Prompts above GEMINI_PRO_LONG_CONTEXT_TOKENS bill
# GEMINI_PRO_LONG_CONTEXT_RULES at 2x input and cache read and 1.5x output.
# AGY records UI labels, so label-derived ids sit beside the published
# preview ids.
GOOGLE_PRICE = {
    # Published increase from 2026-12-01; earlier rates live in BUILTIN_MODEL_PRICE_HISTORY.
    "gemini-4-argon": {
        "input": 4.0, "output": 20.0, "cache_write": 0.0, "cache_read": 0.20,
    },
    # Published increase from 2026-12-01, the same rates and date as Argon.
    "gemini-4-carbon": {
        "input": 4.0, "output": 20.0, "cache_write": 0.0, "cache_read": 0.20,
    },
    # gemini-4-neon from the Gemini API pricing page, read 2026-11-24. One
    # rate at every prompt length; explicit caching is not offered.
    "gemini-4-neon": {
        "input": 3.0, "output": 15.0, "cache_write": 0.0, "cache_read": 0.15,
    },
    # gemini-4-hydrogen from the Gemini API pricing page, read 2026-12-03. One
    # rate at every prompt length; explicit caching is not offered.
    "gemini-4-hydrogen": {
        "input": 1.50, "output": 7.50, "cache_write": 0.0, "cache_read": 0.075,
    },
    "gemini-3.1-pro": {
        "input": 2.0, "output": 12.0, "cache_write": 0.0, "cache_read": 0.20,
    },
    "gemini-3.1-pro-preview": {
        "input": 2.0, "output": 12.0, "cache_write": 0.0, "cache_read": 0.20,
    },
    "gemini-2.5-pro": {
        "input": 1.25, "output": 10.0, "cache_write": 0.0, "cache_read": 0.125,
    },
    # Published increase from 2027-01-01; earlier rates live in BUILTIN_MODEL_PRICE_HISTORY.
    "gemini-3.8-flash": {
        "input": 1.50, "output": 7.50, "cache_write": 0.0, "cache_read": 0.15,
    },
    # gemini-3.7-flash left the live pricing page on 2026-10-08 or 09. Its endpoint
    # was not shut down: API requests now route to gemini-3.8-flash, which has the
    # same schedule, and Antigravity still offers it. Rates and the 2027-01-01
    # change are from the page as archived at
    # https://web.archive.org/web/20261001232750/https://ai.google.dev/gemini-api/docs/pricing
    "gemini-3.7-flash": {
        "input": 1.50, "output": 7.50, "cache_write": 0.0, "cache_read": 0.15,
    },
    "gemini-3.6-flash": {
        "input": 1.50, "output": 7.50, "cache_write": 0.0, "cache_read": 0.15,
    },
    "gemini-3.5-flash-lite": {
        "input": 0.30, "output": 2.50, "cache_write": 0.0, "cache_read": 0.03,
    },
    "gemini-3.1-flash-lite": {
        "input": 0.25, "output": 1.50, "cache_write": 0.0, "cache_read": 0.025,
    },
    "gemini-3-flash": {
        "input": 0.50, "output": 3.0, "cache_write": 0.0, "cache_read": 0.05,
    },
    "gemini-3-flash-preview": {
        "input": 0.50, "output": 3.0, "cache_write": 0.0, "cache_read": 0.05,
    },
    "gemini-2.5-flash": {
        "input": 0.30, "output": 2.50, "cache_write": 0.0, "cache_read": 0.03,
    },
    "gemini-2.5-flash-lite": {
        "input": 0.10, "output": 0.40, "cache_write": 0.0, "cache_read": 0.01,
    },
}
CURSOR_VARIANT_MODEL_IDS = ("composer-2.5", "grok-4.7", "grok-4.6", "grok-4.5")
CURSOR_UNPRICED_VARIANTS = frozenset(("fast", "max", "max-fast"))
# Cursor bills Max Mode at the model's API rate plus 20%. Only models whose Cursor row is that API rate
# qualify; fast mode carries the Anthropic API's 2x fast premium before the markup.
CURSOR_MAX_MODE_MULTIPLIERS = {
    "claude-opus-5-5": {"max": 1.2, "max-fast": 2.4},
}
CURSOR_EFFORT_SUFFIX_RE = re.compile(r"-(?:none|minimal|low|medium|high|xhigh)$")

GPT_56_PRICE_UPDATE_AT = 1_785_456_000  # 2026-07-31T00:00:00Z
GPT_56_SOL_PRICE_UPDATE_AT = 1_787_270_400  # 2026-08-21T00:00:00Z
# OpenAI's pricing page gave the promotion's last day (November 30) without a time; the end is
# taken as midnight UTC. https://web.archive.org/web/20261201093400/https://developers.openai.com/api/docs/pricing
GPT_56_SOL_PROMOTION_END_AT = 1_796_083_200  # 2026-12-01T00:00:00Z
# Anthropic's release note gives a date only; the cutover is taken as midnight UTC.
CLAUDE_SONNET_55_CACHE_READ_UPDATE_AT = 1_791_331_200  # 2026-10-07T00:00:00Z
GEMINI_4_ARGON_PRICE_UPDATE_AT = 1_796_083_200  # 2026-12-01T00:00:00Z
GEMINI_4_CARBON_PRICE_UPDATE_AT = GEMINI_4_ARGON_PRICE_UPDATE_AT
GEMINI_FLASH_PRICE_UPDATE_AT = 1_798_761_600  # 2027-01-01T00:00:00Z
GEMINI_PRO_LONG_CONTEXT_TOKENS = 200_000
GEMINI_PRO_LONG_CONTEXT_RULES = frozenset((
    "gemini-2.5-pro", "gemini-3.1-pro", "gemini-3.1-pro-preview",
))
GEMINI_PRO_LONG_CONTEXT_MULTIPLIERS = (2.0, 1.5)
GPT_56_LONG_CONTEXT_TOKENS = 272_000
CLAUDE_HAIKU_55_LONG_CONTEXT_TOKENS = 100_000
CLAUDE_HAIKU_55_LONG_CONTEXT_MULTIPLIER = 5.0
_CLAUDE_SONNET_55_PRE_UPDATE_PRICE = {
    "input": 2.0, "output": 10.0, "cache_write": 2.50, "cache_read": 0.20,
}
_GEMINI_4_ARGON_PRE_UPDATE_PRICE = {
    "input": 2.0, "output": 10.0, "cache_write": 0.0, "cache_read": 0.10,
}
_GEMINI_FLASH_PRE_UPDATE_PRICE = {
    "input": 0.75, "output": 3.75, "cache_write": 0.0, "cache_read": 0.075,
}
_GPT_56_PRE_UPDATE_PRICE = {
    "input": 5.0, "output": 30.0, "cache_write": 6.25, "cache_read": 0.50,
}
_GPT_56_SOL_PROMOTION_PRICE = {
    "input": 4.0, "output": 20.0, "cache_write": 5.0, "cache_read": 0.40,
}
BUILTIN_MODEL_PRICE_HISTORY = {
    "anthropic": {
        "claude-sonnet-5-5": (
            (None, _CLAUDE_SONNET_55_PRE_UPDATE_PRICE),
            (CLAUDE_SONNET_55_CACHE_READ_UPDATE_AT, ANTHROPIC_PRICE["claude-sonnet-5-5"]),
        ),
    },
    "openai": {
        "gpt-5.6": (
            (None, _GPT_56_PRE_UPDATE_PRICE),
            (GPT_56_SOL_PRICE_UPDATE_AT, _GPT_56_SOL_PROMOTION_PRICE),
            (GPT_56_SOL_PROMOTION_END_AT, OPENAI_PRICE["gpt-5.6"]),
        ),
        "gpt-5.6-sol": (
            (None, _GPT_56_PRE_UPDATE_PRICE),
            (GPT_56_SOL_PRICE_UPDATE_AT, _GPT_56_SOL_PROMOTION_PRICE),
            (GPT_56_SOL_PROMOTION_END_AT, OPENAI_PRICE["gpt-5.6-sol"]),
        ),
        "gpt-5.6-terra": (
            (None, _GPT_56_PRE_UPDATE_PRICE),
            (GPT_56_PRICE_UPDATE_AT, OPENAI_PRICE["gpt-5.6-terra"]),
        ),
        "gpt-5.6-luna": (
            (None, _GPT_56_PRE_UPDATE_PRICE),
            (GPT_56_PRICE_UPDATE_AT, OPENAI_PRICE["gpt-5.6-luna"]),
        ),
    },
    "cursor": {
        "gpt-5.6-sol": (
            (None, _GPT_56_PRE_UPDATE_PRICE),
            (GPT_56_SOL_PRICE_UPDATE_AT, _GPT_56_SOL_PROMOTION_PRICE),
            # Cursor listed its promotion through 2026-11-21 (recorded 2026-09-30). OpenAI's list price
            # stayed promotional until 2026-11-30, so this follows OpenAI's date.
            (GPT_56_SOL_PROMOTION_END_AT, CURSOR_PRICE["gpt-5.6-sol"]),
        ),
    },
    "google": {
        "gemini-4-argon": (
            (None, _GEMINI_4_ARGON_PRE_UPDATE_PRICE),
            (GEMINI_4_ARGON_PRICE_UPDATE_AT, GOOGLE_PRICE["gemini-4-argon"]),
        ),
        "gemini-4-carbon": (
            (None, _GEMINI_4_ARGON_PRE_UPDATE_PRICE),
            (GEMINI_4_CARBON_PRICE_UPDATE_AT, GOOGLE_PRICE["gemini-4-carbon"]),
        ),
        "gemini-3.8-flash": (
            (None, _GEMINI_FLASH_PRE_UPDATE_PRICE),
            (GEMINI_FLASH_PRICE_UPDATE_AT, GOOGLE_PRICE["gemini-3.8-flash"]),
        ),
        "gemini-3.7-flash": (
            (None, _GEMINI_FLASH_PRE_UPDATE_PRICE),
            (GEMINI_FLASH_PRICE_UPDATE_AT, GOOGLE_PRICE["gemini-3.7-flash"]),
        ),
        "gemini-3.6-flash": (
            (None, _GEMINI_FLASH_PRE_UPDATE_PRICE),
            (GEMINI_FLASH_PRICE_UPDATE_AT, GOOGLE_PRICE["gemini-3.6-flash"]),
        ),
    },
}

# xAI text rates, USD per 1M tokens. A prompt of 200,000 tokens or more bills
# the whole request at 2× input, cached input, and output; the Grok adapter
# applies that multiplier. xAI publishes no cache-write fee.
XAI_PRICE = {
    "grok-4.7": {"input": 2.0, "output": 6.0, "cache_write": 0.0, "cache_read": 0.50},
    "grok-4.6": {"input": 2.0, "output": 6.0, "cache_write": 0.0, "cache_read": 0.50},
    "grok-4.5": {"input": 2.0, "output": 6.0, "cache_write": 0.0, "cache_read": 0.30},
    "grok-4.3": {"input": 1.25, "output": 2.50, "cache_write": 0.0, "cache_read": 0.20},
    "grok-4.20-0309-reasoning": {
        "input": 1.25, "output": 2.50, "cache_write": 0.0, "cache_read": 0.20,
    },
    "grok-4.20-0309-non-reasoning": {
        "input": 1.25, "output": 2.50, "cache_write": 0.0, "cache_read": 0.20,
    },
    "grok-4.20-multi-agent-0309": {
        "input": 1.25, "output": 2.50, "cache_write": 0.0, "cache_read": 0.20,
    },
    "grok-build-0.1": {"input": 1.0, "output": 2.0, "cache_write": 0.0, "cache_read": 0.20},
}

BUILTIN_PRICE_TABLES = {
    "anthropic": ANTHROPIC_PRICE,
    "openai": OPENAI_PRICE,
    "cursor": CURSOR_PRICE,
    "opencode": {},
    "google": GOOGLE_PRICE,
    "xai": XAI_PRICE,
}
DEFAULT_MODELS = {
    "anthropic": "claude-opus-4-8",
    "openai": "gpt-5.5",
}
ZERO_PRICE = {"input": 0.0, "output": 0.0, "cache_write": 0.0, "cache_read": 0.0}

# Context windows Claude Code divides by. Unlisted model ids are absent on purpose:
# their window stays unknown, never guessed (Claude Code itself assumes 1M for them).
CLAUDE_CONTEXT_WINDOWS_REVIEWED_ON = "2026-12-23"
CLAUDE_CONTEXT_WINDOWS_SOURCE = "https://platform.claude.com/docs/en/about-claude/models/overview"
# The models overview lists the current lineup; Claude Code's bundled model catalog
# (each entry's `context.window`, CLI 2.1.328) is the source for the earlier models below.
CLAUDE_CONTEXT_WINDOWS_CLI_SOURCE = "Claude Code 2.1.328 bundled model catalog"
CLAUDE_CONTEXT_WINDOWS = {
    "claude-fable-5-2": 1_000_000,
    "claude-fable-5-1": 1_000_000,
    "claude-fable-5": 1_000_000,
    "claude-mythos-5-2": 1_000_000,
    "claude-mythos-5-1": 1_000_000,
    "claude-mythos-5": 1_000_000,
    "claude-opus-5-6": 1_000_000,
    "claude-opus-5-5": 1_000_000,
    "claude-opus-5": 1_000_000,
    "claude-opus-4-8": 1_000_000,
    "claude-opus-4-7": 1_000_000,
    "claude-opus-4-6": 200_000,
    "claude-opus-4-5": 200_000,
    "claude-opus-4-1": 200_000,
    "claude-opus-4-0": 200_000,
    "claude-opus-4": 200_000,
    "claude-sonnet-5-6": 1_000_000,
    "claude-sonnet-5-5": 1_000_000,
    "claude-sonnet-5": 1_000_000,
    "claude-sonnet-4-6": 200_000,
    "claude-sonnet-4-5": 200_000,
    "claude-sonnet-4-0": 200_000,
    "claude-sonnet-4": 200_000,
    "claude-haiku-5-5": 1_000_000,
    "claude-haiku-4-5": 200_000,
}
# Claude Code gives these a 200k window with a 1M maximum: it divides by 200k, even when its
# downloaded catalog declares 1M, unless the session runs the `[1m]` model or the 1M beta.
CLAUDE_EXTENDABLE_CONTEXT_MODELS = frozenset({
    "claude-opus-4-6", "claude-sonnet-4-6", "claude-sonnet-4-5", "claude-sonnet-4-0", "claude-sonnet-4",
})
CLAUDE_1M_CONTEXT_WINDOW = 1_000_000
# Native spellings of one model: Bedrock ARN/region/provider prefixes, then dated and versioned suffixes.
_CLAUDE_WINDOW_PREFIX_RE = re.compile(
    r"^(?:arn:aws(?:-[a-z0-9-]+)?:bedrock:[a-z0-9-]+:[0-9]{12}:inference-profile/)?"
    r"(?:(?:us|us-gov|eu|apac|global|jp|au)\.)?(?:anthropic[./:])?"
)
_CLAUDE_WINDOW_SUFFIX_RE = re.compile(r"(?:[-@][0-9]{8})?(?:-v[0-9]+(?::[0-9]+)?)?$")


def claude_window_key(model_id):
    """Return (catalog key, has [1m] suffix) for one native Claude model id."""

    text = str(model_id or "").strip().lower()
    # Claude Code runs any `[1m]` model id with the 1M window unless 1M context is disabled,
    # and drops a `[1m]` or `[2m]` suffix before looking a model up.
    one_m = bool(re.search(r"\[1m\]$", text))
    text = re.sub(r"\[[12]m\]$", "", text)
    text = _CLAUDE_WINDOW_PREFIX_RE.sub("", text, count=1)
    return _CLAUDE_WINDOW_SUFFIX_RE.sub("", text, count=1), one_m


def claude_context_window(model_id):
    """Return the context window Claude Code's built-in catalog gives one native model id, or None."""

    key, one_m = claude_window_key(model_id)
    if one_m:
        return CLAUDE_1M_CONTEXT_WINDOW
    return CLAUDE_CONTEXT_WINDOWS.get(key) if key else None

CACHE_WINDOW_REVIEWED_ON = "2026-10-29"
CACHE_WINDOW_SOURCES = (
    {
        "provider": "anthropic",
        "label": "Anthropic prompt caching",
        "url": "https://platform.claude.com/docs/en/build-with-claude/prompt-caching",
    },
    {
        "provider": "openai",
        "label": "OpenAI prompt caching",
        "url": "https://developers.openai.com/api/docs/guides/prompt-caching",
    },
)
# First match wins. `max_s` None means the provider documents only a minimum.
# Gemini documents no implicit-cache lifetime, so it has no row.
DOCUMENTED_CACHE_WINDOWS = (
    {   # "By default, the cache has a 5-minute lifetime."
        "family": "anthropic", "source": "anthropic",
        "match": r"(?:^|[^a-z])claude", "min_s": 300, "max_s": 300,
    },
    {   # GPT-5.6 and later: prompt_cache_options.ttl defaults to a 30-minute minimum.
        "family": "openai-ttl", "source": "openai",
        "match": r"^(?:openai/)?gpt-(?:5\.(?:[6-9]|\d{2,})|(?:[6-9]|\d{2,})(?:\.\d+)?)(?:-|$)",
        "min_s": 1800, "max_s": None,
    },
    {   # Extended retention models: in-memory 5-10 min, extended "around 30 minutes".
        "family": "openai-extended", "source": "openai",
        "match": r"^(?:openai/)?gpt-(?:5(?:\.[0-5])?|4\.1)(?:-|$)",
        "min_s": 300, "max_s": 1800,
    },
    {   # "around 5 to 10 minutes of inactivity, up to one hour."
        "family": "openai", "source": "openai",
        # gpt-oss is open-weight and served elsewhere, so OpenAI's cache does not apply.
        "match": r"^(?:openai/)?(?:gpt-(?!oss)|o\d)", "min_s": 300, "max_s": 600,
    },
)
def canonical_model_provider(provider_id):
    """Map a legacy runtime/settings provider to its explicit model provider."""

    provider_id = str(provider_id or "").strip().lower()
    if provider_id in MODEL_PROVIDER_IDS:
        return provider_id
    return LEGACY_PROVIDER_TO_MODEL_PROVIDER.get(provider_id)


def settings_provider_for_model_provider(provider_id):
    """Return the existing persisted settings namespace for a model provider."""

    provider_id = str(provider_id or "").strip().lower()
    return MODEL_PROVIDER_TO_SETTINGS_PROVIDER.get(provider_id)


def normalize_model_id(model_id):
    model_id = str(model_id or "").strip().lower()
    if not MODEL_PRICE_ID_RE.fullmatch(model_id):
        raise ValueError(
            "Model id must be 1–160 characters using letters, numbers, dots, dashes, "
            "underscores, colons, @, +, or /."
        )
    return model_id
