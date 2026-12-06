import os

from celery import Celery
from kombu import Exchange, Queue

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.dev")

app = Celery("rachayitha")
app.config_from_object("django.conf:settings", namespace="CELERY")

default_exchange = Exchange("default", type="direct")
app.conf.task_queues = (
    Queue("default", default_exchange, routing_key="default"),
    Queue("scrape_free", default_exchange, routing_key="scrape_free"),
    Queue("scrape_paid", default_exchange, routing_key="scrape_paid"),
    Queue("scrape_priority", default_exchange, routing_key="scrape_priority"),
)
app.conf.task_default_queue = "default"
app.conf.task_default_exchange = "default"
app.conf.task_default_routing_key = "default"
app.autodiscover_tasks()

try:  # structured logging inside workers
    from django_structlog.celery.steps import DjangoStructLogInitStep

    app.steps["worker"].add(DjangoStructLogInitStep)
except ImportError:  # pragma: no cover
    pass
