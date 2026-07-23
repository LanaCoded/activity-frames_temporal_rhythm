"""Repetitive-workflow detection (port of Nocta's PatternDetector.swift).

Six deterministic detectors over the recorder DB. Each returns
WorkPattern rows: a machine-readable kind, a human-readable label, and
the observed count. No scoring, no inference; a pattern is reported
only when it actually repeated.
"""
from __future__ import annotations

from dataclasses import dataclass
from statistics import mean
import math
from urllib.parse import urlsplit

from .db import Database

MIN_FREQUENCY = 3
_MIN_RHYTHM_REPEATS = 3
_SECOND_BIN = 60  # 1 minute bins
_GENERIC_ELEMENTS = {"scroll area", "group", "cell", "text", "text field"}


@dataclass
class WorkPattern:
    kind: str    # repeated_click | url_pattern | action_sequence | app_switch | repeated_text | daily_habit
    label: str
    count: int


def detect(db: Database, start_utc: str, end_utc: str,
           *, include_text: bool = False) -> list[WorkPattern]:
    """Detect repetitive workflows.

    include_text gates the repeated-text detector: its labels quote raw
    typed content, so it is OFF by default (same contract as the rest of
    the package: input volume is standard, input content is opt-in).
    """
    out: list[WorkPattern] = []
    if db.table_exists("ui_events"):
        out += repeated_clicks(db, start_utc, end_utc)
        out += action_sequences(db, start_utc, end_utc)
        if include_text:
            out += repeated_text(db, start_utc, end_utc)
        out += daily_habits(db, start_utc, end_utc)
    out += url_patterns(db, start_utc, end_utc)
    out += app_switching(db, start_utc, end_utc)
    out += temporal_patterns(db, start_utc, end_utc)  # Temporal rhythm detection
    return out


def repeated_clicks(db: Database, start: str, end: str) -> list[WorkPattern]:
    rows = db.rows(
        """
        SELECT element_name, element_role, COUNT(*) as cnt FROM ui_events
        WHERE timestamp BETWEEN ? AND ?
          AND event_type = 'click'
          AND element_name IS NOT NULL AND element_name != ''
          AND element_name NOT IN ('scroll area','group','cell','text','text field')
        GROUP BY element_name, element_role
        HAVING cnt >= ?
        ORDER BY cnt DESC LIMIT 20
        """,
        (start, end, MIN_FREQUENCY),
    )
    return [
        WorkPattern(
            kind="repeated_click",
            label=f"Clicked '{(name or '').strip()}' ({role or ''}) {cnt}x",
            count=int(cnt),
        )
        for name, role, cnt in rows
        if name
    ]


def url_patterns(db: Database, start: str, end: str) -> list[WorkPattern]:
    rows = db.rows(
        """
        SELECT browser_url, COUNT(*) as cnt FROM frames
        WHERE timestamp BETWEEN ? AND ?
          AND focused = 1
          AND browser_url IS NOT NULL AND browser_url != ''
        GROUP BY browser_url ORDER BY cnt DESC LIMIT 2000
        """,
        (start, end),
    )
    groups: dict[str, dict] = {}
    for url, cnt in rows:
        try:
            parts_all = urlsplit(url)
        except ValueError:
            continue
        host = parts_all.hostname
        if not host:
            continue
        parts = [p for p in parts_all.path.split("/") if p]
        if len(parts) >= 2:
            key = f"{host}/{parts[0]}/{parts[1]}/*"
        elif len(parts) == 1:
            key = f"{host}/{parts[0]}/*"
        else:
            key = host
        g = groups.setdefault(key, {"urls": set(), "visits": 0})
        g["urls"].add(url)
        g["visits"] += int(cnt)

    keep = [
        (k, g) for k, g in groups.items()
        if g["visits"] >= MIN_FREQUENCY and (len(g["urls"]) >= 3 or g["visits"] >= 5)
    ]
    keep.sort(key=lambda kg: -kg[1]["visits"])
    return [
        WorkPattern(
            kind="url_pattern",
            label=f"{k} - {g['visits']} visits, {len(g['urls'])} unique pages",
            count=g["visits"],
        )
        for k, g in keep[:15]
    ]


def action_sequences(db: Database, start: str, end: str) -> list[WorkPattern]:
    # Most recent 20k clicks, re-sorted chronologically for sequence mining
    # (a plain ORDER BY ... LIMIT would analyze the OLDEST part of the window).
    rows = db.rows(
        """
        SELECT element_name, element_role FROM (
            SELECT timestamp, element_name, element_role FROM ui_events
            WHERE timestamp BETWEEN ? AND ?
              AND event_type = 'click'
              AND element_name IS NOT NULL AND element_name != ''
            ORDER BY timestamp DESC LIMIT 20000
        ) ORDER BY timestamp ASC
        """,
        (start, end),
    )
    if len(rows) < 4:
        return []
    actions = []
    for name, role in rows:
        name = (name or "").strip()
        actions.append(f"[{role or 'element'}]" if name in _GENERIC_ELEMENTS else name)

    bigrams: dict[str, int] = {}
    trigrams: dict[str, int] = {}
    for i in range(len(actions) - 1):
        a, b = actions[i], actions[i + 1]
        if a == b and a.startswith("["):
            continue
        bigrams[f"{a} -> {b}"] = bigrams.get(f"{a} -> {b}", 0) + 1
    for i in range(len(actions) - 2):
        seq = f"{actions[i]} -> {actions[i + 1]} -> {actions[i + 2]}"
        trigrams[seq] = trigrams.get(seq, 0) + 1

    out: list[WorkPattern] = []
    seen_parts: set[str] = set()
    for seq, cnt in sorted(trigrams.items(), key=lambda kv: -kv[1])[:10]:
        if cnt < MIN_FREQUENCY:
            break
        out.append(WorkPattern(kind="action_sequence", label=f"{seq} ({cnt}x)", count=cnt))
        seen_parts.update(seq.split(" -> "))
    for seq, cnt in sorted(bigrams.items(), key=lambda kv: -kv[1])[:10]:
        if cnt < MIN_FREQUENCY:
            break
        if all(p in seen_parts for p in seq.split(" -> ")):
            continue
        out.append(WorkPattern(kind="action_sequence", label=f"{seq} ({cnt}x)", count=cnt))
    return out[:10]


def app_switching(db: Database, start: str, end: str) -> list[WorkPattern]:
    rows = db.rows(
        """
        SELECT app_name FROM (
            SELECT timestamp, app_name FROM frames
            WHERE timestamp BETWEEN ? AND ?
              AND focused = 1
              AND app_name IS NOT NULL AND app_name != ''
            ORDER BY timestamp DESC LIMIT 50000
        ) ORDER BY timestamp ASC
        """,
        (start, end),
    )
    transitions: dict[str, int] = {}
    prev = None
    for (app,) in rows:
        if prev and prev != app:
            key = f"{prev} -> {app}"
            transitions[key] = transitions.get(key, 0) + 1
        prev = app
    keep = sorted(
        ((k, v) for k, v in transitions.items() if v >= MIN_FREQUENCY),
        key=lambda kv: -kv[1],
    )
    return [
        WorkPattern(kind="app_switch", label=f"{k} - {v} transitions", count=v)
        for k, v in keep[:10]
    ]


def repeated_text(db: Database, start: str, end: str) -> list[WorkPattern]:
    rows = db.rows(
        """
        SELECT text_content, COUNT(*) as cnt FROM ui_events
        WHERE timestamp BETWEEN ? AND ?
          AND event_type = 'text'
          AND text_content IS NOT NULL AND LENGTH(text_content) > 10
        GROUP BY text_content
        HAVING cnt >= ?
        ORDER BY cnt DESC LIMIT 15
        """,
        (start, end, MIN_FREQUENCY),
    )
    out = []
    for text, cnt in rows:
        text = (text or "").strip()
        if len(text) < 10:
            continue
        preview = text[:120] + "..." if len(text) > 120 else text
        out.append(
            WorkPattern(kind="repeated_text", label=f'Typed {cnt}x: "{preview}"', count=int(cnt))
        )
    return out[:10]


def daily_habits(db: Database, start: str, end: str) -> list[WorkPattern]:
    rows = db.rows(
        """
        SELECT date(timestamp) as day, element_name, COUNT(*) as cnt FROM ui_events
        WHERE timestamp BETWEEN ? AND ?
          AND event_type = 'click'
          AND element_name IS NOT NULL AND element_name != ''
          AND element_name NOT IN ('scroll area','group')
        GROUP BY day, element_name
        HAVING cnt >= 3
        ORDER BY element_name, day
        """,
        (start, end),
    )
    habits: dict[str, dict] = {}
    for _day, name, cnt in rows:
        if not name:
            continue
        h = habits.setdefault(name, {"days": 0, "total": 0})
        h["days"] += 1
        h["total"] += int(cnt)
    keep = sorted(
        ((n, h) for n, h in habits.items() if h["days"] >= 2),
        key=lambda nh: -nh[1]["total"],
    )
    return [
        WorkPattern(
            kind="daily_habit",
            label=f"'{n.strip()}' on {h['days']} days, {h['total']}x total",
            count=h["total"],
        )
        for n, h in keep[:10]
    ]


def temporal_patterns(db: Database, start_utc: str, end_utc: str) -> list[WorkPattern]:
    """Detect temporal rhythms in focused frame timestamps.

    Analyzes frame timestamps for repeating intervals (e.g., Pomodoro-style focus cycles).
    Returns WorkPattern(kind='temporal_rhythm', ...) for significant rhythms found.

    Algorithm:
    1. Query frames table for focused=1 timestamps in time window, ordered ascending
    2. Convert timestamps to seconds since first timestamp
    3. Bin seconds into SECOND_BIN-second intervals, counting frames per bin
    4. Compute autocorrelation to find lag(s) with significant correlation (> 0.2 × max correlation)
    5. For each significant lag, compute period in seconds and count full periods in window
    6. Keep only those with count >= MIN_RHYTHM_REPEATS
    7. Return WorkPattern instances for each significant rhythm
    """
    # Query focused frames in time window
    rows = db.rows(
        """
        SELECT timestamp FROM frames
        WHERE timestamp BETWEEN ? AND ?
          AND focused = 1
        ORDER BY timestamp ASC
        """,
        (start_utc, end_utc),
    )

    if len(rows) < _MIN_RHYTHM_REPEATS * 2:  # Need at least 2 full cycles to detect rhythm
        return []

    # Convert timestamps to seconds since first timestamp
    from ._time import parse_epoch
    timestamps = [parse_epoch(row[0]) for row in rows if row[0]]
    if len(timestamps) < _MIN_RHYTHM_REPEATS * 2:
        return []

    first_timestamp = timestamps[0]
    seconds_since_start = [t - first_timestamp for t in timestamps]

    # Bin into SECOND_BIN-second intervals
    max_time = seconds_since_start[-1] if seconds_since_start else 0
    if max_time < _SECOND_BIN:  # Need at least one full bin
        return []

    num_bins = int(math.ceil(max_time / _SECOND_BIN))
    binned_counts = [0] * (num_bins + 1)

    for sec in seconds_since_start:
        bin_index = int(sec // _SECOND_BIN)
        if bin_index < len(binned_counts):
            binned_counts[bin_index] += 1

    # Compute autocorrelation to find lag(s) with significant correlation
    mean_count = mean(binned_counts) if binned_counts else 0
    variance = sum((x - mean_count) ** 2 for x in binned_counts) / len(binned_counts) if binned_counts else 0

    if variance == 0:  # Avoid division by zero
        return []

    # Calculate autocorrelation for lags up to half the number of bins
    max_lag = min(len(binned_counts) // 2, 100)  # Limit to reasonable lags
    autocorrelations = []

    for lag in range(1, max_lag + 1):
        if lag >= len(binned_counts):
            break
        covariance = sum((binned_counts[i] - mean_count) * (binned_counts[i + lag] - mean_count)
                        for i in range(len(binned_counts) - lag))
        autocorrelation = covariance / (variance * len(binned_counts))
        autocorrelations.append(autocorrelation)

    if not autocorrelations:
        return []

    # Find lags with significant correlation (> 0.2 × max correlation)
    max_corr = max(autocorrelations) if autocorrelations else 0
    threshold = 0.2 * max_corr
    significant_lags = [i + 1 for i, corr in enumerate(autocorrelations) if corr > threshold]

    # Convert lags to periods and count repetitions
    patterns = []
    window_duration = seconds_since_start[-1] if seconds_since_start else 0

    for lag in significant_lags:
        period_seconds = lag * _SECOND_BIN
        if period_seconds < _SECOND_BIN:  # Skip periods less than one bin
            continue

        # Count how many full periods fit in the window
        period_count = int(window_duration // period_seconds)

        if period_count >= _MIN_RHYTHM_REPEATS:
            period_minutes = period_seconds // 60
            label = f"Temporal rhythm: ~{period_minutes} min period ({period_count}x observed)"
            patterns.append(
                WorkPattern(
                    kind="temporal_rhythm",
                    label=label,
                    count=period_count
                )
            )

    return patterns
