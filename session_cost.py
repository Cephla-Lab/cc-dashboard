"""Token use and API-price cost of Claude Code sessions, read from their transcripts.

Each assistant entry in a transcript carries the API's `usage` for its request. One request is often
written as several entries (thinking, text, tool call) that share `message.id`, so it is counted once,
from its fullest copy. A session's subagents write to `<session id>/subagents/*.jsonl` beside it.

Rates are USD per million tokens, fitted exactly (zero error) to the `cost-state` records Claude Code
writes into transcripts when a process ends. Totals come out about 6% under Claude Code's own figure:
background requests (the auto-mode checker, recaps, compaction) are not written to transcripts.
Subscription accounts are not billed per token; this measures use, not a bill.
"""
import calendar
import glob
import json
import os
import threading
import time

RATES = {  # input, output, cache read, cache write 5 min, cache write 1 h (USD per million tokens)
    "claude-fable-5-2": (8.0, 40.0, 0.2, 10.0, 16.0),
    "claude-fable-5-1": (10.0, 50.0, 0.25, 12.5, 20.0),
    "claude-opus-5-6": (4.0, 20.0, 0.2, 5.0, 8.0),
    "claude-opus-5-5": (4.0, 20.0, 0.2, 5.0, 8.0),
    "claude-sonnet-5-6": (2.0, 10.0, 0.1, 2.5, 4.0),
    "claude-sonnet-5-5": (2.0, 10.0, 0.1, 2.5, 4.0),
    "claude-haiku-5-5": (0.0896, 0.6308, 0.0367, 0.3064, 0.49),  # least-squares fit, within $0.15 a session
}
WEB_SEARCH_USD = 0.01
WINDOW_SECONDS = 30 * 60


def usage_cost(model, usage):
    """USD for one request's usage; None if the model has no known rate."""
    rate = RATES.get(model)
    if rate is None:
        return None
    split = usage.get("cache_creation") or {}
    write_5m, write_1h = split.get("ephemeral_5m_input_tokens"), split.get("ephemeral_1h_input_tokens")
    if write_5m is None and write_1h is None:  # entries without the split: count as 5 minute writes
        write_5m, write_1h = usage.get("cache_creation_input_tokens", 0), 0
    searches = (usage.get("server_tool_use") or {}).get("web_search_requests") or 0
    return (
        (usage.get("input_tokens") or 0) * rate[0]
        + (usage.get("output_tokens") or 0) * rate[1]
        + (usage.get("cache_read_input_tokens") or 0) * rate[2]
        + (write_5m or 0) * rate[3]
        + (write_1h or 0) * rate[4]
    ) / 1e6 + searches * WEB_SEARCH_USD


def tokens_of(usage):
    """All tokens of a request, cache reads and writes included."""
    return sum(usage.get(k) or 0 for k in
               ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))


def parse_time(stamp):
    """Epoch seconds of a transcript timestamp (UTC, '2026-12-25T07:13:40.324Z'); None if unreadable."""
    try:
        return calendar.timegm(time.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S"))
    except (TypeError, ValueError):
        return None


class FileUsage:
    """The requests in one transcript file, read incrementally: each refresh parses only the bytes added
    since the last one. Kept small: per request only (time, USD or None, tokens, output tokens, model)."""

    def __init__(self, path):
        self.path, self.offset, self.by_id = path, 0, {}

    def refresh(self):
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return
        if size < self.offset:  # the file was rewritten: start over
            self.offset, self.by_id = 0, {}
        if size == self.offset:
            return
        with open(self.path, "rb") as fh:
            fh.seek(self.offset)
            for line in fh:
                if not line.endswith(b"\n"):
                    break  # half-written last line: read it next time
                self.offset += len(line)
                if b'"usage"' in line and b'"assistant"' in line:
                    self._add(line)

    def _add(self, line):
        try:
            entry = json.loads(line)
        except ValueError:
            return
        message = entry.get("message")
        if entry.get("type") != "assistant" or not isinstance(message, dict):
            return
        usage = message.get("usage")
        if not isinstance(usage, dict):
            return
        key = message.get("id") or entry.get("requestId") or entry.get("uuid")
        output = usage.get("output_tokens") or 0
        prior = self.by_id.get(key)
        if prior and prior[3] >= output:
            return  # the same request written again: keep its fullest copy
        model = message.get("model")
        self.by_id[key] = (parse_time(entry.get("timestamp")), usage_cost(model, usage), tokens_of(usage), output, model)


class SessionUsage:
    """A session's main transcript plus its subagents' transcripts."""

    def __init__(self, transcript):
        self.transcript = transcript
        self.files = {}

    def refresh(self):
        folder = self.transcript[: -len(".jsonl")]
        for path in [self.transcript] + glob.glob(os.path.join(glob.escape(folder), "subagents", "*.jsonl")):
            self.files.setdefault(path, FileUsage(path)).refresh()

    def summary(self, now, window_seconds=WINDOW_SECONDS):
        """{usd, tokens, usd_30m, tokens_30m, unknown_models}: all time and the last `window_seconds`."""
        usd = recent = 0.0
        tokens = recent_tokens = 0
        unknown = set()
        for f in self.files.values():
            for when, cost, n, _output, model in f.by_id.values():
                if cost is None:
                    if model and not model.startswith("<"):  # "<synthetic>": no request was made
                        unknown.add(model)
                    cost = 0.0
                usd += cost
                tokens += n
                if when is not None and now - when <= window_seconds:
                    recent += cost
                    recent_tokens += n
        return {"usd": usd, "tokens": tokens, "usd_30m": recent, "tokens_30m": recent_tokens,
                "unknown_models": sorted(unknown)}


class CostTracker:
    """Costs of the sessions being watched, kept up to date by `update()`, or by a background thread
    (`start()`) so the first read of large transcripts never holds up the screen."""

    def __init__(self, interval=10):
        self.interval = interval
        self._paths = {}  # session id -> transcript path; replaced whole by watch()
        self._usage = {}  # transcript path -> SessionUsage
        self._summaries = {}  # session id -> summary
        self._thread = None

    def watch(self, paths):
        """Track exactly these sessions ({session id: transcript path}); others are forgotten."""
        self._paths = dict(paths)

    def get(self, session_id):
        """The session's summary, or None until its transcript has been read once."""
        return self._summaries.get(session_id)

    def update(self, now=None):
        paths = self._paths
        def size(item):
            try:
                return os.path.getsize(item[1])
            except OSError:
                return 0
        for session_id, path in sorted(paths.items(), key=size):  # small ones first: most rows fill fast
            usage = self._usage.setdefault(path, SessionUsage(path))
            usage.refresh()
            self._summaries[session_id] = usage.summary(time.time() if now is None else now)
        for session_id in [s for s in self._summaries if s not in paths]:
            del self._summaries[session_id]
        # What was read is kept even for sessions no longer listed: one that drops out of a listing
        # for a moment then needs no slow re-read of its whole transcript. It is small (see FileUsage).

    def start(self):
        if self._thread:
            return
        def loop():
            while True:
                try:
                    self.update()
                except Exception:  # a bad transcript must not end cost tracking for the rest
                    pass
                time.sleep(self.interval)
        self._thread = threading.Thread(target=loop, name="cost-tracker", daemon=True)
        self._thread.start()
