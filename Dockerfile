FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 DATA_DIR=/data
RUN useradd --uid 10001 --create-home bot
WORKDIR /app
COPY requirements.txt .
# Every package is pinned to a verified hash.
RUN pip install --require-hashes -r requirements.txt
COPY app ./app
USER bot
CMD ["python", "-m", "app"]
