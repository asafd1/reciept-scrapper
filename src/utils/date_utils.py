"""
Date utilities — port of DateUtils.gs
"""
from datetime import datetime, timedelta


def format_date_for_gmail(date: datetime) -> str:
    """Format a datetime to Gmail query format: YYYY/MM/DD."""
    return date.strftime("%Y/%m/%d")


def get_date_days_ago(days_back: int) -> datetime:
    """Return a datetime at midnight, N days before today."""
    d = datetime.now() - timedelta(days=days_back)
    return d.replace(hour=0, minute=0, second=0, microsecond=0)


def parse_gmail_date_string(date_string: str) -> datetime:
    """Parse a YYYY/MM/DD string; raises ValueError on bad input."""
    if not date_string:
        raise ValueError("Empty date string")
    try:
        return datetime.strptime(date_string, "%Y/%m/%d")
    except ValueError:
        raise ValueError(f"Invalid date format: '{date_string}'. Expected YYYY/MM/DD")


def build_date_range_query(time_range_config) -> list[str]:
    """
    Return Gmail query parts for the given time range config.
    Returns empty list if filtering is disabled.
    """
    if not time_range_config or not time_range_config.enabled:
        return []

    parts: list[str] = []

    if time_range_config.start_date:
        parse_gmail_date_string(time_range_config.start_date)  # validate
        parts.append(f"after:{time_range_config.start_date}")
    elif time_range_config.days_back is not None and time_range_config.days_back >= 0:
        start = get_date_days_ago(time_range_config.days_back)
        parts.append(f"after:{format_date_for_gmail(start)}")

    if time_range_config.end_date:
        parse_gmail_date_string(time_range_config.end_date)  # validate
        parts.append(f"before:{time_range_config.end_date}")

    return parts
