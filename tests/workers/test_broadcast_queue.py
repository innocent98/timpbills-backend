"""Broadcasts have their own queue, and something actually consumes it."""

from pathlib import Path

import pytest
import yaml

from app.workers.celery_app import celery_app

TASK = "app.workers.tasks.broadcast_tasks.run_broadcasts"
ROOT = Path(__file__).resolve().parents[2]


def test_broadcast_task_is_routed_to_its_own_queue():
    route = celery_app.amqp.router.route({}, TASK)
    assert route["queue"].name == "broadcasts"
    other = celery_app.amqp.router.route({}, "app.workers.tasks.notification_tasks.dispatch")
    assert other["queue"].name == "celery"


def test_beat_ticks_the_broadcast_run():
    entry = celery_app.conf.beat_schedule["run-broadcasts-every-min"]
    assert entry["task"] == TASK and entry["options"] == {"expires": 55}


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_compose_runs_a_consumer_for_the_broadcast_queue(name):
    services = yaml.safe_load((ROOT / name).read_text())["services"]
    command = services["broadcast-worker"]["command"]
    words = command.split() if isinstance(command, str) else command
    assert words[words.index("-Q") + 1] == "broadcasts"
    default = services["worker"]["command"]
    assert "-Q" not in (default.split() if isinstance(default, str) else default)
