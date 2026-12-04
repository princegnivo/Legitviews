FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY relay.py .
RUN useradd -m -u 1000 relay && mkdir -p /data && chown relay /data
USER relay
ENV DATA_DIR=/data PORT=8787
VOLUME /data
EXPOSE 8787
CMD ["python", "relay.py"]
