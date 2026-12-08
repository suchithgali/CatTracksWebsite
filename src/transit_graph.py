from __future__ import annotations

import networkx as nx

from src.gtfs_loader import gtfs_time_to_seconds, load_gtfs, seconds_to_gtfs_time


def normalize_stop_name(value: str) -> str:
    return " ".join(str(value).lower().replace("&", "and").split())


def walking_time(first: dict, second: dict) -> int:
    distance = stop_distance_meters(first, second)
    return max(int(distance / 1.4), 1)


def stop_distance_meters(first: dict, second: dict) -> float:
    latitude_distance = (float(first["stop_lat"]) - float(second["stop_lat"])) * 111_000
    longitude_distance = (
        (float(first["stop_lon"]) - float(second["stop_lon"]))
        * 111_000
        * 0.8
    )
    return max((latitude_distance**2 + longitude_distance**2) ** 0.5, 1)


def _restore_intermediate_stops(
    rows: list[dict],
    untimed_stops: set[str],
) -> list[dict]:
    """Fill only matching gaps in both the stop IDs and the trip sequence."""
    if len(rows) < 2 or not untimed_stops:
        return rows
    completed: list[dict] = []
    for current, following in zip(rows, rows[1:]):
        completed.append(current)
        start = int(current["stop_sequence"])
        end = int(following["stop_sequence"])
        if not 1 < end - start <= len(untimed_stops) + 1:
            continue
        prefix, _, suffix = current["stop_id"].rpartition("_")
        if not prefix or suffix != str(start) or following["stop_id"] != f"{prefix}_{end}":
            continue
        # A stop timed on another trip may be intentionally skipped here.
        missing = [f"{prefix}_{number}" for number in range(start + 1, end)]
        if not untimed_stops.issuperset(missing):
            continue

        departure = gtfs_time_to_seconds(current["departure_time"])
        arrival = gtfs_time_to_seconds(following["arrival_time"])
        if arrival - departure < end - start:
            continue
        interval = (arrival - departure) / (end - start)
        for offset, stop_id in enumerate(missing, 1):
            timestamp = seconds_to_gtfs_time(round(departure + interval * offset))
            completed.append(
                {
                    "trip_id": current["trip_id"],
                    "stop_id": stop_id,
                    "stop_sequence": start + offset,
                    "arrival_time": timestamp,
                    "departure_time": timestamp,
                }
            )
    completed.append(rows[-1])
    return completed


def build_transit_graph(feed: dict[str, list[dict]]) -> nx.MultiDiGraph:
    """Build a directed transit graph from a GTFS feed."""
    stops = feed["stops"]
    routes = feed["routes"]
    trips = feed["trips"]
    stop_times = feed["stop_times"]

    stop_lookup = {stop["stop_id"]: stop for stop in stops}
    route_lookup = {route["route_id"]: route["route_short_name"] for route in routes}

    graph = nx.MultiDiGraph()

    for stop_id, stop in stop_lookup.items():
        graph.add_node(
            stop_id,
            name=stop["stop_name"],
            latitude=float(stop["stop_lat"]),
            longitude=float(stop["stop_lon"]),
            mode="bus_stop",
        )

    trip_routes = {trip["trip_id"]: trip["route_id"] for trip in trips}

    trips_by_id: dict[str, list[dict]] = {}
    for stop_time in stop_times:
        trips_by_id.setdefault(stop_time["trip_id"], []).append(stop_time)

    untimed_stops = set(stop_lookup).difference(row["stop_id"] for row in stop_times)
    for trip_id, trip_stop_times in trips_by_id.items():
        ordered = sorted(trip_stop_times, key=lambda row: int(row["stop_sequence"]))
        rows = _restore_intermediate_stops(ordered, untimed_stops)
        route_id = trip_routes[trip_id]
        route_name = route_lookup.get(route_id, route_id)

        for current, following in zip(rows, rows[1:]):
            departure = gtfs_time_to_seconds(current["departure_time"])
            arrival = gtfs_time_to_seconds(following["arrival_time"])

            if current["stop_id"] not in stop_lookup:
                raise ValueError(f"Unknown stop ID: {current['stop_id']}")

            if following["stop_id"] not in stop_lookup:
                raise ValueError(f"Unknown stop ID: {following['stop_id']}")

            # A malformed stop-time pair cannot represent a usable trip leg.
            # Keeping it with a one-second fallback makes static routing prefer
            # an impossible bus over a valid scheduled or walking connection.
            if arrival < departure:
                continue

            edge_data = {
                "mode": "bus",
                "trip_id": trip_id,
                "route_id": route_id,
                "route_name": route_name,
                "departure_time": current["departure_time"],
                "arrival_time": following["arrival_time"],
                "travel_time": max(arrival - departure, 1),
                "distance_meters": stop_distance_meters(
                    stop_lookup[current["stop_id"]],
                    stop_lookup[following["stop_id"]],
                ),
                "weight": max(arrival - departure, 1),
            }
            graph.add_edge(current["stop_id"], following["stop_id"], **edge_data)

    stops_by_name: dict[str, list[str]] = {}
    for stop_id, stop in stop_lookup.items():
        key = normalize_stop_name(stop["stop_name"])
        stops_by_name.setdefault(key, []).append(stop_id)

    for stop_ids in stops_by_name.values():
        for current in stop_ids:
            for following in stop_ids:
                if current == following:
                    continue
                graph.add_edge(
                    current,
                    following,
                    mode="transfer",
                    route_id="",
                    route_name="Transfer",
                    travel_time=60,
                    distance_meters=0,
                    weight=60,
                )

    stop_items = list(stop_lookup.items())
    for current_id, current in stop_items:
        for following_id, following in stop_items:
            if current_id == following_id or normalize_stop_name(
                current["stop_name"]
            ) == normalize_stop_name(following["stop_name"]):
                continue
            travel_time = walking_time(current, following)
            graph.add_edge(
                current_id,
                following_id,
                mode="walk",
                route_id="",
                route_name="Walking",
                travel_time=travel_time,
                distance_meters=stop_distance_meters(current, following),
                weight=travel_time,
            )

    return graph

def build_graph() -> nx.MultiDiGraph:
    """Load GTFS data and build the transit graph."""
    return build_transit_graph(load_gtfs())

if __name__ == "__main__":
    graph = build_graph()

    print(f"Nodes: {graph.number_of_nodes()}")
    print(f"Edges: {graph.number_of_edges()}")
