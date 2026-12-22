# --- Build: pgsafe and its dependencies in a virtual environment ---
FROM python:3.15-slim-trixie AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/pgsafe
WORKDIR /src

# Dependencies first: this slow layer is reused until uv.lock changes.
# botocore describes every AWS service. We only need S3, which saves about 27 MB.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    set -eu; \
    uv sync --locked --no-dev --no-install-project; \
    find /opt/pgsafe/lib/python*/site-packages/botocore/data \
        -mindepth 1 -maxdepth 1 -type d ! -name s3 -exec rm -r {} +; \
    /opt/pgsafe/bin/python -c "import boto3; boto3.client('s3', region_name='auto')"

COPY README.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

# --- Final image ---
FROM python:3.15-slim-trixie

# The major version of the servers you back up.
ARG PG_MAJOR=17

ADD --chmod=644 https://www.postgresql.org/media/keys/ACCC4CF8.asc /etc/apt/keyrings/pgdg.asc

# Installing postgresql-client normally also installs Perl, for wrapper scripts we don't use.
# So install only the libraries, and unpack the three programs from the package.
RUN set -eu; \
    echo "deb [signed-by=/etc/apt/keyrings/pgdg.asc] https://apt.postgresql.org/pub/repos/apt trixie-pgdg main" \
        > /etc/apt/sources.list.d/pgdg.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        libpq5 liblz4-1 libreadline8t64 libzstd1 zlib1g; \
    cd /tmp; \
    apt-get download "postgresql-client-$PG_MAJOR"; \
    bin="usr/lib/postgresql/$PG_MAJOR/bin"; \
    dpkg-deb --fsys-tarfile postgresql-client-*.deb \
        | tar -x -C / "./$bin/pg_dump" "./$bin/pg_restore" "./$bin/psql"; \
    rm -r postgresql-client-*.deb /var/lib/apt/lists/*; \
    for tool in pg_dump pg_restore psql; do "/$bin/$tool" --version; done; \
    useradd --uid 10001 --create-home pgsafe

COPY --from=build /opt/pgsafe /opt/pgsafe

ENV PATH="/opt/pgsafe/bin:/usr/lib/postgresql/$PG_MAJOR/bin:$PATH" \
    PYTHONUNBUFFERED=1
USER pgsafe
WORKDIR /home/pgsafe
ENTRYPOINT ["pgsafe"]