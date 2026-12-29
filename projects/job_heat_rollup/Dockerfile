FROM python:3.12-slim-bookworm AS builder

ENV PYTHONUNBUFFERED=1
ENV UV_COMPILE_BYTECODE=1

COPY --from=ghcr.io/astral-sh/uv:0.5.13 /uv /bin/uv
WORKDIR /project
COPY ./bases ./bases
COPY ./components ./components
COPY workspace.toml .
COPY ./projects/job_heat_rollup/pyproject.toml ./projects/job_heat_rollup/uv.lock ./projects/job_heat_rollup/
WORKDIR /project/projects/job_heat_rollup
ENV PATH="/project/projects/job_heat_rollup/.venv/bin:$PATH"
RUN --mount=type=cache,id=uv_cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-editable
CMD ["job_heat_rollup"]

FROM python:3.12-slim-bookworm AS prod
WORKDIR /project/projects/job_heat_rollup
COPY --from=builder /project/projects/job_heat_rollup/.venv .venv
ENV PATH="/project/projects/job_heat_rollup/.venv/bin:$PATH" PYTHONUNBUFFERED=1
USER 1000:1000
CMD ["job_heat_rollup"]
