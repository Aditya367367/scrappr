import secrets

from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.db import models
from django.utils import timezone


class UserManager(BaseUserManager["User"]):
    use_in_migrations = True

    def _create_user(self, email: str, password: str | None, **extra):
        if not email:
            raise ValueError("Email is required")
        email = self.normalize_email(email).lower()
        user = self.model(email=email, **extra)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_user(self, email: str, password: str | None = None, **extra):
        extra.setdefault("is_staff", False)
        extra.setdefault("is_superuser", False)
        return self._create_user(email, password, **extra)

    def create_superuser(self, email: str, password: str | None = None, **extra):
        extra.setdefault("is_staff", True)
        extra.setdefault("is_superuser", True)
        extra.setdefault("is_email_verified", True)
        return self._create_user(email, password, **extra)


class User(AbstractUser):
    username = None  # type: ignore[assignment]
    email = models.EmailField("email address", unique=True)
    country = models.CharField(max_length=2, blank=True, help_text="ISO 3166-1 alpha-2. IN routes billing to Razorpay.")
    is_email_verified = models.BooleanField(default=False)
    accepted_aup_at = models.DateTimeField(null=True, blank=True)
    # A user only gets the free tier if no other account has already claimed it for the
    # same (normalised) email address. See apps.billing.models.FreeTierClaim.
    free_tier_eligible = models.BooleanField(default=True)
    email_fingerprint = models.CharField(max_length=64, blank=True, db_index=True, editable=False)
    # Billing details (optional, used on GST invoices)
    billing_name = models.CharField(max_length=200, blank=True)
    billing_address = models.TextField(blank=True)
    gstin = models.CharField("GSTIN", max_length=15, blank=True)
    webhook_secret = models.CharField(max_length=64, blank=True)

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS: list[str] = []  # type: ignore[misc]

    objects = UserManager()  # type: ignore[misc,assignment]

    class Meta:
        ordering = ["-date_joined"]

    def __str__(self) -> str:
        return self.email

    def save(self, *args, **kwargs):
        from .emails import email_fingerprint

        self.email = (self.email or "").lower()
        self.email_fingerprint = email_fingerprint(self.email) if self.email else ""
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and "email" in update_fields:
            kwargs["update_fields"] = set(update_fields) | {"email_fingerprint"}
        super().save(*args, **kwargs)

    @property
    def is_indian(self) -> bool:
        return self.country.upper() == "IN"

    @property
    def has_accepted_aup(self) -> bool:
        return self.accepted_aup_at is not None

    def accept_aup(self) -> None:
        self.accepted_aup_at = timezone.now()
        self.save(update_fields=["accepted_aup_at"])

    def get_webhook_secret(self) -> str:
        if not self.webhook_secret:
            # Compare-and-set so a stale instance can never overwrite an existing secret.
            User.objects.filter(pk=self.pk, webhook_secret="").update(webhook_secret=secrets.token_hex(32))
            self.webhook_secret = User.objects.values_list("webhook_secret", flat=True).get(pk=self.pk)
        return self.webhook_secret


class AuditLog(models.Model):
    class Action(models.TextChoices):
        JOB_CREATED = "job_created", "Job created"
        JOB_DELETED = "job_deleted", "Job deleted"
        EXPORT = "export", "Export"
        API_KEY_CREATED = "api_key_created", "API key created"
        API_KEY_REVOKED = "api_key_revoked", "API key revoked"
        ACCOUNT_DELETED = "account_deleted", "Account deleted"
        SUBSCRIPTION_CHANGED = "subscription_changed", "Subscription changed"
        SCHEDULE_CHANGED = "schedule_changed", "Schedule changed"

    user = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="audit_logs"
    )
    action = models.CharField(max_length=40, choices=Action.choices, db_index=True)
    target = models.CharField(max_length=255, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.action} {self.target}"
