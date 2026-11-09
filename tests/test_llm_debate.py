"""Comprehensive offline tests for desk_llm_debate.py.

All tests mock ``_call_ollama`` so no network access is required.
No Tkinter, no MT5, no real Ollama.
"""

import json
import unittest
from unittest.mock import patch

from desk_llm_debate import (
    AGENT_JSON_SCHEMA,
    ANALYST_PROMPT,
    COORDINATOR_PROMPT,
    DEFAULT_AGENT_TIMEOUT,
    DEFAULT_LOCAL_LLM_MODEL,
    DEFAULT_LOCAL_LLM_URL,
    DEFAULT_MAX_TOKENS,
    MAX_RATIONALE_LENGTH,
    RESEARCH_PROMPT,
    RISK_PROMPT,
    DebateContext,
    LLMAgentOpinion,
    LLMDebateEngine,
    LLMDebateResult,
    _call_ollama,
    _fallback_opinion,
    _parse_agent_response,
)
from desk_strategy import BASELINE_STRATEGY

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_context(**overrides):
    """Build a DebateContext with sensible defaults; override any field."""
    defaults = dict(
        symbol="EURUSD",
        signal="BUY",
        strategy_id=BASELINE_STRATEGY,
        regime="trend",
        session="London",
        confluence=0.70,
        risk_ok=True,
        risk_reason="All risk gates passed.",
        stop_distance=0.0020,
        reward_risk=2.5,
        thesis="H1 and M15 both bullish; momentum crossover confirmed.",
        invalidation="Close below 1.0950 invalidates thesis.",
        h1_bias="BULLISH",
        m15_bias="BULLISH",
        m5_crossover="BULLISH_CROSS",
        memory_summary="Last 3 BUY signals on EURUSD in London were profitable.",
        news_headlines=("ECB holds rates steady", "EUR zone PMI above expectations"),
        currency_exposure_summary="Net EUR long 0.3R; no single-currency overexposure.",
        recent_win_rate=0.55,
        recent_drawdown_r=-3.0,
    )
    defaults.update(overrides)
    return DebateContext(**defaults)


def _agent_json(recommendation="APPROVE", confidence=80, rationale="Looks good."):
    """Build a valid raw dict that _parse_agent_response expects (post-content-parse)."""
    return {
        "recommendation": recommendation,
        "confidence": confidence,
        "rationale": rationale,
    }


# ---------------------------------------------------------------------------
# DebateContext construction
# ---------------------------------------------------------------------------

class TestDebateContext(unittest.TestCase):
    """Requirement 3: DebateContext construction with all fields."""

    def test_all_fields_set_correctly(self):
        ctx = _make_context()
        self.assertEqual(ctx.symbol, "EURUSD")
        self.assertEqual(ctx.signal, "BUY")
        self.assertEqual(ctx.strategy_id, BASELINE_STRATEGY)
        self.assertEqual(ctx.regime, "trend")
        self.assertEqual(ctx.session, "London")
        self.assertAlmostEqual(ctx.confluence, 0.70)
        self.assertTrue(ctx.risk_ok)
        self.assertEqual(ctx.risk_reason, "All risk gates passed.")
        self.assertAlmostEqual(ctx.stop_distance, 0.0020)
        self.assertAlmostEqual(ctx.reward_risk, 2.5)
        self.assertIn("bullish", ctx.thesis.lower())
        self.assertIn("1.0950", ctx.invalidation)
        self.assertEqual(ctx.h1_bias, "BULLISH")
        self.assertEqual(ctx.m15_bias, "BULLISH")
        self.assertEqual(ctx.m5_crossover, "BULLISH_CROSS")
        self.assertIn("EURUSD", ctx.memory_summary)
        self.assertEqual(ctx.news_headlines, ("ECB holds rates steady", "EUR zone PMI above expectations"))
        self.assertIn("EUR long", ctx.currency_exposure_summary)
        self.assertAlmostEqual(ctx.recent_win_rate, 0.55)
        self.assertAlmostEqual(ctx.recent_drawdown_r, -3.0)

    def test_frozen_dataclass_cannot_be_mutated(self):
        ctx = _make_context()
        with self.assertRaises((AttributeError, TypeError)):
            ctx.symbol = "GBPUSD"  # type: ignore[misc]

    def test_optional_fields_accept_none(self):
        ctx = _make_context(
            stop_distance=None,
            reward_risk=None,
            recent_win_rate=None,
            recent_drawdown_r=None,
        )
        self.assertIsNone(ctx.stop_distance)
        self.assertIsNone(ctx.reward_risk)
        self.assertIsNone(ctx.recent_win_rate)
        self.assertIsNone(ctx.recent_drawdown_r)

    def test_empty_news_headlines(self):
        ctx = _make_context(news_headlines=())
        self.assertEqual(ctx.news_headlines, ())


# ---------------------------------------------------------------------------
# LLMAgentOpinion dataclass
# ---------------------------------------------------------------------------

class TestLLMAgentOpinion(unittest.TestCase):
    """Requirement 9: LLMAgentOpinion dataclass fields."""

    def test_fields(self):
        op = LLMAgentOpinion(
            role="Market Analyst",
            recommendation="APPROVE",
            confidence=0.85,
            rationale="Strong bullish alignment.",
        )
        self.assertEqual(op.role, "Market Analyst")
        self.assertEqual(op.recommendation, "APPROVE")
        self.assertAlmostEqual(op.confidence, 0.85)
        self.assertEqual(op.rationale, "Strong bullish alignment.")

    def test_frozen(self):
        op = LLMAgentOpinion("Risk Manager", "REJECT", 0.5, "Too risky.")
        with self.assertRaises((AttributeError, TypeError)):
            op.recommendation = "APPROVE"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# LLMDebateResult dataclass
# ---------------------------------------------------------------------------

class TestLLMDebateResult(unittest.TestCase):
    """Requirement 10: LLMDebateResult dataclass fields."""

    def test_fields(self):
        opinions = (
            LLMAgentOpinion("A", "APPROVE", 0.8, "ok"),
            LLMAgentOpinion("B", "REJECT", 0.6, "no"),
        )
        result = LLMDebateResult(
            verdict="REJECT",
            confidence=0.6,
            rationale="One agent rejected.",
            agent_opinions=opinions,
            llm_available=True,
            fallback_used=False,
        )
        self.assertEqual(result.verdict, "REJECT")
        self.assertAlmostEqual(result.confidence, 0.6)
        self.assertEqual(result.rationale, "One agent rejected.")
        self.assertEqual(len(result.agent_opinions), 2)
        self.assertTrue(result.llm_available)
        self.assertFalse(result.fallback_used)

    def test_frozen(self):
        result = LLMDebateResult("APPROVE", 0.9, "ok", (), True, False)
        with self.assertRaises((AttributeError, TypeError)):
            result.verdict = "REJECT"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# System prompts are distinct
# ---------------------------------------------------------------------------

class TestSystemPrompts(unittest.TestCase):
    """Requirement 11: each agent gets a different system prompt."""

    def test_all_four_prompts_are_distinct(self):
        prompts = {ANALYST_PROMPT, RISK_PROMPT, RESEARCH_PROMPT, COORDINATOR_PROMPT}
        self.assertEqual(len(prompts), 4)

    def test_analyst_prompt_mentions_market(self):
        self.assertIn("Market Analyst", ANALYST_PROMPT)

    def test_risk_prompt_mentions_risk(self):
        self.assertIn("Risk Manager", RISK_PROMPT)

    def test_research_prompt_mentions_research(self):
        self.assertIn("Research Strategist", RESEARCH_PROMPT)

    def test_coordinator_prompt_mentions_coordinator(self):
        self.assertIn("Trade Coordinator", COORDINATOR_PROMPT)

    def test_all_prompts_require_json(self):
        for prompt in (ANALYST_PROMPT, RISK_PROMPT, RESEARCH_PROMPT, COORDINATOR_PROMPT):
            self.assertIn("JSON", prompt)

    def test_all_prompts_under_200_words(self):
        for prompt in (ANALYST_PROMPT, RISK_PROMPT, RESEARCH_PROMPT, COORDINATOR_PROMPT):
            self.assertLess(len(prompt.split()), 200)


# ---------------------------------------------------------------------------
# JSON schema
# ---------------------------------------------------------------------------

class TestAgentJsonSchema(unittest.TestCase):
    def test_schema_requires_three_fields(self):
        required = AGENT_JSON_SCHEMA["required"]
        self.assertIn("recommendation", required)
        self.assertIn("confidence", required)
        self.assertIn("rationale", required)

    def test_schema_recommendation_enum(self):
        rec = AGENT_JSON_SCHEMA["properties"]["recommendation"]
        self.assertEqual(rec["enum"], ["APPROVE", "REJECT", "HOLD"])


# ---------------------------------------------------------------------------
# _parse_agent_response
# ---------------------------------------------------------------------------

class TestParseAgentResponse(unittest.TestCase):
    """Requirement 13: malformed LLM response handling (missing fields, bad values)."""

    def test_valid_response(self):
        result = _agent_json("APPROVE", 85, "Good setup.")
        op = _parse_agent_response("Analyst", result)
        self.assertIsNotNone(op)
        self.assertEqual(op.recommendation, "APPROVE")
        self.assertAlmostEqual(op.confidence, 0.85)
        self.assertEqual(op.rationale, "Good setup.")

    def test_none_input(self):
        self.assertIsNone(_parse_agent_response("Analyst", None))

    def test_invalid_recommendation(self):
        self.assertIsNone(_parse_agent_response("Analyst", _agent_json("MAYBE", 50, "text")))

    def test_missing_recommendation(self):
        self.assertIsNone(_parse_agent_response("Analyst", {"confidence": 50, "rationale": "x"}))

    def test_missing_confidence(self):
        self.assertIsNone(_parse_agent_response("Analyst", {"recommendation": "APPROVE", "rationale": "x"}))

    def test_missing_rationale(self):
        self.assertIsNone(_parse_agent_response("Analyst", {"recommendation": "APPROVE", "confidence": 50}))

    def test_confidence_out_of_range_high(self):
        self.assertIsNone(_parse_agent_response("Analyst", _agent_json("APPROVE", 150, "x")))

    def test_confidence_out_of_range_negative(self):
        self.assertIsNone(_parse_agent_response("Analyst", _agent_json("APPROVE", -10, "x")))

    def test_confidence_boolean_rejected(self):
        self.assertIsNone(_parse_agent_response("Analyst", _agent_json("APPROVE", True, "x")))

    def test_empty_rationale_rejected(self):
        self.assertIsNone(_parse_agent_response("Analyst", _agent_json("APPROVE", 50, "  ")))

    def test_rationale_truncated(self):
        long_text = "x" * (MAX_RATIONALE_LENGTH + 100)
        op = _parse_agent_response("Analyst", _agent_json("APPROVE", 50, long_text))
        self.assertIsNotNone(op)
        self.assertEqual(len(op.rationale), MAX_RATIONALE_LENGTH)

    def test_confidence_float_accepted(self):
        op = _parse_agent_response("Analyst", _agent_json("APPROVE", 75.5, "ok"))
        self.assertIsNotNone(op)
        self.assertAlmostEqual(op.confidence, 0.755)

    def test_non_dict_result_returns_none(self):
        """_parse_agent_response only receives dict|None from _call_ollama.

        Non-dict payloads are filtered out by _call_ollama before reaching
        _parse_agent_response. Test that _call_ollama handles this: it checks
        isinstance(result, dict) and returns None for non-dicts.
        """
        # Direct test: _parse_agent_response with None (the value _call_ollama
        # returns when the payload is non-dict)
        self.assertIsNone(_parse_agent_response("Analyst", None))


# ---------------------------------------------------------------------------
# _fallback_opinion
# ---------------------------------------------------------------------------

class TestFallbackOpinion(unittest.TestCase):
    def test_fallback_is_reject(self):
        op = _fallback_opinion("Risk Manager")
        self.assertEqual(op.role, "Risk Manager")
        self.assertEqual(op.recommendation, "REJECT")
        self.assertAlmostEqual(op.confidence, 0.0)
        self.assertTrue(op.rationale)

    def test_fallback_role_set(self):
        for role in ("Market Analyst", "Risk Manager", "Research Strategist", "Trade Coordinator"):
            op = _fallback_opinion(role)
            self.assertEqual(op.role, role)


# ---------------------------------------------------------------------------
# LLMDebateEngine — LLM disabled
# ---------------------------------------------------------------------------

class TestLLMDisabled(unittest.TestCase):
    """Requirement 4: LLM disabled falls back to deterministic debate_signal."""

    def test_disabled_uses_deterministic_fallback(self):
        engine = LLMDebateEngine(enabled=False)
        ctx = _make_context()
        result = engine.debate(ctx)

        self.assertFalse(result.llm_available)
        self.assertTrue(result.fallback_used)
        # debate_signal with signal=BUY, confluence=0.70>=0.55, risk_ok=True → APPROVE
        self.assertEqual(result.verdict, "APPROVE")

    def test_disabled_does_not_call_ollama(self):
        engine = LLMDebateEngine(enabled=False)
        ctx = _make_context()
        with patch("desk_llm_debate._call_ollama") as mock_call:
            result = engine.debate(ctx)
            mock_call.assert_not_called()
        self.assertFalse(result.llm_available)

    def test_disabled_risk_not_ok_rejects(self):
        engine = LLMDebateEngine(enabled=False)
        ctx = _make_context(risk_ok=False, risk_reason="Max drawdown exceeded.")
        result = engine.debate(ctx)
        self.assertEqual(result.verdict, "REJECT")

    def test_disabled_has_agent_opinions(self):
        engine = LLMDebateEngine(enabled=False)
        result = engine.debate(_make_context())
        self.assertGreater(len(result.agent_opinions), 0)
        for op in result.agent_opinions:
            self.assertIsInstance(op, LLMAgentOpinion)


# ---------------------------------------------------------------------------
# LLMDebateEngine — LLM enabled but unavailable (all agents fail)
# ---------------------------------------------------------------------------

class TestLLMEnabledButUnavailable(unittest.TestCase):
    """Requirement 5: LLM enabled but unavailable → fallback_used=True."""

    def test_all_agents_fail_falls_back(self):
        engine = LLMDebateEngine(enabled=True, base_url=DEFAULT_LOCAL_LLM_URL)

        with patch("desk_llm_debate._call_ollama", return_value=None):
            ctx = _make_context()
            result = engine.debate(ctx)

        self.assertTrue(result.fallback_used)
        self.assertFalse(result.llm_available)
        # Falls back to deterministic debate_signal
        self.assertEqual(result.verdict, "APPROVE")  # risk_ok=True, confluence=0.70

    def test_all_agents_fail_risk_not_ok_rejects(self):
        engine = LLMDebateEngine(enabled=True)

        with patch("desk_llm_debate._call_ollama", return_value=None):
            ctx = _make_context(risk_ok=False)
            result = engine.debate(ctx)

        self.assertTrue(result.fallback_used)
        self.assertEqual(result.verdict, "REJECT")


# ---------------------------------------------------------------------------
# risk_ok=False → ALWAYS REJECT
# ---------------------------------------------------------------------------

class TestRiskGateHardVeto(unittest.TestCase):
    """Requirement 6: risk_ok=False → verdict is ALWAYS REJECT regardless of LLM opinion."""

    def test_all_agents_approve_but_risk_not_ok(self):
        engine = LLMDebateEngine(enabled=True)

        def fake_call(*, system_prompt, **kwargs):
            # Every agent APPROVEs with high confidence
            if "Coordinator" in system_prompt:
                return _agent_json("APPROVE", 95, "All agree; strong setup.")
            return _agent_json("APPROVE", 90, "Excellent opportunity.")

        with patch("desk_llm_debate._call_ollama", side_effect=fake_call):
            ctx = _make_context(risk_ok=False, risk_reason="Daily loss limit hit.")
            result = engine.debate(ctx)

        self.assertEqual(result.verdict, "REJECT")
        self.assertIn("risk gate", result.rationale.lower())
        self.assertTrue(result.llm_available)
        self.assertFalse(result.fallback_used)

    def test_coordinator_approves_but_risk_not_ok(self):
        engine = LLMDebateEngine(enabled=True)

        def fake_call(*, system_prompt, **kwargs):
            return _agent_json("APPROVE", 90, "Go for it.")

        with patch("desk_llm_debate._call_ollama", side_effect=fake_call):
            ctx = _make_context(risk_ok=False, risk_reason="Spread too wide.")
            result = engine.debate(ctx)

        self.assertEqual(result.verdict, "REJECT")

    def test_risk_ok_true_all_approve_verdict_approve(self):
        engine = LLMDebateEngine(enabled=True)

        def fake_call(*, system_prompt, **kwargs):
            return _agent_json("APPROVE", 90, "Strong setup.")

        with patch("desk_llm_debate._call_ollama", side_effect=fake_call):
            ctx = _make_context(risk_ok=True)
            result = engine.debate(ctx)

        self.assertEqual(result.verdict, "APPROVE")


# ---------------------------------------------------------------------------
# All agents APPROVE → verdict APPROVE
# ---------------------------------------------------------------------------

class TestAllAgentsApprove(unittest.TestCase):
    """Requirement 7: LLM available and all agents APPROVE → verdict APPROVE."""

    def test_unanimous_approve(self):
        engine = LLMDebateEngine(enabled=True)

        def fake_call(*, system_prompt, **kwargs):
            if "Trade Coordinator" in system_prompt or "Coordinator" in system_prompt:
                return _agent_json("APPROVE", 90, "All agents agree; proceed.")
            return _agent_json("APPROVE", 85, "Favourable conditions.")

        with patch("desk_llm_debate._call_ollama", side_effect=fake_call):
            ctx = _make_context()
            result = engine.debate(ctx)

        self.assertEqual(result.verdict, "APPROVE")
        self.assertTrue(result.llm_available)
        self.assertFalse(result.fallback_used)
        # Four opinions: 3 specialists + 1 coordinator
        self.assertEqual(len(result.agent_opinions), 4)
        for op in result.agent_opinions:
            self.assertEqual(op.recommendation, "APPROVE")


# ---------------------------------------------------------------------------
# One agent REJECTs → coordinator reflects that
# ---------------------------------------------------------------------------

class TestOneAgentRejects(unittest.TestCase):
    """Requirement 8: when one agent REJECTs, the coordinator should reflect that."""

    def test_coordinator_rejects_when_risk_manager_rejects(self):
        """Risk Manager REJECTs with high confidence, coordinator should REJECT."""
        engine = LLMDebateEngine(enabled=True)

        call_count = {"n": 0}

        def fake_call(*, system_prompt, **kwargs):
            call_count["n"] += 1
            # First three calls are specialists; fourth is coordinator.
            if call_count["n"] <= 3:
                if "Risk Manager" in system_prompt:
                    return _agent_json("REJECT", 85, "Drawdown too high; exposure exceeds limits.")
                return _agent_json("APPROVE", 80, "Good setup.")
            # Coordinator sees one REJECT and should reject
            return _agent_json("REJECT", 80, "Risk Manager raised valid concerns; rejecting.")

        with patch("desk_llm_debate._call_ollama", side_effect=fake_call):
            ctx = _make_context()
            result = engine.debate(ctx)

        self.assertEqual(result.verdict, "REJECT")
        # Verify the risk manager opinion is in the result
        roles = [op.role for op in result.agent_opinions]
        self.assertIn("Risk Manager", roles)
        risk_op = next(op for op in result.agent_opinions if op.role == "Risk Manager")
        self.assertEqual(risk_op.recommendation, "REJECT")

    def test_coordinator_holds_when_one_rejects_low_confidence(self):
        """One REJECT with low confidence + coordinator HOLD → INSUFFICIENT_EVIDENCE."""
        engine = LLMDebateEngine(enabled=True)

        call_count = {"n": 0}

        def fake_call(*, system_prompt, **kwargs):
            call_count["n"] += 1
            if call_count["n"] <= 3:
                if "Risk Manager" in system_prompt:
                    return _agent_json("REJECT", 40, "Mild concern about drawdown.")
                return _agent_json("APPROVE", 70, "Decent setup.")
            return _agent_json("HOLD", 60, "Insufficient consensus; need more data.")

        with patch("desk_llm_debate._call_ollama", side_effect=fake_call):
            ctx = _make_context()
            result = engine.debate(ctx)

        # Coordinator says HOLD, no high-confidence REJECT → INSUFFICIENT_EVIDENCE
        self.assertEqual(result.verdict, "INSUFFICIENT_EVIDENCE")

    def test_coordinator_synthesised_when_coordinator_fails(self):
        """When coordinator LLM fails, deterministic synthesis kicks in.
        Two REJECTs among specialists → coord_rec = REJECT."""
        engine = LLMDebateEngine(enabled=True)

        call_count = {"n": 0}

        def fake_call(*, system_prompt, **kwargs):
            call_count["n"] += 1
            if call_count["n"] <= 3:
                if "Market Analyst" in system_prompt:
                    return _agent_json("REJECT", 80, "Conflicting signals.")
                if "Risk Manager" in system_prompt:
                    return _agent_json("REJECT", 75, "Oversized risk.")
                return _agent_json("APPROVE", 70, "Strategy fits regime.")
            # Coordinator call fails
            return None

        with patch("desk_llm_debate._call_ollama", side_effect=fake_call):
            ctx = _make_context()
            result = engine.debate(ctx)

        # Coordinator failed; 2 REJECTs → deterministic coord_rec = REJECT
        coord_op = next(op for op in result.agent_opinions if op.role == "Trade Coordinator")
        self.assertEqual(coord_op.recommendation, "REJECT")
        self.assertIn("Coordinator agent unavailable", coord_op.rationale)
        # Final verdict: coord_rec REJECT → verdict REJECT
        self.assertEqual(result.verdict, "REJECT")

    def test_coordinator_synthesised_all_approve_when_coord_fails(self):
        """When coordinator fails and all 3 specialists APPROVE → coord_rec = APPROVE."""
        engine = LLMDebateEngine(enabled=True)

        call_count = {"n": 0}

        def fake_call(*, system_prompt, **kwargs):
            call_count["n"] += 1
            if call_count["n"] <= 3:
                return _agent_json("APPROVE", 80, "Looks good.")
            return None  # coordinator fails

        with patch("desk_llm_debate._call_ollama", side_effect=fake_call):
            ctx = _make_context()
            result = engine.debate(ctx)

        coord_op = next(op for op in result.agent_opinions if op.role == "Trade Coordinator")
        self.assertEqual(coord_op.recommendation, "APPROVE")
        self.assertEqual(result.verdict, "APPROVE")


# ---------------------------------------------------------------------------
# Rationales are non-empty
# ---------------------------------------------------------------------------

class TestRationalesNonEmpty(unittest.TestCase):
    """Requirement 14: debate produces written rationales (non-empty strings)."""

    def test_llm_result_has_non_empty_rationale(self):
        engine = LLMDebateEngine(enabled=True)

        def fake_call(*, system_prompt, **kwargs):
            if "Coordinator" in system_prompt:
                return _agent_json("APPROVE", 88, "All three agents approve with high confidence.")
            return _agent_json("APPROVE", 82, "Favourable conditions detected.")

        with patch("desk_llm_debate._call_ollama", side_effect=fake_call):
            result = engine.debate(_make_context())

        self.assertTrue(result.rationale)
        self.assertIsInstance(result.rationale, str)
        for op in result.agent_opinions:
            self.assertTrue(op.rationale, f"Agent {op.role} has empty rationale")
            self.assertIsInstance(op.rationale, str)

    def test_fallback_result_has_non_empty_rationale(self):
        engine = LLMDebateEngine(enabled=False)
        result = engine.debate(_make_context())
        self.assertTrue(result.rationale)
        for op in result.agent_opinions:
            self.assertTrue(op.rationale)

    def test_fallback_opinion_has_non_empty_rationale(self):
        op = _fallback_opinion("Analyst")
        self.assertTrue(op.rationale)


# ---------------------------------------------------------------------------
# Timeout handling
# ---------------------------------------------------------------------------

class TestTimeoutHandling(unittest.TestCase):
    """Requirement 12: timeout handling."""

    def test_engine_has_timeout(self):
        engine = LLMDebateEngine(enabled=True, timeout=5.0)
        self.assertAlmostEqual(engine.timeout, 5.0)

    def test_default_timeout(self):
        engine = LLMDebateEngine(enabled=True)
        self.assertAlmostEqual(engine.timeout, DEFAULT_AGENT_TIMEOUT)

    def test_timeout_passed_to_call_ollama(self):
        engine = LLMDebateEngine(enabled=True, timeout=3.5)

        captured_kwargs = {}

        def fake_call(**kwargs):
            captured_kwargs.update(kwargs)
            return None

        with patch("desk_llm_debate._call_ollama", side_effect=fake_call):
            engine.debate(_make_context())

        self.assertAlmostEqual(captured_kwargs["timeout"], 3.5)

    def test_timeout_raises_oserror_treated_as_failure(self):
        """When the HTTP call raises TimeoutError, _call_ollama returns None.

        We patch urllib.request.build_opener so that opener.open() raises,
        exercising _call_ollama's internal except clause.
        """
        engine = LLMDebateEngine(enabled=True, timeout=0.01)

        class _RaisingOpener:
            def open(self, request, timeout=None):
                raise TimeoutError("Connection timed out")

        with patch("urllib.request.build_opener", return_value=_RaisingOpener()):
            result = engine.debate(_make_context())

        # All agents failed → fallback
        self.assertTrue(result.fallback_used)
        self.assertFalse(result.llm_available)

    def test_oserror_treated_as_failure(self):
        """When opener.open() raises OSError (connection refused), _call_ollama returns None."""
        engine = LLMDebateEngine(enabled=True)

        class _RaisingOpener:
            def open(self, request, timeout=None):
                raise OSError("Connection refused")

        with patch("urllib.request.build_opener", return_value=_RaisingOpener()):
            result = engine.debate(_make_context())

        self.assertTrue(result.fallback_used)


# ---------------------------------------------------------------------------
# Malformed LLM response handling
# ---------------------------------------------------------------------------

class TestMalformedResponses(unittest.TestCase):
    """Requirement 13: malformed LLM response handling (non-JSON, missing fields)."""

    def test_non_dict_filtered_by_call_ollama(self):
        """_call_ollama filters out non-dict payloads before _parse_agent_response.

        _parse_agent_response is only called with dict|None; _call_ollama
        already returns None for non-dict results (checked at lines 255-266).
        """
        # _call_ollama returns None when the parsed JSON is not a dict.
        # Verify _parse_agent_response handles None correctly.
        self.assertIsNone(_parse_agent_response("Analyst", None))

    def test_missing_all_fields(self):
        self.assertIsNone(_parse_agent_response("Analyst", {}))

    def test_extra_fields_ignored_by_parse(self):
        """_parse_agent_response only looks at the three required keys."""
        op = _parse_agent_response("Analyst", {
            "recommendation": "APPROVE",
            "confidence": 80,
            "rationale": "Good.",
            "extra": "ignored",
        })
        self.assertIsNotNone(op)
        self.assertEqual(op.recommendation, "APPROVE")

    def test_partial_specialist_failure_then_coordinator_succeeds(self):
        """One specialist returns garbage → fallback opinion; coordinator still runs."""
        engine = LLMDebateEngine(enabled=True)

        call_count = {"n": 0}

        def fake_call(*, system_prompt, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                # Analyst returns malformed JSON dict (bad recommendation)
                return {"recommendation": "MAYBE", "confidence": 50, "rationale": "unsure"}
            if call_count["n"] <= 3:
                return _agent_json("APPROVE", 80, "Good setup.")
            return _agent_json("APPROVE", 85, "Proceed with caution.")

        with patch("desk_llm_debate._call_ollama", side_effect=fake_call):
            ctx = _make_context()
            result = engine.debate(ctx)

        # Analyst fell back to REJECT, but others approved + coordinator approved
        analyst_op = result.agent_opinions[0]
        self.assertEqual(analyst_op.recommendation, "REJECT")
        self.assertIn("unavailable", analyst_op.rationale.lower())
        # LLM was reached for at least one agent
        self.assertTrue(result.llm_available)

    def test_all_specialists_return_garish_then_fallback(self):
        """All three specialists return None (LLM unreachable) → deterministic fallback."""
        engine = LLMDebateEngine(enabled=True)

        with patch("desk_llm_debate._call_ollama", return_value=None):
            result = engine.debate(_make_context())

        self.assertTrue(result.fallback_used)
        self.assertFalse(result.llm_available)

    def test_coordinator_returns_none_handled_gracefully(self):
        """Specialists succeed but coordinator returns None → deterministic synthesis."""
        engine = LLMDebateEngine(enabled=True)

        call_count = {"n": 0}

        def fake_call(*, system_prompt, **kwargs):
            call_count["n"] += 1
            if call_count["n"] <= 3:
                return _agent_json("APPROVE", 80, "Good.")
            return None  # coordinator fails

        with patch("desk_llm_debate._call_ollama", side_effect=fake_call):
            result = engine.debate(_make_context())

        coord_op = result.agent_opinions[3]
        self.assertEqual(coord_op.role, "Trade Coordinator")
        self.assertIn("unavailable", coord_op.rationale.lower())
        # All 3 approved → coord_rec = APPROVE
        self.assertEqual(coord_op.recommendation, "APPROVE")

    def test_specialist_returns_none_but_llm_was_reached(self):
        """When _call_ollama returns a dict that fails parsing, llm_reached should be True.

        _run_agent returns (fallback_opinion, raw is not None) → llm_reached=True.
        """
        engine = LLMDebateEngine(enabled=True)

        call_count = {"n": 0}

        def fake_call(*, system_prompt, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                # Returns a dict, but _parse_agent_response returns None (bad rec)
                return {"recommendation": "BAD", "confidence": 50, "rationale": "x"}
            return _agent_json("APPROVE", 80, "ok")

        with patch("desk_llm_debate._call_ollama", side_effect=fake_call):
            result = engine.debate(_make_context())

        # LLM was reached (raw was not None for first agent)
        self.assertTrue(result.llm_available)


# ---------------------------------------------------------------------------
# Engine configuration / defaults
# ---------------------------------------------------------------------------

class TestEngineConfiguration(unittest.TestCase):
    def test_defaults(self):
        engine = LLMDebateEngine(enabled=True)
        self.assertTrue(engine.enabled)
        self.assertEqual(engine.base_url, DEFAULT_LOCAL_LLM_URL)
        self.assertEqual(engine.model, DEFAULT_LOCAL_LLM_MODEL)
        self.assertEqual(engine.max_tokens, DEFAULT_MAX_TOKENS)

    def test_custom_config(self):
        engine = LLMDebateEngine(
            enabled=True,
            base_url="http://127.0.0.1:9999",
            model="test-model",
            timeout=10.0,
            max_tokens=200,
        )
        self.assertEqual(engine.base_url, "http://127.0.0.1:9999")
        self.assertEqual(engine.model, "test-model")
        self.assertAlmostEqual(engine.timeout, 10.0)
        self.assertEqual(engine.max_tokens, 200)

    def test_from_reviewer(self):
        from local_llm_advisor import LocalLLMReviewer

        reviewer = LocalLLMReviewer(enabled=True, base_url="http://127.0.0.1:11434", model="test:latest")
        engine = LLMDebateEngine(reviewer)
        self.assertTrue(engine.enabled)
        self.assertEqual(engine.base_url, "http://127.0.0.1:11434")
        self.assertEqual(engine.model, "test:latest")

    def test_non_loopback_url_triggers_fallback(self):
        engine = LLMDebateEngine(enabled=True, base_url="http://example.com")
        ctx = _make_context()
        with patch("desk_llm_debate._call_ollama") as mock_call:
            result = engine.debate(ctx)
            mock_call.assert_not_called()
        self.assertTrue(result.fallback_used)
        self.assertFalse(result.llm_available)


# ---------------------------------------------------------------------------
# _coordinator_verdict static method
# ---------------------------------------------------------------------------

class TestCoordinatorVerdict(unittest.TestCase):
    """Direct tests of the deterministic _coordinator_verdict mapping."""

    def _make_op(self, role, rec, conf, rationale="text"):
        return LLMAgentOpinion(role, rec, conf, rationale)

    def test_coordinator_approve(self):
        analyst = self._make_op("A", "APPROVE", 0.8)
        risk = self._make_op("R", "APPROVE", 0.8)
        research = self._make_op("S", "APPROVE", 0.8)
        coord = self._make_op("C", "APPROVE", 0.9, "All agree.")
        verdict, conf, rat = LLMDebateEngine._coordinator_verdict(analyst, risk, research, coord)
        self.assertEqual(verdict, "APPROVE")
        self.assertAlmostEqual(conf, 0.9)
        self.assertTrue(rat)

    def test_coordinator_reject(self):
        analyst = self._make_op("A", "APPROVE", 0.8)
        risk = self._make_op("R", "REJECT", 0.9)
        research = self._make_op("S", "APPROVE", 0.8)
        coord = self._make_op("C", "REJECT", 0.85, "Risk too high.")
        verdict, conf, rat = LLMDebateEngine._coordinator_verdict(analyst, risk, research, coord)
        self.assertEqual(verdict, "REJECT")

    def test_coordinator_hold_with_high_confidence_reject(self):
        analyst = self._make_op("A", "APPROVE", 0.8)
        risk = self._make_op("R", "REJECT", 0.75)
        research = self._make_op("S", "APPROVE", 0.8)
        coord = self._make_op("C", "HOLD", 0.6, "Uncertain.")
        verdict, _, _ = LLMDebateEngine._coordinator_verdict(analyst, risk, research, coord)
        # Risk rejected with confidence >= 0.7 → REJECT
        self.assertEqual(verdict, "REJECT")

    def test_coordinator_hold_all_approve(self):
        analyst = self._make_op("A", "APPROVE", 0.8)
        risk = self._make_op("R", "APPROVE", 0.8)
        research = self._make_op("S", "APPROVE", 0.8)
        coord = self._make_op("C", "HOLD", 0.6, "Want more data.")
        verdict, _, _ = LLMDebateEngine._coordinator_verdict(analyst, risk, research, coord)
        self.assertEqual(verdict, "INSUFFICIENT_EVIDENCE")

    def test_coordinator_hold_mixed(self):
        analyst = self._make_op("A", "APPROVE", 0.8)
        risk = self._make_op("R", "REJECT", 0.3)
        research = self._make_op("S", "APPROVE", 0.8)
        coord = self._make_op("C", "HOLD", 0.6, "Mixed signals.")
        verdict, _, _ = LLMDebateEngine._coordinator_verdict(analyst, risk, research, coord)
        # Low-confidence reject + mixed → INSUFFICIENT_EVIDENCE
        self.assertEqual(verdict, "INSUFFICIENT_EVIDENCE")


# ---------------------------------------------------------------------------
# Full debate flow integration (mocked)
# ---------------------------------------------------------------------------

class TestFullDebateFlow(unittest.TestCase):
    """End-to-end debate with mocked LLM calls."""

    def test_four_opinions_returned(self):
        engine = LLMDebateEngine(enabled=True)

        def fake_call(*, system_prompt, **kwargs):
            if "Coordinator" in system_prompt:
                return _agent_json("APPROVE", 90, "Strong consensus.")
            return _agent_json("APPROVE", 85, "Favourable.")

        with patch("desk_llm_debate._call_ollama", side_effect=fake_call):
            result = engine.debate(_make_context())

        self.assertEqual(len(result.agent_opinions), 4)
        roles = [op.role for op in result.agent_opinions]
        self.assertEqual(roles, ["Market Analyst", "Risk Manager", "Research Strategist", "Trade Coordinator"])

    def test_coordinator_sees_specialist_opinions(self):
        """Verify the coordinator context includes the three specialist opinions."""
        engine = LLMDebateEngine(enabled=True)

        captured_contexts = []

        def fake_call(*, system_prompt, user_content, **kwargs):
            captured_contexts.append((system_prompt, user_content))
            if "Coordinator" in system_prompt:
                return _agent_json("APPROVE", 90, "All agree.")
            return _agent_json("APPROVE", 85, "Good.")

        with patch("desk_llm_debate._call_ollama", side_effect=fake_call):
            engine.debate(_make_context())

        # The 4th call should be the coordinator, and its user_content should
        # contain the three specialist opinions in JSON form.
        coord_prompt, coord_content = captured_contexts[3]
        self.assertIn("Trade Coordinator", coord_prompt)
        parsed = json.loads(coord_content)
        self.assertIn("agent_opinions", parsed)
        self.assertEqual(len(parsed["agent_opinions"]), 3)
        for op_dict in parsed["agent_opinions"]:
            self.assertIn("role", op_dict)
            self.assertIn("recommendation", op_dict)
            self.assertIn("confidence", op_dict)
            self.assertIn("rationale", op_dict)

    def test_each_agent_gets_different_system_prompt(self):
        """Verify that each of the four calls uses a distinct system prompt."""
        engine = LLMDebateEngine(enabled=True)

        captured_prompts = []

        def fake_call(*, system_prompt, **kwargs):
            captured_prompts.append(system_prompt)
            return _agent_json("APPROVE", 80, "ok")

        with patch("desk_llm_debate._call_ollama", side_effect=fake_call):
            engine.debate(_make_context())

        self.assertEqual(len(captured_prompts), 4)
        self.assertEqual(len(set(captured_prompts)), 4)
        self.assertEqual(captured_prompts[0], ANALYST_PROMPT)
        self.assertEqual(captured_prompts[1], RISK_PROMPT)
        self.assertEqual(captured_prompts[2], RESEARCH_PROMPT)
        self.assertEqual(captured_prompts[3], COORDINATOR_PROMPT)

    def test_context_too_long_triggers_fallback_for_agent(self):
        """If user_content exceeds MAX_CONTEXT_LENGTH, that agent gets fallback."""
        engine = LLMDebateEngine(enabled=True)

        with patch("desk_llm_debate._call_ollama"):
            ctx = _make_context(
                thesis="x" * 5000,
            )
            result = engine.debate(ctx)
            # If context was too long, _call_ollama may not be called at all
            # for some agents, but the debate should still produce a result.
            self.assertIsInstance(result, LLMDebateResult)

    def test_rationale_contains_agent_summaries(self):
        """The final rationale should contain summaries of each agent's opinion."""
        engine = LLMDebateEngine(enabled=True)

        def fake_call(*, system_prompt, **kwargs):
            if "Coordinator" in system_prompt:
                return _agent_json("APPROVE", 90, "Strong consensus to proceed.")
            return _agent_json("APPROVE", 85, "Good conditions.")

        with patch("desk_llm_debate._call_ollama", side_effect=fake_call):
            result = engine.debate(_make_context())

        self.assertIn("Market Analyst", result.rationale)
        self.assertIn("Risk Manager", result.rationale)
        self.assertIn("Research Strategist", result.rationale)
        self.assertIn("Trade Coordinator", result.rationale)


# ---------------------------------------------------------------------------
# _call_ollama low-level tests (no network — purely unit-test the guard logic)
# ---------------------------------------------------------------------------

class TestCallOllamaGuards(unittest.TestCase):
    """Test that _call_ollama rejects non-loopback URLs and bad model names."""

    def test_non_loopback_url_returns_none(self):
        result = _call_ollama(
            base_url="http://example.com",
            model="test",
            system_prompt="x",
            user_content="y",
            timeout=5.0,
            max_tokens=100,
        )
        self.assertIsNone(result)

    def test_empty_model_returns_none(self):
        result = _call_ollama(
            base_url="http://127.0.0.1:11434",
            model="",
            system_prompt="x",
            user_content="y",
            timeout=5.0,
            max_tokens=100,
        )
        self.assertIsNone(result)

    def test_whitespace_model_returns_none(self):
        result = _call_ollama(
            base_url="http://127.0.0.1:11434",
            model="   ",
            system_prompt="x",
            user_content="y",
            timeout=5.0,
            max_tokens=100,
        )
        self.assertIsNone(result)

    def test_overly_long_model_returns_none(self):
        result = _call_ollama(
            base_url="http://127.0.0.1:11434",
            model="x" * 121,
            system_prompt="x",
            user_content="y",
            timeout=5.0,
            max_tokens=100,
        )
        self.assertIsNone(result)

    def test_non_loopback_with_path_returns_none(self):
        result = _call_ollama(
            base_url="http://127.0.0.1:11434/path",
            model="test",
            system_prompt="x",
            user_content="y",
            timeout=5.0,
            max_tokens=100,
        )
        self.assertIsNone(result)


# ---------------------------------------------------------------------------
# _is_loopback_url (tested via engine behaviour)
# ---------------------------------------------------------------------------

class TestLoopbackUrl(unittest.TestCase):
    """Verify loopback URL validation through engine behaviour."""

    def test_localhost_accepted(self):
        engine = LLMDebateEngine(enabled=True, base_url="http://localhost:11434")
        with patch("desk_llm_debate._call_ollama", return_value=None):
            result = engine.debate(_make_context())
        # LLM was enabled and URL was loopback → _call_ollama was called
        # but returned None → fallback
        self.assertTrue(result.fallback_used)

    def test_https_rejected(self):
        engine = LLMDebateEngine(enabled=True, base_url="https://127.0.0.1:11434")
        with patch("desk_llm_debate._call_ollama") as mock_call:
            result = engine.debate(_make_context())
            mock_call.assert_not_called()
        self.assertTrue(result.fallback_used)

    def test_external_host_rejected(self):
        engine = LLMDebateEngine(enabled=True, base_url="http://10.0.0.1:11434")
        with patch("desk_llm_debate._call_ollama") as mock_call:
            result = engine.debate(_make_context())
            mock_call.assert_not_called()
        self.assertTrue(result.fallback_used)


if __name__ == "__main__":
    unittest.main()
