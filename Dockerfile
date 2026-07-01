# Slim image: no ODBC/SQL-Server driver layer anymore (asyncpg ships manylinux
# wheels, the other deps are pure-python), so no build toolchain is needed.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Source only; config.json, secrets/ and logs/ come in as runtime volumes
# (see .dockerignore + docker-compose.yml).
COPY . .

# Standard mode: main process + spawned isolated bidder, prices over Redis.
CMD ["python", "main.py", "--bidder"]
