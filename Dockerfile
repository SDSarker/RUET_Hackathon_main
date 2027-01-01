# The panels are built first, and the backend serves them.
FROM node:22-alpine AS panels
WORKDIR /panels
RUN corepack enable
COPY frontend/package.json frontend/pnpm-lock.yaml frontend/pnpm-workspace.yaml* ./
RUN pnpm install --frozen-lockfile
COPY frontend ./
RUN pnpm build

FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv
WORKDIR /service/backend
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY backend/app ./app
COPY --from=panels /panels/dist /service/frontend/dist
RUN useradd --system service
USER service
ENV PATH="/service/backend/.venv/bin:$PATH" PYTHONUNBUFFERED=1
EXPOSE 8000
# One process on purpose: it holds the locks that stop two messages from opening two cases.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
