from src.transit_graph import build_graph, build_transit_graph


def test_transit_graph_builds_despite_legacy_gtfs_time_values():
    graph = build_graph()

    assert graph.number_of_nodes() == 90
    assert graph.number_of_edges() > 0


def test_transit_edges_have_route_and_positive_travel_time():
    graph = build_graph()
    _, _, edge = next(iter(graph.edges(data=True)))

    assert edge["mode"] == "bus"
    assert edge["route_id"]
    assert edge["route_name"]
    assert edge["travel_time"] > 0


def test_graph_has_transfer_edges_for_shared_stop_names():
    graph = build_graph()
    transfer_edges = [
        data for _, _, data in graph.edges(data=True) if data["mode"] == "transfer"
    ]

    assert transfer_edges


def test_graph_skips_non_monotonic_bus_legs():
    feed = {
        "stops": [
            {"stop_id": "a", "stop_name": "A", "stop_lat": "37.0", "stop_lon": "-120.0"},
            {"stop_id": "b", "stop_name": "B", "stop_lat": "37.001", "stop_lon": "-120.0"},
            {"stop_id": "c", "stop_name": "C", "stop_lat": "37.002", "stop_lon": "-120.0"},
        ],
        "routes": [{"route_id": "r", "route_short_name": "R"}],
        "trips": [{"trip_id": "valid", "route_id": "r"}, {"trip_id": "invalid", "route_id": "r"}],
        "stop_times": [
            {"trip_id": "valid", "stop_id": "a", "stop_sequence": "1", "departure_time": "08:00:00", "arrival_time": "08:00:00"},
            {"trip_id": "valid", "stop_id": "b", "stop_sequence": "2", "departure_time": "08:05:00", "arrival_time": "08:05:00"},
            {"trip_id": "invalid", "stop_id": "b", "stop_sequence": "1", "departure_time": "08:10:00", "arrival_time": "08:10:00"},
            {"trip_id": "invalid", "stop_id": "c", "stop_sequence": "2", "departure_time": "08:09:00", "arrival_time": "08:09:00"},
        ],
    }

    graph = build_transit_graph(feed)
    assert [
        (u, v, edge["trip_id"])
        for u, v, edge in graph.edges(data=True) if edge["mode"] == "bus"
    ] == [("a", "b", "valid")]


def test_graph_restores_missing_intermediate_numbered_stops():
    feed = {
        "stops": [
            {"stop_id": "route_1", "stop_name": "A", "stop_lat": "37.0", "stop_lon": "-120.0"},
            {"stop_id": "route_2", "stop_name": "B", "stop_lat": "37.001", "stop_lon": "-120.0"},
            {"stop_id": "route_3", "stop_name": "C", "stop_lat": "37.002", "stop_lon": "-120.0"},
        ],
        "routes": [{"route_id": "r", "route_short_name": "R"}],
        "trips": [{"trip_id": "trip", "route_id": "r"}],
        "stop_times": [
            {"trip_id": "trip", "stop_id": "route_1", "stop_sequence": 1, "departure_time": "14:00:00", "arrival_time": "14:00:00"},
            {"trip_id": "trip", "stop_id": "route_3", "stop_sequence": 3, "departure_time": "14:02:00", "arrival_time": "14:02:00"},
        ],
    }

    graph = build_transit_graph(feed)

    assert [
        (u, v, edge["departure_time"], edge["arrival_time"])
        for u, v, edge in graph.edges(data=True)
        if edge["mode"] == "bus"
    ] == [
        ("route_1", "route_2", "14:00:00", "14:01:00"),
        ("route_2", "route_3", "14:01:00", "14:02:00"),
    ]


def test_graph_respects_express_skips_and_numeric_sequence_order():
    feed = {
        "stops": [
            {"stop_id": f"r_{n}", "stop_name": str(n), "stop_lat": 37, "stop_lon": -120}
            for n in range(1, 5)
        ],
        "routes": [{"route_id": "r", "route_short_name": "R"}],
        "trips": [{"trip_id": "trip", "route_id": "r"}],
        "stop_times": [
            {"trip_id": "trip", "stop_id": f"r_{n}", "stop_sequence": seq,
             "departure_time": time, "arrival_time": time}
            for n, seq, time in [(3, "10", "24:10:00"), (1, "2", "23:58:00")]
        ],
    }
    graph = build_transit_graph(feed)

    assert [
        (u, v) for u, v, edge in graph.edges(data=True) if edge["mode"] == "bus"
    ] == [("r_1", "r_3")]
