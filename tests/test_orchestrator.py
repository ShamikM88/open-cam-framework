"""Tests for scripts/orchestrator.py: verdict parsing, the Maker-Checker
governance loop, per-iteration checkpointing, deterministic policy
enforcement, and export gating.

run_pipeline() reads agents/*.md, config/style_guide.md, and
templates/cam/*.md relative to the current working directory (same as
deal_export.py / state_manager.py's own base_dir=None convention) -- the
`project_root` fixture below builds a minimal fake project in tmp_path and
chdirs into it so these tests never touch the real repository's deals/ or
templates/ directories.

Since _apply_deterministic_policy_checks() now forces REJECTED whenever a
draft's trailing structured JSON block doesn't cover every required CP and
risk category, every MockClient "draft" response that a test expects to be
approved and exported must include a *compliant* block -- see
_compliant_draft() below. Drafts used only to exercise an LLM-originated (or
deliberately triggered code-enforced) REJECTED path don't need one.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import docx
import pytest

from guarantor_test_support import make_guarantor_record, guarantor_covenant, guarantee_row
from orchestrator import (
    MAX_REVIEW_ITERATIONS,
    MISSING_CREDENTIALS_MESSAGE,
    MissingCredentialsError,
    REQUIRED_RISK_TAXONOMY,
    _apply_deterministic_policy_checks,
    _build_grounding_context,
    _check_reported_figures,
    _xml_block,
    _completion_kwargs,
    _compute_collateral_cover_pct,
    _content_hash,
    _default_client,
    _ground_truth_figures,
    _load_multi_period_financials,
    _normalize_category,
    _resolve_maker_checker_config,
    _values_match,
    evaluate_financial_model,
    parse_underwriter_output,
    parse_verdict,
    run_pipeline,
)
from state_manager import StateError, read_state, state_path, write_state
from numeric_validation import validate_collateral_inputs
from response_utils import EmptyModelResponseError, ModelResponseTruncatedError


class MockClient:
    """Stand-in for anthropic.Anthropic: returns each response in `responses`,
    in order, from successive .messages.create() calls. Also records every
    call's kwargs (self.calls) so a test can assert on what model/
    temperature/etc. a given call actually received -- e.g. confirming the
    Maker and Checker calls used different configured models."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.call_count = 0
        self.calls = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.call_count += 1
        self.calls.append(kwargs)
        if not self.responses:
            raise AssertionError("MockClient received more calls than responses were queued")
        response = self.responses.pop(0)
        if hasattr(response, "content"):
            return response
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=response)])


# config/settings.json ships checked into the real repo with maker_model
# already set (a fork gets a working config automatically) -- this fixture
# mirrors that so every test gets a resolvable config by default, same as
# production. Tests specifically about a missing/malformed config (below)
# override or remove this file themselves.
DEFAULT_TEST_MAKER_MODEL = "claude-test-maker-model"


@pytest.fixture
def project_root(tmp_path, monkeypatch):
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()
    (agents_dir / "underwriter_agent.md").write_text("MAKER PROMPT", encoding="utf-8")
    (agents_dir / "risk_reviewer_agent.md").write_text("CHECKER PROMPT", encoding="utf-8")

    cam_dir = tmp_path / "templates" / "cam"
    cam_dir.mkdir(parents=True)
    (cam_dir / "corporate_credit_cam.md").write_text("TEMPLATE", encoding="utf-8")

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text(
        json.dumps({"maker_model": DEFAULT_TEST_MAKER_MODEL}), encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    return tmp_path


# ---------------------------------------------------------------------------
# _resolve_maker_checker_config()/_completion_kwargs(): the Maker and
# Checker may use independent model identifiers. Unsupported legacy
# temperature settings are warned about and never reach the API.
# ---------------------------------------------------------------------------

def test_resolve_maker_checker_config_raises_when_no_config_file_at_all(tmp_path, monkeypatch):
    """config/settings.json ships checked into the repo with maker_model
    already set -- a fork gets a working config automatically. No config
    file at all (as opposed to project_root's normal fixture setup) means
    it was deleted or this is some other genuinely broken setup, not "a
    fresh install that hasn't configured it yet" -- silently substituting
    a hardcoded fallback model would let a real deal draft on an
    unconfigured, untracked model with no indication anything was wrong
    (the config-drift failure mode issue #34 was about). Uses a bare
    tmp_path/monkeypatch rather than project_root, since the whole point
    here is the *absence* of config/settings.json -- project_root's own
    fixture setup always creates one."""
    monkeypatch.chdir(tmp_path)
    with pytest.raises(RuntimeError, match="maker_model"):
        _resolve_maker_checker_config()


def test_resolve_maker_checker_config_reads_model_from_settings(project_root):
    (project_root / "config" / "settings.json").write_text(
        json.dumps({"maker_model": "claude-custom-v9"}), encoding="utf-8",
    )

    config = _resolve_maker_checker_config()
    assert config["maker_model"] == "claude-custom-v9"
    assert config["checker_model"] == "claude-custom-v9"  # still no separate override given


def test_resolve_maker_checker_config_checker_model_independent_of_maker(project_root):
    """The core of the model-independence fix: an explicit checker_model
    must NOT be overridden by the maker's model."""
    (project_root / "config" / "settings.json").write_text(json.dumps({
        "maker_model": "claude-maker-model",
        "checker_model": "claude-checker-model",
    }), encoding="utf-8")

    config = _resolve_maker_checker_config()
    assert config["maker_model"] == "claude-maker-model"
    assert config["checker_model"] == "claude-checker-model"


def test_resolve_maker_checker_config_warns_and_ignores_legacy_temperature_settings(
    project_root, capsys,
):
    (project_root / "config" / "settings.json").write_text(json.dumps({
        "maker_model": "claude-maker-model",
        "checker_model": "claude-checker-model",
        "maker_temperature": 0.3,
        "checker_temperature": 0.2,
    }), encoding="utf-8")

    config = _resolve_maker_checker_config()
    assert config == {
        "maker_model": "claude-maker-model",
        "checker_model": "claude-checker-model",
    }
    capsys.readouterr()  # the direct call above warned once; the pipeline run below is counted on its own

    # Exercise actual request kwargs as well as the config resolver: neither
    # legacy temperature may be passed through to the Maker or Checker call.
    client = MockClient([_compliant_draft(), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit", client=client)
    assert len(client.calls) == 2
    assert all("extra_body" not in call for call in client.calls)
    assert all("temperature" not in call for call in client.calls)

    warning = capsys.readouterr().err
    assert "maker_temperature" in warning
    assert "checker_temperature" in warning
    assert "claude-maker-model" in warning and "claude-checker-model" in warning, "the warning names the models"
    assert "ignored" in warning.lower()
    assert warning.count("warning:") == 1, "one warning for the whole run, not one per call or iteration"


def test_a_single_legacy_temperature_key_warns_naming_only_that_key_and_its_model(project_root, capsys):
    (project_root / "config" / "settings.json").write_text(json.dumps({
        "maker_model": "claude-maker-model", "checker_model": "claude-checker-model", "checker_temperature": 0.2,
    }), encoding="utf-8")

    config = _resolve_maker_checker_config()

    assert config == {"maker_model": "claude-maker-model", "checker_model": "claude-checker-model"}
    warning = capsys.readouterr().err
    assert warning.count("warning:") == 1
    assert "checker_temperature" in warning and "claude-checker-model" in warning
    assert "maker_temperature" not in warning


def test_resolve_maker_checker_config_raises_on_malformed_settings(tmp_path, monkeypatch):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text("{not valid json", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    with pytest.raises(RuntimeError, match="maker_model"):
        _resolve_maker_checker_config()


def test_completion_kwargs_uses_provider_default_sampling_only():
    assert _completion_kwargs("some-model") == {"model": "some-model"}


def test_run_pipeline_uses_a_different_model_for_maker_and_checker_calls(project_root):
    """End-to-end proof, not just the config-parsing function in isolation:
    with checker_model configured differently, the actual client.messages
    .create() calls for the draft/revision (Maker) vs audit (Checker) steps
    receive different `model` kwargs."""
    (project_root / "config" / "settings.json").write_text(json.dumps({
        "maker_model": "claude-maker-model", "checker_model": "claude-checker-model",
    }), encoding="utf-8")

    client = MockClient([_compliant_draft(), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit", client=client)

    assert client.calls[0]["model"] == "claude-maker-model"   # [1/3] draft
    assert client.calls[1]["model"] == "claude-checker-model"  # [2/3] audit



def test_run_pipeline_extracts_visible_text_after_a_thinking_block(project_root):
    response = SimpleNamespace(content=[
        SimpleNamespace(type="thinking", thinking="hidden"),
        SimpleNamespace(type="text", text=_compliant_draft()),
    ])
    client = MockClient([response, _approved_json()])

    _run_once(client)

    # Resolve the actual generated dated folder rather than assuming today's date.
    draft_files = list((project_root / "deals" / "Acme Corp").glob("Fleet Loan_*/draft_v1.md"))
    assert len(draft_files) == 1
    assert "# Draft CAM" in draft_files[0].read_text(encoding="utf-8")


@pytest.mark.parametrize("empty_response", [
    SimpleNamespace(content=[SimpleNamespace(type="thinking", thinking="hidden only")]),
    SimpleNamespace(content=[]),
])
def test_run_pipeline_rejects_no_text_maker_response_without_recording_draft_or_verdict(
    project_root, empty_response,
):
    client = MockClient([empty_response])

    with pytest.raises(EmptyModelResponseError, match="Maker draft response contained no text block"):
        _run_once(client)

    deal_dir = project_root / "deals" / "Acme Corp"
    assert not list(deal_dir.glob("Fleet Loan_*/draft_v*.md"))
    state = read_state("Acme Corp", "Fleet Loan")
    assert "review_verdict" not in state
    assert "draft" not in state.get("steps_completed", [])
    assert client.call_count == 1


# ---------------------------------------------------------------------------
# _content_hash()/model_provenance: which model and which exact version of
# each prompt file produced a deal's draft/audit must be recoverable later,
# even if the model or the prompt changes afterward.
# ---------------------------------------------------------------------------

def test_content_hash_is_stable_and_distinguishes_different_content():
    assert _content_hash("MAKER PROMPT") == _content_hash("MAKER PROMPT")
    assert _content_hash("MAKER PROMPT") != _content_hash("MAKER PROMPT v2")


def test_run_pipeline_records_model_provenance_on_state(project_root):
    client = MockClient([_compliant_draft(), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit", client=client)

    state = read_state("Acme Corp", "Fleet Loan")
    provenance = state["model_provenance"]
    assert provenance["maker_model"] == DEFAULT_TEST_MAKER_MODEL
    assert provenance["checker_model"] == DEFAULT_TEST_MAKER_MODEL  # no checker_model configured -- falls back to maker
    assert provenance["underwriter_prompt_hash"] == _content_hash("MAKER PROMPT")
    assert provenance["risk_reviewer_prompt_hash"] == _content_hash("CHECKER PROMPT")


def test_run_pipeline_exports_into_the_deals_existing_dated_folder(project_root):
    """Issue #97: a deal started on an earlier day must export its .docx/.xlsx
    next to its own state.json, not into a fresh folder dated today."""
    from datetime import datetime
    write_state("Acme Corp", "Fleet Loan", date_str="2026-01-10", deal_type="corporate_credit")

    client = MockClient([_compliant_draft(), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit", client=client)

    original = project_root / "deals" / "Acme Corp" / "Fleet Loan_2026-01-10"
    assert (original / "Acme Corp_Fleet Loan_CAM.docx").exists()
    assert (original / "Acme Corp_Fleet Loan_Spreading.xlsx").exists()
    assert (original / "state.json").exists()
    today = datetime.now().strftime("%Y-%m-%d")
    assert not (project_root / "deals" / "Acme Corp" / f"Fleet Loan_{today}").exists()


def test_run_pipeline_new_review_exports_into_todays_folder_alongside_its_state(project_root):
    from datetime import datetime
    write_state("Acme Corp", "Fleet Loan", date_str="2026-01-10", deal_type="corporate_credit")

    client = MockClient([_compliant_draft(), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=client, new_review=True)

    today = datetime.now().strftime("%Y-%m-%d")
    fresh = project_root / "deals" / "Acme Corp" / f"Fleet Loan_{today}"
    assert (fresh / "Acme Corp_Fleet Loan_CAM.docx").exists()
    assert (fresh / "state.json").exists()
    # Last year's folder is left exactly as it was -- no export leaked into it.
    assert not (project_root / "deals" / "Acme Corp" / "Fleet Loan_2026-01-10" / "Acme Corp_Fleet Loan_CAM.docx").exists()


# ---------------------------------------------------------------------------
# Text encoding (issue #137): the files orchestrator.py loads into a prompt
# are read under one explicit policy, so a cp1252-default machine (Windows)
# behaves the same as a UTF-8 one. `cp1252_default_open` (conftest.py) makes
# any open() that forgets `encoding=` behave like Windows on every platform.
# ---------------------------------------------------------------------------

def _run_once(client=None):
    client = client or MockClient([_compliant_draft(), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit", client=client)
    return client


def test_maker_prompt_keeps_the_shipped_agent_files_non_ascii_characters(project_root, cp1252_default_open):
    # The real agents/underwriter_agent.md has an em dash and a box-drawing
    # ownership-tree example (Guideline 12); read under cp1252 they reached
    # the model as mojibake ("â”œâ”€...").
    tree = "├── [Parent] 60% — └── [Sibling] 40%"
    (project_root / "agents" / "underwriter_agent.md").write_text("MAKER PROMPT\n" + tree, encoding="utf-8")

    client = _run_once()

    assert tree in client.calls[0]["messages"][0]["content"]


def test_a_shipped_agent_file_that_is_not_utf8_fails_loudly_naming_it(project_root):
    from textio import TextEncodingError
    (project_root / "agents" / "underwriter_agent.md").write_bytes("Price £1".encode("cp1252"))
    with pytest.raises(TextEncodingError, match="underwriter_agent.md"):
        _run_once(MockClient([]))


def test_legacy_cp1252_style_guide_is_still_read_but_with_a_warning(project_root, capsys):
    (project_root / "config" / "style_guide.md").write_bytes("Quote £ and – dashes".encode("cp1252"))

    client = _run_once()

    assert "Quote £ and – dashes" in client.calls[0]["messages"][0]["content"]
    err = capsys.readouterr().err
    assert "style_guide.md" in err and "cp1252" in err


@pytest.mark.parametrize("relpath", [
    "config/credit_policy_notes.md",
    "config/deal_learnings.md",
    "deals/Acme Corp/_learnings.md",
])
def test_every_other_legacy_capable_user_file_also_falls_back_with_a_warning(project_root, capsys, relpath):
    legacy_text = "Note £ and – dashes"
    needs_policy = relpath.endswith("credit_policy_notes.md")  # notes only reach the prompt with a policy
    if needs_policy:
        (project_root / "config" / "credit_policy.md").write_text("POLICY", encoding="utf-8")
    path = project_root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(legacy_text.encode("cp1252"))

    draft = _compliant_draft(credit_policy_considered=True) if needs_policy else _compliant_draft()
    client = _run_once(MockClient([draft, _approved_json()]))

    assert legacy_text in client.calls[0]["messages"][0]["content"]
    err = capsys.readouterr().err
    assert path.name in err and "cp1252" in err


def test_a_user_owned_file_that_decodes_under_neither_encoding_fails_naming_it(project_root):
    from textio import TextEncodingError
    (project_root / "config" / "credit_policy.md").write_bytes(b"limit \x81\x8d")
    with pytest.raises(TextEncodingError, match="credit_policy.md"):
        _run_once(MockClient([]))


def test_utf8_user_files_reach_the_prompt_intact_under_a_cp1252_default(project_root, cp1252_default_open):
    text = "Policy: exposure ≤ £5m — see Álvarez ├──"
    (project_root / "config" / "credit_policy.md").write_text(text, encoding="utf-8")
    (project_root / "config" / "style_guide.md").write_text(text, encoding="utf-8")

    # A calibrated credit policy makes the draft declare it considered it.
    client = _run_once(MockClient([_compliant_draft(credit_policy_considered=True), _approved_json()]))

    prompt = client.calls[0]["messages"][0]["content"]
    assert prompt.count(text) == 2  # once as the style guide, once inside the policy block


def test_a_rejection_with_non_cp1252_notes_still_revises_and_exports_on_a_cp1252_pipe(project_root, monkeypatch):
    """Issue #154: the Checker's notes are printed on a REJECTED verdict; on a
    Windows pipe (cp1252) a >= sign raised UnicodeEncodeError there, aborting
    the run before the revision call and the export."""
    import io
    import sys
    import textio

    stdout = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict", write_through=True)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", io.TextIOWrapper(io.BytesIO(), encoding="cp1252",
                                                        errors="backslashreplace", write_through=True))
    textio.configure_stdio()  # what every script's __main__ block now does first

    notes = "DSCR ≥ 1.25x → breach for Łukasz"
    client = MockClient([
        _compliant_draft(body="# FIRST DRAFT MARKER"), _rejected_json(notes),
        _compliant_draft(body="# REVISED DRAFT MARKER"), _approved_json(),
    ])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit", client=client)

    assert client.call_count == 4  # draft, rejected audit, REVISION, approved audit
    assert notes in stdout.buffer.getvalue().decode("utf-8")
    exported = list((project_root / "deals" / "Acme Corp").glob("*/*_CAM.docx"))
    assert len(exported) == 1, "the revised draft was never exported"
    exported_text = "\n".join(p.text for p in docx.Document(str(exported[0])).paragraphs)
    # The REVISED draft is what was exported, not the rejected first one.
    assert "REVISED DRAFT MARKER" in exported_text and "FIRST DRAFT MARKER" not in exported_text


def _approved_json(notes=None):
    return '```json\n' + json.dumps({"verdict": "APPROVED", "notes": notes}) + '\n```'


def _rejected_json(notes):
    return '```json\n' + json.dumps({"verdict": "REJECTED", "notes": notes}) + '\n```'


# A deal with no covenants/security_package/guarantees in state.json only
# ever requires the two standard CPs and the one standard CS, and the
# Underwriter is always free to self-report every canonical risk category
# as covered.
STANDARD_CP_IDS = ["KYC-AML", "FACILITY-EXECUTION"]
STANDARD_CS_IDS = ["MI-REPORTING"]
ALL_CATEGORIES_COVERED = {category: {"status": "covered"} for category in REQUIRED_RISK_TAXONOMY}


def _compliant_draft(body="# Draft CAM\n\n## Sources\n\n- **Test Source:** supplied by the analyst", cp_ids=STANDARD_CP_IDS, cs_ids=STANDARD_CS_IDS,
                      risk_categories=None, reported_figures=None, sources=None,
                      financials_source_disclosed=None, credit_policy_considered=None):
    """A draft whose trailing structured JSON block satisfies every
    deterministic policy check by default (see agents/underwriter_agent.md's
    Structured Output guideline) -- for tests where the draft is expected to
    actually be approved and exported.

    The default body ends with a populated Sources section because the shipped
    templates end with one and the exporter warns (advisory, issue #583) when a
    CAM draft has no populated section; several tests below count stderr warning
    lines exactly, so a sources-less default body would trip them.

    reported_figures defaults to empty: per the Structured Output guideline,
    omitting a metric entirely (rather than reporting an unverifiable guess)
    is always compliant, and most tests below have no financial data behind
    them for a reported figure to be checked against anyway.

    sources defaults to non-empty (unlike reported_figures) since the
    Missing Narrative Sources check requires at least one citation to be
    declared whenever a draft exists at all -- an empty list is never
    compliant, so a test exercising that specific check must override it
    explicitly rather than relying on this default.

    financials_source_disclosed defaults to omitted from the payload
    entirely (unlike the other fields), matching a real Maker draft for a
    framework-computed deal, where the key is simply irrelevant -- only a
    test exercising the analyst-supplied caveat check needs to pass it."""
    payload = {
        "cp_ids_included": list(cp_ids),
        "cs_ids_included": list(cs_ids),
        "risk_categories_covered": risk_categories if risk_categories is not None else ALL_CATEGORIES_COVERED,
        "reported_figures": reported_figures if reported_figures is not None else {},
        "sources": sources if sources is not None else ["Test Source"],
    }
    if financials_source_disclosed is not None:
        payload["financials_source_disclosed"] = financials_source_disclosed
    if credit_policy_considered is not None:
        payload["credit_policy_considered"] = credit_policy_considered
    return body + "\n\n```json\n" + json.dumps(payload) + "\n```"


# ---------------------------------------------------------------------------
# A state.json the pipeline cannot use is refused up front (issue #171)
# ---------------------------------------------------------------------------

def _bad_value_for(key):
    from state_manager import STATE_SHAPES
    return "made-up" if STATE_SHAPES[key] == "source" else "x"      # a string is wrong for every other kind


# What run_pipeline reads from an existing state, pinned as a LITERAL (parametrizing over the module's own constant
# would let a dropped key take its test with it).
ORCHESTRATOR_STATE_KEYS = ("steps_completed", "financials", "ratios", "financials_source", "collateral", "collateral_analysis",
                           "multi_period_financials", "stress_assumptions", "downside_case", "covenants",
                           "security_package", "guarantees", "review_trail", "credit_aggregation",
                           "analyst_supplied_financials", "inputs")


def _orchestrator_state_keys():
    return list(ORCHESTRATOR_STATE_KEYS)


def test_the_orchestrators_declared_keys_are_exactly_the_pinned_ones():
    import orchestrator
    assert tuple(orchestrator.STATE_KEYS_READ) == ORCHESTRATOR_STATE_KEYS


@pytest.mark.parametrize("key", _orchestrator_state_keys())
def test_a_malformed_state_is_refused_before_any_model_call_or_write(project_root, key):
    """For every key the orchestrator reads (the pinned literal above)."""
    from state_manager import StateShapeError
    bad_state = {key: _bad_value_for(key)}
    write_state("Acme Corp", "Fleet Loan", **bad_state)
    path = Path(state_path("Acme Corp", "Fleet Loan"))
    before = path.read_bytes()
    client = MockClient([])                               # any model call would raise
    with pytest.raises(StateShapeError, match=key):
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit", client=client)
    assert client.call_count == 0 and path.read_bytes() == before


@pytest.mark.parametrize("key", _orchestrator_state_keys())
def test_a_null_value_is_not_recorded_for_every_key_the_orchestrator_reads(project_root, key):
    """`.get(key, default)` returns None for a present-but-null key; the pipeline must treat it as absent. Reaching the
    first model call (here: the mock refusing one) proves the saved state was read without a crash."""
    write_state("Acme Corp", "Fleet Loan", **{key: None})
    with pytest.raises(AssertionError, match="more calls than responses"):
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit", client=MockClient([]))


# ---------------------------------------------------------------------------
# Non-positive denominators (issue #169): the headless pipeline hands the Maker the covenant's explanation
# ---------------------------------------------------------------------------

def test_a_loss_making_borrower_reaches_the_maker_as_unresolvable_with_the_reason(project_root):
    """The orchestrator must pass its freshly computed `financials` to the policy engine, or the reason for an N/A
    ratio degrades to 'no financials are recorded'. The unresolvable covenant also forces a code-enforced REJECTED.
    Rule: R-POL-014"""
    write_state("Acme Corp", "Fleet Loan",
                covenants=[{"metric": "gross_leverage", "type": "maximum", "threshold": 3.5}])
    loss_making = {"revenue": 500, "cost_of_sales": 400, "admin_expenses": 200, "long_term_debt": 500,
                   "share_capital": 100, "retained_profit": -300}
    client = MockClient([_compliant_draft(), _approved_json()])
    with pytest.raises(SystemExit):                      # the Reviewer approves, the code check overrides it
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                     multi_period_financials={"FY-Current": loss_making}, client=client, max_iterations=1)

    maker_message = client.calls[0]["messages"][0]["content"]
    assert '"status": "UNRESOLVABLE"' in maker_message
    assert "gross leverage not meaningful: EBITDA is negative" in maker_message
    assert '"status": "PASS"' not in maker_message
    trail = read_state("Acme Corp", "Fleet Loan")["review_trail"]
    assert trail[-1]["verdict"] == "REJECTED"
    assert "gross leverage not meaningful: EBITDA is negative" in trail[-1]["notes"]


# ---------------------------------------------------------------------------
# parse_verdict()
# ---------------------------------------------------------------------------

def test_parse_verdict_extracts_approved():
    text = "Looks solid overall.\n" + _approved_json()
    verdict, notes = parse_verdict(text)
    assert verdict == "APPROVED"
    assert notes is None


def test_parse_verdict_extracts_rejected_with_notes():
    text = _rejected_json("DSCR in section 11 doesn't match the spreading workbook.")
    verdict, notes = parse_verdict(text)
    assert verdict == "REJECTED"
    assert notes == "DSCR in section 11 doesn't match the spreading workbook."


def test_parse_verdict_is_case_insensitive_on_verdict_value():
    text = '```json\n{"verdict": "approved", "notes": null}\n```'
    verdict, _ = parse_verdict(text)
    assert verdict == "APPROVED"


def test_parse_verdict_falls_back_to_rejected_when_json_block_missing():
    text = "The draft looks fine overall but I have some concerns."
    verdict, notes = parse_verdict(text)
    assert verdict == "REJECTED"
    assert notes == text


def test_parse_verdict_falls_back_to_rejected_on_malformed_json():
    text = '```json\n{"verdict": "APPROVED", "notes": \n```'  # truncated/invalid JSON
    verdict, notes = parse_verdict(text)
    assert verdict == "REJECTED"
    assert notes == text


def test_parse_verdict_falls_back_to_rejected_on_unrecognized_verdict_value():
    text = '```json\n{"verdict": "MAYBE", "notes": "unsure"}\n```'
    verdict, notes = parse_verdict(text)
    assert verdict == "REJECTED"
    assert notes == text


def test_parse_verdict_falls_back_to_rejected_on_empty_response():
    verdict, notes = parse_verdict("")
    assert verdict == "REJECTED"
    assert notes == ""


def test_parse_verdict_ignores_an_earlier_echoed_json_block_and_finds_the_trailing_verdict():
    """The grounding context hands the reviewer its own ```json blocks
    (financials/ratios/collateral) to check the draft against -- if it
    quotes one back while explaining its reasoning, that earlier block must
    not be mistaken for the real, trailing verdict block."""
    text = (
        "Here are the ratios I'm checking the draft against:\n"
        '```json\n{"dscr": 5.1, "gross_leverage": 0.68}\n```\n'
        "Everything in the draft reconciles with the above.\n"
        + _approved_json()
    )
    verdict, notes = parse_verdict(text)
    assert verdict == "APPROVED"
    assert notes is None


def test_parse_verdict_skips_multiple_non_verdict_blocks_to_find_the_real_one():
    text = (
        '```json\n{"financials": {"FY-Current": {"revenue": 1000}}}\n```\n'
        '```json\n{"ratios": {"FY-Current": {"dscr": 5.1}}}\n```\n'
        + _rejected_json("Collateral value doesn't match the supplied data.")
    )
    verdict, notes = parse_verdict(text)
    assert verdict == "REJECTED"
    assert notes == "Collateral value doesn't match the supplied data."


# ---------------------------------------------------------------------------
# parse_underwriter_output()
# ---------------------------------------------------------------------------

def test_parse_underwriter_output_extracts_cp_ids_and_categories():
    draft = _compliant_draft(cp_ids=["KYC-AML", "FACILITY-EXECUTION", "SEC-PERFECT-AST-001"])
    result = parse_underwriter_output(draft)
    assert result["cp_ids_included"] == ["KYC-AML", "FACILITY-EXECUTION", "SEC-PERFECT-AST-001"]
    assert result["risk_categories_covered"] == ALL_CATEGORIES_COVERED


def test_parse_underwriter_output_defaults_to_empty_when_block_missing():
    result = parse_underwriter_output("# Draft CAM with no trailing JSON block")
    assert result == {
        "cp_ids_included": [], "cs_ids_included": [], "risk_categories_covered": {},
        "reported_figures": {}, "downside_breaches_acknowledged": [], "sources": [],
        "financials_source_disclosed": False, "credit_policy_considered": False,
    }


def test_parse_underwriter_output_defaults_to_empty_on_malformed_json():
    result = parse_underwriter_output('# Draft\n```json\n{"cp_ids_included": [\n```')
    assert result == {
        "cp_ids_included": [], "cs_ids_included": [], "risk_categories_covered": {},
        "reported_figures": {}, "downside_breaches_acknowledged": [], "sources": [],
        "financials_source_disclosed": False, "credit_policy_considered": False,
    }


def test_parse_underwriter_output_extracts_reported_figures():
    draft = _compliant_draft(cp_ids=["KYC-AML"], reported_figures={"dscr": 1.45, "ebitda": 950000})
    result = parse_underwriter_output(draft)
    assert result["reported_figures"] == {"dscr": 1.45, "ebitda": 950000}


def test_parse_underwriter_output_degrades_safely_when_fields_have_the_wrong_type():
    """A field present but the wrong JSON type (e.g. a list instead of an
    object) must degrade to the safe empty default, not propagate a
    malformed value that later crashes _apply_deterministic_policy_checks()."""
    draft = (
        "# Draft\n\n```json\n"
        + json.dumps({
            "cp_ids_included": "KYC-AML",  # should be a list, not a bare string
            "risk_categories_covered": ["Market"],  # should be a dict, not a list
            "reported_figures": ["dscr", 1.5],  # should be a dict, not a list
        })
        + "\n```"
    )
    result = parse_underwriter_output(draft)
    assert result == {
        "cp_ids_included": [], "cs_ids_included": [], "risk_categories_covered": {},
        "reported_figures": {}, "downside_breaches_acknowledged": [], "sources": [],
        "financials_source_disclosed": False, "credit_policy_considered": False,
    }


def test_apply_deterministic_policy_checks_does_not_crash_on_malformed_risk_categories_type():
    draft = (
        "# Draft\n\n```json\n"
        + json.dumps({"cp_ids_included": [], "risk_categories_covered": ["Market"], "reported_figures": {}})
        + "\n```"
    )
    verdict, notes = _apply_deterministic_policy_checks(
        "APPROVED", None, draft, _policy_state(required_cps=[]), {},
    )
    assert verdict == "REJECTED"
    assert "Missing or malformed Risk Category" in notes


def test_apply_deterministic_policy_checks_rejects_a_draft_lint_cannot_read_instead_of_crashing():
    verdict, notes = _apply_deterministic_policy_checks(
        "APPROVED", None, "# Draft\n\n<!-- never closed\n", _policy_state(required_cps=[]), {},
    )
    assert verdict == "REJECTED"
    assert "Draft lint could not run: Unterminated HTML comment in draft." in notes


def test_parse_underwriter_output_ignores_unrelated_earlier_json_blocks():
    draft = (
        "# Draft CAM\n"
        '```json\n{"some_other_data": 123}\n```\n'
        + _compliant_draft(body="", cp_ids=["KYC-AML"]).strip()
    )
    result = parse_underwriter_output(draft)
    assert result["cp_ids_included"] == ["KYC-AML"]


# ---------------------------------------------------------------------------
# _normalize_category(): fixed string transform, not semantic judgment.
# ---------------------------------------------------------------------------

def test_normalize_category_strips_trailing_risk_suffix():
    assert _normalize_category("Market Risk") == _normalize_category("Market") == "market"


def test_normalize_category_is_case_and_whitespace_insensitive():
    assert _normalize_category("  KEY MAN  ") == _normalize_category("Key Man Risk") == "key man"


# ---------------------------------------------------------------------------
# _apply_deterministic_policy_checks(): the code-enforced overlay that can
# only ever move a verdict from APPROVED to REJECTED, never the reverse.
# ---------------------------------------------------------------------------

def _policy_state(required_cps=None, required_css=None, covenant_results=None, security_gaps=None):
    return {
        "required_conditions_precedent": required_cps or [{"cp_id": "KYC-AML", "text": "KYC/AML clearance."}],
        "required_conditions_subsequent": (
            required_css if required_css is not None
            else [{"cs_id": "MI-REPORTING", "text": "Periodic MI submission."}]
        ),
        "covenant_results": covenant_results or [],
        "security_gaps": security_gaps or [],
    }


def test_apply_deterministic_policy_checks_passes_through_a_fully_compliant_approval():
    draft = _compliant_draft(cp_ids=["KYC-AML"])
    verdict, notes = _apply_deterministic_policy_checks("APPROVED", None, draft, _policy_state(), {})
    assert verdict == "APPROVED"
    assert notes is None


def test_apply_deterministic_policy_checks_overrides_approval_on_missing_cp():
    """A missing required cp_id must force REJECTED even when the LLM itself said APPROVED."""
    draft = _compliant_draft(cp_ids=[])  # KYC-AML required but not reported as included
    verdict, notes = _apply_deterministic_policy_checks("APPROVED", None, draft, _policy_state(), {})
    assert verdict == "REJECTED"
    assert "Missing Required CP KYC-AML" in notes


def test_apply_deterministic_policy_checks_overrides_on_malformed_not_applicable_category():
    """not_applicable with an empty justification is malformed and must trip the override."""
    categories = dict(ALL_CATEGORIES_COVERED)
    categories["Operational"] = {"status": "not_applicable", "justification": "   "}
    draft = _compliant_draft(cp_ids=["KYC-AML"], risk_categories=categories)
    verdict, notes = _apply_deterministic_policy_checks("APPROVED", None, draft, _policy_state(), {})
    assert verdict == "REJECTED"
    assert "Missing or malformed Risk Category: Operational" in notes


def test_apply_deterministic_policy_checks_accepts_normalized_category_key():
    """"Market Risk" as a key must satisfy the canonical "Market" requirement."""
    categories = dict(ALL_CATEGORIES_COVERED)
    del categories["Market"]
    categories["Market Risk"] = {"status": "covered"}
    draft = _compliant_draft(cp_ids=["KYC-AML"], risk_categories=categories)
    verdict, notes = _apply_deterministic_policy_checks("APPROVED", None, draft, _policy_state(), {})
    assert verdict == "APPROVED"
    assert notes is None


def test_apply_deterministic_policy_checks_accepts_case_insensitive_status_value():
    """A status of "Covered" (capitalized, plausible LLM drift) must be
    recognized the same as "covered" -- only the category *key* was
    normalized before, not the *status value* itself."""
    categories = dict(ALL_CATEGORIES_COVERED)
    categories["Market"] = {"status": "Covered"}
    draft = _compliant_draft(cp_ids=["KYC-AML"], risk_categories=categories)
    verdict, notes = _apply_deterministic_policy_checks("APPROVED", None, draft, _policy_state(), {})
    assert verdict == "APPROVED"
    assert notes is None


def test_apply_deterministic_policy_checks_overrides_on_covenant_failure():
    draft = _compliant_draft(cp_ids=["KYC-AML"])
    policy_state = _policy_state(covenant_results=[
        {"metric": "dscr", "type": "minimum", "threshold": 1.25, "actual": 1.0, "status": "FAIL", "headroom_pct": -0.2},
    ])
    verdict, notes = _apply_deterministic_policy_checks("APPROVED", None, draft, policy_state, {})
    assert verdict == "REJECTED"
    assert "Covenant FAIL: dscr" in notes


def test_apply_deterministic_policy_checks_overrides_on_unresolvable_covenant():
    """Rule: R-POL-014"""
    draft = _compliant_draft(cp_ids=["KYC-AML"])
    policy_state = _policy_state(covenant_results=[
        {"metric": "made_up_metric", "type": "minimum", "threshold": 1.0, "actual": None,
         "status": "UNRESOLVABLE", "headroom_pct": None},
    ])
    verdict, notes = _apply_deterministic_policy_checks("APPROVED", None, draft, policy_state, {})
    assert verdict == "REJECTED"
    assert "Covenant UNRESOLVABLE: made_up_metric" in notes


def test_apply_deterministic_policy_checks_overrides_on_security_gap():
    draft = _compliant_draft(cp_ids=["KYC-AML"])
    policy_state = _policy_state(security_gaps=[
        "Uncharged Asset: AST-002 has no corresponding security charge registered.",
    ])
    verdict, notes = _apply_deterministic_policy_checks("APPROVED", None, draft, policy_state, {})
    assert verdict == "REJECTED"
    assert "Uncharged Asset: AST-002" in notes


def test_apply_deterministic_policy_checks_overrides_on_undisclosed_analyst_supplied_financials():
    """An analyst-supplied deal whose draft never set financials_source_disclosed
    must be force-rejected -- see agents/underwriter_agent.md's Guideline 9."""
    draft = _compliant_draft(cp_ids=["KYC-AML"])  # financials_source_disclosed omitted
    verdict, notes = _apply_deterministic_policy_checks(
        "APPROVED", None, draft, _policy_state(), {}, financials_source="analyst-supplied",
    )
    assert verdict == "REJECTED"
    assert "Missing Analyst-Supplied Spreading Disclosure" in notes


def test_apply_deterministic_policy_checks_accepts_disclosed_analyst_supplied_financials():
    draft = _compliant_draft(cp_ids=["KYC-AML"], financials_source_disclosed=True)
    verdict, notes = _apply_deterministic_policy_checks(
        "APPROVED", None, draft, _policy_state(), {}, financials_source="analyst-supplied",
    )
    assert verdict == "APPROVED"
    assert notes is None


def test_apply_deterministic_policy_checks_ignores_disclosure_flag_when_framework_computed():
    """The caveat check only applies to analyst-supplied deals -- an omitted
    financials_source_disclosed must never trip it for the framework-computed
    (or unspecified) default."""
    draft = _compliant_draft(cp_ids=["KYC-AML"])  # financials_source_disclosed omitted
    verdict, notes = _apply_deterministic_policy_checks(
        "APPROVED", None, draft, _policy_state(), {}, financials_source="framework-computed",
    )
    assert verdict == "APPROVED"
    assert notes is None


def test_apply_deterministic_policy_checks_combines_llm_notes_with_code_enforced_reasons():
    draft = _compliant_draft(cp_ids=[])  # missing KYC-AML
    verdict, notes = _apply_deterministic_policy_checks(
        "REJECTED", "The narrative is too generic.", draft, _policy_state(), {},
    )
    assert verdict == "REJECTED"
    assert "The narrative is too generic." in notes
    assert "Missing Required CP KYC-AML" in notes


def test_apply_deterministic_policy_checks_never_overrides_rejected_to_approved():
    """Rule: R-POL-012"""
    draft = _compliant_draft(cp_ids=["KYC-AML"])  # fully compliant
    verdict, notes = _apply_deterministic_policy_checks("REJECTED", "Weak mitigants.", draft, _policy_state(), {})
    assert verdict == "REJECTED"
    assert notes == "Weak mitigants."


# ---------------------------------------------------------------------------
# Narrative-accuracy check: reported_figures vs. ground_truth_figures. This
# closes the gap the CP/taxonomy/covenant checks don't -- those validate the
# deal's actual computed figures and structure, never what the drafted
# prose *states* those figures to be.
# ---------------------------------------------------------------------------

GROUND_TRUTH = {"dscr": 1.05, "gross_leverage": 3.4, "ebitda": 950000}


def test_apply_deterministic_policy_checks_passes_a_matching_reported_figure():
    draft = _compliant_draft(cp_ids=["KYC-AML"], reported_figures={"dscr": 1.0501})  # within 0.5% tolerance
    verdict, notes = _apply_deterministic_policy_checks(
        "APPROVED", None, draft, _policy_state(), GROUND_TRUTH,
    )
    assert verdict == "APPROVED"
    assert notes is None


def test_apply_deterministic_policy_checks_rejects_a_mismatched_reported_figure():
    """A stated DSCR of 1.45 against a computed 1.05 is well outside tolerance."""
    draft = _compliant_draft(cp_ids=["KYC-AML"], reported_figures={"dscr": 1.45})
    verdict, notes = _apply_deterministic_policy_checks(
        "APPROVED", None, draft, _policy_state(), GROUND_TRUTH,
    )
    assert verdict == "REJECTED"
    assert "Narrative/Ground-Truth Mismatch: reported dscr 1.45 vs computed 1.05" in notes


def test_apply_deterministic_policy_checks_flags_unresolvable_reported_figure():
    """A reported metric with no corresponding computed value must be
    flagged, not silently ignored -- same fallback discipline as the
    covenant-metric check in policy_engine.py."""
    draft = _compliant_draft(cp_ids=["KYC-AML"], reported_figures={"made_up_metric": 42})
    verdict, notes = _apply_deterministic_policy_checks(
        "APPROVED", None, draft, _policy_state(), GROUND_TRUTH,
    )
    assert verdict == "REJECTED"
    assert "UNRESOLVABLE_REPORTED_FIGURE" in notes
    assert "made_up_metric" in notes


def test_apply_deterministic_policy_checks_reported_figures_uses_same_unified_rejection_path():
    """A narrative mismatch must combine with LLM notes exactly like every
    other code-enforced reason -- not a separate/parallel field."""
    draft = _compliant_draft(cp_ids=["KYC-AML"], reported_figures={"dscr": 1.45})
    verdict, notes = _apply_deterministic_policy_checks(
        "REJECTED", "The tone is too informal.", draft, _policy_state(), GROUND_TRUTH,
    )
    assert verdict == "REJECTED"
    assert "The tone is too informal." in notes
    assert "Narrative/Ground-Truth Mismatch: reported dscr 1.45 vs computed 1.05" in notes


def test_apply_deterministic_policy_checks_ignores_omitted_figures():
    """Omitting a metric entirely (rather than guessing) must never itself be a violation."""
    draft = _compliant_draft(cp_ids=["KYC-AML"], reported_figures={})
    verdict, notes = _apply_deterministic_policy_checks(
        "APPROVED", None, draft, _policy_state(), GROUND_TRUTH,
    )
    assert verdict == "APPROVED"
    assert notes is None


# ---------------------------------------------------------------------------
# _values_match(): a fixed 0.5% relative tolerance, applied consistently.
# ---------------------------------------------------------------------------

def test_values_match_within_tolerance():
    assert _values_match(1.0501, 1.05) is True  # ~0.01% off


def test_values_match_rejects_beyond_tolerance():
    assert _values_match(1.45, 1.05) is False


def test_values_match_boundary_exactly_at_tolerance():
    actual = 100.0
    reported = actual * 1.005  # exactly 0.5%
    assert _values_match(reported, actual) is True


def test_values_match_handles_zero_actual_without_dividing_by_zero():
    assert _values_match(0, 0) is True
    assert _values_match(0.001, 0) is False


def test_values_match_returns_false_for_non_numeric_input():
    assert _values_match("not a number", 1.05) is False


# ---------------------------------------------------------------------------
# _compute_collateral_cover_pct() / _ground_truth_figures()
# ---------------------------------------------------------------------------

def test_compute_collateral_cover_pct_aggregates_across_assets():
    collateral = [
        {"exposure": 100, "collateral_value": 80},
        {"exposure": 50, "collateral_value": 40},
    ]
    assert _compute_collateral_cover_pct(collateral) == pytest.approx(120 / 150 * 100)


def test_compute_collateral_cover_pct_returns_none_when_no_exposure():
    assert _compute_collateral_cover_pct([]) is None
    assert _compute_collateral_cover_pct([{"exposure": 0, "collateral_value": 0}]) is None


def test_ground_truth_figures_combines_ratios_financials_and_collateral():
    financials = {"FY-Current": {"raw": {"revenue": 1000}, "ebitda": 510, "tangible_net_worth": 250}}
    ratios = {"FY-Current": {"dscr": 1.5, "gross_leverage": 0.68}}
    collateral = [{"exposure": 100, "collateral_value": 90}]

    truth = _ground_truth_figures(financials, ratios, collateral)

    assert truth["dscr"] == 1.5
    assert truth["gross_leverage"] == 0.68
    assert truth["ebitda"] == 510
    assert truth["tangible_net_worth"] == 250
    assert truth["collateral_cover_pct"] == pytest.approx(90.0)
    assert "raw" not in truth  # the nested raw-input dict is not itself a figure


def test_ground_truth_figures_handles_completely_empty_input():
    assert _ground_truth_figures({}, {}, []) == {}


# ---------------------------------------------------------------------------
# _check_reported_figures()
# ---------------------------------------------------------------------------

def test_check_reported_figures_returns_no_reasons_when_all_match():
    assert _check_reported_figures({"dscr": 1.05}, {"dscr": 1.05}) == []


def test_check_reported_figures_flags_unresolvable_and_mismatch_independently():
    reasons = _check_reported_figures(
        {"dscr": 1.45, "made_up_metric": 42}, {"dscr": 1.05},
    )
    assert len(reasons) == 2
    assert any("Narrative/Ground-Truth Mismatch" in r for r in reasons)
    assert any("UNRESOLVABLE_REPORTED_FIGURE" in r for r in reasons)


# ---------------------------------------------------------------------------
# _load_multi_period_financials(): --spread takes precedence over --financials
# ---------------------------------------------------------------------------

def test_load_multi_period_financials_prefers_spread_over_financials(tmp_path):
    financials_path = tmp_path / "financials.json"
    spread_path = tmp_path / "spread.json"
    financials_path.write_text(json.dumps({"FY-Current": {"revenue": 1}}))
    spread_path.write_text(json.dumps({"FY-Current": {"revenue": 2}}))

    result = _load_multi_period_financials(str(financials_path), str(spread_path))
    assert result == {"FY-Current": {"revenue": 2}}


def test_load_multi_period_financials_falls_back_to_financials_when_no_spread(tmp_path):
    financials_path = tmp_path / "financials.json"
    financials_path.write_text(json.dumps({"FY-Current": {"revenue": 1}}))

    result = _load_multi_period_financials(str(financials_path), None)
    assert result == {"FY-Current": {"revenue": 1}}


def test_load_multi_period_financials_returns_none_when_neither_given():
    assert _load_multi_period_financials(None, None) is None


# ---------------------------------------------------------------------------
# evaluate_financial_model() -- re-exported from spreading_builder and used
# directly by run_pipeline(); see test_spreading_builder.py for full coverage.
# ---------------------------------------------------------------------------

def test_evaluate_financial_model_usable_from_orchestrator():
    result = evaluate_financial_model({"FY-Current": {"revenue": 100, "cost_of_sales": 40}})
    assert result["financials"]["FY-Current"]["gross_profit"] == 60


# ---------------------------------------------------------------------------
# Governance loop: export gating, per-iteration checkpointing.
# ---------------------------------------------------------------------------

def test_run_pipeline_exports_when_approved_on_first_iteration(project_root, capsys):
    # Normal `end_turn` responses are complete and must not be mistaken for truncation.
    def complete_response(text):
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=text)],
            stop_reason="end_turn",
        )

    client = MockClient([
        complete_response(_compliant_draft()),  # [1/3] Underwriter draft
        complete_response(_approved_json()),    # [2/3] Risk Reviewer audit, iteration 1
    ])

    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=client)
    assert client.call_count == 2  # no revision call for a normal end_turn response
    assert "truncated" not in capsys.readouterr().err.lower()

    deal_dir = os.path.dirname(state_path("Acme Corp", "Fleet Loan"))
    assert os.path.isfile(os.path.join(deal_dir, "draft_v1.md"))
    assert not os.path.exists(os.path.join(deal_dir, "draft_v2.md"))

    state = read_state("Acme Corp", "Fleet Loan")
    assert [entry["verdict"] for entry in state["review_trail"]] == ["APPROVED"]
    assert state["review_verdict"] == "APPROVED"
    assert "export" in state["steps_completed"]
    assert "policy_state" in state

    docx_path = os.path.join(deal_dir, "Acme Corp_Fleet Loan_CAM.docx")
    xlsx_path = os.path.join(deal_dir, "Acme Corp_Fleet Loan_Spreading.xlsx")
    assert os.path.isfile(docx_path)
    assert os.path.isfile(xlsx_path)


def test_run_pipeline_revises_and_exports_after_one_rejection(project_root):
    client = MockClient([
        _compliant_draft("# Draft v1"),                # initial draft
        _rejected_json("Fix the EBITDA figure."),      # iteration 1 audit
        _compliant_draft("# Draft v2 (revised)"),      # Maker revision
        _approved_json(),                                # iteration 2 audit
    ])

    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=client)

    deal_dir = os.path.dirname(state_path("Acme Corp", "Fleet Loan"))
    with open(os.path.join(deal_dir, "draft_v1.md"), encoding="utf-8") as f:
        assert f.read() == _compliant_draft("# Draft v1")
    with open(os.path.join(deal_dir, "draft_v2.md"), encoding="utf-8") as f:
        assert f.read() == _compliant_draft("# Draft v2 (revised)")

    state = read_state("Acme Corp", "Fleet Loan")
    assert [entry["verdict"] for entry in state["review_trail"]] == ["REJECTED", "APPROVED"]
    assert state["review_trail"][0]["notes"] == "Fix the EBITDA figure."
    assert state["review_verdict"] == "APPROVED"

    # The exported draft must be the revised, approved one -- not the rejected first draft.
    docx_path = os.path.join(deal_dir, "Acme Corp_Fleet Loan_CAM.docx")
    doc = docx.Document(docx_path)
    assert doc.paragraphs[0].text == "Draft v2 (revised)"


def test_run_pipeline_exits_nonzero_and_skips_export_after_max_rejections(project_root):
    client = MockClient([
        "# Draft",
        _rejected_json("still wrong 1"),
        "# Draft",
        _rejected_json("still wrong 2"),
        "# Draft",
        _rejected_json("still wrong 3"),
    ])

    with pytest.raises(SystemExit) as exc_info:
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                     client=client)
    assert exc_info.value.code == 1

    deal_dir = os.path.dirname(state_path("Acme Corp", "Fleet Loan"))
    for i in range(1, MAX_REVIEW_ITERATIONS + 1):
        assert os.path.isfile(os.path.join(deal_dir, f"draft_v{i}.md"))

    state = read_state("Acme Corp", "Fleet Loan")
    assert state["review_verdict"] == "REJECTED"
    assert len(state["review_trail"]) == MAX_REVIEW_ITERATIONS
    assert not os.path.exists(os.path.join(deal_dir, "Acme Corp_Fleet Loan_CAM.docx"))
    assert client.call_count == 6  # 1 initial draft + 3 audits + 2 revisions, no 3rd revision


def _truncated(text="# Incomplete"):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason="max_tokens")


def _deal_state_and_dir():
    deal_dir = os.path.dirname(state_path("Acme Corp", "Fleet Loan"))
    return deal_dir, read_state("Acme Corp", "Fleet Loan") or {}


def test_a_truncated_maker_draft_stops_the_run_before_anything_is_checkpointed(project_root):
    client = MockClient([_truncated()])

    with pytest.raises(ModelResponseTruncatedError, match=r"Maker draft response was truncated.*max_tokens=4000"):
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit", client=client)

    deal_dir, state = _deal_state_and_dir()
    assert client.call_count == 1
    assert "draft" not in state.get("steps_completed", []) and "audit" not in state.get("steps_completed", [])
    assert "review_verdict" not in state and "review_trail" not in state
    assert not os.path.exists(os.path.join(deal_dir, "draft_v1.md"))
    assert not os.path.exists(os.path.join(deal_dir, "Acme Corp_Fleet Loan_CAM.docx"))


def test_a_truncated_checker_audit_stops_the_run_even_when_iterations_remain(project_root):
    """The audit never becomes a REJECTED verdict that triggers a paid revision: nothing is recorded, nothing exported."""
    client = MockClient([_compliant_draft(), _truncated(_approved_json()), _compliant_draft(), _approved_json()])

    with pytest.raises(ModelResponseTruncatedError, match=r"Checker audit response was truncated.*max_tokens=2000"):
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                     client=client, max_iterations=3)

    deal_dir, state = _deal_state_and_dir()
    assert client.call_count == 2, "no revision call and no second audit after the truncated audit"
    assert "audit" not in state.get("steps_completed", [])
    assert "review_verdict" not in state and "review_trail" not in state
    assert not os.path.exists(os.path.join(deal_dir, "Acme Corp_Fleet Loan_CAM.docx"))


def test_a_truncated_maker_revision_stops_the_run_without_another_audit(project_root):
    client = MockClient([_compliant_draft("# Draft v1"), _rejected_json("Fix the EBITDA figure."), _truncated()])

    with pytest.raises(ModelResponseTruncatedError, match=r"Maker revision response was truncated.*max_tokens=4000"):
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit", client=client)

    deal_dir, state = _deal_state_and_dir()
    assert client.call_count == 3
    assert [entry["verdict"] for entry in state["review_trail"]] == ["REJECTED"], "only the real Reviewer verdict"
    assert state["review_trail"][0]["notes"] == "Fix the EBITDA figure."
    assert not os.path.exists(os.path.join(deal_dir, "draft_v2.md"))
    assert not os.path.exists(os.path.join(deal_dir, "Acme Corp_Fleet Loan_CAM.docx"))


def test_a_rerun_after_a_truncated_draft_starts_clean(project_root):
    with pytest.raises(ModelResponseTruncatedError):
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                     client=MockClient([_truncated()]))
    client = MockClient([_compliant_draft(), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit", client=client)
    state = read_state("Acme Corp", "Fleet Loan")
    assert [entry["verdict"] for entry in state["review_trail"]] == ["APPROVED"]
    assert client.call_count == 2


@pytest.mark.parametrize("response", [
    SimpleNamespace(content=[SimpleNamespace(type="text", text="x")], stop_reason="end_turn"),
    SimpleNamespace(content=[SimpleNamespace(type="text", text="x")], stop_reason=None),
    SimpleNamespace(content=[SimpleNamespace(type="text", text="x")]),
    SimpleNamespace(content=[SimpleNamespace(type="thinking", thinking="..."), SimpleNamespace(type="text", text="x")],
                    stop_reason="end_turn"),
    SimpleNamespace(content=[SimpleNamespace(type="tool_use", id="t"), SimpleNamespace(type="text", text="x")],
                    stop_reason="tool_use"),
], ids=["end_turn", "stop_reason-none", "no-stop_reason", "thinking-block", "tool_use-stop"])
def test_responses_that_are_not_max_tokens_are_not_treated_as_truncated(response):
    from response_utils import require_complete_text
    assert require_complete_text(response, "Maker draft", 4000) == "x"


def test_a_truncated_response_with_no_visible_text_is_reported_as_truncated():
    from response_utils import require_complete_text
    response = SimpleNamespace(content=[SimpleNamespace(type="thinking", thinking="...")], stop_reason="max_tokens")
    with pytest.raises(ModelResponseTruncatedError, match="Checker audit response was truncated"):
        require_complete_text(response, "Checker audit", 2000)


def test_the_cli_reports_a_truncated_response_as_one_error_line_and_exit_1(project_root, monkeypatch, capsys):
    """The real __main__ path (run as a script) with a scripted client: one `error:` line, status 1, no traceback."""
    import runpy

    import anthropic

    write_state("Acme Corp", "Fleet Loan", inputs={"pd": "0.20%", "lgd": "LGD 3 (15%)"})
    client = MockClient([_truncated()])
    client.default_headers = {"x-api-key": "synthetic"}
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kwargs: client)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "--company", "Acme Corp", "--proposal", "Fleet Loan"])
    scripts_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "scripts")

    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(os.path.join(scripts_dir, "orchestrator.py"), run_name="__main__")

    message = str(exit_info.value.code)
    assert message.startswith("error: Maker draft response was truncated") and "\n" not in message
    assert client.call_count == 1


def test_run_pipeline_stores_financials_and_ratios_on_state(project_root):
    client = MockClient([_compliant_draft(), _approved_json()])
    multi_period_financials = {"FY-Current": {"revenue": 1000, "cost_of_sales": 400}}

    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 multi_period_financials=multi_period_financials, client=client)

    state = read_state("Acme Corp", "Fleet Loan")
    assert state["financials"]["FY-Current"]["gross_profit"] == 600
    assert "ratios" in state and "FY-Current" in state["ratios"]
    assert "spread" in state["steps_completed"]


def test_run_pipeline_stores_collateral_data_on_state(project_root):
    _seed_charge()
    client = MockClient([_charged_draft(), _approved_json()])
    collateral_data = [{"asset_id": "AST-001", "asset_class": "HGV", "exposure": 100, "collateral_value": 80,
                         "perfection_status": "Registered"}]

    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 collateral_data=collateral_data, client=client)

    state = read_state("Acme Corp", "Fleet Loan")
    assert state["collateral"] == collateral_data


# ---------------------------------------------------------------------------
# State preservation across re-runs: write_state()'s shallow merge means a
# fresh `financials={}` replaces the whole dict, so run_pipeline() must read
# existing state first and only replace financials/ratios/collateral when
# actually given new data for them, and only ever *add* to steps_completed.
# ---------------------------------------------------------------------------

def test_run_pipeline_preserves_existing_financials_when_rerun_without_new_data(project_root):
    multi_period_financials = {"FY-Current": {"revenue": 1000, "cost_of_sales": 400}}
    client1 = MockClient([_compliant_draft(), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 multi_period_financials=multi_period_financials, client=client1)

    state_after_first = read_state("Acme Corp", "Fleet Loan")
    assert state_after_first["financials"]["FY-Current"]["gross_profit"] == 600

    # Second run for the same deal, no --financials/--spread this time --
    # must not wipe what the first run already checkpointed.
    client2 = MockClient([_compliant_draft("# Draft CAM v2"), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=client2)

    state_after_second = read_state("Acme Corp", "Fleet Loan")
    assert state_after_second["financials"]["FY-Current"]["gross_profit"] == 600


def test_run_pipeline_merges_forward_only_input_with_recorded_history_and_resolves_covenant(project_root):
    from spreading_check import compute

    history = {
        "FY-1": {"revenue": 2000, "cost_of_sales": 1000, "admin_expenses": 200,
                 "interest_paid": 40, "scheduled_principal": 100, "long_term_debt": 500},
        "FY-Current": {"revenue": 2500, "cost_of_sales": 1200, "admin_expenses": 250,
                       "interest_paid": 60, "scheduled_principal": 100, "long_term_debt": 600},
    }
    compute("Acme Corp", "Fleet Loan", multi_period_financials=history)
    write_state("Acme Corp", "Fleet Loan", covenants=[
        {"metric": "dscr", "type": "minimum", "threshold": 1.2},
    ])
    forward = {
        "FY+1": {"revenue": 2600, "cost_of_sales": 1300, "admin_expenses": 270,
                 "interest_paid": 60, "scheduled_principal": 100, "long_term_debt": 620},
        "FY+2": {"revenue": 2750, "cost_of_sales": 1350, "admin_expenses": 280,
                 "interest_paid": 60, "scheduled_principal": 100, "long_term_debt": 610},
    }

    run_pipeline(
        "Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
        multi_period_financials=forward, client=MockClient([_compliant_draft(cs_ids=[*STANDARD_CS_IDS, "CS-COVENANT-COMPLIANCE"]), _approved_json()]),
    )

    state = read_state("Acme Corp", "Fleet Loan")
    expected_periods = {"FY-1", "FY-Current", "FY+1", "FY+2"}
    assert set(state["multi_period_financials"]) == expected_periods
    assert set(state["financials"]) == expected_periods
    assert set(state["ratios"]) == expected_periods
    assert state["multi_period_financials"]["FY-Current"] == history["FY-Current"]
    result = next(item for item in state["policy_state"]["covenant_results"] if item["metric"] == "dscr")
    assert result["status"] == "PASS"
    assert result["actual"] is not None and result["actual"] >= 1.2


def test_run_pipeline_merges_partial_historical_correction_field_by_field(project_root):
    from spreading_check import compute

    recorded = {
        "revenue": 2500, "cost_of_sales": 1200, "admin_expenses": 250,
        "interest_paid": 60, "scheduled_principal": 100, "long_term_debt": 600,
    }
    compute("Acme Corp", "Fleet Loan", multi_period_financials={"FY-Current": recorded})

    run_pipeline(
        "Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
        multi_period_financials={"FY-Current": {"revenue": 2600}},
        client=MockClient([_compliant_draft(), _approved_json()]),
    )

    state = read_state("Acme Corp", "Fleet Loan")
    assert state["multi_period_financials"]["FY-Current"] == {**recorded, "revenue": 2600}
    assert state["financials"]["FY-Current"]["gross_profit"] == 1400


def test_run_pipeline_preserves_existing_collateral_when_rerun_without_new_data(project_root):
    _seed_charge()
    collateral_data = [{"asset_id": "AST-001", "asset_class": "HGV", "exposure": 100, "collateral_value": 80,
                         "perfection_status": "Registered"}]
    client1 = MockClient([_charged_draft(), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 collateral_data=collateral_data, client=client1)

    client2 = MockClient([_charged_draft("# Draft CAM v2"), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=client2)

    state = read_state("Acme Corp", "Fleet Loan")
    assert state["collateral"] == collateral_data


def test_run_pipeline_accumulates_steps_completed_without_duplicating_across_reruns(project_root):
    client1 = MockClient([_compliant_draft(), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=client1)
    state1 = read_state("Acme Corp", "Fleet Loan")
    assert state1["steps_completed"].count("draft") == 1
    assert state1["steps_completed"].count("audit") == 1
    assert state1["steps_completed"].count("export") == 1

    client2 = MockClient([_compliant_draft("# Draft CAM v2"), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=client2)
    state2 = read_state("Acme Corp", "Fleet Loan")
    assert state2["steps_completed"].count("draft") == 1
    assert state2["steps_completed"].count("audit") == 1
    assert state2["steps_completed"].count("export") == 1


# ---------------------------------------------------------------------------
# new_review: a genuinely new annual review under the same company/proposal
# must get its own fresh dated folder, never silently merge into a prior
# year's stale financials/collateral/policy_state.
# ---------------------------------------------------------------------------

def test_run_pipeline_with_new_review_does_not_inherit_a_prior_dated_folders_data(project_root):
    old_financials = {"FY-Current": {"revenue": 1000, "cost_of_sales": 400}}
    write_state("Acme Corp", "Fleet Loan", date_str="2025-01-10",
                financials={"FY-Current": {"gross_profit": 600}}, ratios={},
                collateral=[{"asset_class": "HGV", "exposure": 100}],
                inputs={"pd": "0.10%", "lgd": "LGD 1 (5%)"})

    client = MockClient([_compliant_draft(), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=client, new_review=True)

    new_state = read_state("Acme Corp", "Fleet Loan", new_review=True)
    assert new_state["date"] != "2025-01-10"
    assert new_state["financials"] == {}  # not last year's {"FY-Current": {"gross_profit": 600}}
    assert new_state["collateral"] == []  # not last year's HGV entry
    assert new_state["inputs"] == {"pd": "0.20%", "lgd": "LGD 3 (15%)"}

    # The old folder is untouched.
    old_state = read_state("Acme Corp", "Fleet Loan", date_str="2025-01-10")
    assert old_state["inputs"] == {"pd": "0.10%", "lgd": "LGD 1 (5%)"}
    assert old_state["collateral"] == [{"asset_class": "HGV", "exposure": 100}]



# ---------------------------------------------------------------------------
# #203: --new-review uses the fresh-state primitive to record a date-only link,
# while never inheriting any prior review payload.
# ---------------------------------------------------------------------------

def test_new_review_without_earlier_review_starts_minimal_unlinked_then_continues(
        project_root, monkeypatch, capsys):
    import orchestrator
    from datetime import datetime

    # The company already has a deal folder (another proposal's review); this proposal has no earlier review.
    write_state("Acme Corp", "Other Loan", date_str="2025-01-10", inputs={"pd": "0.20%"})
    observed = {}
    original_start_review = orchestrator.start_review

    def capture_start_review(*args, **kwargs):
        result = original_start_review(*args, **kwargs)
        observed["initial_state"] = read_state(
            "Acme Corp", "Fleet Loan", date_str=result["date"],
        )
        observed["result"] = result
        return result

    monkeypatch.setattr(orchestrator, "start_review", capture_start_review)
    client = MockClient([_compliant_draft(), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=client, new_review=True)

    today = datetime.now().strftime("%Y-%m-%d")
    assert observed["result"]["date"] == today
    assert observed["initial_state"] == {
        "company": "Acme Corp",
        "proposal": "Fleet Loan",
        "date": today,
        "schema_version": "1.3.0",
    }
    final_state = read_state("Acme Corp", "Fleet Loan", date_str=today)
    assert "prior_review_date" not in final_state
    assert "export" in final_state["steps_completed"]
    assert client.call_count == 2
    stderr = capsys.readouterr().err
    assert "[INFO]" in stderr and "unlinked" in stderr and today in stderr


def test_new_review_links_nearest_earlier_review_and_preserves_link_without_inheriting_data(
        project_root, monkeypatch, capsys):
    import orchestrator
    from datetime import datetime

    sentinel = "PRIOR_REVIEW_MUST_NOT_REACH_NEW_STATE_OR_PROMPT"
    for date_str, revenue in (
        ("2024-01-10", 111.0),
        ("2025-01-10", 222.0),
        ("2026-01-10", 987654321.0),
    ):
        write_state(
            "Acme Corp", "Fleet Loan", date_str=date_str,
            financials={"FY-Current": {"revenue": revenue, "gross_profit": revenue - 10}},
            ratios={"FY-Current": {"gross_leverage": 99.0}},
            collateral=[{"asset_id": sentinel, "collateral_value": 123456.0}],
            inputs={"pd": sentinel, "lgd": "OLD_LGD"},
            policy_state={"prior_review_sentinel": sentinel},
            review_trail=[{"verdict": "REJECTED", "notes": sentinel}],
        )

    observed = {}
    original_start_review = orchestrator.start_review

    def capture_start_review(*args, **kwargs):
        result = original_start_review(*args, **kwargs)
        observed["initial_state"] = read_state(
            "Acme Corp", "Fleet Loan", date_str=result["date"],
        )
        observed["result"] = result
        return result

    monkeypatch.setattr(orchestrator, "start_review", capture_start_review)
    client = MockClient([_compliant_draft(), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=client, new_review=True)

    today = datetime.now().strftime("%Y-%m-%d")
    assert observed["result"]["prior_review_date"] == "2026-01-10"
    assert observed["initial_state"]["prior_review_date"] == "2026-01-10"
    assert set(observed["initial_state"]) == {
        "company", "proposal", "date", "schema_version", "prior_review_date",
    }
    final_state = read_state("Acme Corp", "Fleet Loan", date_str=today)
    assert final_state["prior_review_date"] == "2026-01-10"
    assert final_state["financials"] == {}
    assert final_state["ratios"] == {}
    assert final_state["collateral"] == []
    final_state_text = json.dumps(final_state)
    assert sentinel not in final_state_text
    assert "987654321" not in final_state_text
    assert "123456.0" not in final_state_text
    assert "OLD_LGD" not in final_state_text
    prompt_text = "\n".join(
        str(message.get("content", ""))
        for call in client.calls
        for message in call["messages"]
    )
    for prior_value in (sentinel, "987654321", "123456.0", "OLD_LGD"):
        assert prior_value not in prompt_text
    stderr = capsys.readouterr().err
    assert "[INFO]" in stderr and "2026-01-10" in stderr and today in stderr


def test_new_review_same_day_rerun_resumes_existing_state_without_relinking(
        project_root, monkeypatch):
    import orchestrator
    from datetime import datetime

    today = datetime.now().strftime("%Y-%m-%d")
    write_state(
        "Acme Corp", "Fleet Loan", date_str=today,
        prior_review_date="2025-01-10",
        inputs={"pd": "0.20%", "lgd": "LGD 3 (15%)"},
    )

    def unexpected_start(*args, **kwargs):
        pytest.fail("same-day --new-review rerun must not call start_review")

    monkeypatch.setattr(orchestrator, "start_review", unexpected_start)
    client = MockClient([_compliant_draft(), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=client, new_review=True)

    state = read_state("Acme Corp", "Fleet Loan", date_str=today)
    assert state["prior_review_date"] == "2025-01-10"
    assert state["inputs"] == {"pd": "0.20%", "lgd": "LGD 3 (15%)"}
    assert client.call_count == 2


def test_new_review_for_a_company_with_no_folder_keeps_todays_behaviour(project_root, monkeypatch, capsys):
    import orchestrator
    from datetime import datetime

    # Maintainer decision on #203 (2026-10-21): the headless path never refuses an unknown company and never
    # links: a company typed on a command line is deliberate, so --new-review behaves as it did before linking.
    def unexpected_start(*args, **kwargs):
        pytest.fail("--new-review for a company with no folder must not call start_review")

    monkeypatch.setattr(orchestrator, "start_review", unexpected_start)
    client = MockClient([_compliant_draft(), _approved_json()])
    run_pipeline("Brand New Co", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=client, new_review=True)

    today = datetime.now().strftime("%Y-%m-%d")
    state = read_state("Brand New Co", "Fleet Loan", date_str=today)
    assert "prior_review_date" not in state
    assert "export" in state["steps_completed"]
    assert client.call_count == 2
    assert "[INFO]" not in capsys.readouterr().err


def test_new_review_with_an_export_only_todays_folder_is_refused_before_any_model_call(project_root):
    from datetime import datetime

    today = datetime.now().strftime("%Y-%m-%d")
    write_state("Acme Corp", "Other Loan", date_str="2025-01-10", inputs={"pd": "0.20%"})
    export_only = Path(state_path("Acme Corp", "Fleet Loan", date_str=today)).parent
    export_only.mkdir(parents=True)
    (export_only / "Acme Corp_Fleet Loan_CAM.docx").write_bytes(b"synthetic export")
    before = sorted(str(p.relative_to(export_only)) for p in export_only.rglob("*"))
    client = MockClient([])

    with pytest.raises(StateError, match="the dated folder already exists"):
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                     client=client, new_review=True)

    assert client.call_count == 0
    assert sorted(str(p.relative_to(export_only)) for p in export_only.rglob("*")) == before
    assert not (export_only / "state.json").exists()


def test_new_review_refusal_happens_before_model_calls_or_any_write(project_root):
    from datetime import datetime

    today = datetime.now().strftime("%Y-%m-%d")
    write_state(
        "Acme Corp", "Fleet Loan", date_str="2099-01-10",
        inputs={"pd": "FUTURE_REVIEW_SENTINEL", "lgd": "LGD 1 (5%)"},
    )
    future_path = Path(state_path("Acme Corp", "Fleet Loan", date_str="2099-01-10"))
    before = future_path.read_bytes()
    client = MockClient([])

    with pytest.raises(StateError, match="strictly later than the newest existing"):
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                     client=client, new_review=True)

    assert client.call_count == 0
    assert future_path.read_bytes() == before
    assert not Path(state_path("Acme Corp", "Fleet Loan", date_str=today)).exists()


# ---------------------------------------------------------------------------
# downside_case recomputation: financials and stress_assumptions don't have
# to be re-supplied together on every run -- each independently falls back
# to whatever this deal already had checkpointed, and downside_case is
# recomputed whenever either one changes so it never silently drifts out of
# sync with the base-case financials/ratios actually in effect.
# ---------------------------------------------------------------------------

FORWARD_PERIOD_BASE = {
    "revenue": 1000, "cost_of_sales": 400, "admin_expenses": 100,
    "depreciation": 50, "amortisation": 20, "other_income": 10,
    "interest_paid": 30, "interest_received": 5, "scheduled_principal": 70,
    "exceptional_costs": 0, "tax_paid": 40,
    "cash": 60, "trade_debtors": 80, "stock": 90, "other_current_assets": 10,
    "tangible_assets": 500, "intangible_assets": 50, "other_fixed_assets": 20,
    "trade_creditors": 70, "other_current_liabilities": 10,
    "overdraft": 5, "current_debt": 15, "long_term_debt": 300, "loan_notes": 25,
    "share_capital": 100, "retained_profit": 200,
}
STRESS_ASSUMPTIONS = {
    "revenue_haircut_pct": 10, "interest_rate_bump_bps": 200, "opex_increase_pct": 5,
}


def test_run_pipeline_recomputes_downside_case_against_revised_financials_without_restating_stress_assumptions(project_root):
    """A revised --financials file recomputes downside_case against the
    *new* base data even when --stress-assumptions isn't repeated -- it must
    never keep comparing fresh base ratios against a stale, previous-run
    downside case (see orchestrator.py's run_pipeline() downside_case
    recomputation comment)."""
    client1 = MockClient([_compliant_draft(), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 multi_period_financials={"FY+1": dict(FORWARD_PERIOD_BASE)},
                 stress_assumptions=STRESS_ASSUMPTIONS, client=client1)

    state_after_first = read_state("Acme Corp", "Fleet Loan")
    # shocked_revenue=900, gross_profit=500, operating_profit=335, ebitda=405
    # shocked_interest=30+(345*200/10000)=36.9, dscr=405/(36.9+70)
    assert state_after_first["downside_case"]["ratios"]["FY+1"]["dscr"] == pytest.approx(405 / 106.9)

    revised_financials = dict(FORWARD_PERIOD_BASE, revenue=2000)
    client2 = MockClient([_compliant_draft("# Draft v2"), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 multi_period_financials={"FY+1": revised_financials}, client=client2)

    state_after_second = read_state("Acme Corp", "Fleet Loan")
    # shocked_revenue=1800, gross_profit=1400, operating_profit=1235, ebitda=1305
    assert state_after_second["downside_case"]["ratios"]["FY+1"]["dscr"] == pytest.approx(1305 / 106.9)
    # stress_assumptions themselves are preserved, not wiped, across the rerun
    assert state_after_second["stress_assumptions"] == STRESS_ASSUMPTIONS


def test_run_pipeline_recomputes_downside_case_from_cached_financials_when_only_stress_assumptions_given(project_root):
    """New --stress-assumptions alone (financials omitted, assumed already
    checkpointed) must actually take effect against the cached base-case
    financials -- not be silently discarded as a no-op."""
    client1 = MockClient([_compliant_draft(), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 multi_period_financials={"FY+1": dict(FORWARD_PERIOD_BASE)},
                 stress_assumptions=STRESS_ASSUMPTIONS, client=client1)

    harsher_assumptions = dict(STRESS_ASSUMPTIONS, revenue_haircut_pct=20)
    client2 = MockClient([_compliant_draft("# Draft v2"), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 stress_assumptions=harsher_assumptions, client=client2)

    state = read_state("Acme Corp", "Fleet Loan")
    assert state["stress_assumptions"] == harsher_assumptions
    # shocked_revenue=800 (20% haircut), gross_profit=400, operating_profit=235, ebitda=305
    assert state["downside_case"]["ratios"]["FY+1"]["dscr"] == pytest.approx(305 / 106.9)


# ---------------------------------------------------------------------------
# End-to-end: a deterministic policy failure (not an LLM-originated one)
# must still drive the governance loop through the exact same revision path,
# and produce a review_trail entry structurally identical to an
# LLM-originated one.
# ---------------------------------------------------------------------------

def test_run_pipeline_code_enforced_rejection_triggers_revision_and_matches_review_trail_shape(project_root):
    # The Reviewer says APPROVED both times; the *first* draft omits a
    # required CP, so the code-enforced layer must override it to REJECTED
    # and drive a revision cycle identical to an LLM-originated rejection.
    client = MockClient([
        _compliant_draft("# Draft v1", cp_ids=[]),   # missing KYC-AML/FACILITY-EXECUTION
        _approved_json(),                              # Reviewer wrongly says APPROVED
        _compliant_draft("# Draft v2 (fixed)"),        # Maker revision, now compliant
        _approved_json(),
    ])

    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=client)

    state = read_state("Acme Corp", "Fleet Loan")
    trail = state["review_trail"]
    assert [entry["verdict"] for entry in trail] == ["REJECTED", "APPROVED"]
    assert "Missing Required CP KYC-AML" in trail[0]["notes"]

    # Structurally identical to an LLM-originated entry: same keys, same types.
    llm_style_entry_keys = {"iteration", "verdict", "notes", "timestamp"}
    assert set(trail[0].keys()) == llm_style_entry_keys
    assert set(trail[1].keys()) == llm_style_entry_keys

    # The revision path actually ran: a second draft + audit call were made.
    assert client.call_count == 4

    docx_path = os.path.join(os.path.dirname(state_path("Acme Corp", "Fleet Loan")),
                              "Acme Corp_Fleet Loan_CAM.docx")
    doc = docx.Document(docx_path)
    assert doc.paragraphs[0].text == "Draft v2 (fixed)"


def test_run_pipeline_narrative_mismatch_triggers_revision_and_matches_review_trail_shape(project_root):
    """A drafted CAM can state figures that don't match what state.json
    actually computed even while every CP/taxonomy box is ticked -- the
    narrative-accuracy check must catch that independently, drive the same
    revision cycle, and produce a review_trail entry with the same shape as
    every other rejection reason."""
    client = MockClient([
        _compliant_draft("# Draft v1", reported_figures={"dscr": 5.0}),  # wildly wrong DSCR
        _approved_json(),                                                 # Reviewer wrongly says APPROVED
        _compliant_draft("# Draft v2 (fixed)", reported_figures={"dscr": 5.1}),  # now matches
        _approved_json(),
    ])
    multi_period_financials = {
        "FY-Current": {
            "revenue": 1000, "cost_of_sales": 400, "admin_expenses": 100,
            "depreciation": 50, "amortisation": 20, "other_income": 10,
            "interest_paid": 30, "scheduled_principal": 70,
        }
    }  # EBITDA=510, DSCR=510/(30+70)=5.1

    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 multi_period_financials=multi_period_financials, client=client)

    state = read_state("Acme Corp", "Fleet Loan")
    trail = state["review_trail"]
    assert [entry["verdict"] for entry in trail] == ["REJECTED", "APPROVED"]
    assert "Narrative/Ground-Truth Mismatch: reported dscr 5.0 vs computed 5.1" in trail[0]["notes"]

    llm_style_entry_keys = {"iteration", "verdict", "notes", "timestamp"}
    assert set(trail[0].keys()) == llm_style_entry_keys
    assert set(trail[1].keys()) == llm_style_entry_keys

    assert client.call_count == 4  # revision path actually ran

    docx_path = os.path.join(os.path.dirname(state_path("Acme Corp", "Fleet Loan")),
                              "Acme Corp_Fleet Loan_CAM.docx")
    doc = docx.Document(docx_path)
    assert doc.paragraphs[0].text == "Draft v2 (fixed)"


# ---------------------------------------------------------------------------
# Issue #57: institutional credit policy document -- see /calibrate-policy,
# config/credit_policy.md, agents/underwriter_agent.md's Guideline 10, and
# agents/risk_reviewer_agent.md's Audit Checklist item 4. _build_grounding_context()
# appends the policy text into the SHARED grounding_context object both the
# Maker and Checker calls reuse, so "both agents read it" requires no
# separate Checker-specific injection point -- the end-to-end test below is
# what actually proves that design decision was implemented correctly.
# ---------------------------------------------------------------------------

def test_build_grounding_context_includes_credit_policy_section_when_given():
    context = _build_grounding_context(
        "Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)",
        {"financials": {}, "ratios": {}}, [],
        credit_policy="No facility above 2.5x Gross Leverage without additional security.",
    )
    assert "Institutional Credit Policy" in context
    assert "No facility above 2.5x Gross Leverage without additional security." in context


def test_build_grounding_context_omits_credit_policy_section_when_not_given():
    context = _build_grounding_context(
        "Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)",
        {"financials": {}, "ratios": {}}, [],
    )
    assert "Institutional Credit Policy" not in context


def test_run_pipeline_threads_credit_policy_into_both_maker_and_checker_prompts(project_root):
    """The whole point of putting credit_policy into the shared
    grounding_context (rather than a Maker-only interpolation like
    style_guide) is that both the draft call and the audit call receive it
    automatically -- verify both actually do, not just that the text exists
    somewhere in orchestrator.py."""
    (project_root / "config" / "credit_policy.md").write_text(
        "# Institutional Credit Policy (Calibrated)\n\n"
        "No facility above 2.5x Gross Leverage without additional security.",
        encoding="utf-8",
    )
    client = MockClient([
        _compliant_draft(credit_policy_considered=True),  # [1/3] Underwriter draft
        _approved_json(),                                   # [2/3] Risk Reviewer audit, iteration 1
    ])

    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=client)

    maker_call, checker_call = client.calls[0], client.calls[1]
    maker_prompt = maker_call["messages"][0]["content"]
    checker_prompt = checker_call["messages"][0]["content"]
    assert "No facility above 2.5x Gross Leverage without additional security." in maker_prompt
    assert "No facility above 2.5x Gross Leverage without additional security." in checker_prompt


def test_run_pipeline_omits_credit_policy_section_when_none_calibrated(project_root):
    """project_root's fixture never creates config/credit_policy.md by
    default -- a fork with no calibrated policy must not have the section
    injected into either prompt at all."""
    client = MockClient([
        _compliant_draft(),
        _approved_json(),
    ])

    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=client)

    maker_prompt = client.calls[0]["messages"][0]["content"]
    checker_prompt = client.calls[1]["messages"][0]["content"]
    assert "Institutional Credit Policy" not in maker_prompt
    assert "Institutional Credit Policy" not in checker_prompt


# ---------------------------------------------------------------------------
# Issue #58: persisted analyst-confirmed conventions -- see scripts/
# conventions.py, .claude/commands/spread.md's "Check for a persisted
# convention" step, and .claude/commands/review.md's "Persisting a
# policy-interpretation correction" step. Two new grounding-context pieces:
# financials_source_note (deal-scoped, inherited from state.json -- see
# run_pipeline()'s own financials_source resolution) and credit_policy_notes
# (fork-wide, same dual-path pattern as credit_policy itself).
# ---------------------------------------------------------------------------

def test_build_grounding_context_cites_financials_source_note_in_the_caveat_when_given():
    context = _build_grounding_context(
        "Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)",
        {"financials": {}, "ratios": {}}, [],
        financials_source="analyst-supplied",
        financials_source_note="Depreciation embedded in Cost of Goods Sold, per prior confirmation on 2026-01-15.",
    )
    assert "analyst-supplied" in context
    assert "Depreciation embedded in Cost of Goods Sold, per prior confirmation on 2026-01-15." in context


def test_build_grounding_context_omits_financials_source_note_text_when_not_given():
    context = _build_grounding_context(
        "Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)",
        {"financials": {}, "ratios": {}}, [],
        financials_source="analyst-supplied",
    )
    assert "The confirmed convention" not in context


def test_run_pipeline_resets_financials_source_note_when_fresh_financials_given(project_root):
    """A fresh --financials/--spread run on a deal that is not analyst-supplied resets financials_source to
    framework-computed (see run_pipeline()'s own comment) and clears any stale note. (An analyst-supplied deal is
    refused instead: decision D2, see the tests below.)"""
    write_state("Acme Corp", "Fleet Loan", financials_source="framework-computed",
                financials_source_note="Stale note from a prior run.")
    client = MockClient([_compliant_draft(), _approved_json()])
    multi_period_financials = {
        "FY-Current": {
            "revenue": 1000, "cost_of_sales": 400, "admin_expenses": 100,
            "depreciation": 50, "amortisation": 20, "other_income": 10,
            "interest_paid": 30, "scheduled_principal": 70,
        }
    }

    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 multi_period_financials=multi_period_financials, client=client)

    state = read_state("Acme Corp", "Fleet Loan")
    assert state["financials_source"] == "framework-computed"
    assert state.get("financials_source_note", "") == ""


def test_run_pipeline_inherits_financials_source_note_from_existing_state_when_no_fresh_financials_given(project_root):
    """The headless pipeline can never originate an analyst-supplied
    convention note (no analyst present to confirm one -- see
    scripts/conventions.py's own docstring), but it must inherit one an
    earlier interactive /spread step already confirmed and checkpointed --
    this is the whole reason financials_source_note needs the same
    threading financials_source itself already has."""
    write_state("Acme Corp", "Fleet Loan", financials_source="analyst-supplied",
                financials_source_note="Depreciation embedded in Cost of Goods Sold, "
                                        "per prior confirmation for this borrower on 2026-01-15.")
    client = MockClient([
        _compliant_draft(financials_source_disclosed=True),
        _approved_json(),
    ])

    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=client)

    maker_prompt = client.calls[0]["messages"][0]["content"]
    assert "Depreciation embedded in Cost of Goods Sold, per prior confirmation for this " \
           "borrower on 2026-01-15." in maker_prompt

    state = read_state("Acme Corp", "Fleet Loan")
    assert state["financials_source_note"] == (
        "Depreciation embedded in Cost of Goods Sold, per prior confirmation for this "
        "borrower on 2026-01-15."
    )


def test_build_grounding_context_includes_credit_policy_notes_section_when_given():
    context = _build_grounding_context(
        "Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)",
        {"financials": {}, "ratios": {}}, [],
        credit_policy_notes="2026-01-15 -- Acme Corp/Fleet Loan: 'Key Man' does not apply to "
                             "committee-managed borrowers per confirmed interpretation.",
    )
    assert "Credit Policy Interpretation Notes" in context
    assert "'Key Man' does not apply to committee-managed borrowers" in context


def test_build_grounding_context_omits_credit_policy_notes_section_when_not_given():
    context = _build_grounding_context(
        "Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)",
        {"financials": {}, "ratios": {}}, [],
    )
    assert "Credit Policy Interpretation Notes" not in context


def test_run_pipeline_threads_credit_policy_notes_into_both_maker_and_checker_prompts(project_root):
    """Same shared-grounding-context design as credit_policy itself (#57) --
    both the draft call and the audit call must receive the notes file."""
    (project_root / "config" / "credit_policy_notes.md").write_text(
        "# Credit Policy Interpretation Notes\n\n"
        "## 2026-01-15 -- Acme Corp/Fleet Loan\n"
        "**Policy point:** Key Man risk criterion\n"
        "**Correction:** Does not apply to committee-managed borrowers.",
        encoding="utf-8",
    )
    client = MockClient([
        _compliant_draft(credit_policy_considered=True),
        _approved_json(),
    ])

    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=client)

    maker_prompt = client.calls[0]["messages"][0]["content"]
    checker_prompt = client.calls[1]["messages"][0]["content"]
    assert "Does not apply to committee-managed borrowers." in maker_prompt
    assert "Does not apply to committee-managed borrowers." in checker_prompt


def test_run_pipeline_omits_credit_policy_notes_section_when_none_exist(project_root):
    client = MockClient([_compliant_draft(), _approved_json()])

    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=client)

    maker_prompt = client.calls[0]["messages"][0]["content"]
    checker_prompt = client.calls[1]["messages"][0]["content"]
    assert "Credit Policy Interpretation Notes" not in maker_prompt
    assert "Credit Policy Interpretation Notes" not in checker_prompt


# ---------------------------------------------------------------------------
# Issue #86: end-of-deal "learnings" -- see /assemble's "Surface end-of-deal
# learnings" step and agents/underwriter_agent.md's Guideline 11. Two scopes
# (deals/<Company>/_learnings.md, config/deal_learnings.md), same shared-
# grounding-context placement as credit_policy_notes -- purely advisory, no
# structured-output field, so no test here touches parse_underwriter_output()
# or check_draft_compliance().
# ---------------------------------------------------------------------------

def test_build_grounding_context_includes_deal_learnings_section_when_either_scope_given():
    context = _build_grounding_context(
        "Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)",
        {"financials": {}, "ratios": {}}, [],
        enterprise_learnings="Always benchmark against IBISWorld sector code 12345.",
    )
    assert "Deal Learnings" in context
    assert "Always benchmark against IBISWorld sector code 12345." in context

    context = _build_grounding_context(
        "Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)",
        {"financials": {}, "ratios": {}}, [],
        company_learnings="New CFO has a banking background.",
    )
    assert "Deal Learnings" in context
    assert "New CFO has a banking background." in context


def test_build_grounding_context_omits_deal_learnings_section_when_neither_given():
    context = _build_grounding_context(
        "Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)",
        {"financials": {}, "ratios": {}}, [],
    )
    assert "Deal Learnings" not in context


def test_run_pipeline_threads_deal_learnings_into_both_maker_and_checker_prompts(project_root):
    """Same shared-grounding-context design as credit_policy_notes (#58) --
    both the draft call and the audit call must receive both scopes, even
    though only the Underwriter's prompt (Guideline 11) references it."""
    (project_root / "config" / "deal_learnings.md").write_text(
        "# Deal Learnings\n\n"
        "## 2026-01-10 -- Other Corp/Other Deal\n"
        "**Learning:** Always benchmark against IBISWorld sector code 12345.",
        encoding="utf-8",
    )
    company_dir = project_root / "deals" / "Acme Corp"
    company_dir.mkdir(parents=True)
    (company_dir / "_learnings.md").write_text(
        "# Deal Learnings\n\n"
        "## 2026-01-15 -- Acme Corp/Fleet Loan\n"
        "**Learning:** New CFO has a banking background.",
        encoding="utf-8",
    )
    client = MockClient([_compliant_draft(), _approved_json()])

    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=client)

    maker_prompt = client.calls[0]["messages"][0]["content"]
    checker_prompt = client.calls[1]["messages"][0]["content"]
    assert "Always benchmark against IBISWorld sector code 12345." in maker_prompt
    assert "New CFO has a banking background." in maker_prompt
    assert "Always benchmark against IBISWorld sector code 12345." in checker_prompt
    assert "New CFO has a banking background." in checker_prompt


def test_run_pipeline_omits_deal_learnings_section_when_none_exist(project_root):
    client = MockClient([_compliant_draft(), _approved_json()])

    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=client)

    maker_prompt = client.calls[0]["messages"][0]["content"]
    checker_prompt = client.calls[1]["messages"][0]["content"]
    assert "Deal Learnings" not in maker_prompt
    assert "Deal Learnings" not in checker_prompt


# ---------------------------------------------------------------------------
# Issue #91: grounding-context content is embedded via XML-style tags, not
# fixed Markdown triple-backtick fences -- a fence breaks if the embedded
# content itself contains a ``` sequence, a real risk once analyst-writable
# free text (credit_policy_notes, deal learnings) started flowing through
# _build_grounding_context(), not just vetted calibrated documents.
# ---------------------------------------------------------------------------

def test_xml_block_wraps_content_containing_a_stray_fence_marker_without_corruption():
    content_with_fence = "Some analyst note.\n```\nSELECT * FROM accounts;\n```\nMore text."
    block = _xml_block("institutional_credit_policy", content_with_fence)

    assert block == f"<institutional_credit_policy>\n{content_with_fence}\n</institutional_credit_policy>"
    # The embedded ``` sequence does not prematurely close anything -- the
    # tag's own open/close delimiters are still present exactly once each,
    # unlike a triple-backtick fence which the same content would corrupt.
    assert block.count("<institutional_credit_policy>") == 1
    assert block.count("</institutional_credit_policy>") == 1


def test_build_grounding_context_keeps_fence_breaking_content_isolated_from_what_follows():
    """End-to-end: credit_policy content containing a stray ``` sequence
    must not corrupt or bleed into the financials/ratios blocks that follow
    it in the same grounding context string -- the exact failure mode a
    fixed triple-backtick fence was vulnerable to."""
    tricky_policy = "No facility above 2.5x leverage.\n```\nsome pasted code\n```\nAlso see appendix."
    context = _build_grounding_context(
        "Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)",
        {"financials": {"FY-Current": {"revenue": 1000}}, "ratios": {}}, [],
        credit_policy=tricky_policy,
    )

    assert "<institutional_credit_policy>" in context
    assert "</institutional_credit_policy>" in context
    assert tricky_policy in context
    # The financials block that follows is still intact and independently
    # tagged -- not swallowed or corrupted by the credit policy's own
    # embedded ``` sequence.
    assert "<financials>" in context
    assert '"revenue": 1000' in context


def test_build_grounding_context_no_longer_uses_markdown_fences_for_analyst_writable_content():
    """Regression guard: none of the analyst-writable sections (credit
    policy, credit policy notes, deal learnings) should ever regress back
    to a fixed ``` fence."""
    context = _build_grounding_context(
        "Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)",
        {"financials": {}, "ratios": {}}, [],
        credit_policy="A policy document.",
        credit_policy_notes="A confirmed interpretation note.",
        company_learnings="A borrower-specific learning.",
        enterprise_learnings="An enterprise-wide learning.",
    )
    assert "```" not in context


# ---------------------------------------------------------------------------
# An analyst-supplied forecast (issue #124) is not recomputed or erased by the headless run
# ---------------------------------------------------------------------------

ANALYST_DOWNSIDE = {"financials": {"FY+1": {"ebitda": 240}}, "ratios": {"FY+1": {"dscr": 1.1}},
                    "basis": {"FY+1": "analyst-supplied"}, "unavailable": {"FY+2": "no scenario supplied"},
                    "description": "Revenue down 10%"}


def _analyst_forecast_state(**extra):
    write_state("Acme Corp", "Fleet Loan", financials_source="analyst-supplied",
                financials={"FY-Current": {"ebitda": 250}, "FY+1": {"ebitda": 300}},
                ratios={"FY-Current": {"dscr": 1.5}, "FY+1": {"dscr": 1.4}},
                multi_period_financials={"FY-Current": {"revenue": 900}}, stress_assumptions={"revenue_haircut_pct": 10},
                downside_case=ANALYST_DOWNSIDE, steps_completed=["spread", "project"], **extra)


def test_run_pipeline_keeps_an_analyst_supplied_downside_instead_of_recomputing_it_from_history(project_root):
    _analyst_forecast_state(forecast_source="analyst-supplied")
    client = MockClient([_compliant_draft(financials_source_disclosed=True), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit", client=client)
    state = read_state("Acme Corp", "Fleet Loan")
    assert state["downside_case"] == ANALYST_DOWNSIDE
    assert state["forecast_source"] == "analyst-supplied" and state["financials_source"] == "analyst-supplied"
    assert state["financials"]["FY+1"] == {"ebitda": 300}, "the supplied forward year is not recomputed"


def test_without_the_analyst_flag_the_same_state_gets_the_ordinary_recomputation(project_root):
    """The guard is what protects it: the ordinary path (every existing deal) is unchanged."""
    _analyst_forecast_state()
    client = MockClient([_compliant_draft(financials_source_disclosed=True), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit", client=client)
    assert read_state("Acme Corp", "Fleet Loan")["downside_case"] == {"financials": {}, "ratios": {}}


def test_partial_recompute_refuses_to_relabel_preserved_analyst_history_without_raw_inputs(project_root):
    """A deal-level source flag cannot be cleared while an untouched historical period has no raw lines to recompute."""
    write_state(
        "Acme Corp", "Fleet Loan",
        financials_source="analyst-supplied",
        financials_source_note="FY-1 was supplied by the analyst",
        financials={"FY-1": {"ebitda": 777}},
        ratios={"FY-1": {"dscr": 9.99}},
        steps_completed=["spread"],
    )
    before = _deal_files()
    client = MockClient([])

    with pytest.raises(StateError) as refused:
        run_pipeline(
            "Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
            multi_period_financials={"FY+1": {"revenue": 2000, "cost_of_sales": 1000}},
            client=client,
        )

    message = str(refused.value)
    assert "analyst-supplied" in message and "nothing was written" in message
    assert client.call_count == 0, "the provenance check runs before any model call"
    assert _deal_files() == before, "state and every other file remain byte-identical"


def test_forward_only_refusal_without_raw_lines_gives_the_exact_plain_message(project_root):
    """A recorded period without raw lines no longer gets its own message: the refusal is the one
    plain forward-year-only message, nothing is written and no model is called (issue #364)."""
    write_state(
        "Acme Corp", "Fleet Loan",
        financials_source="analyst-supplied",
        financials={"FY-1": {"ebitda": 777}},
        ratios={"FY-1": {"dscr": 9.99}},
        steps_completed=["spread"],
    )
    before = _deal_files()
    client = MockClient([])

    with pytest.raises(StateError) as refused:
        run_pipeline(
            "Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
            multi_period_financials={"FY+1": {"revenue": 2000, "cost_of_sales": 1000}},
            client=client,
        )

    assert str(refused.value) == (
        "refused: a headless run cannot recompute or reset an analyst-supplied deal, even "
        "for forward-year-only input; use /spread's analyst-supplied mode to record financial "
        "figures; nothing was written."
    )
    assert client.call_count == 0
    assert _deal_files() == before


def test_partial_recompute_refuses_to_relabel_analyst_periods_when_raw_inputs_exist(project_root):
    """A forward-only headless run never changes an analyst-supplied deal's basis."""
    write_state(
        "Acme Corp", "Fleet Loan",
        financials_source="analyst-supplied",
        financials_source_note="FY-1 was supplied by the analyst",
        multi_period_financials={"FY-1": {"revenue": 1000, "cost_of_sales": 600}},
        financials={"FY-1": {"ebitda": 777}},
        ratios={"FY-1": {"dscr": 9.99}},
        steps_completed=["spread"],
    )
    before = _deal_files()
    client = MockClient([])

    with pytest.raises(StateError) as refused:
        run_pipeline(
            "Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
            multi_period_financials={"FY+1": {"revenue": 2000, "cost_of_sales": 1000}},
            client=client,
        )

    message = str(refused.value)
    assert "analyst-supplied" in message and "/spread's analyst-supplied mode" in message
    assert "nothing was written" in message and "\n" not in message
    assert client.call_count == 0
    assert _deal_files() == before
    state = read_state("Acme Corp", "Fleet Loan")
    assert state["financials_source"] == "analyst-supplied"
    assert state["financials"]["FY-1"]["ebitda"] == 777
    assert "FY+1" not in state["financials"]


@pytest.mark.parametrize("incoming", [
    {"FY-Current": {"revenue": 5000, "cost_of_sales": 3000}},
    {"FY-1": {"revenue": 4000}},
    {"FY-Current": {"revenue": 5000, "cost_of_sales": 3000}, "FY+1": {"revenue": 5200, "cost_of_sales": 3100}},
], ids=["current", "prior-year", "historical-and-forward"])
def test_a_headless_run_with_historical_figures_on_an_analyst_supplied_deal_is_refused_and_writes_nothing(
        project_root, incoming):
    """Decision D2 (#246): --financials with a historical period never recomputes or relabels an analyst-supplied deal,
    even when raw lines exist for every recorded period."""
    write_state(
        "Acme Corp", "Fleet Loan",
        financials_source="analyst-supplied",
        financials={"FY-Current": {"ebitda": 300, "gross_profit": 999}},
        ratios={"FY-Current": {"dscr": 1.3}},
        analyst_supplied_financials={"FY-Current": {"revenue": 5000}},
        multi_period_financials={"FY-Current": {"revenue": 5000, "cost_of_sales": 4001}},
        steps_completed=["spread"],
    )
    before = _deal_files()
    client = MockClient([])

    with pytest.raises(StateError) as refused:
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                     multi_period_financials=incoming, client=client)

    message = str(refused.value)
    assert "analyst-supplied" in message and "historical" in message and "nothing was written" in message
    assert "\n" not in message
    assert client.call_count == 0, "the refusal comes before any model call"
    assert _deal_files() == before, "state and every other file remain byte-identical"
    assert read_state("Acme Corp", "Fleet Loan")["financials_source"] == "analyst-supplied"


def test_headless_forward_only_run_does_not_clear_analyst_basis_or_forecast_flag(project_root):
    _analyst_forecast_state(forecast_source="analyst-supplied")
    before = _deal_files()
    client = MockClient([])

    with pytest.raises(StateError) as refused:
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                     multi_period_financials={"FY+1": {"revenue": 100, "cost_of_sales": 60}}, client=client)

    message = str(refused.value)
    assert "analyst-supplied" in message and "/spread's analyst-supplied mode" in message
    assert "nothing was written" in message and "\n" not in message
    assert client.call_count == 0
    assert _deal_files() == before
    state = read_state("Acme Corp", "Fleet Loan")
    assert state["financials_source"] == "analyst-supplied"
    assert state["forecast_source"] == "analyst-supplied"
    assert state["financials"]["FY+1"] == {"ebitda": 300}


def test_a_deal_that_never_had_the_flag_does_not_gain_one_from_a_run(project_root):
    client = MockClient([_compliant_draft(), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 multi_period_financials={"FY-Current": {"revenue": 100, "cost_of_sales": 60}}, client=client)
    assert "forecast_source" not in read_state("Acme Corp", "Fleet Loan")


# ---------------------------------------------------------------------------
# A changed stress assumption cannot be applied to an analyst-supplied forecast (issue #124)
# ---------------------------------------------------------------------------

def _deal_files():
    return {p.as_posix(): p.read_bytes() for p in Path("deals").rglob("*") if p.is_file()}


def test_a_changed_stress_assumption_for_an_analyst_supplied_forecast_is_refused_and_nothing_is_written(project_root):
    """The headless run cannot recompute that forecast's downside, so persisting a new assumption would leave state
    whose stress assumptions no longer describe its downside case. Refuse, before any write or model call."""
    _analyst_forecast_state(forecast_source="analyst-supplied")
    before = _deal_files()
    client = MockClient([])
    with pytest.raises(StateError) as refused:
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                     stress_assumptions={"revenue_haircut_pct": 25}, client=client)
    message = str(refused.value)
    assert len(message.splitlines()) == 1
    assert "analyst-supplied" in message and "/project" in message and "revenue_haircut_pct" in message
    assert client.call_count == 0, "no model call"
    assert _deal_files() == before, "state.json, and everything else under deals/, is byte-identical"


@pytest.mark.parametrize("changed", [{"opex_increase_pct": 5}, {"revenue_haircut_pct": 10, "opex_increase_pct": 5},
                                     {"revenue_haircut_pct": 0}, {"interest_rate_bump_bps": 100}])
def test_any_difference_from_the_recorded_stress_assumptions_is_refused(project_root, changed):
    _analyst_forecast_state(forecast_source="analyst-supplied")
    before = _deal_files()
    with pytest.raises(StateError, match="stress"):
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                     stress_assumptions=changed, client=MockClient([]))
    assert _deal_files() == before


def test_stress_assumptions_cannot_be_added_to_an_analyst_forecast_that_had_none(project_root):
    write_state("Acme Corp", "Fleet Loan", financials_source="analyst-supplied", forecast_source="analyst-supplied",
                financials={"FY+1": {"ebitda": 300}}, ratios={"FY+1": {"dscr": 1.4}}, steps_completed=["spread"])
    before = _deal_files()
    with pytest.raises(StateError, match="stress"):
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                     stress_assumptions={"revenue_haircut_pct": 10}, client=MockClient([]))
    assert _deal_files() == before


@pytest.mark.parametrize("repeat", [{"revenue_haircut_pct": 10}, {"revenue_haircut_pct": 10, "opex_increase_pct": 0},
                                    {"revenue_haircut_pct": 10.0}, None, {}])
def test_repeating_the_recorded_stress_assumptions_is_a_no_op(project_root, repeat):
    _analyst_forecast_state(forecast_source="analyst-supplied")
    client = MockClient([_compliant_draft(financials_source_disclosed=True), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 stress_assumptions=repeat, client=client)
    state = read_state("Acme Corp", "Fleet Loan")
    assert state["stress_assumptions"] == {"revenue_haircut_pct": 10}, "the recorded assumptions are not rewritten"
    assert state["downside_case"] == ANALYST_DOWNSIDE and state["forecast_source"] == "analyst-supplied"


def test_changed_assumption_is_allowed_without_analyst_basis_but_fresh_recompute_is_refused(
        project_root):
    """Ordinary deals may change stress assumptions; an analyst-supplied basis cannot be reset headlessly."""
    _analyst_forecast_state()          # no forecast_source flag: an ordinary deal
    client = MockClient([_compliant_draft(financials_source_disclosed=True), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 stress_assumptions={"revenue_haircut_pct": 25}, client=client)
    assert read_state("Acme Corp", "Fleet Loan")["stress_assumptions"] == {"revenue_haircut_pct": 25}

    _analyst_forecast_state(forecast_source="analyst-supplied")
    before = _deal_files()
    client = MockClient([])
    with pytest.raises(StateError) as refused:
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                     multi_period_financials={"FY+1": {"revenue": 100, "cost_of_sales": 60}},
                     stress_assumptions={"revenue_haircut_pct": 30}, client=client)
    message = str(refused.value)
    assert "analyst-supplied" in message and "/spread's analyst-supplied mode" in message
    assert "nothing was written" in message and "\n" not in message
    assert client.call_count == 0
    assert _deal_files() == before
    state = read_state("Acme Corp", "Fleet Loan")
    assert state["financials_source"] == "analyst-supplied"
    assert state["forecast_source"] == "analyst-supplied"
    assert state["financials"]["FY+1"] == {"ebitda": 300}


# ---------------------------------------------------------------------------
# The headless Checker's context (issue #204): this is the property the interactive Checker now matches
# ---------------------------------------------------------------------------

def test_the_headless_checker_call_is_a_fresh_single_message_with_no_maker_prompt_or_earlier_reply(project_root):
    """docs/ai-assurance.md and docs/mvp-v1-prd.md (R3) say the headless Checker audits on a separate model call that
    does not inherit the Maker's reasoning context. This is that claim in code: every Checker call is one new user
    message of the Checker prompt, the grounding context and the draft, across a revision loop, and the Maker's calls
    carry no Checker prompt. (The Checker does see the draft it audits; that is the point.)"""
    client = MockClient([_compliant_draft(), _rejected_json("FIRST AUDIT NOTES"),
                         _compliant_draft(body="# Revised draft"), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit", client=client)
    maker_first, checker_first, maker_revision, checker_second = client.calls
    for call in (checker_first, checker_second):
        (message,) = call["messages"]
        assert message["role"] == "user" and message["content"].startswith("CHECKER PROMPT")
        assert "MAKER PROMPT" not in message["content"] and "Draft to review:" in message["content"]
    assert "FIRST AUDIT NOTES" not in checker_second["messages"][0]["content"], "no earlier audit carries over"
    assert "# Revised draft" in checker_second["messages"][0]["content"]
    for call in (maker_first, maker_revision):
        assert len(call["messages"]) == 1 and "CHECKER PROMPT" not in call["messages"][0]["content"]


# ---------------------------------------------------------------------------
# Authentication is checked before anything else (issue #187); no request is ever made
# ---------------------------------------------------------------------------

HOME_VARIABLES = ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME")


@pytest.fixture
def no_credentials(tmp_path, monkeypatch):
    """No Anthropic variable and an empty home, so neither the environment nor an on-disk SDK credentials profile on
    the machine running the tests can authenticate the client."""
    for name in list(os.environ):
        if name.upper().startswith("ANTHROPIC"):
            monkeypatch.delenv(name)
    home = tmp_path / "empty-home"
    home.mkdir()
    for name in HOME_VARIABLES:
        monkeypatch.setenv(name, str(home))


def test_the_default_client_without_credentials_raises_the_one_clear_error(no_credentials):
    with pytest.raises(MissingCredentialsError) as caught:
        _default_client()
    message = str(caught.value)
    assert message == MISSING_CREDENTIALS_MESSAGE and message.count("\n") == 0
    assert "ANTHROPIC_API_KEY" in message and "slash commands" in message and "docs/configuration.md#credentials" in message


@pytest.mark.parametrize("variable, value", [
    ("ANTHROPIC_API_KEY", "synthetic-key"),
    ("ANTHROPIC_AUTH_TOKEN", "synthetic-token"),
    ("ANTHROPIC_CUSTOM_HEADERS", "X-Api-Key: synthetic-key"),
    ("ANTHROPIC_CUSTOM_HEADERS", "Authorization: Bearer synthetic-token"),
])
def test_every_supported_way_to_authenticate_is_accepted(no_credentials, monkeypatch, variable, value):
    monkeypatch.setenv(variable, value)
    assert _default_client() is not None


@pytest.mark.parametrize("variable, value", [
    ("ANTHROPIC_API_KEY", ""), ("ANTHROPIC_API_KEY", "   "), ("ANTHROPIC_AUTH_TOKEN", ""),
    ("ANTHROPIC_CUSTOM_HEADERS", "X-Other: value"), ("ANTHROPIC_CUSTOM_HEADERS", "X-Api-Key:"),
])
def test_a_blank_or_unrelated_setting_is_not_a_credential(no_credentials, monkeypatch, variable, value):
    monkeypatch.setenv(variable, value)
    with pytest.raises(MissingCredentialsError):
        _default_client()


def test_a_token_still_works_when_the_api_key_variable_is_present_but_empty(no_credentials, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "synthetic-token")
    assert _default_client() is not None


def test_a_credentials_provider_counts(no_credentials, monkeypatch):
    """A client whose authentication is supplied per request (a credentials profile) has no static header."""
    import anthropic

    class Provider:
        custom_auth = object()
        default_headers = {"Accept": "application/json"}

    monkeypatch.setattr(anthropic, "Anthropic", lambda **kwargs: Provider())
    assert isinstance(_default_client(), Provider)


def test_the_pipeline_checks_credentials_before_it_reads_or_writes_anything(no_credentials, project_root):
    with pytest.raises(MissingCredentialsError):
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit")
    assert not (project_root / "deals").exists(), "no deal folder or checkpoint was created"


def test_an_injected_client_is_used_without_the_credential_check(no_credentials, project_root):
    """Tests and any caller that supplies a client are not asked for credentials."""
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=MockClient([_compliant_draft(), _approved_json()]))


def test_other_failures_while_building_the_client_are_not_reported_as_missing_credentials(no_credentials, monkeypatch):
    import anthropic

    def broken(**kwargs):
        raise RuntimeError("synthetic SDK failure")

    monkeypatch.setattr(anthropic, "Anthropic", broken)
    with pytest.raises(RuntimeError, match="synthetic SDK failure"):
        _default_client()


# ---------------------------------------------------------------------------
# The headless entry point must reject invalid financial/stress inputs before
# creating state or making any model call (issue #244).
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")],
                         ids=["nan", "positive-infinity", "negative-infinity"])
def test_run_pipeline_rejects_non_finite_raw_financials_before_model_call(project_root, value):
    client = MockClient([])
    before = _deal_files()

    with pytest.raises(ValueError, match="financial inputs.*revenue"):
        run_pipeline(
            "Synthetic Co", "Synthetic Facility", "0.20%", "LGD 3 (15%)", "corporate_credit",
            multi_period_financials={"FY-Current": {"revenue": value}},
            client=client,
        )

    assert client.call_count == 0
    assert _deal_files() == before


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")],
                         ids=["nan", "positive-infinity", "negative-infinity"])
def test_run_pipeline_rejects_non_finite_stress_assumptions_before_model_call(project_root, value):
    client = MockClient([])
    before = _deal_files()

    with pytest.raises(ValueError, match="stress assumptions.*revenue_haircut_pct"):
        run_pipeline(
            "Synthetic Co", "Synthetic Facility", "0.20%", "LGD 3 (15%)", "corporate_credit",
            stress_assumptions={"revenue_haircut_pct": value},
            client=client,
        )

    assert client.call_count == 0
    assert _deal_files() == before


def test_run_pipeline_rejects_non_finite_persisted_raw_state_before_model_call(project_root):
    path = state_path("Synthetic Co", "Synthetic Facility", date_str="2026-01-01")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({
            "company": "Synthetic Co",
            "proposal": "Synthetic Facility",
            "date": "2026-01-01",
            "multi_period_financials": {"FY-Current": {"revenue": float("inf")}},
            "financials": {},
            "ratios": {},
        }, f, allow_nan=True)
    before = _deal_files()
    client = MockClient([])

    with pytest.raises(ValueError, match="non-finite numeric value.*multi_period_financials"):
        run_pipeline(
            "Synthetic Co", "Synthetic Facility", "0.20%", "LGD 3 (15%)", "corporate_credit",
            client=client,
        )

    assert client.call_count == 0
    assert _deal_files() == before


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), json.loads("1e999")],
                         ids=["nan", "positive-infinity", "negative-infinity", "overflow-1e999"])
def test_run_pipeline_rejects_non_finite_collateral_before_model_call(project_root, value):
    """Decision D4 (#244): collateral_data is validated like the financial inputs, before any model call or write."""
    client = MockClient([])
    before = _deal_files()

    with pytest.raises(ValueError, match="collateral.*exposure"):
        run_pipeline(
            "Synthetic Co", "Synthetic Facility", "0.20%", "LGD 3 (15%)", "corporate_credit",
            collateral_data=[{"asset_class": "HGV", "exposure": value, "collateral_value": 80}],
            client=client,
        )

    assert client.call_count == 0
    assert _deal_files() == before


COLLATERAL_MONETARY_FIELDS = ("exposure", "cap_value", "non_recovery", "costs", "collateral_value")


@pytest.mark.parametrize("field", COLLATERAL_MONETARY_FIELDS)
def test_run_pipeline_refuses_a_negative_monetary_collateral_field_before_model_call(project_root, field):
    """Decision 5 on #266 (issue #378): a negative on any monetary collateral field is
    refused at input, before any model call or state write, naming asset, field and value."""
    asset = {"asset_class": "HGV", "exposure": 100, "cap_value": 0, "non_recovery": 0, "costs": 0,
             "collateral_value": 80, "number_of_units": 2, "perfection_status": "Perfected"}
    asset[field] = -1
    client = MockClient([])
    before = _deal_files()

    with pytest.raises(ValueError, match=rf"collateral\[HGV\]: {field} must be a non-negative finite number; found -1"):
        run_pipeline(
            "Synthetic Co", "Synthetic Facility", "0.20%", "LGD 3 (15%)", "corporate_credit",
            collateral_data=[asset],
            client=client,
        )

    assert client.call_count == 0
    assert _deal_files() == before


def test_run_pipeline_names_the_asset_id_of_a_refused_negative_collateral_field(project_root):
    asset = {"asset_id": "AST-001", "asset_class": "HGV", "exposure": -400, "collateral_value": 80}
    client = MockClient([])
    before = _deal_files()

    with pytest.raises(ValueError, match=r"collateral\[AST-001\]: exposure must be a non-negative finite number; found -400"):
        run_pipeline(
            "Synthetic Co", "Synthetic Facility", "0.20%", "LGD 3 (15%)", "corporate_credit",
            collateral_data=[asset],
            client=client,
        )

    assert client.call_count == 0
    assert _deal_files() == before


def test_validate_collateral_inputs_accepts_zero_on_every_monetary_field():
    asset = {"asset_class": "HGV", "exposure": 0, "cap_value": 0, "non_recovery": 0, "costs": 0,
             "collateral_value": 0, "number_of_units": 0, "perfection_status": "Perfected"}
    assert validate_collateral_inputs([dict(asset)]) == [dict(asset)]


def test_validate_collateral_inputs_names_an_asset_with_no_labels_by_position():
    with pytest.raises(ValueError, match=r"collateral\[asset 1\]: exposure must be a non-negative finite number; found -5"):
        validate_collateral_inputs([{"exposure": -5, "collateral_value": 80}])


@pytest.mark.parametrize("entry", ["not an asset", 7, None, ["x"], True],
                         ids=["string", "number", "null", "list", "boolean"])
def test_validate_collateral_inputs_refuses_a_non_object_entry(entry):
    """CG550-3: a skipped non-object member later reached a .get() and crashed with AttributeError."""
    good = {"asset_class": "HGV", "exposure": 100, "collateral_value": 80}
    with pytest.raises(ValueError, match=r"collateral\[index 1\]: each asset must be an object; found "):
        validate_collateral_inputs([good, entry])


def test_validate_collateral_inputs_accepts_an_absent_payload():
    assert validate_collateral_inputs(None) is None


@pytest.mark.parametrize("payload", [{"exposure": -5}, "not a list", 7, True],
                         ids=["object", "string", "number", "boolean"])
def test_validate_collateral_inputs_refuses_a_payload_that_is_not_a_list(payload):
    """PX550-1: a wrong-shaped payload used to skip the validator, so a negative was never refused."""
    with pytest.raises(ValueError, match=r"collateral must be a list of asset objects; found "):
        validate_collateral_inputs(payload)


@pytest.mark.parametrize("bad", ["-500", "500", "abc", [], {}, True], ids=["negative-string", "numeric-string", "text", "list", "object", "boolean"])
def test_validate_collateral_inputs_refuses_a_monetary_field_that_is_not_a_number(bad):
    """CG550-1 / CL550-2: a string such as "-500" used to skip the negative check and be recorded."""
    with pytest.raises(ValueError, match=r"collateral\[HGV\]: cap_value must be a non-negative finite number; found "):
        validate_collateral_inputs([{"asset_class": "HGV", "exposure": 100, "cap_value": bad}])


def test_run_pipeline_warns_and_continues_for_sub_one_percent_stress_values(project_root, capsys):
    client = MockClient([_compliant_draft(), _approved_json()])
    run_pipeline(
        "Synthetic Co", "Synthetic Facility", "0.20%", "LGD 3 (15%)", "corporate_credit",
        multi_period_financials={"FY+1": dict(FORWARD_PERIOD_BASE)},
        stress_assumptions={"revenue_haircut_pct": 0.5},
        client=client,
    )

    captured = capsys.readouterr()
    assert captured.err.startswith("warning:")
    assert "revenue_haircut_pct" in captured.err and "0.5" in captured.err
    assert len(captured.err.strip().splitlines()) == 1
    assert client.call_count == 2
    assert read_state("Synthetic Co", "Synthetic Facility")["stress_assumptions"] == {
        "revenue_haircut_pct": 0.5,
    }


def test_run_pipeline_warns_once_for_normalized_near_miss_but_keeps_running(project_root, capsys):
    write_state("Synthetic Co", "Credit Facility", date_str="2026-01-10")
    client = MockClient([_compliant_draft(), _approved_json()])

    run_pipeline("Synthetic Co", "credit   facility", "0.20%", "LGD 3 (15%)",
                 "corporate_credit", client=client)

    warning_lines = [line for line in capsys.readouterr().err.splitlines()
                     if line.startswith("warning:")]
    assert len(warning_lines) == 1
    assert "credit   facility" in warning_lines[0]
    assert "Credit Facility" in warning_lines[0]
    assert client.call_count == 2
    created_state = state_path("Synthetic Co", "credit   facility")
    assert os.path.basename(os.path.dirname(created_state)).startswith("credit   facility_")
    assert os.path.isfile(created_state)


@pytest.mark.parametrize("error", [PermissionError("denied"), FileNotFoundError("vanished")])
def test_run_pipeline_fails_open_when_the_near_miss_lookup_cannot_list_the_company_folder(
        project_root, monkeypatch, capsys, error):
    write_state("Synthetic Co", "Credit Facility", date_str="2026-01-10")
    company_dir = os.path.join("deals", "Synthetic Co")
    real_scandir = os.scandir

    def failing_scandir(path="."):
        if os.fspath(path).endswith(company_dir):
            raise error
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", failing_scandir)
    client = MockClient([_compliant_draft(), _approved_json()])

    run_pipeline("Synthetic Co", "credit   facility", "0.20%", "LGD 3 (15%)",
                 "corporate_credit", client=client)

    err = capsys.readouterr().err
    assert "warning:" not in err
    assert "Traceback" not in err
    assert client.call_count == 2
    assert os.path.isfile(state_path("Synthetic Co", "credit   facility"))


# ---------------------------------------------------------------------------
# Issue #48: an entity-keyed multi_period_financials is refused before any model call (no entity dimension).
# ---------------------------------------------------------------------------

def test_run_pipeline_refuses_an_entity_keyed_input_before_any_model_call_or_write(project_root):
    client = MockClient([])
    write_state(
        "Synthetic Group Ltd", "Group Facility", date_str="2026-10-27",
        base_dir=str(project_root), marker="keep",
    )
    path = Path(state_path(
        "Synthetic Group Ltd", "Group Facility", date_str="2026-10-27", base_dir=str(project_root),
    ))
    before = path.read_bytes()

    with pytest.raises(ValueError) as caught:
        run_pipeline(
            "Synthetic Group Ltd", "Group Facility", "0.20%", "LGD 3 (15%)", "corporate_credit",
            multi_period_financials={"HoldCo": {"FY-Current": {"revenue": 1000}}}, client=client,
        )

    assert str(caught.value) == (
        "financial inputs: unexpected period key 'HoldCo'; expected one of FY-2, FY-1, FY-Current, FY+1, FY+2, FY+3"
    )
    assert client.call_count == 0
    assert path.read_bytes() == before


def _recomputed_group_basis():
    """A valid group_basis whose figures the framework recomputes (so it agrees with a framework-computed deal)."""
    return {
        "basis": "supplied_consolidated", "reporting_entity": "Synthetic Group Ltd",
        "entities_covered": ["Synthetic Group Ltd", "Synthetic Group OpCo"],
        "source": {"document": "Borrower-supplied consolidated accounts", "accounting_basis": "UK GAAP",
                   "date": "2026-08-31"},
        "period_end": "2026-03-31", "periods": ["FY-Current"], "figures_basis": "recomputed",
        "perimeter_confirmed": True, "perimeter_confirmed_on": "2026-10-21",
    }


def test_run_pipeline_hands_the_states_group_basis_to_the_policy_engine(project_root, monkeypatch):
    import orchestrator

    seen = []
    real = orchestrator.evaluate_deal_policy
    monkeypatch.setattr(
        orchestrator, "evaluate_deal_policy",
        lambda state, **kwargs: seen.append(state) or real(state, **kwargs),
    )
    group_basis = _recomputed_group_basis()
    write_state("Acme Corp", "Fleet Loan", date_str="2026-01-10", deal_type="corporate_credit",
                group_basis=group_basis,
                covenants=[{"metric": "dscr", "type": "minimum", "threshold": 1.25, "basis": "consolidated"}])

    # The covenant has no recorded ratio to test, so it is UNRESOLVABLE and the code-enforced check rejects the draft:
    # this test is about what the engine was handed, not about the outcome.
    with pytest.raises(SystemExit):
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                     client=MockClient([_compliant_draft(), _approved_json()]), max_iterations=1)

    assert seen and all(call["group_basis"] == group_basis for call in seen)
    assert seen[0]["covenants"] == [{"metric": "dscr", "type": "minimum", "threshold": 1.25, "basis": "consolidated"}]


def test_run_pipeline_passes_no_group_basis_for_an_ordinary_deal(project_root, monkeypatch):
    import orchestrator

    seen = []
    real = orchestrator.evaluate_deal_policy
    monkeypatch.setattr(
        orchestrator, "evaluate_deal_policy",
        lambda state, **kwargs: seen.append(state) or real(state, **kwargs),
    )

    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=MockClient([_compliant_draft(), _approved_json()]), max_iterations=1)

    assert seen and all(call["group_basis"] is None for call in seen)


def test_run_pipeline_refuses_a_malformed_group_basis_before_any_model_call_or_write(project_root):
    """CH4: a group_basis that is an object but incomplete used to be believed, making a consolidated covenant PASS."""
    from state_manager import StateShapeError
    write_state("Acme Corp", "Fleet Loan", date_str="2026-01-10", deal_type="corporate_credit",
                group_basis={"basis": "supplied_consolidated"}, ratios={"FY-Current": {"dscr": 1.4}},
                covenants=[{"metric": "dscr", "type": "minimum", "threshold": 1.25, "basis": "consolidated"}])
    client = MockClient([])
    before = (project_root / "deals" / "Acme Corp" / "Fleet Loan_2026-01-10" / "state.json").read_bytes()

    with pytest.raises(StateShapeError, match="group_basis"):
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit", client=client)

    assert client.call_count == 0
    assert (project_root / "deals" / "Acme Corp" / "Fleet Loan_2026-01-10" / "state.json").read_bytes() == before


def test_run_pipeline_refuses_a_group_basis_that_contradicts_the_financials_source(project_root):
    from state_manager import StateShapeError
    group_basis = dict(_recomputed_group_basis(), figures_basis="supplied")
    write_state("Acme Corp", "Fleet Loan", date_str="2026-01-10", deal_type="corporate_credit",
                financials_source="framework-computed", group_basis=group_basis)

    with pytest.raises(StateShapeError, match="financials_source"):
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                     client=MockClient([]))


def test_run_pipeline_refuses_a_template_the_lint_cannot_read_before_any_model_call(project_root):
    """A broken template is the maintainer's to fix; it must not burn a Maker and a Checker call first."""
    from draft_lint import TemplateContentError

    (project_root / "templates" / "cam" / "corporate_credit_cam.md").write_text(
        "<!-- Guidance: never closed\n", encoding="utf-8",
    )
    client = MockClient([_compliant_draft(), _approved_json()])

    with pytest.raises(TemplateContentError, match="Unterminated HTML comment in template"):
        _run_once(client)

    assert client.call_count == 0


def test_the_cli_reports_an_unreadable_template_as_one_error_line_and_makes_no_model_call(
    project_root, monkeypatch,
):
    import runpy

    import anthropic

    write_state("Acme Corp", "Fleet Loan", inputs={"pd": "0.20%", "lgd": "LGD 3 (15%)"})
    (project_root / "templates" / "cam" / "corporate_credit_cam.md").write_text(
        "<!-- Guidance: never closed\n", encoding="utf-8",
    )
    client = MockClient([_compliant_draft(), _approved_json()])
    client.default_headers = {"x-api-key": "synthetic"}
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kwargs: client)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "--company", "Acme Corp", "--proposal", "Fleet Loan"])
    scripts_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "scripts")

    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(os.path.join(scripts_dir, "orchestrator.py"), run_name="__main__")

    message = str(exit_info.value.code)
    assert message == "error: Unterminated HTML comment in template." and client.call_count == 0


def test_a_deal_type_with_a_space_still_runs_the_pipeline_without_a_template(project_root):
    """Before the lint was wired in, "Asset Finance" had no template and the run went ahead; it still must."""
    client = MockClient([_compliant_draft(), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "Asset Finance", client=client)
    assert client.call_count == 2


# ---------------------------------------------------------------------------
# Headless --collateral accepts the calculator payload too (issue #266, option C)
# ---------------------------------------------------------------------------

def _charged_draft(body="# Draft CAM"):
    """A compliant draft that also covers the condition subsequent a perfected first charge on AST-001 requires."""
    return _compliant_draft(body, cs_ids=[*STANDARD_CS_IDS, "CS-SEC-REPERFECT-AST-001"])


def _calculator_payload():
    return {
        "assets": [{
            "asset_id": "AST-001", "asset_class": "Synthetic excavator", "valuation": 100000,
            "down_payment_pct": 0.2, "est_rv_pct": 0.4, "cap_or_model_value": 60000,
            "number_of_units": 1, "perfection_status": "Pending", "lgd_pct": 0.45,
        }],
        "mitigants": [{"mitigant_id": "M-1", "amount": 5000, "eligible_for_netting": True}],
    }


def _seed_charge():
    """AST-001 needs a perfected first charge, or the policy engine (rightly) rejects the draft as uncharged."""
    write_state("Acme Corp", "Fleet Loan", security_package=[
        {"secures_asset_id": "AST-001", "perfection_status": "Perfected", "ranking": "First"}])


def test_run_pipeline_records_the_calculator_analysis_and_projection_for_an_object_payload(project_root):
    _seed_charge()
    from collateral_check import calculate_collateral_analysis, collateral_projection

    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 collateral_data=_calculator_payload(),
                 client=MockClient([_charged_draft(), _approved_json()]))

    state = read_state("Acme Corp", "Fleet Loan")
    expected = calculate_collateral_analysis(_calculator_payload())
    assert state["collateral_analysis"] == expected
    assert state["collateral"] == collateral_projection(expected)


def test_the_headless_analysis_is_identical_to_the_one_the_calculator_cli_records(project_root):
    _seed_charge()
    from collateral_check import main as collateral_main

    write_state("Acme Corp", "Cli Deal")
    payload_file = project_root / "payload.json"
    payload_file.write_text(json.dumps(_calculator_payload()), encoding="utf-8")
    try:
        collateral_main(["--company", "Acme Corp", "--proposal", "Cli Deal", "--input-file", str(payload_file)])
    except SystemExit:
        pass
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 collateral_data=_calculator_payload(),
                 client=MockClient([_charged_draft(), _approved_json()]))

    assert read_state("Acme Corp", "Fleet Loan")["collateral_analysis"] == \
        read_state("Acme Corp", "Cli Deal")["collateral_analysis"]


def test_a_legacy_list_replacing_an_analysis_invalidates_it(project_root):
    _seed_charge()
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 collateral_data=_calculator_payload(),
                 client=MockClient([_charged_draft(), _approved_json()]))
    legacy = [{"asset_id": "AST-001", "asset_class": "HGV", "exposure": 100, "collateral_value": 80,
               "perfection_status": "Registered"}]
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 collateral_data=legacy,
                 client=MockClient([_charged_draft("# Draft v2"), _approved_json()]))

    state = read_state("Acme Corp", "Fleet Loan")
    assert state["collateral"] == legacy
    assert not state.get("collateral_analysis")


def test_a_rerun_without_collateral_keeps_the_analysis_and_the_projection(project_root):
    _seed_charge()
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 collateral_data=_calculator_payload(),
                 client=MockClient([_charged_draft(), _approved_json()]))
    before = read_state("Acme Corp", "Fleet Loan")
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=MockClient([_charged_draft("# Draft v2"), _approved_json()]))

    after = read_state("Acme Corp", "Fleet Loan")
    assert after["collateral_analysis"] == before["collateral_analysis"]
    assert after["collateral"] == before["collateral"]


@pytest.mark.parametrize("payload", [
    {"assets": "x"}, {"assets": [{"asset_id": "max", "valuation": 1, "down_payment_pct": 0, "est_rv_pct": 0}]},
    {"assets": [], "mitigants": [{"amount": 1}]}, {"mitigants": []}, {},
], ids=["assets-not-list", "reserved-id", "mitigant-without-flag", "no-assets", "empty-object"])
def test_a_refused_object_payload_raises_one_collateral_error_and_writes_nothing(project_root, payload):
    from numeric_validation import FinancialInputError

    with pytest.raises(FinancialInputError):
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                     collateral_data=payload, client=MockClient([]))

    assert read_state("Acme Corp", "Fleet Loan") is None


def test_a_non_finite_number_in_an_object_payload_is_refused(project_root):
    from numeric_validation import FinancialInputError

    payload = _calculator_payload()
    payload["assets"][0]["valuation"] = float("nan")
    with pytest.raises(FinancialInputError):
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                     collateral_data=payload, client=MockClient([]))


def test_an_object_payload_is_accepted_for_an_analyst_supplied_deal(project_root):
    write_state("Acme Corp", "Fleet Loan", financials_source="analyst-supplied")
    _seed_charge()

    draft = _compliant_draft(cs_ids=[*STANDARD_CS_IDS, "CS-SEC-REPERFECT-AST-001"], financials_source_disclosed=True)
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 collateral_data=_calculator_payload(),
                 client=MockClient([draft, _approved_json()]))

    state = read_state("Acme Corp", "Fleet Loan")
    assert state["financials_source"] == "analyst-supplied"
    assert state["collateral_analysis"]["assets"][0]["asset_id"] == "AST-001"


def test_ground_truth_is_built_from_the_analysis_the_run_records(project_root, monkeypatch):
    _seed_charge()
    import orchestrator
    from collateral_check import calculate_collateral_analysis

    seen = []
    real = orchestrator._ground_truth_figures

    def spy(*args, **kwargs):
        seen.append((args, kwargs))
        return real(*args, **kwargs)

    monkeypatch.setattr(orchestrator, "_ground_truth_figures", spy)
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 collateral_data=_calculator_payload(),
                 client=MockClient([_charged_draft(), _approved_json()]))

    args, kwargs = seen[0]
    analysis = args[4] if len(args) > 4 else kwargs["collateral_analysis"]
    assert analysis == calculate_collateral_analysis(_calculator_payload())


def test_ground_truth_uses_a_stored_analysis_when_no_collateral_is_supplied(project_root, monkeypatch):
    import orchestrator
    from collateral_check import calculate_collateral_analysis, collateral_projection

    analysis = calculate_collateral_analysis(_calculator_payload())
    write_state("Acme Corp", "Fleet Loan", collateral=collateral_projection(analysis), collateral_analysis=analysis,
                security_package=[{"secures_asset_id": "AST-001", "perfection_status": "Perfected", "ranking": "First"}])
    seen = []
    real = orchestrator._ground_truth_figures

    def spy(*args, **kwargs):
        seen.append((args, kwargs))
        return real(*args, **kwargs)

    monkeypatch.setattr(orchestrator, "_ground_truth_figures", spy)
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 client=MockClient([_charged_draft(), _approved_json()]))

    args, kwargs = seen[0]
    assert (args[4] if len(args) > 4 else kwargs["collateral_analysis"]) == analysis


def test_a_legacy_list_run_gives_the_ground_truth_no_analysis(project_root, monkeypatch):
    import orchestrator

    _seed_charge()
    seen = []
    real = orchestrator._ground_truth_figures

    def spy(*args, **kwargs):
        seen.append((args, kwargs))
        return real(*args, **kwargs)

    monkeypatch.setattr(orchestrator, "_ground_truth_figures", spy)
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 collateral_data=[{"asset_id": "AST-001", "asset_class": "HGV", "exposure": 100,
                                   "collateral_value": 80}],
                 client=MockClient([_charged_draft(), _approved_json()]))

    args, kwargs = seen[0]
    assert (args[4] if len(args) > 4 else kwargs.get("collateral_analysis")) is None


def test_an_explicit_empty_legacy_list_clears_the_collateral_and_its_analysis(project_root):
    """CG563-1: [] was treated as 'not supplied', so the old assets and their analysis survived."""
    _seed_charge()
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 collateral_data=_calculator_payload(),
                 client=MockClient([_charged_draft(), _approved_json()]))
    assert read_state("Acme Corp", "Fleet Loan")["collateral_analysis"]
    write_state("Acme Corp", "Fleet Loan", security_package=[])

    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 collateral_data=[], client=MockClient([_compliant_draft("# Draft v2"), _approved_json()]))

    state = read_state("Acme Corp", "Fleet Loan")
    assert state["collateral"] == []
    assert not state.get("collateral_analysis")


def test_an_explicit_empty_legacy_list_on_a_deal_without_an_analysis_records_no_collateral(project_root):
    _seed_charge()
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 collateral_data=[{"asset_id": "AST-001", "asset_class": "HGV", "exposure": 100,
                                   "collateral_value": 80}],
                 client=MockClient([_charged_draft(), _approved_json()]))
    write_state("Acme Corp", "Fleet Loan", security_package=[])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 collateral_data=[], client=MockClient([_compliant_draft("# Draft v2"), _approved_json()]))

    assert read_state("Acme Corp", "Fleet Loan")["collateral"] == []


# --- Issue #575: the Maker and the Checker are shown the stored collateral analysis (or why not). ---------------

_CALC_HEADER = "Collateral calculator results"
_FIGURES_RE = re.compile(r"<collateral_analysis_figures>\n(.*?)\n</collateral_analysis_figures>", re.S)


def _stored_analysis(payload=None):
    from collateral_check import calculate_collateral_analysis

    return calculate_collateral_analysis(payload or _calculator_payload())


def _context(collateral, analysis):
    return _build_grounding_context(
        "Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", {"financials": {}, "ratios": {}}, collateral,
        collateral_analysis=analysis)


def _shown_figures(context):
    match = _FIGURES_RE.search(context)
    assert match, "no <collateral_analysis_figures> block in the context"
    return json.loads(match.group(1))


def test_a_current_analysis_is_shown_under_the_exact_declaration_keys():
    from collateral_check import collateral_projection
    from policy_checks import collateral_analysis_ground_truth

    analysis = _stored_analysis()
    context = _context(collateral_projection(analysis), analysis)

    assert _CALC_HEADER in context
    shown = _shown_figures(context)
    assert shown == collateral_analysis_ground_truth(analysis)
    assert "collateral_AST-001_total_exposure" in shown and "collateral_max_lgd_pct" in shown


def test_the_figures_lead_in_says_it_overrides_an_instruction_to_omit_per_asset_metrics():
    """CG576-1 (PR #576 review): main's Underwriter prompt may still say per-asset metrics are omitted from
    reported_figures; the lead-in must make the precedence unambiguous within the same request."""
    from collateral_check import collateral_projection

    analysis = _stored_analysis()
    context = _context(collateral_projection(analysis), analysis)
    lead_in = context[context.index(_CALC_HEADER):context.index("<collateral_analysis_figures>")]

    assert "take precedence over any other instruction to omit per-asset collateral metrics" in lead_in
    assert "reported_figures" in lead_in


def test_the_figures_shown_are_exactly_the_per_asset_ground_truth_the_check_uses():
    from collateral_check import collateral_projection
    from orchestrator import _ground_truth_figures

    analysis = _stored_analysis()
    projection = collateral_projection(analysis)
    truth = _ground_truth_figures({}, {}, projection, None, analysis)
    checked = {key: value for key, value in truth.items()
               if key.startswith("collateral_") and key != "collateral_cover_pct"}

    assert _shown_figures(_context(projection, analysis)) == checked


def test_an_unavailable_metric_is_not_shown_as_a_number():
    from collateral_check import collateral_projection

    payload = _calculator_payload()
    del payload["assets"][0]["lgd_pct"]
    analysis = _stored_analysis(payload)
    shown = _shown_figures(_context(collateral_projection(analysis), analysis))

    assert "collateral_AST-001_lgd_pct" not in shown and "collateral_max_lgd_pct" not in shown
    assert "collateral_AST-001_total_exposure" in shown


@pytest.mark.parametrize("tamper", ["result", "version"])
def test_a_stale_analysis_shows_no_per_asset_figure_and_says_so(tamper):
    from collateral_check import collateral_projection

    analysis = _stored_analysis()
    projection = collateral_projection(analysis)
    if tamper == "result":
        analysis["assets"][0]["results"]["total_exposure"] += 1.0
    else:
        analysis["calculator_version"] = "0.0.0"
    context = _context(projection, analysis)

    assert _CALC_HEADER in context and "stale or fails its integrity check" in context
    assert "rerun /collateral" in context
    assert "collateral_AST-001_" not in context and "<collateral_analysis_figures>" not in context


def test_a_legacy_projection_without_an_analysis_is_labelled_as_not_calculator_certified():
    from collateral_check import collateral_projection

    projection = collateral_projection(_stored_analysis())
    context = _context(projection, None)

    assert "none recorded" in context and "legacy summary" in context
    assert "collateral_AST-001_" not in context and "<collateral_analysis_figures>" not in context


@pytest.mark.parametrize("collateral", [None, []])
def test_a_deal_with_no_collateral_gets_no_calculator_section(collateral):
    assert _CALC_HEADER not in _context(collateral, None)


@pytest.mark.parametrize("recorded", [{}, [], "", 0, {"assets": "x"}])
def test_a_recorded_but_malformed_analysis_is_stale_not_absent(recorded):
    """CG576-2 (PR #576 review): an empty or malformed recorded object is not the same as no analysis."""
    from collateral_check import collateral_projection

    projection = collateral_projection(_stored_analysis())
    context = _context(projection, recorded)

    assert "stale or fails its integrity check" in context
    assert "none recorded" not in context and "<collateral_analysis_figures>" not in context


def test_a_current_analysis_with_no_assets_gets_no_calculator_section():
    """CG576-2 (PR #576 review): a valid analysis of an empty asset list must not emit an empty figures block."""
    from collateral_check import calculate_collateral_analysis

    analysis = calculate_collateral_analysis({"assets": [], "mitigants": []})

    assert _CALC_HEADER not in _context([], analysis)
    assert "<collateral_analysis_figures>" not in _context([], analysis)


def _prompts(client):
    """The Maker prompt (first call) and the Checker prompt (second call) the pipeline really sent."""
    maker, checker = client.calls[0], client.calls[-1]
    return maker["messages"][0]["content"], checker["messages"][0]["content"]


def test_the_real_maker_and_checker_prompts_carry_the_current_figures(project_root):
    from policy_checks import collateral_analysis_ground_truth

    _seed_charge()
    client = MockClient([_charged_draft(), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 collateral_data=_calculator_payload(), client=client)

    expected = collateral_analysis_ground_truth(read_state("Acme Corp", "Fleet Loan")["collateral_analysis"])
    maker_prompt, checker_prompt = _prompts(client)
    assert _shown_figures(maker_prompt) == expected
    assert _shown_figures(checker_prompt) == expected


def test_the_real_prompts_say_a_tampered_stored_analysis_is_stale(project_root):
    _seed_charge()
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 collateral_data=_calculator_payload(),
                 client=MockClient([_charged_draft(), _approved_json()]))
    stored = read_state("Acme Corp", "Fleet Loan")["collateral_analysis"]
    stored["assets"][0]["results"]["total_exposure"] += 1.0
    write_state("Acme Corp", "Fleet Loan", collateral_analysis=stored)

    client = MockClient([_charged_draft("# Draft v2"), _approved_json()])
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit", client=client)

    for prompt in _prompts(client):
        assert "stale or fails its integrity check" in prompt
        assert "collateral_AST-001_" not in prompt and "<collateral_analysis_figures>" not in prompt



def test_run_pipeline_shares_one_resolved_guarantor_view_with_policy_and_ground_truth(project_root, monkeypatch):
    import orchestrator

    entity_id = "synthetic-c4-orchestrator"
    record = make_guarantor_record(entity_id)
    write_state(
        "Acme Corp",
        "Fleet Loan",
        date_str="2026-01-10",
        deal_type="corporate_credit",
        covenants=[guarantor_covenant(entity_id)],
        guarantees=[guarantee_row()],
        entity_records={entity_id: record},
    )
    policy_views = []
    truth_views = []
    real_engine = orchestrator.evaluate_deal_policy
    real_truth = orchestrator._ground_truth_figures

    def capture_engine(policy_input, resolved_views=None):
        policy_views.append(resolved_views)
        assert policy_input["entity_records"][entity_id]["entity_id"] == entity_id
        return real_engine(policy_input, resolved_views=resolved_views)

    def capture_truth(*args, resolved_views=None, **kwargs):
        truth_views.append(resolved_views)
        return real_truth(*args, resolved_views=resolved_views, **kwargs)

    monkeypatch.setattr(orchestrator, "evaluate_deal_policy", capture_engine)
    monkeypatch.setattr(orchestrator, "_ground_truth_figures", capture_truth)

    # The standard draft fixture intentionally omits the new guarantee-specific CP,
    # so the code-enforced draft gate exits after both integration boundaries ran.
    with pytest.raises(SystemExit):
        run_pipeline(
            "Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
            client=MockClient([_compliant_draft(), _approved_json()]), max_iterations=1,
        )

    assert policy_views and truth_views
    assert policy_views[0] is truth_views[0]
    assert policy_views[0][0]["basis_entity_id"] == entity_id


def test_run_pipeline_refuses_a_malformed_credit_aggregation_before_any_model_call_or_write(project_root):
    """CG587-5: a valid case-A group_basis plus a corrupt case-B key must not become a passing consolidated covenant."""
    from state_manager import StateShapeError
    write_state("Acme Corp", "Fleet Loan", date_str="2026-01-10", deal_type="corporate_credit",
                group_basis=_recomputed_group_basis(), credit_aggregation=[],
                ratios={"FY-Current": {"dscr": 1.4}},
                covenants=[{"metric": "dscr", "type": "minimum", "threshold": 1.25, "basis": "consolidated"}])
    client = MockClient([])
    before = (project_root / "deals" / "Acme Corp" / "Fleet Loan_2026-01-10" / "state.json").read_bytes()

    with pytest.raises(StateShapeError, match="credit_aggregation"):
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit", client=client)

    assert client.call_count == 0
    assert (project_root / "deals" / "Acme Corp" / "Fleet Loan_2026-01-10" / "state.json").read_bytes() == before

# ---------------------------------------------------------------------------
# #599: recorded PD/LGD inputs are authoritative unless an explicit flag
# overrides that individual field.
# ---------------------------------------------------------------------------

def _resolve_pd_lgd_inputs(*args, **kwargs):
    """The private resolver, imported per call so the public-entry regressions below stay collectable without it."""
    import orchestrator
    return orchestrator._resolve_pd_lgd_inputs(*args, **kwargs)


def test_headless_pipeline_uses_recorded_pd_lgd_and_preserves_bureau_score(project_root):
    write_state(
        "Example Co", "Term Loan",
        inputs={"pd": "4.50%", "lgd": "LGD 6 (45%)", "experian_score": 41},
    )
    pd_score, lgd_score = _resolve_pd_lgd_inputs(
        "Example Co", "Term Loan", pd_override=None, lgd_override=None,
    )
    client = MockClient([_compliant_draft(), _approved_json()])

    run_pipeline("Example Co", "Term Loan", pd_score, lgd_score, "corporate_credit", client=client)

    state = read_state("Example Co", "Term Loan")
    assert state["inputs"] == {
        "pd": "4.50%", "lgd": "LGD 6 (45%)", "experian_score": 41,
    }
    prompt_text = chr(10).join(
        str(message.get("content", ""))
        for call in client.calls
        for message in call["messages"]
    )
    assert "PD: 4.50%" in prompt_text
    assert "LGD: LGD 6 (45%)" in prompt_text


def test_explicit_pd_override_changes_only_pd_and_keeps_recorded_lgd_and_bureau_score(project_root):
    write_state(
        "Example Co", "Term Loan",
        inputs={"pd": "4.50%", "lgd": "LGD 6 (45%)", "experian_score": 41},
    )
    pd_score, lgd_score = _resolve_pd_lgd_inputs(
        "Example Co", "Term Loan", pd_override="1.25%", lgd_override=None,
    )
    client = MockClient([_compliant_draft(), _approved_json()])

    run_pipeline("Example Co", "Term Loan", pd_score, lgd_score, "corporate_credit", client=client)

    assert read_state("Example Co", "Term Loan")["inputs"] == {
        "pd": "1.25%", "lgd": "LGD 6 (45%)", "experian_score": 41,
    }
    prompt_text = chr(10).join(
        str(message.get("content", ""))
        for call in client.calls
        for message in call["messages"]
    )
    assert "PD: 1.25%" in prompt_text
    assert "LGD: LGD 6 (45%)" in prompt_text


def test_missing_pd_lgd_refuses_before_model_calls_or_state_writes(project_root):
    with pytest.raises(ValueError, match="no recorded or supplied PD/LGD inputs"):
        _resolve_pd_lgd_inputs(
            "Example Co", "Term Loan", pd_override=None, lgd_override=None,
        )

    script = Path(__file__).resolve().parents[1] / "scripts" / "orchestrator.py"
    result = subprocess.run(
        [
            sys.executable, str(script),
            "--company", "Example Co",
            "--proposal", "Term Loan",
        ],
        cwd=Path.cwd(),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert result.returncode == 1
    assert result.stderr.splitlines() == [
        "error: no recorded or supplied PD/LGD inputs (missing: PD, LGD); nothing was written."
    ]
    deals_dir = Path.cwd() / "deals"
    assert not deals_dir.exists() or not list(deals_dir.rglob("state.json"))


def test_explicit_lgd_override_changes_only_lgd_and_keeps_recorded_pd_and_bureau_score(project_root):
    write_state(
        "Example Co", "Term Loan",
        inputs={"pd": "4.50%", "lgd": "LGD 6 (45%)", "experian_score": 41},
    )
    pd_score, lgd_score = _resolve_pd_lgd_inputs(
        "Example Co", "Term Loan", pd_override=None, lgd_override="LGD 2 (10%)",
    )

    assert (pd_score, lgd_score) == ("4.50%", "LGD 2 (10%)")
    run_pipeline("Example Co", "Term Loan", pd_score, lgd_score, "corporate_credit",
                 client=MockClient([_compliant_draft(), _approved_json()]))
    assert read_state("Example Co", "Term Loan")["inputs"] == {
        "pd": "4.50%", "lgd": "LGD 2 (10%)", "experian_score": 41,
    }


@pytest.mark.parametrize("recorded", ["", "   ", None])
def test_a_blank_or_missing_recorded_value_counts_as_unavailable(project_root, recorded):
    write_state("Example Co", "Term Loan", inputs={"pd": recorded, "lgd": "LGD 6 (45%)"})

    with pytest.raises(ValueError, match=r"missing: PD\)"):
        _resolve_pd_lgd_inputs("Example Co", "Term Loan")


@pytest.mark.parametrize("flag_value", ["", "  "])
def test_a_blank_explicit_flag_is_refused_not_replaced_by_the_recorded_value(project_root, flag_value):
    write_state("Example Co", "Term Loan", inputs={"pd": "4.50%", "lgd": "LGD 6 (45%)"})

    with pytest.raises(ValueError, match="--pd is blank"):
        _resolve_pd_lgd_inputs("Example Co", "Term Loan", pd_override=flag_value)
    with pytest.raises(ValueError, match="--lgd is blank"):
        _resolve_pd_lgd_inputs("Example Co", "Term Loan", lgd_override=flag_value)


def test_a_value_that_is_not_text_is_kept_as_a_judgement(project_root):
    write_state("Example Co", "Term Loan", inputs={"pd": 0, "lgd": 0.45})

    assert _resolve_pd_lgd_inputs("Example Co", "Term Loan") == (0, 0.45)


def test_a_new_review_does_not_borrow_the_earlier_reviews_inputs(project_root):
    write_state("Example Co", "Term Loan", date_str="2026-01-10",
                inputs={"pd": "4.50%", "lgd": "LGD 6 (45%)"})
    before = (project_root / "deals").rglob("state.json")
    before = {path: path.read_bytes() for path in before}

    with pytest.raises(ValueError, match=r"missing: PD, LGD"):
        _resolve_pd_lgd_inputs("Example Co", "Term Loan", new_review=True)

    assert _resolve_pd_lgd_inputs(
        "Example Co", "Term Loan", pd_override="1.00%", lgd_override="LGD 1 (5%)", new_review=True,
    ) == ("1.00%", "LGD 1 (5%)")
    assert {path: path.read_bytes() for path in (project_root / "deals").rglob("state.json")} == before


def test_a_review_removed_between_the_existence_checks_is_not_recreated_empty(project_root, monkeypatch):
    """PX623-114 / CG623-11: one existence check decides, so a folder removed right after it is never recreated."""
    import shutil
    import orchestrator

    write_state("Example Co", "Term Loan", inputs={"pd": "4.50%", "lgd": "LGD 6 (45%)"})
    state_file = next((project_root / "deals").rglob("state.json"))
    real_isfile = orchestrator.os.path.isfile
    real_resolve = orchestrator._resolve_pd_lgd_inputs
    seen = {"armed": False, "removed": False}

    def resolve_then_arm(*args, **kwargs):
        result = real_resolve(*args, **kwargs)
        seen["armed"] = True
        return result

    def isfile_then_remove(path):
        result = real_isfile(path)
        if seen["armed"] and not seen["removed"] and result and os.path.abspath(path) == os.path.abspath(state_file):
            seen["removed"] = True
            shutil.rmtree(state_file.parent)   # gone right after the first check has answered True
        return result

    monkeypatch.setattr(orchestrator, "_resolve_pd_lgd_inputs", resolve_then_arm)
    monkeypatch.setattr(orchestrator.os.path, "isfile", isfile_then_remove)
    client = MockClient([])

    with pytest.raises(StateError):
        run_pipeline("Example Co", "Term Loan", None, None, "corporate_credit", new_review=True, client=client)

    monkeypatch.undo()
    assert seen["removed"] and client.call_count == 0
    assert not list((project_root / "deals").rglob("state.json"))


def test_a_resumed_review_removed_after_the_check_is_not_recreated_unlinked_with_explicit_scores(project_root, monkeypatch):
    """CG623-13: with both PD and LGD given, nothing is relied on, yet a resumed same-day review that vanishes
    after the existence check is still refused rather than recreated with no prior-review link."""
    import shutil
    import orchestrator

    write_state("Example Co", "Term Loan", inputs={"pd": "4.50%", "lgd": "LGD 6 (45%)"}, prior_review_date="2025-01-01")
    state_file = next((project_root / "deals").rglob("state.json"))
    real_isfile = orchestrator.os.path.isfile
    real_resolve = orchestrator._resolve_pd_lgd_inputs
    seen = {"armed": False, "removed": False}

    def resolve_then_arm(*args, **kwargs):
        result = real_resolve(*args, **kwargs)
        seen["armed"] = True
        return result

    def isfile_then_remove(path):
        result = real_isfile(path)
        if seen["armed"] and not seen["removed"] and result and os.path.abspath(path) == os.path.abspath(state_file):
            seen["removed"] = True
            shutil.rmtree(state_file.parent)
        return result

    monkeypatch.setattr(orchestrator, "_resolve_pd_lgd_inputs", resolve_then_arm)
    monkeypatch.setattr(orchestrator.os.path, "isfile", isfile_then_remove)

    with pytest.raises(StateError, match="removed after it was found"):
        run_pipeline("Example Co", "Term Loan", "4.50%", "LGD 6 (45%)", "corporate_credit", new_review=True,
                     client=MockClient([_compliant_draft(), _approved_json()]))

    monkeypatch.undo()
    assert seen["removed"]
    assert not list((project_root / "deals").rglob("state.json"))


class _DeletingClient(MockClient):
    """A MockClient that removes the deal folder just before answering call number `at` (1 = Maker, 2 = Checker)."""

    def __init__(self, responses, folder, at):
        super().__init__(responses)
        self._folder, self._at, self.removed = folder, at, False

    def _create(self, **kwargs):
        if self.call_count + 1 == self._at and not self.removed:
            import shutil
            shutil.rmtree(self._folder)
            self.removed = True
        return super()._create(**kwargs)


@pytest.mark.parametrize("delete_before_call", [1, 2], ids=["before-the-draft-checkpoint", "before-the-review-trail"])
def test_a_deal_removed_after_the_first_checkpoint_is_not_recreated_by_a_later_write(
        project_root, delete_before_call):
    """CG623-14: every write after the first requires the record to still be there, the review-trail append included."""
    write_state("Example Co", "Term Loan", inputs={"pd": "4.50%", "lgd": "LGD 6 (45%)", "experian_score": 41},
                prior_review_date="2025-01-01")
    state_file = next((project_root / "deals").rglob("state.json"))
    client = _DeletingClient([_compliant_draft(), _approved_json()], state_file.parent, delete_before_call)

    with pytest.raises(StateError, match="removed after it was found"):
        run_pipeline("Example Co", "Term Loan", "4.50%", "LGD 6 (45%)", "corporate_credit", client=client)

    assert client.removed
    assert not list((project_root / "deals").rglob("state.json"))
    assert not state_file.parent.exists()   # CG623-16: a refused write must not recreate the empty dated folder


def test_a_default_resume_with_both_scores_given_refuses_when_the_deal_vanishes_before_the_first_checkpoint(
        project_root, monkeypatch):
    """CG623-14: the guard is not limited to --new-review; an ordinary resume with both flags explicit is covered."""
    import shutil
    import orchestrator

    write_state("Example Co", "Term Loan", inputs={"pd": "4.50%", "lgd": "LGD 6 (45%)", "experian_score": 41})
    state_file = next((project_root / "deals").rglob("state.json"))
    real_isfile, real_resolve = orchestrator.os.path.isfile, orchestrator._resolve_pd_lgd_inputs
    seen = {"armed": False, "removed": False}

    def resolve_then_arm(*args, **kwargs):
        result = real_resolve(*args, **kwargs)
        seen["armed"] = True
        return result

    def isfile_then_remove(path):
        result = real_isfile(path)
        if seen["armed"] and not seen["removed"] and result and os.path.abspath(path) == os.path.abspath(state_file):
            seen["removed"] = True
            shutil.rmtree(state_file.parent)
        return result

    monkeypatch.setattr(orchestrator, "_resolve_pd_lgd_inputs", resolve_then_arm)
    monkeypatch.setattr(orchestrator.os.path, "isfile", isfile_then_remove)

    with pytest.raises(StateError, match="removed after it was found"):
        run_pipeline("Example Co", "Term Loan", "4.50%", "LGD 6 (45%)", "corporate_credit",
                     client=MockClient([_compliant_draft(), _approved_json()]))

    monkeypatch.undo()
    assert seen["removed"] and not list((project_root / "deals").rglob("state.json"))


def test_a_review_created_by_start_review_that_vanishes_before_the_first_checkpoint_is_not_recreated(
        project_root, monkeypatch):
    """CG623-14: the record this run itself created must also still exist when the first checkpoint writes."""
    import shutil
    import orchestrator

    write_state("Example Co", "Term Loan", inputs={"pd": "4.50%", "lgd": "LGD 6 (45%)"}, date_str="2025-01-01")
    real_start = orchestrator.start_review

    def start_then_delete(*args, **kwargs):
        started = real_start(*args, **kwargs)
        # The folder this very call created, not "the newest one": two state files exist here (PX623-117 / CG623-17).
        created = state_path("Example Co", "Term Loan", date_str=kwargs["date_str"])
        assert os.path.isfile(created)
        shutil.rmtree(os.path.dirname(created))
        return started

    monkeypatch.setattr(orchestrator, "start_review", start_then_delete)

    with pytest.raises(StateError, match="removed after it was found"):
        run_pipeline("Example Co", "Term Loan", "4.50%", "LGD 6 (45%)", "corporate_credit", new_review=True,
                     client=MockClient([_compliant_draft(), _approved_json()]))


def test_run_pipeline_called_without_scores_uses_the_recorded_ones_and_never_saves_null(project_root):
    write_state("Example Co", "Term Loan", inputs={"pd": "4.50%", "lgd": "LGD 6 (45%)", "experian_score": 41})
    client = MockClient([_compliant_draft(), _approved_json()])

    run_pipeline("Example Co", "Term Loan", None, None, "corporate_credit", client=client)

    assert read_state("Example Co", "Term Loan")["inputs"] == {
        "pd": "4.50%", "lgd": "LGD 6 (45%)", "experian_score": 41,
    }
    prompt_text = chr(10).join(str(m.get("content", "")) for c in client.calls for m in c["messages"])
    assert "PD: 4.50%" in prompt_text and "PD: None" not in prompt_text
    # CG623-12 / PX623-109: both recorded values reach the Maker and the Checker separately.
    assert len(client.calls) == 2
    for call in client.calls:
        text = chr(10).join(str(m.get("content", "")) for m in call["messages"]) + str(call.get("system", ""))
        assert "PD: 4.50%" in text and "LGD 6 (45%)" in text


def test_run_pipeline_refuses_missing_scores_before_any_write_or_model_call(project_root):
    client = MockClient([])

    with pytest.raises(ValueError, match="no recorded or supplied PD/LGD inputs"):
        run_pipeline("Example Co", "Term Loan", None, None, "corporate_credit", client=client)

    assert client.call_count == 0
    assert not (project_root / "deals").exists() or not list((project_root / "deals").rglob("state.json"))


def test_omitted_scores_come_from_the_same_dated_state_the_run_saves_into(project_root):
    write_state("Example Co", "Term Loan", date_str="2026-01-10", inputs={"pd": "4.50%", "lgd": "LGD 6 (45%)"})
    write_state("Example Co", "Term Loan", date_str="2026-02-01",
                inputs={"pd": "8.50%", "lgd": "LGD 7 (60%)", "experian_score": 33})

    run_pipeline("Example Co", "Term Loan", None, None, "corporate_credit",
                 client=MockClient([_compliant_draft(), _approved_json()]))

    assert read_state("Example Co", "Term Loan", date_str="2026-02-01")["inputs"] == {
        "pd": "8.50%", "lgd": "LGD 7 (60%)", "experian_score": 33,
    }
    assert read_state("Example Co", "Term Loan", date_str="2026-01-10")["inputs"] == {
        "pd": "4.50%", "lgd": "LGD 6 (45%)",
    }


def test_the_cli_refuses_a_blank_pd_flag_with_one_error_line_and_no_write(project_root):
    write_state("Example Co", "Term Loan", inputs={"pd": "4.50%", "lgd": "LGD 6 (45%)"})
    state_file = next((project_root / "deals").rglob("state.json"))
    before = state_file.read_bytes()
    script = Path(__file__).resolve().parents[1] / "scripts" / "orchestrator.py"

    result = subprocess.run(
        [sys.executable, str(script), "--company", "Example Co", "--proposal", "Term Loan", "--pd", ""],
        cwd=Path.cwd(), capture_output=True, text=True, check=False, timeout=60,
    )

    assert result.returncode == 1
    assert result.stderr.splitlines() == ["error: --pd is blank; supply a value or omit the flag; nothing was written."]
    assert state_file.read_bytes() == before


def test_a_concurrent_change_to_another_input_is_not_overwritten_by_the_pd_lgd_checkpoint(project_root, monkeypatch):
    """Issue #599 (PX623-101 / CG623-2): only PD and LGD are merged, under the write lock."""
    import orchestrator

    write_state("Example Co", "Term Loan", inputs={"pd": "4.50%", "lgd": "LGD 6 (45%)", "experian_score": 41})
    real_read_state = orchestrator.read_state
    interleaved = []

    def read_then_let_another_process_write(*args, **kwargs):
        result = real_read_state(*args, **kwargs)
        keys = kwargs.get("keys")
        if keys and "multi_period_financials" in keys and not interleaved:   # the run's own snapshot read
            interleaved.append(True)
            write_state("Example Co", "Term Loan", merge_inputs={"experian_score": 99, "analyst_note": "kept"})
        return result

    monkeypatch.setattr(orchestrator, "read_state", read_then_let_another_process_write)

    run_pipeline("Example Co", "Term Loan", "1.25%", None, "corporate_credit",
                 client=MockClient([_compliant_draft(), _approved_json()]))

    assert interleaved
    assert read_state("Example Co", "Term Loan")["inputs"] == {
        "pd": "1.25%", "lgd": "LGD 6 (45%)", "experian_score": 99, "analyst_note": "kept",
    }


def test_a_newer_review_created_after_the_date_is_chosen_is_never_used_for_the_scores(project_root, monkeypatch):
    """Issue #599 (PX623-103): the date is chosen once; a newer dated review appearing afterwards changes nothing."""
    import orchestrator

    write_state("Example Co", "Term Loan", date_str="2026-01-10", inputs={"pd": "4.50%", "lgd": "LGD 6 (45%)"})
    real_resolve = orchestrator.resolve_date_str
    calls = []

    def choose_then_let_a_newer_review_appear(*args, **kwargs):
        chosen = real_resolve(*args, **kwargs)
        first = not calls
        calls.append(chosen)           # every selection is counted, so a second one cannot hide
        if first:
            write_state("Example Co", "Term Loan", date_str="2026-02-01",
                        inputs={"pd": "8.50%", "lgd": "LGD 7 (60%)"})
        return chosen

    monkeypatch.setattr(orchestrator, "resolve_date_str", choose_then_let_a_newer_review_appear)
    client = MockClient([_compliant_draft(), _approved_json()])

    run_pipeline("Example Co", "Term Loan", None, None, "corporate_credit", client=client)

    assert calls == ["2026-01-10"]   # exactly one selection, and it was the original date
    prompt_text = chr(10).join(str(m.get("content", "")) for c in client.calls for m in c["messages"])
    assert "PD: 4.50%" in prompt_text and "PD: 8.50%" not in prompt_text
    assert read_state("Example Co", "Term Loan", date_str="2026-01-10")["inputs"] == {
        "pd": "4.50%", "lgd": "LGD 6 (45%)",
    }
    assert read_state("Example Co", "Term Loan", date_str="2026-02-01")["inputs"] == {
        "pd": "8.50%", "lgd": "LGD 7 (60%)",
    }


def test_an_explicit_pd_never_overwrites_a_newer_lgd_and_a_changed_fallback_refuses_the_write(project_root, monkeypatch):
    """Issue #599 (PX623-105 / CG623-5): only the flag given is written; a fallback score read from the record must
    still be the recorded one at the checkpoint, otherwise nothing is written and the run stops."""
    import orchestrator
    from state_manager import InputsChangedError

    write_state("Example Co", "Term Loan", inputs={"pd": "4.50%", "lgd": "LGD 6 (45%)", "experian_score": 41})
    real_read_state = orchestrator.read_state
    interleaved = []

    def read_then_let_another_writer_change_lgd(*args, **kwargs):
        result = real_read_state(*args, **kwargs)
        keys = kwargs.get("keys")
        if keys and "multi_period_financials" in keys and not interleaved:
            interleaved.append(True)
            write_state("Example Co", "Term Loan", merge_inputs={"lgd": "LGD 7 (60%)"})
        return result

    monkeypatch.setattr(orchestrator, "read_state", read_then_let_another_writer_change_lgd)

    with pytest.raises(InputsChangedError, match="recorded input 'lgd' changed after it was read"):
        run_pipeline("Example Co", "Term Loan", "1.25%", None, "corporate_credit",
                     client=MockClient([_compliant_draft(), _approved_json()]))

    assert read_state("Example Co", "Term Loan")["inputs"] == {
        "pd": "4.50%", "lgd": "LGD 7 (60%)", "experian_score": 41,
    }


def test_the_near_match_note_is_part_of_the_one_missing_risk_error_not_a_separate_warning(project_root):
    """Issue #599 (PX623-106 / CG623-6): no "Continuing" warning is printed before the run stops."""
    write_state("Example Co", "Term Loan", date_str="2026-01-10", inputs={"pd": "4.50%", "lgd": "LGD 6 (45%)"})
    script = Path(__file__).resolve().parents[1] / "scripts" / "orchestrator.py"

    result = subprocess.run(
        [sys.executable, str(script), "--company", "Example Co", "--proposal", "term-loan"],
        cwd=Path.cwd(), capture_output=True, text=True, check=False, timeout=60,
    )

    assert result.returncode == 1
    lines = result.stderr.splitlines()
    assert len(lines) == 1 and lines[0].startswith("error: no recorded or supplied PD/LGD inputs")
    assert "Continuing" not in result.stderr and "near match" in lines[0] and "Term Loan" in lines[0]


def test_a_same_day_review_removed_after_its_scores_were_read_is_not_recreated_empty(project_root, monkeypatch):
    """PX623-113 / CG623-10: the relied-on fallback vanished; nothing is created and no model is called."""
    import shutil
    import orchestrator

    write_state("Example Co", "Term Loan", inputs={"pd": "4.50%", "lgd": "LGD 6 (45%)"})
    state_file = next((project_root / "deals").rglob("state.json"))
    real_resolve = orchestrator._resolve_pd_lgd_inputs

    def resolve_then_remove_the_folder(*args, **kwargs):
        result = real_resolve(*args, **kwargs)
        shutil.rmtree(state_file.parent)
        return result

    monkeypatch.setattr(orchestrator, "_resolve_pd_lgd_inputs", resolve_then_remove_the_folder)
    client = MockClient([])

    with pytest.raises(StateError, match="today's review was removed"):
        run_pipeline("Example Co", "Term Loan", None, None, "corporate_credit", new_review=True, client=client)

    assert client.call_count == 0
    assert not list((project_root / "deals").rglob("state.json"))



def test_the_headless_path_computes_fcf_after_working_capital_from_the_prior_period(project_root):
    """Issue #597: the headless path gives the same figures as the slash-command path --
    a forward-only --financials call records FY+1's fcf_after_working_capital and
    cash_flow_dscr from the prior period already on file, not as None."""
    from spreading_check import compute

    compute("Acme Corp", "Fleet Loan", multi_period_financials={
        "FY-1": {"revenue": 1000, "cost_of_sales": 600, "admin_expenses": 200,
                 "trade_debtors": 100, "stock": 50, "trade_creditors": 40,
                 "interest_paid": 20, "scheduled_principal": 30},
        "FY-Current": {"revenue": 1100, "cost_of_sales": 650, "admin_expenses": 210,
                       "trade_debtors": 150, "stock": 60, "trade_creditors": 45,
                       "interest_paid": 20, "scheduled_principal": 30},
    })
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 multi_period_financials={"FY+1": {"revenue": 1200, "cost_of_sales": 650,
                                                   "admin_expenses": 210, "trade_debtors": 200,
                                                   "stock": 60, "trade_creditors": 45,
                                                   "interest_paid": 20, "scheduled_principal": 30}},
                 client=MockClient([_compliant_draft(), _approved_json()]))
    state = read_state("Acme Corp", "Fleet Loan")
    assert state["financials"]["FY+1"]["fcf_after_working_capital"] == 270
    assert state["ratios"]["FY+1"]["cash_flow_dscr"] == pytest.approx(5.8)


def test_unknown_raw_line_item_names_are_refused_before_any_model_call(project_root):
    """Rule: R-SPREAD-008

    Issue #596: an unknown raw line-item name in the incoming payload is refused in
    run_pipeline()'s input validation, before any model call, and nothing is written
    to state.json.
    """
    from numeric_validation import FinancialInputError

    client = MockClient([])
    with pytest.raises(FinancialInputError, match="cost_of_goods_sold"):
        run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                     multi_period_financials={
                         "FY-Current": {"revenue": 1000, "cost_of_goods_sold": 600,
                                        "admin_expense": 200, "interest": 50}},
                     client=client)
    assert not client.calls   # no model call was made
    assert read_state("Acme Corp", "Fleet Loan") is None


def test_a_stress_only_run_names_an_unknown_stored_raw_name_and_still_computes(project_root, capsys):
    """Issue #596 (PX624-101 / CG624-2): the stored lines are re-evaluated, so the unknown name is warned about."""
    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 multi_period_financials={"FY+1": dict(FORWARD_PERIOD_BASE)},
                 stress_assumptions=STRESS_ASSUMPTIONS, client=MockClient([_compliant_draft(), _approved_json()]))
    path = next((project_root / "deals" / "Acme Corp").glob("Fleet Loan_*/state.json"))
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["multi_period_financials"]["FY+1"]["cost_of_goods_sold"] = 400
    path.write_text(json.dumps(stored), encoding="utf-8")
    capsys.readouterr()

    run_pipeline("Acme Corp", "Fleet Loan", "0.20%", "LGD 3 (15%)", "corporate_credit",
                 stress_assumptions=dict(STRESS_ASSUMPTIONS, revenue_haircut_pct=20),
                 client=MockClient([_compliant_draft("# Draft v2"), _approved_json()]))

    err = capsys.readouterr().err
    assert err.count("cost_of_goods_sold") == 1 and "FY+1" in err
    assert read_state("Acme Corp", "Fleet Loan")["downside_case"]["ratios"]["FY+1"]["dscr"] is not None


def test_a_deal_that_vanishes_between_the_recorded_input_read_and_the_existence_check_is_not_recreated(
        project_root, monkeypatch):
    """CG623-15: the existence snapshot is taken before the recorded PD/LGD are read, so a resume with both scores
    given still refuses when the review disappears right after that read."""
    import shutil
    import orchestrator

    write_state("Example Co", "Term Loan", inputs={"pd": "4.50%", "lgd": "LGD 6 (45%)", "experian_score": 41},
                prior_review_date="2025-01-01")
    state_file = next((project_root / "deals").rglob("state.json"))
    real_resolve = orchestrator._resolve_pd_lgd_inputs

    def resolve_then_delete(*args, **kwargs):
        result = real_resolve(*args, **kwargs)
        shutil.rmtree(state_file.parent)
        return result

    monkeypatch.setattr(orchestrator, "_resolve_pd_lgd_inputs", resolve_then_delete)

    with pytest.raises(StateError, match="removed after it was found"):
        run_pipeline("Example Co", "Term Loan", "4.50%", "LGD 6 (45%)", "corporate_credit",
                     client=MockClient([_compliant_draft(), _approved_json()]))

    monkeypatch.undo()
    assert not state_file.parent.exists()
