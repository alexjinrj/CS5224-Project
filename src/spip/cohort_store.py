"""Durable, exact cohort statistics with indexed median cursors.

One member is one measurement group. Private cohorts copy the shared baseline
only when changed; other groups continue to use the public index. All mutations
use the observation transaction. Reads never harmonise or scan the full dataset.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math

from .boundaries import BENCHMARKABLE_BOUNDARIES, COMPARABLE_STATUSES, boundary_type, text

SCHEMA = """
CREATE TABLE IF NOT EXISTS cohort_meta (signature TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS cohort_value (
    owner TEXT NOT NULL, cohort TEXT NOT NULL, member TEXT NOT NULL,
    value REAL NOT NULL, PRIMARY KEY(owner, cohort, member)
);
CREATE INDEX IF NOT EXISTS cohort_value_order ON cohort_value(owner, cohort, value, member);
CREATE TABLE IF NOT EXISTS cohort_stats (
    owner TEXT NOT NULL, cohort TEXT NOT NULL, n INTEGER NOT NULL, total REAL NOT NULL,
    pivot_value REAL, pivot_member TEXT, pivot_rank INTEGER NOT NULL,
    previous_value REAL, upper_value REAL, next_value REAL,
    PRIMARY KEY(owner, cohort)
);
"""


def group_id(row):
    return text(row.get('parent_entity_id')) or str(row['entity_id'])


def group_key(row):
    return (str(row['reporting_scope']).lower(), int(row['reporting_year']),
            str(row['metric_code']), group_id(row))


def contributions(rows, registry):
    """Match PeerSelector: prefer the root, otherwise the lowest entity ID."""
    result = {}
    metadata = {}
    for source in rows:
        identity = (source['entity_id'], source['reporting_scope'], source['reporting_year'])
        metadata.setdefault(identity, (text(source.get('property_type')), text(source.get('region'))))
        kind = boundary_type(source)
        if source.get('comparability_status') not in COMPARABLE_STATUSES or kind not in BENCHMARKABLE_BOUNDARIES:
            continue
        value = source.get('standardised_value')
        if value is None:
            continue
        try:
            spec = registry.spec(source['metric_code'])
            value = registry.convert(spec.name, float(value), source['canonical_unit'])
        except (ValueError, KeyError, TypeError):
            continue
        if not math.isfinite(value):
            continue
        member = group_id(source)
        key = (*group_key(source), kind, spec.canonical_unit)
        old = result.get(key)
        entity = str(source['entity_id'])
        if old is not None and (old['entity_id'] == member or (entity != member and old['entity_id'] < entity)):
            continue
        prop, region = metadata[identity]
        result[key] = dict(entity_id=entity, member=member, reporting_scope=key[0],
                           reporting_year=key[1], metric_code=spec.name, canonical_unit=spec.canonical_unit,
                           measurement_boundary=kind, property_type=prop, region=region, value=value)
    return result


def cohort_keys(row, rules):
    base = [row['reporting_scope'], int(row['reporting_year']), row['metric_code'],
            row['canonical_unit'], row['measurement_boundary']]
    return [(rule.name, json.dumps(base + [rule.name] + [row.get(field) for field in rule.match],
                                   separators=(',', ':'), ensure_ascii=True)) for rule in rules.fallback_rules]


@dataclass
class Cursor:
    n: int = 0
    total: float = 0.0
    pivot: tuple | None = None
    rank: int = 0


class CohortStore:
    def __init__(self, conn, owner):
        self.conn, self.owner = conn, owner
        self.dirty = {}
        self.pending = []

    def flush(self):
        if self.pending:
            self.conn.executemany('INSERT INTO cohort_value VALUES (?,?,?,?)', self.pending)
            self.pending.clear()

    def _cursor(self, cohort):
        if cohort in self.dirty:
            return self.dirty[cohort]
        row = self.conn.execute('SELECT * FROM cohort_stats WHERE owner=? AND cohort=?', (self.owner, cohort)).fetchone()
        if row is None and self.owner != 'PUBLIC':
            # Copy only this changed cohort, not all public observations or groups.
            self.conn.execute('INSERT INTO cohort_value SELECT ?,cohort,member,value FROM cohort_value WHERE owner=? AND cohort=? ON CONFLICT DO NOTHING',
                              (self.owner, 'PUBLIC', cohort))
            row = self.conn.execute('SELECT * FROM cohort_stats WHERE owner=? AND cohort=?', ('PUBLIC', cohort)).fetchone()
        cursor = Cursor(row['n'], row['total'], (row['pivot_value'], row['pivot_member']) if row['n'] else None,
                        row['pivot_rank']) if row else Cursor()
        self.dirty[cohort] = cursor
        return cursor

    def _neighbor(self, cohort, pivot, forward=True, offset=0):
        op, order = ('>', 'ASC') if forward else ('<', 'DESC')
        row = self.conn.execute(
            f'SELECT value,member FROM cohort_value WHERE owner=? AND cohort=? AND (value,member){op}(?,?) '
            f'ORDER BY value {order},member {order} LIMIT 1 OFFSET ?',
            (self.owner, cohort, *pivot, offset)).fetchone()
        return tuple(row) if row else None

    def remove(self, cohort, member):
        self.flush()
        cursor = self._cursor(cohort)
        row = self.conn.execute('SELECT value FROM cohort_value WHERE owner=? AND cohort=? AND member=?',
                                (self.owner, cohort, member)).fetchone()
        if row is None:
            return
        key = (row['value'], member)
        if key == cursor.pivot:
            previous = self._neighbor(cohort, key, False)
            cursor.pivot = previous or self._neighbor(cohort, key)
            if previous:
                cursor.rank -= 1
            # A successor moves into the deleted pivot's old rank.
        elif cursor.pivot and key < cursor.pivot:
            cursor.rank -= 1
        self.conn.execute('DELETE FROM cohort_value WHERE owner=? AND cohort=? AND member=?', (self.owner, cohort, member))
        cursor.n -= 1
        cursor.total -= key[0]
        if not cursor.n:
            cursor.pivot, cursor.rank, cursor.total = None, 0, 0.0

    def remove_many(self, cohort, members, chunk=500):
        """Remove several members of one cohort with a few set-based statements.

        Equivalent to calling ``remove`` for each member in turn: the rank drops by
        the number of removed keys below the pivot; if the pivot itself goes, its
        nearest remaining predecessor (or else successor) takes over with the exact
        rank that sequence would leave. ``finish`` then walks to the median as before.
        """
        self.flush()
        cursor = self._cursor(cohort)
        members = sorted(set(members))
        keys = []
        for start in range(0, len(members), chunk):
            part = members[start:start + chunk]
            marks = ','.join('?' for _ in part)
            rows = self.conn.execute(f'SELECT value,member FROM cohort_value WHERE owner=? AND cohort=? AND member IN ({marks})',
                                     (self.owner, cohort, *part)).fetchall()
            keys.extend((row[0], row[1]) for row in rows)
            if rows:
                self.conn.execute(f'DELETE FROM cohort_value WHERE owner=? AND cohort=? AND member IN ({marks})',
                                  (self.owner, cohort, *part))
        if not keys:
            return
        cursor.n -= len(keys)
        cursor.total -= sum(key[0] for key in keys)
        if not cursor.n:
            cursor.pivot, cursor.rank, cursor.total = None, 0, 0.0
            return
        pivot = cursor.pivot
        below = sum(key < pivot for key in keys)
        if pivot in keys:
            previous = self._neighbor(cohort, pivot, False)
            if previous:
                cursor.pivot, cursor.rank = previous, cursor.rank - 1 - below
            else:
                cursor.pivot, cursor.rank = self._neighbor(cohort, pivot), 1
        else:
            cursor.rank -= below

    def insert(self, cohort, member, value):
        cursor = self._cursor(cohort)
        self.pending.append((self.owner, cohort, member, value))
        key = (value, member)
        if cursor.pivot is None:
            cursor.pivot, cursor.rank = key, 1
        elif key < cursor.pivot:
            cursor.rank += 1
        cursor.n += 1
        cursor.total += value

    def update(self, before, after, registry, rules):
        old, new = contributions(before, registry), contributions(after, registry)
        changes, removals = [], {}
        for identity in sorted(old.keys() | new.keys()):
            a, b = old.get(identity), new.get(identity)
            if a == b:
                continue
            changes.append((a,b))
            if a:
                for _, cohort in cohort_keys(a, rules):
                    removals.setdefault(cohort, []).append(a['member'])
        # One set-based delete per cohort instead of several round trips per value:
        # re-uploading N existing rows used to cost O(N) network trips.
        for cohort in sorted(removals):
            self.remove_many(cohort, removals[cohort])
        # Batch inserts over the PostgreSQL protocol after all removals. This
        # keeps exact cursor arithmetic without one network trip per new value.
        for _, b in changes:
            if b:
                for _, cohort in cohort_keys(b, rules):
                    self.insert(cohort, b['member'], b['value'])
        self.finish()

    def finish(self):
        self.flush()
        for cohort, cursor in self.dirty.items():
            previous = upper = following = None
            if cursor.n:
                desired = (cursor.n + 1) // 2
                distance = desired - cursor.rank
                if distance:
                    cursor.pivot = self._neighbor(cohort, cursor.pivot, distance > 0, abs(distance) - 1)
                cursor.rank = desired
                previous = self._neighbor(cohort, cursor.pivot, False)
                following = self._neighbor(cohort, cursor.pivot)
                upper = following if cursor.n % 2 == 0 else cursor.pivot
            self.conn.execute('INSERT INTO cohort_stats VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(owner,cohort) DO UPDATE SET n=excluded.n,total=excluded.total,pivot_value=excluded.pivot_value,pivot_member=excluded.pivot_member,pivot_rank=excluded.pivot_rank,previous_value=excluded.previous_value,upper_value=excluded.upper_value,next_value=excluded.next_value',
                (self.owner, cohort, cursor.n, cursor.total, *(cursor.pivot or (None, None)), cursor.rank,
                 previous[0] if previous else None, upper[0] if upper else None, following[0] if following else None))
        self.dirty.clear()

    def evaluate(self, row, rules, direction):
        """Target-excluded exact median and strict tie-aware rank/percentile."""
        target_member = row['member']
        for rule, cohort in cohort_keys(row, rules):
            stats = self.conn.execute('SELECT * FROM cohort_stats WHERE owner=? AND cohort=?', (self.owner, cohort)).fetchone()
            owner = self.owner
            if stats is None and owner != 'PUBLIC':
                owner = 'PUBLIC'
                stats = self.conn.execute('SELECT * FROM cohort_stats WHERE owner=? AND cohort=?', (owner, cohort)).fetchone()
            if stats is None:
                continue
            own = self.conn.execute('SELECT value FROM cohort_value WHERE owner=? AND cohort=? AND member=?',
                                    (owner, cohort, target_member)).fetchone()
            n = stats['n'] - bool(own)
            if n < rules.min_peer_size:
                continue
            low, high = stats['pivot_value'], stats['upper_value']
            if own:
                key, pivot = (own['value'], target_member), (low, stats['pivot_member'])
                if stats['n'] % 2:
                    if key < pivot:
                        low, high = low, stats['next_value']
                    elif key > pivot:
                        low, high = stats['previous_value'], low
                    else:
                        low, high = stats['previous_value'], stats['next_value']
                else:
                    low = high = high if key <= pivot else low
            median = (low + high) / 2
            counts = self.conn.execute(
                'SELECT COALESCE(SUM(CASE WHEN value<? THEN 1 ELSE 0 END),0),COALESCE(SUM(CASE WHEN value>? THEN 1 ELSE 0 END),0) FROM cohort_value '
                'WHERE owner=? AND cohort=? AND member<>?',
                (row['value'], row['value'], owner, cohort, target_member)).fetchone()
            less, greater = counts
            worse, better = (greater, less) if direction == 'lower_is_better' else (less, greater)
            return dict(rule=rule, count=n, median=median,
                        mean=(stats['total'] - (own['value'] if own else 0)) / n,
                        rank=int(better) + 1, percentile=round(worse / n * 100, 2))
        return None
