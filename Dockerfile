FROM python:3.12-slim

WORKDIR /app

# Install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy bot source
COPY bot.py .

# Data volume for SQLite persistence
VOLUME ["/data"]

CMD ["python", "-u", "bot.py"]
