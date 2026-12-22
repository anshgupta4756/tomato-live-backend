import math
from typing import TypeAlias

Position: TypeAlias = tuple[float, float] | None
AVG_SPEED_KMPH = 20
EARTH_RADIUS_M = 6_371_000


def haversine_m(start: tuple[float, float], end: tuple[float, float]) -> float:
    start_lat, start_lng = map(math.radians, start)
    end_lat, end_lng = map(math.radians, end)
    lat_delta = end_lat - start_lat
    lng_delta = end_lng - start_lng
    haversine = (
        math.sin(lat_delta / 2) ** 2
        + math.cos(start_lat) * math.cos(end_lat) * math.sin(lng_delta / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1.0, haversine)))


def compute_eta(
    order_status: str,
    rider_pos: Position,
    restaurant_pos: Position,
    delivery_pos: Position,
    speed_kmph: float = AVG_SPEED_KMPH,
) -> dict[str, int | float | None]:
    status = order_status.upper()
    if status == "CANCELLED":
        return {"eta_seconds": None, "distance_m": None}
    if status == "DELIVERED":
        return {"eta_seconds": 0, "distance_m": 0.0}
    if rider_pos is None:
        return {"eta_seconds": None, "distance_m": None}
    if status == "READY":
        if restaurant_pos is None or delivery_pos is None:
            return {"eta_seconds": None, "distance_m": None}
        distance_m = haversine_m(rider_pos, restaurant_pos) + haversine_m(
            restaurant_pos, delivery_pos
        )
    elif status == "PICKED_UP":
        if delivery_pos is None:
            return {"eta_seconds": None, "distance_m": None}
        distance_m = haversine_m(rider_pos, delivery_pos)
    else:
        return {"eta_seconds": None, "distance_m": None}

    if speed_kmph <= 0:
        raise ValueError("speed_kmph must be greater than zero")
    eta_seconds = math.ceil(distance_m / 1000 / speed_kmph * 3600)
    return {"eta_seconds": max(0, eta_seconds), "distance_m": distance_m}
