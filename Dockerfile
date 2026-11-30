FROM node:22-slim AS copilotkit-assets

WORKDIR /app

COPY package.json package-lock.json vite.copilotkit.config.mjs /app/
COPY static/src/copilotkit/ /app/static/src/copilotkit/
RUN npm ci --legacy-peer-deps \
    && npm run build:copilotkit

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV HOME=/home/app

WORKDIR /app

# Каноническое хранилище знаний в data/knowledge_repo является отдельным
# Git-репозиторием: memory.remember и recovery/e2e вызывают git синхронно.
RUN apt-get update \
    && apt-get install --no-install-recommends -y git \
    && rm -rf /var/lib/apt/lists/*

# Ставим зависимости из requirements.lock (сгенерирован pip-compile), а не из
# requirements.txt: requirements.lock фиксирует версии всех транзитивных
# зависимостей и делает сборку образа воспроизводимой. requirements.txt
# остаётся человекочитаемым входом для `make lock` / pip-compile.
COPY requirements.txt requirements.lock requirements-crow.txt requirements-embeddings.txt ./
ARG LBS_WITH_CROW=0
ARG LBS_WITH_WIKI_VECTORS=1
RUN pip install --no-cache-dir -r requirements.lock \
    && if [ "$LBS_WITH_CROW" = "1" ]; then \
        if [ "$LBS_WITH_WIKI_VECTORS" = "1" ]; then \
            pip install --no-cache-dir 'torch==2.15.0+cpu' --index-url https://download.pytorch.org/whl/cpu \
            && pip install --no-cache-dir -r requirements.lock -r requirements-crow.txt -r requirements-embeddings.txt; \
        else \
            pip install --no-cache-dir -r requirements.lock -r requirements-crow.txt; \
        fi; \
    fi \
    && pip check

COPY apps/ /app/apps/
COPY config/ /app/config/
COPY contracts/ /app/contracts/
COPY services/ /app/services/
COPY docker/ /app/docker/
COPY static/ /app/static/
COPY --from=copilotkit-assets /app/static/dist/copilotkit /app/static/dist/copilotkit
COPY templates/ /app/templates/
COPY workflow/ai_artifacts/ /app/workflow/ai_artifacts/
COPY manage.py /app/manage.py
COPY pytest.ini /app/pytest.ini

RUN chmod +x /app/docker/entrypoint.prod.sh \
    && mkdir -p /home/app \
    && if ! getent passwd 1000 >/dev/null; then useradd --uid 1000 --create-home --home-dir /home/app app; fi \
    && chown -R 1000:1000 /app /home/app

USER 1000

CMD ["/app/docker/entrypoint.prod.sh"]
