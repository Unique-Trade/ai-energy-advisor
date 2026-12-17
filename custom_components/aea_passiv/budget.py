"""Persistent-data friendly call and USD budget accounting for AEA."""
from __future__ import annotations

from datetime import datetime, timedelta
import uuid

from .advisor import MAX_OUTPUT_TOKENS, maximum_call_reserve, usage_cost


class BudgetError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class UsageLedger:
    """Small serializable ledger. Reasoning tokens are already part of output_tokens."""

    def __init__(self, state: dict | None = None):
        state = state if isinstance(state, dict) else {}
        self.spent = {str(k): float(v) for k, v in state.get("spent_by_month", {}).items()
                      if isinstance(k, str) and isinstance(v, (int, float)) and v >= 0}
        self.reservations = {str(k): dict(v) for k, v in state.get("reservations", {}).items()
                             if isinstance(v, dict)}
        self.usage = [dict(x) for x in state.get("usage", []) if isinstance(x, dict)][-200:]
        calls = [str(x) for x in state.get("calls", []) if isinstance(x, str)]
        self.test_calls = [str(x) for x in state.get("test_calls", [])
                           if isinstance(x, str)]
        # Older ledgers stored comparison and ordinary calls in the same list.
        # Move timestamps that closely match completed test usage or pending
        # test reservations so a one-off comparison cannot exhaust the daily
        # ordinary-analysis limit after upgrade.
        legacy_test_times = [row.get("at") for row in self.usage
                             if row.get("test") and isinstance(row.get("at"), str)]
        legacy_test_times.extend(row.get("at") for row in self.reservations.values()
                                 if row.get("test") and isinstance(row.get("at"), str))
        legacy_test_times = [self._parse(value) for value in legacy_test_times]
        legacy_test_times = [value for value in legacy_test_times if value is not None]
        ordinary_calls = []
        for raw in calls:
            parsed = self._parse(raw)
            match = next((index for index, value in enumerate(legacy_test_times)
                          if parsed is not None and abs((parsed - value).total_seconds()) <= 300), None)
            if match is None:
                ordinary_calls.append(raw)
            else:
                self.test_calls.append(raw)
                legacy_test_times.pop(match)
        self.calls = ordinary_calls[-120:]
        self.test_calls = self.test_calls[-120:]

    @staticmethod
    def month_key(now: datetime) -> str:
        return now.strftime("%Y-%m")

    @staticmethod
    def _parse(raw: str) -> datetime | None:
        try:
            value = datetime.fromisoformat(raw)
            return value if value.tzinfo is not None else None
        except (ValueError, TypeError):
            return None

    def _reserved(self, month: str, *, test: bool) -> float:
        return sum(float(row.get("amount", 0)) for row in self.reservations.values()
                   if row.get("month") == month and (bool(row.get("test")) if test else True))

    def _spent(self, month: str, *, test: bool) -> float:
        if test:
            return sum(float(row.get("cost", 0)) for row in self.usage
                       if row.get("month") == month and row.get("test"))
        return self.spent.get(month, 0.0)

    def reserve(self, model: str, request_bytes: int, now: datetime, monthly_budget: float,
                *, test: bool = False, test_budget: float = 1.0,
                enforce_schedule: bool = True, max_daily: int = 3,
                min_interval_hours: int = 4, attempts: int = 2,
                max_output_tokens: int = MAX_OUTPUT_TOKENS,
                record_analysis: bool = True) -> tuple[str, float]:
        if now.tzinfo is None or now.utcoffset() is None:
            raise BudgetError("clock_invalid")
        month = self.month_key(now)
        cost_cap = test_budget if test else monthly_budget
        if test and cost_cap <= 0:
            raise BudgetError("test_budget_invalid")
        reserve = maximum_call_reserve(model, request_bytes, max_output_tokens=max_output_tokens,
                                       attempts=attempts)
        if test and self._spent(month, test=True) + self._reserved(month, test=True) + reserve > cost_cap + 1e-10:
            raise BudgetError("test_budget_exhausted")
        if self._spent(month, test=False) + self._reserved(month, test=False) + reserve > monthly_budget + 1e-10:
            raise BudgetError("monthly_budget_exhausted")

        cutoff = now - timedelta(days=2)
        recent = [self._parse(item) for item in self.calls]
        recent = [item for item in recent if item is not None and item >= cutoff]
        self.calls = [item.isoformat() for item in recent]
        if enforce_schedule and record_analysis:
            if len([item for item in recent if item.date() == now.date()]) >= max_daily:
                raise BudgetError("daily_call_limit")
            if recent and now - max(recent) < timedelta(hours=min_interval_hours):
                raise BudgetError("minimum_interval")

        reservation_id = uuid.uuid4().hex
        self.reservations[reservation_id] = {
            "amount": reserve, "month": month, "at": now.isoformat(), "test": test,
            "model": model,
        }
        if record_analysis:
            (self.test_calls if test else self.calls).append(now.isoformat())
        return reservation_id, reserve

    def settle(self, reservation_id: str, model: str, usage: dict, now: datetime) -> dict:
        reservation = self.reservations.get(reservation_id)
        if reservation is None:
            raise BudgetError("reservation_missing")
        cost, counts = usage_cost(model, usage)
        month = reservation.get("month")
        if not isinstance(month, str):
            raise BudgetError("reservation_invalid")
        self.reservations.pop(reservation_id, None)
        test = bool(reservation.get("test"))
        self.spent[month] = round(self.spent.get(month, 0.0) + cost, 8)
        record = {**counts, "model": model, "cost": cost, "month": month,
                  "at": now.isoformat(), "test": test}
        self.usage.append(record)
        self.usage = self.usage[-200:]
        # Retain only 13 months of ordinary totals.
        self.spent = dict(sorted(self.spent.items())[-13:])
        return record

    def fail(self, reservation_id: str, *, uncertain: bool) -> None:
        if not uncertain:
            self.reservations.pop(reservation_id, None)
        else:
            row = self.reservations.get(reservation_id)
            if row is not None:
                row["uncertain"] = True

    def snapshot(self, now: datetime, monthly_budget: float, *, test: bool = False,
                 test_budget: float = 1.0) -> dict:
        month = self.month_key(now)
        cap = test_budget if test else monthly_budget
        spent = self._spent(month, test=test)
        reserved = self._reserved(month, test=test)
        month_prefix = month + "-"
        call_times = self.test_calls if test else self.calls
        today = [self._parse(item) for item in call_times]
        today = [item for item in today if item is not None and item.strftime("%Y-%m-%d") == now.strftime("%Y-%m-%d")]
        return {"month": month, "spent_usd": round(spent, 6),
                "reserved_usd": round(reserved, 6),
                "remaining_usd": round(max(0.0, cap - spent - reserved), 6),
                "budget_usd": cap, "calls_today": len(today),
                "last_analysis_at": max(today).isoformat() if today else None,
                "reasoning_tokens_month": sum(
                    int(item.get("reasoning_tokens", 0)) for item in self.usage
                    if item.get("month") == month and (test is False or bool(item.get("test")))),
                "uncertain_reservations": sum(bool(item.get("uncertain")) for item in self.reservations.values()
                                               if item.get("month") == month and bool(item.get("test")) == test)}

    def as_dict(self) -> dict:
        return {"spent_by_month": self.spent, "reservations": self.reservations,
                "calls": self.calls[-120:], "test_calls": self.test_calls[-120:],
                "usage": self.usage[-200:]}
