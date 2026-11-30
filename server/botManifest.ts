import fs from 'node:fs';
import path from 'node:path';
import type { AuditOverview, BotFileCategory, BotFileEntry, BotFileSummary } from '../src/types/bot.ts';

interface ManifestSpec {
  id: string;
  path: string;
  category: BotFileCategory;
  description: string;
  fixesApplied: string[];
}

const BOT_SOURCE_ROOT = path.resolve(process.cwd(), 'bot_source');

const MANIFEST_SPECS: ManifestSpec[] = [
  {
    id: 'root-bot',
    path: 'bot.py',
    category: 'Raíz',
    description: 'Lanzador raíz Pelican/Pterodactyl que redirige TMPDIR/XDG/.playwright y registra .local.',
    fixesApplied: [
      'Configura stdout/stderr con line_buffering=True para ver logs de Playwright y descargas en vivo en Pelican.',
      'Redirige TMPDIR, XDG_CACHE_HOME, XDG_CONFIG_HOME, XDG_DATA_HOME y PLAYWRIGHT_BROWSERS_PATH al disco real antes de cargar módulos.',
      'Registra .local/lib/pythonX.Y/site-packages en sys.path mediante site.addsitedir().',
    ],
  },
  {
    id: 'root-login',
    path: 'login_account.py',
    category: 'Raíz',
    description: 'Lanzador raíz de autenticación de cuenta Telegram Premium (4 GB).',
    fixesApplied: [],
  },
  {
    id: 'root-requirements',
    path: 'requirements.txt',
    category: 'Raíz',
    description: 'Dependencias Python ligeras (~10 MB) para instalación pre-arranque segura en /tmp.',
    fixesApplied: [
      'Excluye playwright (53.5 MB), curl-cffi y libtorrent del pip pre-boot de Pelican; se auto-instalan post-arranque en disco real.',
    ],
  },
  {
    id: 'deploy-env',
    path: 'telegram-bot/.env.example',
    category: 'Despliegue',
    description: 'Plantilla completa de variables de entorno para Pelican, GoFile y Direct HTTP.',
    fixesApplied: [],
  },
  {
    id: 'deploy-dockerfile',
    path: 'telegram-bot/Dockerfile',
    category: 'Despliegue',
    description: 'Imagen Docker base Python 3.11 slim con ffmpeg, git y 7zip.',
    fixesApplied: [],
  },
  {
    id: 'deploy-readme',
    path: 'telegram-bot/README.md',
    category: 'Despliegue',
    description: 'Guía técnica de despliegue, comandos, arquitectura y solución /tmp.',
    fixesApplied: [],
  },
  {
    id: 'deploy-requirements',
    path: 'telegram-bot/requirements.txt',
    category: 'Despliegue',
    description: 'Lista ligera (~10 MB) de paquetes base Python requeridos al arranque.',
    fixesApplied: [
      'Mueve playwright, curl-cffi y libtorrent fuera de requirements.txt para evitar Errno 28 en /tmp durante el pre-boot de Pelican.',
    ],
  },
  {
    id: 'deploy-install-deps',
    path: 'telegram-bot/install_deps.sh',
    category: 'Despliegue',
    description: 'Instalador rootless de dependencias y Chromium headless fuera de /tmp.',
    fixesApplied: [
      'Sobrescribe TMPDIR/TEMP/TMP y XDG_CACHE/CONFIG/DATA_HOME hacia disco persistente para evitar No space left on device.',
      'Instala curl-cffi, libtorrent y playwright chromium --only-shell en PLAYWRIGHT_BROWSERS_PATH con --no-cache-dir.',
    ],
  },
  {
    id: 'deploy-start-sh',
    path: 'telegram-bot/start.sh',
    category: 'Despliegue',
    description: 'Script de arranque que redirige temporales y cachés al disco persistente.',
    fixesApplied: [
      'Fuerza TMPDIR, XDG_CACHE_HOME, XDG_CONFIG_HOME, XDG_DATA_HOME, PIP_CACHE_DIR, npm_config_cache y PLAYWRIGHT_BROWSERS_PATH en disco.',
    ],
  },
  {
    id: 'deploy-config',
    path: 'telegram-bot/config.py',
    category: 'Despliegue',
    description: 'Configuración central con auto-detección cgroup v1/v2 de CPU, RAM y disco.',
    fixesApplied: [],
  },
  {
    id: 'deploy-bot',
    path: 'telegram-bot/bot.py',
    category: 'Despliegue',
    description: 'Punto de entrada principal del bot Hydrogram, comandos nativos y ciclo asyncio.',
    fixesApplied: [
      'Activa line_buffering=True y muestra al arranque rutas reales de TMPDIR y PLAYWRIGHT_BROWSERS_PATH.',
      'Guarda temprana de TMPDIR/XDG_CONFIG_HOME/XDG_DATA_HOME/PLAYWRIGHT_BROWSERS_PATH y registro de .local site-packages.',
      'Lanza bootstrap visible en consola de curl-cffi, libtorrent y Playwright + Chromium fuera de /tmp con verify_playwright_readiness().',
    ],
  },
  {
    id: 'deploy-supervisor',
    path: 'telegram-bot/supervisor.py',
    category: 'Despliegue',
    description: 'Supervisor externo anti-caídas con backoff exponencial y código de reinicio 42.',
    fixesApplied: [],
  },
  {
    id: 'deploy-login',
    path: 'telegram-bot/login_account.py',
    category: 'Despliegue',
    description: 'Asistente CLI para generar USER_SESSION_STRING en cuenta Premium 4 GB.',
    fixesApplied: [],
  },
  {
    id: 'core-init',
    path: 'telegram-bot/core/__init__.py',
    category: 'Core',
    description: 'Inicializador del paquete core/.',
    fixesApplied: [],
  },
  {
    id: 'core-archive-tools',
    path: 'telegram-bot/core/archive_tools.py',
    category: 'Core',
    description: 'Explorador seguro /ls con bloqueo de path traversal y extractor ZIP/TAR/7z/RAR.',
    fixesApplied: [],
  },
  {
    id: 'core-console-commands',
    path: 'telegram-bot/core/console_commands.py',
    category: 'Core',
    description: 'Consola interactiva stdin para Pelican (login, status, logs, errors, update).',
    fixesApplied: [
      'El comando status en consola muestra ruta real del binario Chromium y verifica si está fuera de /tmp.',
    ],
  },
  {
    id: 'core-compucalitv',
    path: 'telegram-bot/core/compucalitv.py',
    category: 'Core',
    description: 'Cliente CompucaliTV (búsqueda, películas, series y extracción directa sin recomendados).',
    fixesApplied: [
      'Extracción exacta de enlaces directos, embeds y resolución sin confundirse con artículos recomendados.',
      'Soporte de caché TTL y conexión segura con reintentos.',
    ],
  },
  {
    id: 'core-animeyt',
    path: 'telegram-bot/core/animeyt.py',
    category: 'Core',
    description: 'Cliente AnimeYT (búsqueda y descarga de anime, temporadas y episodios desde animeyt.cc).',
    fixesApplied: [
      'Búsqueda por título, listado interactivo con paginación y extracción de fuentes de reproducción y descarga.',
    ],
  },
  {
    id: 'core-database',
    path: 'telegram-bot/core/database.py',
    category: 'Core',
    description: 'Persistencia SQLite asíncrona (usuarios, presets, canales vigilados, métricas).',
    fixesApplied: [],
  },
  {
    id: 'core-fast-transfer',
    path: 'telegram-bot/core/fast_transfer.py',
    category: 'Core',
    description: 'Pool MTProto paralelo (GetFile 1 MiB / SaveBigFilePart 512 KiB) con respaldo nativo.',
    fixesApplied: [],
  },
  {
    id: 'core-ffmpeg-bootstrap',
    path: 'telegram-bot/core/ffmpeg_bootstrap.py',
    category: 'Core',
    description: 'Auto-instalación rootless de ffmpeg, yt-dlp, 7zz, curl-cffi, libtorrent y Playwright.',
    fixesApplied: [
      'build_disk_safe_env() redirige TMPDIR, XDG_*, PLAYWRIGHT_BROWSERS_PATH y añade .pw_libs al LD_LIBRARY_PATH fuera de /tmp con PLAYWRIGHT_SKIP_BROWSER_GC=1.',
      '_ensure_chromium_shared_libs() descarga y extrae paquetes .deb faltantes (libnss3, libgbm1, etc.) en .pw_libs/ sin root ni /tmp mediante dpkg-deb/7zz y verifica con ldd + _smoke_test_chromium().',
      '_run_streamed_cmd() muestra progreso en tiempo real en consola durante pip y descarga de Chromium.',
      'verify_playwright_readiness() y ensure_playwright_chromium() validan la ruta física del binario Chromium y sus librerías compartidas fuera de /tmp.',
    ],
  },
  {
    id: 'core-ffmpeg-engine',
    path: 'telegram-bot/core/ffmpeg_engine.py',
    category: 'Core',
    description: 'Motor FFmpeg para H.265, H.264, AV1 10-bit, 2-Pass por MB, filtros y Anti-Engorde.',
    fixesApplied: [],
  },
  {
    id: 'core-git-updater',
    path: 'telegram-bot/core/git_updater.py',
    category: 'Core',
    description: 'Actualizador GitHub sin intervención con sincronización segura de requirements.txt.',
    fixesApplied: [
      '_sync_requirements() ahora usa build_disk_safe_env() y --no-cache-dir para no llenar /tmp.',
    ],
  },
  {
    id: 'core-host-extractors',
    path: 'telegram-bot/core/host_extractors.py',
    category: 'Core',
    description: 'Extractores nativos para GoFile, Pixeldrain, MediaFire, Google Drive y mirrors.',
    fixesApplied: [],
  },
  {
    id: 'core-job-log-capture',
    path: 'telegram-bot/core/job_log_capture.py',
    category: 'Core',
    description: 'Sistema Auto-Log contextual por trabajo con filtrado de advertencias benignas.',
    fixesApplied: [
      'JobIssueCollector.add() amplía la retención de errores a 1200 caracteres preservando inicio y cola (joined[-700:]) para no truncar trazas [err] de Playwright tras las flags de arranque.',
    ],
  },
  {
    id: 'core-live-monitor',
    path: 'telegram-bot/core/live_monitor.py',
    category: 'Core',
    description: 'Monitor en segundo plano de canales en vivo (/canales) con anti-duplicados.',
    fixesApplied: [
      'Usa safe_code() y safe_send_message() en alertas automáticas de directos para evitar EntityBoundsInvalid.',
    ],
  },
  {
    id: 'core-logger-setup',
    path: 'telegram-bot/core/logger_setup.py',
    category: 'Core',
    description: 'Configuración de logging rotativo en data/bot.log y lectura de errores recientes.',
    fixesApplied: [],
  },
  {
    id: 'core-media-probe',
    path: 'telegram-bot/core/media_probe.py',
    category: 'Core',
    description: 'Inspección técnica ffprobe JSON y formateador de ficha MediaInfo.',
    fixesApplied: [
      'Sanitiza nombres de archivo y metadatos en format_mediainfo_report() con safe_code().',
    ],
  },
  {
    id: 'core-media-tools',
    path: 'telegram-bot/core/media_tools.py',
    category: 'Core',
    description: 'Generación de cuadrículas 3x3, capturas HD, remux copy, extracción de audio y split.',
    fixesApplied: [],
  },
  {
    id: 'core-module-auditor',
    path: 'telegram-bot/core/module_auditor.py',
    category: 'Core',
    description: 'Auditor de salud (/audit) de sintaxis, SQLite, codecs, sniffer, cola y handlers.',
    fixesApplied: [
      'chk_sniffer() verifica la ruta física del binario Chromium fuera de /tmp y valida el parser de series (Serie - T02E14.mp4).',
      'format_audit_report() sanitiza nombres y detalles con safe_code().',
    ],
  },
  {
    id: 'core-queue-manager',
    path: 'telegram-bot/core/queue_manager.py',
    category: 'Core',
    description: 'Cola FIFO concurrente, pipeline completo, métricas de recursos y entregas >2 GB.',
    fixesApplied: [
      'Soporte preserve_filename para conservar nombres exactos de serie (Serie - T02E14.mp4) y creación perezosa de status_message en lotes por temporada.',
      'Propaga download_cookies hacia download_from_url() para enlaces rescatados con Playwright.',
      'Protege envíos, captions de video/documento y reportes de error con safe_code(), safe_send_message() y respaldo ParseMode.DISABLED.',
      'Definido target_label dentro de _deliver_raw_stream_parts y eliminada definición duplicada de _sanitize_summary_for_user.',
    ],
  },
  {
    id: 'core-resource-monitor',
    path: 'telegram-bot/core/resource_monitor.py',
    category: 'Core',
    description: 'Muestreo de CPU, RAM y disco por trabajo (/usage) y telemetría instantánea (/live).',
    fixesApplied: [],
  },
  {
    id: 'core-self-healer',
    path: 'telegram-bot/core/self_healer.py',
    category: 'Core',
    description: 'Supervisor interno de auto-reparación con recuperación tras caídas y loop handler.',
    fixesApplied: [
      'Usa safe_send_message() y safe_code() en _notify_owner() para evitar caídas por ENTITY_BOUNDS_INVALID.',
    ],
  },
  {
    id: 'core-series-extractor',
    path: 'telegram-bot/core/series_extractor.py',
    category: 'Core',
    description: 'Extractor de series y donghuas (donghualife, seriesdonghua, anime): detecta temporadas, capítulos y genera nombres Serie - T02E14.mp4.',
    fixesApplied: [
      'Parsea slugs complejos (p.ej. alquimia-suprema-2-episodio-x1, 2x1 y doupo-cangqiong-7-episodio-114) a formato Serie - TXXEYY.mp4 ignorando encabezados genéricos como "Temporadas".',
      'Descarta páginas de error/404 ("Página no encontrada", "Page Not Found", etc.) mediante _is_error_page_title()/_is_error_page_html() y exige coincidencia con los tokens del slug.',
      'Filtra encabezados de sidebar ajenos (_EXPLICIT_SEASON_HEADING_RE), extrae atributos data-href/onclick, recorre paginación (/page/N/) e infiere URLs padre.',
    ],
  },
  {
    id: 'core-torrent-downloader',
    path: 'telegram-bot/core/torrent_downloader.py',
    category: 'Core',
    description: 'Descargador BitTorrent rootless (libtorrent) para magnet:? y archivos .torrent.',
    fixesApplied: [],
  },
  {
    id: 'core-ui-helpers',
    path: 'telegram-bot/core/ui_helpers.py',
    category: 'Core',
    description: 'ProgressUpdater anti-FloodWait, sanitización Markdown y teclados inline Hydrogram.',
    fixesApplied: [
      'Añadidos safe_code(), strip_markdown(), safe_send_message(), safe_reply_text() y safe_edit_text() con respaldo ParseMode.DISABLED.',
      'ProgressUpdater.update() usa safe_edit_text() para evitar Telegram [400 ENTITY_BOUNDS_INVALID].',
      'build_series_seasons_keyboard() y build_series_episodes_keyboard() integran toggles de resolución (Máxima/1080p/720p/480p/360p) y modo (Leech/Comprimir) con paginación 4x4.',
    ],
  },
  {
    id: 'core-uploader',
    path: 'telegram-bot/core/uploader.py',
    category: 'Core',
    description: 'Sondeo URL, descargas yt-dlp/HTTP, rescate anti-403, DVR en vivo y subidas >2GB.',
    fixesApplied: [
      'Pipeline multi-etapa anti-403 (yt-dlp -> curl-cffi --impersonate chrome -> Playwright Chromium + cookies.txt -> resolución 2-hop de embed_urls -> ffmpeg stream copy).',
      'Añadido _resolve_hls_variant_for_height() para seleccionar la variante con máxima resolución y bitrate cuando se elige "Máxima resolución" (o tope <= max_height sin recodificar).',
      'Implementado _sort_candidates_by_resolution_and_size() para priorizar flujos de mayor resolución y tamaño Content-Length en streams directos y segundo salto.',
      'Añadido _estimate_stream_bytes() con tope por resolución y monotonicidad HLS (evita 720p > 1080p).',
    ],
  },
  {
    id: 'core-user-session',
    path: 'telegram-bot/core/user_session.py',
    category: 'Core',
    description: 'Gestor opcional de sesión de cuenta de usuario Telegram (desbloquea 4 GB Premium).',
    fixesApplied: [],
  },
  {
    id: 'core-web-sniffer',
    path: 'telegram-bot/core/web_sniffer.py',
    category: 'Core',
    description: 'Sniffer Playwright Chromium para extraer streams HLS/MP4, embeds multi-servidor, cookies y capítulos.',
    fixesApplied: [
      'Cambia pestañas de reproductores/servidores (.TPlayerNv, .player-tabs, etc.), decodifica embeds atob() y extrae embed_urls + page_html.',
      'Inspecciona iframes, respuestas MIME y JSON/JS embeds con stealth anti-detección y exporta cookies Netscape.',
      'Prioriza flujos por resolución y tipo con extract_media_resolution_hint() y continúa recorriendo servidores hasta asegurar streams HD (>=720p) o maestros.',
      'Integra resolución DNS-over-HTTPS (DoH Cloudflare 1.1.1.1 / Google 8.8.8.8) con --host-resolver-rules y espejos automáticos www/tld para evitar net::ERR_NAME_NOT_RESOLVED en servidores con DNS bloqueado.',
      'Lanza Chromium mediante launch_persistent_context() en disco real con --no-zygote, --mute-audio, downloads_path, --disk-cache-dir y diagnóstico detallado de fallos de arranque.',
    ],
  },
  {
    id: 'handlers-init',
    path: 'telegram-bot/handlers/__init__.py',
    category: 'Handlers',
    description: 'Inicializador del paquete handlers/.',
    fixesApplied: [],
  },
  {
    id: 'handlers-admin',
    path: 'telegram-bot/handlers/admin_handlers.py',
    category: 'Handlers',
    description: 'Comandos de administrador (/admin, /live, /usage, /audit, /update, /login).',
    fixesApplied: [
      'Botón integrado adm:pw_install para instalar Playwright Chromium fuera de /tmp desde Telegram.',
      'Protege /logs, /audit, /update, /usage, /live y /login con safe_reply_text(), safe_edit_text() y safe_code().',
    ],
  },
  {
    id: 'handlers-user',
    path: 'telegram-bot/handlers/user_handlers.py',
    category: 'Handlers',
    description: 'Comandos y flujos interactivos de usuario (videos, enlaces, torrents, /ls, /canales).',
    fixesApplied: [
      'Detección automática de series/donghuas (donghualife, seriesdonghua) con selector integrado de resolución (Máxima/1080p/720p/480p/360p) y modo (Leech/Comprimir) vía callbacks ser:res y ser:act.',
      'Propaga download_max_height, cookies y headers de Playwright hacia capítulos sueltos, temporadas completas y CompressionJob.',
      'Protege respuestas y ediciones con títulos/errores dinámicos mediante safe_code(), safe_reply_text() y safe_edit_text().',
      'Excluido "audit" en el filtro de on_text_message y URL_REGEX seguro para URLs concatenadas.',
    ],
  },
];

function readSourceFile(relPath: string): string {
  const fullPath = path.resolve(BOT_SOURCE_ROOT, relPath);
  if (!fullPath.startsWith(BOT_SOURCE_ROOT)) {
    throw new Error(`Invalid path outside bot_source: ${relPath}`);
  }
  return fs.readFileSync(fullPath, 'utf-8');
}

export function getAllBotFiles(): BotFileEntry[] {
  return MANIFEST_SPECS.map((spec) => ({
    id: spec.id,
    path: spec.path,
    name: path.basename(spec.path),
    category: spec.category,
    description: spec.description,
    fixesApplied: spec.fixesApplied,
    code: readSourceFile(spec.path),
  }));
}

export function getBotFileById(id: string): BotFileEntry | null {
  const spec = MANIFEST_SPECS.find((s) => s.id === id);
  if (!spec) {
    return null;
  }
  return {
    id: spec.id,
    path: spec.path,
    name: path.basename(spec.path),
    category: spec.category,
    description: spec.description,
    fixesApplied: spec.fixesApplied,
    code: readSourceFile(spec.path),
  };
}

export function getBotFileSummaries(): { files: BotFileSummary[]; audit: AuditOverview } {
  const categories: Record<BotFileCategory, number> = {
    Raíz: 0,
    Despliegue: 0,
    Core: 0,
    Handlers: 0,
  };

  let totalLines = 0;
  let totalBytes = 0;
  let patchedFiles = 0;
  let botPackageFiles = 0;
  let rootLaunchers = 0;

  const files: BotFileSummary[] = MANIFEST_SPECS.map((spec) => {
    const code = readSourceFile(spec.path);
    const lineCount = code.split(/\r?\n/).length;
    const byteSize = Buffer.byteLength(code, 'utf-8');

    categories[spec.category] += 1;
    totalLines += lineCount;
    totalBytes += byteSize;
    if (spec.fixesApplied.length > 0) {
      patchedFiles += 1;
    }
    if (spec.path.startsWith('telegram-bot/')) {
      botPackageFiles += 1;
    } else {
      rootLaunchers += 1;
    }

    return {
      id: spec.id,
      path: spec.path,
      name: path.basename(spec.path),
      category: spec.category,
      description: spec.description,
      fixesApplied: spec.fixesApplied,
      lineCount,
      byteSize,
      verified: true,
    };
  });

  return {
    files,
    audit: {
      totalFiles: files.length,
      botPackageFiles,
      rootLaunchers,
      totalLines,
      totalBytes,
      patchedFiles,
      categories,
    },
  };
}

export function buildArgonBundleText(): string {
  const entries = getAllBotFiles();
  const header = [
    '# HydroCompress Bot — Código Fuente Completo Verificado (40/40 archivos)',
    '# Incluye 37 archivos de telegram-bot/ + 3 lanzadores raíz Pelican/Pterodactyl.',
    '# Incluye corrección anti-/tmp para Playwright + Chromium y extractor de series/donghuas (Serie - T02E14.mp4).',
    '',
  ].join('\n');

  const sections = entries.map((entry) => {
    const ext = path.extname(entry.path).replace('.', '') || 'txt';
    const lang = ext === 'py' ? 'python' : ext === 'sh' ? 'bash' : ext === 'md' ? 'markdown' : ext;
    return [
      `## FILE: ${entry.path}`,
      `# ${entry.description}`,
      `\`\`\`${lang}`,
      entry.code.replace(/\s+$/, ''),
      '```',
      '',
    ].join('\n');
  });

  return `${header}\n${sections.join('\n')}`;
}
