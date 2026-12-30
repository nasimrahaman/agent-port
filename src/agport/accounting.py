"""Translate provider counters without confusing context size with billable usage."""

import math

from .budgets import token_count
from .context import count

COUNTERS = {
    "input_tokens": ("input_tokens", "inputTokens"),
    "output_tokens": ("output_tokens", "outputTokens"),
    "cached_tokens": (
        "cached_input_tokens",
        "cachedInputTokens",
        "cache_read_input_tokens",
        "cacheReadInputTokens",
        "cache_read_tokens",
    ),
    "cache_write_tokens": (
        "cache_write_input_tokens",
        "cacheWriteInputTokens",
        "cache_creation_input_tokens",
        "cacheCreationInputTokens",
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

    def __init__(self, session, baseline, write, meter=None):
        self.provider = session["provider"]
        self.model = session.get("model")
        self.resumed = bool(session.get("native_id") or session.get("continue_session"))
        self.baseline = baseline
        self.write = write
        self.cumulative = {}
        self.calls = {}
        self.results = {}
        self.seen = set()
        self.meter = meter
        self.model_totals = {}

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
        if self.meter and self.provider == "claude":
            self.meter.observe(self.finish())
        elif self.meter and self.provider == "agy":
            self.meter.observe(self.calls)

    def claude_result(self, event):
        # A steered turn can have several results. Token counts are per result,
        # but total_cost_usd spans the native conversation, including resumes.
        reported = counters(event.get("usage"))
        if self.meter:
            # A continuation can start after a finalized result within the
            # same AGP turn. Replace only this result's provisional counts.
            if not reported and self.calls:
                reported = self.calls.copy()
                self.results["partial"] = True
            self.calls.clear()
        add(self.results, reported)
        if (n := count(event.get("num_turns"))) is not None:
            add(self.results, {"num_turns": n})
        cost = event.get("total_cost_usd")
        if type(cost) in (float, int) and 0 <= cost < 1e15 and math.isfinite(cost):
            self.cumulative["cost_usd"] = cost
        if self.meter:
            hit = event.get("subtype") == "error_max_budget_usd"
            self.claude_totals(event, hit)
            self.meter.observe(self.finish(), native=hit)

    def claude_totals(self, event, hit):
        # On native budget exhaustion result.usage can omit the last call.
        # modelUsage has final counters across the conversation, including resumes.
        models = event.get("modelUsage")
        if not isinstance(models, dict):
            return
        totals = {}
        for model in models.values():
            add(totals, counters(model))
        if not totals:
            return
        self.model_totals = totals
        if hit:
            baseline = self.baseline.get("model_tokens", {})
            for key, value in totals.items():
                if self.resumed and key not in baseline:
                    continue
                previous = baseline.get(key, 0)
                self.results[key] = value - previous if value >= previous else value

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
        if self.meter:
            self.meter.observe(self.finish())

    def finish(self):
        if self.provider == "agy":
            # The agy adapter already journals the authoritative turn delta.
            if self.meter and self.calls:
                return {**self.calls, "partial": True}
            return {}
        usage = dict(self.results)
        if (
            self.provider == "claude"
            and self.calls
            and (self.meter or not usage.keys() & COUNTERS.keys())
        ):
            add(usage, self.calls)
            usage["partial"] = True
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
        if self.meter and (tokens := token_count(self.provider, usage)) is not None:
            usage["total_tokens"] = tokens
        if "cost_usd" in usage:
            usage["cost_usd"] = round(usage["cost_usd"], 12)
        if self.model:
            usage["model"] = self.model
        if self.cumulative:
            usage["cumulative"] = self.cumulative.copy()
            if self.model_totals:
                usage["cumulative"]["model_tokens"] = self.model_totals
        return usage
