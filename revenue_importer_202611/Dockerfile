FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt requirements-server.txt revenue_core.py remote_server.py ./
RUN pip install --no-cache-dir -r requirements-server.txt
ENV DATABASE_PATH=/data/authorizations.sqlite3
EXPOSE 3000
CMD ["gunicorn", "--bind", "0.0.0.0:3000", "--workers", "2", "--timeout", "120", "remote_server:create_app()"]
