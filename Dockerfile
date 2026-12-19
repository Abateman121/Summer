FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Install deps first for better layer caching
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# Copy the app package into /app/app/ (so it remains a proper Python
# package — `uvicorn app.main:app` resolves to /app/app/main.py).
COPY app /app/app

# Run unprivileged. UID 99 / GID 100 match Unraid's nobody:users, so files
# in a bind-mounted data folder stay manageable from the host. The data
# folder (/app/data) must be writable by that user:
#   chown -R 99:100 /path/to/appdata/choremeleon
# Override with `user:` in docker-compose.yml if your host uses other IDs.
RUN useradd --uid 99 --gid 100 --no-create-home --home-dir /app --shell /usr/sbin/nologin choremeleon \
    && mkdir -p /app/data && chown 99:100 /app/data
USER 99:100

EXPOSE 8000

# Allow the host to override the bind address/port via env
ENV HOST=0.0.0.0 \
    PORT=8000

CMD ["sh", "-c", "uvicorn app.main:app --host ${HOST} --port ${PORT}"]
