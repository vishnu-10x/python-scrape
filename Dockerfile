FROM python:3.12-slim

WORKDIR /app

# System deps for Playwright/Chromium
RUN apt-get update && apt-get install -y --no-install-recommends \
    wget \
    gnupg \
    ca-certificates \
    fonts-liberation \
    libasound2 \
    libatk-bridge2.0-0 \
    libatk1.0-0 \
    libcups2 \
    libdbus-1-3 \
    libdrm2 \
    libgbm1 \
    libgtk-3-0 \
    libnspr4 \
    libnss3 \
    libx11-xcb1 \
    libxcomposite1 \
    libxdamage1 \
    libxrandr2 \
    xdg-utils \
    && rm -rf /var/lib/apt/lists/*

# Python deps
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Install browsers for Scrapling (uses camoufox/patchright under the hood)
RUN scrapling install
RUN python -m playwright install --with-deps chromium

# Verify imports work
RUN python -c "from scrapling.fetchers import StealthyFetcher; print('StealthyFetcher OK')"

COPY . .

# Render sets PORT env var automatically
ENV PORT=3003
EXPOSE 3003

CMD ["python", "main.py"]
