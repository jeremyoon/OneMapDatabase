"""Tests for the route response parser."""

import json
import pytest
from onemap_roads.parser import parse_route_response


SAMPLE_RESPONSE = json.dumps({
    "status_message": "Found route between points",
    "route_geometry": "_p~iF~ps|U_ulLnnqC_mqNvxq`@",
    "status": 0,
    "route_instructions": [
        ["Head", "STREET A", 500, "1.30000,103.80000", 60, "500m", "North", "North East", "driving", "Head North On Street A"],
        ["Left", "STREET B", 300, "1.30500,103.80100", 40, "300m", "East", "North", "driving", "Turn Left Onto Street B"],
        ["Destination", "STREET B", 0, "1.30800,103.80200", 0, "0m", "North", "South", "driving", "You Have Arrived"],
    ],
    "route_summary": {
        "total_distance": 800,
        "total_time": 100,
    },
})


class TestParseRouteResponse:
    def test_basic_parse(self):
        result = parse_route_response(
            SAMPLE_RESPONSE, "1.30000,103.80000", "1.30800,103.80200"
        )

        assert result is not None
        assert result.total_distance_m == 800
        assert result.total_time_s == 100

    def test_nodes_extracted(self):
        result = parse_route_response(
            SAMPLE_RESPONSE, "1.30000,103.80000", "1.30800,103.80200"
        )

        assert len(result.nodes) == 3
        assert result.nodes[0].coord_str == "1.30000,103.80000"
        assert result.nodes[1].coord_str == "1.30500,103.80100"
        assert result.nodes[2].coord_str == "1.30800,103.80200"

    def test_edges_extracted(self):
        result = parse_route_response(
            SAMPLE_RESPONSE, "1.30000,103.80000", "1.30800,103.80200"
        )

        assert len(result.edges) == 2
        # First edge: STREET A
        e0 = result.edges[0]
        assert e0.from_node == "1.30000,103.80000"
        assert e0.to_node == "1.30500,103.80100"
        assert e0.street_name == "STREET A"
        assert e0.distance_m == 500

        # Second edge: STREET B
        e1 = result.edges[1]
        assert e1.from_node == "1.30500,103.80100"
        assert e1.to_node == "1.30800,103.80200"
        assert e1.street_name == "STREET B"
        assert e1.distance_m == 300

    def test_turn_direction_from_next_instruction(self):
        result = parse_route_response(
            SAMPLE_RESPONSE, "1.30000,103.80000", "1.30800,103.80200"
        )

        # Turn direction at node[1] comes from instruction[1]'s direction field
        assert result.edges[0].turn_direction == "Left"
        assert result.edges[1].turn_direction == "Destination"

    def test_no_route(self):
        no_route = json.dumps({"status_message": "No route found", "status": 1})
        result = parse_route_response(no_route, "1.3,103.8", "1.4,103.9")
        assert result is None

    def test_empty_instructions(self):
        empty = json.dumps({
            "status_message": "Found route between points",
            "route_geometry": "",
            "route_instructions": [],
            "route_summary": {"total_distance": 0, "total_time": 0},
        })
        result = parse_route_response(empty, "1.3,103.8", "1.4,103.9")
        assert result is None

    def test_node_identity_preserves_raw_string(self):
        """Verify that coord_str is the exact raw string from the API."""
        result = parse_route_response(
            SAMPLE_RESPONSE, "1.30000,103.80000", "1.30800,103.80200"
        )
        # These should be the literal strings from the response, not reformatted
        assert result.nodes[0].coord_str == "1.30000,103.80000"
        assert result.nodes[1].coord_str == "1.30500,103.80100"
