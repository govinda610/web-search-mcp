# Linux parity test: a fresh Ubuntu 24.04 (arm64, like the Oracle A1 box) set up only by deploy/linux/install.sh.
FROM ubuntu:24.04
RUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq sudo curl ca-certificates openssl >/dev/null \
 && echo "ubuntu ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/ubuntu
COPY --chown=ubuntu:ubuntu repo /home/ubuntu/web-search-mcp
USER ubuntu
WORKDIR /home/ubuntu/web-search-mcp
ENV PATH=/home/ubuntu/.local/bin:$PATH
RUN deploy/linux/install.sh --no-docker --no-systemd
