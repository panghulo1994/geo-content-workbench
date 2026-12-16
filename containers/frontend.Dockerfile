FROM node:22-alpine3.24@sha256:91c9ef1b2636b5943e0e486488df5c36593c32c4f6c3b42cde5324ec96dc42b1 AS build

WORKDIR /app
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend ./
RUN VITE_WORKFLOW_VARIANT=community npm run build

FROM nginx:1.31.10-alpine3.24@sha256:54845972134f849c623fe5cfbedee7e1d35a5708c84a4f36bf9471a9b7aa673d AS runtime
RUN apk add --no-cache busybox=1.37.0-r32 busybox-binsh=1.37.0-r32 libcrypto3=3.5.10-r0 libexpat=2.11.0-r0 libssl3=3.5.10-r0 libxml2=2.13.9-r5 ssl_client=1.37.0-r32 zlib=1.4-r0
COPY --from=build /app/dist /usr/share/nginx/html
COPY containers/frontend.nginx.conf /etc/nginx/conf.d/default.conf

EXPOSE 5174
