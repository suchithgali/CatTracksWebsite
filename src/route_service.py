from __future__ import annotations

from functools import lru_cache
import heapq
from itertools import count
import math

import networkx as nx

from src.gtfs_loader import gtfs_time_to_seconds
from src.road_routing import geocode_location, route_between, route_geometry
from src.transit_graph import build_graph, normalize_stop_name


class RouteError(ValueError):
    pass

ACCESS_DRIVING_THRESHOLD_METERS = 1_600
TRANSFER_PENALTY_SECONDS = 120
WALKING_DISTANCE_PENALTY = 0.15
TRANSIT_DISTANCE_PENALTY = 0.02
LEGACY_MAX_WALK_SECONDS = 1_800


def _distance_meters(first: dict, second: dict) -> float:
    latitude_distance = (first["latitude"] - second["latitude"]) * 111_000
    longitude_distance = (
        (first["longitude"] - second["longitude"]) * 111_000 * 0.8
    )
    return max((latitude_distance**2 + longitude_distance**2) ** 0.5, 1)


@lru_cache(maxsize=1)
def get_graph() -> nx.MultiDiGraph:
    return build_graph()


def _stop_ids_by_name(graph: nx.MultiDiGraph, name: str) -> list[str]:
    target = normalize_stop_name(name)
    return [
        node
        for node, data in graph.nodes(data=True)
        if normalize_stop_name(data.get("name", "")) == target
    ]


def _edge_penalty(edge: dict) -> float:
    distance = float(edge.get("distance_meters", 0))
    if edge["mode"] == "transfer":
        return TRANSFER_PENALTY_SECONDS
    if edge["mode"] == "walk":
        return distance * WALKING_DISTANCE_PENALTY
    return distance * TRANSIT_DISTANCE_PENALTY


def _routing_cost(_from: str, _to: str, edge_options: dict) -> float:
    """Balance arrival time, walking burden, distance, and transfers."""
    edge = min(edge_options.values(), key=lambda value: value["weight"])
    return float(edge["travel_time"]) + _edge_penalty(edge)


def _static_edge_cost(
    current: str,
    following: str,
    edge_options: dict,
    max_walk_seconds: int | None,
) -> float:
    edge = min(edge_options.values(), key=lambda value: value["weight"])
    if (
        max_walk_seconds is not None
        and edge["mode"] == "walk"
        and edge["travel_time"] > max_walk_seconds
    ):
        return math.inf
    return _routing_cost(current, following, edge_options)


def _time_to_seconds(value: str) -> int:
    try:
        hours, minutes = (int(part) for part in value.split(":")[:2])
    except (TypeError, ValueError) as error:
        raise RouteError("Departure time must use HH:MM format.") from error
    if not 0 <= hours <= 23 or not 0 <= minutes <= 59:
        raise RouteError("Departure time must use HH:MM format.")
    return hours * 3600 + minutes * 60


def _clock_time(seconds: int) -> str:
    return f"{(seconds // 3600) % 24:02d}:{(seconds % 3600) // 60:02d}"


def _schedule_summary(
    graph: nx.MultiDiGraph,
    path: list[str],
    selected_edges: list[dict],
    departure_seconds: int,
) -> dict[str, object]:
    current_time = departure_seconds
    wait_seconds = 0
    bus_edges = 0
    first_wait: tuple[int, int, str, str] | None = None
    for current, edge in zip(path, selected_edges):
        if edge["mode"] == "bus":
            bus_edges += 1
            bus_departure = gtfs_time_to_seconds(edge["departure_time"])
            if bus_departure > current_time and first_wait is None:
                first_wait = (
                    bus_departure - current_time,
                    bus_departure,
                    graph.nodes[current]["name"],
                    edge["route_name"],
                )
            wait_seconds += max(bus_departure - current_time, 0)
            current_time = gtfs_time_to_seconds(edge["arrival_time"])
        else:
            current_time += edge["travel_time"]

    if first_wait:
        seconds, bus_departure, stop_name, route_name = first_wait
        return {
            "wait_seconds": wait_seconds,
            "schedule_message": (
                f"Wait {max(1, round(seconds / 60))} min at {stop_name} "
                f"for {route_name}, departing at "
                f"{_clock_time(bus_departure)}."
            ),
        }
    if bus_edges == 0:
        return {
            "wait_seconds": 0,
            "schedule_message": (
                "No scheduled bus connection was found after your departure "
                "time; walking is the available route."
            ),
        }
    return {"wait_seconds": wait_seconds}


def _best_scheduled_path(
    graph: nx.MultiDiGraph,
    origins: list[str],
    destinations: list[str],
    departure_seconds: int,
) -> tuple[list[str], int, list[dict]]:
    # Process arrivals chronologically. A later arrival can still reduce
    # walking and catch the same connection, including staying on the bus.
    best_penalty: dict[str, float] = {}
    order = count()
    queue = [
        (departure_seconds, 0.0, next(order), origin, [origin], [])
        for origin in origins
    ]
    while queue:
        arrival, penalty, _, current, path, selected_edges = heapq.heappop(queue)
        if penalty >= best_penalty.get(current, math.inf):
            continue
        best_penalty[current] = penalty
        if current in destinations:
            return path, arrival, selected_edges
        for _, following, edge in graph.out_edges(current, data=True):
            next_penalty = penalty + _edge_penalty(edge)
            if next_penalty >= best_penalty.get(following, math.inf):
                continue
            if edge["mode"] == "bus":
                departure = gtfs_time_to_seconds(edge["departure_time"])
                next_arrival = gtfs_time_to_seconds(edge["arrival_time"])
                if departure < arrival or next_arrival < departure:
                    continue
            else:
                next_arrival = arrival + edge["travel_time"]
            heapq.heappush(
                queue,
                (
                    next_arrival,
                    next_penalty,
                    next(order),
                    following,
                    [*path, following],
                    [*selected_edges, edge],
                ),
            )
    raise RouteError("No route is available after the selected departure time.")


def _best_path(
    graph: nx.MultiDiGraph,
    origins: list[str],
    destinations: list[str],
    max_walk_seconds: int | None = None,
) -> list[str]:
    best_path: list[str] | None = None
    best_weight: float | None = None

    for origin in origins:
        for destination in destinations:
            try:
                path = nx.shortest_path(
                    graph,
                    origin,
                    destination,
                    weight=lambda current, following, options: _static_edge_cost(
                        current,
                        following,
                        options,
                        max_walk_seconds,
                    ),
                )
                weight = sum(
                    _static_edge_cost(
                        current,
                        following,
                        graph.get_edge_data(current, following),
                        max_walk_seconds,
                    )
                    for current, following in zip(path, path[1:])
                )
                if not math.isfinite(weight):
                    continue
            except nx.NetworkXNoPath:
                continue
            if best_weight is None or weight < best_weight:
                best_path = path
                best_weight = weight

    if best_path is None:
        raise RouteError("No route could be found between these stops.")
    return best_path


def _route_for_path(
    graph: nx.MultiDiGraph,
    path: list[str],
    selected_edges: list[dict] | None = None,
) -> dict:
    segments = []
    total_time = 0
    total_distance = 0.0
    points = [
        {
            "name": graph.nodes[node]["name"],
            "latitude": graph.nodes[node]["latitude"],
            "longitude": graph.nodes[node]["longitude"],
        }
        for node in path
    ]

    for edge_index, (current, following) in enumerate(zip(path, path[1:])):
        edge = (
            selected_edges[edge_index]
            if selected_edges is not None
            else min(
                graph.get_edge_data(current, following).values(),
                key=lambda value: value["weight"],
            )
        )
        total_time += edge["travel_time"]
        total_distance += edge.get("distance_meters", 0)
        segment = {
            "mode": edge["mode"],
            "route": edge["route_name"],
            "from": graph.nodes[current]["name"],
            "to": graph.nodes[following]["name"],
            "travel_time": edge["travel_time"],
            "distance_meters": edge.get("distance_meters", 0),
        }
        if segment["from"] == segment["to"]:
            continue
        if (
            segments
            and segments[-1]["mode"] == segment["mode"]
            and segments[-1]["route"] == segment["route"]
            and (
                selected_edges is None
                or edge.get("trip_id") == selected_edges[edge_index - 1].get("trip_id")
            )
        ):
            segments[-1]["to"] = segment["to"]
            segments[-1]["travel_time"] += segment["travel_time"]
            segments[-1]["distance_meters"] += segment["distance_meters"]
        else:
            segments.append(segment)

    segments = [
        segment
        for segment in segments
        if segment["from"] != segment["to"]
    ]
    return {
        "status": "ok",
        "duration_seconds": total_time,
        "distance_meters": total_distance,
        "points": points,
        "stops": [graph.nodes[node]["name"] for node in path],
        "segments": segments,
    }


def _transit_route(
    graph: nx.MultiDiGraph,
    origins: list[str],
    destinations: list[str],
    departure_seconds: int | None,
    max_walk_seconds: int | None,
) -> dict:
    if departure_seconds is None:
        path = _best_path(graph, origins, destinations, max_walk_seconds)
        return _route_for_path(graph, path)

    path, arrival, edges = _best_scheduled_path(graph, origins, destinations, departure_seconds)
    route = _route_for_path(graph, path, edges)
    route["duration_seconds"] = arrival - departure_seconds
    route.update(_schedule_summary(graph, path, edges, departure_seconds))
    return route


def _finish_route(route: dict, start: str, end: str, departure_time: str | None) -> dict:
    """Request geometry once, after adding any access legs."""
    road_route = route_geometry(route["points"])
    if departure_time:
        route["departure_time"] = departure_time
    return {
        **route,
        "from": start,
        "to": end,
        "distance_meters": round(route["distance_meters"], 1),
        "geometry": road_route["geometry"],
        "geometry_source": road_route["source"],
        "directions": road_route.get("directions", []),
    }


def find_route(
    from_stop: str,
    to_stop: str,
    graph: nx.MultiDiGraph | None = None,
    departure_time: str | None = None,
    max_walk_seconds: int | None = None,
) -> dict:
    graph = graph or get_graph()
    origins = _stop_ids_by_name(graph, from_stop)
    destinations = _stop_ids_by_name(graph, to_stop)

    if not origins:
        raise RouteError(f"Unknown starting stop: {from_stop}")
    if not destinations:
        raise RouteError(f"Unknown destination stop: {to_stop}")

    departure_seconds = _time_to_seconds(departure_time) if departure_time else None
    route = _transit_route(graph, origins, destinations, departure_seconds, max_walk_seconds)
    return _finish_route(route, from_stop, to_stop, departure_time)


def _access_leg(start: dict, end: dict) -> dict | None:
    distance = _distance_meters(start, end)
    if distance <= 1:
        return None
    driving = distance > ACCESS_DRIVING_THRESHOLD_METERS
    if driving:
        road = route_between(start, end)
        distance = road.get("distance_meters", distance)
        duration = road.get("duration_seconds", distance / 13.4)
    else:
        duration = distance / 1.4
    return {
        "mode": "drive" if driving else "walk",
        "route": "Driving" if driving else "Walking",
        "from": start["name"],
        "to": end["name"],
        "travel_time": max(int(duration), 1),
        "distance_meters": distance,
    }


def find_custom_route(
    from_location: str,
    to_location: str,
    graph: nx.MultiDiGraph | None = None,
    departure_time: str | None = None,
    max_walk_seconds: int | None = None,
) -> dict:
    """Route from arbitrary locations through the transit network."""
    graph = graph or get_graph()
    departure_seconds = _time_to_seconds(departure_time) if departure_time else None
    try:
        departure, origins = _location_for_input(graph, from_location)
        destination, destinations = _location_for_input(graph, to_location)
    except ValueError as error:
        raise RouteError(str(error)) from error

    start_stop = graph.nodes[origins[0]]
    end_stop = graph.nodes[destinations[0]]
    first_leg = _access_leg(departure, start_stop)
    last_leg = _access_leg(end_stop, destination)
    if departure_seconds is not None and first_leg:
        departure_seconds += first_leg["travel_time"]

    route = _transit_route(graph, origins, destinations, departure_seconds, max_walk_seconds)
    if first_leg:
        route["segments"].insert(0, first_leg)
        route["points"].insert(0, departure)
    if last_leg:
        route["segments"].append(last_leg)
        route["points"].append(destination)
    for leg in (first_leg, last_leg):
        if leg:
            route["duration_seconds"] += leg["travel_time"]
            route["distance_meters"] += leg["distance_meters"]
    route["access_stops"] = {"from": start_stop["name"], "to": end_stop["name"]}
    return _finish_route(route, from_location, to_location, departure_time)


def _location_for_input(graph: nx.MultiDiGraph, location: str) -> tuple[dict, list[str]]:
    """Resolve an endpoint and all lines serving its access stop."""
    stop_ids = _stop_ids_by_name(graph, location)
    if stop_ids:
        return graph.nodes[stop_ids[0]], stop_ids

    point = geocode_location(location)
    nearest = min(graph.nodes.values(), key=lambda stop: _distance_meters(point, stop))
    # Several lines can share one physical stop. Choosing the first line
    # would charge a transfer before the rider even boards.
    stop_ids = [
        node for node in _stop_ids_by_name(graph, nearest["name"])
        if graph.nodes[node]["latitude"] == nearest["latitude"]
        and graph.nodes[node]["longitude"] == nearest["longitude"]
    ]
    return point, stop_ids


def find_route_request(
    from_location: str,
    to_location: str,
    graph: nx.MultiDiGraph | None = None,
    departure_time: str | None = None,
    max_walk_seconds: int | None = None,
) -> dict:
    """Use stop names directly, or geocode arbitrary departure/destination text."""
    graph = graph or get_graph()
    if _stop_ids_by_name(graph, from_location) and _stop_ids_by_name(graph, to_location):
        return find_route(
            from_location,
            to_location,
            graph,
            departure_time,
            max_walk_seconds,
        )
    return find_custom_route(
        from_location,
        to_location,
        graph,
        departure_time,
        max_walk_seconds,
    )
