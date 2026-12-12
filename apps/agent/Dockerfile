FROM python:3.11-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    freetds-dev \
    freetds-bin \
    gcc \
    python3-dev \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir \
    "pydantic>=2.9.0" \
    "sqlalchemy>=2.0.35" \
    "psycopg2-binary>=2.9.9" \
    "pymysql>=1.1.1" \
    "polars>=1.0.0" \
    "duckdb>=1.1.0" \
    "pyarrow>=18.0.0" \
    "pymongo>=4.6.0" \
    "pymssql>=2.3.0" \
    "oracledb>=2.0.0"

COPY . /app

RUN groupadd -r agentuser && useradd -r -g agentuser -d /app -s /sbin/nologin agentuser \
    && chown -R agentuser:agentuser /app

USER agentuser

CMD ["python", "main.py"]

