FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends libc-bin=2.41-12+deb13u6 libc6=2.41-12+deb13u6 libssl3t64=3.5.10-1~deb13u1 libzstd1=1.5.7+dfsg-1+deb13u1 openssl=3.5.10-1~deb13u1 openssl-provider-legacy=3.5.10-1~deb13u1 && rm -rf /var/lib/apt/lists/*
COPY geo-engine/requirements.lock.txt /app/requirements.lock.txt
RUN printf 'pip==26.3.1 --hash=sha256:5a08f47025d7d2502ca1434017098ba9ad26ab253cbfde8065aa4accc0d22afb\n' > /tmp/pip-lock.txt && \
    python -m pip install --no-cache-dir --timeout 600 --retries 10 --no-deps --require-hashes -r /tmp/pip-lock.txt && \
    rm -f /tmp/pip-lock.txt && \
    python -m pip install --no-cache-dir --timeout 600 --retries 10 --require-hashes -r /app/requirements.lock.txt
COPY geo-engine/app /app/app
COPY backend/tax_agents/evidence_relocation.py /app/tax_agents/evidence_relocation.py

WORKDIR /data
EXPOSE 8013
