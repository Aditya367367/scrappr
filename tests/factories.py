from datetime import timedelta

import factory
from django.utils import timezone

from apps.accounts.models import User
from apps.billing.models import Plan, Subscription
from apps.scraping.models import ScrapeJob


class UserFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = User
        skip_postgeneration_save = True

    email = factory.Sequence(lambda n: f"user{n}@example.com")
    is_email_verified = True
    accepted_aup_at = factory.LazyFunction(timezone.now)
    country = "US"
    password = factory.PostGenerationMethodCall("set_password", "Str0ng-Password!")

    @factory.post_generation
    def save_after(obj, create, extracted, **kwargs):  # noqa: N805
        if create:
            obj.save()


class SubscriptionFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Subscription

    user = factory.SubFactory(UserFactory)
    plan = factory.LazyFunction(lambda: Plan.objects.get(slug="pro"))
    provider = Subscription.Provider.STRIPE
    provider_subscription_id = factory.Sequence(lambda n: f"sub_{n}")
    provider_customer_id = factory.Sequence(lambda n: f"cus_{n}")
    status = Subscription.Status.ACTIVE
    current_period_start = factory.LazyFunction(lambda: timezone.now() - timedelta(days=1))
    current_period_end = factory.LazyFunction(lambda: timezone.now() + timedelta(days=29))


class ScrapeJobFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = ScrapeJob

    user = factory.SubFactory(UserFactory)
    platform = "x"
    input_type = "username"
    target = "nasa"
    posts_requested = 5
