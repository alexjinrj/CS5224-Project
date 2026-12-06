"""Load the public baseline CSV into ``spip_public.observation``.

Ownership (per Jin, 2026-10-25): the cloud team manages authentication and
authorisation plus ``tenant_membership``; the backend owns data import, and the
baseline is imported exactly like any other dataset — only its ``tenant_id``
(``PUBLIC``) and visibility differ.

Re-running is safe: rows are upserted on
``(tenant_id, entity_id, reporting_year, reporting_scope, metric_code)``, so a
corrected CSV updates in place instead of duplicating observations.

Usage:
    uv run python -m spip.import_baseline --data data/cleaned/public_esg_baseline.csv --dry-run
    uv run python -m spip.import_baseline --data data/cleaned/public_esg_baseline.csv
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Iterable, Optional

import pandas as pd

from .boundaries import BOUNDARY_COLUMNS, boundary_type, validate_boundaries

PUBLIC_TENANT = "PUBLIC"
DEFAULT_DATA = "data/cleaned/public_esg_baseline.csv"

REQUIRED_COLUMNS = (
    "entity_id",
    "reporting_scope",
    "reporting_year",
    "metric_code",
)

#: Destination column order; migrations/005 adds boundary/provenance columns.
COLUMNS = (
    "tenant_id",
    "entity_id",
    "entity_name",
    "property_type",
    "region",
    "reporting_scope",
    "reporting_year",
    "metric_code",
    "standardised_value",
    "canonical_unit",
    "comparability_status",
    "source_reference",
    "postal_code",
    "gross_floor_area_sqm",
    *BOUNDARY_COLUMNS,
)

UPSERT_KEY = ("tenant_id", "entity_id", "reporting_year", "reporting_scope", "metric_code")

_UPSERT_SQL = f"""
INSERT INTO observation ({", ".join(COLUMNS)})
VALUES ({", ".join(["%s"] * len(COLUMNS))})
ON CONFLICT ({", ".join(UPSERT_KEY)}) DO UPDATE SET
""" + ", ".join(f"{column} = EXCLUDED.{column}" for column in COLUMNS if column not in UPSERT_KEY)



class ImportError_(Exception):
    """CSV cannot be imported without losing or corrupting observations."""


def _text(value) -> Optional[str]:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    text = str(value).strip()
    return text or None


def identity_key(entity_id, reporting_scope) -> tuple[Optional[str], str]:
    """(entity_id, scope) in the exact form normalise_observations stores.

    Checks against stored rows must use this, never raw CSV text: ' P0 ' or
    ' ASSET ' would otherwise miss the stored 'P0' / 'asset'.
    """
    return _text(entity_id), (_text(reporting_scope) or "").lower()


def prepare_rows(df: pd.DataFrame, tenant_id: str = PUBLIC_TENANT) -> list[tuple]:
    """Use the same strict validation for PostgreSQL and local imports."""
    frame = normalise_observations(
        df, tenant_id, os.environ.get("SPIP_METRICS", "config/metrics.yaml"),
    )
    frame = frame[list(COLUMNS)].astype(object).where(pd.notna(frame[list(COLUMNS)]), None)
    return list(frame.itertuples(index=False, name=None))


def load(
    rows: Iterable[tuple],
    database_url: str,
    batch_size: int = 1000,
    dry_run: bool = False,
    tenant_id: Optional[str] = None,
) -> int:
    """Upsert rows in batches; all batches run in one transaction.

    ``tenant_id`` sets the RLS context before writing: the tenant policy's
    ``USING`` clause doubles as the ``INSERT`` check, so without it every row is
    rejected.
    """
    items = list(rows)
    if dry_run:
        return len(items)

    try:
        import psycopg
    except ImportError as exc:  # pragma: no cover - configuration error
        raise RuntimeError("psycopg is required to import into PostgreSQL") from exc

    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cur:
            if tenant_id:
                cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
            for start in range(0, len(items), batch_size):
                batch = items[start : start + batch_size]
                cur.executemany(_UPSERT_SQL, batch)
    return len(items)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Import the baseline into spip_public.observation")
    parser.add_argument("--data", default=os.environ.get("SPIP_DATA", DEFAULT_DATA))
    parser.add_argument("--tenant", default=PUBLIC_TENANT)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--batch-size", type=int, default=1000)
    args = parser.parse_args(argv)

    df = pd.read_csv(args.data)
    rows = prepare_rows(df, tenant_id=args.tenant)
    print(f"prepared {len(rows)} observation(s) from {args.data}")

    url = os.environ.get("SPIP_PUBLIC_DATABASE_URL")
    if not url:
        if args.dry_run:
            print("dry run: no SPIP_PUBLIC_DATABASE_URL, nothing written")
            return 0
        print("SPIP_PUBLIC_DATABASE_URL is required to import", file=sys.stderr)
        return 2

    written = load(rows, url, batch_size=args.batch_size, dry_run=args.dry_run)
    print(f"{'validated' if args.dry_run else 'upserted'} {written} observation(s)")
    return 0


def normalise_observations(df: pd.DataFrame, tenant_id: str, metrics_path: str) -> pd.DataFrame:
    """Validate the complete import before writing; units are canonical in SQL.

    Client tenant columns are ignored. Missing values are permitted only for
    explicitly non-comparable observations. Duplicate keys use the last row.
    """
    import math

    from .datastore import FRAME_COLUMNS
    from .metrics import MetricRegistry, UnknownMetricError
    from .schemas import ReportingScope

    required = set(REQUIRED_COLUMNS) | {"standardised_value", "canonical_unit", "comparability_status"}
    missing = sorted(required - set(df.columns))
    if missing:
        raise ImportError_(f"missing required column(s): {', '.join(missing)}")
    if df.empty:
        raise ImportError_("CSV contains no observations")
    registry = MetricRegistry.from_yaml(metrics_path)
    statuses = {"COMPARABLE", "UNIT_CONVERTED", "INCOMPLETE_DATA", "BOUNDARY_MISMATCH",
                "ANOMALY_FLAGGED", "COMBINED_METERING", "SPECIAL_USE_ISOLATED"}
    rows, errors = [], []
    for index, source in enumerate(df.to_dict("records"), start=2):
        row = {c: _text(source.get(c)) for c in FRAME_COLUMNS}
        row["tenant_id"] = tenant_id
        try:
            if not row["entity_id"]:
                raise ValueError("entity_id is required")
            try:
                year = float(row["reporting_year"] or "nan")
            except (ValueError, TypeError):
                raise ValueError("reporting_year must be an integer from 1900 to 9999") from None
            if not math.isfinite(year) or not year.is_integer() or not 1900 <= year <= 9999:
                raise ValueError("reporting_year must be an integer from 1900 to 9999")
            row["reporting_year"] = int(year)
            try:
                scope = ReportingScope(identity_key(row["entity_id"], row["reporting_scope"])[1])
            except ValueError:
                raise ValueError("reporting_scope must be ASSET or PORTFOLIO") from None
            row["reporting_scope"] = scope.value
            try:
                spec = registry.spec(row["metric_code"])
            except UnknownMetricError:
                raise ValueError(f"unknown metric_code {row['metric_code']!r}") from None
            if not spec.supports(scope):
                raise ValueError(f"{spec.name} does not support {scope.value}")
            status = (row["comparability_status"] or "").upper()
            if status not in statuses:
                raise ValueError("invalid comparability_status")
            value = row["standardised_value"]
            if value is None:
                if status in {"COMPARABLE", "UNIT_CONVERTED"}:
                    raise ValueError("comparable observations require a value")
                row["standardised_value"] = None
            else:
                try:
                    value = float(value)
                except (ValueError, TypeError):
                    raise ValueError("standardised_value must be finite and non-negative") from None
                if not math.isfinite(value) or value < 0:
                    raise ValueError("standardised_value must be finite and non-negative")
                unit = row["canonical_unit"]
                value = registry.convert(spec.name, value, unit)
                if not math.isfinite(value):
                    raise ValueError("converted value is not finite")
                row["standardised_value"] = value
                if unit != spec.canonical_unit and status == "COMPARABLE":
                    status = "UNIT_CONVERTED"
            row["comparability_status"] = status  # boundary_type reads the normalised status
            row["measurement_boundary"] = boundary_type(row)
            row["raw_value"] = row["raw_value"] or _text(source.get("standardised_value"))
            row["raw_unit"] = row["raw_unit"] or _text(source.get("canonical_unit"))
            area = row["gross_floor_area_sqm"]
            if area is not None:
                area = float(area)
                if not math.isfinite(area) or area <= 0:
                    raise ValueError("gross_floor_area_sqm must be finite and positive when supplied")
                row["gross_floor_area_sqm"] = area
            row["canonical_unit"] = spec.canonical_unit
            row["comparability_status"] = status
            rows.append(row)
        except (ValueError, TypeError, UnknownMetricError) as exc:
            errors.append(f"Row {index}: {exc}")
    if errors:
        raise ImportError_(f"{len(errors)} invalid row(s); nothing imported. " + "; ".join(errors[:20]))
    frame = pd.DataFrame(rows, columns=FRAME_COLUMNS)
    try:
        validate_boundaries(frame)
    except ValueError as exc:
        raise ImportError_(str(exc)) from None
    # A property has one identity in a file, even when it contains many metrics/years.
    grouped = frame.groupby(['entity_id', 'reporting_scope'], sort=False)
    for column in ('entity_name', 'postal_code', 'property_type', 'region'):
        counts = grouped[column].nunique(dropna=True)
        if counts.gt(1).any():
            entity = counts[counts.gt(1)].index[0][0]
            raise ImportError_(f"conflicting {column} for entity_id {entity!r}")
        filled = grouped[column].transform('first').astype(object)
        frame[column] = filled.where(pd.notna(filled), None)
    return frame.drop_duplicates(list(UPSERT_KEY), keep="last").reset_index(drop=True)


if __name__ == "__main__":
    raise SystemExit(main())
