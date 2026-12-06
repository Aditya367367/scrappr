from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import F, Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST
from django_ratelimit.decorators import ratelimit

from apps.accounts.audit import audit
from apps.accounts.models import AuditLog
from apps.billing.quota import QuotaExceeded, effective_plan, get_quota

from .exports import export_posts_response, export_response
from .forms import INPUT_HELP, NewScrapeForm, ScheduledScrapeForm, UnifiedSearchForm, input_type_choices
from .models import Platform, Post, ScheduledScrape, ScrapeJob, SearchBatch
from .services import JobCreationError, JobRequest, create_job, create_unified_search, rerun_job

RESULT_SORTS = {
    "posted": "posted_at",
    "-posted": "-posted_at",
    "likes": "likes_count",
    "-likes": "-likes_count",
    "comments": "comments_count",
    "-comments": "-comments_count",
    "shares": "shares_count",
    "-shares": "-shares_count",
    "views": "views_count",
    "-views": "-views_count",
    "author": "author_handle",
    "-author": "-author_handle",
}
RESULT_COLUMNS = [
    ("author", "Author"),
    ("text", "Post"),
    ("posted", "Posted"),
    ("likes", "Likes"),
    ("comments", "Comments"),
    ("shares", "Shares"),
    ("views", "Views"),
    ("media", "Media"),
]


def is_htmx(request) -> bool:
    return request.headers.get("HX-Request") == "true"


def _upgrade_response(request, message: str):
    """Quota exhausted: HTMX gets the pricing modal, normal requests the pricing page."""
    if is_htmx(request):
        from apps.billing.views import _plans_context

        ctx = {**_plans_context(request), "message": message}
        response = render(request, "billing/partials/upgrade_modal.html", ctx)
        response["HX-Retarget"] = "#modal"
        response["HX-Reswap"] = "innerHTML"
        return response
    messages.warning(request, message)
    return redirect("billing:pricing")


def user_jobs(request):
    return ScrapeJob.objects.filter(user=request.user)


@login_required
def job_list(request):
    jobs = user_jobs(request)
    status = request.GET.get("status")
    if status in ScrapeJob.Status.values:
        jobs = jobs.filter(status=status)
    page = Paginator(jobs, 20).get_page(request.GET.get("page"))
    return render(request, "scraping/job_list.html", {"page": page, "status": status})


@login_required
@ratelimit(key="user", rate="30/h", method="POST", block=True)
def new_scrape(request):
    status = get_quota(request.user)
    if status.exhausted and is_htmx(request):
        return _upgrade_response(request, "You've used all posts in your plan.")

    platform = request.POST.get("platform") or request.GET.get("platform") or "website"
    form = NewScrapeForm(
        request.POST or None, user=request.user, remaining=status.remaining, initial={"platform": platform}
    )
    if request.method == "POST" and form.is_valid():
        if "accept_aup" in form.cleaned_data and form.cleaned_data["accept_aup"]:
            request.user.accept_aup()
        data = form.cleaned_data
        try:
            created = create_job(
                request.user,
                JobRequest(
                    platform=data["platform"],
                    input_type=data["input_type"],
                    target=data["target"],
                    posts_requested=data["posts_requested"],
                    filters=form.filters(),
                ),
            )
        except QuotaExceeded as exc:
            return _upgrade_response(request, exc.message)
        except JobCreationError as exc:
            form.add_error(None, exc.message)
        else:
            if created.capped:
                messages.warning(
                    request,
                    f"You asked for {data['posts_requested']} posts but only {created.job.posts_requested} "
                    "remain in your quota, so the job was capped.",
                )
            else:
                messages.success(request, "Scrape started. Results appear below as they arrive.")
            url = created.job.get_absolute_url()
            if is_htmx(request):
                response = HttpResponse(status=204)
                response["HX-Redirect"] = url
                return response
            return redirect(url)

    context = {
        "form": form,
        "platforms": Platform.choices,
        "platform": form.platform_value,
        "quota": status,
        "input_help": _input_help(form.platform_value),
    }
    return render(request, "scraping/new_scrape.html", context)


def _input_help(platform: str) -> dict:
    return {key[1]: {"placeholder": v[0], "label": v[1]} for key, v in INPUT_HELP.items() if key[0] == platform}


@login_required
def scrape_fields(request):
    """HTMX: swap the input-type selector + target field when the platform tab changes."""
    platform = request.GET.get("platform", "linkedin")
    if platform not in dict(Platform.choices):
        raise Http404
    status = get_quota(request.user)
    form = NewScrapeForm(user=request.user, remaining=status.remaining, initial={"platform": platform})
    return render(
        request,
        "scraping/partials/target_fields.html",
        {
            "form": form,
            "platform": platform,
            "choices": input_type_choices(platform),
            "input_help": _input_help(platform),
        },
    )


@login_required
def job_detail(request, pk: int):
    job = get_object_or_404(user_jobs(request), pk=pk)
    return render(
        request,
        "scraping/job_detail.html",
        {"job": job, "columns": RESULT_COLUMNS, "export_formats": effective_plan(request.user).export_formats},
    )


@login_required
def job_progress(request, pk: int):
    job = get_object_or_404(user_jobs(request), pk=pk)
    response = render(request, "scraping/partials/job_progress.html", {"job": job})
    if not job.is_active:
        # Tells the results table to refresh once more with the final data; polling stops
        # because the returned fragment no longer carries hx-trigger.
        response["HX-Trigger"] = "jobFinished"
    elif job.posts_scraped and str(job.posts_scraped) != request.headers.get("X-Last-Count", ""):
        response["HX-Trigger"] = "refreshResults"
    return response


def _filter_and_sort_posts(request, posts):
    q = (request.GET.get("q") or "").strip()
    if q:
        posts = posts.filter(
            Q(text__icontains=q)
            | Q(author_name__icontains=q)
            | Q(author_handle__icontains=q)
            | Q(hashtags__contains=[q.lstrip("#")])
        )
    sort = request.GET.get("sort", "-posted")
    if sort not in RESULT_SORTS:
        sort = "-posted"
    order = RESULT_SORTS[sort]
    field = order.lstrip("-")
    expr = F(field).desc(nulls_last=True) if order.startswith("-") else F(field).asc(nulls_last=True)
    return posts.order_by(expr, "-id"), q, sort


@login_required
def job_results(request, pk: int):
    job = get_object_or_404(user_jobs(request), pk=pk)
    posts, q, sort = _filter_and_sort_posts(request, job.posts.all())
    page = Paginator(posts, 25).get_page(request.GET.get("page"))
    return render(
        request,
        "scraping/partials/results_table.html",
        {"job": job, "page": page, "q": q, "sort": sort, "columns": RESULT_COLUMNS},
    )


@login_required
@ratelimit(key="user", rate="60/h", block=True)
def job_export(request, pk: int, fmt: str):
    job = get_object_or_404(user_jobs(request), pk=pk)
    allowed = effective_plan(request.user).export_formats
    if fmt not in ("csv", "json", "xlsx"):
        raise Http404
    if fmt not in allowed:
        messages.warning(request, f"{fmt.upper()} export is not included in your plan.")
        return redirect(job)
    audit(request.user, AuditLog.Action.EXPORT, target=f"job:{job.pk}", format=fmt, posts=job.posts_scraped)
    return export_response(job, fmt)


@login_required
@require_POST
@ratelimit(key="user", rate="30/h", block=True)
def job_rerun(request, pk: int):
    job = get_object_or_404(user_jobs(request), pk=pk)
    try:
        created = rerun_job(job)
    except QuotaExceeded as exc:
        return _upgrade_response(request, exc.message)
    except JobCreationError as exc:
        messages.error(request, exc.message)
        return redirect(job)
    messages.success(request, "Job re-run started.")
    if is_htmx(request):
        response = HttpResponse(status=204)
        response["HX-Redirect"] = created.job.get_absolute_url()
        return response
    return redirect(created.job)


@login_required
@require_POST
def job_delete(request, pk: int):
    job = get_object_or_404(user_jobs(request), pk=pk)
    if job.is_active:
        messages.error(request, "A running job cannot be deleted. Wait for it to finish.")
        return redirect(job)
    audit(request.user, AuditLog.Action.JOB_DELETED, target=f"job:{job.pk}", posts=job.posts_scraped)
    job.delete()
    messages.success(request, "Job and its results deleted.")
    if is_htmx(request):
        return HttpResponse("")  # row removed in place
    return redirect("dashboard:home")


# ------------------------------------------------------------------ scheduled scrapes
def _require_scheduling(request):
    if not effective_plan(request.user).allows_scheduling:
        messages.info(request, "Scheduled scrapes are available on Pro and Business plans.")
        return redirect("billing:pricing")
    return None


@login_required
def schedule_list(request):
    if (resp := _require_scheduling(request)) is not None:
        return resp
    platform = request.POST.get("platform") or request.GET.get("platform") or "website"
    form = ScheduledScrapeForm(request.POST or None, initial={"platform": platform})
    if request.method == "POST" and form.is_valid():
        if not request.user.has_accepted_aup:
            form.add_error(None, "Accept the Acceptable Use Policy by starting a scrape first.")
        else:
            schedule = form.save(commit=False)
            schedule.user = request.user
            schedule.save()
            schedule.sync_periodic_task()
            audit(request.user, AuditLog.Action.SCHEDULE_CHANGED, target=f"schedule:{schedule.pk}", op="create")
            messages.success(request, "Schedule created.")
            return redirect("scraping:schedules")
    schedules = ScheduledScrape.objects.filter(user=request.user)
    return render(
        request,
        "scraping/schedules.html",
        {
            "form": form,
            "schedules": schedules,
            "platforms": Platform.choices,
            "platform": form.platform_value,
            "input_help": _input_help(form.platform_value),
        },
    )


@login_required
@require_POST
def schedule_toggle(request, pk: int):
    if (resp := _require_scheduling(request)) is not None:
        return resp
    schedule = get_object_or_404(ScheduledScrape, pk=pk, user=request.user)
    schedule.is_active = not schedule.is_active
    schedule.save(update_fields=["is_active"])
    schedule.sync_periodic_task()
    audit(request.user, AuditLog.Action.SCHEDULE_CHANGED, target=f"schedule:{pk}", active=schedule.is_active)
    return redirect("scraping:schedules")


@login_required
@require_POST
def schedule_delete(request, pk: int):
    schedule = get_object_or_404(ScheduledScrape, pk=pk, user=request.user)
    schedule.delete()
    audit(request.user, AuditLog.Action.SCHEDULE_CHANGED, target=f"schedule:{pk}", op="delete")
    messages.success(request, "Schedule deleted.")
    return redirect(reverse("scraping:schedules"))


# ------------------------------------------------------------ unified multi-platform search
@login_required
@ratelimit(key="user", rate="30/h", method="POST", block=True)
def unified_search(request):
    status = get_quota(request.user)
    if status.exhausted and is_htmx(request):
        return _upgrade_response(request, "You've used all posts in your plan.")

    form = UnifiedSearchForm(request.POST or None, user=request.user, remaining=status.remaining)
    if request.method == "POST" and form.is_valid():
        if form.cleaned_data.get("accept_aup"):
            request.user.accept_aup()
        data = form.cleaned_data
        try:
            batch = create_unified_search(
                request.user,
                query=data["query"],
                platforms=data["platforms"],
                posts_per_platform=data["posts_per_platform"],
                filters=form.filters(),
            )
        except QuotaExceeded as exc:
            return _upgrade_response(request, exc.message)
        except Exception as exc:  # noqa: BLE001
            form.add_error(None, getattr(exc, "message", None) or str(exc))
        else:
            messages.success(request, "Unified search started across selected platforms.")
            return redirect(batch)

    recent_batches = SearchBatch.objects.filter(user=request.user)[:6]
    return render(
        request,
        "scraping/unified_search.html",
        {"form": form, "quota": status, "platforms": Platform.choices, "recent_batches": recent_batches},
    )


@login_required
def search_detail(request, pk: int):
    batch = get_object_or_404(SearchBatch, pk=pk, user=request.user)
    jobs = batch.jobs.order_by("id")
    return render(
        request,
        "scraping/search_detail.html",
        {
            "batch": batch,
            "jobs": jobs,
            "platforms": Platform.choices,
            "export_formats": effective_plan(request.user).export_formats,
        },
    )


@login_required
def search_progress(request, pk: int):
    batch = get_object_or_404(SearchBatch, pk=pk, user=request.user)
    jobs = list(batch.jobs.order_by("id"))
    still_active = any(j.is_active for j in jobs)
    total_scraped = sum(j.posts_scraped for j in jobs)
    response = render(
        request,
        "scraping/partials/search_progress.html",
        {"batch": batch, "jobs": jobs, "still_active": still_active, "total_scraped": total_scraped},
    )
    if not still_active:
        response["HX-Trigger"] = "searchFinished"
    elif str(total_scraped) != request.headers.get("X-Last-Total", ""):
        response["HX-Trigger"] = "refreshSearchResults"
    return response


@login_required
def search_results(request, pk: int):
    batch = get_object_or_404(SearchBatch, pk=pk, user=request.user)
    posts = Post.objects.filter(job__search_batch=batch)
    platform_filter = request.GET.get("platform", "")
    if platform_filter in dict(Platform.choices):
        posts = posts.filter(platform=platform_filter)
    else:
        platform_filter = ""
    posts, q, sort = _filter_and_sort_posts(request, posts)
    page = Paginator(posts, 25).get_page(request.GET.get("page"))
    return render(
        request,
        "scraping/partials/search_results_table.html",
        {
            "batch": batch,
            "page": page,
            "q": q,
            "sort": sort,
            "platform_filter": platform_filter,
            "platforms": Platform.choices,
        },
    )


@login_required
def search_export(request, pk: int, fmt: str):
    batch = get_object_or_404(SearchBatch, pk=pk, user=request.user)
    allowed = effective_plan(request.user).export_formats
    if fmt not in ("csv", "json", "xlsx"):
        raise Http404
    if fmt not in allowed:
        messages.warning(request, f"{fmt.upper()} export is not included in your plan.")
        return redirect(batch)
    posts = Post.objects.filter(job__search_batch=batch).order_by("platform", "id")
    audit(request.user, AuditLog.Action.EXPORT, target=f"search:{batch.pk}", format=fmt, posts=posts.count())
    return export_posts_response(posts, f"rachayitha-search-{batch.pk}.{fmt}", fmt)
