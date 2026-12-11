# та же версия Python, что в requires-python (pyproject.toml)
FROM python:3.15-slim

# Время клиники: date.today() и datetime.now() в коде должны давать время Остина, а не UTC.
# Без этого после 18:00 по Остину бот считал бы, что уже завтра. tzdata нужен для TZ.
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*
ENV TZ=America/Chicago

COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv
# UV_PYTHON_DOWNLOADS=never: брать Python из образа. Иначе при несовпадении версий uv скачает
# свой Python в /root/.local, а процесс от пользователя app не сможет его прочитать.
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never

WORKDIR /app
# сначала только зависимости: при правке кода этот слой берётся из кэша
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY *.py clinic_info.md ./
COPY static ./static

# не root; папка для базы принадлежит app, том унаследует владельца
RUN useradd --create-home app && mkdir -p /app/data && chown app /app/data
USER app
# обе базы в /app/data — туда смонтирован том, они переживают пересборку
ENV DB_PATH=/app/data/clinic.db TRACE_DB=/app/data/traces.db

EXPOSE 8000
# --workers 1: сессии живут в памяти процесса.
# --proxy-headers: настоящий IP пациента из X-Forwarded-For (порт не опубликован,
# запросы приходят только через Caddy, поэтому заголовку можно доверять).
CMD ["/app/.venv/bin/uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000", \
     "--workers", "1", "--proxy-headers", "--forwarded-allow-ips", "*"]