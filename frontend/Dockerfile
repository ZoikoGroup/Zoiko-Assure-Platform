# Zoiko Assure frontend image (docs/docker.md): the Next.js standalone server, without npm packages it does not need.
#
# NEXT_PUBLIC_* values are compiled into the browser bundle, so they are build arguments, an image belongs to the one API
# address it was built for, and none of them may be a secret. What only the server reads (API_INTERNAL_URL,
# EVIDOX_ADMIN_*) is given to the container when it starts.
#
# Updating the base image: docs/docker.md, "Updating the base images". Both stages must use the same one.
FROM node:22-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS build
ENV NEXT_TELEMETRY_DISABLED=1
WORKDIR /app
COPY package.json package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --no-audit --no-fund
COPY . .
# One that is not given is not set at all, and the application's own default applies (frontend/.env.example).
ARG NEXT_PUBLIC_API_URL
ARG NEXT_PUBLIC_COPILOT_ENABLED
ARG NEXT_PUBLIC_HOME_HERO_IMAGE
ARG NEXT_PUBLIC_EVIDOX_ENABLED
ARG NEXT_PUBLIC_EVIDOX_API_BASE
ARG NEXT_PUBLIC_EVIDOX_NAME
ARG NEXT_PUBLIC_EVIDOX_NOTICE_VERSION
ARG NEXT_PUBLIC_EVIDOX_NOTICE_URL
ARG NEXT_PUBLIC_EVIDOX_CONTACT_URL
ARG NEXT_PUBLIC_EVIDOX_CITATION_HOSTS
ARG NEXT_PUBLIC_EVIDOX_ENV
ARG NEXT_PUBLIC_EVIDOX_COPY_APPROVED
# The API address has a default in the code (localhost). An image must not fall back to it unnoticed.
RUN if [ -z "$NEXT_PUBLIC_API_URL" ]; then echo "NEXT_PUBLIC_API_URL is required: --build-arg NEXT_PUBLIC_API_URL=<API address>/api" >&2; exit 1; fi \
 && ZA_NEXT_STANDALONE=1 npm run build \
 && rm -r .next/standalone/node_modules/typescript  # traced in for next.config.ts, which the server never reads

FROM node:22-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e
# HOSTNAME: the server listens on this address, and Docker would set it to the container's name.
ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1 HOSTNAME=0.0.0.0 PORT=5173
WORKDIR /app
COPY --from=build /app/.next/standalone ./
COPY --from=build /app/.next/static ./.next/static
COPY --from=build /app/public ./public
USER node
EXPOSE 5173
# The sign-in page needs no API, so this is about the frontend alone.
HEALTHCHECK --interval=30s --timeout=6s --start-period=60s --start-interval=2s --retries=3 \
  CMD ["node", "-e", "fetch('http://127.0.0.1:5173/login', { signal: AbortSignal.timeout(5000) }).then((r) => process.exit(r.ok ? 0 : 1), () => process.exit(1))"]
CMD ["node", "server.js"]
