import pytest
from django.core.management import call_command

from apps.scrapers.mock import MockScraperProvider

from .factories import SubscriptionFactory, UserFactory


@pytest.fixture(autouse=True)
def plans(db):
    call_command("seed_plans", verbosity=0)


@pytest.fixture(autouse=True)
def reset_mock_provider():
    MockScraperProvider.available = None
    MockScraperProvider.fail_with = None
    yield
    MockScraperProvider.available = None
    MockScraperProvider.fail_with = None


@pytest.fixture(autouse=True)
def _locmem_cache():
    from django.core.cache import cache

    cache.clear()


@pytest.fixture
def user(db):
    return UserFactory()


@pytest.fixture
def pro_user(db):
    return SubscriptionFactory().user


@pytest.fixture
def run_on_commit(django_capture_on_commit_callbacks):
    """Run transaction.on_commit callbacks (e.g. Celery .delay) inside the test transaction."""

    def _run(fn, *args, **kwargs):
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            result = fn(*args, **kwargs)
        return result, callbacks

    return _run
