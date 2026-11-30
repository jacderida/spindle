import pytest

from spindle.duration import format_duration


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0, "0s"),
        (0.4, "0s"),
        (1, "1s"),
        (59, "59s"),
        (59.7, "1m00s"),  # rounded up, so it must carry into the minute
        (60, "1m00s"),
        (61, "1m01s"),
        (862.4, "14m22s"),
        (3600, "1h00m00s"),
        (3725, "1h02m05s"),
        (45296, "12h34m56s"),
    ],
)
def test_format_duration(seconds: float, expected: str) -> None:
    assert format_duration(seconds) == expected
