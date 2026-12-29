FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.14 /uv /usr/local/bin/uv

# The virtual environment lives outside /app so the development bind mount doesn't hide it.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-default-groups --no-install-project --no-cache

COPY . .

RUN useradd --uid 1000 --create-home app \
    && mkdir -p application/static/uploads/attachments \
    && chown -R app:app application/static/uploads
USER app

EXPOSE 8000
ENTRYPOINT ["sh", "/app/docker/entrypoint.sh"]

# One worker, many threads: the scheduler (FTP import, weekly risk snapshot) runs inside the
# app process, so a second worker would run every scheduled job twice.
CMD ["gunicorn", "--bind=0.0.0.0:8000", "--workers=1", "--threads=8", "--timeout=120", \
     "--worker-tmp-dir=/dev/shm", "--access-logfile=-", "main:create_app('production')"]
