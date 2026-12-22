FROM nginxinc/nginx-unprivileged:stable-alpine
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --chmod=755 start.sh /start.sh
COPY index.html app.js style.css /usr/share/nginx/html/
ENTRYPOINT ["/start.sh"]
