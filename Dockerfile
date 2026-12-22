# Must match the version of both paperless instances.
ARG PAPERLESS_VERSION=2.20.9
FROM paperlessngx/paperless-ngx:${PAPERLESS_VERSION}

ARG PAPERLESS_VERSION=2.20.9
ENV STANDBY_PAPERLESS_VERSION=${PAPERLESS_VERSION}

USER root
RUN apt-get update \
    && apt-get install --yes --no-install-recommends openssh-client rsync \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -o paperless -g paperless -m 700 /state /source /source/snapshot \
    && install -d -o paperless -g paperless -m 755 /status
COPY --chmod=755 standby.py /usr/local/bin/standby

# The container only waits. Coolify or cron starts the commands.
USER paperless
HEALTHCHECK NONE
ENTRYPOINT []
CMD ["sleep", "infinity"]
