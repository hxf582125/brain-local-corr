FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=src \
    PIP_NO_CACHE_DIR=1

COPY requirements.txt ./
RUN pip install -r requirements.txt

COPY pyproject.toml ./
COPY src ./src

EXPOSE 8900

# 本机裸跑时 DB_HOST=localhost；容器内连宿主机 MySQL 请用 host.docker.internal。
CMD ["python", "-m", "brain_local_corr.cli", "serve"]
