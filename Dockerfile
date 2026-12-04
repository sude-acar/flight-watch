# Flight Watch API image: gunicorn serving the Flask app on port 8080.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PORT=8080
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ app/
COPY run.py .

# Run as a non-root user. instance/ holds the SQLite file when DATABASE_URL is
# not set (local runs only; on GKE DATABASE_URL points at Cloud SQL).
RUN useradd --create-home appuser && mkdir instance && chown appuser instance
USER appuser

EXPOSE 8080
# WEB_CONCURRENCY workers (default 2) x 4 threads per pod; scale out with more pods
# (HPA), not more workers. Each worker has its own DB pool, see app.pool_options().
# --keep-alive 75: gunicorn's default (2 s) closes an idle connection just as a client
# may reuse it, and the client gets "Remote end closed connection" (~1.7 % of requests
# in the issue #5 GKE test, where clients waited 0.5-2 s between requests). On shutdown
# gunicorn answers with "Connection: close", so clients still move to other pods.
CMD ["sh", "-c", "exec gunicorn --bind 0.0.0.0:${PORT} --workers ${WEB_CONCURRENCY:-2} --threads 4 --timeout 30 --keep-alive 75 --access-logfile - run:app"]
