"""Translate provider counters without confusing context size with billable usage."""

import math

from .context import count

COUNTERS = {
    "input_tokens": ("input_tokens", "inputTokens"),
    "output_tokens": ("output_tokens", "outputTokens"),
    "cached_tokens": (
        "cached_input_tokens",
        "cachedInputTokens",
        "cache_read_input_tokens",
        "cache_read_tokens",
    ),
    "cache_write_tokens": (
        "cache_write_input_tokens",
        "cacheWriteInputTokens",
        "cache_creation_input_tokens",
    ),
    "reasoning_tokens": ("reasoning_output_tokens", "reasoningOutputTokens", "thinking_tokens"),
    "total_tokens": ("total_tokens", "totalTokens"),
}


def counters(values):
    result = {}
    if not isinstance(values, dict):
        return result
    for name, keys in COUNTERS.items():
        for key in keys:
            if (value := count(values.get(key))) is not None:
                result[name] = value
                break
    return result


def add(total, values):
    for key, value in values.items():
        total[key] = total.get(key, 0) + value


class Accounting:
    """One managed turn. Only the aggregate carries a restart baseline."""

    def __init__(self, session, baseline, write):
        self.provider = session["provider"]
        self.model = session.get("model")
        self.resumed = bool(session.get("native_id"))
        self.baseline = baseline
        self.write = write
        self.cumulative = {}
        self.calls = {}
        self.results = {}
        self.seen = set()

    def model_call(self, values, ident=None, *, model=None, parent=None):
        usage = counters(values)
        if not usage or (ident and ident in self.seen):
            return
        if ident:
            self.seen.add(ident)
        add(self.calls, usage)
        data = {"scope": "model", **usage}
        if self.provider == "claude":
            # Streamed assistant messages may only carry initial counters.
            data["partial"] = True
        if model or self.model:
            data["model"] = model or self.model
        if parent:
            data["parent_call_id"] = parent
        self.write("usage", data)

    def claude_result(self, event):
        # A steered turn can have several results. Token counts are per result,
        # but total_cost_usd spans the native conversation, including resumes.
        add(self.results, counters(event.get("usage")))
        if (n := count(event.get("num_turns"))) is not None:
            add(self.results, {"num_turns": n})
        cost = event.get("total_cost_usd")
        if type(cost) in (float, int) and 0 <= cost < 1e15 and math.isfinite(cost):
            self.cumulative["cost_usd"] = cost

    def codex(self, usage):
        if not isinstance(usage, dict):
            return
        total = counters(usage.get("total", usage))
        if total and total == (self.cumulative or self.baseline):
            self.cumulative = total
            return
        if total:
            self.cumulative = total
        self.model_call(usage.get("last"))

    def finish(self):
        if self.provider == "agy":
            # The agy adapter already journals the authoritative turn delta.
            return {}
        usage = dict(self.results)
        if self.provider == "claude" and not usage.keys() & COUNTERS.keys() and self.calls:
            usage.update(self.calls, partial=True)
        for key, value in self.cumulative.items():
            previous = self.baseline.get(key)
            if self.resumed and previous is None:
                # A first adopted turn, missing report or interruption can hide
                # arbitrary earlier usage. Never charge the whole conversation.
                usage["partial"] = True
                if self.provider == "codex" and key in self.calls:
                    usage[key] = self.calls[key]
                continue
            usage[key] = value - previous if previous is not None and value >= previous else value
        if not self.cumulative and self.provider == "codex":
            usage.update(self.calls)
        if not usage:
            return {}
        if "cost_usd" in usage:
            usage["cost_usd"] = round(usage["cost_usd"], 12)
        if self.model:
            usage["model"] = self.model
        if self.cumulative:
            usage["cumulative"] = self.cumulative
        return usage
