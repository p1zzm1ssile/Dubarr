# Building from vanilla alpine base, as the official Python alpine image lags behind on security fixes.
# Pinned to a release so the same commit always builds the same way; Dependabot proposes newer ones.
FROM alpine:3.25

LABEL author="p1zzm1ssile"
LABEL org.opencontainers.image.source="https://github.com/p1zzm1ssile/Dubarr"
LABEL org.opencontainers.image.licenses="MIT"
LABEL org.opencontainers.image.description='Dubarr: removes audio and subtitle tracks in languages you do not want from your movies and TV, and flags files with none in your language. Works with Radarr, Sonarr, Bazarr, Jellyfin, Emby and Plex.'

WORKDIR /app

# ffprobe reads the tracks, mkvmerge (MKV) and ffmpeg (MP4) write the cleaned copy,
# mkvpropedit sets language tags in place, and ffmpeg makes the audio samples.
# Nothing is re-encoded, so no GPU is needed. numpy is for the built-in subtitle language detector.
RUN apk add --no-cache python3 py3-pip py3-numpy ffmpeg mkvtoolnix
COPY ./src/requirements.txt .
RUN pip install --no-cache-dir --break-system-packages -r /app/requirements.txt
COPY ./src .

# Settings, the web UI login, the database and logs live here. Map it to appdata to keep them.
ENV CONFIG_DIR=/config
RUN mkdir -p /config
VOLUME /config
EXPOSE 9892

HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
  CMD ["python3", "healthcheck.py"]
CMD ["python3", "main.py"]
