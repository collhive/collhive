# The Samba server the SMB example service is tested against.
# Two users, alice and bob; the share `public` is readable by both, `private`
# only by alice. Test infrastructure, not part of the service definition.
FROM debian:trixie-slim
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends samba >/dev/null \
    && rm -rf /var/lib/apt/lists/*
COPY smb.conf /etc/samba/smb.conf
COPY start.sh /start.sh
RUN chmod 755 /start.sh
ENTRYPOINT ["/start.sh"]
