# syntax=docker/dockerfile:1

# The shared library comes from a named build context (no package registry):
#   docker build --build-context common=../vehicle-debts-common -t api-gateway .
# docker compose: build.additional_contexts: {common: ../../vehicle-debts-common}

FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Third-party dependencies (service + shared library + setuptools build backend), pinned with
# hashes: a tampered or unexpected release fails the build instead of entering the image.
COPY requirements.lock ./
RUN pip install --require-hashes -r requirements.lock

# The shared library goes next so its layer is reused when only the service changes.
# --no-deps: everything is already installed; --no-build-isolation: reuse the pinned setuptools.
COPY --from=common pyproject.toml README.md /common/
COPY --from=common src /common/src
RUN pip install --no-deps --no-build-isolation /common

COPY pyproject.toml ./
COPY app ./app
RUN pip install --no-deps --no-build-isolation .

RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin gateway
USER gateway

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"]

# --no-access-log: the app writes its own access log (no body, masked routes).
# --no-proxy-headers: X-Forwarded-For is never trusted, so the rate limit uses the socket IP.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--no-proxy-headers"]
