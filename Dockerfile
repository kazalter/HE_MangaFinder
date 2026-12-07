FROM node:22-alpine AS web
WORKDIR /build/apps/web
COPY apps/web/package*.json ./
RUN npm ci
COPY apps/web ./
RUN npm run build

FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN sed -i \
      -e 's|http://deb.debian.org/debian-security|https://mirrors.tuna.tsinghua.edu.cn/debian-security|' \
      -e 's|http://deb.debian.org/debian|https://mirrors.tuna.tsinghua.edu.cn/debian|' \
      -e 's/ trixie-updates//' \
      /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng tesseract-ocr-jpn tesseract-ocr-jpn-vert \
    && rm -rf /var/lib/apt/lists/*
COPY apps/api/pyproject.toml ./apps/api/pyproject.toml
RUN python -c 'import pathlib, subprocess, sys, tomllib; deps = tomllib.loads(pathlib.Path("apps/api/pyproject.toml").read_text())["project"]["dependencies"]; subprocess.check_call([sys.executable, "-m", "pip", "install", "--no-cache-dir", "--index-url", "https://pypi.tuna.tsinghua.edu.cn/simple", "hatchling", *deps])'
COPY apps/api ./apps/api
RUN pip install --no-cache-dir --no-deps --no-build-isolation ./apps/api
COPY --from=web /build/apps/web/dist ./apps/web/dist
RUN useradd --create-home --uid 1000 mangafinder \
    && mkdir -p /app/data \
    && chown -R mangafinder:mangafinder /app
USER mangafinder
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--app-dir", "apps/api", "--host", "0.0.0.0", "--port", "8000"]
