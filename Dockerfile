FROM python:3.11-slim

WORKDIR /app

ENV PYTHONPATH=/app/src \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CLEAN_BARREL_HOST=0.0.0.0 \
    CLEAN_BARREL_PORT=8000 \
    CLEAN_BARREL_DB_PATH=/tmp/clean_barrel_index.sqlite \
    CLEAN_BARREL_EXPORT_DIR=/tmp/clean_barrel_exports

COPY pyproject.toml requirements.txt ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

EXPOSE 8000

CMD ["python3", "-m", "clean_barrel_index.server"]
