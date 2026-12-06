from rest_framework.renderers import BaseRenderer

from apps.scraping.exports import rows_as_csv


class PaginatedCSVRenderer(BaseRenderer):
    media_type = "text/csv"
    format = "csv"
    charset = "utf-8"

    def render(self, data, accepted_media_type=None, renderer_context=None):
        if isinstance(data, dict) and "results" in data:
            rows = data["results"]
            response = (renderer_context or {}).get("response")
            if response is not None:
                if data.get("next"):
                    response["Link"] = f'<{data["next"]}>; rel="next"'
                response["X-Total-Count"] = str(data.get("count", ""))
        elif isinstance(data, list):
            rows = data
        else:  # error payloads
            return "\n".join(f"{k},{v}" for k, v in (data or {}).items()).encode()
        return rows_as_csv(rows).encode(self.charset)
