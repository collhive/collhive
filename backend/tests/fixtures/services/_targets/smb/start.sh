#!/bin/sh
set -e
mkdir -p /srv/public /srv/private /var/log/samba
echo "quarterly figures for everyone" > /srv/public/figures.txt
mkdir -p /srv/public/reports
echo "report one" > /srv/public/reports/one.txt
echo "alice only" > /srv/private/secret.txt
chmod -R a+rX /srv/public
for u in alice bob; do
  useradd -M -s /usr/sbin/nologin "$u"
  printf '%s-pw\n%s-pw\n' "$u" "$u" | smbpasswd -s -a "$u" >/dev/null
done
chown -R alice /srv/private && chmod 700 /srv/private
exec smbd -F --no-process-group
