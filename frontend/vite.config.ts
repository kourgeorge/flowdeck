import { createLogger, defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'
import { execSync } from 'node:child_process'

// Commit of this build; 'unknown' when git is unavailable (e.g. Docker context).
const appCommit = (() => {
  if (process.env.FLOWDECK_COMMIT) return process.env.FLOWDECK_COMMIT.slice(0, 7)
  try {
    return execSync('git rev-parse --short=7 HEAD', { stdio: ['ignore', 'pipe', 'ignore'], timeout: 3000 }).toString().trim() || 'unknown'
  } catch {
    return 'unknown'
  }
})()

// https://vitejs.dev/config/
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, '.', '')
  const proxyTarget = env.VITE_DEV_PROXY_TARGET || 'http://127.0.0.1:8002'
  const wsTarget = env.VITE_DEV_WS_TARGET || proxyTarget.replace(/^http/, 'ws')
  const baseLogger = createLogger()

  const withTimestamp = (msg: string): string => {
    return `[${new Date().toISOString()}] ${msg}`
  }

  const logger = {
    ...baseLogger,
    info(msg: string, options?: { clear?: boolean; timestamp?: boolean }) {
      baseLogger.info(withTimestamp(msg), options)
    },
    warn(msg: string, options?: { clear?: boolean; timestamp?: boolean }) {
      baseLogger.warn(withTimestamp(msg), options)
    },
    warnOnce(msg: string, options?: { clear?: boolean; timestamp?: boolean }) {
      baseLogger.warnOnce(withTimestamp(msg), options)
    },
    error(msg: string, options?: { error?: Error | null }) {
      baseLogger.error(withTimestamp(msg), options)
    },
  }

  return {
    plugins: [react()],
    define: {
      __APP_COMMIT__: JSON.stringify(appCommit),
      __APP_BUILD_TIME__: JSON.stringify(new Date().toISOString()),
    },
    customLogger: logger,
    build: {
      // Read by scripts/prerender.mjs to find each prerendered route's JS
      // chunk for <link rel="modulepreload"> injection.
      manifest: true,
    },
    server: {
      port: 3003,
      host: true,
      proxy: {
        // Regex-anchored so it matches only /api and /api/*, not the frontend's
        // /api-docs route (a plain "/api" key is a prefix match and would swallow it).
        '^/api(/|$)': {
          target: proxyTarget,
          changeOrigin: true,
          secure: false,
          configure: (proxy, _options) => {
            proxy.on('error', (err, _req, _res) => {
              logger.error(`[proxy] error: ${err.message}`, { error: err })
            })
            proxy.on('proxyReq', (proxyReq, req, _res) => {
              logger.info(`[proxy] ${req.method} ${req.url} -> ${proxyReq.path}`)
            })
          },
        },
        '/ws': {
          target: wsTarget,
          ws: true,
          changeOrigin: true,
        },
      },
    },
    preview: {
      port: 4173,
      strictPort: true,
      host: true,
      allowedHosts: true,
    },
  }
})
