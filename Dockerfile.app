# APPLICATION do Dokploy: Nginx (frontend) + FastAPI (app.py) no mesmo container.
# Nginx escuta na 80 (dominio) e encaminha /api/ para o uvicorn em 127.0.0.1:8000.
FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=America/Sao_Paulo
RUN apt-get update && apt-get install -y --no-install-recommends nginx tzdata \
    && rm -rf /var/lib/apt/lists/* /etc/nginx/sites-enabled/default /etc/nginx/conf.d/default.conf
WORKDIR /app
COPY api/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY api/app.py .
COPY api/charlie.py .
COPY api/charlie_learning.py .
COPY api/salesforce.py .
COPY api/templates/ ./templates/
COPY frontend/ /usr/share/nginx/html/
COPY frontend/nginx.app.conf /etc/nginx/conf.d/default.conf
COPY start.sh /start.sh
RUN sed -i 's/\r$//' /start.sh && chmod +x /start.sh && mkdir -p /data
EXPOSE 80 8000
CMD ["/start.sh"]
