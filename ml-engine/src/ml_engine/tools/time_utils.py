from datetime import datetime, timezone


def convert_to_epoch_ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def convert_from_epoch_ms(value: int | float) -> datetime:
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
