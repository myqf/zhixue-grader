FROM python:3.12-slim
WORKDIR /app
COPY web/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY src ./src
COPY web ./web
RUN useradd -m -u 10001 app && mkdir -p /app/data /app/logs /app/images && chown -R app:app /app
USER app
ENV WEB_DB=/app/data/web.sqlite3
EXPOSE 8000
CMD ["uvicorn","web.app:app","--host","0.0.0.0","--port","8000","--workers","1","--no-access-log"]
