"""One poll of the mailbox: find new messages, forward them, remember them."""
import logging
import re
import smtplib
import time
from dataclasses import dataclass
from pathlib import Path

from .mailer import Mailer, build_failure_notice, build_message
from .partage import LoginError, MessageGone, MessageTooLarge, PartageClient, Summary
from .rawmail import parse
from .store import FAILED, FORWARDED, SEEDED, Store

log = logging.getLogger(__name__)

# On the very first run, unread mail younger than this is forwarded; anything
# older (or already read) is taken as handled, so a fresh install does not
# flood the destination with a backlog.
BACKLOG_SECONDS = 7 * 24 * 3600
# The REST search ignores 'limit' and returns the whole folder (megabytes for
# a few thousand mails), so the query is narrowed to recent days instead,
# widened as needed to cover however long the forwarder was down.
MIN_WINDOW_DAYS = 7
MAX_WINDOW_DAYS = 60
# The message being forwarded, kept in the database until it is done. Still
# set at the next start means the process died on it (killed for lack of
# memory, most likely), which then counts as a failed attempt: otherwise a
# message that kills the forwarder would block everything behind it forever.
IN_PROGRESS = 'in_progress'


class Transient(Exception):
    """A failure of the connection rather than of one message: stop the batch
    and retry next cycle."""


@dataclass
class CycleResult:
    forwarded: int = 0
    failed: int = 0


def key(summary: Summary) -> str:
    return f'msg:{summary.id}'


def _blames_setup(exc: Exception) -> bool:
    """Errors about the account or configuration, not about this message:
    every message would hit them, so none may be counted against one."""
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return True  # the recipient is FORWARD_TO, the same for every message
    if isinstance(exc, (smtplib.SMTPDataError, smtplib.SMTPSenderRefused)):
        # Gmail's daily sending limit is a 550 5.4.5, a 5xx about the account.
        text = exc.smtp_error
        text = (text.decode(errors='replace') if isinstance(text, bytes) else str(text)).lower()
        return '5.4.5' in text or 'limit exceeded' in text or 'quota' in text
    return False


def _is_transient(exc: Exception) -> bool:
    # Gmail answers a rejected message with a 5xx and a rate limit or hiccup
    # with a 4xx. Only the former is a property of the message itself.
    if isinstance(exc, (smtplib.SMTPDataError, smtplib.SMTPSenderRefused)):
        return exc.smtp_code < 500
    # Network trouble, SMTP login failures, HTTP 5xx from Partage... all of
    # these are OSError subclasses (requests and smtplib errors included).
    return isinstance(exc, OSError)


class Forwarder:
    def __init__(self, cfg, client: PartageClient, store: Store, dry_run_dir: str | None = None):
        self.cfg = cfg
        self.client = client
        self.store = store
        self.dry_run_dir = Path(dry_run_dir) if dry_run_dir else None
        self._dry_known = set()
        self._seeded = False

    def _known(self) -> set:
        return self.store.known_ids() | self._dry_known

    def _mark(self, summary: Summary, status: str, subject: str = '', sender: str = ''):
        if self.dry_run_dir:
            self._dry_known.add(key(summary))
        else:
            self.store.mark(key(summary), status, subject or summary.subject, sender or summary.sender)

    def _seed(self, summaries: list):
        """First run: decide what counts as already handled.

        Messages the previous (browser-based) version forwarded are recorded
        under their conversation id, '-<message id>' for single-message
        conversations, so those are recognised as well.
        """
        known = self._known()
        now = time.time()
        to_forward = 0
        for s in summaries:
            legacy = s.conversation_id in known or f'-{s.id}' in known
            fresh = s.unread and now - s.received < BACKLOG_SECONDS
            if legacy or not fresh:
                self._mark(s, SEEDED)
            else:
                to_forward += 1
        if not self.dry_run_dir:
            self.store.set_meta('seeded_at', now)
        log.info('First run: %d message(s) already in the mailbox were marked as seen; '
                 '%d recent unread one(s) will be forwarded',
                 len(summaries) - to_forward, to_forward)

    def _query(self) -> str:
        last = float(self.store.get_meta('last_success', 0)) or time.time()
        days = int((time.time() - last) // 86400) + MIN_WINDOW_DAYS
        return f'({self.cfg.query}) after:-{min(days, MAX_WINDOW_DAYS)}day'

    def run_cycle(self) -> CycleResult:
        summaries = self.client.search(self._query())
        if not self._seeded and self.store.get_meta('seeded_at') is None:
            self._seed(summaries)
        self._seeded = True

        if not self.dry_run_dir:
            interrupted = self.store.get_meta(IN_PROGRESS)
            if interrupted:
                log.warning('The forwarder stopped while forwarding %s; counting it as a failed attempt',
                            interrupted)
                self.store.record_failure(
                    interrupted, 'the forwarder stopped while forwarding it (out of memory?)')
                self.store.set_meta(IN_PROGRESS, '')

        known = self._known()
        pending = [s for s in summaries if key(s) not in known]
        result = CycleResult()
        if not pending:
            return result

        with Mailer(self.cfg) as mailer:
            if not self.dry_run_dir:
                # Connect up front: a wrong app password or an unreachable
                # Gmail is nobody's fault but the setup's, and must not be
                # counted against (and eventually drop) the first message.
                try:
                    mailer.connect()
                except Exception as exc:
                    raise Transient(f'Cannot connect to Gmail: {type(exc).__name__}: {exc}') from exc
            for summary in pending:
                if not self.dry_run_dir:
                    attempts, error = self.store.failure(key(summary))
                    if attempts >= self.cfg.max_attempts:
                        # Only reached by attempts that ended in a crash.
                        log.error('Giving up on message %s ("%s" from %s) after %d attempts: %s',
                                  summary.id, summary.subject, summary.sender, attempts, error)
                        result.failed += 1
                        self._give_up(summary, error, mailer)
                        continue
                try:
                    self._forward_one(summary, mailer)
                    result.forwarded += 1
                except MessageTooLarge as exc:
                    result.failed += 1
                    log.warning('Not forwarding %s: %s', summary.id, exc)
                    if not self.dry_run_dir:
                        self._give_up(summary, str(exc), mailer,
                                      why='is too large to forward, so it was skipped')
                except LoginError:
                    # The session, not the message: a rejected password must
                    # reach the main loop's long pause rather than be tried
                    # again for every message still pending.
                    raise
                except MessageGone as exc:
                    # Normally deleted between listing and download, so it is
                    # not listed again. Counted all the same, so one that stays
                    # listed but cannot be fetched ends with a notice instead
                    # of being retried forever.
                    log.info('Message %s disappeared before it could be fetched', summary.id)
                    result.failed += 1
                    self._record_failure(summary, exc, mailer)
                except Exception as exc:
                    if _blames_setup(exc):
                        raise Transient(f'{type(exc).__name__}: {exc}') from exc
                    # Counted even when it looks like a network blip, so one
                    # message that reliably breaks the connection cannot
                    # hold up everything behind it forever.
                    result.failed += 1
                    self._record_failure(summary, exc, mailer)
                    if _is_transient(exc):
                        raise Transient(f'{type(exc).__name__}: {exc}') from exc
        return result

    def _forward_one(self, summary: Summary, mailer: Mailer):
        if self.dry_run_dir:
            return self._forward(summary, mailer)
        self.store.set_meta(IN_PROGRESS, key(summary))
        try:
            self._forward(summary, mailer)
        except Exception:
            self.store.set_meta(IN_PROGRESS, '')  # counted by the caller
            raise
        self.store.set_meta(IN_PROGRESS, '')

    def _forward(self, summary: Summary, mailer: Mailer):
        mail = parse(self.client.fetch_raw(summary.id), key(summary))
        msg = build_message(mail, self.cfg)
        if self.dry_run_dir:
            self.dry_run_dir.mkdir(parents=True, exist_ok=True)
            # The id comes from the server; keep it from naming another path.
            path = self.dry_run_dir / (re.sub(r'[^\w.-]', '_', summary.id) + '.eml')
            path.write_bytes(bytes(msg))
            log.info('[dry run] Would forward "%s" from %s -> %s', mail.subject, mail.sender, path)
        else:
            mailer.send(msg)
            log.info('Forwarded "%s" from %s', mail.subject, mail.sender)
        self._mark(summary, FORWARDED, mail.subject, mail.sender)

    def _record_failure(self, summary: Summary, exc: Exception, mailer: Mailer):
        label = f'message {summary.id} ("{summary.subject}" from {summary.sender})'
        if self.dry_run_dir:
            log.error('Could not forward %s', label, exc_info=exc)
            return
        error = f'{type(exc).__name__}: {exc}'
        attempts = self.store.record_failure(key(summary), error)
        if attempts >= self.cfg.max_attempts:
            log.error('Giving up on %s after %d attempts', label, attempts, exc_info=exc)
            self._give_up(summary, error, mailer)
        else:
            log.warning('Could not forward %s (attempt %d/%d, will retry)',
                        label, attempts, self.cfg.max_attempts, exc_info=exc)

    def _give_up(self, summary: Summary, error: str, mailer: Mailer, why: str = ''):
        self.store.mark(key(summary), FAILED, summary.subject, summary.sender)
        # Rather than lose the mail silently, at least say it exists.
        try:
            mailer.send(build_failure_notice(summary, error, self.cfg, why))
        except Exception:
            log.warning('Could not send the failure notice either', exc_info=True)
