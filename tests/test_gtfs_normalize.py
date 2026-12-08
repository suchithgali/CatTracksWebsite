import pandas as pd
import pytest

from src.gtfs_loader import gtfs_time_to_seconds
from src.gtfs_normalize import NORMALIZED_DIR, normalize_feed


def test_normalized_feed_has_monotonic_trip_times(tmp_path):
    report = normalize_feed(output_dir=tmp_path)
    assert report["trips_processed"] == 242
    assert report["trips_written"] == 133
    for filename in ("trips.txt", "stop_times.txt"):
        assert (tmp_path / filename).read_text() == (NORMALIZED_DIR / filename).read_text()

    stop_times = pd.read_csv(tmp_path / "stop_times.txt")
    trips = pd.read_csv(tmp_path / "trips.txt")
    assert set(stop_times["trip_id"]) == set(trips["trip_id"])
    for _, rows in stop_times.groupby("trip_id"):
        assert len(rows) >= 2
        assert rows["stop_sequence"].is_monotonic_increasing
        times = rows["departure_time"].map(gtfs_time_to_seconds)
        assert (times.diff().dropna() > 0).all()


def test_replacement_feed_sorts_sequence_numbers_before_correcting_times(tmp_path):
    (tmp_path / "stop_times.txt").write_text(
        "trip_id,stop_id,stop_sequence,arrival_time,departure_time\n"
        "trip,first,1,23:50:00,23:50:00\n"
        "trip,last,10,24:15:00,24:15:00\n"
        "trip,next,2,23:55:00,23:55:00\n"
    )
    output = tmp_path / "normalized"
    report = normalize_feed(tmp_path, output)
    times = pd.read_csv(output / "stop_times.txt")

    assert report["corrections"] == []
    assert times["stop_id"].tolist() == ["first", "next", "last"]
    assert times["departure_time"].tolist() == ["23:50:00", "23:55:00", "24:15:00"]


def test_bad_import_preserves_the_last_successful_schedule(tmp_path):
    output = tmp_path / "normalized"
    normalize_feed(output_dir=output)
    previous = (output / "stop_times.txt").read_bytes()
    (tmp_path / "stop_times.txt").write_text(
        "trip_id,stop_id,stop_sequence,arrival_time,departure_time\n"
        "trip,first,1,invalid,08:00:00\n"
    )

    with pytest.raises(ValueError):
        normalize_feed(tmp_path, output)
    assert (output / "stop_times.txt").read_bytes() == previous
