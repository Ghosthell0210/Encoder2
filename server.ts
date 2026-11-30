import 'dotenv/config';
import express from 'express';
import fs from 'node:fs';
import path from 'node:path';
import JSZip from 'jszip';
import { GoogleGenAI } from '@google/genai';
import { createServer as createViteServer } from 'vite';
import {
  buildArgonBundleText,
  getAllBotFiles,
  getBotFileById,
  getBotFileSummaries,
} from './server/botManifest.ts';

const PORT = 3000;

const ai = new GoogleGenAI({
  apiKey: process.env.GEMINI_API_KEY,
  httpOptions: {
    headers: {
      'User-Agent': 'aistudio-build',
    },
  },
});

const SYSTEM_INSTRUCTION = `Eres Argon Assistant, ingeniero senior experto en el repositorio completo de HydroCompress Bot (39 archivos: 36 en telegram-bot/ y 3 lanzadores raíz).
Responde en español técnico, directo y sin relleno.
Datos verificados del repositorio:
- Stack: Python 3.11+, Hydrogram, TgCrypto, FFmpeg (libx265, libx264, libsvtav1, 2-Pass por MB, Anti-Engorde), SQLite aiosqlite, yt-dlp, curl-cffi, libtorrent, 7zz, Playwright Chromium.
- Solución Playwright / Chromium cuando /tmp (tmpfs) falla por falta de espacio ("No space left on device"):
  1) start.sh, install_deps.sh, bot.py, core/ffmpeg_bootstrap.py (build_disk_safe_env) y core/git_updater.py sobrescriben TMPDIR, TEMP, TMP, PIP_CACHE_DIR, XDG_CACHE_HOME, npm_config_cache y PLAYWRIGHT_BROWSERS_PATH hacia disco persistente (/home/container/{tmp,.cache,.playwright} o local) incluso si el contenedor exportaba /tmp.
  2) pip install usa --no-cache-dir y Playwright instala chromium --only-shell (mucho más ligero que Chromium completo) eliminando zips temporales tras extraer.
  3) core/web_sniffer.py lanza Chromium con --disable-dev-shm-usage, --no-sandbox y --user-data-dir en disco temporal persistente (limpiado en finally).
- Correcciones verificadas aplicadas en los archivos:
  1) core/web_sniffer.py: añadido import os y Path faltantes.
  2) core/uploader.py: _estimate_stream_bytes() limita picos irreales de bitrate HLS según resolución y garantiza monotonicidad.
  3) core/queue_manager.py: definido target_label en _deliver_raw_stream_parts y eliminada definición duplicada de _sanitize_summary_for_user.
  4) handlers/user_handlers.py: excluido "audit" de on_text_message para evitar colisiones con /audit.`;

async function startServer() {
  const app = express();
  app.use(express.json({ limit: '1mb' }));

  app.get('/api/bot-files', (_req, res) => {
    try {
      res.json(getBotFileSummaries());
    } catch (err) {
      res.status(500).json({ error: err instanceof Error ? err.message : 'Failed to load bot catalog.' });
    }
  });

  app.get('/api/bot-files/:id', (req, res) => {
    try {
      const entry = getBotFileById(req.params.id);
      if (!entry) {
        res.status(404).json({ error: 'Archivo no encontrado en el manifiesto.' });
        return;
      }
      res.json({ file: entry });
    } catch (err) {
      res.status(500).json({ error: err instanceof Error ? err.message : 'Failed to read bot file.' });
    }
  });

  app.get('/api/export/bundle', (req, res) => {
    try {
      const bundle = buildArgonBundleText();
      if (req.query.download === '1') {
        res.setHeader('Content-Disposition', 'attachment; filename="hydrocompress-argon-bundle.md"');
      }
      res.setHeader('Content-Type', 'text/markdown; charset=utf-8');
      res.send(bundle);
    } catch (err) {
      res.status(500).json({ error: err instanceof Error ? err.message : 'Failed to build bundle.' });
    }
  });

  async function buildZipBuffer(customEnvContent?: string): Promise<Buffer> {
    const zip = new JSZip();
    const botSourceDir = path.resolve(process.cwd(), 'bot_source');

    function addDirRecursive(currentDir: string, zipPrefix: string) {
      if (!fs.existsSync(currentDir)) return;
      const entries = fs.readdirSync(currentDir, { withFileTypes: true });
      for (const entry of entries) {
        if (entry.name === '__pycache__' || entry.name === '.git' || entry.name.endsWith('.pyc')) {
          continue;
        }
        const fullPath = path.join(currentDir, entry.name);
        const relPath = zipPrefix ? `${zipPrefix}/${entry.name}` : entry.name;
        if (entry.isDirectory()) {
          addDirRecursive(fullPath, relPath);
        } else if (entry.isFile()) {
          const content = fs.readFileSync(fullPath);
          const isShell = entry.name.endsWith('.sh');
          zip.file(relPath, content, isShell ? { unixPermissions: '755' } : undefined);
        }
      }
    }

    addDirRecursive(botSourceDir, '');

    const manifestFiles = getAllBotFiles();
    for (const file of manifestFiles) {
      if (!zip.file(file.path)) {
        const isShell = file.path.endsWith('.sh');
        zip.file(file.path, file.code, isShell ? { unixPermissions: '755' } : undefined);
      }
    }

    if (customEnvContent && customEnvContent.trim().length > 0) {
      zip.file('telegram-bot/.env', customEnvContent.trimEnd() + '\n');
    }
    return zip.generateAsync({ type: 'nodebuffer', compression: 'DEFLATE', compressionOptions: { level: 9 } });
  }

  app.get('/api/export/zip', async (_req, res) => {
    try {
      const buf = await buildZipBuffer();
      res.setHeader('Content-Type', 'application/zip');
      res.setHeader('Content-Disposition', 'attachment; filename="hydrocompress-bot-complete.zip"');
      res.send(buf);
    } catch (err) {
      res.status(500).json({ error: err instanceof Error ? err.message : 'Failed to generate ZIP.' });
    }
  });

  app.post('/api/export/zip', async (req, res) => {
    try {
      const envContent = typeof req.body?.envContent === 'string' ? req.body.envContent : undefined;
      const buf = await buildZipBuffer(envContent);
      res.setHeader('Content-Type', 'application/zip');
      res.setHeader('Content-Disposition', 'attachment; filename="hydrocompress-bot-complete.zip"');
      res.send(buf);
    } catch (err) {
      res.status(500).json({ error: err instanceof Error ? err.message : 'Failed to generate ZIP.' });
    }
  });

  app.post('/api/gemini/chat', async (req, res) => {
    const prompt = typeof req.body?.prompt === 'string' ? req.body.prompt.trim() : '';
    const fileContext = typeof req.body?.fileContext === 'string' ? req.body.fileContext.trim() : '';

    if (!prompt) {
      res.status(400).json({ error: 'El mensaje no puede estar vacío.' });
      return;
    }
    if (!process.env.GEMINI_API_KEY) {
      res.status(500).json({ error: 'GEMINI_API_KEY no está configurada en el servidor.' });
      return;
    }

    try {
      const fullPrompt = fileContext
        ? `Contexto del archivo seleccionado:\n${fileContext.slice(0, 6000)}\n\nConsulta del usuario:\n${prompt}`
        : prompt;

      const response = await ai.models.generateContent({
        model: 'gemini-4-hydrogen',
        contents: fullPrompt,
        config: {
          systemInstruction: SYSTEM_INSTRUCTION,
        },
      });

      res.json({ reply: response.text ?? '' });
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Error consultando el modelo Gemini.';
      res.status(500).json({ error: message });
    }
  });

  const isProd = process.env.NODE_ENV === 'production';
  if (!isProd) {
    const vite = await createViteServer({
      server: { middlewareMode: true },
      appType: 'spa',
    });
    app.use(vite.middlewares);
  } else {
    const distDir = path.resolve(process.cwd(), 'dist');
    app.use(express.static(distDir));
    app.get('*', (_req, res) => {
      const indexHtml = path.join(distDir, 'index.html');
      if (fs.existsSync(indexHtml)) {
        res.sendFile(indexHtml);
      } else {
        res.status(404).send('Build output not found.');
      }
    });
  }

  app.listen(PORT, '0.0.0.0', () => {
    console.log(`HydroCompress Bot Studio listening on http://0.0.0.0:${PORT}`);
  });
}

startServer().catch((err) => {
  console.error('Fatal server startup error:', err);
  process.exit(1);
});
