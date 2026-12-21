# Container image for Fly.io (also works for any Docker host).
# Heroku keeps using the Procfile and buildpacks and ignores this file.

# Two stages: the build stage has the compiler and headers for python-ldap, the published
# image only the virtualenv and the runtime libraries. That keeps gcc, the -dev packages
# and linux-libc-dev (kernel headers, a frequent source of CVE findings) out of the image.

FROM python:3.13-slim AS build

# python-ldap is built from source: it needs the LDAP/SASL headers and a compiler
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libldap2-dev \
    libsasl2-dev \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /bin/uv

WORKDIR /app

# optional extras, e.g. --build-arg UV_EXTRAS="--extra saml" for SAML login
ARG UV_EXTRAS=""
COPY pyproject.toml uv.lock ./
# copy instead of hardlinking from the uv cache, which stays behind in this stage
RUN UV_LINK_MODE=copy uv sync --frozen --no-dev --no-install-project $UV_EXTRAS


FROM python:3.13-slim

# runtime libraries of python-ldap; upgrade picks up Debian security fixes newer than
# the base image
RUN apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends libldap2 libsasl2-2 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# the virtualenv only: dependencies change less often than the code below
COPY --from=build /app/.venv /app/.venv

COPY . .

# run the virtualenv's binaries directly; `uv run` would re-sync at startup
# and install the dev dependency group
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PORT=8080

# settings.py defaults to DEBUG=1, which also enables "devlogin" (log in as
# anyone). A container must never run like that by accident; set DEBUG=1
# explicitly for development. With DEBUG=0, Helios refuses to start without
# SECRET_KEY and EMAIL_OPTOUT_SECRET (see docker-entrypoint.py).
ENV DEBUG=0

# Helios stores uploads in the database, so the app never writes to disk
RUN useradd --system --no-create-home helios
USER helios

EXPOSE 8080

# checks the configuration (e.g. missing secrets) and reports problems as one line
# instead of a stack trace, then runs the command below or the one given by
# docker-compose.yml / fly.toml
ENTRYPOINT ["python", "/app/docker-entrypoint.py"]

# fly.toml overrides this per process; this default runs the web server
CMD ["sh", "-c", "exec gunicorn wsgi:application -b 0.0.0.0:${PORT} -w 4"]
