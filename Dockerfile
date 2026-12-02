FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=Europe/Budapest \
    BAMOSZ_CACHE_DIR=/data/cache BAMOSZ_STATE_DIR=/data/state BAMOSZ_OUT_DIR=/data/out
WORKDIR /app
COPY pyproject.toml ./
COPY bamosz ./bamosz
RUN pip install --no-cache-dir . && useradd -r -u 10001 bamosz && mkdir -p /data && chown bamosz /data
USER bamosz
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/health',timeout=4)"
ENTRYPOINT ["bamosz"]
# Default: market-data proxy for Wealthfolio's custom provider.
# Alternative: CMD ["sync", "--loop", "--csv"] to write manual quotes instead.
CMD ["serve"]
