"""Local wall-clock formats seen in OASA vehicle fixes."""
from datetime import datetime


def parse_local_fix(raw: str) -> datetime:
    value = raw.strip()
    if value[4:5] == "-":
        if len(value) < 19 or value[10] not in " T":
            raise ValueError("Invalid OASA wall time")
        if len(value) > 19 and not (
            value[19] == "." and 1 <= len(value[20:]) <= 6 and value[20:].isdigit()
        ):
            raise ValueError("Invalid OASA fractional seconds")
        return datetime.fromisoformat(value)
    return datetime.strptime(value, "%b %d %Y %I:%M:%S:%f%p")
