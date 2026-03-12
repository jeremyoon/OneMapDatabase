"""Tests for polyline decoder and segmentation."""

import pytest
from onemap_roads.polyline import decode_polyline, segment_polyline


class TestDecodePolyline:
    def test_known_encoding(self):
        # Standard example: "_p~iF~ps|U_ulLnnqC_mqNvxq`@"
        # Expected: [(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)]
        coords = decode_polyline("_p~iF~ps|U_ulLnnqC_mqNvxq`@")
        assert len(coords) == 3
        assert abs(coords[0][0] - 38.5) < 0.001
        assert abs(coords[0][1] - (-120.2)) < 0.001
        assert abs(coords[1][0] - 40.7) < 0.001
        assert abs(coords[1][1] - (-120.95)) < 0.001
        assert abs(coords[2][0] - 43.252) < 0.001
        assert abs(coords[2][1] - (-126.453)) < 0.001

    def test_empty_string(self):
        assert decode_polyline("") == []

    def test_single_point(self):
        # Encode (0, 0) → "??" (each coord encodes as "?")
        coords = decode_polyline("??")
        assert len(coords) == 1
        assert abs(coords[0][0]) < 0.001
        assert abs(coords[0][1]) < 0.001

    def test_singapore_coords(self):
        # Encode (1.3, 103.8) → "_||F_mpxR"
        coords = decode_polyline("_||F_mpxR")
        assert len(coords) >= 1
        assert abs(coords[0][0] - 1.3) < 0.001
        assert abs(coords[0][1] - 103.8) < 0.001


class TestSegmentPolyline:
    def test_basic_segmentation(self):
        polyline = [(0, 0), (1, 1), (2, 2), (3, 3), (4, 4)]
        waypoints = [(0, 0), (2, 2), (4, 4)]
        segments = segment_polyline(polyline, waypoints)

        assert len(segments) == 2
        assert segments[0] == [(0, 0), (1, 1), (2, 2)]
        assert segments[1] == [(2, 2), (3, 3), (4, 4)]

    def test_single_waypoint(self):
        polyline = [(0, 0), (1, 1)]
        waypoints = [(0, 0)]
        segments = segment_polyline(polyline, waypoints)
        assert segments == []

    def test_nearby_match(self):
        # Waypoints slightly off from polyline coords
        polyline = [(1.0, 103.0), (1.001, 103.001), (1.002, 103.002)]
        waypoints = [(1.00001, 103.00001), (1.00201, 103.00201)]
        segments = segment_polyline(polyline, waypoints)

        assert len(segments) == 1
        assert len(segments[0]) == 3

    def test_monotonic_enforcement(self):
        # Waypoints that could match earlier points but monotonic prevents it
        polyline = [(0, 0), (1, 0), (0.1, 0), (2, 0)]
        waypoints = [(0, 0), (0.1, 0)]
        segments = segment_polyline(polyline, waypoints)

        assert len(segments) == 1
        # Second waypoint should match index 2 (0.1, 0), not index 0
        assert (0.1, 0) in segments[0]
