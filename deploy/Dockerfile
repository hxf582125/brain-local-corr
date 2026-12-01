FROM python:3.12-slim

WORKDIR /app

# 构建走国内镜像源；默认 PyPI 直连 files.pythonhosted.org 易 ReadTimeout。
# 需要官方源时 build 时覆盖：--build-arg PIP_INDEX_URL=https://pypi.org/simple
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=src \
    PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=${PIP_INDEX_URL} \
    PIP_DEFAULT_TIMEOUT=120 \
    PIP_RETRIES=10

COPY requirements.txt ./
RUN pip install -r requirements.txt

COPY pyproject.toml ./
COPY src ./src

EXPOSE 8900 8901

# 本机裸跑时 DB_HOST=localhost；容器内连宿主机 MySQL 请用 host.docker.internal。
CMD ["python", "-m", "brain_local_corr.cli", "serve"]
