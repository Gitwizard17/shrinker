# Shrinker - re-encodes big movies and TV episodes to HEVC overnight.
# ffmpeg does the encoding (NVIDIA NVENC when the GPU is passed in, otherwise x265 on the CPU).
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tini tzdata \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY shrinker.py engine.py /app/

# /data holds the queue, settings and scan cache; writable by any user so a plain Docker volume works
RUN mkdir -p /data && chmod 777 /data

ENV SHRINKER_HOST=0.0.0.0 \
    SHRINKER_PORT=8766 \
    SHRINKER_OUT=/data \
    PYTHONUNBUFFERED=1
VOLUME ["/data"]
EXPOSE 8766

ENTRYPOINT ["tini", "--", "python", "/app/shrinker.py"]
# Folders with your videos (inside the container). Override in compose with `command:`.
CMD ["/media"]
