from __future__ import annotations

from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.pagination import PageNumberPagination
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from apps.scraping.models import ScrapeJob
from apps.scraping.services import JobRequest, create_job

from .renderers import PaginatedCSVRenderer
from .serializers import CreateJobSerializer, PostSerializer, ScrapeJobSerializer


class PostPagination(PageNumberPagination):
    page_size = 100
    page_size_query_param = "page_size"
    max_page_size = 1000


class JobViewSet(mixins.CreateModelMixin, mixins.RetrieveModelMixin, mixins.ListModelMixin, viewsets.GenericViewSet):
    serializer_class = ScrapeJobSerializer
    queryset = ScrapeJob.objects.none()  # for schema generation; real queryset below
    lookup_value_converter = "int"

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return ScrapeJob.objects.none()
        # Object-level isolation: a key only ever sees its owner's jobs (others -> 404).
        return ScrapeJob.objects.filter(user=self.request.user).order_by("-created_at")

    @extend_schema(
        request=CreateJobSerializer,
        responses={201: ScrapeJobSerializer},
        description="Create a scrape job. Returns 402 when the quota is exhausted; the job "
        "may be capped at the remaining quota (see posts_requested).",
    )
    def create(self, request, *args, **kwargs):
        serializer = CreateJobSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        created = create_job(
            request.user,
            JobRequest(
                platform=data["platform"],
                input_type=data["input_type"],
                target=data["target"],
                posts_requested=data["posts_requested"],
                filters=data["filters"],
                webhook_url=data.get("webhook_url", ""),
                api_key=request.auth,
            ),
        )
        body = ScrapeJobSerializer(created.job).data
        body["capped"] = created.capped
        return Response(body, status=status.HTTP_201_CREATED)

    @extend_schema(
        responses={200: PostSerializer(many=True)},
        parameters=[
            OpenApiParameter("format", str, enum=["json", "csv"]),
            OpenApiParameter("page", int),
            OpenApiParameter("page_size", int),
        ],
    )
    @action(
        detail=True,
        methods=["get"],
        renderer_classes=[JSONRenderer, PaginatedCSVRenderer],
        pagination_class=PostPagination,
    )
    def posts(self, request, pk=None):
        job = self.get_object()
        page = self.paginate_queryset(job.posts.order_by("id"))
        return self.get_paginated_response(PostSerializer(page, many=True).data)
