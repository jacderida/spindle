"""Turning a number of seconds into something a person can read."""


def format_duration(seconds: float) -> str:
    """`seconds` as `14m22s`, rounded to the whole second.

    Minutes and hours appear only when there are any, so a short rip reads `47s`.
    """
    whole = round(seconds)
    hours, rest = divmod(whole, 3600)
    minutes, remainder = divmod(rest, 60)
    if hours:
        return f"{hours}h{minutes:02}m{remainder:02}s"
    if minutes:
        return f"{minutes}m{remainder:02}s"
    return f"{remainder}s"
