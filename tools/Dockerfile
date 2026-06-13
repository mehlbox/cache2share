# Minimal image for the remote preview worker (preview_worker.py).
# Only needs Pillow (pinned to match the app, so JPEGs are byte-identical) + requests.
# imageproc.py / config.py are read from the repo bind-mount at /app at runtime.
FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

ENTRYPOINT ["python3", "tools/preview_worker.py"]
