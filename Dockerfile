FROM python:3.12.13-slim-bookworm@sha256:4766d8b510c428e595d74b9cc5bbb2fae8e26316fffb4adc89908d79aacd58a2

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

RUN useradd --create-home --shell /usr/sbin/nologin appuser

WORKDIR /app

COPY pyproject.toml README.md requirements-build.lock ./

RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements-build.lock

COPY src ./src

RUN python -m pip install --no-cache-dir --no-index --no-deps --no-build-isolation . \
    && python -m pip check

USER appuser

EXPOSE 8080

# 0.0.0.0 is required inside the container. Bind the published host port to
# 127.0.0.1 unless an authenticated HTTPS reverse proxy is in front of it.
CMD ["ai-data-anonymizer-web", "--host", "0.0.0.0", "--port", "8080"]
