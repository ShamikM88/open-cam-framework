"""File-backed state persistence for a single deal.

Dependency-free (no anthropic/docx/openpyxl imports), matching
template_resolver.py's pattern, so it's cheap to unit test and safe to
import from anywhere (a slash command's Bash step, orchestrator.py) without
pulling in heavy dependencies.

See CLAUDE.md's "Context Window & State Management Protocol" section for the
full rationale: every step of a deal checkpoints its results here, so a
multi-step deal survives context compaction or a resumed session instead of
relying on the conversation itself to remember figures.

Date resolution: when `date_str` isn't given, an existing
deals/<company>/<proposal>_<date>/ folder for this company/proposal is found
automatically (most recent wins, if somehow more than one exists) rather
than always defaulting to today. This is what lets a deal resumed on a later
calendar day still find its original state.json. deal_export.py's
export_deal() itself still defaults to today for a bare call, so its callers
must resolve the date the same way (resolve_date_str()) or a multi-day deal's
export lands in a new folder away from its own state.json (issue #97).

review_trail: append_review_trail() is the one exception to write_state()'s
plain shallow-merge semantics baked into this module itself, rather than
left to each caller -- see its docstring.
"""
import argparse
import glob
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from types import TracebackType
from typing import Any, Literal, NotRequired, Self, TypedDict, overload

from numeric_validation import (
    FinancialInputError, NonFiniteNumberError, refuse_unknown_raw_line_items, validate_finite_numbers,
    validate_period_keys, validate_period_objects, validate_raw_line_items,
)

# A value that can appear in state.json or in a policy result. The one definition every annotated module imports
# (issue #424), so the alias cannot drift between modules; tests/test_typecheck_config.py pins that it has one home.
JsonValue = str | int | float | bool | None | list["JsonValue"] | dict[str, "JsonValue"]


class EntitySource(TypedDict):
    """Source document and accounting basis for one entity's own figures."""

    document: str
    accounting_basis: str
    date: str


class EntityPerimeter(TypedDict):
    """Analyst-confirmed scope metadata; ownership percentages do not imply control."""

    included: bool
    control_basis: str
    scope_rationale: str
    confirmed: bool
    confirmed_on: str


class EntityIntercompanyLine(TypedDict):
    """An identified raw line and counterparty, recorded but not eliminated in step 1."""

    period: str
    line_key: str
    counterparty_entity_id: str
    direction: str
    amount: int | float
    confirmed: bool


class EntityRecord(TypedDict):
    """Shared step-1 record contract for subsidiaries, parents and guarantors."""

    entity_id: str
    legal_name: str
    role: Literal["subsidiary", "parent", "guarantor"]
    source: EntitySource
    period_ends: dict[str, str]
    perimeter: EntityPerimeter
    raw_figures_source: str
    multi_period_financials: dict[str, dict[str, JsonValue]]
    analyst_supplied_financials: dict[str, dict[str, JsonValue]]
    spread_status: Literal["not-spread", "spread"]
    figures_basis: NotRequired[Literal["recomputed"]]
    spread_timestamp: NotRequired[str]
    spread_source: NotRequired[str]
    analyst_review_status: NotRequired[Literal["not yet reviewed by an analyst"]]
    financials: NotRequired[dict[str, dict[str, JsonValue]]]
    ratios: NotRequired[dict[str, dict[str, JsonValue]]]
    spread_fingerprints: NotRequired[dict[str, str]]
    intercompany_lines: list[EntityIntercompanyLine]
    guarantee_ids: list[str]


EntityRegistry = dict[str, EntityRecord]

DEALS_DIR = "deals"

# Bumped whenever state.json's schema gains a new top-level shape a reader
# needs to know how to interpret (e.g. this version's downside_case/
# stress_assumptions keys) -- not on every new optional field. A deal
# folder created before this constant existed has no "schema_version" key
# at all; read_state() reports LEGACY_SCHEMA_VERSION for those rather than
# leaving the key absent, so future migration logic always has a defined
# starting point instead of needing its own "key missing" special case.
SCHEMA_VERSION = "1.3.0"
LEGACY_SCHEMA_VERSION = "0.0.0"

# A recorded version must look exactly like SCHEMA_VERSION: MAJOR.MINOR.PATCH, each a run of digits. Compared
# as integers, never as strings ("1.10.0" is newer than "1.9.0").
_SCHEMA_VERSION_RE = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)")   # ASCII digits only (\d also matches e.g. Arabic-Indic)


class StateError(ValueError):
    """A problem with a state.json file's CONTENT (as opposed to a bug in the code reading it): corrupt JSON, the wrong
    shape, a version this code must not overwrite. Every CLI that touches state turns it into one `error:` line and
    exit status 1 instead of a traceback; it is still a ValueError for any caller that already catches that."""


class InputsChangedError(StateError):
    """A recorded input a caller relied on changed before its write; nothing was written (issue #599)."""


class SchemaVersionError(StateError):
    """write_state() refused to write because the file's recorded schema_version is newer than this code supports
    (it would have been silently downgraded) or is not a MAJOR.MINOR.PATCH string (it cannot be compared, so
    nothing is overwritten). Nothing was written."""


class StateShapeError(StateError):
    """state.json is not valid JSON, or a key this code relies on has the wrong type (see validate_state())."""


# The structural contract of the keys the framework reads (issue #171). For the general, unrelated consumers,
# an absent or null key is "not recorded" and is accepted. group_basis and credit_aggregation are deliberately
# consumer-scoped below: only steps that actually consume that metadata opt into its stricter, required-field
# validation (credit_aggregation's own module, scripts/credit_aggregation.py, is its only writer).
# Unknown keys are never inspected (a newer framework may add them, and they must survive a write).
#   object:  a JSON object                          periods: an object keyed by period whose values are objects
#   downside: an object whose optional "financials" and "ratios" are `periods`
#   list:    a list                                 source: "framework-computed" or "analyst-supplied"
STATE_SHAPES = {
    "financials": "periods", "ratios": "periods", "multi_period_financials": "periods",
    "analyst_supplied_financials": "periods",
    "inputs": "object", "stress_assumptions": "object", "downside_case": "downside",
    "collateral": "list", "collateral_analysis": "object", "covenants": "list", "security_package": "list", "guarantees": "list",
    "steps_completed": "list", "review_trail": "list",
    "financials_source": "source", "entity_records": "entity_records", "credit_aggregation": "credit_aggregation",
}
# STATE_SHAPES kinds, plus "downside_lenient" (deal_export only): like "downside" but a non-object value is tolerated
# and the inner financials/ratios need only be objects.
FINANCIALS_SOURCES = ("framework-computed", "analyst-supplied")
# State fields whose numeric contents participate in framework-computed financial or policy decisions.
FINITE_NUMERIC_STATE_KEYS = (
    "financials", "ratios", "multi_period_financials", "analyst_supplied_financials",
    "stress_assumptions", "downside_case", "covenants", "collateral", "collateral_analysis", "security_package",
    "credit_aggregation",
)


def validate_finite_state_numbers(state: object, path: str = "state.json") -> object:
    """Reject non-finite numbers in financial/policy data, without inspecting unrelated state keys."""
    if not isinstance(state, dict):
        return state  # validate_state() reports the existing top-level shape error
    for key in FINITE_NUMERIC_STATE_KEYS:
        if key in state:
            validate_finite_numbers(state[key], path=f"{path}[{key!r}]")
    return state


_SHAPE_DESCRIPTIONS = {
    "object": "an object ({...})",
    "periods": 'an object keyed by period whose values are objects (e.g. {"FY-Current": {...}})',
    "downside": 'an object ({"financials": {...}, "ratios": {...}})',
    "list": "a list ([...])",
    "source": " or ".join(f'"{value}"' for value in FINANCIALS_SOURCES),
}


def _json_type(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "list"
    if isinstance(value, str):
        return "string"
    return "number"



# Case A metadata labels mirror spreading_builder.PERIOD_KEYS without importing its
# workbook dependencies into this deliberately lightweight state-management module.
_GROUP_BASIS_PERIOD_KEYS = ("FY-2", "FY-1", "FY-Current", "FY+1", "FY+2", "FY+3")
_ENTITY_RECORD_PERIOD_KEYS = _GROUP_BASIS_PERIOD_KEYS
# Keep these evaluator raw-line keys local so state_manager remains lightweight and dependency-free.
_ENTITY_RECORD_LINE_KEYS = (
    "revenue", "cost_of_sales", "admin_expenses", "depreciation", "amortisation", "other_income",
    "interest_paid", "interest_received", "scheduled_principal", "capex", "exceptional_costs", "tax_paid",
    "tangible_assets", "intangible_assets", "other_fixed_assets", "cash", "trade_debtors", "stock",
    "other_current_assets", "trade_creditors", "current_debt", "overdraft", "other_current_liabilities",
    "long_term_debt", "loan_notes", "other_long_term_liabilities", "provisions", "share_capital",
    "retained_profit",
)


_SOURCE_NOT_CHECKED = object()


def _group_basis_problems(value: object, financials_source: object = _SOURCE_NOT_CHECKED) -> list[str]:
    """Return validation problems for the optional group-basis metadata object.

    Unknown future fields are intentionally ignored. This object records source,
    period and analyst-confirmed perimeter metadata only; it never stores figures.
    `financials_source` is the deal's recorded value, with None meaning not recorded:
    an unrecorded source is read as framework-computed (the default, and what the
    exporter assumes), so "supplied" figures need an explicit "analyst-supplied".
    Left at its default the agreement rule is not applied.
    """
    if not isinstance(value, dict):
        return [f'"group_basis" must be an object, found {_json_type(value)}']

    problems = []

    def required_string(container: dict[str, Any], key: str, path: str) -> str | None:
        if key not in container:
            problems.append(f'"{path}" is required')
            return None
        item = container[key]
        if not isinstance(item, str):
            problems.append(f'"{path}" must be a non-empty string, found {_json_type(item)}')
            return None
        if not item.strip():
            problems.append(f'"{path}" must be a non-empty string')
            return None
        return item

    def calendar_date(container: dict[str, Any], key: str, path: str) -> None:
        if key not in container:
            problems.append(f'"{path}" is required')
            return
        item = container[key]
        if not isinstance(item, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", item):
            problems.append(f'"{path}" must be a real YYYY-MM-DD calendar date')
            return
        try:
            date.fromisoformat(item)
        except ValueError:
            problems.append(f'"{path}" must be a real YYYY-MM-DD calendar date')

    if value.get("basis") != "supplied_consolidated":
        problems.append('"group_basis.basis" must be "supplied_consolidated"')

    reporting_entity = required_string(value, "reporting_entity", "group_basis.reporting_entity")

    entities = value.get("entities_covered")
    if not isinstance(entities, list) or not entities:
        problems.append('"group_basis.entities_covered" must be a non-empty list of distinct non-empty strings')
        entities = []
    seen_entities = set()
    for index, entity in enumerate(entities):
        if not isinstance(entity, str):
            problems.append(f'"group_basis.entities_covered[{index}]" must be a non-empty string')
            continue
        if not entity.strip():
            problems.append(f'"group_basis.entities_covered[{index}]" must be a non-empty string')
        if entity in seen_entities:
            problems.append(f'"group_basis.entities_covered" contains duplicate entity {entity!r}')
        seen_entities.add(entity)
    if isinstance(reporting_entity, str) and reporting_entity not in seen_entities:
        problems.append('"group_basis.entities_covered" must include group_basis.reporting_entity')

    source = value.get("source")
    if not isinstance(source, dict):
        problems.append('"group_basis.source" must be an object')
        source = {}
    required_string(source, "document", "group_basis.source.document")
    required_string(source, "accounting_basis", "group_basis.source.accounting_basis")
    calendar_date(source, "date", "group_basis.source.date")

    calendar_date(value, "period_end", "group_basis.period_end")

    periods = value.get("periods")
    if not isinstance(periods, list) or not periods:
        problems.append('"group_basis.periods" must be a non-empty list of distinct framework period labels')
        periods = []
    seen_periods = set()
    for index, period in enumerate(periods):
        if not isinstance(period, str) or not period:
            problems.append(f'"group_basis.periods[{index}]" must be a framework period label')
            continue
        if period not in _GROUP_BASIS_PERIOD_KEYS:
            problems.append(f'"group_basis.periods[{index}]" has unknown period label {period!r}')
        if period in seen_periods:
            problems.append(f'"group_basis.periods" contains duplicate period {period!r}')
        seen_periods.add(period)

    figures_basis = value.get("figures_basis")
    if figures_basis not in ("supplied", "recomputed"):
        problems.append('"group_basis.figures_basis" must be "supplied" or "recomputed"')

    if value.get("perimeter_confirmed") is not True:
        problems.append('"group_basis.perimeter_confirmed" must be true after explicit analyst confirmation')
    calendar_date(value, "perimeter_confirmed_on", "group_basis.perimeter_confirmed_on")

    expected_source = (
        {"supplied": "analyst-supplied", "recomputed": "framework-computed"}.get(figures_basis)
        if isinstance(figures_basis, str) else None
    )
    if financials_source is _SOURCE_NOT_CHECKED:
        return problems
    effective_source = "framework-computed" if financials_source is None else financials_source
    if (isinstance(effective_source, str) and effective_source in FINANCIALS_SOURCES
            and expected_source is not None and effective_source != expected_source):
        recorded = (
            f'state financials_source is {financials_source!r}' if financials_source is not None
            else 'state financials_source is not recorded (read as "framework-computed")'
        )
        problems.append(f'"group_basis.figures_basis" is {figures_basis!r}, but {recorded}; these must agree')
    return problems


def _entity_record_date_problem(value: object, path: str) -> str | None:
    """Return one deterministic problem for a strict YYYY-MM-DD calendar date."""
    if not isinstance(value, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
        return f"{path} must be a real YYYY-MM-DD calendar date"
    try:
        date.fromisoformat(value)
    except ValueError:
        return f"{path} must be a real YYYY-MM-DD calendar date"
    return None


# The credit-aggregation record's period labels mirror _GROUP_BASIS_PERIOD_KEYS (issue #472, B2a).
_CREDIT_AGGREGATION_PERIOD_KEYS = _GROUP_BASIS_PERIOD_KEYS


def computed_figures_problem(computed: object) -> str | None:
    """Why a period's ``computed`` object is not the contract shape, or None (issue #472, CG587-2).

    The contract is flat: ``{"financials": {metric: number|null}, "ratios": {metric: number|null}}`` for that
    one period, the same shape as ``financials[period]`` and ``ratios[period]`` (without ``raw``). A nested
    per-period map, a boolean or a non-finite number is not current data.
    """
    if (not isinstance(computed, dict) or not isinstance(computed.get("financials"), dict)
            or not isinstance(computed.get("ratios"), dict)):
        return 'must be an object with "financials" and "ratios" objects'
    unexpected = sorted(set(computed) - {"financials", "ratios", "output_digest"})
    if unexpected:
        return "has unexpected key(s): " + ", ".join(repr(key) for key in unexpected)
    digest = computed.get("output_digest")
    if digest is not None and not (isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)):
        return "output_digest must be a lowercase 64-character SHA-256 hex digest"
    for group in ("financials", "ratios"):
        for name, figure in computed[group].items():
            if figure is None:
                continue
            if isinstance(figure, bool) or not isinstance(figure, (int, float)):
                return (f"{group}[{name!r}] must be a flat finite number or null per metric, not a nested "
                        "object, boolean or non-finite value")
            try:
                finite = float(figure) == float(figure) and abs(float(figure)) != float("inf")
            except OverflowError:       # an integer too large for a float would later break a comparison
                finite = False
            if not finite:
                return (f"{group}[{name!r}] must be a flat finite number or null per metric, not a nested "
                        "object, boolean or non-finite value")
    return None


def _credit_aggregation_problems(value: object) -> list[str]:
    """Return validation problems for the optional credit-aggregation record.

    Structural only: that participants resolve, dates agree and the fingerprint matches the live
    inputs is checked by scripts/credit_aggregation.py, the only writer of this key. The optional
    ``computed`` object is the accounting-gated B2b step's output and is only shape-checked here:
    an object with ``financials`` and ``ratios`` objects.
    """
    if not isinstance(value, dict):
        return [f'"credit_aggregation" must be an object keyed by period, found {_json_type(value)}']

    problems: list[str] = []
    for period, entry in value.items():
        path = f"credit_aggregation[{period!r}]"
        if period not in _CREDIT_AGGREGATION_PERIOD_KEYS:
            problems.append(
                f"{path} has unknown period label {period!r}; expected one of "
                + ", ".join(_CREDIT_AGGREGATION_PERIOD_KEYS)
            )
            continue
        if not isinstance(entry, dict):
            problems.append(f"{path} must be an object")
            continue
        unexpected = sorted(set(entry) - {"manifest", "input_fingerprint", "computed"})
        if unexpected:
            problems.append(f"{path} has unexpected key(s): " + ", ".join(repr(key) for key in unexpected))

        manifest = entry.get("manifest")
        if "manifest" not in entry:
            problems.append(f"{path}.manifest is required")
        elif not isinstance(manifest, dict):
            problems.append(f"{path}.manifest must be an object")
            manifest = None
        fingerprint = entry.get("input_fingerprint")
        if "input_fingerprint" not in entry:
            problems.append(f"{path}.input_fingerprint is required")
        elif not (isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", fingerprint)):
            problems.append(
                f"{path}.input_fingerprint must be a lowercase 64-character SHA-256 hex digest; "
                f"found {fingerprint!r}"
            )
        if manifest is not None:
            problems.extend(_credit_aggregation_manifest_problems(manifest, path))
        computed = entry.get("computed")
        if computed is not None:
            computed_problem = computed_figures_problem(computed)
            if computed_problem is not None:
                problems.append(f"{path}.computed {computed_problem}")
    return problems


def _credit_aggregation_manifest_problems(manifest: dict[str, Any], path: str) -> list[str]:
    """Structural problems for one period's recorded manifest."""
    problems: list[str] = []
    unexpected = sorted(set(manifest) - {"participants", "period_end", "period_end_evidence",
                                         "scope_confirmations"})
    if unexpected:
        problems.append(f"{path}.manifest has unexpected key(s): " + ", ".join(repr(k) for k in unexpected))

    participants = manifest.get("participants")
    if not isinstance(participants, list) or not participants:
        problems.append(
            f'{path}.manifest.participants must be a non-empty list of distinct participant IDs '
            f'including "@borrower"'
        )
        participants = []
    seen: set[str] = set()
    for index, participant in enumerate(participants):
        if not isinstance(participant, str) or not participant.strip():
            problems.append(f"{path}.manifest.participants[{index}] must be a non-empty string")
            continue
        if participant in seen:
            problems.append(
                f"{path}.manifest.participants contains duplicate participant {participant!r}"
            )
        seen.add(participant)
    if seen and "@borrower" not in seen:
        problems.append(
            f'{path}.manifest.participants must include the reserved token "@borrower"'
        )

    period_end = manifest.get("period_end")
    date_problem = _entity_record_date_problem(period_end, f"{path}.manifest.period_end")
    if date_problem is not None:
        problems.append(date_problem)

    evidence = manifest.get("period_end_evidence")
    if not isinstance(evidence, str) or not evidence.strip():
        problems.append(f"{path}.manifest.period_end_evidence must be a non-empty string")
    confirmations = manifest.get("scope_confirmations")
    if not isinstance(confirmations, dict):
        problems.append(f"{path}.manifest.scope_confirmations must be an object keyed by participant ID")
    else:
        for participant, snapshot in confirmations.items():
            if participant not in seen:
                problems.append(
                    f"{path}.manifest.scope_confirmations names participant {participant!r} "
                    "who is not among the recorded participants"
                )
            if not isinstance(snapshot, dict):
                problems.append(
                    f"{path}.manifest.scope_confirmations[{participant!r}] must be an object"
                )
    return problems




_ENTITY_SPREAD_REVIEW_LABEL = "not yet reviewed by an analyst"
_ENTITY_SPREAD_FINGERPRINT_CONTRACT = "open-cam-entity-spread-input/v1"
_ENTITY_SPREAD_PAYLOAD_FIELDS = (
    "figures_basis", "spread_timestamp", "spread_source", "analyst_review_status",
    "financials", "ratios", "spread_fingerprints",
)


def entity_period_input_fingerprint(entity_id: str, period: str, record: object) -> str:
    """Fingerprint the exact C3 input contract for one entity-period.

    The digest deliberately excludes calculated outputs, display name, perimeter
    and guarantee links. It is a deterministic fingerprint of state values, not
    proof that the original source document is authentic.
    """
    if not isinstance(record, dict):
        raise StateShapeError("Cannot fingerprint an entity spread: the entity record must be an object.")
    if record.get("entity_id") != entity_id:
        raise StateShapeError("Cannot fingerprint an entity spread: entity_id does not match the selected record.")
    period_ends = record.get("period_ends")
    source = record.get("source")
    multi = record.get("multi_period_financials")
    if not isinstance(period_ends, dict) or period not in period_ends:
        raise StateShapeError(f"Cannot fingerprint entity {entity_id!r}, period {period!r}: period end is missing.")
    if not isinstance(source, dict):
        raise StateShapeError(f"Cannot fingerprint entity {entity_id!r}: source must be an object.")
    if not isinstance(multi, dict) or period not in multi or not isinstance(multi[period], dict):
        raise StateShapeError(
            f"Cannot fingerprint entity {entity_id!r}, period {period!r}: "
            "multi_period_financials raw lines are missing."
        )
    raw_source = record.get("raw_figures_source")
    if not isinstance(raw_source, str) or not raw_source.strip():
        raise StateShapeError(f"Cannot fingerprint entity {entity_id!r}: raw_figures_source is missing.")
    payload = {
        "contract": _ENTITY_SPREAD_FINGERPRINT_CONTRACT,
        "entity_id": entity_id,
        "period": period,
        "period_end": period_ends[period],
        "source": source,
        "raw_figures_source": raw_source,
        "store": "multi_period_financials",
        "raw_lines": multi[period],
    }
    try:
        canonical = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise StateShapeError(
            f"Cannot fingerprint entity {entity_id!r}, period {period!r}: inputs are not canonical JSON ({exc})."
        ) from exc
    return hashlib.sha256(canonical).hexdigest()


def _entity_spread_problem(record: dict[str, Any], record_path: str) -> str | None:
    """Validate the all-or-nothing C3 spread payload nested in one entity record."""
    status = record.get("spread_status")
    if status == "not-spread":
        present = [field for field in _ENTITY_SPREAD_PAYLOAD_FIELDS if field in record]
        if present:
            return (
                f'{record_path}.spread_status is "not-spread" but spread payload field '
                f"{present[0]!r} is present"
            )
        return None
    if status != "spread":
        return f'{record_path}.spread_status must be "not-spread" or "spread"; found {status!r}'
    if record.get("role") != "guarantor":
        return f'{record_path}.spread_status "spread" is only valid for role "guarantor"'
    if record.get("figures_basis") != "recomputed":
        return f'{record_path}.figures_basis must be "recomputed"'
    if record.get("analyst_review_status") != _ENTITY_SPREAD_REVIEW_LABEL:
        return f'{record_path}.analyst_review_status must be "{_ENTITY_SPREAD_REVIEW_LABEL}"'

    timestamp = record.get("spread_timestamp")
    if not isinstance(timestamp, str) or not timestamp.strip():
        return f"{record_path}.spread_timestamp must be an ISO-8601 timestamp with a timezone"
    try:
        parsed_timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return f"{record_path}.spread_timestamp must be an ISO-8601 timestamp with a timezone"
    if parsed_timestamp.tzinfo is None:
        return f"{record_path}.spread_timestamp must include a timezone"

    spread_source = record.get("spread_source")
    if not isinstance(spread_source, str) or not spread_source.strip():
        return f"{record_path}.spread_source must be a non-empty provenance reference"

    raw = record.get("multi_period_financials")
    financials = record.get("financials")
    ratios = record.get("ratios")
    fingerprints = record.get("spread_fingerprints")
    if not isinstance(raw, dict):
        return f"{record_path}.multi_period_financials must be an object keyed by framework period label"
    if not isinstance(financials, dict):
        return f"{record_path}.financials must be an object keyed by spread period"
    if not isinstance(ratios, dict):
        return f"{record_path}.ratios must be an object keyed by spread period"
    if not isinstance(fingerprints, dict):
        return f"{record_path}.spread_fingerprints must be an object keyed by spread period"

    for field, value in (("financials", financials), ("ratios", ratios)):
        try:
            validate_period_objects(value, path=f"{record_path}.{field}")
            validate_period_keys(value, _ENTITY_RECORD_PERIOD_KEYS, path=f"{record_path}.{field}")
            validate_finite_numbers(value, path=f"{record_path}.{field}")
        except ValueError as exc:
            return str(exc)
    try:
        validate_period_keys(fingerprints, _ENTITY_RECORD_PERIOD_KEYS, path=f"{record_path}.spread_fingerprints")
    except ValueError as exc:
        return str(exc)

    # Keep period-level gaps/mismatches readable so the spread view can mark
    # only affected periods stale. A raw period may be added/removed after a
    # spread, and one missing digest must not hide unrelated current periods.
    # Each map's keys are still restricted to known framework period labels;
    # currentness and the digest's exact format are checked before exposure.
    return None


def _entity_records_problems(value: object, guarantees: object = None, registering: str | None = None) -> list[str]:
    """Validate the full entity registry and return its first deterministic problem.

    Unknown fields inside each record are deliberately allowed and preserved.
    This validates stored inputs only; it does not spread, aggregate or calculate
    anything from an entity record.

    `registering` names the one record that `record_entity_record()` is adding: a new registration is always
    "not-spread" (CG568-5), while a stored record may carry the validated spread that `record_entity_spread()` wrote.
    """
    if not isinstance(value, dict):
        return [f'"entity_records" must be an object, found {_json_type(value)}']

    guarantee_entries = guarantees if isinstance(guarantees, list) else []

    def nonempty_text(item: object) -> bool:
        return isinstance(item, str) and bool(item.strip())

    for entity_key, record in value.items():
        if not isinstance(entity_key, str) or not entity_key.strip():
            return ['"entity_records" keys must be non-empty stable entity IDs']
        if entity_key == "@borrower":
            # The reserved case-B token maps only to the legacy borrower stores; it can never be an entity
            # record (issue #472), or the exact-ID counterparty join would be ambiguous.
            return ['"entity_records" key "@borrower" is reserved for the borrower view and cannot be '
                    'registered as an entity record']
        record_path = f"entity_records[{entity_key!r}]"
        if not isinstance(record, dict):
            return [f"{record_path} must be an object"]
        entity_id = record.get("entity_id")
        if not isinstance(entity_id, str) or not entity_id.strip() or entity_id != entity_key:
            return [f"{record_path}.entity_id must equal registry key {entity_key!r}; found {entity_id!r}"]

        legal_name = record.get("legal_name")
        if not nonempty_text(legal_name):
            return [f"{record_path}.legal_name must be a non-empty string"]
        role = record.get("role")
        if not isinstance(role, str) or role not in ("subsidiary", "parent", "guarantor"):
            return [f"{record_path}.role must be one of 'subsidiary', 'parent' or 'guarantor'; found {role!r}"]

        source = record.get("source")
        if not isinstance(source, dict):
            return [f"{record_path}.source must be an object"]
        for field in ("document", "accounting_basis"):
            if not nonempty_text(source.get(field)):
                return [f"{record_path}.source.{field} must be a non-empty string"]
        date_problem = _entity_record_date_problem(source.get("date"), f"{record_path}.source.date")
        if date_problem is not None:
            return [date_problem]

        period_ends = record.get("period_ends")
        if not isinstance(period_ends, dict):
            return [f"{record_path}.period_ends must be an object keyed by framework period label"]
        try:
            validate_period_keys(
                period_ends, _ENTITY_RECORD_PERIOD_KEYS, path=f"{record_path}.period_ends",
            )
        except ValueError as exc:
            return [str(exc)]
        for period, period_end in period_ends.items():
            date_problem = _entity_record_date_problem(
                period_end, f"{record_path}.period_ends[{period!r}]",
            )
            if date_problem is not None:
                return [date_problem]

        perimeter = record.get("perimeter")
        if not isinstance(perimeter, dict):
            return [f"{record_path}.perimeter must be an object"]
        if not isinstance(perimeter.get("included"), bool):
            return [f"{record_path}.perimeter.included must be a boolean"]
        if not nonempty_text(perimeter.get("control_basis")):
            return [f"{record_path}.perimeter.control_basis must be a non-empty string"]
        if not nonempty_text(perimeter.get("scope_rationale")):
            return [f"{record_path}.perimeter.scope_rationale must be a non-empty string"]
        if perimeter.get("confirmed") is not True:
            return [f"{record_path}.perimeter.confirmed must be true after explicit analyst confirmation"]
        date_problem = _entity_record_date_problem(
            perimeter.get("confirmed_on"), f"{record_path}.perimeter.confirmed_on",
        )
        if date_problem is not None:
            return [date_problem]

        if not nonempty_text(record.get("raw_figures_source")):
            return [f"{record_path}.raw_figures_source must be a non-empty string"]
        if entity_key == registering and record.get("spread_status") != "not-spread":
            return [f'{record_path}.spread_status must be "not-spread" in step 1']
        raw_stores: dict[str, dict[Any, Any]] = {}
        for store_name in ("multi_period_financials", "analyst_supplied_financials"):
            raw_store = record.get(store_name)
            store_path = f"{record_path}.{store_name}"
            if not isinstance(raw_store, dict):
                return [f"{store_path} must be an object keyed by framework period label"]
            try:
                validate_period_objects(raw_store, path=store_path)
                validate_period_keys(raw_store, _ENTITY_RECORD_PERIOD_KEYS, path=store_path)
                validate_raw_line_items(raw_store, _ENTITY_RECORD_LINE_KEYS, path=store_path)
                validate_finite_numbers(raw_store, path=store_path)
            except ValueError as exc:
                return [str(exc)]
            for period in raw_store:
                if period not in period_ends:
                    return [f"{store_path} period {period!r} is missing from {record_path}.period_ends"]
            raw_stores[store_name] = raw_store

        multi = raw_stores["multi_period_financials"]
        supplied = raw_stores["analyst_supplied_financials"]
        for period, raw in multi.items():
            supplied_raw = supplied.get(period)
            if isinstance(raw, dict) and raw and isinstance(supplied_raw, dict) and supplied_raw:
                return [f"{record_path} has figures in both raw stores for period {period!r}"]

        spread_problem = _entity_spread_problem(record, record_path)
        if spread_problem is not None:
            return [spread_problem]

        intercompany_lines = record.get("intercompany_lines")
        if not isinstance(intercompany_lines, list):
            return [f"{record_path}.intercompany_lines must be a list"]
        for index, line in enumerate(intercompany_lines):
            line_path = f"{record_path}.intercompany_lines[{index}]"
            if not isinstance(line, dict):
                return [f"{line_path} must be an object"]
            period = line.get("period")
            if not isinstance(period, str) or period not in _ENTITY_RECORD_PERIOD_KEYS:
                return [
                    f"{line_path}.period has unknown framework period label {period!r}; expected one of "
                    + ", ".join(_ENTITY_RECORD_PERIOD_KEYS)
                ]
            if period not in period_ends:
                return [f"{line_path}.period {period!r} is missing from {record_path}.period_ends"]
            line_key = line.get("line_key")
            if (not isinstance(line_key, str) or not line_key.strip()
                    or line_key not in _ENTITY_RECORD_LINE_KEYS):
                return [f"{line_path}.line_key must be an existing evaluator raw line key; found {line_key!r}"]
            counterparty = line.get("counterparty_entity_id")
            if (not isinstance(counterparty, str) or not counterparty.strip()
                    or counterparty == entity_key):
                return [
                    f"{line_path}.counterparty_entity_id must be a non-empty string and must not equal its entity ID"
                ]
            if not nonempty_text(line.get("direction")):
                return [f"{line_path}.direction must be a non-empty string"]
            amount = line.get("amount")
            if isinstance(amount, bool) or not isinstance(amount, (int, float)):
                return [f"{line_path}.amount must be a finite JSON number; found {amount!r}"]
            try:
                validate_finite_numbers(amount, path=f"{line_path}.amount")
            except NonFiniteNumberError as exc:
                return [str(exc)]
            if not isinstance(line.get("confirmed"), bool):
                return [f"{line_path}.confirmed must be a boolean"]

        guarantee_ids = record.get("guarantee_ids")
        if not isinstance(guarantee_ids, list):
            return [f"{record_path}.guarantee_ids must be a list of explicit guarantee IDs"]
        if role == "guarantor" and not guarantee_ids:
            return [
                f"{record_path}.guarantee_ids must contain at least one explicit guarantee_id for role 'guarantor'"
            ]
        seen_guarantee_ids: set[str] = set()
        for guarantee_id in guarantee_ids:
            if not isinstance(guarantee_id, str) or not guarantee_id.strip():
                return [f"{record_path}.guarantee_ids entries must be non-empty strings"]
            if guarantee_id in seen_guarantee_ids:
                return [f"{record_path}.guarantee_ids contains duplicate ID {guarantee_id!r}"]
            seen_guarantee_ids.add(guarantee_id)
            matches = [
                item for item in guarantee_entries
                if isinstance(item, dict) and item.get("guarantee_id") == guarantee_id
            ]
            if len(matches) != 1:
                return [
                    f"{record_path}.guarantee_ids entry {guarantee_id!r} must resolve to exactly one explicit "
                    "guarantee_id in state.json guarantees"
                ]

    return []


def record_group_basis(
    company: str, proposal: str, group_basis_file: str, perimeter_confirmed: bool = False,
    date_str: str | None = None, base_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Record case-A metadata on an existing deal only, without storing or changing figures.

    The read/check/write uses the same per-deal lock and shared atomic _merge_and_write
    path as write_state(). A missing or corrupt deal is never treated as a new deal.
    """
    if not perimeter_confirmed:
        raise StateError(
            "Refusing to record group_basis without explicit --perimeter-confirmed analyst confirmation; "
            "nothing was changed."
        )

    company = sanitize_path_component(company, "company")
    proposal = sanitize_path_component(proposal, "proposal")
    found = find_deal(company, proposal, base_dir=base_dir)
    if not found["record_found"]:
        raise StateError(
            f"Refusing to record group_basis: no exact existing state.json for company {company!r} and "
            f"proposal {proposal!r}; no deal was created."
        )

    try:
        with open(group_basis_file, encoding="utf-8") as handle:
            try:
                supplied = json.load(handle)
            except (json.JSONDecodeError, UnicodeDecodeError, RecursionError) as exc:
                raise StateError(
                    f"Cannot read group-basis file {group_basis_file!r} as UTF-8 JSON: {exc}"
                ) from exc
    except OSError as exc:
        raise StateError(f"Cannot read group-basis file {group_basis_file!r}: {exc}") from exc

    if not isinstance(supplied, dict):
        raise StateError(f"Group-basis file {group_basis_file!r} must contain a JSON object; nothing was changed.")

    confirmation_date = date_str if date_str is not None else datetime.now().strftime("%Y-%m-%d")
    group_basis = dict(supplied)
    group_basis["perimeter_confirmed"] = True
    group_basis["perimeter_confirmed_on"] = confirmation_date
    problems = _group_basis_problems(group_basis)
    if problems:
        raise StateError("Invalid group_basis: " + "; ".join(problems) + ". Nothing was changed.")

    record_date = found["date"]
    path = found["state_path"]
    with _FileLock(path):
        state = read_state(
            company, proposal, date_str=record_date, base_dir=base_dir,
            keys=("financials_source", "group_basis"),
        )
        if state is None:
            raise StateError(
                f"Refusing to record group_basis: state.json at {path!r} no longer exists; nothing was created."
            )
        problems = _group_basis_problems(group_basis, state.get("financials_source"))
        if problems:
            raise StateError("Refusing to record group_basis: " + "; ".join(problems) + ". Nothing was changed.")
        # This is the shared write_state path: schema-version check, finite-number guard,
        # same-directory temporary file and atomic replace, all under the same RMW lock.
        _merge_and_write(path, company, proposal, record_date, base_dir, {"group_basis": group_basis})

    return {"recorded": True, "state_path": path, "figures_basis": group_basis["figures_basis"]}



def record_entity_record(
    company: str, proposal: str, entity_record_file: str, perimeter_confirmed: bool = False,
    date_str: str | None = None, base_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Register one entity's own figures and metadata on an existing deal.

    The complete registry is validated under the deal lock before one atomic
    _merge_and_write call. This function records inputs only: it performs no
    spreading, aggregation, elimination, ratio or covenant calculation.
    """
    if not perimeter_confirmed:
        raise StateError(
            "Refusing to register entity_record without explicit --perimeter-confirmed analyst confirmation; "
            "nothing was changed."
        )

    company = sanitize_path_component(company, "company")
    proposal = sanitize_path_component(proposal, "proposal")
    if date_str is None:
        confirmation_date = datetime.now().strftime("%Y-%m-%d")
    else:
        try:
            confirmation_date = validate_iso_date_str(date_str, field_name="date")
        except ValueError as exc:
            raise StateError(str(exc)) from exc

    found = find_deal(company, proposal, base_dir=base_dir)
    if not found["record_found"]:
        raise StateError(
            f"Refusing to record entity_record: no exact existing state.json for company {company!r} "
            f"and proposal {proposal!r}; no deal was created."
        )

    try:
        with open(entity_record_file, encoding="utf-8") as handle:
            try:
                supplied: Any = json.load(handle)
                record: EntityRecord = supplied
            except (json.JSONDecodeError, UnicodeDecodeError, RecursionError) as exc:
                raise StateError(
                    f"Cannot read entity-record file {entity_record_file!r} as UTF-8 JSON: {exc}"
                ) from exc
    except OSError as exc:
        raise StateError(f"Cannot read entity-record file {entity_record_file!r}: {exc}") from exc

    if not isinstance(supplied, dict):
        raise StateError(
            f"Entity-record file {entity_record_file!r} must contain one JSON object; nothing was changed."
        )
    entity_id = record.get("entity_id")
    if not isinstance(entity_id, str) or not entity_id.strip():
        raise StateError("Invalid entity_record: entity_id must be a non-empty stable ID; nothing was changed.")
    perimeter = record.get("perimeter")
    if not isinstance(perimeter, dict):
        raise StateError('Invalid entity_record: "perimeter" must be an object; nothing was changed.')
    perimeter["confirmed"] = True
    perimeter["confirmed_on"] = confirmation_date

    record_date = found["date"]
    path = found["state_path"]
    if not isinstance(record_date, str) or not isinstance(path, str):
        raise StateError("Refusing to register entity_record: exact existing state path was not resolved.")
    with _FileLock(path):
        state = read_state(
            company, proposal, date_str=record_date, base_dir=base_dir,
            keys=("guarantees", "entity_records"),
        )
        if state is None:
            raise StateError(
                f"Refusing to record entity_record: state.json at {path!r} no longer exists; nothing was created."
            )
        existing = state.get("entity_records")
        existing_registry: EntityRegistry = existing if isinstance(existing, dict) else {}
        if entity_id in existing_registry:
            raise StateError(
                f"Refusing to register entity_record {entity_id!r}: entity ID already exists; nothing was changed."
            )

        registry: EntityRegistry = dict(existing_registry)
        registry[entity_id] = record
        problems = _entity_records_problems(registry, state.get("guarantees"), registering=entity_id)
        if problems:
            raise StateError(f"Refusing to register entity_record: {problems[0]}. Nothing was changed.")
        # Issue #596: a misspelt raw line-item name in a new entity record would be read as zero when the entity is
        # spread, so refuse it here, naming the key and the nearest valid name. A record already on file is not
        # re-checked on read (the spread step warns about it instead).
        named_periods = {
            f"{store_name} / {period}": raw
            for store_name in ("multi_period_financials", "analyst_supplied_financials")
            if isinstance(record.get(store_name), dict)
            for period, raw in record[store_name].items()
        }
        try:
            refuse_unknown_raw_line_items(named_periods, _ENTITY_RECORD_LINE_KEYS,
                                          path=f"entity_record {entity_id!r}")
        except FinancialInputError as exc:
            # One error names the unknown keys of both raw stores, not only the first store's.
            raise StateError(f"Refusing to register entity_record: {exc}") from exc
        # The entity contract has already validated every recognized raw line and intercompany amount.
        # Deliberately do not inspect unknown record fields: additive metadata must survive registration.
        # The shared write path still enforces schema downgrade and the existing deal-level finite-number guards.
        _merge_and_write(path, company, proposal, record_date, base_dir, {"entity_records": registry})

    return {
        "recorded": True,
        "entity_id": entity_id,
        "state_path": path,
        "spread_status": "not-spread",
    }


def record_entity_spread(
    company: str, proposal: str, entity_id: str,
    financials: dict[str, dict[str, Any]], ratios: dict[str, dict[str, Any]],
    spread_fingerprints: dict[str, str], spread_timestamp: str, spread_source: str,
    base_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Persist one guarantor's recomputed spread without touching borrower figures.

    The selected raw inputs are fingerprinted again while holding the existing
    per-deal lock. A concurrent input/provenance change therefore refuses the
    write, and the nested payload is committed once through _merge_and_write().
    """
    company = sanitize_path_component(company, "company")
    proposal = sanitize_path_component(proposal, "proposal")
    if not isinstance(entity_id, str) or not entity_id.strip():
        raise StateError("Refusing to spread an entity: entity_id must be a non-empty stable ID.")
    found = find_deal(company, proposal, base_dir=base_dir)
    if not found["record_found"]:
        raise StateError(
            f"Refusing to spread entity {entity_id!r}: no exact existing state.json for company {company!r} "
            f"and proposal {proposal!r}; no deal was created."
        )
    record_date = found["date"]
    path = found["state_path"]
    if not isinstance(record_date, str) or not isinstance(path, str):
        raise StateError("Refusing to spread entity: exact existing state path was not resolved.")

    with _FileLock(path):
        state = read_state(
            company, proposal, date_str=record_date, base_dir=base_dir,
            keys=("guarantees", "entity_records"),
        )
        if state is None:
            raise StateError(f"Refusing to spread entity: state.json at {path!r} no longer exists.")
        registry = state.get("entity_records")
        if not isinstance(registry, dict) or entity_id not in registry:
            raise StateError(f"Refusing to spread entity {entity_id!r}: entity record was not found.")
        original = registry[entity_id]
        if not isinstance(original, dict):
            raise StateError(f"Refusing to spread entity {entity_id!r}: entity record must be an object.")
        if original.get("role") != "guarantor":
            raise StateError(f"Refusing to spread entity {entity_id!r}: role must be 'guarantor' for C3.")
        raw = original.get("multi_period_financials")
        if not isinstance(raw, dict) or not raw:
            raise StateError(
                f"Refusing to spread entity {entity_id!r}: no framework-computed multi_period_financials are available."
            )
        current_fingerprints = {
            period: entity_period_input_fingerprint(entity_id, period, original)
            for period in raw
        }
        if spread_fingerprints != current_fingerprints:
            raise StateError(
                f"Refusing to spread entity {entity_id!r}: input changed after evaluation; "
                "the spread was not written."
            )
        if not isinstance(financials, dict) or not isinstance(ratios, dict):
            raise StateError("Refusing to spread entity: calculated financials and ratios must be period objects.")
        if set(financials) != set(raw) or set(ratios) != set(raw):
            raise StateError(
                "Refusing to spread entity: calculated financials and ratios must exactly match "
                "the framework-computed raw periods."
            )

        updated_record = dict(original)
        updated_record.update({
            "spread_status": "spread",
            "figures_basis": "recomputed",
            "spread_timestamp": spread_timestamp,
            "spread_source": spread_source,
            "analyst_review_status": _ENTITY_SPREAD_REVIEW_LABEL,
            "financials": financials,
            "ratios": ratios,
            "spread_fingerprints": current_fingerprints,
        })
        updated_registry = dict(registry)
        updated_registry[entity_id] = updated_record
        problems = _entity_records_problems(updated_registry, state.get("guarantees"))
        if problems:
            raise StateError(f"Refusing to spread entity {entity_id!r}: {problems[0]}. Nothing was changed.")
        return _merge_and_write(
            path, company, proposal, record_date, base_dir,
            {"entity_records": updated_registry},
        )


def _problems_with_periods(label: str, value: object) -> list[str]:
    """Problems for a `periods` value. A null period is "not recorded" (evaluate_financial_model treats it as empty)."""
    if not isinstance(value, dict):
        return [f'"{label}" must be {_SHAPE_DESCRIPTIONS["periods"]}, found {_json_type(value)}']
    return [f'"{label}"[{period!r}] must be an object, found {_json_type(period_value)}'
            for period, period_value in value.items() if period_value is not None and not isinstance(period_value, dict)]


def validate_state(
    state: object, keys: Iterable[str] | dict[str, str] | None = None, path: str = "state.json",
) -> dict[str, Any]:
    """Raise StateShapeError, naming every offending key and the type it must have, if `state` (a parsed state.json)
    is not usable. The top level must be an object. `keys` selects what to check: None means every key in
    STATE_SHAPES; an iterable of names checks just those; a mapping {name: kind} also overrides the kind (deal_export
    uses this to keep its documented tolerance of non-object periods). Each consumer validates the keys IT reads, so
    a deal is never rejected for a key nothing in that step uses. Returns `state`."""
    if not isinstance(state, dict):
        raise StateShapeError(
            f"Cannot use {path}: the top level must be a JSON object ({{...}}), found {_json_type(state)}. "
            "Restore the file from a backup or fix it by hand; the file was not modified.")
    if isinstance(keys, str):
        raise TypeError("keys must be an iterable of key names or a {name: kind} mapping, not a single string")
    shapes = dict(STATE_SHAPES) if keys is None else (
        dict(keys) if isinstance(keys, dict) else {
            key: ("group_basis" if key == "group_basis" else STATE_SHAPES[key])
            for key in keys
        })
    problems = []
    for key, kind in shapes.items():
        value = state.get(key)
        if value is None:
            continue
        if kind == "group_basis":
            problems.extend(_group_basis_problems(value, state.get("financials_source")))
        elif kind == "entity_records":
            problems.extend(_entity_records_problems(value, state.get("guarantees")))
        elif kind == "credit_aggregation":
            problems.extend(_credit_aggregation_problems(value))
        elif kind == "periods":
            problems.extend(_problems_with_periods(key, value))
        elif kind == "object":
            if not isinstance(value, dict):
                problems.append(f'"{key}" must be {_SHAPE_DESCRIPTIONS["object"]}, found {_json_type(value)}')
        elif kind in ("downside", "downside_lenient"):
            if not isinstance(value, dict):
                if kind == "downside":     # "downside_lenient" tolerates a non-object, as deal_export always has
                    problems.append(f'"{key}" must be {_SHAPE_DESCRIPTIONS["downside"]}, found {_json_type(value)}')
            else:
                for inner in ("financials", "ratios"):
                    if value.get(inner) is None:
                        continue
                    if kind == "downside":
                        problems.extend(_problems_with_periods(f"{key}.{inner}", value[inner]))
                    elif not isinstance(value[inner], dict):       # lenient: the container only, not each period
                        problems.append(f'"{key}.{inner}" must be {_SHAPE_DESCRIPTIONS["object"]}, '
                                        f"found {_json_type(value[inner])}")
        elif kind == "list":
            if not isinstance(value, list):
                problems.append(f'"{key}" must be {_SHAPE_DESCRIPTIONS["list"]}, found {_json_type(value)}')
        elif kind == "source":
            if value not in FINANCIALS_SOURCES:
                problems.append(f'"{key}" must be {_SHAPE_DESCRIPTIONS["source"]}, found {repr(value)[:60]}')
        else:
            raise ValueError(f"unknown state shape kind {kind!r} for key {key!r}")
    if problems:
        raise StateShapeError(f"Cannot use {path}: " + "; ".join(problems) +
                              ". Fix the file by hand or restore it from a backup; the file was not modified.")
    return state


def parse_schema_version(value: object) -> tuple[int, ...]:
    """`"1.10.0"` -> `(1, 10, 0)`. Raises ValueError for anything that is not a MAJOR.MINOR.PATCH string of digits
    -- a non-string (None, a number, a list...), `"1.2"`, `"1.2.3.4"`, `"v1.1.0"`, `" 1.1.0"`, `""`, a negative part."""
    match = _SCHEMA_VERSION_RE.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise ValueError(f"schema_version {value!r} is not a MAJOR.MINOR.PATCH version string")
    return tuple(int(part) for part in match.groups())

_UNSAFE_PATH_CHARS_RE = re.compile(r'[\\/:*?"<>|]')
_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


@overload
def validate_iso_date_str(value: str, field_name: str = "date_str", require_shape: bool = True) -> str: ...


@overload
def validate_iso_date_str(value: object, field_name: str = "date_str", require_shape: bool = True) -> object: ...


def validate_iso_date_str(value: object, field_name: str = "date_str", require_shape: bool = True) -> object:
    """Validate ISO-shaped dates against the calendar.

    Strict callers require the exact YYYY-MM-DD shape and a real calendar date. With
    require_shape=False, a non-shaped value is returned unchanged for callers that
    explicitly need the legacy permissive behavior; state-manager entry points use
    strict validation for every supplied date.
    """
    if not isinstance(value, str) or not _ISO_DATE_RE.fullmatch(value):
        if require_shape:
            raise ValueError(f"{field_name} {value!r} must be a YYYY-MM-DD date")
        return value
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field_name} {value!r} is not a valid calendar date") from exc
    return value


@overload
def _validate_explicit_state_date(value: str) -> str: ...


@overload
def _validate_explicit_state_date(value: None) -> None: ...


def _validate_explicit_state_date(value: str | None) -> str | None:
    """Validate an explicitly supplied state date and report failures as StateError."""
    if value is None:
        return None
    try:
        return validate_iso_date_str(value)
    except ValueError as exc:
        raise StateError(str(exc)) from exc


def _is_valid_iso_date_str(value: str) -> bool:
    try:
        validate_iso_date_str(value)
    except ValueError:
        return False
    return True


LOCK_TIMEOUT_SECONDS = 10
_LOCK_POLL_INTERVAL_SECONDS = 0.05


class _FileLock:
    """A minimal, dependency-free, cross-platform lock guarding one deal's
    read-modify-write against a concurrent write_state()/append_review_trail()
    call for the *same* company/proposal (e.g. two Claude Code sessions, or
    a slash command and a headless orchestrator.py run, both touching the
    same deal at once) -- without it, both reads see the same starting
    state, both compute an update from it, and the second write silently
    clobbers whatever the first one added (no error, no warning).

    Uses exclusive file creation (os.O_CREAT | os.O_EXCL), which is atomic
    on both Windows and POSIX -- no platform-conditional msvcrt/fcntl code
    or third-party dependency needed. Retries with a short poll interval up
    to `timeout` seconds before giving up.
    """

    def __init__(self, target_path: str, timeout: float = LOCK_TIMEOUT_SECONDS) -> None:
        self._lock_path = target_path + ".lock"
        self._timeout = timeout
        self._fd: int | None = None

    def __enter__(self) -> Self:
        deadline = time.monotonic() + self._timeout
        while True:
            try:
                self._fd = os.open(self._lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                return self
            except (FileExistsError, PermissionError) as contention:
                # On Windows, a genuine O_EXCL collision (another thread/
                # process winning the race to create the same lock file a
                # moment earlier) can surface as PermissionError rather than
                # FileExistsError -- NTFS briefly denies access to a file
                # another handle just created before its attributes settle.
                # Treat both identically: back off and retry.
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Could not acquire lock {self._lock_path!r} within {self._timeout}s. "
                        "Either another process is genuinely mid-write, or this is a stale lock "
                        "left behind by a process that crashed while holding it -- if so, it's "
                        "safe to delete the .lock file by hand."
                    ) from contention
                time.sleep(_LOCK_POLL_INTERVAL_SECONDS)

    def __exit__(
        self, exc_type: type[BaseException] | None, exc_val: BaseException | None, exc_tb: TracebackType | None,
    ) -> None:
        if self._fd is not None:
            os.close(self._fd)
        try:
            os.remove(self._lock_path)
        except FileNotFoundError:
            pass


def sanitize_path_component(value: object, field_name: str) -> str:
    """Reject a company/proposal value that isn't safe to use directly as a
    filesystem path component -- a path separator, drive-letter colon, or a
    bare "." /".." traversal segment would otherwise let `os.path.join`
    escape the intended deals/<company>/<proposal>_<date>/ tree entirely
    (on Windows, joining an absolute-looking later component discards every
    path segment before it, rather than raising).
    """
    value = str(value)
    if not value.strip():
        raise ValueError(f"{field_name} must not be empty.")
    if _UNSAFE_PATH_CHARS_RE.search(value) or value in (".", ".."):
        raise ValueError(
            f"{field_name} {value!r} isn't safe to use as a filesystem path "
            "component (no \\ / : * ? \" < > | characters, and not \".\" or \"..\")."
        )
    return value


def _deals_root(base_dir: str | os.PathLike[str] | None) -> str:
    return os.path.join(base_dir, DEALS_DIR) if base_dir else DEALS_DIR


def _matching_dated_folder_dates(company: str, proposal: str, base_dir: str | os.PathLike[str] | None = None) -> list[str]:
    """Date suffixes of exact proposal_YYYY-MM-DD directories, newest last."""
    prefix = f"{proposal}_"
    pattern = os.path.join(
        glob.escape(_deals_root(base_dir)), glob.escape(company), f"{glob.escape(prefix)}*")
    dates = []
    for path in glob.glob(pattern):
        name = os.path.basename(path)
        if os.path.isdir(path) and name.startswith(prefix) and _is_valid_iso_date_str(name[len(prefix):]):
            dates.append(name[len(prefix):])
    return sorted(set(dates))


def _existing_date_str(company: str, proposal: str, base_dir: str | os.PathLike[str] | None = None) -> str | None:
    """Date of the newest folder containing state.json, or None when no deal state exists.

    Export-only folders created by deal_export --date-str do not qualify. A malformed
    but present state.json does qualify so read_state() surfaces its existing corruption
    error instead of silently skipping or overwriting it. Exact proposal/date matching and
    glob escaping prevent prefix-sharing or bracketed names from selecting a different deal.
    """
    dates = [
        date for date in _matching_dated_folder_dates(company, proposal, base_dir=base_dir)
        if os.path.isfile(os.path.join(
            _deals_root(base_dir), company, f"{proposal}_{date}", "state.json"))
    ]
    return dates[-1] if dates else None




def _require_known_company(company: str, base_dir: str | os.PathLike[str] | None = None) -> str:
    """The company's deal folder, or a refusal: starting a review is for a deal that already has a folder.

    A mistyped company name would otherwise quietly become a brand-new deal (issue #268); a deal that has never
    been reviewed starts with /triage or /spread instead.
    """
    company_dir = os.path.join(_deals_root(base_dir), company)
    if not os.path.isdir(company_dir):
        raise StateError(
            f"Refusing to start a review: there is no deal folder for company {company!r}; starting a review "
            "is for a deal that already has one (use /triage or /spread to start a new deal, or check the "
            "spelling); nothing was changed."
        )
    return company_dir


def _require_later_than_newest(company: str, proposal: str, date_str: str, base_dir: str | os.PathLike[str] | None = None) -> None:
    """Refuse a review date that is not strictly later than the newest existing state-bearing review.

    Every other command resumes the newest dated folder, so a review dated earlier would never become active.
    """
    newest_date = _existing_date_str(company, proposal, base_dir=base_dir)
    if newest_date is not None and date_str <= newest_date:
        raise StateError(
            f"Refusing to start review dated {date_str}: it must be strictly later than the newest "
            f"existing state-bearing review ({newest_date}) for this exact company and proposal; "
            "nothing was changed."
        )


def get_review_candidates(
    company: str, proposal: str, date_str: str | None = None, base_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """List eligible earlier review states for an exact company/proposal.

    The dated folder must contain a readable state.json accepted by read_state().
    Export-only folders, impossible folder dates and non-exact proposal names are not
    candidates; an earlier folder whose state.json cannot be read is not offered either, but it is
    reported under `skipped` (date and reason) so that "no earlier review" is never said about a
    review that exists. The company must already have a deal folder, and the date must be strictly
    later than the newest existing review (the same rules as start_review). Read-only.
    """
    if date_str is None:
        date_str = datetime.now().strftime("%Y-%m-%d")
    date_str = _validate_explicit_state_date(date_str)
    company = sanitize_path_component(company, "company")
    proposal = sanitize_path_component(proposal, "proposal")
    _require_known_company(company, base_dir=base_dir)
    _require_later_than_newest(company, proposal, date_str, base_dir=base_dir)

    candidates = []
    skipped = []
    for candidate_date in reversed(_matching_dated_folder_dates(company, proposal, base_dir=base_dir)):
        if candidate_date >= date_str:
            continue
        candidate_path = state_path(company, proposal, date_str=candidate_date, base_dir=base_dir)
        if not os.path.isfile(candidate_path):
            continue
        try:
            candidate_state = read_state(
                company, proposal, date_str=candidate_date, base_dir=base_dir,
            )
        except (OSError, ValueError) as exc:
            # A broken or unusable state file is not an eligible comparison baseline, but it is not silent.
            reason = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            skipped.append({"date": candidate_date, "reason": f"state.json cannot be read: {reason}"})
            continue
        if candidate_state is None:
            # It may have disappeared after the file-existence check.
            continue
        candidates.append({"date": candidate_date, "state_path": candidate_path})

    default_prior_date = candidates[0]["date"] if candidates else None
    return {
        "company": company,
        "proposal": proposal,
        "date": date_str,
        "candidates": candidates,
        "default_prior_date": default_prior_date,
        "skipped": skipped,
    }


def _create_review_folder(target_dir: str, target_state_path: str, state: dict[str, Any]) -> None:
    """Create the dated folder and its single state.json so that a failure leaves nothing behind.

    The state is written to a temporary file in the new folder and moved into place, and if anything fails
    (including an interrupt) the temporary file and the folder this call created are removed again.
    """
    try:
        os.mkdir(target_dir)
    except FileExistsError as exc:
        raise StateError(
            f"Refusing to start review: the dated folder already exists ({target_dir}); nothing was changed."
        ) from exc
    except OSError as exc:
        raise StateError(f"Could not start the review: {exc}; nothing was changed.") from exc
    tmp_path = None
    try:
        tmp_fd, tmp_path = tempfile.mkstemp(dir=target_dir, suffix=".tmp")
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as state_file:
            json.dump(state, state_file, indent=2)
            state_file.write("\n")
        os.replace(tmp_path, target_state_path)
    except BaseException as exc:
        cleaned_up = True
        for leftover in (tmp_path, target_state_path):
            if leftover and os.path.exists(leftover):
                try:
                    os.remove(leftover)
                except OSError:
                    cleaned_up = False
        try:
            os.rmdir(target_dir)
        except OSError:
            cleaned_up = False
        if isinstance(exc, OSError):
            outcome = (
                "the folder this call created was removed and nothing was changed" if cleaned_up
                else f"the new folder {target_dir} could not be removed and should be deleted by hand"
            )
            raise StateError(f"Could not start the review: {exc}; {outcome}.") from exc
        raise


def start_review(
    company: str, proposal: str, date_str: str | None = None, prior_date: str | None = None,
    no_prior: bool = False, base_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Create a fresh dated review state without inheriting any prior review fields.

    The company must already have a deal folder. The new date must be strictly later than every existing
    state-bearing date for this exact company/proposal. A selected prior is a link only: its data is never
    copied. The new dated folder and state.json are never overwritten, the whole decision and creation runs
    under one lock per company/proposal so that two starts cannot both pass the date check, and a failed
    creation leaves nothing behind.
    """
    if no_prior and prior_date is not None:
        raise StateError("--prior-date and --no-prior cannot be used together")
    if date_str is None:
        date_str = datetime.now().strftime("%Y-%m-%d")
    date_str = _validate_explicit_state_date(date_str)
    if prior_date is not None:
        prior_date = _validate_explicit_state_date(prior_date)

    company = sanitize_path_component(company, "company")
    proposal = sanitize_path_component(proposal, "proposal")
    company_dir = _require_known_company(company, base_dir=base_dir)
    target_state_path = state_path(company, proposal, date_str=date_str, base_dir=base_dir)
    target_dir = os.path.dirname(target_state_path)

    with _FileLock(os.path.join(company_dir, f"{proposal}.start"), timeout=LOCK_TIMEOUT_SECONDS):
        if os.path.lexists(target_dir):
            raise StateError(
                f"Refusing to start review: the dated folder already exists for {company!r} / "
                f"{proposal!r} on {date_str}; nothing was changed."
            )
        report = get_review_candidates(company, proposal, date_str=date_str, base_dir=base_dir)
        eligible_dates = {item["date"] for item in report["candidates"]}
        if prior_date is not None:
            if prior_date >= date_str:
                raise StateError(
                    f"Prior review date {prior_date} is not eligible: it must be earlier than the new review date "
                    f"{date_str}; nothing was changed."
                )
            if prior_date not in eligible_dates:
                raise StateError(
                    f"Prior review date {prior_date} is not eligible for exact company {company!r} and proposal "
                    f"{proposal!r}: no valid state.json exists in that exact dated folder; nothing was changed."
                )
            linked_date = prior_date
            message = f"Started a fresh review linked to the explicitly selected prior review dated {linked_date}."
        elif no_prior:
            linked_date = None
            message = "Started a fresh review without a prior link by request (--no-prior)."
        else:
            linked_date = report["default_prior_date"]
            if linked_date is None:
                message = "Started a fresh review without a prior link because no eligible earlier review was found."
            else:
                message = f"Started a fresh review linked to the nearest earlier review dated {linked_date}."

        state = {
            "company": company,
            "proposal": proposal,
            "date": date_str,
            "schema_version": SCHEMA_VERSION,
        }
        if linked_date is not None:
            state["prior_review_date"] = linked_date
        _create_review_folder(target_dir, target_state_path, state)

    return {
        "started": True,
        "state_path": target_state_path,
        "date": date_str,
        "prior_review_date": linked_date,
        "linked": linked_date is not None,
        "message": message,
    }


def _normalize_proposal_for_suggestion(proposal: str) -> str:
    """Normalize only case and runs of whitespace/hyphens for advisory near matches."""
    return re.sub(r"[\s-]+", " ", proposal.casefold()).strip()


def find_deal(company: str, proposal: str, base_dir: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Read-only exact deal lookup with normalization-only advisory candidates.

    A matching dated folder counts when its state.json is present, even when
    the file is corrupt; the normal read path remains responsible for raising
    that established error. Suggestions only consider valid dated folders
    with state.json, and never resolve/select a non-exact proposal.
    """
    company = sanitize_path_component(company, "company")
    proposal = sanitize_path_component(proposal, "proposal")
    date_str = _existing_date_str(company, proposal, base_dir=base_dir)
    if date_str is not None:
        return {
            "record_found": True,
            "state_path": state_path(company, proposal, date_str=date_str, base_dir=base_dir),
            "date": date_str,
        }

    company_dir = os.path.join(_deals_root(base_dir), company)
    company_folder_exists = os.path.isdir(company_dir)
    candidates_by_proposal: dict[str, dict[str, str]] = {}
    if company_folder_exists:
        requested_key = _normalize_proposal_for_suggestion(proposal)
        with os.scandir(company_dir) as entries:
            for entry in entries:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                parts = entry.name.rsplit("_", 1)
                if len(parts) != 2:
                    continue
                candidate_proposal, candidate_date = parts
                if not _is_valid_iso_date_str(candidate_date):
                    continue
                if candidate_proposal == proposal:
                    continue
                if _normalize_proposal_for_suggestion(candidate_proposal) != requested_key:
                    continue
                candidate_path = os.path.join(entry.path, "state.json")
                if not os.path.isfile(candidate_path):
                    continue
                previous = candidates_by_proposal.get(candidate_proposal)
                if previous is None or candidate_date > previous["date"]:
                    candidates_by_proposal[candidate_proposal] = {
                        "proposal": candidate_proposal,
                        "date": candidate_date,
                        "state_path": candidate_path,
                    }

    near_misses = sorted(
        candidates_by_proposal.values(),
        key=lambda item: (item["proposal"].casefold(), item["proposal"]),
    )
    return {
        "record_found": False,
        "company_folder_exists": company_folder_exists,
        "near_misses": near_misses,
    }


def existing_state_date_str(company: str, proposal: str, base_dir: str | os.PathLike[str] | None = None) -> str | None:
    """Public form of _existing_date_str(): the date of this deal's newest folder that holds a state.json, or None
    when the deal has no state anywhere. Lets an exporter tell "a brand-new deal" from "a deal whose state is in
    another dated folder"."""
    return _existing_date_str(company, proposal, base_dir=base_dir)


def resolve_export_date_str(company: str, proposal: str, date_str: str | None = None, base_dir: str | os.PathLike[str] | None = None) -> str:
    """Choose a standalone export folder without changing state discovery.

    An explicit date wins. Otherwise prefer the newest state-bearing folder so output
    stays with the active deal. If no state exists, reuse the newest existing date-shaped
    output folder (the export CLI's historical behavior); if none exists, use today.
    """
    if date_str:
        return date_str
    state_date = _existing_date_str(company, proposal, base_dir=base_dir)
    if state_date:
        return state_date
    dates = _matching_dated_folder_dates(company, proposal, base_dir=base_dir)
    return dates[-1] if dates else datetime.now().strftime("%Y-%m-%d")

def _resolve_date_str(
    company: str, proposal: str, date_str: str | None = None, base_dir: str | os.PathLike[str] | None = None, new_review: bool = False,
) -> str:
    if date_str is not None:
        return _validate_explicit_state_date(date_str)
    if new_review:
        # Force today's date rather than resuming the most recent existing
        # folder -- e.g. a new annual review for the same company/proposal
        # must not silently merge into last year's state.json (stale PD/LGD,
        # financials, policy_state). Callers that run a new review resolve
        # this once and pass the concrete date everywhere, including to
        # deal_export.export_deal() (issue #97).
        return datetime.now().strftime("%Y-%m-%d")
    return _existing_date_str(company, proposal, base_dir=base_dir) or datetime.now().strftime("%Y-%m-%d")


def resolve_date_str(
    company: str, proposal: str, date_str: str | None = None, base_dir: str | os.PathLike[str] | None = None, new_review: bool = False,
) -> str:
    """Public wrapper around _resolve_date_str() -- for a caller (e.g.
    orchestrator.py's run_pipeline()) that needs to resolve this deal's
    dated-folder date *once* and then pass that concrete value to every
    subsequent read_state()/write_state()/append_review_trail()/
    state_path() call via their existing `date_str` parameter, rather than
    re-deriving it at each call site via `new_review=new_review`.

    Re-deriving per call site is fragile: every one of those functions'
    own `new_review` resolution is independent, so a call site that forgets
    to pass `new_review=new_review` (or, like append_review_trail() before
    this function existed, has no `new_review` parameter to pass at all)
    silently falls back to auto-discovering the most recent existing dated
    folder instead of forcing today's -- exactly the "new annual review
    silently merges into last year's state" bug `new_review` exists to
    prevent, now reintroduced at the one call site that got missed. Only
    the *first* resolution in a run should ever pass `new_review`; every
    later call in that same run should pass the concrete `date_str` this
    returns instead, so there is no second flag to forget.
    """
    return _resolve_date_str(company, proposal, date_str=date_str, base_dir=base_dir, new_review=new_review)


def state_path(
    company: str, proposal: str, date_str: str | None = None, base_dir: str | os.PathLike[str] | None = None, new_review: bool = False,
) -> str:
    """Path to this deal's state.json, resolved the same way deal_export.py
    resolves its output directory: deals/<Company>/<Proposal>_<Date>/ --
    except that an explicit `date_str` isn't required to find an existing
    file; see the module docstring.

    `new_review=True` forces today's date instead of auto-resuming the most
    recent existing dated folder for this company/proposal -- see
    _resolve_date_str(). Ignored if `date_str` is given explicitly.

    `company`/`proposal` are sanitized here -- the one place every other
    function in this module (and deal_export.py, via its own call) routes
    through -- since they're used directly as path components below. An
    explicitly-passed `date_str` must first be a real calendar date in exact
    YYYY-MM-DD form, then is sanitized as a path component; an auto-resolved
    one (the common case -- see _resolve_date_str()) is always either today's
    own ISO-format date or discovered from a valid existing directory name.
    """
    date_str = _validate_explicit_state_date(date_str)
    company = sanitize_path_component(company, "company")
    proposal = sanitize_path_component(proposal, "proposal")
    if date_str is not None:
        date_str = sanitize_path_component(date_str, "date_str")
    date_str = _resolve_date_str(company, proposal, date_str=date_str, base_dir=base_dir, new_review=new_review)
    return os.path.join(_deals_root(base_dir), company, f"{proposal}_{date_str}", "state.json")


def read_state(
    company: str, proposal: str, date_str: str | None = None, base_dir: str | os.PathLike[str] | None = None, new_review: bool = False,
    keys: Iterable[str] | dict[str, str] | None = (),
) -> dict[str, Any] | None:
    """Return the parsed state.json dict for this deal, or None if it doesn't exist yet.

    Raises ValueError (not a raw json.JSONDecodeError) if the file exists
    but is corrupted -- most likely left partial by an interrupted write --
    rather than either crashing with an opaque traceback or, worse, silently
    treating corrupted-but-present data as "no state yet" (which write_state()
    would then happily overwrite, permanently losing whatever was still
    readable).

    `new_review=True` forces today's date instead of auto-resuming the most
    recent existing dated folder -- see _resolve_date_str(). A caller
    starting a genuinely new annual review under the same company/proposal
    should pass this so it reads back `None` (nothing yet exists for
    today's fresh folder) rather than last year's stale state.

    A deal folder written before SCHEMA_VERSION existed has no
    "schema_version" key at all -- callers must never assume the key is
    present. Rather than leave that as an unhandled absence for every
    caller to guard against separately, it's normalized here: the returned
    dict always has a "schema_version" key, defaulting to
    LEGACY_SCHEMA_VERSION when the file itself doesn't carry one.

    The top level must be a JSON object, or StateShapeError is raised. `keys` (default none) names the keys
    the caller is about to rely on; they are checked with validate_state() so a wrongly-typed value fails here, naming
    the key, instead of as an opaque AttributeError/TypeError later. A corrupt file is a StateShapeError too.
    """
    date_str = _validate_explicit_state_date(date_str)
    path = state_path(company, proposal, date_str=date_str, base_dir=base_dir, new_review=new_review)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        try:
            state: dict[str, Any] = json.load(f)
        except (json.JSONDecodeError, UnicodeDecodeError, RecursionError) as e:
            # Not valid UTF-8 JSON (a UTF-16 file from PowerShell's `>`, say) or nested absurdly deep: the file's
            # fault, reported like any other unusable state rather than as a traceback.
            detail = e if isinstance(e, json.JSONDecodeError) else f"{type(e).__name__}: {str(e)[:80]}"
            raise StateShapeError(
                f"state.json at {path} is corrupted and could not be parsed ({detail}). "
                "It may have been left partial by an interrupted write. Restore it "
                "from a backup or fix it by hand before continuing."
            ) from e
    try:
        validate_finite_state_numbers(state, path=path)
    except NonFiniteNumberError as exc:
        raise StateShapeError(
            f"state.json at {path} contains {exc}. Fix it by hand or restore it from a backup; nothing was changed."
        ) from exc
    validate_state(state, keys=keys, path=path)
    state.setdefault("schema_version", LEGACY_SCHEMA_VERSION)
    return state


def write_state(
    company: str, proposal: str, date_str: str | None = None, base_dir: str | os.PathLike[str] | None = None, new_review: bool = False,
    merge_inputs: Mapping[str, Any] | None = None, expect_inputs: Mapping[str, Any] | None = None,
    require_existing: bool = False, **fields: Any,
) -> dict[str, Any]:
    """Merge `fields` into this deal's state.json (if any) and write it back.

    `merge_inputs` updates only the named keys of the recorded `inputs` object, read and written under the same
    lock as the rest of the write, so a concurrent change to another input is never overwritten by a stale copy
    (issue #599). `expect_inputs` names recorded inputs the caller relied on but is not writing: under the same lock
    each must still equal the value the caller read, otherwise `InputsChangedError` is raised and nothing is written.
    Do not pass `inputs=` as well. `require_existing=True` makes the write refuse, under the same lock, when the
    state file is not there: a caller that resumed an existing review must never recreate it empty if it vanished
    after the caller looked (`InputsChangedError`, nothing written; CG623-13).

    Creates deals/<Company>/<Proposal>_<Date>/ if it doesn't exist yet --
    reusing an existing dated folder for this company/proposal when
    `date_str` isn't given, rather than always creating a new one dated
    today. `company`, `proposal`, and `date` are always kept in sync
    automatically.

    `new_review=True` forces today's date instead of auto-resuming the most
    recent existing dated folder -- see _resolve_date_str(). Use this for a
    genuinely new annual review under the same company/proposal, so it gets
    its own fresh dated folder (and, paired with `read_state(...,
    new_review=True)`, doesn't inherit stale PD/LGD/financials/policy_state
    from a prior year's folder) rather than silently merging into it.

    The merge is a shallow dict.update(): a fresh `financials={...}` replaces
    the whole financials dict rather than merging inside it, and a fresh
    `steps_completed=[...]` replaces the whole list. Callers that want to
    extend a nested dict or list should read_state() first, build the full
    updated value themselves, and pass that back.

    Returns the full state dict that was written.
    """
    # Reject invalid dates before any path handling or directory creation.
    date_str = _validate_explicit_state_date(date_str)
    if merge_inputs is not None and "inputs" in fields:
        raise StateShapeError("Refusing to write state.json: pass either inputs or merge_inputs, not both.")

    # Reject invalid numeric values before path creation or state mutation.
    try:
        validate_finite_state_numbers(fields, path="state update")
    except NonFiniteNumberError as exc:
        raise StateShapeError(
            f"Refusing to write state.json: {exc}. No state was changed."
        ) from exc

    # Sanitize before the first direct use below (_resolve_date_str's own
    # os.path.join) -- state_path() sanitizes again for its own join, but
    # that's just a redundant, harmless re-validation of the same strings.
    company = sanitize_path_component(company, "company")
    proposal = sanitize_path_component(proposal, "proposal")
    if date_str is not None:
        date_str = sanitize_path_component(date_str, "date_str")

    date_str = _resolve_date_str(company, proposal, date_str=date_str, base_dir=base_dir, new_review=new_review)
    path = state_path(company, proposal, date_str=date_str, base_dir=base_dir)
    _refuse_if_vanished(path, require_existing)   # before creating the folder, so a refusal leaves nothing behind
    os.makedirs(os.path.dirname(path), exist_ok=True)

    with _FileLock(path):
        if require_existing and not os.path.isfile(path):
            raise InputsChangedError(
                "the review being resumed was removed after it was found; nothing was written. Rerun the command.")
        if merge_inputs is None and expect_inputs is None:
            return _merge_and_write(path, company, proposal, date_str, base_dir, fields)
        return _merge_and_write(path, company, proposal, date_str, base_dir, fields,
                                merge_inputs=merge_inputs, expect_inputs=expect_inputs)


def _refuse_if_vanished(path: str, require_existing: bool) -> None:
    """The `require_existing` refusal made before any folder is created (CG623-16); the same check is repeated under
    the lock, because a state can still vanish between this call and the lock."""
    if require_existing and not os.path.isfile(path):
        raise InputsChangedError(
            "the review being resumed was removed after it was found; nothing was written. Rerun the command.")


def _check_schema_version_is_writable(recorded: object, path: str) -> None:
    """Refuse (before anything is touched) to overwrite a state this code cannot safely own: one recorded as NEWER
    than SCHEMA_VERSION would be stamped back down to this version, losing the fact that it holds newer-shaped data
    (issue #170); one whose version cannot be parsed cannot be compared at all. Equal, older, and absent (read_state
    reports a missing key as LEGACY_SCHEMA_VERSION) are written and upgraded as before."""
    try:
        recorded_version = parse_schema_version(recorded)
    except ValueError as exc:
        raise SchemaVersionError(
            f"Refusing to write {path}: {exc}. Fix or remove the \"schema_version\" value by hand "
            f"(this code writes version {SCHEMA_VERSION}); nothing was changed.") from exc
    if recorded_version > parse_schema_version(SCHEMA_VERSION):
        raise SchemaVersionError(
            f"Refusing to write {path}: it was written by a newer framework (schema_version {recorded}) than "
            f"this one supports ({SCHEMA_VERSION}); writing would downgrade it. Update this checkout of the framework "
            "instead; nothing was changed.")


def _same_json_value(left: object, right: object) -> bool:
    """Equality that keeps the JSON type: 0 is not False, 1 is not True, 1 is not 1.0, recursively in containers."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_same_json_value(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_same_json_value(a, b) for a, b in zip(left, right, strict=True))
    return left == right


def _merge_and_write(
    path: str, company: str, proposal: str, date_str: str, base_dir: str | os.PathLike[str] | None,
    fields: dict[str, Any], merge_inputs: Mapping[str, Any] | None = None,
    expect_inputs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The actual read-modify-write, factored out so both write_state() and
    append_review_trail() can hold one _FileLock across their *entire*
    read-modify-write -- including, for append_review_trail(), the read and
    review_trail-list-build step that happens before this is called -- while
    this helper itself never acquires the lock (it would deadlock retrying
    to acquire a lock its own caller is already holding).
    """
    state = read_state(company, proposal, date_str=date_str, base_dir=base_dir) or {}
    # No file yet (state == {}) has no version either; that is a fresh deal, not a malformed one. An existing file's
    # missing key already reads back as LEGACY_SCHEMA_VERSION; an explicit null stays None and is refused below.
    _check_schema_version_is_writable(state.get("schema_version", LEGACY_SCHEMA_VERSION), path)
    if expect_inputs:
        recorded = state.get("inputs")
        recorded = recorded if isinstance(recorded, dict) else {}
        for key, expected in expect_inputs.items():
            if key not in recorded or not _same_json_value(recorded[key], expected):
                raise InputsChangedError(
                    f"recorded input {key!r} changed after it was read ({expected!r} -> {recorded.get(key)!r}); "
                    "nothing was written. Rerun the command.")
    state["company"] = company
    state["proposal"] = proposal
    state["date"] = date_str
    state["schema_version"] = SCHEMA_VERSION
    state.update(fields)
    if merge_inputs is not None:
        current_inputs = state.get("inputs")
        if current_inputs is not None and not isinstance(current_inputs, dict):
            raise StateShapeError(
                f'Refusing to write state.json: "inputs" must be an object, found {_json_type(current_inputs)}; '
                "nothing was written.")
        merged_inputs = dict(current_inputs) if isinstance(current_inputs, dict) else {}
        merged_inputs.update(merge_inputs)
        state["inputs"] = merged_inputs
    try:
        validate_finite_state_numbers(state, path=path)
    except NonFiniteNumberError as exc:
        raise StateShapeError(
            f"Refusing to write state.json: {exc}. No state was changed."
        ) from exc

    # Atomic: write to a temp file in the same directory (so os.replace() is
    # a same-filesystem rename, not a cross-device copy) and swap it into
    # place, rather than truncating state.json directly. A crash, Ctrl+C, or
    # power loss mid-write then leaves the temp file damaged and state.json
    # untouched, instead of leaving state.json itself half-written and
    # unreadable by every subsequent read_state() call for this deal.
    tmp_fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp_path, path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise

    return state


def append_review_trail(
    company: str, proposal: str, verdict: str, notes: str | None = None, timestamp: str | None = None,
    date_str: str | None = None, base_dir: str | os.PathLike[str] | None = None, require_existing: bool = False,
    **extra_fields: Any,
) -> dict[str, Any]:
    """Append one entry to this deal's append-only `review_trail`, and set
    `review_verdict` to this iteration's verdict as a "latest verdict"
    convenience field.

    write_state()'s shallow merge would silently replace the whole
    review_trail list if a caller just passed a fresh `review_trail=[...]`
    -- since /assemble loops /review until APPROVED, that was losing every
    intermediate REJECTED verdict and its revision notes as soon as the
    next iteration wrote state. This reads the existing trail first (`[]`
    if there isn't one yet), appends, and writes the full list back, so
    `review_trail` is always the deal's complete audit history regardless
    of how many review iterations it took.

    `iteration` is always `len(existing review_trail) + 1`, so it's correct
    whether this is orchestrator.py's one-shot audit call or one loop of
    /assemble -> /review. Any `extra_fields` are merged in on the same
    write (e.g. `deal_type`, `steps_completed`), exactly like write_state().

    `require_existing=True` refuses, under the same lock, when the state file is no longer there, so a run that
    resumed or created a review never recreates it empty after it vanished (`InputsChangedError`; CG623-14).

    Returns the full state dict that was written.
    """
    date_str = _validate_explicit_state_date(date_str)
    timestamp = timestamp or datetime.now().isoformat()

    company = sanitize_path_component(company, "company")
    proposal = sanitize_path_component(proposal, "proposal")
    if date_str is not None:
        date_str = sanitize_path_component(date_str, "date_str")
    date_str = _resolve_date_str(company, proposal, date_str=date_str, base_dir=base_dir)
    path = state_path(company, proposal, date_str=date_str, base_dir=base_dir)
    _refuse_if_vanished(path, require_existing)
    os.makedirs(os.path.dirname(path), exist_ok=True)

    # The read (existing trail) and the write must happen under the *same*
    # lock acquisition -- two concurrent calls each locking only around
    # write_state()'s own internal read-modify-write would still race here,
    # since each would have already computed its `trail` from an unlocked
    # read taken before either write happened, and the second write would
    # clobber the first's appended entry with its own stale-based list.
    with _FileLock(path):
        if require_existing and not os.path.isfile(path):
            raise InputsChangedError(
                "the review being resumed was removed after it was found; nothing was written. Rerun the command.")
        existing = read_state(company, proposal, date_str=date_str, base_dir=base_dir, keys=("review_trail",)) or {}
        trail = list(existing.get("review_trail") or [])
        trail.append({
            "iteration": len(trail) + 1,
            "verdict": verdict,
            "notes": notes,
            "timestamp": timestamp,
        })
        fields = dict(extra_fields, review_verdict=verdict, review_trail=trail)
        return _merge_and_write(path, company, proposal, date_str, base_dir, fields)


def export_reviewer_view(company: str, proposal: str, base_dir: str | os.PathLike[str] | None = None) -> dict[str, str]:
    """Write derived review-only copies beside a deal's state.json.

    The source of truth remains state.json. These files are a convenience for
    the interactive Reviewer, not records for any other script to consume.
    Validate the entire state and its schema version before creating or
    replacing either derived file.
    """
    source_path = state_path(company, proposal, base_dir=base_dir)
    state = read_state(company, proposal, base_dir=base_dir)
    if state is None:
        raise StateShapeError(
            f"Cannot export the Reviewer view: no state.json exists at {source_path}; nothing was written.")

    validate_state(state, path=source_path)
    _check_schema_version_is_writable(state.get("schema_version", LEGACY_SCHEMA_VERSION), source_path)

    review_trail = state.get("review_trail") or []
    state_for_review = dict(state)
    state_for_review.pop("review_trail", None)
    state_for_review.pop("review_verdict", None)

    review_view_dir = os.path.join(os.path.dirname(source_path), "review_view")
    state_for_review_path = os.path.join(review_view_dir, "state_for_review.json")
    review_trail_path = os.path.join(review_view_dir, "review_trail.json")
    os.makedirs(review_view_dir, exist_ok=True)
    with open(state_for_review_path, "w", encoding="utf-8") as f:
        json.dump(state_for_review, f, indent=2)
    with open(review_trail_path, "w", encoding="utf-8") as f:
        json.dump(review_trail, f, indent=2)

    return {"state_for_review": state_for_review_path, "review_trail": review_trail_path}


def required_steps_completed(steps_completed: Iterable[str] | None, required: Iterable[str]) -> list[str]:
    """Return the subset of `required` that is missing from `steps_completed`
    (empty list if nothing is missing).

    This exists so step-order enforcement (e.g. "don't let /assemble draft
    before /spread has run") can be a code-level check against state.json's
    recorded `steps_completed`, rather than living purely in a slash
    command's prose instructions -- prose enforcement is easy for a session
    to drift past (a compacted conversation, a resumed session, a user who
    insists they already ran the step). This function stays a pure list
    comparison with no opinion on *which* steps are required for which
    command -- that's a policy call left to the caller (see
    .claude/commands/assemble.md, which currently hard-requires only
    "spread" and deliberately leaves "triage"/"collateral" as prompt-level
    reminders rather than hard gates, since a deal can legitimately have no
    collateral or skip triage in favor of user-supplied info).

    Order-preserving and duplicate-tolerant: iterates `required` in the
    order given (so the caller's own list order is what a human sees when
    this is printed) and includes an entry at most once even if `required`
    itself repeats it.
    """
    completed = set(steps_completed or [])
    missing = []
    for step in required:
        if step not in completed and step not in missing:
            missing.append(step)
    return missing


if __name__ == "__main__":
    from textio import configure_stdio
    configure_stdio()
    parser = argparse.ArgumentParser(
        description="Manage a deal's persisted state without an Anthropic dependency. "
                    "--find is a read-only exact lookup; --review-candidates lists eligible earlier reviews; "
                    "--start-review creates a fresh state with an optional prior-review link; --check-steps "
                    "reports missing required steps; --export-reviewer-view separates review history; "
                    "--record-group-basis records source and perimeter metadata; "
                    "--register-entity-record registers one subsidiary, parent or guarantor's own input record."
    )
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--find", action="store_true",
                       help="Read-only exact deal lookup with advisory normalized near matches.")
    modes.add_argument("--review-candidates", action="store_true",
                       help="Read-only list of valid earlier reviews for the exact company and proposal.")
    modes.add_argument("--start-review", action="store_true",
                       help="Create a new review state without copying any prior-review content.")
    modes.add_argument("--check-steps", action="store_true",
                       help="Report which required steps are missing from steps_completed.")
    modes.add_argument("--export-reviewer-view", action="store_true",
                       help="Write state_for_review.json and review_trail.json under review_view/.")
    modes.add_argument("--record-group-basis", action="store_true",
                       help="Record metadata for borrower-supplied consolidated group accounts on an existing deal.")
    modes.add_argument("--register-entity-record", action="store_true",
                       help="Register one entity's own figures and metadata on an existing deal.")
    parser.add_argument("--company", required=True)
    parser.add_argument("--proposal", required=True)
    parser.add_argument("--date",
                        help="YYYY-MM-DD, defaults to today: the review date with --start-review and --review-candidates; the perimeter-confirmation date with --record-group-basis or --register-entity-record.")
    parser.add_argument("--group-basis-file",
                        help="UTF-8 JSON object with group-basis metadata, used only with --record-group-basis.")
    parser.add_argument("--entity-record-file",
                        help="UTF-8 JSON object for one entity record, used only with --register-entity-record.")
    parser.add_argument("--perimeter-confirmed", action="store_true",
                        help="Explicitly confirm the perimeter as an analyst; required with --record-group-basis or --register-entity-record.")
    prior = parser.add_mutually_exclusive_group()
    prior.add_argument("--prior-date",
                       help="Explicit earlier review date to link when starting a review.")
    prior.add_argument("--no-prior", action="store_true",
                       help="Start without a prior link, even when earlier reviews exist.")
    parser.add_argument("--required",
                        help="Comma-separated list of steps that must appear in this deal's "
                             "steps_completed, e.g. spread,collateral")
    args = parser.parse_args()

    if args.find or args.check_steps or args.export_reviewer_view:
        if args.date is not None:
            parser.error("--date is only valid with --review-candidates or --start-review")
        if args.prior_date is not None or args.no_prior:
            parser.error("--prior-date and --no-prior are only valid with --start-review")
    if args.review_candidates and (args.prior_date is not None or args.no_prior):
        parser.error("--prior-date and --no-prior are only valid with --start-review")
    if args.record_group_basis or args.register_entity_record:
        if args.prior_date is not None or args.no_prior:
            parser.error("--prior-date and --no-prior are only valid with --start-review")
        if args.required is not None:
            parser.error("--required is only valid with --check-steps")
        if args.record_group_basis and args.entity_record_file is not None:
            parser.error("--entity-record-file is only valid with --register-entity-record")
        if args.register_entity_record and args.group_basis_file is not None:
            parser.error("--group-basis-file is only valid with --record-group-basis")
    elif args.group_basis_file is not None or args.entity_record_file is not None or args.perimeter_confirmed:
        parser.error(
            "--group-basis-file, --entity-record-file and --perimeter-confirmed are only valid with "
            "--record-group-basis or --register-entity-record"
        )

    if args.find:
        try:
            report = find_deal(args.company, args.proposal)
        except (OSError, ValueError) as exc:
            sys.exit(f"error: {exc}")
        print(json.dumps(report, indent=2))
    elif args.check_steps:
        if args.required is None:
            parser.error("--required is required with --check-steps")
        required = [s.strip() for s in args.required.split(",") if s.strip()]
        try:
            state = read_state(args.company, args.proposal, keys=("steps_completed",)) or {}
        except (OSError, ValueError) as exc:
            sys.exit(f"error: {exc}")    # unreadable state or unsafe names are errors, not a "missing steps" result
        missing = required_steps_completed(state.get("steps_completed") or [], required)
        print(json.dumps({"missing_steps": missing, "ok": len(missing) == 0}, indent=2))
    elif args.export_reviewer_view:
        try:
            paths = export_reviewer_view(args.company, args.proposal)
        except (OSError, ValueError) as exc:
            sys.exit(f"error: {exc}")
        print(json.dumps(paths, indent=2))
    elif args.record_group_basis:
        if not args.group_basis_file:
            sys.exit("error: --group-basis-file is required with --record-group-basis")
        try:
            report = record_group_basis(
                args.company, args.proposal, args.group_basis_file,
                perimeter_confirmed=args.perimeter_confirmed, date_str=args.date,
            )
        except (OSError, ValueError) as exc:
            sys.exit(f"error: {exc}")
        print(json.dumps(report))
    elif args.register_entity_record:
        if not args.entity_record_file:
            sys.exit("error: --entity-record-file is required with --register-entity-record")
        try:
            report = record_entity_record(
                args.company, args.proposal, args.entity_record_file,
                perimeter_confirmed=args.perimeter_confirmed, date_str=args.date,
            )
        except (OSError, ValueError) as exc:
            sys.exit(f"error: {exc}")
        print(json.dumps(report))
    elif args.review_candidates:
        try:
            report = get_review_candidates(args.company, args.proposal, date_str=args.date)
        except (OSError, ValueError) as exc:
            sys.exit(f"error: {exc}")
        print(json.dumps(report, indent=2))
    else:
        try:
            report = start_review(
                args.company, args.proposal, date_str=args.date,
                prior_date=args.prior_date, no_prior=args.no_prior,
            )
        except (OSError, ValueError) as exc:
            sys.exit(f"error: {exc}")
        print(json.dumps(report, indent=2))
