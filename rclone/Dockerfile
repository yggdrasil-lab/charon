FROM rclone/rclone:latest

RUN apk add --no-cache ca-certificates python3 && \
    mkdir -p /usr/local/lib/charon

ENV PYTHONPATH=/usr/local/lib/charon \
    PYTHONDONTWRITEBYTECODE=1

COPY charon_runtime /usr/local/lib/charon/charon_runtime
COPY rclone/entrypoint.sh /entrypoint.sh
COPY rclone/archive-job.sh /archive-job.sh
RUN chmod -R a+rX /usr/local/lib/charon && \
    chmod +x /entrypoint.sh /archive-job.sh
