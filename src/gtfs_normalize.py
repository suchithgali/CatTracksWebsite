from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory

import pandas as pd

from src.gtfs_loader import (
    OFFICIAL_GTFS_DIR,
    gtfs_time_to_seconds as time_to_seconds,
    seconds_to_gtfs_time as seconds_to_time,
)

NORMALIZED_DIR = OFFICIAL_GTFS_DIR.parent / "gtfs"
MIN_TRAVEL_TIME_SECONDS = 60
TWELVE_HOURS = 12 * 60 * 60
MAX_SEGMENT_SECONDS = 2 * 60 * 60

# Only this legacy import lost the timetable column alignment and campus rows.
# A replacement GTFS feed must use its own stop times.
LEGACY_STOP_TIMES_SHA256 = "d5d9b05798d099594c5f3f38ef65eae1ba6fb63662e09fe2d0aa9f3c18d75af0"

# Source table, first row of each block, and route-specific stop ID suffixes
# in printed order. Repeated stops are loop visits. None is an untimed row.
FASTCAT_STOPS = (1, 2, 3, 4, 5, 6, 7, 8, 9, 1, 10, 7, 1)
TIMETABLES = {
    "bobcat_express": (
        "Bobcat-Express", (1,), (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, None, 12, 13, 1)
    ),
    "c1": ("C-1", (0,), (5, 6, 7, 8, 9, 10, 1, 2, 3, 4, 5)),
    "c2": ("C-2", (0,), (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 1)),
    "e1": ("E-1", (0,), (1, 2, 3, 4, 5, 6, 7, 8, 9)),
    "e2": ("E-2", (1,), (1, 2, 3, 4, 5, 6, 7, 8, 9, 10)),
    "fastcat": ("Fastcat", (0,), FASTCAT_STOPS),
    "fastcat_2": ("Fastcat-2", (0,), FASTCAT_STOPS),
    "g_line": ("G-Line", (0,), (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 1)),
    "yosemite_express": ("Yosemite-Express", (1, 9), (1, 2, 3, 4, 5, 6, 1)),
}


def _timetable_trips(route_id: str) -> Iterator[list[tuple[str, str]]]:
    """Read the original CatTracks table by cell, preserving blank columns."""
    name, blocks, stop_numbers = TIMETABLES[route_id]
    source = OFFICIAL_GTFS_DIR.parent / "route_metadata" / f"{name}.json"
    cells: dict[int, dict[int, int]] = defaultdict(dict)
    row = column = None
    for element in json.loads(source.read_text(encoding="utf-8"))["elements"]:
        attributes = element.get("attributes", {})
        if "RowIndex" in attributes:
            row, column = attributes["RowIndex"], attributes["ColIndex"]
        # Table cell text follows the cell's coordinates in the PDF export.
        match = re.fullmatch(r"(\d{1,2})\.(\d{2})\*?", element.get("Text", "").strip())
        if match and "/TR" in element["Path"]:
            if row is None or column is None:
                raise ValueError(f"Missing timetable cell coordinates in {name}")
            hour, minute = map(int, match.groups())
            # FastCat 2 prints 12.61 for the 13:01 return. Converting via
            # seconds carries the extra minute into the following hour.
            cells[row][column] = hour * 3600 + minute * 60

    # The columns run from morning into evening. Keep the clock across
    # columns so a trip starting at 1 PM cannot be interpreted as 1 AM.
    previous = 0
    for first_row in blocks:
        for column in sorted(cells[first_row]):
            times = [
                (number, cells[row][column])
                for row, number in enumerate(stop_numbers, first_row)
                if number is not None and column in cells[row]
            ]
            # E lines print the return to campus at the top of the next
            # column, ending with a single drop-off-only time.
            if route_id in {"e1", "e2"} and column + 1 in cells[first_row]:
                times.append((1, cells[first_row][column + 1]))
            if len(times) < 2:
                continue
            trip = []
            for number, seconds in times:
                if seconds < previous:
                    seconds += TWELVE_HOURS
                if previous and not 0 <= seconds - previous <= MAX_SEGMENT_SECONDS:
                    raise ValueError(f"Invalid time in {name}, column {column}")
                trip.append((f"{route_id}_{number}", seconds_to_time(seconds)))
                previous = seconds
            yield trip


def _restore_timetables(
    trips: pd.DataFrame, corrections: list[dict[str, str]]
) -> pd.DataFrame:
    """Match the timed columns to existing trip IDs in service order."""
    rows = []
    for route_id, group in trips.groupby("route_id", sort=False):
        trip_ids = iter(group["trip_id"])
        for trip in _timetable_trips(route_id):
            trip_id = next(trip_ids)
            for sequence, (stop_id, time) in enumerate(trip, 1):
                rows.append((trip_id, time, time, stop_id, sequence, "", 0, 0))
        corrections.append({"route_id": route_id, "correction": "restore_timetable_columns"})
    return pd.DataFrame(
        rows,
        columns=[
            "trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence",
            "stop_headsign", "pickup_type", "drop_off_type",
        ],
    )


def normalize_trip(rows: pd.DataFrame, report: list[dict[str, str]]) -> pd.DataFrame:
    """Correct trip clock rollovers in numeric stop order."""
    rows = rows.sort_values("stop_sequence", key=pd.to_numeric).copy()
    previous_departure: int | None = None

    for index, row in rows.iterrows():
        arrival = time_to_seconds(row["arrival_time"])
        departure = time_to_seconds(row["departure_time"])
        if departure < arrival:
            departure = arrival

        if previous_departure is not None and arrival < previous_departure:
            original_arrival = arrival
            while arrival < previous_departure:
                arrival += TWELVE_HOURS
            if arrival - previous_departure > MAX_SEGMENT_SECONDS:
                arrival = previous_departure + MIN_TRAVEL_TIME_SECONDS
                correction = "monotonic_clamp"
            else:
                correction = "12_hour_rollover"
            departure = max(departure, arrival)
            report.append(
                {
                    "trip_id": str(row["trip_id"]),
                    "stop_id": str(row["stop_id"]),
                    "original_arrival": str(row["arrival_time"]),
                    "normalized_arrival": seconds_to_time(arrival),
                    "correction": correction,
                    "original_seconds": str(original_arrival),
                }
            )

        if departure < arrival:
            departure = arrival
        rows.at[index, "arrival_time"] = seconds_to_time(arrival)
        rows.at[index, "departure_time"] = seconds_to_time(departure)
        previous_departure = departure

    return rows


def normalize_feed(
    source_dir: Path = OFFICIAL_GTFS_DIR,
    output_dir: Path = NORMALIZED_DIR,
) -> dict[str, object]:
    """Build the runtime feed and report corrections to the source schedule."""
    if source_dir.resolve() == output_dir.resolve():
        raise ValueError("Choose a separate output directory to preserve the source feed.")
    stop_times_path = source_dir / "stop_times.txt"
    stop_times = pd.read_csv(stop_times_path, dtype=str)
    corrections: list[dict[str, str]] = []
    trips = None
    digest = sha256(stop_times_path.read_text(encoding="utf-8").encode()).hexdigest()
    if digest == LEGACY_STOP_TIMES_SHA256:
        trips = pd.read_csv(source_dir / "trips.txt", dtype=str)
        normalized = _restore_timetables(trips, corrections)
        trips = trips[trips["trip_id"].isin(normalized["trip_id"])]
        segments_normalized = len(normalized)
    else:
        normalized_groups = [
            normalize_trip(rows, corrections)
            for _, rows in stop_times.groupby("trip_id", sort=False)
        ]
        normalized = pd.concat(normalized_groups, ignore_index=True)
        segments_normalized = len(corrections)
    report = {
        "source_dir": str(source_dir),
        "output_dir": str(output_dir),
        "trips_processed": int(stop_times["trip_id"].nunique()),
        "trips_written": int(normalized["trip_id"].nunique()),
        "segments_normalized": segments_normalized,
        "corrections": corrections,
    }

    # A failed import must not replace the working schedule with raw input.
    output_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output_dir) as directory:
        staging = Path(directory)
        normalized.to_csv(staging / "stop_times.txt", index=False)
        if trips is not None:
            trips.to_csv(staging / "trips.txt", index=False, lineterminator="\r\n")
        for source in source_dir.glob("*.txt"):
            if not (staging / source.name).exists():
                shutil.copy2(source, staging / source.name)
        (staging / "validation_report.json").write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8"
        )
        for table in staging.iterdir():
            table.replace(output_dir / table.name)
    return report


if __name__ == "__main__":
    result = normalize_feed()
    print(json.dumps({key: value for key, value in result.items() if key != "corrections"}, indent=2))
