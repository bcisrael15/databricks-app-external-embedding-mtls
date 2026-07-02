FROM python:3.9-slim

WORKDIR /app

# Optional private PyPI index (e.g. an internal mirror). Empty = use default PyPI.
ARG PIP_INDEX_URL=""

# Copy requirements first for better caching
COPY requirements.txt .

# Install dependencies
RUN pip install --no-cache-dir ${PIP_INDEX_URL:+--index-url "$PIP_INDEX_URL"} -r requirements.txt

# Copy application code (will be overridden by volume mount in dev)
COPY app.py .
COPY .env .

# Expose port
EXPOSE 5000

# Run Flask in debug mode with auto-reload
ENV FLASK_ENV=development
ENV FLASK_DEBUG=1
ENV PYTHONUNBUFFERED=1

CMD ["python", "-u", "app.py"]
