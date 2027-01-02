import unittest
from datetime import datetime, timezone

from token_meter.contracts import EvidenceBasis, ModelRef, PriceQuery
from token_meter.models.catalog import (
    BUILTIN_MODEL_PRICE_HISTORY,
    BUILTIN_PRICE_SOURCES,
    BUILTIN_PRICE_TABLES,
    CLAUDE_CONTEXT_WINDOWS,
    claude_context_window,
    GEMINI_4_ARGON_PRICE_UPDATE_AT,
    GEMINI_4_CARBON_PRICE_UPDATE_AT,
    GEMINI_FLASH_PRICE_UPDATE_AT,
    GPT_56_PRICE_UPDATE_AT,
    GPT_56_SOL_PRICE_UPDATE_AT,
    GPT_56_SOL_PROMOTION_END_AT,
    CLAUDE_SONNET_55_CACHE_READ_UPDATE_AT,
    canonical_model_provider,
)
from token_meter.models.pricing import long_context_multipliers, quote_for
from token_meter.models.tiers import model_tier


class ModelPricingBoundaryTests(unittest.TestCase):
    def test_legacy_runtime_names_map_explicitly_to_model_providers(self):
        self.assertEqual(canonical_model_provider("claude"), "anthropic")
        self.assertEqual(canonical_model_provider("codex"), "openai")
        self.assertEqual(canonical_model_provider("openai"), "openai")
        self.assertIsNone(canonical_model_provider("kiro"))

    def test_model_provider_pricing_is_independent_of_runtime_identity(self):
        runtime_id = "kiro"
        query = PriceQuery(ModelRef("anthropic", "claude-sonnet-5"))

        quote = quote_for(query)

        self.assertEqual(runtime_id, "kiro")
        self.assertEqual(quote.model.provider_id, "anthropic")
        self.assertEqual(quote.input_per_million, 2.0)
        self.assertEqual(quote.output_per_million, 10.0)
        self.assertEqual(quote.basis, EvidenceBasis.ESTIMATED)
        self.assertEqual(quote.matched_rule, "claude-sonnet-5")

    def test_fable_and_mythos_5_1_use_their_published_cache_read_price(self):
        for model_id in ("claude-fable-5-1", "claude-mythos-5-1"):
            with self.subTest(model_id=model_id):
                quote = quote_for(PriceQuery(ModelRef("anthropic", model_id)))

                self.assertTrue(quote.available)
                self.assertEqual(quote.input_per_million, 10.0)
                self.assertEqual(quote.output_per_million, 50.0)
                self.assertEqual(quote.cache_write_per_million, 12.50)
                self.assertEqual(quote.cache_read_per_million, 0.25)
                self.assertEqual(quote.matched_rule, model_id)

    def test_fable_and_mythos_5_2_use_their_published_prices(self):
        for model_id in ("claude-fable-5-2", "claude-mythos-5-2"):
            with self.subTest(model_id=model_id):
                quote = quote_for(PriceQuery(ModelRef("anthropic", model_id)))

                self.assertTrue(quote.available)
                self.assertEqual(quote.input_per_million, 8.0)
                self.assertEqual(quote.output_per_million, 40.0)
                self.assertEqual(quote.cache_write_per_million, 10.0)
                self.assertEqual(quote.cache_read_per_million, 0.20)
                self.assertEqual(quote.matched_rule, model_id)
                self.assertEqual(model_tier(model_id), "frontier")

        # The models overview lists Fable 5.2's window; Claude Code's bundled catalog gives Mythos 5.2's.
        self.assertEqual(CLAUDE_CONTEXT_WINDOWS["claude-fable-5-2"], 1_000_000)
        self.assertEqual(CLAUDE_CONTEXT_WINDOWS["claude-mythos-5-2"], 1_000_000)

    def test_claude_context_window_matches_claude_code_for_every_spelling(self):
        # Claude Code 2.1.328 resolves dated, Bedrock, Vertex and [1m] ids to one model's window.
        cases = {
            "claude-opus-5-5": 1_000_000,
            "claude-opus-5": 1_000_000,
            "claude-opus-4-8": 1_000_000,
            "claude-sonnet-5": 1_000_000,
            "claude-sonnet-4-6": 200_000,
            "CLAUDE-OPUS-4-6": 200_000,
            "claude-sonnet-4-5-20250929": 200_000,
            "claude-mythos-5-2": 1_000_000,
            "us.anthropic.claude-sonnet-5-5-v1:0": 1_000_000,
            "global.anthropic.claude-opus-4-7-v1": 1_000_000,
            "anthropic.claude-haiku-4-5-20251001-v1:0": 200_000,
            "claude-haiku-4-5-20251001": 200_000,
            "claude-opus-4-1@20250805": 200_000,
            "claude-opus-4-1-20250805": 200_000,
            "claude-opus-5-6-20261201": 1_000_000,
            "us.anthropic.claude-sonnet-5-6-v1:0": 1_000_000,
            "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-opus-5-v1:0": 1_000_000,
            "arn:aws:bedrock:us-west-2:123456789012:application-inference-profile/abc[1m]": 1_000_000,
            "claude-sonnet-4-5-20250929[1m]": 1_000_000,
            "arn:aws-us-gov:bedrock:us-gov-west-1:123456789012:inference-profile/"
            "us-gov.anthropic.claude-sonnet-4-6-v1:0": 200_000,
        }
        for model_id, window in cases.items():
            with self.subTest(model_id=model_id):
                self.assertEqual(claude_context_window(model_id), window)
        # Unknown and opaque ids stay unknown: an unavailable window never becomes a guess.
        for model_id in ("", None, "claude-nova-9", "claude-sonnet-3-9", "opus",
                         "arn:aws:bedrock:us-west-2:123456789012:application-inference-profile/abc",
                         "claude-opus-5-5-extra"):
            with self.subTest(model_id=model_id):
                self.assertIsNone(claude_context_window(model_id))

    def test_gpt_6_2_uses_published_openai_rates_and_tiers(self):
        # developers.openai.com/api/docs/pricing, read 2026-11-20.
        cases = {
            "gpt-6.2-astra": (8.0, 40.0, 10.0, 0.40, "frontier"),
            "gpt-6.2-sol": (2.0, 10.0, 2.50, 0.10, "mid_range"),
        }
        for model_id, (inp, out, write, read, tier) in cases.items():
            with self.subTest(model_id=model_id):
                quote = quote_for(PriceQuery(ModelRef("openai", model_id)))

                self.assertTrue(quote.available)
                self.assertEqual(quote.input_per_million, inp)
                self.assertEqual(quote.output_per_million, out)
                self.assertEqual(quote.cache_write_per_million, write)
                self.assertEqual(quote.cache_read_per_million, read)
                self.assertEqual(quote.matched_rule, model_id)
                self.assertEqual(model_tier(model_id), tier)

    def test_gemini_tiers_follow_google_model_positioning(self):
        # Google model descriptions, reviewed 2026-11-24 (Hydrogen 2026-12-03):
        # Gemini 4 Carbon, Argon, and Neon and the Pro models are frontier,
        # Gemini 4 Hydrogen and Flash are mid-range, Flash-Lite is efficient.
        cases = {
            "gemini-4-carbon": "frontier",
            "gemini-4-argon": "frontier",
            "gemini-4-neon": "frontier",
            "gemini-3.1-pro-preview": "frontier",
            "gemini-2.5-pro": "frontier",
            "gemini-4-hydrogen": "mid_range",
            "gemini-3.8-flash": "mid_range",
            "gemini-3.7-flash": "mid_range",
            "gemini-3-flash-preview": "mid_range",
            "gemini-2.5-flash": "mid_range",
            "gemini-3.5-flash-lite": "efficient",
            "gemini-2.5-flash-lite": "efficient",
        }
        for model_id, tier in cases.items():
            with self.subTest(model_id=model_id):
                self.assertEqual(model_tier(model_id), tier)
        for model_id in ("gemini-3.9-flash", "gemini-4-hydrogenish", "gemini-4-neonish"):
            with self.subTest(model_id=model_id):
                self.assertIsNone(model_tier(model_id))

    def test_opus_and_sonnet_5_6_use_published_prices_tiers_and_windows(self):
        # platform.claude.com/docs/en/about-claude/pricing, read 2026-12-23.
        expected = {
            "claude-opus-5-6": ((4.0, 20.0, 5.0, 0.20), "frontier"),
            "claude-sonnet-5-6": ((2.0, 10.0, 2.50, 0.10), "mid_range"),
        }
        for model_id, (rates, tier) in expected.items():
            with self.subTest(model_id=model_id):
                quote = quote_for(PriceQuery(ModelRef("anthropic", model_id)))

                self.assertTrue(quote.available)
                self.assertEqual(
                    (quote.input_per_million, quote.output_per_million,
                     quote.cache_write_per_million, quote.cache_read_per_million),
                    rates,
                )
                self.assertEqual(quote.matched_rule, model_id)
                self.assertEqual(model_tier(model_id), tier)
                self.assertEqual(CLAUDE_CONTEXT_WINDOWS[model_id], 1_000_000)

    def test_haiku_5_5_is_an_efficient_tier_model(self):
        self.assertEqual(model_tier("claude-haiku-5-5"), "efficient")

    def test_sonnet_5_5_cache_reads_drop_on_2026_10_07(self):
        # Release notes, 2026-10-07: cache reads $0.20 -> $0.10; other rates unchanged.
        cutover = CLAUDE_SONNET_55_CACHE_READ_UPDATE_AT
        self.assertEqual(
            datetime.fromtimestamp(cutover, timezone.utc),
            datetime(2026, 10, 7, tzinfo=timezone.utc),
        )
        model = ModelRef("anthropic", "claude-sonnet-5-5")
        for observed_at, cache_read in (
            (datetime.fromtimestamp(cutover - 1, timezone.utc), 0.20),
            (datetime.fromtimestamp(cutover, timezone.utc), 0.10),
            (None, 0.10),
        ):
            with self.subTest(observed_at=observed_at):
                quote = quote_for(PriceQuery(model, observed_at))

                self.assertTrue(quote.available)
                self.assertEqual(quote.input_per_million, 2.0)
                self.assertEqual(quote.output_per_million, 10.0)
                self.assertEqual(quote.cache_write_per_million, 2.50)
                self.assertEqual(quote.cache_read_per_million, cache_read)

    def test_gpt_6_3_astra_uses_published_openai_rates_and_tier(self):
        # developers.openai.com/api/docs/pricing, read 2026-12-14.
        quote = quote_for(PriceQuery(ModelRef("openai", "gpt-6.3-astra")))

        self.assertTrue(quote.available)
        self.assertEqual(quote.input_per_million, 8.0)
        self.assertEqual(quote.output_per_million, 40.0)
        self.assertEqual(quote.cache_write_per_million, 10.0)
        self.assertEqual(quote.cache_read_per_million, 0.40)
        self.assertEqual(quote.matched_rule, "gpt-6.3-astra")
        self.assertEqual(model_tier("gpt-6.3-astra"), "frontier")

    def test_unknown_provider_is_explicitly_unavailable_without_cross_fallback(self):
        unknown_provider = quote_for(PriceQuery(ModelRef("unknown", "gpt-5.6")))
        wrong_provider = quote_for(PriceQuery(ModelRef("anthropic", "gpt-5.6")))

        for quote in (unknown_provider, wrong_provider):
            self.assertEqual(quote.basis, EvidenceBasis.UNAVAILABLE)
            self.assertIsNone(quote.input_per_million)
            self.assertIsNone(quote.output_per_million)
            self.assertIsNone(quote.matched_rule)

    def test_price_history_switches_at_the_existing_exact_boundary(self):
        before = datetime.fromtimestamp(GPT_56_PRICE_UPDATE_AT - 1, timezone.utc)
        boundary = datetime.fromtimestamp(GPT_56_PRICE_UPDATE_AT, timezone.utc)
        model = ModelRef("openai", "gpt-5.6-terra")

        old_quote = quote_for(PriceQuery(model, before))
        current_quote = quote_for(PriceQuery(model, boundary))

        self.assertEqual(old_quote.input_per_million, 5.0)
        self.assertEqual(old_quote.output_per_million, 30.0)
        self.assertEqual(current_quote.input_per_million, 2.0)
        self.assertEqual(current_quote.output_per_million, 12.0)

    def test_grok_build_sol_price_follows_the_openai_list_price(self):
        for at, expected in (
            (GPT_56_SOL_PRICE_UPDATE_AT - 1, (5.0, 0.5, 6.25, 30.0)),
            (GPT_56_SOL_PRICE_UPDATE_AT, (4.0, 0.4, 5.0, 20.0)),
            (GPT_56_SOL_PROMOTION_END_AT - 1, (4.0, 0.4, 5.0, 20.0)),
            (GPT_56_SOL_PROMOTION_END_AT, (5.0, 0.5, 6.25, 30.0)),
            (None, (5.0, 0.5, 6.25, 30.0)),
        ):
            with self.subTest(at=at):
                when = datetime.fromtimestamp(at, timezone.utc) if at else None
                quote = quote_for(PriceQuery(ModelRef("cursor", "gpt-5.6-sol"), when))
                self.assertEqual(
                    (
                        quote.input_per_million,
                        quote.cache_read_per_million,
                        quote.cache_write_per_million,
                        quote.output_per_million,
                    ),
                    expected,
                )

    def test_sol_price_history_switches_at_both_ends_of_the_promotion(self):
        before = datetime.fromtimestamp(GPT_56_SOL_PRICE_UPDATE_AT - 1, timezone.utc)
        boundary = datetime.fromtimestamp(GPT_56_SOL_PRICE_UPDATE_AT, timezone.utc)
        last = datetime(2026, 11, 30, 23, 59, 59, tzinfo=timezone.utc)
        end = datetime.fromtimestamp(GPT_56_SOL_PROMOTION_END_AT, timezone.utc)
        self.assertEqual(end, datetime(2026, 12, 1, tzinfo=timezone.utc))

        for model_id in ("gpt-5.6", "gpt-5.6-sol"):
            with self.subTest(model_id=model_id):
                old_quote = quote_for(PriceQuery(ModelRef("openai", model_id), before))
                new_quote = quote_for(PriceQuery(ModelRef("openai", model_id), boundary))
                last_quote = quote_for(PriceQuery(ModelRef("openai", model_id), last))
                end_quote = quote_for(PriceQuery(ModelRef("openai", model_id), end))
                current_quote = quote_for(PriceQuery(ModelRef("openai", model_id)))

                for quote in (old_quote, end_quote, current_quote):
                    self.assertEqual(
                        (
                            quote.input_per_million,
                            quote.cache_read_per_million,
                            quote.cache_write_per_million,
                            quote.output_per_million,
                        ),
                        (5.0, 0.5, 6.25, 30.0),
                    )
                for quote in (new_quote, last_quote):
                    self.assertEqual(
                        (
                            quote.input_per_million,
                            quote.cache_read_per_million,
                            quote.cache_write_per_million,
                            quote.output_per_million,
                        ),
                        (4.0, 0.4, 5.0, 20.0),
                    )

    def test_longest_catalog_prefix_is_reported_as_the_matching_rule(self):
        quote = quote_for(
            PriceQuery(ModelRef("openai", "gpt-5.4-mini-2026-07-01"))
        )

        self.assertEqual(quote.input_per_million, 0.75)
        self.assertEqual(quote.matched_rule, "gpt-5.4-mini")

    def test_provider_qualified_model_aliases_resolve_inside_the_provider_catalog(self):
        aliases = (
            "anthropic.claude-haiku-4-5-20251001-v1:0",
            "us.anthropic.claude-haiku-4-5-20251001-v1:0",
            "arn:aws:bedrock:us-east-1:123456789012:inference-profile/"
            "us.anthropic.claude-haiku-4-5-20251001-v1:0",
        )

        for model_id in aliases:
            with self.subTest(model_id=model_id):
                quote = quote_for(PriceQuery(ModelRef("anthropic", model_id)))
                self.assertEqual(quote.matched_rule, "claude-haiku-4-5")
                self.assertEqual(quote.input_per_million, 1.0)
                self.assertEqual(quote.output_per_million, 5.0)

        openai_quote = quote_for(PriceQuery(ModelRef(
            "openai", "openai.gpt-5.4-mini-2026-07-01",
        )))
        self.assertEqual(openai_quote.matched_rule, "gpt-5.4-mini")
        self.assertEqual(openai_quote.input_per_million, 0.75)

        application_profile = quote_for(PriceQuery(ModelRef(
            "anthropic",
            "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/"
            "anthropic.claude-haiku-4-5-20251001-v1:0",
        )))
        self.assertFalse(application_profile.available)
        self.assertIsNone(application_profile.matched_rule)

    def test_provider_alias_matching_does_not_cross_provider_boundaries(self):
        quote = quote_for(PriceQuery(
            ModelRef("anthropic", "openai.claude-haiku-4-5-20251001")
        ))

        self.assertFalse(quote.available)
        self.assertEqual(quote.basis, EvidenceBasis.UNAVAILABLE)
        self.assertIsNone(quote.matched_rule)

    def test_prefix_matching_requires_a_version_or_namespace_boundary(self):
        for model_id in (
            "claude-haiku-4-5ish",
            "anthropic.claude-haiku-4-5ish",
            "claude-haiku-4-5-ish",
            "openai.anthropic.claude-haiku-4-5-20251001-v1:0",
            "evil/anthropic/claude-haiku-4-5-20251001-v1:0",
        ):
            with self.subTest(model_id=model_id):
                quote = quote_for(PriceQuery(ModelRef("anthropic", model_id)))
                self.assertFalse(quote.available)
                self.assertIsNone(quote.matched_rule)

        unknown_openai_variant = quote_for(PriceQuery(
            ModelRef("openai", "gpt-5.6-mars")
        ))
        self.assertFalse(unknown_openai_variant.available)
        self.assertIsNone(unknown_openai_variant.matched_rule)

        short_numeric_variant = quote_for(PriceQuery(
            ModelRef("openai", "gpt-5.6-99")
        ))
        self.assertFalse(short_numeric_variant.available)
        self.assertIsNone(short_numeric_variant.matched_rule)

    def test_cursor_variant_is_canonicalized_inside_the_model_boundary(self):
        quote = quote_for(
            PriceQuery(ModelRef("cursor", "Composer 2.5", variant="fast"))
        )

        self.assertEqual(quote.input_per_million, 3.0)
        self.assertEqual(quote.output_per_million, 15.0)
        self.assertEqual(quote.matched_rule, "composer-2.5-fast")

        qualified = quote_for(PriceQuery(
            ModelRef("cursor", "cursor.composer-2.5", variant="fast")
        ))
        self.assertTrue(qualified.available)
        self.assertEqual(qualified.matched_rule, "composer-2.5-fast")

        for model_id in ("composer-2.5ish", "composer-2.5-future"):
            with self.subTest(model_id=model_id):
                unknown = quote_for(PriceQuery(
                    ModelRef("cursor", model_id, variant="fast")
                ))
                self.assertFalse(unknown.available)
                self.assertIsNone(unknown.matched_rule)


    def test_gemini_rates_match_the_published_google_page(self):
        expected = {
            "gemini-4-argon": (2.0, 0.10, 0.0, 10.0),
            "gemini-4-neon": (3.0, 0.15, 0.0, 15.0),
            "gemini-4-carbon": (2.0, 0.10, 0.0, 10.0),
            "gemini-3.1-pro": (2.0, 0.20, 0.0, 12.0),
            "gemini-3.1-pro-preview": (2.0, 0.20, 0.0, 12.0),
            "gemini-2.5-pro": (1.25, 0.125, 0.0, 10.0),
            "gemini-3.8-flash": (0.75, 0.075, 0.0, 3.75),
            "gemini-3.6-flash": (0.75, 0.075, 0.0, 3.75),
            "gemini-3.7-flash": (0.75, 0.075, 0.0, 3.75),
            "gemini-3-flash": (0.50, 0.05, 0.0, 3.0),
            "gemini-3-flash-preview": (0.50, 0.05, 0.0, 3.0),
            "gemini-3.5-flash-lite": (0.30, 0.03, 0.0, 2.50),
            "gemini-3.1-flash-lite": (0.25, 0.025, 0.0, 1.50),
            "gemini-2.5-flash": (0.30, 0.03, 0.0, 2.50),
            "gemini-2.5-flash-lite": (0.10, 0.01, 0.0, 0.40),
        }
        checked_on = datetime(2026, 10, 22, tzinfo=timezone.utc)
        for model_id, rates in expected.items():
            with self.subTest(model_id=model_id):
                quote = quote_for(PriceQuery(ModelRef("google", model_id), checked_on))
                self.assertEqual(quote.matched_rule, model_id)
                self.assertEqual(
                    (
                        quote.input_per_million,
                        quote.cache_read_per_million,
                        quote.cache_write_per_million,
                        quote.output_per_million,
                    ),
                    rates,
                )
        self.assertIn("google", {source["provider"] for source in BUILTIN_PRICE_SOURCES})

    def test_gemini_4_neon_uses_one_undated_rate_without_long_context_premium(self):
        # aistudio.google.com/docs/pricing (ai.google.dev redirect), read 2026-11-24:
        # Standard $3.00 input, $15.00 output incl. thinking, $0.15 implicit cache.
        model = ModelRef("google", "gemini-4-neon")
        for observed_at in (
            datetime(2026, 11, 24, tzinfo=timezone.utc),
            datetime.fromtimestamp(GEMINI_4_ARGON_PRICE_UPDATE_AT, timezone.utc),
        ):
            with self.subTest(observed_at=observed_at):
                quote = quote_for(PriceQuery(model, observed_at))
                self.assertTrue(quote.available)
                self.assertEqual(quote.matched_rule, "gemini-4-neon")
                self.assertEqual(
                    (quote.input_per_million, quote.cache_read_per_million,
                     quote.cache_write_per_million, quote.output_per_million),
                    (3.0, 0.15, 0.0, 15.0),
                )
                self.assertEqual(long_context_multipliers(quote, 900_000), (1.0, 1.0))
        self.assertNotIn("gemini-4-neon", BUILTIN_MODEL_PRICE_HISTORY["google"])
        for model_id in ("gemini-4-neonish", "gemini-4-hydrogenish"):
            with self.subTest(model_id=model_id):
                self.assertFalse(quote_for(PriceQuery(ModelRef("google", model_id))).available)

    def test_gemini_4_hydrogen_uses_one_undated_rate_without_long_context_premium(self):
        # aistudio.google.com/docs/pricing (ai.google.dev redirect), read 2026-12-03:
        # Standard $1.50 input, $7.50 output incl. thinking, $0.075 implicit cache.
        model = ModelRef("google", "gemini-4-hydrogen")
        for observed_at in (
            datetime(2026, 11, 12, tzinfo=timezone.utc),
            datetime(2026, 12, 3, tzinfo=timezone.utc),
            datetime.fromtimestamp(GEMINI_FLASH_PRICE_UPDATE_AT, timezone.utc),
        ):
            with self.subTest(observed_at=observed_at):
                quote = quote_for(PriceQuery(model, observed_at))
                self.assertTrue(quote.available)
                self.assertEqual(quote.matched_rule, "gemini-4-hydrogen")
                self.assertEqual(
                    (quote.input_per_million, quote.cache_read_per_million,
                     quote.cache_write_per_million, quote.output_per_million),
                    (1.50, 0.075, 0.0, 7.50),
                )
                self.assertEqual(long_context_multipliers(quote, 900_000), (1.0, 1.0))
        self.assertNotIn("gemini-4-hydrogen", BUILTIN_MODEL_PRICE_HISTORY["google"])

    def test_undated_base_table_holds_each_scheduled_models_latest_price(self):
        for provider_id, models in BUILTIN_MODEL_PRICE_HISTORY.items():
            for model_id, periods in models.items():
                with self.subTest(provider_id=provider_id, model_id=model_id):
                    self.assertEqual(BUILTIN_PRICE_TABLES[provider_id][model_id], periods[-1][1])

    def test_gemini_price_history_switches_at_the_published_boundaries(self):
        for model_id, boundary_at, old_rates, new_rates in (
            ("gemini-4-argon", GEMINI_4_ARGON_PRICE_UPDATE_AT,
             (2.0, 0.10, 10.0), (4.0, 0.20, 20.0)),
            ("gemini-4-carbon", GEMINI_4_CARBON_PRICE_UPDATE_AT,
             (2.0, 0.10, 10.0), (4.0, 0.20, 20.0)),
            ("gemini-3.8-flash", GEMINI_FLASH_PRICE_UPDATE_AT,
             (0.75, 0.075, 3.75), (1.50, 0.15, 7.50)),
            ("gemini-3.6-flash", GEMINI_FLASH_PRICE_UPDATE_AT,
             (0.75, 0.075, 3.75), (1.50, 0.15, 7.50)),
            ("gemini-3.7-flash", GEMINI_FLASH_PRICE_UPDATE_AT,
             (0.75, 0.075, 3.75), (1.50, 0.15, 7.50)),
        ):
            with self.subTest(model_id=model_id):
                model = ModelRef("google", model_id)
                before = datetime.fromtimestamp(boundary_at - 1, timezone.utc)
                boundary = datetime.fromtimestamp(boundary_at, timezone.utc)
                for observed_at, rates in ((before, old_rates), (boundary, new_rates)):
                    quote = quote_for(PriceQuery(model, observed_at))
                    self.assertEqual(
                        (
                            quote.input_per_million,
                            quote.cache_read_per_million,
                            quote.output_per_million,
                        ),
                        rates,
                    )

    def test_gemini_lite_uses_its_own_rule_and_unlisted_models_are_unavailable(self):
        lite = quote_for(PriceQuery(ModelRef("google", "gemini-2.5-flash-lite")))
        self.assertEqual(lite.matched_rule, "gemini-2.5-flash-lite")
        self.assertEqual(lite.input_per_million, 0.10)

        for model_id in ("gemini-3.9-flash", "gemini-1.5-pro", "gemini-3.1-pro-ish"):
            with self.subTest(model_id=model_id):
                quote = quote_for(PriceQuery(ModelRef("google", model_id)))
                self.assertFalse(quote.available)
                self.assertIsNone(quote.matched_rule)

        cross_provider = quote_for(PriceQuery(ModelRef("anthropic", "gemini-2.5-pro")))
        self.assertFalse(cross_provider.available)


    def test_gemini_pro_long_context_multipliers_start_above_200k_prompt_tokens(self):
        for model_id in ("gemini-2.5-pro", "gemini-3.1-pro", "gemini-3.1-pro-preview"):
            with self.subTest(model_id=model_id):
                quote = quote_for(PriceQuery(ModelRef("google", model_id)))
                self.assertEqual(long_context_multipliers(quote, 200_000), (1.0, 1.0))
                self.assertEqual(long_context_multipliers(quote, 200_001), (2.0, 1.5))

        for model in (
            ModelRef("google", "gemini-3.8-flash"),
            ModelRef("google", "gemini-4-argon"),
            ModelRef("google", "gemini-4-carbon"),
            ModelRef("google", "gemini-4-neon"),
            ModelRef("google", "gemini-unknown-pro"),
            ModelRef("anthropic", "claude-sonnet-5"),
            ModelRef("openai", "gpt-5.6"),
        ):
            with self.subTest(model=model):
                quote = quote_for(PriceQuery(model))
                self.assertEqual(long_context_multipliers(quote, 900_000), (1.0, 1.0))


if __name__ == "__main__":
    unittest.main()
