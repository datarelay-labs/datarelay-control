const path = require('node:path')
const modules = process.env.CONSENT_NODE_MODULES
if (!modules) throw Error('CONSENT_NODE_MODULES must point at matching installed frontend dependencies')
const esbuild = require(path.join(modules, 'esbuild'))
esbuild.buildSync({
  entryPoints: [path.join(__dirname, 'entry.tsx')],
  outfile: process.argv[2],
  bundle: true, platform: 'browser', format: 'iife', jsx: 'automatic',
  nodePaths: [modules],
  define: { 'import.meta.env': JSON.stringify({ DEV: false, PROD: true, MODE: 'production' }),
    'process.env.NODE_ENV': '"production"' },
  logLevel: 'warning',
})
