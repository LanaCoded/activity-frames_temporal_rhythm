"""Unit tests for pattern detection in activity_frames.patterns."""

import sqlite3
import tempfile
from datetime import datetime, timezone, timedelta

import pytest

from activity_frames.db import Database
from activity_frames.patterns import (
    WorkPattern,
    temporal_patterns,
    _MIN_RHYTHM_REPEATS,
)
from activity_frames import detect_patterns


def _create_test_db_with_rhythmic_frames(tmp_path, interval_seconds, num_cycles):
    """Create a test database with frames showing rhythmic focus patterns."""
    path = tmp_path / "test_rhythm.sqlite"
    conn = sqlite3.connect(path)

    # Create tables
    conn.executescript("""
        CREATE TABLE frames (
            id INTEGER PRIMARY KEY,
            timestamp TIMESTAMP NOT NULL,
            app_name TEXT,
            window_name TEXT,
            focused BOOLEAN,
            browser_url TEXT,
            device_name TEXT NOT NULL DEFAULT 'monitor_1'
        );

        CREATE TABLE ui_events (
            id INTEGER PRIMARY KEY,
            timestamp TIMESTAMP NOT NULL,
            event_type TEXT,
            x INTEGER,
            y INTEGER,
            element_name TEXT,
            element_role TEXT,
            text_content TEXT,
            app_name TEXT
        );
    """)

    # Generate frames with rhythmic focus patterns
    base_time = datetime(2026, 7, 23, 10, 0, 0, tzinfo=timezone.utc)
    frame_id = 1

    for cycle in range(num_cycles):
        # Focused period (work)
        for i in range(10):  # 10 frames per work period
            timestamp = base_time + timedelta(
                seconds=cycle * interval_seconds + i * 5
            )
            conn.execute(
                "INSERT INTO frames VALUES (?, ?, ?, ?, 1, ?, 'monitor_1')",
                (
                    frame_id,
                    timestamp.isoformat(),
                    "Code Editor",
                    "Main Window",
                    "https://example.com",
                ),
            )
            frame_id += 1

        # Break period (unfocused)
        for i in range(5):  # 5 frames per break
            timestamp = base_time + timedelta(
                seconds=cycle * interval_seconds + 10 * 5 + i * 5
            )
            conn.execute(
                "INSERT INTO frames VALUES (?, ?, ?, ?, 0, ?, 'monitor_1')",
                (
                    frame_id,
                    timestamp.isoformat(),
                    "Browser",
                    "YouTube",
                    "https://youtube.com",
                ),
            )
            frame_id += 1

    conn.commit()
    conn.close()
    return Database(str(path))


def test_temporal_patterns_detects_rhythm():
    """Test that temporal_patterns detects regular rhythms in focused frames."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = f"{tmpdir}/test_rhythm.sqlite"
        conn = sqlite3.connect(db_path)

        # Create tables
        conn.executescript("""
            CREATE TABLE frames (
                id INTEGER PRIMARY KEY,
                timestamp TIMESTAMP NOT NULL,
                app_name TEXT,
                window_name TEXT,
                focused BOOLEAN,
                browser_url TEXT,
                device_name TEXT NOT NULL DEFAULT 'monitor_1'
            );
        """)

        # Insert frames with 15-minute (900 second) rhythm: 10 min work, 5 min break
        base_time = datetime(2026, 7, 23, 10, 0, 0, tzinfo=timezone.utc)

        for cycle in range(5):  # 5 cycles
            # Work period - 10 minutes of focused frames
            for i in range(20):  # 20 frames over 10 minutes = 1 every 30 seconds
                timestamp = base_time + timedelta(
                    seconds=cycle * 900 + i * 30
                )
                conn.execute(
                    "INSERT INTO frames (timestamp, app_name, window_name, focused) "
                    "VALUES (?, ?, ?, 1)",
                    (
                        timestamp.isoformat(),
                        "Code Editor",
                        "Main Window",
                    ),
                )

            # Break period - 5 minutes of unfocused frames
            for i in range(10):  # 10 frames over 5 minutes = 1 every 30 seconds
                timestamp = base_time + timedelta(
                    seconds=cycle * 900 + 600 + i * 30
                )
                conn.execute(
                    "INSERT INTO frames (timestamp, app_name, window_name, focused) "
                    "VALUES (?, ?, ?, 0)",
                    (
                        timestamp.isoformat(),
                        "Browser",
                        "YouTube",
                    ),
                )

        conn.commit()
        conn.close()

        db = Database(db_path)

        # Test the full time range
        start_utc = "2026-07-23T10:00:00+00:00"
        end_utc = "2026-07-23T12:00:00+00:00"  # 2 hours

        patterns = temporal_patterns(db, start_utc, end_utc)

        # Should detect the 15-minute rhythm
        assert len(patterns) >= 1

        # Look for the 15-minute pattern
        rhythm_patterns = [p for p in patterns if "15 min" in p.label]
        assert len(rhythm_patterns) >= 1

        # Should have detected approximately 5 cycles
        pattern = rhythm_patterns[0]
        assert pattern.count >= 4  # Allow for some variation

        db.close()


def test_temporal_patterns_returns_empty_for_insufficient_data():
    """Test that temporal_patterns returns empty list for insufficient data."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = f"{tmpdir}/test_insufficient.sqlite"
        conn = sqlite3.connect(db_path)

        # Create tables
        conn.executescript("""
            CREATE TABLE frames (
                id INTEGER PRIMARY KEY,
                timestamp TIMESTAMP NOT NULL,
                app_name TEXT,
                window_name TEXT,
                focused BOOLEAN,
                browser_url TEXT,
                device_name TEXT NOT NULL DEFAULT 'monitor_1'
            );
        """)

        # Insert only a few frames (not enough for rhythm detection)
        base_time = datetime(2026, 7, 23, 10, 0, 0, tzinfo=timezone.utc)
        for i in range(3):  # Only 3 frames
            timestamp = base_time + timedelta(seconds=i * 60)
            conn.execute(
                "INSERT INTO frames (timestamp, app_name, window_name, focused) "
                "VALUES (?, ?, ?, 1)",
                (
                    timestamp.isoformat(),
                    "Code Editor",
                    "Main Window",
                ),
            )

        conn.commit()
        conn.close()

        db = Database(db_path)

        start_utc = "2026-07-23T10:00:00+00:00"
        end_utc = "2026-07-23T10:10:00+00:00"

        patterns = temporal_patterns(db, start_utc, end_utc)

        # Should return empty list for insufficient data
        assert len(patterns) == 0

        db.close()


def test_temporal_patterns_handles_non_repeating_data_gracefully():
    """Test that temporal_patterns handles non-repeating timestamps without error."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = f"{tmpdir}/test_irregular.sqlite"
        conn = sqlite3.connect(db_path)

        # Create tables
        conn.executescript("""
            CREATE TABLE frames (
                id INTEGER PRIMARY KEY,
                timestamp TIMESTAMP NOT NULL,
                app_name TEXT,
                window_name TEXT,
                focused BOOLEAN,
                browser_url TEXT,
                device_name TEXT NOT NULL DEFAULT 'monitor_1'
            );
        """)

        # Insert timestamps with highly irregular spacing to minimize spurious correlations
        base_time = datetime(2026, 7, 23, 10, 0, 0, tzinfo=timezone.utc)
        import random

        # Use a seed for reproducibility in testing
        random.seed(42)

        # Generate timestamps with widely varying intervals to reduce chance of false patterns
        current_time = base_time
        timestamps = [current_time]

        # Use intervals that vary widely (exponential distribution-like)
        for _ in range(15):  # 15 additional points
            # Generate interval between 10 seconds and 10 minutes
            interval = random.randint(10, 600)
            current_time = current_time + timedelta(seconds=interval)
            timestamps.append(current_time)

        # Insert the frames
        for timestamp in timestamps:
            conn.execute(
                "INSERT INTO frames (timestamp, app_name, window_name, focused) "
                "VALUES (?, ?, ?, 1)",
                (
                    timestamp.isoformat(),
                    "Code Editor",
                    "Main Window",
                ),
            )

        conn.commit()
        conn.close()

        db = Database(db_path)

        start_utc = "2026-07-23T10:00:00+00:00"
        end_utc = "2026-07-23T12:00:00+00:00"  # 2 hour window

        # This should not raise an exception
        patterns = temporal_patterns(db, start_utc, end_utc)

        # Should return a list (even if empty)
        assert isinstance(patterns, list)

        # Each item should be a WorkPattern
        for pattern in patterns:
            assert isinstance(pattern, WorkPattern)
            assert pattern.kind == "temporal_rhythm"
            assert isinstance(pattern.label, str)
            assert isinstance(pattern.count, int)
            assert pattern.count >= _MIN_RHYTHM_REPEATS  # Should meet minimum threshold

        db.close()


def test_detect_includes_temporal_patterns():
    """Test that the main detect function includes temporal_rhythm patterns."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = f"{tmpdir}/test_integration.sqlite"
        conn = sqlite3.connect(db_path)

        # Create tables
        conn.executescript("""
            CREATE TABLE frames (
                id INTEGER PRIMARY KEY,
                timestamp TIMESTAMP NOT NULL,
                app_name TEXT,
                window_name TEXT,
                focused BOOLEAN,
                browser_url TEXT,
                device_name TEXT NOT NULL DEFAULT 'monitor_1'
            );

            CREATE TABLE ui_events (
                id INTEGER PRIMARY KEY,
                timestamp TIMESTAMP NOT NULL,
                event_type TEXT,
                x INTEGER,
                y INTEGER,
                element_name TEXT,
                element_role TEXT,
                text_content TEXT,
                app_name TEXT
            );
        """)

        # Insert frames with 20-minute rhythm
        base_time = datetime(2026, 7, 23, 10, 0, 0, tzinfo=timezone.utc)

        for cycle in range(4):  # 4 cycles
            # Work period - focused frames
            for i in range(10):
                timestamp = base_time + timedelta(
                    seconds=cycle * 1200 + i * 60
                )
                conn.execute(
                    "INSERT INTO frames (timestamp, app_name, window_name, focused) "
                    "VALUES (?, ?, ?, 1)",
                    (
                        timestamp.isoformat(),
                        "Code Editor",
                        "Main Window",
                    ),
                )

            # Break period - unfocused frames
            for i in range(5):
                timestamp = base_time + timedelta(
                    seconds=cycle * 1200 + 600 + i * 60
                )
                conn.execute(
                    "INSERT INTO frames (timestamp, app_name, window_name, focused) "
                    "VALUES (?, ?, ?, 0)",
                    (
                        timestamp.isoformat(),
                        "Browser",
                        "News Site",
                    ),
                )

        conn.commit()
        conn.close()

        db = Database(db_path)

        start_utc = "2026-07-23T10:00:00+00:00"
        end_utc = "2026-07-23T14:00:00+00:00"  # 4 hours

        # Test the main detect function
        patterns = detect_patterns(db, start_utc, end_utc)

        # Should include temporal_rhythm patterns among others
        rhythm_patterns = [p for p in patterns if p.kind == "temporal_rhythm"]
        assert len(rhythm_patterns) >= 1

        # Should detect the 20-minute rhythm
        twenty_min_patterns = [p for p in rhythm_patterns if "20 min" in p.label]
        assert len(twenty_min_patterns) >= 1

        db.close()


if __name__ == "__main__":
    pytest.main([__file])