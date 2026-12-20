import hashlib
import json
import os
import sys
import argparse
from collections.abc import Mapping
from typing import Any

from deal_export import export_deal
from draft_lint import TemplateContentError, lint_draft
from policy_checks import (
    FENCED_JSON_RE,
    REQUIRED_RISK_TAXONOMY,
    check_draft_compliance,
    collateral_analysis_ground_truth,
    compute_collateral_cover_pct as _compute_collateral_cover_pct,
    ground_truth_figures as _ground_truth_figures,
    normalize_category as _normalize_category,
    parse_underwriter_output,
    values_match as _values_match,
    check_reported_figures as _check_reported_figures,
)
from collateral_check import (
    CollateralInputError,
    calculate_collateral_analysis,
    collateral_projection,
    stored_analysis_is_current,
)
from policy_engine import evaluate_deal_policy
from covenant_basis import resolve_covenant_views
from numeric_validation import (
    FinancialInputError,
    MalformedCollateralInputError,
    StressAssumptionsError,
    refuse_unknown_raw_line_items,
    validate_collateral_inputs,
    validate_finite_numbers,
    validate_period_keys,
    validate_period_objects,
    validate_raw_line_items,
    validate_stress_assumptions,
    warn_unknown_raw_line_items,
)
from spreading_builder import (
    FIELD_LABELS, FORWARD_PERIOD_KEYS, PERIOD_KEYS, evaluate_downside_case, evaluate_financial_model,
)
from spreading_check import plan_fields, prior_periods_to_ignore
from state_manager import (
    DEALS_DIR,
    InputsChangedError,
    sanitize_path_component,
    StateError,
    state_path,
    validate_state,
    write_state,
    append_review_trail,
    read_state,
    state_path,
    resolve_date_str,
    find_deal,
    start_review,
)
from template_resolver import cam_template_path
from textio import read_text
from response_utils import EmptyModelResponseError, ModelResponseTruncatedError, require_complete_text

def _load_settings():
    """Read settings; the resolver warns on retired temperature keys and ignores them.

    Falls back to {} if the file is missing or malformed rather than raising here;
    _resolve_maker_checker_config() decides whether the result is fatal (a missing
    maker_model is). Only maker_model/checker_model affect orchestrator routing.
    Legacy maker_temperature/checker_temperature entries are unsupported and are
    warned about then ignored. max_tokens, default_currency, output_directory,
    template_directory and spreading_template_directory are also inert (issue #108). See CLAUDE.md's "What config/settings.json actually controls"
    and docs/configuration.md for the supported settings contract.
    """
    try:
        with open("config/settings.json", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _resolve_maker_checker_config():
    """Resolve independent Maker and Checker model identifiers.

    The Maker and Checker may use distinct configured models. Sampling
    temperature overrides are deliberately unsupported because the shipped
    model configuration rejects non-default sampling parameters. Older fork
    settings may still contain maker_temperature/checker_temperature; these
    are never sent to the API, and a warning makes the ignored setting visible.

    Reads config/settings.json fresh on every call. A missing maker_model is
    fatal rather than silently selecting an untracked default (issue #34).
    """
    settings = _load_settings()
    maker_model = settings.get("maker_model")
    if not maker_model:
        raise RuntimeError(
            "config/settings.json is missing 'maker_model' (the file may also be "
            "missing or malformed). This framework requires an explicit maker_model "
            "-- see CLAUDE.md's Execution scripts section -- rather than silently "
            "drafting a deal on an unconfigured default model."
        )

    checker_model = settings.get("checker_model") or maker_model
    ignored_temperature_keys = [
        key for key in ("maker_temperature", "checker_temperature") if key in settings
    ]
    if ignored_temperature_keys:
        details = []
        if "maker_temperature" in ignored_temperature_keys:
            details.append(f"maker_temperature for maker_model={maker_model!r}")
        if "checker_temperature" in ignored_temperature_keys:
            details.append(f"checker_temperature for checker_model={checker_model!r}")
        print(
            "warning: unsupported sampling setting(s) in config/settings.json are ignored: "
            + ", ".join(details)
            + "; the configured models' API-default sampling behaviour will be used.",
            file=sys.stderr,
        )

    return {
        "maker_model": maker_model,
        "checker_model": checker_model,
    }


MAX_REVIEW_ITERATIONS = 3

# The state.json keys run_pipeline() reads from an existing deal (validated up front, before any model call: a
# wrongly-typed one is a StateShapeError naming the key, shown by the CLI as one `error:` line).
STATE_KEYS_READ = ("steps_completed", "financials", "ratios", "financials_source", "collateral", "collateral_analysis",
                   "multi_period_financials", "stress_assumptions", "downside_case", "covenants",
                   "security_package", "guarantees", "review_trail",   # review_trail: append_review_trail() reads it
                   "credit_aggregation", "analyst_supplied_financials", "inputs")


def _completion_kwargs(model):
    """Return supported request kwargs without sampling overrides.

    The configured model families use the provider's default sampling behaviour;
    legacy temperature config is warned about and ignored during resolution.
    """
    return {"model": model}


def _content_hash(text):
    """Short, stable fingerprint of a prompt file's content at the moment
    it was used to draft/audit a deal -- see model_provenance below."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:12]


def _meaningful_stress(assumptions):
    """The stress assumptions that actually shock anything: an unset (null) or zero value is no shock, so a set that
    only adds zeros is the same set. Anything else is kept exactly, so a malformed value never compares equal."""
    if not isinstance(assumptions, dict):
        return {}
    return {key: value for key, value in assumptions.items()
            if value is not None and not (isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0)}


class MissingCredentialsError(Exception):
    """No usable Anthropic authentication was found, so the pipeline cannot call the API (issue #187)."""


MISSING_CREDENTIALS_MESSAGE = (
    "no Anthropic credentials were found; the headless pipeline calls the Anthropic API directly. Set "
    "ANTHROPIC_API_KEY in the environment of this process (the SDK also accepts ANTHROPIC_AUTH_TOKEN or a configured "
    "credentials profile), or use the slash commands, which need no key. See docs/configuration.md#credentials."
)


def _has_credentials(client):
    """True if `client` would send an authentication header or has a credentials provider. This mirrors the SDK's own
    pre-request check (an `X-Api-Key` or `Authorization` header, or a credentials provider that supplies one later) using
    its public attributes, so every method the SDK supports -- a key, a token, a profile, a header set through
    ANTHROPIC_CUSTOM_HEADERS -- counts, and the check is made without a request."""
    if getattr(client, "custom_auth", None) is not None:
        return True
    headers = {str(name).lower(): value for name, value in client.default_headers.items()}
    return any(isinstance(headers.get(name), str) and headers[name].strip() for name in ("x-api-key", "authorization"))


def _default_client():
    from anthropic import Anthropic

    # `or None`: an empty ANTHROPIC_API_KEY is "not set", so the SDK may still use a token or profile.
    client = Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY") or None)
    if not _has_credentials(client):
        raise MissingCredentialsError(MISSING_CREDENTIALS_MESSAGE)
    return client


def _load_json_file(path):
    if not path:
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _load_supplied_json_file(path, flag):
    """Load a file the caller named with `flag`, refusing JSON null (CG563-2).

    run_pipeline() reads None as "not supplied" and keeps what is recorded, so a file holding `null` would silently
    behave like an omitted flag. A supplied file must hold a value; the flag is omitted to keep the record.
    """
    data = _load_json_file(path)
    if path and data is None:
        raise ValueError(f"{flag} file {path} holds JSON null; supply a value or omit the flag")
    return data


def _load_multi_period_financials(financials_path, spread_path):
    """--spread takes precedence over --financials when both are given."""
    spread_data = _load_json_file(spread_path)
    if spread_data is not None:
        return spread_data
    return _load_json_file(financials_path)


def _add_step(steps, step):
    """Append `step` to `steps` if it isn't already there -- steps_completed
    must only ever grow, matching the slash commands' own "Append X to
    steps_completed if it isn't already there" convention."""
    return steps if step in steps else steps + [step]


def parse_verdict(response_text):
    """Extract the Risk Reviewer's fenced ```json {"verdict": ..., "notes": ...}```
    block from its response.

    risk_reviewer_agent.md asks for this block "at the very end", but the
    same prompt also hands the reviewer several other ```json blocks (the
    grounding context's financials/ratios/collateral/policy data -- see
    _build_grounding_context()) that it may legitimately quote back while
    explaining a discrepancy. Scanning matches in reverse order and taking
    the last one that actually carries a recognized verdict key -- rather
    than just the first fenced block in the response -- avoids mistaking an
    echoed input block for the real verdict.

    Returns (verdict, notes) with verdict normalized to exactly "APPROVED" or
    "REJECTED". Falls back to ("REJECTED", response_text) if no block carries
    a recognized verdict at all -- an unparseable review must never be
    silently treated as an approval.
    """
    response_text = response_text or ""
    for match in reversed(list(FENCED_JSON_RE.finditer(response_text))):
        try:
            payload = json.loads(match.group(1))
        except (json.JSONDecodeError, AttributeError, TypeError) as e:
            print(f"[parse_verdict] Skipping unparseable fenced JSON block: {e}", file=sys.stderr)
            continue
        verdict = str(payload.get("verdict", "")).strip().upper()
        if verdict in ("APPROVED", "REJECTED"):
            return verdict, payload.get("notes")
    return "REJECTED", response_text


def _apply_deterministic_policy_checks(verdict, notes, draft_text, policy_state: Mapping[str, Any], ground_truth_figures,
                                        financials_source=None, credit_policy_present=None, deal_type=None):
    """Code-enforced overlay on top of the Risk Reviewer's own (qualitative)
    verdict: covenant/security/CP/taxonomy/narrative-accuracy/analyst-
    supplied-disclosure/credit-policy-consideration compliance is checked
    exactly, every time (via policy_checks.check_draft_compliance(), also
    usable from the /assemble and /review slash commands' own Bash-invoked
    checks via scripts/policy_check.py), and can only ever move a verdict
    from APPROVED to REJECTED -- never the reverse.

    Every reason found here is folded into the same `notes` string
    append_review_trail() already records an LLM-originated rejection
    under (never a separate/parallel field), so a code-enforced rejection
    re-prompts the Underwriter through the exact same revision path as a
    Reviewer-originated one.
    """
    lint_options = {"deal_type": deal_type} if deal_type is not None else {}
    reasons = check_draft_compliance(draft_text, policy_state, ground_truth_figures,
                                      financials_source=financials_source,
                                      credit_policy_present=credit_policy_present,
                                      **lint_options)

    if not reasons:
        return verdict, notes

    combined_notes = "\n".join(([str(notes)] if notes else []) + reasons)
    return "REJECTED", combined_notes


def _xml_block(tag, content):
    """Wrap `content` in an XML-style tag pair rather than a Markdown
    triple-backtick fence -- Anthropic's own recommended pattern for
    demarcating a section of a Claude prompt (see
    _build_grounding_context() below, this module's only place raw/
    analyst-writable content is embedded into either agent's prompt).

    A fixed ``` fence breaks if the embedded content itself contains a
    ``` sequence -- a real risk once free text an analyst typed (a
    persisted convention note, a credit-policy interpretation correction,
    a deal learning) started flowing through here, not just vetted
    calibrated documents or json.dumps() output (see issue #91). Tags
    narrow, but don't eliminate, this class of risk -- a deliberately
    crafted `</tag>` sequence in the same content could still break out --
    but that residual risk matches this framework's existing trust model,
    which already treats analyst-supplied input as trusted, not
    adversarial (the same assumption every other Guideline already makes
    about analyst-provided figures, sources, and narrative content).
    """
    return f"<{tag}>\n{content}\n</{tag}>"


def _collateral_analysis_section(collateral_analysis, has_collateral):
    """What the model is told about the stored calculator results (issue #575).

    The policy check compares a draft's `collateral_<asset_id>_<metric>` figures with the stored analysis, so the
    Maker (who must declare them) and the Checker (who audits them) have to see the same figures. They are rendered
    from policy_checks.collateral_analysis_ground_truth(), the dictionary the check uses, so the two cannot drift.
    A stale, malformed or missing analysis shows no figure at all (`None` is absent; any other recorded object that
    is not current is stale, empty or not); a deal with no collateral, or a current analysis of no assets, gets no
    section.
    """
    if collateral_analysis is not None and stored_analysis_is_current(collateral_analysis):
        if not collateral_analysis["assets"]:
            return []  # a valid analysis of no assets: nothing to cite, and no collateral to explain
        figures = collateral_analysis_ground_truth(collateral_analysis)
        return [
            "\nCollateral calculator results (from state.json -- the deterministic /collateral check; cite any "
            "per-asset or deal-level LGD collateral figure in your structured output's `reported_figures` under "
            "exactly these keys, unrounded, and omit a key that is not listed, because that metric is unavailable. "
            "For these keys this instruction and the keys listed here take precedence over any other instruction to "
            "omit per-asset collateral metrics from `reported_figures`):",
            _xml_block("collateral_analysis_figures", json.dumps(figures, indent=2)),
        ]
    if collateral_analysis is not None:
        return [
            "\nCollateral calculator results: the recorded analysis is stale or fails its integrity check. "
            "Do not cite any per-asset collateral figure; rerun /collateral first."
        ]
    if has_collateral:
        return [
            "\nCollateral calculator results: none recorded. The collateral rows above are a legacy summary, "
            "not calculator-certified per-asset results. Do not cite any per-asset collateral figure."
        ]
    return []


def _build_grounding_context(company, proposal, pd_score, lgd_score, model_data,
                              collateral_data, policy_state: Mapping[str, Any] | None = None, downside_case=None,
                              financials_source=None, credit_policy=None,
                              financials_source_note=None, credit_policy_notes=None,
                              company_learnings=None, enterprise_learnings=None, collateral_analysis=None):
    """The only place raw financials/ratios/collateral/policy data are
    injected into either agent's prompt -- both the Maker (draft + revision
    calls) and the Checker (audit call) receive exactly this block, so the
    Checker is auditing the draft against the same ground truth the Maker
    was given, not just against the draft's own internal consistency.

    `model_data`'s financials/ratios include forward periods ("FY+1"-
    "FY+3") exactly like historical ones when the deal has them -- this is
    the base case. `downside_case` (if given) is the separate, explicitly
    stressed version of those same forward periods (see
    spreading_builder.evaluate_downside_case()) -- never mixed into the
    base-case financials/ratios above, so the Underwriter can never
    mistake one for the other.

    `financials_source` mirrors state.json's own field of the same name.
    Unlike the slash-command interface, where agents/underwriter_agent.md's
    Guideline 9 can just say "check state.json's financials_source field"
    because the model reads that file directly, this headless pipeline
    never hands state.json itself to the model -- only this prompt. So when
    it's `"analyst-supplied"`, that fact is spelled out explicitly below;
    without this, the Underwriter/Risk Reviewer running headless would have
    no way to know the caveat Guideline 9 requires is even needed.

    `credit_policy` (if given) is this fork's own calibrated institutional
    credit policy -- see /calibrate-policy and config/credit_policy.md. It's
    a fork-wide fact, not deal-specific, so unlike `financials_source` it's
    never persisted to state.json; the caller just reads the file fresh
    (mirroring config/style_guide.md's own read pattern) and passes its
    text straight through here. Deliberately appended into this SHARED
    parts list -- not a Maker-only interpolation like style_guide/
    template_section -- so both the Underwriter (advisory, Guideline 10)
    and the Risk Reviewer (mandatory, Audit Checklist item 4) receive it
    automatically from the one grounding_context object both already reuse,
    with no separate Checker-specific injection point needed.

    `financials_source_note` (issue #58) is a persisted, analyst-confirmed
    description of *what* convention made this deal analyst-supplied (e.g.
    "Depreciation embedded in Cost of Goods Sold") -- see scripts/
    conventions.py and /spread's "Check for a persisted convention" step.
    Unlike `credit_policy`, this genuinely is deal-scoped state (it's
    resolved once per deal at /spread time and copied into that deal's own
    state.json as `financials_source_note`, exactly like `financials_source`
    itself), not a fresh fork-wide file read on every call -- the headless
    pipeline can inherit it from `existing_state` even though it can never
    originate analyst-supplied mode on its own (see run_pipeline()'s own
    financials_source resolution). Only meaningful when `financials_source`
    is `"analyst-supplied"`; ignored otherwise.

    `credit_policy_notes` (issue #58) is this fork's own accumulated,
    analyst-confirmed corrections to how specific `config/credit_policy.md`
    clauses have been interpreted -- see /review's "Persisting a
    policy-interpretation correction" step. Fork-wide, not deal-specific,
    exactly like `credit_policy` itself -- same read-fresh-every-call
    pattern, same shared-parts-list placement so both agents receive it
    with no separate Checker-specific injection point needed.

    `company_learnings`/`enterprise_learnings` (issue #86) are persisted,
    analyst-confirmed takeaways from past deals -- see /assemble's "Surface
    end-of-deal learnings" step, deals/<Company>/_learnings.md (borrower-
    specific) and config/deal_learnings.md (enterprise-wide). Purely
    advisory grounding text for the Underwriter (Guideline 11); the Risk
    Reviewer has no checklist item referencing this section, so it's
    harmlessly inert there -- included via the same shared parts list only
    because that's this module's one existing injection point, not because
    the Checker is meant to act on it.

    `collateral_analysis` (issue #575) is the stored calculator analysis. While
    it is current, the per-asset figures the policy check compares a draft with
    are shown to both models under their exact keys; a stale or missing one is
    named as such and shows no figure (see _collateral_analysis_section()).
    """
    parts = [
        f"\nCompany: {company}",
        f"Proposal: {proposal}",
        f"PD: {pd_score}",
        f"LGD: {lgd_score}",
    ]
    if financials_source == "analyst-supplied":
        parts.append(
            "\nThis deal's financials_source is \"analyst-supplied\": the figures/ratios below "
            "were recorded exactly as the analyst provided them from their own institution's "
            "spreading template, not independently recomputed by this framework from raw line "
            "items. Per Guideline 9, the Financial Analysis section must carry an explicit, "
            "visible caveat disclosing this, and your structured output must set "
            "financials_source_disclosed: true once you have -- a code-enforced check rejects "
            "the draft otherwise."
            + (f" The confirmed convention: {financials_source_note}. Cite this verbatim in "
               "your caveat." if financials_source_note else "")
        )
    if credit_policy:
        parts.append(
            "\nInstitutional Credit Policy (this fork's own calibrated lending "
            "criteria, required mitigants, structuring norms, and risk appetite "
            "boundaries -- see /calibrate-policy). Underwriter: draft with this in "
            "mind per Guideline 10 and set credit_policy_considered: true in your "
            "structured output once you have. Risk Reviewer: independently verify "
            "the draft against this per Audit Checklist item 4 and flag any "
            "violation as a REJECTED-worthy finding, regardless of what the "
            "Underwriter declared:"
        )
        parts.append(_xml_block("institutional_credit_policy", credit_policy))
    if credit_policy_notes:
        parts.append(
            "\nCredit Policy Interpretation Notes (analyst-confirmed corrections to how "
            "specific policy clauses have been interpreted in past deals -- see /review. "
            "Apply these interpretations rather than re-flagging an already-resolved point; "
            "never extend a note beyond what it explicitly covers):"
        )
        parts.append(_xml_block("credit_policy_interpretation_notes", credit_policy_notes))
    if company_learnings or enterprise_learnings:
        parts.append(
            "\nDeal Learnings (analyst-confirmed takeaways from past deals -- see /assemble. "
            "Purely advisory background for your drafting, never a substitute for grounding a "
            "claim in this deal's own sources):"
        )
        if enterprise_learnings:
            parts.append("Enterprise-wide:")
            parts.append(_xml_block("enterprise_deal_learnings", enterprise_learnings))
        if company_learnings:
            parts.append(f"Borrower-specific ({company}):")
            parts.append(_xml_block("borrower_deal_learnings", company_learnings))
    parts += [
        "\nGrounded multi-period financials -- historical and forward-year "
        "base case alike (from state.json -- the only source of truth for "
        "these figures; never invent, extrapolate, or adjust them):",
        _xml_block("financials", json.dumps(model_data.get('financials', {}), indent=2)),
        "\nProgrammatically calculated ratios, base case, every period "
        "supplied (from state.json -- re-verify the draft's stated figures "
        "against these; never recompute independently):",
        _xml_block("ratios", json.dumps(model_data.get('ratios', {}), indent=2)),
    ]
    if collateral_data:
        parts.append("\nCollateral / exposure data (from state.json):")
        parts.append(_xml_block("collateral", json.dumps(collateral_data, indent=2)))
    parts.extend(_collateral_analysis_section(collateral_analysis, bool(collateral_data)))
    if downside_case and (downside_case.get("financials") or downside_case.get("ratios")):
        parts.append(
            "\nDownside (stressed) forward-year financials and ratios (from "
            "state.json -- already computed by applying this deal's "
            "stress_assumptions to the base case above; synthesize these in "
            "your Projections & Sensitivities section, never recompute or "
            "invent a stress impact yourself. Cite any of these figures in "
            "your structured output's `reported_figures` under "
            "`{metric}_{period}_downside` keys, e.g. \"dscr_FY+2_downside\"):"
        )
        parts.append(_xml_block("downside_case", json.dumps(downside_case, indent=2)))
    if policy_state:
        parts.append(
            "\nRequired Conditions Precedent (from policy_state -- render each one's "
            "`text` as prose in the CAM's Conditions Precedent section, and report "
            "inclusion in your structured output by `cp_id` only; a code-level check "
            "rejects the draft if any required cp_id is missing):"
        )
        parts.append(
            _xml_block(
                "required_conditions_precedent",
                json.dumps(policy_state.get('required_conditions_precedent', []), indent=2),
            )
        )
        if policy_state.get("required_conditions_subsequent"):
            parts.append(
                "\nRequired Conditions Subsequent (from policy_state -- post-drawdown, "
                "ongoing monitoring obligations, as opposed to the pre-drawdown Conditions "
                "Precedent above; render each one's `text` as prose in the CAM's Conditions "
                "Precedent & Subsequent section, and report inclusion in your structured "
                "output by `cs_id` only; a code-level check rejects the draft if any "
                "required cs_id is missing):"
            )
            parts.append(
                _xml_block(
                    "required_conditions_subsequent",
                    json.dumps(policy_state['required_conditions_subsequent'], indent=2),
                )
            )
        parts.append(
            "\nCovenant compliance results (from policy_state -- already computed; "
            "narrate the headroom or breach in your commentary, do not recompute):"
        )
        parts.append(
            _xml_block("covenant_results", json.dumps(policy_state.get('covenant_results', []), indent=2))
        )
        if policy_state.get("security_gaps"):
            parts.append("\nSecurity/collateral gaps identified (from policy_state):")
            parts.append(_xml_block("security_gaps", json.dumps(policy_state['security_gaps'], indent=2)))
        if policy_state.get("downside_covenant_breaches"):
            parts.append(
                "\nDownside covenant breaches under stress (from policy_state -- a "
                "covenant that PASSes in the base case but FAILs in the downside "
                "case for a given year. This does not force rejection on its own, "
                "but every breach_id below must be named, with its year/metric/"
                "shortfall and a proposed structural mitigant, in your Projections "
                "& Sensitivities section, and included in your structured output's "
                "`downside_breaches_acknowledged` -- a code-level check rejects the "
                "draft if any breach_id here is left undisclosed):"
            )
            parts.append(
                _xml_block(
                    "downside_covenant_breaches",
                    json.dumps(policy_state['downside_covenant_breaches'], indent=2),
                )
            )
        # Forward-year base-case results that are not PASS (issue #176). The full list stays in policy_state; the
        # model only gets the entries that need telling. Data only: nothing here is checked by code.
        forward_exceptions = [r for r in policy_state.get("forward_covenant_results") or []
                              if r.get("status") != "PASS"]
        if forward_exceptions:
            parts.append("\nForward-year covenant results that are not PASS (from policy_state, base case):")
            parts.append(_xml_block("forward_covenant_results", json.dumps(forward_exceptions, indent=2)))
    return "\n".join(parts)


class RiskInputsError(ValueError):
    """PD or LGD is unavailable, or an explicit PD/LGD flag was blank (issue #599)."""


def _risk_input_unavailable(value: Any) -> bool:
    """True for None and for a blank or whitespace-only string; any other value is a judgement to keep."""
    return value is None or (isinstance(value, str) and not value.strip())


def _resolve_pd_lgd_inputs(
    company: str,
    proposal: str,
    pd_override: Any | None = None,
    lgd_override: Any | None = None,
    new_review: bool = False,
    date_str: str | None = None,
) -> tuple[Any, Any]:
    """Resolve explicit risk-input overrides or the selected deal's recorded values.

    An omitted flag falls back only to its matching key in the selected deal's
    inputs object. No synthetic defaults are invented. Missing inputs stop the
    headless command before it can create a review folder, write state or call
    a model. A blank or whitespace-only recorded value counts as missing, and a
    blank explicit flag (for example an unset CI variable) is refused rather than
    silently replaced by a recorded value. Other values pass through unchanged;
    format validation remains outside this function because PD and LGD are
    human-owned judgements. `date_str` lets the caller reuse the dated state it
    already selected, so the values and the state they are saved into always
    come from the same record.
    """
    for flag, override in (("--pd", pd_override), ("--lgd", lgd_override)):
        if override is not None and _risk_input_unavailable(override):
            raise RiskInputsError(f"{flag} is blank; supply a value or omit the flag; nothing was written.")
    if date_str is None:
        date_str = resolve_date_str(company, proposal, new_review=new_review)
    existing_state = read_state(company, proposal, date_str=date_str, keys=("inputs",)) or {}
    recorded_inputs = existing_state.get("inputs")
    if not isinstance(recorded_inputs, Mapping):
        recorded_inputs = {}

    pd_score = pd_override if pd_override is not None else recorded_inputs.get("pd")
    lgd_score = lgd_override if lgd_override is not None else recorded_inputs.get("lgd")
    missing = [
        label for label, value in (("PD", pd_score), ("LGD", lgd_score))
        if _risk_input_unavailable(value)
    ]
    if missing:
        raise RiskInputsError(
            "no recorded or supplied PD/LGD inputs "
            f"(missing: {', '.join(missing)}); nothing was written."
        )
    return pd_score, lgd_score


def run_pipeline(company, proposal, pd_score, lgd_score, deal_type,
                  multi_period_financials=None, collateral_data=None, stress_assumptions=None,
                  client=None, max_iterations=MAX_REVIEW_ITERATIONS, new_review=False):
    validate_period_objects(multi_period_financials, path="financial inputs")
    validate_period_keys(multi_period_financials, PERIOD_KEYS, path="financial inputs")
    # Issue #596: refuse an unknown raw line-item name before any model call, naming the period
    # and the key and suggesting the nearest valid name; no metadata keys are allowed (maintainer
    # decision, option A).
    refuse_unknown_raw_line_items(multi_period_financials, FIELD_LABELS, path="financial inputs")
    validate_raw_line_items(multi_period_financials, FIELD_LABELS, path="financial inputs")
    validate_finite_numbers(multi_period_financials, path="financial inputs")
    validate_finite_numbers(stress_assumptions, path="stress assumptions")
    validate_stress_assumptions(stress_assumptions)
    validate_finite_numbers(collateral_data, path="collateral")
    # --collateral takes either the calculator payload (an object with assets and mitigants: the same
    # calculation, validation and stored analysis as the interactive /collateral route) or the legacy flat list
    # (recorded as the projection only; issue #266, option C). The calculator is pure and has no anthropic import.
    collateral_analysis_in = None
    if isinstance(collateral_data, dict):
        try:
            collateral_analysis_in = calculate_collateral_analysis(collateral_data)
        except CollateralInputError as exc:
            raise MalformedCollateralInputError(str(exc)) from None
        collateral_data = collateral_projection(collateral_analysis_in)
    else:
        validate_collateral_inputs(collateral_data)

    # Load the targeted deal before credential or prompt loading so a refused
    # financial-basis transition has a deterministic one-line error even when
    # no headless API credentials are configured.
    # Resolved once and threaded through all state operations below so this
    # run always targets one dated folder.
    try:
        lookup = find_deal(company, proposal)
    except OSError:
        # The near-miss advisory is best effort: if the company folder cannot be listed, the
        # run continues exactly as it did before the lookup existed.
        lookup = {"record_found": True, "near_misses": []}
    near_match_note = None
    if not lookup["record_found"] and lookup["near_misses"]:
        suggestions = ", ".join(
            f"{item['proposal']!r} ({item['date']})" for item in lookup["near_misses"]
        )
        near_match_note = (
            f"no saved deal record for {proposal!r} under {company!r}; normalized near match(es): {suggestions}"
        )
    date_str = resolve_date_str(company, proposal, new_review=new_review)
    # Resolve PD and LGD once, from the same dated state this run will save into, before any write or model call.
    # Only the flags actually given are written back; a fallback read from the record is checked, not rewritten.
    explicit_risk_inputs = {
        key: value for key, value in (("pd", pd_score), ("lgd", lgd_score)) if value is not None
    }
    new_state_file = state_path(company, proposal, date_str=date_str)
    # The existence snapshot is taken BEFORE the recorded PD/LGD are read, so a review that disappears right after that
    # read (the gap the later check cannot see) is still required at the first checkpoint (CG623-15).
    state_exists = os.path.isfile(new_state_file)
    try:
        pd_score, lgd_score = _resolve_pd_lgd_inputs(
            company, proposal, pd_score, lgd_score, new_review=new_review, date_str=date_str,
        )
    except RiskInputsError as exc:
        if near_match_note:
            raise RiskInputsError(f"{exc} Note: {near_match_note}.") from exc
        raise
    if near_match_note:
        print(f"warning: {near_match_note}. Continuing with current behaviour.", file=sys.stderr)
    resolved_risk_inputs = {"pd": pd_score, "lgd": lgd_score}
    relied_on_risk_inputs = {k: v for k, v in resolved_risk_inputs.items() if k not in explicit_risk_inputs}
    # The snapshot above decides the start and the guard; this second look only gives the earlier, clearer refusal when
    # a review whose fallback scores were relied on has gone (PX623-114 / CG623-11).
    if new_review and relied_on_risk_inputs and not os.path.isfile(new_state_file):
        # The scores were read from today's existing review, which has since vanished: never start a new empty record
        # on top of a fallback that was relied on (PX623-113 / CG623-10).
        raise InputsChangedError(
            "today's review was removed after its recorded PD/LGD were read; nothing was written. Rerun the command.")
    company_dir = os.path.dirname(os.path.dirname(new_state_file))
    if new_review and os.path.isdir(company_dir) and not state_exists:
        # Start a new annual review through the shared state-manager primitive.
        # If today's state already exists, this is a rerun after failure: resume it
        # without reselecting or changing its existing prior_review_date.
        # A company with no deal folder keeps today's behaviour (maintainer decision on #203, 2026-10-21):
        # a headless company name is typed deliberately, so there is nothing to link and nothing is refused;
        # the near-miss warning above still applies.
        started = start_review(company, proposal, date_str=date_str)
        state_exists = True   # this run created it, so every later write must still find it (CG623-14)
        prior_review_date = started["prior_review_date"]
        if prior_review_date is None:
            print(
                f"[INFO] New review for {company!r} / {proposal!r} dated {date_str} "
                "started unlinked (no eligible earlier review was found).",
                file=sys.stderr,
            )
        else:
            print(
                f"[INFO] New review for {company!r} / {proposal!r} dated {date_str} "
                f"linked to prior review dated {prior_review_date}.",
                file=sys.stderr,
            )
    existing_state = read_state(company, proposal, date_str=date_str, keys=STATE_KEYS_READ) or {}
    # The policy engine reads a recorded group_basis as "these figures are the consolidated group's"; a malformed or
    # inconsistent record must stop the run here, as it does in policy_check and the exporter, not be believed.
    validate_state(existing_state, keys=("group_basis", "credit_aggregation"),
                   path=state_path(company, proposal, date_str=date_str))
    steps_completed = list(existing_state.get("steps_completed") or [])

    if multi_period_financials and existing_state.get("financials_source") == "analyst-supplied":
        historical_inputs = sorted(
            period for period in multi_period_financials if period not in FORWARD_PERIOD_KEYS
        )
        if historical_inputs:
            raise StateError(
                "refused: this deal is analyst-supplied, so --financials/--spread may not supply historical "
                f"periods ({', '.join(historical_inputs)}); record historical figures with /spread's "
                "analyst-supplied mode; nothing was written."
            )

        raise StateError(
            "refused: a headless run cannot recompute or reset an analyst-supplied deal, even "
            "for forward-year-only input; use /spread's analyst-supplied mode to record financial "
            "figures; nothing was written."
        )

    client = client or _default_client()

    # Shipped, repository-owned prompts: strict UTF-8, a decode error fails loudly
    # (issue #137). The user-owned files below also accept legacy cp1252 -- with
    # a warning -- since calibrate.py used to write config/style_guide.md that way.
    maker_prompt = read_text("agents/underwriter_agent.md")
    checker_prompt = read_text("agents/risk_reviewer_agent.md")

    maker_checker_config = _resolve_maker_checker_config()

    # Which model and which exact version of each prompt actually produced
    # this deal's draft/audit -- state.json records schema_version already,
    # but not this. If either the model or a prompt file changes later, a
    # historical deal otherwise has no way to identify what generated it (a
    # model-risk-management gap: SR 11-7 / PRA SS1/23-style expectations).
    model_provenance = {
        "maker_model": maker_checker_config["maker_model"],
        "checker_model": maker_checker_config["checker_model"],
        "underwriter_prompt_hash": _content_hash(maker_prompt),
        "risk_reviewer_prompt_hash": _content_hash(checker_prompt),
    }

    style_guide = ""
    if os.path.exists("config/style_guide.md"):
        style_guide = read_text("config/style_guide.md", legacy_fallback=True)

    # Fork-wide fact, not deal-specific state.json data -- see
    # _build_grounding_context()'s own docstring for why this is derived
    # fresh here rather than threaded through write_state().
    credit_policy_present = os.path.exists("config/credit_policy.md")
    credit_policy = ""
    if credit_policy_present:
        credit_policy = read_text("config/credit_policy.md", legacy_fallback=True)

    credit_policy_notes = ""
    if os.path.exists("config/credit_policy_notes.md"):
        credit_policy_notes = read_text("config/credit_policy_notes.md", legacy_fallback=True)

    enterprise_learnings = ""
    if os.path.exists("config/deal_learnings.md"):
        enterprise_learnings = read_text("config/deal_learnings.md", legacy_fallback=True)

    company_learnings = ""
    company_learnings_path = os.path.join(DEALS_DIR, sanitize_path_component(company, "company"), "_learnings.md")
    if os.path.exists(company_learnings_path):
        company_learnings = read_text(company_learnings_path, legacy_fallback=True)

    # A calibration-derived override under templates/local/cam/ (see
    # scripts/calibrate.py, or the /calibrate slash command) takes
    # precedence over the shipped default under templates/cam/; neither
    # existing means this is a genuinely new type.
    template_path = cam_template_path(deal_type)
    template_section = ""
    if template_path:
        # Shipped (templates/cam/) or calibrate.py/deal_export-written (templates/local/cam/):
        # both are always UTF-8, so strict -- same policy as the prompts above (issue #137).
        template_text = read_text(template_path)
        # Refuse a template the draft lint cannot read now, before any model call, rather than after two of them.
        lint_draft("", document_kind="cam", template_text=template_text)
        template_section = (
            "\nFollow this exact CAM template structure, filling in every "
            f"placeholder with grounded, sourced content:\n{template_text}\n"
        )

    # Never blindly overwrite prior checkpoints; only update supplied data and add steps.

    # An analyst-supplied forecast's downside is the analyst's own scenario (or recorded as unavailable), which this
    # run can neither recompute nor originate. A different stress assumption would be persisted beside a downside
    # case it does not describe, so refuse it here -- before any write or model call -- rather than clear or relabel
    # the analyst's downside to hide the mismatch (issue #124). Repeating the recorded assumptions changes nothing.
    if (not multi_period_financials and existing_state.get("forecast_source") == "analyst-supplied"
            and stress_assumptions):
        recorded = existing_state.get("stress_assumptions")
        offered, held = _meaningful_stress(stress_assumptions), _meaningful_stress(recorded)
        if offered != held:
            changed = sorted(key for key in offered.keys() | held.keys() if offered.get(key) != held.get(key))
            raise StateError(
                f"refused: --stress-assumptions differs from the stress assumptions recorded for this deal "
                f"({', '.join(changed)}), and its forward years are an analyst-supplied forecast "
                f"(forecast_source), whose downside is the analyst's own scenario or recorded as unavailable and "
                f"cannot be recomputed here. Change it by re-running /project's analyst-supplied mode, or omit "
                f"--stress-assumptions; nothing was written.")

    if multi_period_financials:
        # Match the interactive /spread path: merge the supplied period/field deltas
        # into recorded raw data, then recompute only the periods touched this run.
        # A shallow state write would otherwise replace the history that was not
        # repeated in this invocation (issue #246).
        # A fresh framework recomputation supersedes any previously analyst-supplied
        # forecast. Remove those forward periods from the planning input first so
        # plan_fields does not reject the fresh figures as an attempt to overwrite
        # analyst data, and so stale supplied forward years cannot survive a
        # historical-only recomputation when forecast_source is cleared below.
        planning_state = existing_state
        if existing_state.get("forecast_source") == "analyst-supplied":
            planning_state = dict(existing_state)
            planning_state["forecast_source"] = None
            for field in ("multi_period_financials", "financials", "ratios"):
                planning_state[field] = {
                    period: value
                    for period, value in (existing_state.get(field) or {}).items()
                    if period not in FORWARD_PERIOD_KEYS
                }

        planned_fields = plan_fields(
            planning_state, multi_period_financials, update_financials_source=False,
        )
        financials = planned_fields["financials"]
        ratios = planned_fields["ratios"]
        multi_period_financials = planned_fields["multi_period_financials"]
        steps_completed = _add_step(steps_completed, "spread")
        # This call just independently recomputed every ratio from raw line items.
        # An analyst-supplied deal was refused above, so any fresh --financials/--spread
        # run reaching this point is framework-computed and may safely carry that basis.
        financials_source = "framework-computed"
        # Same reasoning -- a stale note from a prior analyst-supplied run
        # must not linger, even though it's currently inert (the caveat
        # trigger below already gates on financials_source itself).
        financials_source_note = ""
        analyst_forecast = False        # a fresh recomputation replaces every figure, forward years included
    else:
        analyst_forecast = existing_state.get("forecast_source") == "analyst-supplied"
        financials = existing_state.get("financials") or {}
        ratios = existing_state.get("ratios") or {}
        financials_source = existing_state.get("financials_source") or "framework-computed"
        # Unlike financials_source itself, this headless pipeline can never
        # *originate* a convention note (see scripts/conventions.py's own
        # docstring -- there's no analyst here to confirm one), but it can
        # legitimately *inherit* one an earlier interactive /spread step
        # already confirmed and checkpointed to this deal's state.json.
        financials_source_note = existing_state.get("financials_source_note") or ""

    if collateral_analysis_in is not None:
        collateral, collateral_analysis = collateral_data, collateral_analysis_in
        collateral_analysis_write = {"collateral_analysis": collateral_analysis_in}
    elif collateral_data is not None:
        # An explicitly supplied legacy list (even an empty one: the analyst removed every asset) replaces the collateral, so a calculator analysis of the old assets must not survive it.
        collateral, collateral_analysis = collateral_data, None
        collateral_analysis_write = {"collateral_analysis": None} if existing_state.get("collateral_analysis") else {}
    else:
        collateral = existing_state.get("collateral") or []
        collateral_analysis = existing_state.get("collateral_analysis")
        collateral_analysis_write = {}

    # Downside (stressed) forward-year case. The raw forward-year base-case
    # financials and the stress_assumptions to apply to them don't have to
    # be re-supplied together on every call -- each independently falls
    # back to whatever this deal already had checkpointed, exactly like
    # `financials`/`ratios` above. This matters because the two are re-run
    # together whenever EITHER changes: recomputing on every call that has
    # both available (fresh or cached) keeps `downside_case` from ever
    # silently drifting out of sync with the `financials`/`ratios` actually
    # in effect this run -- e.g. a revised --financials file recomputes the
    # downside case against the *new* base data even if --stress-assumptions
    # isn't repeated, and a new --stress-assumptions file alone recomputes
    # it against the same cached base data `financials`/`ratios` were
    # already reusing. Historical periods in `multi_period_financials` are
    # never shocked -- see evaluate_downside_case().
    multi_period_financials_for_downside = (
        multi_period_financials or existing_state.get("multi_period_financials")
    )
    # For an analyst-supplied forecast only the recorded assumptions are ever kept: a repeat of them is a no-op, and a
    # different set was refused above.
    stress_assumptions_to_persist = (existing_state.get("stress_assumptions") or {} if analyst_forecast
                                     else stress_assumptions or existing_state.get("stress_assumptions") or {})
    if multi_period_financials_for_downside and stress_assumptions_to_persist and not analyst_forecast:
        if not multi_period_financials:
            # A stress-only run re-evaluates the stored raw lines without going through plan_fields(), so an unknown
            # name already on file is named here before the stored data is used (issue #596).
            warn_unknown_raw_line_items(multi_period_financials_for_downside, FIELD_LABELS,
                                        path="multi_period_financials on file")
        downside_case = evaluate_downside_case(
            multi_period_financials_for_downside, stress_assumptions_to_persist,
            prior_exclude=prior_periods_to_ignore(existing_state),
        )
    else:
        downside_case = existing_state.get("downside_case") or {}
    multi_period_financials_to_persist = (
        multi_period_financials_for_downside or existing_state.get("multi_period_financials") or {}
    )

    # Covenants/security/guarantees have no dedicated CLI flags yet -- they
    # come from whatever this deal's state.json already carries (e.g. hand-
    # edited, or written by a future slash-command step). policy_state is
    # a pure function of these plus the freshly (re)computed ratios/
    # collateral/downside_case above, so it's recomputed every run rather
    # than cached.
    policy_input = {
        "financials": financials,     # only to explain WHY a covenant's ratio is N/A (non-positive denominator)
        "ratios": ratios,
        "collateral": collateral,
        "covenants": existing_state.get("covenants") or [],
        "security_package": existing_state.get("security_package") or [],
        "guarantees": existing_state.get("guarantees") or [],
        "downside_case": downside_case,
        "group_basis": existing_state.get("group_basis"),
        "entity_records": existing_state.get("entity_records"),
        "credit_aggregation": existing_state.get("credit_aggregation"),
        "analyst_supplied_financials": existing_state.get("analyst_supplied_financials"),
        "financials_source": existing_state.get("financials_source"),
        "forecast_source": existing_state.get("forecast_source"),
    }
    policy_covenants = policy_input["covenants"]
    resolved_views = resolve_covenant_views(policy_input, policy_covenants)
    policy_state = evaluate_deal_policy(policy_input, resolved_views=resolved_views)
    # Same inputs the loop below already holds fixed across iterations
    # (financials/ratios/collateral/downside_case don't change draft-to-draft
    # within one run), so this is computed once and reused rather than
    # per-iteration.
    ground_truth_figures = _ground_truth_figures(
        financials, ratios, collateral, downside_case, collateral_analysis, resolved_views=resolved_views,
    )

    # Checkpoint the grounded figures before either agent is called: see
    # CLAUDE.md's "Context Window & State Management Protocol" -- these
    # numbers must exist on disk, not only in the prompts about to be sent.
    # Only the PD and LGD flags actually given are merged, into the inputs as they are on disk under the write lock,
    # so a change to another recorded input (for example the bureau score) is never overwritten. A score read from
    # the record is not rewritten: it must still equal what this run used for its prompts, or the write is refused
    # and nothing is saved (issue #599).
    write_state(company, proposal, deal_type=deal_type, date_str=date_str,
                merge_inputs=explicit_risk_inputs, expect_inputs=relied_on_risk_inputs,
                # A resumed (or just created) review must still be there when it is written, whichever mode and PD/LGD
                # flags were given; a fresh deal with no record yet is created as before.
                require_existing=state_exists,
                financials=financials, ratios=ratios, collateral=collateral, **collateral_analysis_write,
                financials_source=financials_source, financials_source_note=financials_source_note,
                downside_case=downside_case, stress_assumptions=stress_assumptions_to_persist,
                multi_period_financials=multi_period_financials_to_persist,
                policy_state=policy_state, steps_completed=steps_completed,
                model_provenance=model_provenance,
                # A fresh recomputation replaced the forward years too, so an earlier analyst-supplied forecast flag
                # no longer describes them (issue #124).
                **({"forecast_source": None} if multi_period_financials and existing_state.get("forecast_source")
                   else {}))

    grounding_context = _build_grounding_context(
        company, proposal, pd_score, lgd_score,
        {"financials": financials, "ratios": ratios}, collateral, policy_state, downside_case,
        financials_source=financials_source,
        credit_policy=credit_policy,
        financials_source_note=financials_source_note,
        credit_policy_notes=credit_policy_notes,
        company_learnings=company_learnings,
        enterprise_learnings=enterprise_learnings,
        collateral_analysis=collateral_analysis,
    )

    print(f"[1/3] Underwriter Agent drafting CAM for {company}...")
    draft = require_complete_text(client.messages.create(
        **_completion_kwargs(maker_checker_config["maker_model"]),
        max_tokens=4000,
        messages=[{"role": "user", "content":
                   f"{maker_prompt}\nStyle:\n{style_guide}\n{template_section}{grounding_context}"}]
    ), "Maker draft", 4000)
    steps_completed = _add_step(steps_completed, "draft")
    write_state(company, proposal, deal_type=deal_type, date_str=date_str, steps_completed=steps_completed,
                financials_source=financials_source, model_provenance=model_provenance, require_existing=True)

    deal_dir = os.path.dirname(state_path(company, proposal, date_str=date_str))
    os.makedirs(deal_dir, exist_ok=True)

    verdict, notes = "REJECTED", None
    approved_draft = None

    for iteration in range(1, max_iterations + 1):
        draft_path = os.path.join(deal_dir, f"draft_v{iteration}.md")
        with open(draft_path, "w", encoding="utf-8") as f:
            f.write(draft)

        print(f"[2/3] Risk Reviewer Agent auditing draft (iteration {iteration}/{max_iterations})...")
        audit_response = require_complete_text(client.messages.create(
            **_completion_kwargs(maker_checker_config["checker_model"]),
            max_tokens=2000,
            messages=[{"role": "user", "content":
                       f"{checker_prompt}\n{grounding_context}\nDraft to review:\n{draft}"}]
        ), "Checker audit", 2000)

        verdict, notes = parse_verdict(audit_response)
        verdict, notes = _apply_deterministic_policy_checks(
            verdict, notes, draft, policy_state, ground_truth_figures,
            financials_source=financials_source,
            credit_policy_present=credit_policy_present,
            deal_type=deal_type,
        )
        steps_completed = _add_step(steps_completed, "audit")
        append_review_trail(company, proposal, verdict=verdict, notes=notes,
                             deal_type=deal_type, steps_completed=steps_completed,
                             date_str=date_str, model_provenance=model_provenance, require_existing=True)

        if verdict == "APPROVED":
            approved_draft = draft
            break

        if iteration < max_iterations:
            print(f"[Revise] Iteration {iteration} REJECTED: {notes}")
            draft = require_complete_text(client.messages.create(
                **_completion_kwargs(maker_checker_config["maker_model"]),
                max_tokens=4000,
                messages=[{"role": "user", "content":
                           f"{maker_prompt}\nStyle:\n{style_guide}\n{template_section}{grounding_context}\n"
                           f"Previous draft:\n{draft}\n"
                           f"The Risk Reviewer rejected this draft. Address every point below "
                           f"and produce a revised, complete draft:\n{notes}"}]
            ), "Maker revision", 4000)

    if verdict != "APPROVED":
        write_state(company, proposal, deal_type=deal_type, review_verdict="REJECTED",
                    date_str=date_str, steps_completed=steps_completed,
                    financials_source=financials_source, model_provenance=model_provenance, require_existing=True)
        print(f"[FAILED] No APPROVED draft after {max_iterations} review iteration(s). "
              "Exiting without export.")
        sys.exit(1)

    print(f"[3/3] Exporting .docx and .xlsx files...")
    output_dir = export_deal(company, proposal, deal_type, approved_draft, date_str=date_str)
    steps_completed = _add_step(steps_completed, "export")
    write_state(company, proposal, deal_type=deal_type, date_str=date_str,
                draft_path=os.path.join(output_dir, f"{company}_{proposal}_CAM.docx"),
                steps_completed=steps_completed, model_provenance=model_provenance, require_existing=True)
    print(f"Done! Files generated in {output_dir}")


if __name__ == "__main__":
    from textio import configure_stdio
    configure_stdio()
    parser = argparse.ArgumentParser()
    parser.add_argument("--company", required=True)
    parser.add_argument("--proposal", required=True)
    parser.add_argument("--pd", default=None, help="Override recorded PD; otherwise use saved inputs.pd for this deal")
    parser.add_argument("--lgd", default=None, help="Override recorded LGD; otherwise use saved inputs.lgd for this deal")
    parser.add_argument("--type", default="corporate_credit")
    parser.add_argument("--financials",
                         help="Path to a JSON file of multi-period raw financials, dict-keyed by "
                              "period label -- historical ('FY-2', 'FY-1', 'FY-Current') and/or "
                              "forward ('FY+1', 'FY+2', 'FY+3'), any subset of either, same "
                              "granular schema for all of them: "
                              '{"FY-2": {...}, "FY-1": {...}, "FY-Current": {...}, "FY+1": {...}}. '
                              "Forward-year figures are grounded, user-supplied input (e.g. "
                              "management's own forecast) exactly like historical ones -- never "
                              "derived or extrapolated by this tool.")
    parser.add_argument("--spread",
                         help="Path to a JSON file in the same shape as --financials; "
                              "takes precedence over --financials if both are given")
    parser.add_argument("--collateral",
                         help="Path to a JSON file: either the collateral calculator payload (an object with "
                              "assets and mitigants, recorded with its calculator analysis, as /collateral does) or "
                              "a legacy flat list of collateral asset dicts (recorded as the collateral list only, "
                              "and it discards any earlier calculator analysis)")
    parser.add_argument("--stress-assumptions",
                         help="Path to a JSON file of deterministic downside-case shocks applied "
                              "to --financials/--spread's FY+1-FY+3 entries only (historical "
                              "periods are never shocked): "
                              '{"revenue_haircut_pct": 10, "interest_rate_bump_bps": 200, '
                              '"opex_increase_pct": 5}. opex_increase_pct affects admin_expenses '
                              "only, never cost_of_sales. Ignored if --financials/--spread has no "
                              "forward-year entries.")
    parser.add_argument("--new-review", action="store_true",
                         help="Force a fresh dated folder for this --company/--proposal instead "
                              "of resuming the most recent existing one -- use this for a new "
                              "annual review of a deal that already has a prior dated folder, so "
                              "it never silently inherits last year's PD/LGD, financials, or "
                              "policy_state. Without this flag, a --company/--proposal that "
                              "already has a dated folder always resumes the most recent one.")
    args = parser.parse_args()

    try:
        multi_period_financials = _load_multi_period_financials(args.financials, args.spread)
        collateral_data = _load_supplied_json_file(args.collateral, "--collateral")
        stress_assumptions = _load_supplied_json_file(args.stress_assumptions, "--stress-assumptions")
    except (OSError, ValueError) as exc:    # a missing, non-UTF-8 or malformed input file
        sys.exit(f"error: {exc}")

    try:
        run_pipeline(args.company, args.proposal, args.pd, args.lgd, args.type,
                     multi_period_financials=multi_period_financials,
                     collateral_data=collateral_data,
                     stress_assumptions=stress_assumptions,
                     new_review=args.new_review)
    except (StateError, RiskInputsError, MissingCredentialsError, EmptyModelResponseError, ModelResponseTruncatedError,
            FinancialInputError, StressAssumptionsError, TemplateContentError) as exc:
        sys.exit(f"error: {exc}")
