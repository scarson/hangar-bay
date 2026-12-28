# ABOUTME: Production web image — builds the React app and serves it with Caddy, which also
# ABOUTME: forwards /api/v1 to the backend container. Used by deploy/home/compose.yml.
FROM node:22-alpine AS build
WORKDIR /app
COPY package.json package-lock.json .npmrc ./
RUN npm ci
COPY . .
RUN npm run build

FROM caddy:2-alpine
# The stock binary carries a file capability for ports below 1024. Linux refuses to start such a
# binary in a container that has every capability dropped, and this one listens on 8080.
RUN setcap -r /usr/bin/caddy
COPY Caddyfile /etc/caddy/Caddyfile
COPY --from=build /app/dist /srv
ARG GIT_COMMIT=""
LABEL org.opencontainers.image.revision=$GIT_COMMIT
USER 1000:1000
EXPOSE 8080
