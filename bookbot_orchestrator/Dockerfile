FROM python:3.11-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends gcc libpq-dev && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml .
COPY bookbot_core ./bookbot_core
COPY bookbot_orchestrator ./bookbot_orchestrator
COPY migrations ./migrations
COPY alembic.ini .
RUN pip install --no-cache-dir -e "."
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
CMD ["python", "-m", "bookbot_orchestrator.main"]
