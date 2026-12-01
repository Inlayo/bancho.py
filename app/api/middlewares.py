from __future__ import annotations

import time

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.base import RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from app.logging import Ansi
from app.logging import log
from app.logging import magnitude_fmt_time


class MetricsMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self,
        request: Request,
        call_next: RequestResponseEndpoint,
    ) -> Response:
        start_time = time.perf_counter_ns()
        response = await call_next(request)
        end_time = time.perf_counter_ns()

        time_elapsed = end_time - start_time

        if response.status_code < 400:
            col = Ansi.LGREEN
        elif response.status_code < 500:
            # Client errors such as failed authentication are expected for
            # unauthenticated requests and should not be reported as server errors.
            col = Ansi.LYELLOW
        else:
            col = Ansi.LRED

        host = request.headers.get("host") or request.url.netloc or "unknown-host"
        url = f"{host}{request.url.path}"

        log(
            f"[{request.method}] {response.status_code} {url}{Ansi.RESET!r} | {Ansi.LBLUE!r}Request took: {magnitude_fmt_time(time_elapsed)}",
            col,
        )

        response.headers["process-time"] = str(round(time_elapsed) / 1e6)
        return response
