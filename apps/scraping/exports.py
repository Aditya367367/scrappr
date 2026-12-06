"""Streaming exports. CSV and JSON stream row by row; XLSX uses openpyxl's write-only mode."""

from __future__ import annotations

import csv
import json
import tempfile
from collections.abc import Iterable, Iterator

from django.db.models import QuerySet
from django.http import FileResponse, StreamingHttpResponse

from .models import Post, ScrapeJob

CONTENT_TYPES = {
    "csv": "text/csv; charset=utf-8",
    "json": "application/json",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


class _Echo:
    def write(self, value: str) -> str:
        return value


def _cell(value) -> str:
    """Flatten lists and neutralise spreadsheet formula injection from scraped text."""
    if value is None:
        return ""
    if isinstance(value, list):
        value = ", ".join(str(v) for v in value)
    value = str(value)
    if value.startswith(FORMULA_PREFIXES):
        value = "'" + value
    return value


def _rows(posts: QuerySet[Post]) -> Iterator[dict]:
    for post in posts.iterator(chunk_size=500):
        yield post.export_row()


def iter_csv(posts: QuerySet[Post]) -> Iterator[str]:
    writer = csv.writer(_Echo())
    yield "﻿"  # BOM so Excel opens UTF-8 correctly
    yield writer.writerow(Post.EXPORT_FIELDS)
    for row in _rows(posts):
        yield writer.writerow([_cell(row[f]) for f in Post.EXPORT_FIELDS])


def iter_json(posts: QuerySet[Post]) -> Iterator[str]:
    yield "["
    first = True
    for row in _rows(posts):
        yield ("" if first else ",") + "\n" + json.dumps(row, ensure_ascii=False)
        first = False
    yield "\n]\n"


def build_xlsx(posts: QuerySet[Post]) -> tempfile.SpooledTemporaryFile:
    from openpyxl import Workbook

    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Posts")
    ws.append(Post.EXPORT_FIELDS)
    for row in _rows(posts):
        ws.append(
            [
                _cell(row[f]) if not isinstance(row[f], (int, float)) or isinstance(row[f], bool) else row[f]
                for f in Post.EXPORT_FIELDS
            ]
        )
    tmp = tempfile.SpooledTemporaryFile(max_size=20 * 1024 * 1024)
    wb.save(tmp)
    tmp.seek(0)
    return tmp


def export_posts_response(posts: QuerySet[Post], filename: str, fmt: str):
    if fmt == "csv":
        response = StreamingHttpResponse(iter_csv(posts), content_type=CONTENT_TYPES["csv"])
    elif fmt == "json":
        response = StreamingHttpResponse(iter_json(posts), content_type=CONTENT_TYPES["json"])
    elif fmt == "xlsx":
        return FileResponse(
            build_xlsx(posts), as_attachment=True, filename=filename, content_type=CONTENT_TYPES["xlsx"]
        )
    else:
        raise ValueError(fmt)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def export_response(job: ScrapeJob, fmt: str, posts: QuerySet[Post] | None = None):
    posts = posts if posts is not None else job.posts.order_by("id")
    filename = f"rachayitha-{job.platform}-job{job.pk}.{fmt}"
    return export_posts_response(posts, filename, fmt)


def rows_as_csv(rows: Iterable[dict]) -> str:
    """Small helper for the API's paginated CSV renderer."""
    import io

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(Post.EXPORT_FIELDS)
    for row in rows:
        writer.writerow([_cell(row.get(f)) for f in Post.EXPORT_FIELDS])
    return buf.getvalue()
