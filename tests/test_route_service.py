import pytest

from src.route_service import (
    RouteError,
    _routing_cost,
    find_custom_route,
    find_route,
)
from src.transit_graph import build_graph
from src.road_routing import geocode_location


def test_route_service_finds_a_route_from_campus():
    result = find_route(
        "University Transit Center",
        "Merced Mall Target",
        build_graph(),
    )

    assert result["status"] == "ok"
    assert result["segments"]
    assert result["stops"][0] == "University Transit Center"
    assert result["stops"][-1] == "Merced Mall Target"
    assert any(segment["mode"] == "bus" for segment in result["segments"])
    assert result["geometry"]["type"] == "LineString"
    assert result["geometry"]["coordinates"]
    assert "directions" in result
    assert all(
        segment["from"] != segment["to"]
        for segment in result["segments"]
    )


def test_custom_route_adds_walking_legs(monkeypatch):
    monkeypatch.setattr(
        "src.route_service.geocode_location",
        lambda location: {
            "name": location,
            "latitude": 37.3612 if location == "custom start" else 37.335,
            "longitude": -120.4324 if location == "custom start" else -120.486,
        },
    )
    result = find_custom_route(
        "custom start",
        "custom destination",
        build_graph(),
    )

    assert result["status"] == "ok"
    assert result["segments"][0]["mode"] == "walk"
    assert result["segments"][-1]["mode"] == "walk"
    assert any(segment["mode"] == "bus" for segment in result["segments"])
    assert result["access_stops"]["from"]
    assert result["access_stops"]["to"]


def test_custom_route_does_not_geocode_a_known_stop(monkeypatch):
    def geocode(location):
        if location == "custom destination":
            return {
                "name": location,
                "latitude": 37.335,
                "longitude": -120.486,
            }
        raise AssertionError(f"Known stop was sent to geocoder: {location}")

    monkeypatch.setattr("src.route_service.geocode_location", geocode)
    result = find_custom_route(
        "Cardella Rd. & M St. (Southbound)",
        "custom destination",
        build_graph(),
    )

    assert result["status"] == "ok"
    assert result["from"] == "Cardella Rd. & M St. (Southbound)"


def test_distant_custom_route_uses_driving_access(monkeypatch):
    monkeypatch.setattr(
        "src.route_service.geocode_location",
        lambda location: {
            "name": location,
            "latitude": 37.5 if location == "far start" else 37.335,
            "longitude": -121.9 if location == "far start" else -120.486,
        },
    )
    result = find_custom_route("far start", "custom destination", build_graph())

    assert result["segments"][0]["mode"] == "drive"
    assert result["segments"][0]["route"] == "Driving"


def test_driving_time_determines_which_departure_can_be_caught(monkeypatch):
    monkeypatch.setattr(
        "src.route_service.geocode_location",
        lambda name: {"name": name, "latitude": 37.38, "longitude": -120.477173},
    )
    monkeypatch.setattr(
        "src.route_service.route_between",
        lambda start, end: {"duration_seconds": 900, "distance_meters": 3600},
    )
    result = find_custom_route(
        "far start", "University Transit Center", build_graph(), departure_time="12:00"
    )

    drive, bus = result["segments"]
    assert drive["travel_time"] == 15 * 60
    assert bus["route"] == "Bobcat Express"
    assert result["schedule_message"].endswith("departing at 12:25.")
    assert result["wait_seconds"] == 10 * 60
    assert result["duration_seconds"] == 51 * 60


def test_geocoder_rejects_locations_outside_merced(monkeypatch):
    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return [{"lat": "37.77", "lon": "-122.42"}]

    monkeypatch.setattr("src.road_routing.requests.get", lambda *args, **kwargs: Response())

    try:
        geocode_location("Rite Aid / Walgreens")
    except ValueError as error:
        assert "outside the Merced CatTracks service area" in str(error)
    else:
        raise AssertionError("Expected an outside-service-area geocode error")


def test_routing_cost_prioritizes_time_but_penalizes_transfers_and_walking():
    walk = {
        "mode": "walk",
        "travel_time": 600,
        "distance_meters": 840,
        "weight": 600,
    }
    transfer = {
        "mode": "transfer",
        "travel_time": 60,
        "distance_meters": 0,
        "weight": 60,
    }
    bus = {
        "mode": "bus",
        "travel_time": 300,
        "distance_meters": 3000,
        "weight": 300,
    }

    assert _routing_cost("a", "b", {"walk": walk}) > _routing_cost("a", "b", {"bus": bus})
    assert _routing_cost("a", "b", {"transfer": transfer}) > transfer["travel_time"]


def test_departure_time_uses_schedule_and_returns_elapsed_duration():
    result = find_route(
        "University Transit Center",
        "Merced Mall Target",
        build_graph(),
        departure_time="08:00",
    )

    assert result["status"] == "ok"
    assert result["departure_time"] == "08:00"
    assert result["duration_seconds"] >= 0
    assert "wait_seconds" in result
    assert "schedule_message" in result or result["wait_seconds"] > 0


@pytest.mark.parametrize("departure", ["14:00", "23:59"])
def test_custom_route_accounts_for_the_walk_to_the_bus(monkeypatch, departure):
    monkeypatch.setattr(
        "src.route_service.geocode_location",
        lambda location: {
            "name": location,
            "latitude": 37.3561315,
            "longitude": -120.4833789,
        },
    )
    result = find_custom_route(
        "781 Irma Drive",
        "University Transit Center",
        build_graph(),
        departure_time=departure,
    )

    if departure == "23:59":
        assert result["schedule_message"].startswith("No scheduled bus connection")
        assert result["wait_seconds"] == 0
        assert all(segment["mode"] == "walk" for segment in result["segments"])
    else:
        walk, bus = result["segments"]
        assert walk["mode"] == "walk"
        assert bus["route"] == "C-2"
        assert result["wait_seconds"] == 25 * 60 - walk["travel_time"]
        assert result["schedule_message"].endswith("departing at 14:25.")
        assert result["duration_seconds"] == 36 * 60


def test_custom_destination_includes_final_walk_and_exact_time_boarding(monkeypatch):
    monkeypatch.setattr(
        "src.route_service.geocode_location",
        lambda name: {"name": name, "latitude": 37.362462, "longitude": -120.428115},
    )
    result = find_custom_route(
        "M Circle Bus Stop", "near campus", build_graph(), departure_time="12:14"
    )

    bus, walk = result["segments"]
    assert bus["route"] == "FastCat 2"
    assert walk["mode"] == "walk"
    assert result["wait_seconds"] == 0
    assert result["duration_seconds"] == 11 * 60 + walk["travel_time"]


def test_m_circle_to_transit_center_uses_restored_schedule_stop():
    result = find_route(
        "M Circle Bus Stop",
        "University Transit Center",
        build_graph(),
        departure_time="12:00",
    )

    assert result["status"] == "ok"
    assert result["wait_seconds"] == 14 * 60
    assert result["duration_seconds"] == 25 * 60
    assert result["schedule_message"].endswith("FastCat 2, departing at 12:14.")
    assert [s["mode"] for s in result["segments"]] == ["bus"]
    assert result["segments"][0]["travel_time"] == 11 * 60


def test_scheduled_rider_stays_on_the_bus_when_walking_would_catch_the_same_trip():
    result = find_route(
        "University Transit Center", "Merced Mall Target", build_graph(), departure_time="12:00"
    )

    assert [segment["route"] for segment in result["segments"]] == ["E-2"]
    assert "El Redondo Drive" in result["stops"]
    assert result["duration_seconds"] == 35 * 60
    assert result["wait_seconds"] == 9 * 60


def test_route_graph_does_not_select_non_monotonic_bus_legs():
    graph = build_graph()

    for _, _, edge in graph.edges(data=True):
        if edge["mode"] != "bus":
            continue
        assert edge["arrival_time"] >= edge["departure_time"]


def test_legacy_routing_uses_available_restored_transit_service():
    result = find_route(
        "University Transit Center",
        "Merced Mall Target",
        build_graph(),
        max_walk_seconds=1_800,
    )

    assert result["status"] == "ok"
    assert any(segment["mode"] == "bus" for segment in result["segments"])


def test_legacy_routing_rejects_a_long_walk_when_the_bus_only_runs_the_other_way():
    graph = build_graph().subgraph(["fastcat_6", "fastcat_7"])
    with pytest.raises(RouteError, match="No route could be found"):
        find_route("University Transit Center", "M Circle Bus Stop", graph, max_walk_seconds=1_800)
