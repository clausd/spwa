# Throwback test server — simulates a fresh Ubuntu VPS with sshd + PostgreSQL.
#
# Runs systemd as PID 1 so that `tb deploy` works identically to a real server
# (systemd units, nginx reload, etc.).
#
# Usage:
#   docker compose up -d          # start the container
#   ssh -p 2222 root@localhost    # SSH in (test key)
#   tb server setup ...           # run the real tb flow against it

FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive
ENV container=docker

# Core packages: sshd, PostgreSQL, systemd, nginx, python (for spwa app runtime)
RUN apt-get update && apt-get install -y \
    openssh-server \
    postgresql \
    postgresql-contrib \
    postgresql-client \
    nginx \
    python3 \
    python3-venv \
    python3-pip \
    sudo \
    curl \
    rsync \
    git \
    ca-certificates \
    locales \
    systemd \
    systemd-sysv \
    dbus \
    && rm -rf /var/lib/apt/lists/* \
    && locale-gen en_US.UTF-8 \
    && systemctl enable nginx

ENV LANG=en_US.UTF-8

# ── systemd cleanup: remove units that don't make sense in a container ───────
# Do this FIRST, before enabling any services.
RUN rm -f /lib/systemd/system/sockets.target.wants/*udev* ; \
    rm -f /lib/systemd/system/sockets.target.wants/*initctl* ; \
    rm -f /lib/systemd/system/anaconda.target.wants/* ; \
    rm -f /lib/systemd/system/plymouth* ; \
    rm -f /lib/systemd/system/systemd-update-utmp*

# ── SSH config ───────────────────────────────────────────────────────────────
RUN mkdir -p /run/sshd \
    && sed -i 's/#PermitRootLogin.*/PermitRootLogin prohibit-password/' /etc/ssh/sshd_config \
    && sed -i 's/#PubkeyAuthentication.*/PubkeyAuthentication yes/' /etc/ssh/sshd_config \
    && systemctl enable ssh

# Root SSH key placeholder — injected via init script
RUN mkdir -p /root/.ssh && chmod 700 /root/.ssh

# ── PostgreSQL: local trust for unix socket, md5 for TCP ─────────────────────
RUN PGVER=$(ls /etc/postgresql/) \
    && echo "local all all trust"       >  /etc/postgresql/$PGVER/main/pg_hba.conf \
    && echo "host all all 0.0.0.0/0 md5" >> /etc/postgresql/$PGVER/main/pg_hba.conf \
    && echo "host all all ::0/0 md5"    >> /etc/postgresql/$PGVER/main/pg_hba.conf \
    && systemctl enable postgresql

# ── Init script: runs once at first boot to set up SSH key + pg password ─────
COPY init-throwback.sh /usr/local/bin/init-throwback.sh
RUN chmod +x /usr/local/bin/init-throwback.sh

# PostgreSQL: bypass pg_ctlcluster (forks, confuses systemd in containers).
# Run postgres directly so systemd can track the PID.
RUN PGVER=$(ls /etc/postgresql/) \
    && printf '[Unit]\n\
Description=PostgreSQL (spwa docker-sim)\n\
After=network.target\n\
\n\
[Service]\n\
Type=simple\n\
User=postgres\n\
ExecStart=/usr/lib/postgresql/'"$PGVER"'/bin/postgres -D /var/lib/postgresql/'"$PGVER"'/main -c config_file=/etc/postgresql/'"$PGVER"'/main/postgresql.conf -c listen_addresses=0.0.0.0\n\
ExecReload=/bin/kill -HUP $MAINPID\n\
Restart=on-failure\n\
\n\
[Install]\n\
WantedBy=multi-user.target\n' > /etc/systemd/system/postgresql-throwback.service \
    && systemctl disable postgresql "postgresql@$PGVER-main" 2>/dev/null || true \
    && systemctl enable postgresql-throwback

# Create a oneshot systemd unit to run init on first boot
RUN printf '[Unit]\n\
Description=Throwback test server init\n\
After=postgresql-throwback.service\n\
\n\
[Service]\n\
Type=oneshot\n\
ExecStart=/usr/local/bin/init-throwback.sh\n\
RemainAfterExit=yes\n\
\n\
[Install]\n\
WantedBy=multi-user.target\n' > /etc/systemd/system/throwback-init.service \
    && systemctl enable throwback-init

EXPOSE 22

# systemd as PID 1
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
