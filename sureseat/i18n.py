"""Multilingual month names loaded from CSV.

``MONTHS`` maps a month name (any supported language) to its number. It falls
back to English if the CSV file is missing.
"""

import re

from . import config

_MONTHS_FALLBACK = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11,
    "december": 12,
}


def load_months(path=None):
    """Return a {month_name_lower: month_number} mapping."""
    path = path or config.MONTHS_FILE
    months = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            next(f)  # skip header
            for line in f:
                line = line.strip()
                if line:
                    name, num = line.rsplit(",", 1)
                    months[name.lower()] = int(num)
    except (OSError, ValueError):
        return dict(_MONTHS_FALLBACK)
    return months or dict(_MONTHS_FALLBACK)


MONTHS = load_months()
MONTHS_PATTERN = "|".join(
    re.escape(m) for m in sorted(MONTHS, key=len, reverse=True)
)
