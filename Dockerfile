FROM python:3.12-slim

WORKDIR /srv/app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

ENV DRILL_DB=/data/drill.db \
    PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 5000

CMD ["python", "-m", "app.app"]
