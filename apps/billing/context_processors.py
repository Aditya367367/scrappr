def quota(request):
    """Expose the current user's quota to every template (usage meter, banners)."""
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return {}
    from .quota import get_quota

    return {"quota": get_quota(user)}
