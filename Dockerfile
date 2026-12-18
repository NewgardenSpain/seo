FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && useradd --uid 1001 --no-create-home --shell /usr/sbin/nologin app \
 && mkdir /data && chown app:app /data
COPY app ./app
USER app
EXPOSE 3000
CMD ["sh", "-c", "uvicorn app.main:app --host ${HOST:-0.0.0.0} --port ${PORT:-3000} --proxy-headers --forwarded-allow-ips '*'"]
