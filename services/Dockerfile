FROM python:3.11-slim

WORKDIR /app

# Install dependencies first so Docker can cache this layer
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy all service code (common.py + every service folder)
COPY . .

# Each service in docker-compose overrides this with its own module
CMD ["uvicorn", "gateway.main:app", "--host", "0.0.0.0", "--port", "8000"]