"""The `rocm_evaluate` command: one ROCm evaluation, committed atomically."""

from __future__ import annotations

from typing import Protocol

from alerting.commands import ScheduledCommand
from alerting.ports import Clock, DeliveryMode
from alerting.rocm import render
from alerting.rocm.config import Config
from alerting.rocm.engine import (
    RuleSet,
    budget_from_state,
    plan_followups,
    plan_reads,
    step,
)
from alerting.rocm.model import Budget, FollowupPlan, Observations, ReadPlan
from alerting.rocm.store import RocmStore
from alerting.runtime import HandlerCompletion


class Sources(Protocol):
    def gather(self, plan: ReadPlan, *, budget: Budget) -> Observations: ...

    def follow_up(self, plan: FollowupPlan, obs: Observations) -> Observations: ...


class RocmEvaluationHandler:
    """Load, read, evaluate, render, and commit in one transaction.

    A record is live only when the path's mode is live and a ROCm channel
    is given (the worker always gives one: #rocm-ci-alerts unless overridden);
    otherwise every intent is shadow and nothing can post.
    """

    def __init__(
        self,
        *,
        store: RocmStore,
        sources: Sources,
        rules: RuleSet,
        clock: Clock,
        cfg: Config,
        channel: str | None,
        owner: str | None,
        mode: DeliveryMode,
        group: str | None = None,
    ) -> None:
        self._store = store
        self._sources = sources
        self._rules = rules
        self._clock = clock
        self._cfg = cfg
        self._channel = channel or None
        self._owner = owner or None
        self._group = group or None
        self._mode = (
            DeliveryMode.LIVE
            if mode is DeliveryMode.LIVE and self._channel
            else DeliveryMode.SHADOW
        )

    def __call__(self, command: ScheduledCommand) -> HandlerCompletion:
        now = self._clock.now()
        state = self._store.load(now=now, cfg=self._cfg)
        obs = self._sources.gather(
            plan_reads(state, now, self._cfg), budget=budget_from_state(state.state)
        )
        hints = self._rules.hints(state, obs, self._cfg)
        obs = self._sources.follow_up(plan_followups(state, obs, self._cfg, hints), obs)
        result = step(
            state, obs, self._cfg, self._rules, live=self._mode is DeliveryMode.LIVE
        )
        self._store.commit(
            command=command,
            delta=result.delta,
            intents=render.intents(
                result.actions,
                channel=self._channel,
                mode=self._mode,
                owner=self._owner,
                group=self._group,
            ),
            expected_version=state.state.version,
            now=now,
        )
        return HandlerCompletion.TRANSACTIONAL
