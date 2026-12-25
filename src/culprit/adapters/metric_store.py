"""Metric store adapters.

Culprit reads evaluation history from a *metric store*. The reference implementation is a JSON
file written by a nightly job (the shape mirrors what MLflow / W&B / SageMaker Experiments expose:
one record per run with a commit sha and a metrics dict). Swapping in a tracking server means
implementing :class:`MetricStore` — nothing else in the system knows where metrics come from.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Protocol

from culprit.models import MetricRun, RegressionWindow


class MetricStore(Protocol):
    def list_runs(self, branch: str | None = None) -> list[MetricRun]:
        """Return runs ordered oldest -> newest."""
        ...


class JsonMetricStore:
    """Metric history stored as ``{"runs": [...]}`` in a JSON file."""

    def __init__(self, path: Path | str):
        self.path = Path(path)

    def list_runs(self, branch: str | None = None) -> list[MetricRun]:
        if not self.path.exists():
            raise FileNotFoundError(f"metric history not found at {self.path}")
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        raw_runs = payload["runs"] if isinstance(payload, dict) else payload
        runs = [MetricRun.model_validate(r) for r in raw_runs]
        if branch:
            runs = [r for r in runs if r.branch == branch]
        return sorted(runs, key=lambda r: r.timestamp)

    def append(self, run: MetricRun) -> None:
        payload = {"runs": []}
        if self.path.exists():
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        payload.setdefault("runs", []).append(run.model_dump())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def is_worse(before: float, after: float, higher_is_better: bool, threshold: float) -> bool:
    """Did the metric move against the "better" direction by at least ``threshold``, or become NaN/infinite?"""
    if not math.isfinite(after):
        return True
    drop = (before - after) if higher_is_better else (after - before)
    return drop > 0 and drop >= threshold - 1e-9  # 0.83 - 0.80 is slightly less than 0.03 in floating point


def detect_regression(
    runs: list[MetricRun],
    metric: str,
    higher_is_better: bool = True,
    threshold: float = 0.03,
) -> RegressionWindow | None:
    """Find the most recent good->bad transition in a run history.

    Walks the successful runs oldest to newest and flags the latest step where the metric moved
    against the "better" direction by at least ``threshold`` or became NaN/infinite. Only runs of the
    same config are compared, and a step from whose starting value the newest run is less than
    ``threshold`` away has recovered and is not reported. Returns ``None`` if no regression.
    """

    ok = [r for r in runs if r.status == "success" and metric in r.metrics]
    newest = {r.config: r.metrics[metric] for r in ok}
    last_value: dict[str, float] = {}
    last_finite: dict[str, MetricRun] = {}
    window: RegressionWindow | None = None
    for cur in ok:
        prev, after = last_finite.get(cur.config), cur.metrics[metric]
        was_finite = math.isfinite(last_value.get(cur.config, math.nan))
        last_value[cur.config] = after
        if math.isfinite(after):
            last_finite[cur.config] = cur
        elif not was_finite:
            continue  # still NaN: the window stays where the metric broke
        if prev is None:
            continue
        before = prev.metrics[metric]
        if all(is_worse(before, v, higher_is_better, threshold) for v in (after, newest[cur.config])):
            window = RegressionWindow(
                metric=metric,
                last_good_run=prev,
                first_bad_run=cur,
                baseline_value=before,
                regressed_value=after,
                delta=round(after - before, 4),
            )
    return window
