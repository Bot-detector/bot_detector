FROM python:3.12-slim-bookworm AS dev
COPY --from=ghcr.io/astral-sh/uv:0.5.13 /uv /bin/uv
WORKDIR /project
COPY ./bases/bot_detector/worker_report_clickhouse ./bases/bot_detector/worker_report_clickhouse
COPY ./components ./components
COPY workspace.toml .
COPY ./projects/worker_report_clickhouse/pyproject.toml ./projects/worker_report_clickhouse/uv.lock ./projects/worker_report_clickhouse/
WORKDIR /project/projects/worker_report_clickhouse
ENV PATH="/project/projects/worker_report_clickhouse/.venv/bin:$PATH"
RUN --mount=type=cache,id=uv_cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-editable
CMD ["worker_report_clickhouse"]

FROM python:3.12-slim-bookworm AS prod
WORKDIR /project/projects/worker_report_clickhouse
COPY --from=dev /project/projects/worker_report_clickhouse/.venv .venv
ENV PATH="/project/projects/worker_report_clickhouse/.venv/bin:$PATH" PYTHONUNBUFFERED=1
USER 1000:1000
CMD ["worker_report_clickhouse"]
