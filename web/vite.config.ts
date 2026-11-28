import { defineConfig } from 'vitest/config';

export default defineConfig({
  base: './',
  build: {
    outDir: '.build-tmp',
    emptyOutDir: true,
    sourcemap: false,
    assetsInlineLimit: 0,
    modulePreload: false,
    cssCodeSplit: false,
    rollupOptions: {
      output: {
        entryFileNames: 'entry.js',
        chunkFileNames: '[name].js',
        assetFileNames: '[name][extname]',
        codeSplitting: {
          groups: [
            { name: 'vendor', test: /node_modules/, priority: 30 },
            { name: 'core', test: /\/src\/(core|state|components)\//, priority: 20 },
            ...['cinema', 'enhance', 'tasks', 'storage', 'settings'].map((group) => ({
              name: 'group-' + group,
              test: (id: string) => id.includes('/src/pages/' + group + '/'),
              priority: 10,
            })),
          ],
        },
      },
    },
  },
  server: {
    host: '127.0.0.1',
    proxy: Object.fromEntries(
      ['/api', '/health', '/preheat', '/play'].map((path) => [path, 'http://127.0.0.1:18199']),
    ),
  },
  test: {
    environment: 'happy-dom',
    setupFiles: ['./test/setup.ts'],
    restoreMocks: true,
  },
});
