from allauth.account.signals import email_confirmed, user_signed_up
from django.dispatch import receiver


@receiver(email_confirmed)
def mark_email_verified(sender, request, email_address, **kwargs):
    user = email_address.user
    if email_address.primary or user.email.lower() == email_address.email.lower():
        if not user.is_email_verified:
            user.is_email_verified = True
            user.save(update_fields=["is_email_verified"])


@receiver(user_signed_up)
def on_user_signed_up(sender, request, user, sociallogin=None, **kwargs):
    from apps.billing.models import FreeTierClaim

    update_fields = []
    if sociallogin is not None:
        # Google only hands over verified addresses (VERIFIED_EMAIL=True).
        user.is_email_verified = True
        update_fields.append("is_email_verified")
    if not FreeTierClaim.is_available_for(user):
        user.free_tier_eligible = False
        update_fields.append("free_tier_eligible")
    if not user.country and request is not None:
        country = (request.META.get("HTTP_CF_IPCOUNTRY") or "").upper()
        if len(country) == 2 and country != "XX":
            user.country = country
            update_fields.append("country")
    if update_fields:
        user.save(update_fields=update_fields)
