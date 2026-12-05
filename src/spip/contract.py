"""Adapter between the engine's internals and the team's output contract (PR #1).

Source of truth: docs/API.md + config/metrics.yaml.
Input accepts either the team's long CSV (metric_code / standardised_value /
comparability_status) or the engine's own long format. Output is their
SPIPCanonicalAnalyticsOutput. The engine receives an in-memory DataFrame.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from .gap_analysis import analyse_frame
from .boundaries import boundary_kinds, is_benchmarkable, quality_for, validate_boundaries
from .metrics import (
    MetricRegistry,
    UnknownMetricError,
)
from .peers import load_peer_rules
from .schemas import ReportingScope

# Team CSV columns that identify their format.
THEIR_COLUMNS = ("metric_code", "reporting_year", "standardised_value", "reporting_scope")
# Disclosed but not benchmarkable (per data_handoff.md / contract enum).
NOT_COMPARABLE_INPUT = frozenset({"BOUNDARY_MISMATCH", "ANOMALY_FLAGGED", "COMBINED_METERING", "SPECIAL_USE_ISOLATED"})
COMPARABLE_INPUT = frozenset({"COMPARABLE", "UNIT_CONVERTED"})
UNIT_CONVERTED = "UNIT_CONVERTED"


class ContractInputError(ValueError):
    """Input metric_code is not declared in the metric dictionary."""


class EntityNotFound(ValueError):
    """Target entity / reporting period is absent from the dataset."""


def _is_their_format(df: pd.DataFrame) -> bool:
    return set(THEIR_COLUMNS) <= set(df.columns)


def _validate_metric_codes(df: pd.DataFrame, registry: MetricRegistry) -> None:
    if not _is_their_format(df):
        return
    for code in sorted(set(df["metric_code"].dropna())):
        try:
            registry.spec(str(code))
        except UnknownMetricError:
            raise ContractInputError(
                f"unknown metric_code {code!r} (not in metric dictionary)"
            ) from None


def _engine_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Adapt the observation table to the engine's in-memory long format.

    Non-benchmarkable rows retain entity metadata but have no engine value.
    """
    ok = is_benchmarkable(df)
    body = df.copy()
    body.loc[~ok, "standardised_value"] = float("nan")
    eng = pd.DataFrame(
        {
            "entity_id": body["entity_id"].astype(str),
            "scope": body["reporting_scope"].astype(str).str.lower(),
            "reporting_period": body["reporting_year"].astype(str),
            "region": body["region"],
            "property_type": body["property_type"],
            "metric": body["metric_code"].astype(str),
            "value": body["standardised_value"].astype(float),
            "unit": body["canonical_unit"].astype(str),
        }
    )
    eng["measurement_boundary"] = boundary_kinds(body)
    parent_ids = body.get("parent_entity_id", pd.Series(None, index=body.index, dtype=object))
    eng["measurement_group_id"] = parent_ids.where(parent_ids.notna() & parent_ids.ne(""), body["entity_id"]).astype(str)
    eng["certification"] = None
    eng["source"] = body["source_reference"] if "source_reference" in df.columns else None
    for col in ("region", "property_type", "source"):
        # Engine schema is Optional[str]; float NaN would fail validation.
        eng[col] = eng[col].astype(object).where(pd.notna(eng[col]), None)

    return eng


def _target_rows(df: pd.DataFrame, entity_id: str, period: str, their: bool) -> pd.DataFrame:
    col = "reporting_year" if their else "reporting_period"
    if col not in df.columns or "entity_id" not in df.columns:
        return df.iloc[0:0]
    mask = (df["entity_id"].astype(str) == entity_id) & (df[col].astype(str) == period)
    return df[mask]


def _to_contract(
    result: dict,
    df: pd.DataFrame,
    entity_id: str,
    registry: MetricRegistry,
    peer_rules_path: str | Path,
    tenant_id: str | None = None,
) -> dict:
    their = _is_their_format(df)
    rows = _target_rows(df, entity_id, result["reporting_period"], their)

    name = tenant = prop = region = None
    statuses: dict[str, str] = {}
    qualities: dict[str, dict] = {}
    converted_in: set[str] = set()  # metrics whose raw_unit differs from canonical
    values: dict[str, tuple[float, float]] = {}  # code -> (canonical value, factor)

    for _, r in rows.iterrows():
        if their:
            code = str(r.get("metric_code"))
            if not name and isinstance(r.get("entity_name"), str):
                name = r["entity_name"]
            if not tenant and isinstance(r.get("tenant_id"), str):
                tenant = r["tenant_id"]
            st = r.get("comparability_status")
            if code not in statuses and isinstance(st, str):
                statuses[code] = st
            raw, unit = r.get("standardised_value"), r.get("canonical_unit")
            qualities[code] = quality_for(r)
            raw_unit = r.get("raw_unit")
            if isinstance(raw_unit, str) and isinstance(unit, str) and raw_unit != unit:
                converted_in.add(code)
        else:
            code = str(r.get("metric"))
            raw, unit = r.get("value"), r.get("unit")
            qualities[code] = quality_for({
                'standardised_value': raw, 'canonical_unit': unit,
                'comparability_status': 'COMPARABLE' if pd.notna(raw) else 'INCOMPLETE_DATA',
                'source_reference': r.get('source'), 'raw_value': raw, 'raw_unit': unit,
            })
        if prop is None and isinstance(r.get("property_type"), str):
            prop = r["property_type"]
        if region is None and isinstance(r.get("region"), str):
            region = r["region"]
        if not isinstance(unit, str) or raw is None or pd.isna(raw):
            continue
        try:
            spec = registry.spec(code)
            values[code] = (float(raw) * spec.factors[unit], spec.factors[unit])
        except (UnknownMetricError, KeyError):
            pass

    min_n = result["provenance"]["min_peer_size"]
    metrics = []
    for e in result["metrics"]:
        code = e["metric"]
        spec = registry.spec(code)
        unit = spec.canonical_unit
        st_in = statuses.get(code)
        quality = qualities.get(code, quality_for({}))
        parent = quality['parent_entity_id']
        if their and parent:
            parent_rows = _target_rows(df, parent, result['reporting_period'], True)
            parent_rows = parent_rows[parent_rows['metric_code'].astype(str) == code]
            parent_quality = quality_for(parent_rows.iloc[-1]) if len(parent_rows) else quality_for({})
            quality['parent_observation'] = {
                'entity_id': parent, 'reporting_year': int(result['reporting_period']),
                'reported_value': parent_quality['reported_value'], 'reported_unit': parent_quality['reported_unit'],
                'source_location': parent_quality['source_location'],
                'benchmark_eligible': bool(is_benchmarkable(parent_rows).any()) if len(parent_rows) else False,
            }
        else:
            quality['parent_observation'] = None
        if code in values:
            quality['reported_value'] = values[code][0]
            quality['reported_unit'] = unit

        if quality['measurement_boundary'] in {'COMBINED_COMPONENT', 'UNRESOLVED'} or st_in in NOT_COMPARABLE_INPUT:
            value, benchmark, delta = None, None, None
            status = st_in or ('COMBINED_METERING' if quality['measurement_boundary'] == 'COMBINED_COMPONENT' else 'BOUNDARY_MISMATCH')
            gap_type, flagged = None, None
            signal = quality['explanation']
            if quality['boundary_note']:
                signal += ' ' + quality['boundary_note']
        elif e["status"] == "available":
            value = e["value"]
            conv = e.get("conversion_factor") or 1.0
            converted = conv != 1.0 or code in converted_in or st_in == UNIT_CONVERTED
            status = UNIT_CONVERTED if converted else "COMPARABLE"
            benchmark = {
                "peer_median": e["benchmark"]["median"],
                "relative_rank": e["rank"],
                "empirical_percentile": e["percentile"],
            }
            delta = e["gap_to_median"]
            if e["gap_flag"]:
                gap_type, flagged = "PERFORMANCE_GAP", True
                signal = (
                    f"{code}: at {e['percentile']:g}th percentile "
                    f"(< {spec.gap_percentile_threshold:g}); close {delta:g} {unit} "
                    "to reach the peer median."
                )
            else:
                gap_type, flagged = "NONE", False
                signal = (
                    f"{code}: meets the {spec.gap_percentile_threshold:g}th-percentile "
                    f"threshold against the peer median of {benchmark['peer_median']:g} {unit}."
                )
        elif e.get("reason") == "insufficient_peers":
            # Disclosed, but no peer cohort could be formed.
            hit = values.get(code)
            value = hit[0] if hit else None
            conv = hit[1] if hit else 1.0
            converted = conv != 1.0 or code in converted_in or st_in == UNIT_CONVERTED
            status = UNIT_CONVERTED if converted else "COMPARABLE"
            benchmark = None
            # Not benchmarked: neither "no gap" nor a flag (docs/API.md: null).
            gap_type, flagged, delta = None, None, None
            signal = f"{code}: peer cohort unavailable (n < {min_n} after fallback); benchmark not asserted."
        else:
            value, benchmark, delta = None, None, None
            if e["reason"] == "incomparable_unit":
                status = "BOUNDARY_MISMATCH"
                quality['reason'] = 'INCOMPATIBLE_UNIT'
                quality['explanation'] = 'The reported unit cannot be converted to the benchmark unit.'
                signal = (
                    f"{code}: disclosed value is not comparable at {unit}; "
                    "confirm the measurement boundary or supply a convertible unit."
                )
            else:
                status = st_in if st_in in NOT_COMPARABLE_INPUT else "INCOMPLETE_DATA"
                signal = (
                    f"{code}: not disclosed for {result['reporting_period']}; "
                    "request disclosure to enable benchmarking."
                )
            gap_type, flagged = (None, None) if e['reason'] == 'incomparable_unit' else ("DISCLOSURE_GAP", True)

        gap_block = {
            "gap_type": gap_type,
            "is_flagged": flagged,
            "threshold_percentile": spec.gap_percentile_threshold,
            "recommendation_signal": signal,
        }
        if delta is not None:
            gap_block["delta_to_peer_median"] = delta

        metrics.append(
            {
                "metric_code": code,
                "standardised_value": value,
                "canonical_unit": unit,
                "performance_direction": spec.direction.value.upper(),
                "comparability_status": status,
                "benchmark": benchmark,
                "gap_analysis": gap_block,
                "data_quality": quality,
            }
        )

    # One cohort per entity; reported from the metric with the largest peer group.
    avail = [e for e in result["metrics"] if e["status"] == "available"]
    rules = load_peer_rules(peer_rules_path)
    strict = rules.fallback_rules[0].name if rules.fallback_rules else None
    if avail:
        primary = max(avail, key=lambda e: e["peer_count"])  # first max = deterministic
        n = primary["peer_count"]
        rule = primary.get("applied_fallback_rule")
        relaxed = bool(rule and strict and rule != strict)
        reason = rule if relaxed else None
    else:
        n, relaxed = 0, False
        reason = ('insufficient_peers' if any(e.get('reason') == 'insufficient_peers' for e in result['metrics'])
                  else 'no_comparable_target_metrics')

    boundary_rank = {'SOURCE_ASSET': 0, 'AGGREGATED_DEVELOPMENT': 1, 'COMBINED_COMPONENT': 2, 'UNRESOLVED': 3}
    boundary = max(qualities.values(), key=lambda q: boundary_rank[q['measurement_boundary']], default=quality_for({}))
    return {
        "entity_id": result["entity_id"],
        "entity_name": name or entity_id,
        # The authenticated tenant always wins over a client-supplied column.
        "tenant_id": tenant_id or tenant or "PUBLIC",
        "reporting_year": int(result["reporting_period"]),
        "measurement_boundary": {
            'type': boundary['measurement_boundary'], 'parent_entity_id': boundary['parent_entity_id'],
            'note': boundary['boundary_note'] or boundary['explanation'], 'source_location': boundary['source_location'],
            'parent_observation': boundary.get('parent_observation'),
        },
        "peer_cohort": {
            "property_type": prop or "",
            "region": region or "",
            "sample_size_n": n,
            "measurement_boundary": primary["compatibility"].get("measurement_boundary") if avail else None,
            "fallback_applied": relaxed,
            "fallback_reason": reason,
        },
        "metrics": metrics,
    }


def analyse_to_contract(
    data_path: str | Path,
    entity_id: str,
    metrics_path: str | Path,
    peer_rules_path: str | Path,
    reporting_year: int | None = None,
    scope: str = "asset",
    tenant_id: str | None = None,
) -> dict:
    """Read a CSV and project the engine result onto the team's output contract."""
    try:
        df = pd.read_csv(data_path)
    except (pd.errors.EmptyDataError, pd.errors.ParserError, UnicodeDecodeError) as exc:
        raise ContractInputError(f"unreadable CSV: {exc}") from None
    return analyse_dataframe_to_contract(
        df=df,
        entity_id=entity_id,
        metrics_path=metrics_path,
        peer_rules_path=peer_rules_path,
        reporting_year=reporting_year,
        scope=scope,
        tenant_id=tenant_id,
    )


def analyse_dataframe_to_contract(
    df: pd.DataFrame,
    entity_id: str,
    metrics_path: str | Path,
    peer_rules_path: str | Path,
    reporting_year: int | None = None,
    scope: str = "asset",
    tenant_id: str | None = None,
    metric_evaluator=None,
) -> dict:
    """Same contract projection for an already-loaded long-format DataFrame.

    Used by the database-backed API so the engine keeps its no-database boundary.
    """
    scope_column = "reporting_scope" if _is_their_format(df) else "scope"
    if scope_column in df:
        df = df[df[scope_column].astype(str).str.lower() == scope].copy()
    if _is_their_format(df):
        try:
            validate_boundaries(df)
        except ValueError as exc:
            raise ContractInputError(str(exc)) from None
        df = df.drop_duplicates(['entity_id', 'reporting_year', 'reporting_scope', 'metric_code'], keep='last')
    registry = MetricRegistry.from_yaml(metrics_path)
    _validate_metric_codes(df, registry)

    engine_frame = _engine_frame(df) if _is_their_format(df) else df
    period = None if reporting_year is None else str(int(reporting_year))
    try:
        result = analyse_frame(
            frame=engine_frame,
            metrics_path=metrics_path,
            peer_rules_path=peer_rules_path,
            entity_id=entity_id,
            reporting_period=period,
            scope=ReportingScope(scope),
            metric_evaluator=metric_evaluator,
        )
    except ValueError as exc:  # entity not found in this scope/period
        raise EntityNotFound(str(exc)) from None

    return _to_contract(result, df, entity_id, registry, peer_rules_path, tenant_id)
