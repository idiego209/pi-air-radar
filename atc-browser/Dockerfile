FROM debian:trixie-slim

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    dbus-x11 \
    firefox-esr \
    fonts-dejavu-core \
    libasound2t64 \
    libpulse0 \
    novnc \
    openbox \
    procps \
    pulseaudio \
    pulseaudio-utils \
    python3 \
    websockify \
    wmctrl \
    x11vnc \
    xvfb \
  && rm -rf /var/lib/apt/lists/* \
  && groupadd -g 1000 atc \
  && useradd -m -u 1000 -g 1000 -G audio,video -s /bin/bash atc \
  && mkdir -p /app /home/atc/.config/openbox /home/atc/.config/pulse /home/atc/profiles/twr /home/atc/profiles/app \
  && chown -R atc:atc /app /home/atc

COPY --chown=atc:atc openbox-rc.xml /home/atc/.config/openbox/rc.xml
COPY --chown=atc:atc tap.py /app/tap.py
COPY --chown=atc:atc entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/tap.py /app/entrypoint.sh

USER atc
WORKDIR /home/atc

EXPOSE 6080

ENTRYPOINT ["/app/entrypoint.sh"]
