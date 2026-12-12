# syntax=docker/dockerfile:1
# Built by deploy/docker-compose.yml: the build context is server/, and the named context "web" is cockpit/.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DOGTRACK_DB=/data/dogtrack.db \
    DOGTRACK_WEB_DIR=/opt/dogtrack-web

# Install the package into site-packages, then drop the source copy so imports never pick up the build context.
WORKDIR /src
COPY pyproject.toml README.md ./
COPY dogtrack ./dogtrack
RUN pip install --no-cache-dir . && rm -rf /src  && useradd --system --uid 1001 dogtrack && mkdir /data && chown dogtrack /data

# The page files for the read-only LAN view: cockpit/dogtrack and cockpit/public, from the named build
# context "web" (see deploy/docker-compose.yml).
COPY --from=web dogtrack /opt/dogtrack-web/dogtrack
COPY --from=web public /opt/dogtrack-web/public
RUN chmod -R a+rX /opt/dogtrack-web

WORKDIR /data

USER dogtrack
VOLUME /data
EXPOSE 8080 8090
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/api/v1/health', timeout=3).status == 200 else 1)"
CMD ["python", "-m", "dogtrack"]
