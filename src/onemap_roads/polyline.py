"""Google polyline decoder and segment splitting."""

from __future__ import annotations


def decode_polyline(encoded: str, precision: int = 5) -> list[tuple[float, float]]:
    """Decode a Google-encoded polyline string into (lat, lon) coordinate pairs.

    Uses the standard algorithm: https://developers.google.com/maps/documentation/utilities/polylinealgorithm
    """
    coords: list[tuple[float, float]] = []
    index = 0
    lat = 0
    lon = 0
    factor = 10 ** precision

    while index < len(encoded):
        # Decode latitude
        shift = 0
        result = 0
        while True:
            b = ord(encoded[index]) - 63
            index += 1
            result |= (b & 0x1F) << shift
            shift += 5
            if b < 0x20:
                break
        lat += (~(result >> 1) if (result & 1) else (result >> 1))

        # Decode longitude
        shift = 0
        result = 0
        while True:
            b = ord(encoded[index]) - 63
            index += 1
            result |= (b & 0x1F) << shift
            shift += 5
            if b < 0x20:
                break
        lon += (~(result >> 1) if (result & 1) else (result >> 1))

        coords.append((lat / factor, lon / factor))

    return coords


def _haversine_approx_sq(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Squared approximate distance for nearest-point matching (no sqrt needed)."""
    dlat = lat1 - lat2
    dlon = lon1 - lon2
    return dlat * dlat + dlon * dlon


def segment_polyline(
    polyline_coords: list[tuple[float, float]],
    waypoints: list[tuple[float, float]],
) -> list[list[tuple[float, float]]]:
    """Split a decoded polyline into segments between consecutive waypoints.

    Uses nearest-point matching with monotonic index enforcement:
    each waypoint must match a polyline point at or after the previous match.

    Returns N-1 segments for N waypoints, where each segment includes
    both the start and end matched points.
    """
    if len(waypoints) < 2:
        return []

    # Find the polyline index nearest to each waypoint (monotonic)
    matched_indices: list[int] = []
    search_start = 0

    for wp_lat, wp_lon in waypoints:
        best_idx = search_start
        best_dist = _haversine_approx_sq(
            polyline_coords[search_start][0], polyline_coords[search_start][1],
            wp_lat, wp_lon,
        )
        for i in range(search_start + 1, len(polyline_coords)):
            d = _haversine_approx_sq(
                polyline_coords[i][0], polyline_coords[i][1],
                wp_lat, wp_lon,
            )
            if d < best_dist:
                best_dist = d
                best_idx = i
        matched_indices.append(best_idx)
        search_start = best_idx

    # Build segments
    segments: list[list[tuple[float, float]]] = []
    for i in range(len(matched_indices) - 1):
        start = matched_indices[i]
        end = matched_indices[i + 1]
        segments.append(polyline_coords[start : end + 1])

    return segments
