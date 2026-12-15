"""HTTP client for the Affluences reservation API."""

import random
import re
import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import MaxRetryError
from urllib3.util.retry import Retry

from .. import config

_TOKEN_RE = re.compile(r"reservationToken=([a-zA-Z0-9-]+)")


def build_session():
    """Create a connection-pooled :class:`requests.Session`.

    The adapter only retries failed connections: urllib3 never replays a POST
    that may have reached the server, so busy replies are retried by the client.
    """
    session = requests.Session()
    retry = Retry(total=2, backoff_factor=0.3)
    adapter = HTTPAdapter(pool_connections=10, pool_maxsize=10, max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def random_headers():
    """Headers mimicking a browser request to the Affluences frontend."""
    return {
        "User-Agent": random.choice(config.USER_AGENTS),
        "Content-Type": "application/json",
        "Origin": "https://affluences.com",
        "Referer": "https://affluences.com/",
        "Accept-Language": "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7",
    }


def _never_sent(exc):
    """Whether a request failed before reaching the server."""
    return bool(exc.args) and isinstance(exc.args[0], MaxRetryError)


class BookingClient:
    """Books and confirms reservations over a shared HTTP session."""

    def __init__(self, session=None):
        self.session = session or build_session()

    def book_slot(self, user_email, date, start_time, end_time, resource_id):
        """Submit a single reservation.

        Returns ``(ok, message)``. ``ok`` is ``None`` when the outcome is
        unknown: the booking may exist, so its email is still worth waiting for.
        """
        url = config.AFFLUENCES_RESERVE_URL.format(resource_id=resource_id)
        payload = {
            "email": user_email,
            "date": date.strftime("%Y-%m-%d"),
            "start_time": start_time,
            "end_time": end_time,
            "person_count": 1,
            "note": "Reservation",
        }
        for attempt in range(3):
            if attempt:
                time.sleep(0.3 * attempt)
            try:
                res = self.session.post(url, headers=random_headers(),
                                        json=payload, timeout=10)
            except requests.RequestException as exc:
                if _never_sent(exc):
                    return False, "Connection Error"
                return None, "No reply"
            if res.status_code not in (429, 503):
                break

        if res.status_code in (200, 201):
            return True, "Sent"
        if res.status_code in (429, 503):
            return False, "Server Busy"
        if res.status_code >= 500:
            return None, "Server Error"
        if res.status_code == 400 and "quota" in res.text.lower():
            return False, "Quota Limit"
        return False, "Not Reserved"

    def confirm(self, link, deadline=None, max_retries=2):
        """Confirm the reservation behind an emailed confirmation ``link``.

        Sends the same POST as the Affluences confirmation page.
        No retry starts after ``deadline`` (a ``time.time()`` value). Returns
        ``(ok, error)``, with ``ok`` ``None`` when trying again could still work.
        """
        match = _TOKEN_RE.search(link)
        if not match:
            return False, "No reservation token in link"

        url = config.AFFLUENCES_CONFIRM_URL.format(token=match.group(1))
        error = ""
        # Safe to repeat: a second confirm answers "reservation_already_confirmed".
        for attempt in range(max_retries + 1):
            if attempt:
                if deadline is not None and time.time() >= deadline:
                    break
                time.sleep(0.3)
            try:
                res = self.session.post(url, headers=random_headers(),
                                        json={}, timeout=5)
            except requests.RequestException:
                error = "Connection Error"
                continue

            if res.status_code in (200, 201, 204):
                return True, ""
            try:
                error = res.json()["error"]
            except (ValueError, KeyError, TypeError):
                error = f"HTTP {res.status_code}"
            if error == "reservation_already_confirmed":
                return True, ""
            if res.status_code < 500 and res.status_code != 429:
                return False, error
        return None, error
