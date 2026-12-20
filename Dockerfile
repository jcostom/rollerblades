FROM python:3.15.3-slim-trixie

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt

COPY --chmod=755 ./rollerblades.py /app/rollerblades.py

VOLUME "/config"

# Healthy while the main loop keeps touching its heartbeat file
# (allowed age: INTERVAL + 5 minutes).
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
    CMD [ "python3", "/app/rollerblades.py", "--healthcheck" ]

ENTRYPOINT [ "python3", "-u", "/app/rollerblades.py" ]
