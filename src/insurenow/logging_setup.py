"""Keep caller PII out of logs.

livekit-agents 1.8.11 tags PII-bearing log extras with an `lk.pii.` prefix
(tool-call arguments, user transcripts, DTMF input, ...) and its dev console
formatter prints every extra attribute. `install_pii_log_filter()` removes all
`lk.pii.*` attributes at two points:

1. Record creation: `logging.Logger.makeRecord` is wrapped so the extras are
   dropped before the record exists. This covers every logger (children
   included) and every handler, whenever it was added. `setLogRecordFactory`
   cannot do this: `makeRecord` copies `extra` onto the record after the factory
   runs.
2. Handlers: every handler (already present, or added later via
   `Logger.addHandler`, as the livekit CLI does after we start) gets a
   `PiiFilter`. This covers records that skip `makeRecord`, such as records
   pickled in a job process and replayed in the main process.

Only the `lk.pii.` prefix is stripped. That is the framework's own marker, and
non-PII extras (function name, speech ids) stay readable.
"""

from __future__ import annotations

import logging

PII_PREFIX = "lk.pii."

_orig_make_record = logging.Logger.makeRecord
_orig_add_handler = logging.Logger.addHandler
_installed = False


def _strip(record: logging.LogRecord) -> None:
    for key in [k for k in record.__dict__ if isinstance(k, str) and k.startswith(PII_PREFIX)]:
        del record.__dict__[key]


class PiiFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        _strip(record)
        return True


_FILTER = PiiFilter()


def _attach(handler: logging.Handler) -> None:
    if not any(isinstance(f, PiiFilter) for f in handler.filters):
        handler.addFilter(_FILTER)


def _make_record(self, name, level, fn, lno, msg, args, exc_info, func=None, extra=None, sinfo=None):
    if extra:
        extra = {k: v for k, v in extra.items() if not (isinstance(k, str) and k.startswith(PII_PREFIX))}
    return _orig_make_record(self, name, level, fn, lno, msg, args, exc_info, func, extra, sinfo)


def _add_handler(self, hdlr):
    _attach(hdlr)
    return _orig_add_handler(self, hdlr)


def install_pii_log_filter() -> None:
    """Idempotent. Call once at process start, before the livekit CLI configures logging."""
    global _installed
    if not _installed:
        logging.Logger.makeRecord = _make_record
        logging.Logger.addHandler = _add_handler
        _installed = True
    loggers = [logging.getLogger()] + [
        lg for lg in logging.Logger.manager.loggerDict.values() if isinstance(lg, logging.Logger)
    ]
    for lg in loggers:
        for h in lg.handlers:
            _attach(h)


def _uninstall_for_tests() -> None:
    global _installed
    logging.Logger.makeRecord = _orig_make_record
    logging.Logger.addHandler = _orig_add_handler
    _installed = False
