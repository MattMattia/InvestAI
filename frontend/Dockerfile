# Multi-stage frontend image (L-04). Health checks are declared only in docker-compose.yml.

FROM node:22.24.0-alpine AS deps
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci

# Development server: the code arrives through a bind mount.
FROM node:22.24.0-alpine AS dev
WORKDIR /app
COPY --from=deps --chown=node:node /app/node_modules ./node_modules
USER node
EXPOSE 5173
CMD ["npm", "run", "dev", "--", "--host", "0.0.0.0", "--port", "5173"]

FROM node:22.24.0-alpine AS builder
WORKDIR /app
COPY --from=deps /app/node_modules ./node_modules
COPY . .
RUN npm run build

FROM nginxinc/nginx-unprivileged:1.27.5-alpine AS runtime
WORKDIR /app
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --chmod=0755 docker-entrypoint.d/40-wait-backend-readiness.sh /docker-entrypoint.d/
COPY --from=builder /app/dist /usr/share/nginx/html
USER 101
EXPOSE 8080
