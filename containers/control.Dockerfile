FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TAX_AGENTS_PROJECT_ROOT=/app/backend \
    TAX_AGENTS_DATA_ROOT=/app/data \
    TAX_AGENTS_PROFILES_ROOT=/app/data/profiles

WORKDIR /app
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends libc-bin=2.41-12+deb13u6 libc6=2.41-12+deb13u6 libssl3t64=3.5.10-1~deb13u1 libzstd1=1.5.7+dfsg-1+deb13u1 openssl=3.5.10-1~deb13u1 openssl-provider-legacy=3.5.10-1~deb13u1 && rm -rf /var/lib/apt/lists/*
COPY backend/requirements.lock.txt /app/backend/requirements.lock.txt
RUN printf 'pip==26.3.1 --hash=sha256:5a08f47025d7d2502ca1434017098ba9ad26ab253cbfde8065aa4accc0d22afb\n' > /tmp/pip-lock.txt && \
    python -m pip install --no-cache-dir --timeout 600 --retries 10 --no-deps --require-hashes -r /tmp/pip-lock.txt && \
    rm -f /tmp/pip-lock.txt && \
    mkdir -p /tmp/verified-wheels && \
    python -c "import hashlib, pathlib, urllib.request; items = [('https://files.pythonhosted.org/packages/5c/10/512cf2d89ed1c9bd559ad6d7c44ef79f956d0ef44cb3817977244c201332/hf_xet-1.8.2-cp38-abi3-manylinux2014_x86_64.manylinux_2_17_x86_64.whl', '37ca99065226ae1795d51108603d3b7822e2f95b6e643aa10a10ab59d0704802'), ('https://files.pythonhosted.org/packages/d3/69/2c833a049475e0a3444e94c7d0aca0aa51d166374a449b09e92ac98138de/cryptography-50.0.2-cp311-abi3-manylinux_2_34_x86_64.whl', '9dab55f57c74c3cad24c323bacbbd04be4705ba6eb0d92e920b1fc4837ed5079')]; root = pathlib.Path('/tmp/verified-wheels'); [(lambda data, path, expected: (path.write_bytes(data), None if hashlib.sha256(data).hexdigest() == expected else (_ for _ in ()).throw(SystemExit(f'SHA-256 mismatch for {path.name}'))))(urllib.request.urlopen(url, timeout=600).read(), root / url.rsplit('/', 1)[1], digest) for url, digest in items]" && \
    python -m pip install --no-cache-dir --timeout 600 --retries 10 --find-links /tmp/verified-wheels --require-hashes -r /app/backend/requirements.lock.txt && \
    rm -rf /tmp/verified-wheels

COPY backend /app/backend
COPY workflow /app/workflow
COPY data/profiles/general/profile.json /image-defaults/profile.json
COPY containers/control-entrypoint.sh /usr/local/bin/control-entrypoint
COPY scripts/smoke_community_flow.py /app/scripts/smoke_community_flow.py

RUN chmod 755 /usr/local/bin/control-entrypoint

WORKDIR /app/backend
EXPOSE 8788
CMD ["/usr/local/bin/control-entrypoint"]
