# Both runtime processes share this one Render instance. No ML weights here.
FROM node:22-bookworm-slim AS node-deps
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --omit=dev --no-audit --no-fund

FROM python:3.12-slim-bookworm
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 \
    NODE_ENV=production MOVIE_SHELF_BIND=0.0.0.0 PORT=10000 \
    CACHE_SERVICE_URL=http://127.0.0.1:8100 CACHE_SERVICE_PORT=8100 \
    NODE_OPTIONS=--max-old-space-size=128 WEB_CACHE_MAX_ENTRIES=64 WEB_PROXY_MAX_PENDING=12
COPY --from=node-deps /usr/local/bin/node /usr/local/bin/node
COPY --from=node-deps /app/node_modules ./node_modules
COPY cache-service/requirements.txt ./requirements.txt
RUN apt-get update && apt-get install -y --no-install-recommends libstdc++6 libatomic1 && rm -rf /var/lib/apt/lists/* \
    && python -m pip install --no-cache-dir -r requirements.txt
COPY frontend ./frontend
COPY src ./src
COPY server ./server
COPY package.json ./package.json
COPY cache-service ./cache-service
COPY start_combined.py ./start_combined.py
RUN useradd --create-home appuser
USER appuser
EXPOSE 10000
CMD ["python", "start_combined.py"]
