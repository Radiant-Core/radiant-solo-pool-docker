# Radiant solo pool: a stratum v1 server for SHA512/256d miners and its page. Python, aiohttp only.
FROM python:3.12-alpine

LABEL org.opencontainers.image.title="Radiant Solo Pool" \
      org.opencontainers.image.source="https://github.com/Radiant-Core/radiant-solo-pool-docker" \
      org.opencontainers.image.licenses="MIT"

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 # SHA512/256 comes from OpenSSL; stop here if this Python lacks it
 && python -c "import hashlib; hashlib.new('sha512_256', b'')" \
 && install -d -o 1000 -g 1000 /data
COPY rxdpool ./rxdpool

ENV PYTHONUNBUFFERED=1 DATA_DIR=/data
USER 1000:1000
# Stratum, page
EXPOSE 54321 3000
CMD ["python", "-m", "rxdpool"]
