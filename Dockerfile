# syntax=docker/dockerfile:1
# Netie Control. Plane 4, display only. NAS runs this as UID/GID 1200. Config is env-only.
# Built and smoked by CI job image-smoke. Not published here (ticket 1.2).
ARG BASE_IMAGE=python:3.11.14-slim-bookworm@sha256:65a93d69fa75478d554f4ad27c85c1e69fa184956261b4301ebaf6dbb0a3543d
ARG APP_UID=1200
ARG APP_GID=1200

FROM ${BASE_IMAGE} AS build
ARG GIT_SHA=
ENV PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /src
COPY pyproject.toml ./
COPY netie_control ./netie_control
# .git is not in the context. CI passes the commit; unset leaves the build "unimprinted", which /healthz says.
# .dockerignore drops any local _imprint.json, so a stale one cannot claim a commit this build is not.
RUN if [ -n "$GIT_SHA" ]; then python -m netie_control.imprint "$GIT_SHA"; fi \
    && pip wheel --no-deps -w /dist . \
    && python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir /dist/*.whl

FROM ${BASE_IMAGE} AS runtime
ARG APP_UID=1200
ARG APP_GID=1200
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH=/opt/venv/bin:$PATH HOME=/home/control
COPY --from=build /opt/venv /opt/venv
RUN groupadd --gid ${APP_GID} control \
    && useradd --uid ${APP_UID} --gid ${APP_GID} --create-home --shell /usr/sbin/nologin control
WORKDIR /home/control
USER ${APP_UID}:${APP_GID}
EXPOSE 8040
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import json,urllib.request; b=json.load(urllib.request.urlopen('http://127.0.0.1:8040/healthz', timeout=4)); raise SystemExit(0 if b.get('plane')==4 else 1)"
# 0.0.0.0 is the container's own namespace. No host port is published by this image or by CI except 127.0.0.1.
CMD ["python", "-m", "uvicorn", "netie_control.app:app", "--host", "0.0.0.0", "--port", "8040"]
