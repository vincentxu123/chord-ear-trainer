import { existsSync, readdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';
import { VitePWA } from 'vite-plugin-pwa';

const SONG_CACHE_NAME = 'song-clips-offline-v1';

// The offline song cache must hold every Songbook and rotation MP3, plus the
// previous rotation's files until they age out after a refresh. Sizing it from
// the published libraries keeps the cap correct as either one grows.
const OFFLINE_AUDIO_FILES = ['song-clips', 'rotation-clips']
  .map((folder) => {
    const path = fileURLToPath(new URL(`./public/${folder}`, import.meta.url));
    return existsSync(path) ? readdirSync(path).filter((file) => file.endsWith('.mp3')).length : 0;
  })
  .reduce((total, count) => total + count, 0);
const SONG_CACHE_MAX_ENTRIES = Math.max(800, OFFLINE_AUDIO_FILES * 2);

export default defineConfig({
  plugins: [
    react(),
    tailwindcss(),
    VitePWA({
      registerType: 'autoUpdate',
      manifest: {
        id: './',
        name: 'Chord Ear Trainer',
        short_name: 'Chord Trainer',
        description: 'Practice chord progressions by ear with real music and piano.',
        theme_color: '#0f172a',
        background_color: '#0f172a',
        display: 'standalone',
        orientation: 'portrait',
        scope: './',
        start_url: './',
        icons: [
          {
            src: 'pwa-192x192.png',
            sizes: '192x192',
            type: 'image/png',
          },
          {
            src: 'pwa-512x512.png',
            sizes: '512x512',
            type: 'image/png',
          },
          {
            src: 'pwa-512x512.png',
            sizes: '512x512',
            type: 'image/png',
            purpose: 'maskable',
          },
        ],
      },
      workbox: {
        cleanupOutdatedCaches: true,
        globPatterns: [
          '**/*.{js,css,html,ico,png,svg}',
          'piano-samples/*.mp3',
        ],
        runtimeCaching: [
          {
            urlPattern: ({ sameOrigin, url }) =>
              sameOrigin && /\/(?:song-clips|rotation-clips)\/[^/]+\.mp3$/.test(url.pathname),
            handler: 'CacheFirst',
            options: {
              cacheName: SONG_CACHE_NAME,
              expiration: {
                maxEntries: SONG_CACHE_MAX_ENTRIES,
                maxAgeSeconds: 60 * 60 * 24 * 365,
              },
              cacheableResponse: { statuses: [200] },
            },
          },
          {
            urlPattern: ({ sameOrigin, url }) =>
              sameOrigin && /\/(?:song-clips|rotation-clips)\/manifest\.json$/.test(url.pathname),
            handler: 'NetworkFirst',
            options: {
              cacheName: 'song-library-metadata-v1',
              networkTimeoutSeconds: 4,
              cacheableResponse: { statuses: [200] },
            },
          },
        ],
      },
    }),
  ],
  test: { environment: 'node' },
});
