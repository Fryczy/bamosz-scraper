FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=Europe/Budapest \
    BAMOSZ_STATE_DIR=/data/state BAMOSZ_OUT_DIR=/data/out
WORKDIR /app
COPY pyproject.toml ./
COPY bamosz ./bamosz
RUN pip install --no-cache-dir . && useradd -r -u 10001 bamosz && mkdir -p /data && chown bamosz /data
USER bamosz
VOLUME /data
ENTRYPOINT ["bamosz"]
# Default: stay up and sync after each publication (17:00 Budapest, business days)
CMD ["sync", "--loop", "--csv"]
