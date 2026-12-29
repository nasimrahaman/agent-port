"""Meter reported usage. All checks and writes run on the daemon's event loop."""

from decimal import Decimal

from .common import BUDGET_KEYS, PortError


class BudgetExceeded(PortError):
    """Stop the provider even if the answer has not arrived yet."""


def token_count(provider, usage):
    if "total_tokens" in usage:
        return usage["total_tokens"]
    if "input_tokens" not in usage and "output_tokens" not in usage:
        return None
    total = usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
    # Claude separates cache reads and creations from ordinary input.
    # Codex already includes cache hits in input and reasoning in output.
    if provider == "claude":
        total += usage.get("cached_tokens", 0) + usage.get("cache_write_tokens", 0)
    return total


def limits(row, prefix):
    result = {}
    if (tokens := row.get(prefix + "tokens")) is not None:
        result["tokens"] = tokens
    if (cost := row.get(prefix + "cost_usd")) is not None:
        result["cost_usd"] = Decimal(str(cost))
    return result


def numeric(value):
    return float(value) if isinstance(value, Decimal) else value


class Meter:
    """One turn's limits and all independently capped subtrees that contain it."""

    def __init__(self, store, session, number, stop_tree=None):
        self.store = store
        self.sid = session["id"]
        self.provider = session["provider"]
        self.number = number
        self.turn = limits(session, "max_")
        self.owners = {}
        row = session
        while shared := limits(row, "max_session_"):
            self.owners[row["id"]] = shared
            if not row["parent"]:
                break
            row = store.get(row["parent"])
        self.stop_tree = stop_tree
        self.spent = {}
        self.failure = None

    def balances(self):
        for owner, caps in self.owners.items():
            totals, unknown = self.store.budget_totals(owner)
            for unit, cap in caps.items():
                yield owner, unit, totals[unit], cap, unit in unknown

    def available(self):
        """Check again at dispatch, since a queued prompt reserves no spend."""
        available = self.turn.copy()
        missing = None
        for _, unit, used, cap, unknown in self.balances():
            if used >= cap:
                raise BudgetExceeded(f"budget_exceeded: max_session_{unit} exhausted")
            if unknown:
                missing = unit
            available[unit] = min(available.get(unit, cap), cap - used)
        if missing:
            raise PortError(f"budget_unavailable: missing prior {missing} for shared limit")
        return available

    def summary(self):
        result = {}
        for owner, unit, used, cap, unknown in self.balances():
            if owner == self.sid:
                result[unit] = {
                    "used": numeric(used),
                    "limit": numeric(cap),
                    "remaining": numeric(cap),
                }
            balance = result[unit]
            if used >= cap:
                balance["remaining"] = 0
            elif unknown and balance["remaining"] != 0:
                balance["remaining"] = None
            elif balance["remaining"] is not None:
                balance["remaining"] = min(balance["remaining"], numeric(max(0, cap - used)))
        return result

    def observe(self, usage, *, native=False):
        """Replace an in-flight estimate with the latest reported turn totals."""
        if self.failure:
            raise BudgetExceeded(self.failure)
        if (tokens := token_count(self.provider, usage)) is not None:
            self.spent["tokens"] = tokens
        if "cost_usd" in usage:
            self.spent["cost_usd"] = Decimal(str(usage["cost_usd"]))
        if self.owners:
            self.store.charge(
                self.sid, self.number, self.spent.get("tokens"), self.spent.get("cost_usd")
            )
            for owner, unit, used, cap, _ in self.balances():
                if used > cap:
                    self.failure = f"budget_exceeded: max_session_{unit} ({used} > {cap})"
                    self.stop_tree(owner, self.sid, self.failure)
        for unit, cap in self.turn.items():
            if (used := self.spent.get(unit, 0)) > cap:
                self.failure = self.failure or f"budget_exceeded: max_{unit} ({used} > {cap})"
        if native and not self.failure:
            self.failure = "budget_exceeded: Claude reached the USD limit"
        if self.failure:
            raise BudgetExceeded(self.failure)

    def verify(self, *, native_cost_reported=False):
        required = set(self.turn)
        if self.owners:
            required.update(self.owners[self.sid])
        missing = required - self.spent.keys()
        if native_cost_reported and not self.owners:
            missing.discard("cost_usd")
        if missing:
            raise PortError("budget_unavailable: provider omitted " + ", ".join(sorted(missing)))


def enabled(session):
    return any(key in session for key in BUDGET_KEYS)
