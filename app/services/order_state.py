STATUSES = ("PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED")


def is_actor_allowed(
    current: str,
    requested: str,
    role: str,
    *,
    owns_order: bool = False,
    is_assigned_rider: bool = False,
    payment_status: str = "PENDING",
) -> bool:
    if current not in STATUSES or requested not in STATUSES:
        return False
    if current == requested:
        return False

    if role == "admin":
        if (current, requested) in (
            ("PLACED", "ACCEPTED"),
            ("ACCEPTED", "READY"),
            ("READY", "PICKED_UP"),
            ("PICKED_UP", "DELIVERED"),
        ):
            if (current, requested) == ("PLACED", "ACCEPTED"):
                return payment_status == "PAID"
            return True
        if requested == "CANCELLED" and current in ("PLACED", "ACCEPTED", "READY"):
            return True
        return False

    if role == "restaurant" and owns_order:
        if (current, requested) in (
            ("PLACED", "ACCEPTED"),
            ("ACCEPTED", "READY"),
        ):
            if (current, requested) == ("PLACED", "ACCEPTED"):
                return payment_status == "PAID"
            return True
        return requested == "CANCELLED" and current in ("PLACED", "ACCEPTED", "READY")

    if role == "rider" and is_assigned_rider:
        return (current, requested) in (
            ("READY", "PICKED_UP"),
            ("PICKED_UP", "DELIVERED"),
        )

    if role == "customer" and owns_order:
        return requested == "CANCELLED" and current in ("PLACED", "ACCEPTED")

    return False
