# Scout assistant. The image holds code and dependencies only: data comes in as
# a volume and secrets as environment variables at run time, never at build time.
#
#   docker compose run --rm scout "Which jobs ask for Terraform?"
#   docker compose run --rm --entrypoint python scout -m scout.index --skip-fetch

# Build stage: compilers and pip caches stay here, out of the final image.
FROM python:3.12-slim AS build
WORKDIR /src
COPY pyproject.toml README.md ./
COPY findwork ./findwork
COPY scout ./scout
RUN pip wheel --no-cache-dir --wheel-dir /wheels ".[ai]"

FROM python:3.12-slim
# A fixed, unprivileged user: a compromised process can't modify the installed code.
RUN useradd --create-home --uid 10001 scout
COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir --no-index /wheels/* && rm -rf /wheels
USER scout
WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SCOUT_JOBS_PATH=/app/data/jobs.json \
    SCOUT_CV_PATH=/app/data/cv.md \
    SCOUT_DETAILS_PATH=/app/data/details \
    SCOUT_LOG_FORMAT=json
ENTRYPOINT ["python", "-m", "scout.ask"]
CMD ["--help"]
