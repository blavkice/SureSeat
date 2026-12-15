"""IMAP harvesting of Affluences confirmation emails.

:class:`EmailClient` owns an optional persistent IMAP connection (useful when
polling the inbox in a loop) and knows how to:

* watch the inbox for confirmation emails that arrive after a given moment;
* search recent confirmation emails and extract their date, times and link;
* delete Affluences emails to keep the inbox clean.
"""

import email
import html
import imaplib
import re
import time
from dataclasses import dataclass
from datetime import date as date_cls, datetime, timedelta

from .. import config
from ..i18n import MONTHS, MONTHS_PATTERN

_LINK_RE = re.compile(
    r"(https://affluences\.com.*?/reservation/confirm\?reservationToken=[a-zA-Z0-9-]+)"
)
# "19 dicembre 2026", "19. Dezember 2026", "19 de diciembre de 2026"
_DAY_FIRST_RE = re.compile(
    rf"\b(?P<day>\d{{1,2}})(?:\.|er|º|°)?\s+(?:de\s+)?(?P<month>{MONTHS_PATTERN})"
    rf"\s+(?:de\s+)?(?P<year>\d{{4}})\b", re.IGNORECASE
)
# "December 19, 2026"
_MONTH_FIRST_RE = re.compile(
    rf"\b(?P<month>{MONTHS_PATTERN})\s+(?P<day>\d{{1,2}}),?\s+(?P<year>\d{{4}})\b",
    re.IGNORECASE
)
# "09:00 alle 13:00", "9h00 - 13h00", "2:00 PM to 6:00 PM"
_TIME = r"\b(\d{1,2})[:h.](\d{2})\b(?:\s*([ap])\.?m\b\.?)?"
_SLOT_RE = re.compile(_TIME + r"[^\d]{1,15}?" + _TIME, re.IGNORECASE)
# The slot directly follows the date; times further on are something else.
_SLOT_DISTANCE = 60

_HIDDEN_RE = re.compile(r"<(style|script)\b.*?</\1>|<!--.*?-->", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_UID_RE = re.compile(rb"\bUID (\d+)")
_FROM_AFFLUENCES = '(OR FROM "no-reply@affluences.com" FROM "Affluences")'


class MailError(Exception):
    """The mailbox could not be read."""


@dataclass
class Reservation:
    """A confirmation email's parsed date, times and confirmation link.

    ``start`` and ``end`` are empty when the email's times were not readable.
    """
    date: date_cls
    link: str
    start: str = ""
    end: str = ""


def _decode(part):
    payload = part.get_payload(decode=True) or b""
    try:
        return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    except LookupError:  # unknown charset name
        return payload.decode("utf-8", errors="replace")


def _parse_body(msg):
    """Extract the (preferably HTML) text body from an email message."""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                body = _decode(part)
                if body:
                    return body
        return ""
    return _decode(msg)


def _to_24h(hour, minute, meridiem):
    hour = int(hour)
    if meridiem:
        hour = hour % 12 + (12 if meridiem.lower() == "p" else 0)
    return f"{hour:02d}:{minute}"


def _extract_reservation(body):
    """Return a :class:`Reservation` from an email body, or ``None``."""
    m_link = _LINK_RE.search(body)
    text = html.unescape(_TAG_RE.sub(" ", _HIDDEN_RE.sub(" ", body)))
    text = " ".join(text.split())
    m_date = _DAY_FIRST_RE.search(text) or _MONTH_FIRST_RE.search(text)
    if not (m_date and m_link):
        return None
    try:
        when = date_cls(int(m_date["year"]), MONTHS.get(m_date["month"].lower(), 0),
                        int(m_date["day"]))
    except ValueError:
        return None

    start = end = ""
    m_slot = _SLOT_RE.search(text[m_date.end():m_date.end() + _SLOT_DISTANCE])
    if m_slot:
        start, end = _to_24h(*m_slot.groups()[:3]), _to_24h(*m_slot.groups()[3:])
    return Reservation(date=when, link=m_link.group(1), start=start, end=end)


class EmailClient:
    """Gmail IMAP client scoped to a single account."""

    def __init__(self, user, app_password, server=None):
        self.user = user
        self.app_password = app_password
        self.server = server or config.IMAP_SERVER
        self._persistent = None
        self._next_uid = None

    # -- connection management ---------------------------------------------

    def _connect(self):
        mail = imaplib.IMAP4_SSL(self.server, timeout=config.IMAP_TIMEOUT)
        mail.login(self.user, self.app_password)
        return mail

    def _with_mail(self, action):
        """Run ``action(mail)`` on the persistent connection.

        A connection that went stale is reopened once. Raises
        :class:`MailError` if the mailbox still cannot be used.
        """
        reused = self._persistent is not None
        try:
            if not reused:
                self._persistent = self._connect()
            return action(self._persistent)
        except (imaplib.IMAP4.error, OSError) as exc:
            self._drop()
            if reused:
                return self._with_mail(action)
            detail = exc.args[0] if exc.args else exc
            if isinstance(detail, bytes):
                detail = detail.decode(errors="replace")
            raise MailError(str(detail)) from exc

    def _drop(self):
        """Forget a broken connection without waiting for the server."""
        if self._persistent is not None:
            try:
                self._persistent.shutdown()
            except Exception:
                pass
            self._persistent = None

    def close(self):
        """Close the persistent connection if one is open."""
        if self._persistent is not None:
            try:
                self._persistent.logout()
            except Exception:
                pass
            self._persistent = None

    # -- queries -----------------------------------------------------------

    def start_watching(self):
        """Log in and make :meth:`poll` ignore everything already received."""
        def action(mail):
            _, data = mail.status("INBOX", "(UIDNEXT)")
            match = re.search(rb"UIDNEXT (\d+)", data[0] or b"")
            if not match:
                raise imaplib.IMAP4.error("Inbox status unavailable")
            return int(match.group(1))
        self._next_uid = self._with_mail(action)

    def poll(self):
        """Return the confirmations received since the last call, newest first."""
        def action(mail):
            # Selecting again is what makes the server show new messages.
            self._select(mail)
            # "n:*" always includes the last message, even when it is older.
            uids = [u for u in self._search(mail, f"UID {self._next_uid}:*")
                    if u >= self._next_uid]
            return uids, self._fetch(mail, uids)
        uids, messages = self._with_mail(action)
        if uids:
            self._next_uid = max(uids) + 1
        return [r for _, r in messages]

    def find_confirmations(self, hours):
        """Return the confirmations received in the last ``hours`` hours."""
        oldest = time.time() - hours * 3600
        # SINCE only knows whole days, in the server's time zone.
        since = imaplib.Time2Internaldate(oldest - 86400)[1:12].strip()

        def action(mail):
            self._select(mail)
            return self._fetch(mail, self._search(mail, f"SINCE {since}"))
        return [r for received, r in self._with_mail(action) if received >= oldest]

    @staticmethod
    def _select(mail):
        status, data = mail.select("INBOX", readonly=True)
        if status != "OK":
            raise imaplib.IMAP4.error(data[0])

    @staticmethod
    def _search(mail, criteria):
        _, data = mail.uid("SEARCH", f"{criteria} {_FROM_AFFLUENCES}")
        return [int(u) for u in (data[0] or b"").split()]

    @staticmethod
    def _fetch(mail, uids):
        """Fetch ``uids`` in one request as ``(received, Reservation)``, newest first."""
        if not uids:
            return []
        # BODY.PEEK[] leaves the messages unread.
        _, data = mail.uid("FETCH", ",".join(map(str, uids)),
                           "(UID INTERNALDATE BODY.PEEK[])")
        found = []
        for i, item in enumerate(data):
            if not isinstance(item, tuple):
                continue
            # Attributes may come before or after the body.
            after = data[i + 1] if i + 1 < len(data) else b""
            meta = item[0] + (after if isinstance(after, bytes) else b"")
            uid, received = _UID_RE.search(meta), imaplib.Internaldate2tuple(meta)
            reservation = _extract_reservation(
                _parse_body(email.message_from_bytes(item[1])))
            if reservation:
                found.append((int(uid.group(1)) if uid else 0,
                              time.mktime(received) if received else time.time(),
                              reservation))
        found.sort(key=lambda entry: entry[0], reverse=True)
        return [(received, reservation) for _, received, reservation in found]

    def delete_affluences_emails(self, days=7):
        """Delete Affluences emails from the last ``days`` days.

        Returns ``(found_count, deleted_count, error)``.
        """
        found = deleted = 0
        try:
            mail = self._connect()
            mail.select("inbox")
            since = (datetime.now() - timedelta(days=days)).strftime("%d-%b-%Y")

            queries = [
                f'(SINCE {since} FROM "no-reply@affluences.com")',
                f'(SINCE {since} FROM "Affluences")',
            ]
            ids = set()
            for query in queries:
                try:
                    _, messages = mail.search(None, query)
                    if messages[0]:
                        ids.update(messages[0].split())
                except Exception:
                    continue

            found = len(ids)
            for email_id in ids:
                try:
                    mail.store(email_id, "+FLAGS", "\\Deleted")
                    deleted += 1
                except Exception:
                    continue

            mail.expunge()
            mail.logout()
            return found, deleted, None
        except Exception as exc:
            return found, deleted, str(exc)
