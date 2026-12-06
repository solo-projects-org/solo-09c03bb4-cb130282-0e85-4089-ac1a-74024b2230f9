FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1
WORKDIR /srv/app

COPY app/requirements.txt /srv/app/app/requirements.txt
RUN pip install --no-cache-dir -r /srv/app/app/requirements.txt

COPY app/ /srv/app/app/

ENV DB_PATH=/data/nutrition.db
EXPOSE 8000
VOLUME ["/data"]

CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "2", "--threads", "8", \
     "--access-logfile", "-", "app.web:create_app()"]
