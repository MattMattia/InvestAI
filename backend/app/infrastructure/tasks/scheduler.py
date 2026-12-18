"""
Single-replica Taskiq scheduler driven by declarative code labels (L-05, T-1.2.6, D4).

Run with:
``taskiq scheduler app.infrastructure.tasks.scheduler:scheduler app.infrastructure.tasks.market_tasks --skip-first-run``
"""

from __future__ import annotations

from taskiq import TaskiqScheduler
from taskiq.schedule_sources import LabelScheduleSource

from app.infrastructure.tasks.broker import broker

scheduler = TaskiqScheduler(broker=broker, sources=[LabelScheduleSource(broker)])
