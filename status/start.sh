#!/bin/sh
# Without a login the page stays off, so it can never be open by accident.
set -eu
STATUS_PASSWORD=${STATUS_PASSWORD:-${GENERATED_PASSWORD:-}}
if [ -z "${STATUS_USER:-}" ] || [ -z "${STATUS_PASSWORD:-}" ]; then
    echo "Status page is off. Set STATUS_USER and STATUS_PASSWORD to turn it on."
    exec sleep infinity
fi
umask 077
case "$STATUS_USER" in *:*) echo "STATUS_USER must not contain a colon."; exit 1 ;; esac
hash=$(printf '%s\n' "$STATUS_PASSWORD" | mkpasswd -m sha512 -P 0)
printf '%s:%s\n' "$STATUS_USER" "$hash" > /tmp/htpasswd
unset STATUS_USER STATUS_PASSWORD GENERATED_PASSWORD
exec nginx -g 'daemon off;'
