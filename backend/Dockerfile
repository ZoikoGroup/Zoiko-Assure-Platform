# Zoiko Assure backend image (docs/docker.md). One image, three uses, each a process of its own:
#   the API              the default command
#   operator commands    python -m app.migrate | app.enrolment
#   the Evidox assistant uvicorn app.evidox.main:app --port 8081, with a database and a data folder of its own
#
# It holds no setting of an installation: no database URL, ZA_ENVIRONMENT, key or password. Without them the API refuses
# to start, as anywhere else (app/environment.py, app/db.py), and nothing here migrates a database or creates a key.
# What may enter the image is listed in .dockerignore.
#
# Updating the base image: docs/docker.md, "Updating the base images". Both stages must use the same one.
FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1 PIP_ROOT_USER_ACTION=ignore
WORKDIR /build
RUN python -m venv --without-pip /opt/venv
COPY requirements.txt requirements.lock.txt ./
# The second install has no index to fetch from: it stops the build if the lock does not satisfy requirements.txt.
RUN pip --python /opt/venv/bin/python install --require-hashes --no-deps --only-binary :all: -r requirements.lock.txt \
 && grep -vE '^pytest' requirements.txt > runtime.txt \
 && pip --python /opt/venv/bin/python install --no-index -r runtime.txt \
 && pip --python /opt/venv/bin/python check

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
# The data folder belongs to the runtime user and to nobody else. A new named volume mounted there takes over its owner
# and mode. Evidence, packages and keys are only as lasting as that volume.
RUN groupadd --gid 10001 assure \
 && useradd --uid 10001 --gid assure --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin assure \
 && install -d -o assure -g assure -m 0700 /var/lib/zoiko-assure
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    ZA_DATA_DIR=/var/lib/zoiko-assure ZA_SKIP_DOTENV=1
WORKDIR /app
COPY --from=build /opt/venv /opt/venv
COPY alembic.ini ./
COPY migrations ./migrations
COPY verifier ./verifier
COPY app ./app
RUN python -m compileall -q app migrations verifier
USER 10001:10001
EXPOSE 8000
# 200 means the API and its database work; 503 fails the check (app/routers/core.py health).
# The time allowed covers a Redis that is configured but gone: the API answers 200 (degraded) only after three attempts
# to reach it, which took 12 seconds where the name itself could no longer be looked up.
HEALTHCHECK --interval=30s --timeout=25s --start-period=60s --start-interval=2s --retries=3 \
  CMD ["python", "-c", "import urllib.request as r; r.urlopen('http://127.0.0.1:8000/api/health', timeout=24)"]
# In exec form uvicorn itself receives SIGTERM: it stops accepting, lets running requests finish for up to 25 seconds and
# closes the pools. Whoever stops the container must wait longer than that (stop_grace_period in docker-compose.yml).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "25"]
