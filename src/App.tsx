import { useEffect, useMemo, useState } from 'react';
import {
  Check,
  Copy,
  Download,
  FolderOpen,
  Search,
  Send,
  Terminal,
} from 'lucide-react';
import type {
  AuditOverview,
  BotFileCategory,
  BotFileEntry,
  BotFileSummary,
} from './types/bot';

type WorkspaceTab = 'explorer' | 'audit' | 'config' | 'simulator' | 'assistant';

interface EnvFormState {
  apiId: string;
  apiHash: string;
  botToken: string;
  ownerId: string;
  autoDetect: boolean;
  maxCpuThreads: string;
  maxRamGb: string;
  maxDiskGb: string;
  maxConcurrentJobs: string;
  accessMode: 'private' | 'public';
  largeFileUploader: 'gofile' | 'buzzheavier' | 'direct_http' | 'split';
  gofileToken: string;
  publicBaseUrl: string;
  tmpdir: string;
  playwrightPath: string;
}

interface SimulatorState {
  codec: 'x265' | 'x264' | 'av1';
  crf: number;
  targetMb: number;
  preset: 'ultrafast' | 'veryfast' | 'fast' | 'medium' | 'slow';
  resolution: 'original' | '1080' | '720' | '480' | '360';
  audioMode: 'aac_128' | 'aac_96' | 'opus_96' | 'copy' | 'mute';
  container: 'mp4' | 'mkv';
  threads: number;
  hdrToSdr: boolean;
  loudnorm: boolean;
  watermark: string;
}

interface ChatMessage {
  role: 'user' | 'assistant' | 'error';
  text: string;
}

const CATEGORIES: Array<'Todos' | BotFileCategory> = [
  'Todos',
  'Raíz',
  'Despliegue',
  'Core',
  'Handlers',
];

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export default function App() {
  const [activeTab, setActiveTab] = useState<WorkspaceTab>('explorer');
  const [summaries, setSummaries] = useState<BotFileSummary[]>([]);
  const [audit, setAudit] = useState<AuditOverview | null>(null);
  const [catalogLoading, setCatalogLoading] = useState(true);
  const [catalogError, setCatalogError] = useState<string | null>(null);

  const [selectedId, setSelectedId] = useState<string>('deploy-ffmpeg-bootstrap');
  const [selectedFile, setSelectedFile] = useState<BotFileEntry | null>(null);
  const [fileLoading, setFileLoading] = useState(false);

  const [categoryFilter, setCategoryFilter] = useState<'Todos' | BotFileCategory>('Todos');
  const [searchQuery, setSearchQuery] = useState('');
  const [auditPatchedOnly, setAuditPatchedOnly] = useState(false);

  const [copyFeedback, setCopyFeedback] = useState<string | null>(null);
  const [zipBusy, setZipBusy] = useState(false);
  const [bundleBusy, setBundleBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const [envForm, setEnvForm] = useState<EnvFormState>({
    apiId: '12345678',
    apiHash: 'tu_api_hash_aqui',
    botToken: '123456:ABC-tu_bot_token',
    ownerId: '123456789',
    autoDetect: true,
    maxCpuThreads: '5',
    maxRamGb: '4',
    maxDiskGb: 'auto',
    maxConcurrentJobs: '1',
    accessMode: 'private',
    largeFileUploader: 'gofile',
    gofileToken: '',
    publicBaseUrl: '',
    tmpdir: '/home/container/tmp',
    playwrightPath: '/home/container/.playwright',
  });

  const [sim, setSim] = useState<SimulatorState>({
    codec: 'x265',
    crf: 26,
    targetMb: 0,
    preset: 'medium',
    resolution: '720',
    audioMode: 'aac_128',
    container: 'mp4',
    threads: 5,
    hdrToSdr: false,
    loudnorm: false,
    watermark: '',
  });

  const [chatInput, setChatInput] = useState('');
  const [chatLoading, setChatLoading] = useState(false);
  const [chatMessages, setChatMessages] = useState<ChatMessage[]>([
    {
      role: 'assistant',
      text: 'Repositorio verificado: 40 archivos listos (37 en telegram-bot/ y 3 lanzadores raíz), con aislamiento completo de /tmp para Playwright Chromium y extractor de series/donghuas (temporadas y nombres Serie - T02E14.mp4). Puedes preguntarme sobre cualquier módulo o despliegue en Pelican.',
    },
  ]);

  useEffect(() => {
    let active = true;
    async function loadCatalog() {
      setCatalogLoading(true);
      setCatalogError(null);
      try {
        const res = await fetch('/api/bot-files');
        if (!res.ok) {
          throw new Error(`Error HTTP ${res.status} cargando catálogo`);
        }
        const data = (await res.json()) as {
          files: BotFileSummary[];
          audit: AuditOverview;
        };
        if (!active) return;
        setSummaries(data.files);
        setAudit(data.audit);
        const preferred =
          data.files.find((f) => f.id === 'core-ffmpeg-bootstrap') ?? data.files[0];
        if (preferred) {
          setSelectedId(preferred.id);
        }
      } catch (err) {
        if (active) {
          setCatalogError(err instanceof Error ? err.message : 'No se pudo cargar el código.');
        }
      } finally {
        if (active) setCatalogLoading(false);
      }
    }
    loadCatalog();
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    if (!selectedId) return;
    let active = true;
    async function loadFile() {
      setFileLoading(true);
      try {
        const res = await fetch(`/api/bot-files/${encodeURIComponent(selectedId)}`);
        if (!res.ok) {
          throw new Error(`No se pudo leer el archivo (${res.status})`);
        }
        const data = (await res.json()) as { file: BotFileEntry };
        if (active) {
          setSelectedFile(data.file);
        }
      } catch (err) {
        if (active) {
          setActionError(err instanceof Error ? err.message : 'Error leyendo archivo');
        }
      } finally {
        if (active) setFileLoading(false);
      }
    }
    loadFile();
    return () => {
      active = false;
    };
  }, [selectedId]);

  const filteredSummaries = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return summaries.filter((item) => {
      const catOk = categoryFilter === 'Todos' || item.category === categoryFilter;
      const queryOk =
        !q ||
        item.path.toLowerCase().includes(q) ||
        item.description.toLowerCase().includes(q);
      return catOk && queryOk;
    });
  }, [summaries, categoryFilter, searchQuery]);

  const auditRows = useMemo(() => {
    return summaries.filter((f) => !auditPatchedOnly || f.fixesApplied.length > 0);
  }, [summaries, auditPatchedOnly]);

  const generatedEnvText = useMemo(() => {
    const lines = [
      `API_ID=${envForm.apiId}`,
      `API_HASH=${envForm.apiHash}`,
      `BOT_TOKEN=${envForm.botToken}`,
      `OWNER_ID=${envForm.ownerId}`,
      `AUTO_DETECT_RESOURCES=${envForm.autoDetect ? 'true' : 'false'}`,
      `MAX_CPU_THREADS=${envForm.maxCpuThreads}`,
      `MAX_RAM_GB=${envForm.maxRamGb}`,
      `MAX_DISK_GB=${envForm.maxDiskGb}`,
      `DISK_RESERVE_GB=2.0`,
      `MAX_CONCURRENT_JOBS=${envForm.maxConcurrentJobs}`,
      `ACCESS_MODE=${envForm.accessMode}`,
      `LARGE_FILE_UPLOADER=${envForm.largeFileUploader}`,
      `GOFILE_TOKEN=${envForm.gofileToken}`,
      `PUBLIC_DOWNLOAD_BASE_URL=${envForm.publicBaseUrl}`,
      `PROGRESS_INTERVAL_SEC=3.5`,
      `TMPDIR=${envForm.tmpdir}`,
      `TEMP=${envForm.tmpdir}`,
      `TMP=${envForm.tmpdir}`,
      `PLAYWRIGHT_BROWSERS_PATH=${envForm.playwrightPath}`,
    ];
    return lines.join('\n');
  }, [envForm]);

  const ffmpegPreviewCommand = useMemo(() => {
    const filters: string[] = [];
    if (sim.resolution !== 'original') {
      filters.push(`scale=-2:${sim.resolution}:flags=lanczos`);
    }
    if (sim.hdrToSdr) {
      filters.push(
        'zscale=t=linear:npl=100,format=gbrpf32le,tonemap=hable,zscale=t=bt709:m=bt709:r=tv,format=yuv420p'
      );
    }
    if (sim.watermark.trim()) {
      const clean = sim.watermark.trim().replace(/'/g, "\\'");
      filters.push(
        `drawtext=text='${clean}':fontcolor=white@0.78:fontsize=20:box=1:boxcolor=black@0.35:boxborderw=6:x=w-tw-20:y=h-th-20`
      );
    }

    const args = ['ffmpeg', '-y', '-hide_banner', '-nostdin', '-i', 'input.mp4', '-map', '0:v:0', '-map', '0:a:0?'];
    if (filters.length > 0) {
      args.push('-vf', `"${filters.join(',')}"`);
    }

    if (sim.codec === 'av1') {
      const svtMap: Record<SimulatorState['preset'], string> = {
        ultrafast: '10',
        veryfast: '8',
        fast: '7',
        medium: '6',
        slow: '4',
      };
      args.push(
        '-c:v',
        'libsvtav1',
        '-preset',
        svtMap[sim.preset],
        '-pix_fmt',
        'yuv420p10le',
        '-svtav1-params',
        `lp=${sim.threads}`
      );
      if (sim.targetMb > 0) {
        args.push('-b:v', `${Math.max(250, Math.round((sim.targetMb * 7680) / 1800))}k`);
      } else {
        args.push('-crf', String(Math.min(48, sim.crf + 4)));
      }
    } else if (sim.codec === 'x264') {
      args.push('-c:v', 'libx264', '-preset', sim.preset, '-threads', String(sim.threads), '-pix_fmt', 'yuv420p');
      if (sim.targetMb > 0) {
        args.push('-b:v', `${Math.max(250, Math.round((sim.targetMb * 7680) / 1800))}k`, '-pass', '2');
      } else {
        args.push('-crf', String(sim.crf));
      }
    } else {
      args.push(
        '-c:v',
        'libx265',
        '-preset',
        sim.preset,
        '-x265-params',
        `pools=${sim.threads}:log-level=error`,
        '-tag:v',
        'hvc1'
      );
      if (sim.targetMb > 0) {
        args.push('-b:v', `${Math.max(250, Math.round((sim.targetMb * 7680) / 1800))}k`);
      } else {
        args.push('-crf', String(sim.crf));
      }
    }

    if (sim.audioMode === 'mute') {
      args.push('-an');
    } else if (sim.audioMode === 'copy') {
      args.push('-c:a', 'copy');
    } else if (sim.audioMode === 'opus_96') {
      args.push('-c:a', 'libopus', '-b:a', '96k');
    } else if (sim.audioMode === 'aac_96') {
      args.push('-c:a', 'aac', '-b:a', '96k', '-ac', '2');
    } else {
      args.push('-c:a', 'aac', '-b:a', '128k', '-ac', '2');
    }

    if (sim.loudnorm && sim.audioMode !== 'mute' && sim.audioMode !== 'copy') {
      args.push('-af', 'loudnorm=I=-16:TP=-1.5:LRA=11');
    }
    if (sim.container === 'mp4') {
      args.push('-movflags', '+faststart');
    }
    args.push(`output_compressed.${sim.container}`);
    return args.join(' ');
  }, [sim]);

  function flashCopy(label: string) {
    setCopyFeedback(label);
    window.setTimeout(() => {
      setCopyFeedback((cur) => (cur === label ? null : cur));
    }, 2200);
  }

  async function handleCopyCurrentFile() {
    if (!selectedFile) return;
    try {
      await navigator.clipboard.writeText(selectedFile.code);
      flashCopy('file');
    } catch {
      setActionError('El navegador bloqueó el portapapeles.');
    }
  }

  async function handleCopyArgonBundle() {
    setBundleBusy(true);
    setActionError(null);
    try {
      const res = await fetch('/api/export/bundle');
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const text = await res.text();
      await navigator.clipboard.writeText(text);
      flashCopy('bundle');
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'No se pudo copiar el paquete completo.');
    } finally {
      setBundleBusy(false);
    }
  }

  async function handleDownloadZip(includeCustomEnv: boolean) {
    setZipBusy(true);
    setActionError(null);
    try {
      const res = includeCustomEnv
        ? await fetch('/api/export/zip', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ envContent: generatedEnvText }),
          })
        : await fetch('/api/export/zip');

      if (!res.ok) throw new Error(`Error generando ZIP (${res.status})`);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = url;
      anchor.download = 'hydrocompress-bot-complete.zip';
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      URL.revokeObjectURL(url);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Error descargando ZIP.');
    } finally {
      setZipBusy(false);
    }
  }

  async function handleSendChat(customPrompt?: string) {
    const prompt = (customPrompt ?? chatInput).trim();
    if (!prompt || chatLoading) return;

    setChatMessages((prev) => [...prev, { role: 'user', text: prompt }]);
    if (!customPrompt) setChatInput('');
    setChatLoading(true);

    try {
      const fileContext = selectedFile
        ? `Archivo: ${selectedFile.path}\n\n${selectedFile.code.slice(0, 4500)}`
        : '';
      const res = await fetch('/api/gemini/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ prompt, fileContext }),
      });
      const data = (await res.json()) as { reply?: string; error?: string };
      if (!res.ok) {
        throw new Error(data.error || `HTTP ${res.status}`);
      }
      setChatMessages((prev) => [
        ...prev,
        { role: 'assistant', text: data.reply || 'Sin respuesta del modelo.' },
      ]);
    } catch (err) {
      setChatMessages((prev) => [
        ...prev,
        {
          role: 'error',
          text: err instanceof Error ? err.message : 'No se pudo completar la consulta.',
        },
      ]);
    } finally {
      setChatLoading(false);
    }
  }

  const navItems: Array<{ id: WorkspaceTab; label: string }> = [
    { id: 'explorer', label: 'Explorador' },
    { id: 'audit', label: 'Auditoría' },
    { id: 'config', label: 'Playwright y .env' },
    { id: 'simulator', label: 'Simulador FFmpeg' },
    { id: 'assistant', label: 'Asistente Argon' },
  ];

  const fileLines = useMemo(() => {
    if (!selectedFile) return [];
    return selectedFile.code.split(/\r?\n/);
  }, [selectedFile]);

  return (
    <div className="min-h-screen flex flex-col bg-[#090e1a] text-slate-100">
      {/* Top Bar Contract: exactly 3 zones separated by gap-8 */}
      <header className="h-14 border-b border-slate-800/90 bg-[#0d1424] px-6 flex items-center justify-between gap-8 shrink-0">
        <span className="text-base font-bold tracking-tight text-white whitespace-nowrap shrink-0">
          HydroCompress Studio
        </span>

        <nav
          aria-label="Navegación principal"
          className="hidden md:flex items-center gap-6 text-sm font-medium overflow-x-auto"
        >
          {navItems.map((item) => {
            const isActive = activeTab === item.id;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => setActiveTab(item.id)}
                className={`py-1 transition-colors whitespace-nowrap shrink-0 cursor-pointer border-b-2 ${
                  isActive
                    ? 'text-white border-sky-400'
                    : 'text-slate-400 border-transparent hover:text-slate-100 hover:border-slate-700'
                }`}
              >
                {item.label}
              </button>
            );
          })}
        </nav>

        <div className="flex items-center shrink-0">
          <button
            type="button"
            disabled={zipBusy}
            onClick={() => handleDownloadZip(false)}
            className="inline-flex items-center gap-2 px-4 py-2 text-xs font-semibold rounded-md bg-sky-500 text-slate-950 hover:bg-sky-400 disabled:opacity-60 transition-colors whitespace-nowrap shrink-0 cursor-pointer"
          >
            <Download className="w-3.5 h-3.5 shrink-0" />
            <span>{zipBusy ? 'Empaquetando...' : 'Descargar ZIP'}</span>
          </button>
        </div>
      </header>

      {/* Mobile Tab Bar */}
      <div className="md:hidden border-b border-slate-800 bg-[#0d1424] px-4 py-2 flex items-center gap-4 overflow-x-auto">
        {navItems.map((item) => (
          <button
            key={item.id}
            type="button"
            onClick={() => setActiveTab(item.id)}
            className={`text-xs font-medium py-1 whitespace-nowrap shrink-0 ${
              activeTab === item.id ? 'text-sky-400' : 'text-slate-400'
            }`}
          >
            {item.label}
          </button>
        ))}
      </div>

      {actionError && (
        <div className="bg-rose-950/70 border-b border-rose-800/70 px-6 py-2 text-xs text-rose-200 flex items-center justify-between gap-4">
          <span>{actionError}</span>
          <button
            type="button"
            onClick={() => setActionError(null)}
            className="text-rose-300 hover:text-white underline whitespace-nowrap shrink-0 cursor-pointer"
          >
            Cerrar
          </button>
        </div>
      )}

      {/* Workspace Canvas: 260px sidebar + main viewport */}
      <div className="flex-1 flex flex-col lg:flex-row min-h-0">
        {/* Sidebar */}
        <aside className="w-full lg:w-[272px] border-b lg:border-b-0 lg:border-r border-slate-800/90 bg-[#0b1120] flex flex-col shrink-0">
          <div className="p-4 border-b border-slate-800/80 space-y-3">
            <div className="flex items-center justify-between text-xs text-slate-400">
              <span className="font-semibold text-slate-200">Archivos del Bot</span>
              <span className="font-mono tabular-nums">
                {audit ? `${audit.totalFiles}/${audit.totalFiles}` : '...'}
              </span>
            </div>

            <div className="relative">
              <Search className="w-3.5 h-3.5 text-slate-500 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
              <input
                type="text"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder="Filtrar por ruta..."
                aria-label="Filtrar archivos por ruta"
                className="w-full bg-slate-900 border border-slate-800 rounded-md pl-8 pr-3 py-1.5 text-xs text-slate-100 placeholder:text-slate-500 focus:outline-none focus:border-sky-500"
              />
            </div>

            <div className="flex flex-wrap gap-1">
              {CATEGORIES.map((cat) => {
                const active = categoryFilter === cat;
                return (
                  <button
                    key={cat}
                    type="button"
                    onClick={() => setCategoryFilter(cat)}
                    className={`px-2 py-1 text-[11px] font-medium rounded transition-colors whitespace-nowrap shrink-0 cursor-pointer ${
                      active
                        ? 'bg-slate-800 text-white'
                        : 'text-slate-400 hover:text-slate-200 hover:bg-slate-900'
                    }`}
                  >
                    {cat}
                  </button>
                );
              })}
            </div>
          </div>

          <div className="flex-1 overflow-y-auto max-h-64 lg:max-h-[calc(100vh-12rem)] divide-y divide-slate-800/40">
            {catalogLoading ? (
              <div className="p-4 space-y-2">
                {[1, 2, 3, 4, 5, 6].map((n) => (
                  <div key={n} className="h-8 bg-slate-900/70 rounded animate-pulse" />
                ))}
              </div>
            ) : catalogError ? (
              <div className="p-4 text-xs text-rose-300">{catalogError}</div>
            ) : filteredSummaries.length === 0 ? (
              <div className="p-4 text-xs text-slate-400">
                Sin coincidencias para &ldquo;{searchQuery}&rdquo;.
              </div>
            ) : (
              filteredSummaries.map((item) => {
                const isSelected = selectedId === item.id;
                return (
                  <button
                    key={item.id}
                    type="button"
                    onClick={() => {
                      setSelectedId(item.id);
                      if (activeTab !== 'explorer' && activeTab !== 'assistant') {
                        setActiveTab('explorer');
                      }
                    }}
                    className={`w-full text-left px-4 py-2.5 flex items-center justify-between gap-2 transition-colors cursor-pointer ${
                      isSelected
                        ? 'bg-slate-800/80 text-white'
                        : 'text-slate-300 hover:bg-slate-900/60'
                    }`}
                  >
                    <div className="min-w-0">
                      <div className="text-xs font-mono truncate">{item.path}</div>
                      <div className="text-[11px] text-slate-500 flex items-center gap-1.5 mt-0.5">
                        <span>{item.category}</span>
                        {item.fixesApplied.length > 0 && (
                          <>
                            <span aria-hidden="true">·</span>
                            <span className="text-emerald-400">Parcheado</span>
                          </>
                        )}
                      </div>
                    </div>
                    <span className="text-[11px] font-mono tabular-nums text-slate-500 shrink-0">
                      {item.lineCount}L
                    </span>
                  </button>
                );
              })
            )}
          </div>
        </aside>

        {/* Main Content Viewport */}
        <main className="flex-1 min-w-0 bg-[#090e1a] overflow-y-auto">
          {activeTab === 'explorer' && (
            <div className="p-6 max-w-6xl space-y-5">
              {/* Top Action Header */}
              <div className="flex flex-col md:flex-row md:items-center justify-between gap-4 pb-4 border-b border-slate-800/80">
                <div className="min-w-0">
                  <h1 className="text-lg font-semibold text-white font-mono truncate">
                    {selectedFile ? selectedFile.path : 'Selecciona un archivo'}
                  </h1>
                  {selectedFile && (
                    <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-slate-400">
                      <span>{selectedFile.category}</span>
                      <span aria-hidden="true">·</span>
                      <span className="font-mono tabular-nums">{fileLines.length} líneas</span>
                      <span aria-hidden="true">·</span>
                      <span className="font-mono tabular-nums">
                        {formatBytes(new Blob([selectedFile.code]).size)}
                      </span>
                      <span aria-hidden="true">·</span>
                      <span>{selectedFile.description}</span>
                    </div>
                  )}
                </div>

                <div className="flex flex-wrap items-center gap-2 shrink-0">
                  <button
                    type="button"
                    onClick={handleCopyCurrentFile}
                    disabled={!selectedFile}
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-md border border-slate-700 bg-slate-900 text-slate-200 hover:bg-slate-800 transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                  >
                    {copyFeedback === 'file' ? (
                      <Check className="w-3.5 h-3.5 text-emerald-400" />
                    ) : (
                      <Copy className="w-3.5 h-3.5" />
                    )}
                    <span>{copyFeedback === 'file' ? 'Archivo copiado' : 'Copiar archivo'}</span>
                  </button>

                  <button
                    type="button"
                    onClick={handleCopyArgonBundle}
                    disabled={bundleBusy}
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-md border border-slate-700 bg-slate-900 text-slate-200 hover:bg-slate-800 transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                  >
                    {copyFeedback === 'bundle' ? (
                      <Check className="w-3.5 h-3.5 text-emerald-400" />
                    ) : (
                      <FolderOpen className="w-3.5 h-3.5" />
                    )}
                    <span>
                      {copyFeedback === 'bundle'
                        ? 'Paquete Argon copiado'
                        : bundleBusy
                        ? 'Preparando...'
                        : `Copiar todo para Argon (${audit?.totalFiles ?? 40})`}
                    </span>
                  </button>

                  <a
                    href="/api/export/bundle?download=1"
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-md border border-slate-700 bg-slate-900 text-slate-200 hover:bg-slate-800 transition-colors whitespace-nowrap shrink-0"
                  >
                    <Download className="w-3.5 h-3.5" />
                    <span>Bundle .md</span>
                  </a>
                </div>
              </div>

              {selectedFile && selectedFile.fixesApplied.length > 0 && (
                <div className="rounded-md border border-emerald-900/60 bg-emerald-950/20 px-4 py-3 text-xs text-emerald-200 space-y-1">
                  <div className="font-semibold text-emerald-300">
                    Correcciones verificadas en este archivo
                  </div>
                  <ul className="space-y-1 text-emerald-200/90 list-disc pl-4">
                    {selectedFile.fixesApplied.map((fix, idx) => (
                      <li key={idx}>{fix}</li>
                    ))}
                  </ul>
                </div>
              )}

              {/* Full Untruncated Source Viewer */}
              <div className="rounded-lg border border-slate-800 bg-[#0d1322] overflow-hidden">
                {fileLoading ? (
                  <div className="p-6 space-y-2">
                    {[1, 2, 3, 4, 5, 6, 7, 8].map((n) => (
                      <div key={n} className="h-4 bg-slate-800/60 rounded animate-pulse" />
                    ))}
                  </div>
                ) : selectedFile ? (
                  <div className="overflow-x-auto max-h-[calc(100vh-17rem)] overflow-y-auto">
                    <table className="w-full border-collapse font-mono text-xs leading-5">
                      <tbody>
                        {fileLines.map((line, i) => (
                          <tr key={i} className="hover:bg-slate-800/35">
                            <td className="select-none text-right pr-4 pl-3 py-0.5 text-slate-600 tabular-nums w-12 border-r border-slate-800/70 align-top">
                              {i + 1}
                            </td>
                            <td className="pl-4 pr-6 py-0.5 text-slate-200 whitespace-pre">
                              {line || ' '}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : null}
              </div>
            </div>
          )}

          {activeTab === 'audit' && (
            <div className="p-6 max-w-6xl space-y-6">
              <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 pb-4 border-b border-slate-800/80">
                <div>
                  <h1 className="text-xl font-semibold text-white">
                    Auditoría Completa de los {audit?.totalFiles ?? 40} Archivos
                  </h1>
                  <p className="text-xs text-slate-400 mt-1">
                    Verificación sintáctica AST, integridad de módulos core/handlers y parches aplicados para Argon.
                  </p>
                </div>
                <button
                  type="button"
                  onClick={() => setAuditPatchedOnly((v) => !v)}
                  className={`px-3 py-1.5 text-xs font-medium rounded-md border transition-colors whitespace-nowrap shrink-0 cursor-pointer ${
                    auditPatchedOnly
                      ? 'border-sky-500 bg-sky-500/15 text-sky-300'
                      : 'border-slate-700 bg-slate-900 text-slate-300 hover:bg-slate-800'
                  }`}
                >
                  {auditPatchedOnly ? 'Mostrando solo parcheados' : 'Filtrar archivos parcheados'}
                </button>
              </div>

              {audit && (
                <div className="grid grid-cols-2 lg:grid-cols-4 gap-px bg-slate-800 border border-slate-800 rounded-lg overflow-hidden">
                  <div className="bg-[#0d1424] p-4">
                    <div className="text-xs text-slate-400">Total de archivos</div>
                    <div className="text-2xl font-semibold text-white mt-1 font-mono tabular-nums">
                      {audit.totalFiles}
                    </div>
                  </div>
                  <div className="bg-[#0d1424] p-4">
                    <div className="text-xs text-slate-400">Paquete telegram-bot/</div>
                    <div className="text-2xl font-semibold text-white mt-1 font-mono tabular-nums">
                      {audit.botPackageFiles}
                    </div>
                  </div>
                  <div className="bg-[#0d1424] p-4">
                    <div className="text-xs text-slate-400">Líneas totales verificadas</div>
                    <div className="text-2xl font-semibold text-white mt-1 font-mono tabular-nums">
                      {audit.totalLines.toLocaleString('es-ES')}
                    </div>
                  </div>
                  <div className="bg-[#0d1424] p-4">
                    <div className="text-xs text-slate-400">Módulos con corrección</div>
                    <div className="text-2xl font-semibold text-emerald-400 mt-1 font-mono tabular-nums">
                      {audit.patchedFiles}
                    </div>
                  </div>
                </div>
              )}

              <div className="border border-slate-800 rounded-lg overflow-hidden bg-[#0d1424]">
                <div className="overflow-x-auto">
                  <table className="w-full text-left border-collapse text-xs">
                    <thead>
                      <tr className="border-b border-slate-800 text-slate-400 bg-slate-900/60">
                        <th className="py-2.5 px-4 font-medium">Ruta</th>
                        <th className="py-2.5 px-3 font-medium">Categoría</th>
                        <th className="py-2.5 px-3 font-medium">Estado</th>
                        <th className="py-2.5 px-3 font-medium text-right">Líneas</th>
                        <th className="py-2.5 px-4 font-medium text-right">Tamaño</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-800/70">
                      {auditRows.map((row) => (
                        <tr
                          key={row.id}
                          onClick={() => {
                            setSelectedId(row.id);
                            setActiveTab('explorer');
                          }}
                          className="hover:bg-slate-800/40 cursor-pointer transition-colors"
                        >
                          <td className="py-2.5 px-4 font-mono text-slate-100">
                            <div>{row.path}</div>
                            {row.fixesApplied.length > 0 && (
                              <div className="text-[11px] font-sans text-emerald-400 mt-0.5">
                                {row.fixesApplied[0]}
                              </div>
                            )}
                          </td>
                          <td className="py-2.5 px-3 text-slate-300 whitespace-nowrap">
                            {row.category}
                          </td>
                          <td className="py-2.5 px-3 whitespace-nowrap">
                            <span className="text-emerald-400 font-medium">
                              Verificado
                            </span>
                          </td>
                          <td className="py-2.5 px-3 text-right font-mono tabular-nums text-slate-300">
                            {row.lineCount}
                          </td>
                          <td className="py-2.5 px-4 text-right font-mono tabular-nums text-slate-400">
                            {formatBytes(row.byteSize)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            </div>
          )}

          {activeTab === 'config' && (
            <div className="p-6 max-w-6xl space-y-6">
              <div className="pb-4 border-b border-slate-800/80">
                <h1 className="text-xl font-semibold text-white">
                  Playwright / Chromium sin error de espacio en /tmp y Generador .env
                </h1>
                <p className="text-xs text-slate-400 mt-1">
                  En contenedores Pelican/Docker donde /tmp (tmpfs) tiene poca cuota, Chromium falla con No space left on device. El código ya redirige todas las rutas temporales y descargas al disco persistente.
                </p>
              </div>

              <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
                <div className="border border-slate-800 rounded-lg bg-[#0d1424] p-5 space-y-4">
                  <h2 className="text-sm font-semibold text-white">
                    Variables de entorno para Pelican (.env)
                  </h2>

                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs">
                    <label className="space-y-1">
                      <span className="text-slate-400 block">API_ID</span>
                      <input
                        type="text"
                        value={envForm.apiId}
                        onChange={(e) => setEnvForm({ ...envForm, apiId: e.target.value })}
                        className="w-full bg-slate-950 border border-slate-800 rounded px-2.5 py-1.5 font-mono text-slate-100"
                      />
                    </label>
                    <label className="space-y-1">
                      <span className="text-slate-400 block">OWNER_ID</span>
                      <input
                        type="text"
                        value={envForm.ownerId}
                        onChange={(e) => setEnvForm({ ...envForm, ownerId: e.target.value })}
                        className="w-full bg-slate-950 border border-slate-800 rounded px-2.5 py-1.5 font-mono text-slate-100"
                      />
                    </label>
                    <label className="space-y-1 sm:col-span-2">
                      <span className="text-slate-400 block">API_HASH</span>
                      <input
                        type="text"
                        value={envForm.apiHash}
                        onChange={(e) => setEnvForm({ ...envForm, apiHash: e.target.value })}
                        className="w-full bg-slate-950 border border-slate-800 rounded px-2.5 py-1.5 font-mono text-slate-100"
                      />
                    </label>
                    <label className="space-y-1 sm:col-span-2">
                      <span className="text-slate-400 block">BOT_TOKEN</span>
                      <input
                        type="text"
                        value={envForm.botToken}
                        onChange={(e) => setEnvForm({ ...envForm, botToken: e.target.value })}
                        className="w-full bg-slate-950 border border-slate-800 rounded px-2.5 py-1.5 font-mono text-slate-100"
                      />
                    </label>
                    <label className="space-y-1">
                      <span className="text-slate-400 block">MAX_CPU_THREADS</span>
                      <input
                        type="text"
                        value={envForm.maxCpuThreads}
                        onChange={(e) => setEnvForm({ ...envForm, maxCpuThreads: e.target.value })}
                        className="w-full bg-slate-950 border border-slate-800 rounded px-2.5 py-1.5 font-mono text-slate-100"
                      />
                    </label>
                    <label className="space-y-1">
                      <span className="text-slate-400 block">MAX_RAM_GB</span>
                      <input
                        type="text"
                        value={envForm.maxRamGb}
                        onChange={(e) => setEnvForm({ ...envForm, maxRamGb: e.target.value })}
                        className="w-full bg-slate-950 border border-slate-800 rounded px-2.5 py-1.5 font-mono text-slate-100"
                      />
                    </label>
                    <label className="space-y-1">
                      <span className="text-slate-400 block">ACCESS_MODE</span>
                      <select
                        value={envForm.accessMode}
                        onChange={(e) =>
                          setEnvForm({
                            ...envForm,
                            accessMode: e.target.value as 'private' | 'public',
                          })
                        }
                        className="w-full bg-slate-950 border border-slate-800 rounded px-2.5 py-1.5 font-mono text-slate-100"
                      >
                        <option value="private">private</option>
                        <option value="public">public</option>
                      </select>
                    </label>
                    <label className="space-y-1">
                      <span className="text-slate-400 block">LARGE_FILE_UPLOADER</span>
                      <select
                        value={envForm.largeFileUploader}
                        onChange={(e) =>
                          setEnvForm({
                            ...envForm,
                            largeFileUploader: e.target.value as EnvFormState['largeFileUploader'],
                          })
                        }
                        className="w-full bg-slate-950 border border-slate-800 rounded px-2.5 py-1.5 font-mono text-slate-100"
                      >
                        <option value="gofile">gofile</option>
                        <option value="buzzheavier">buzzheavier</option>
                        <option value="direct_http">direct_http</option>
                        <option value="split">split</option>
                      </select>
                    </label>
                    <label className="space-y-1">
                      <span className="text-slate-400 block">TMPDIR (Disco real)</span>
                      <input
                        type="text"
                        value={envForm.tmpdir}
                        onChange={(e) => setEnvForm({ ...envForm, tmpdir: e.target.value })}
                        className="w-full bg-slate-950 border border-slate-800 rounded px-2.5 py-1.5 font-mono text-slate-100"
                      />
                    </label>
                    <label className="space-y-1">
                      <span className="text-slate-400 block">PLAYWRIGHT_BROWSERS_PATH</span>
                      <input
                        type="text"
                        value={envForm.playwrightPath}
                        onChange={(e) => setEnvForm({ ...envForm, playwrightPath: e.target.value })}
                        className="w-full bg-slate-950 border border-slate-800 rounded px-2.5 py-1.5 font-mono text-slate-100"
                      />
                    </label>
                  </div>

                  <div className="flex flex-wrap items-center gap-3 pt-2">
                    <button
                      type="button"
                      onClick={() => handleDownloadZip(true)}
                      disabled={zipBusy}
                      className="inline-flex items-center gap-2 px-4 py-2 text-xs font-semibold rounded-md bg-sky-500 text-slate-950 hover:bg-sky-400 transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                    >
                      <Download className="w-3.5 h-3.5" />
                      <span>Descargar ZIP con este .env</span>
                    </button>

                    <button
                      type="button"
                      onClick={async () => {
                        await navigator.clipboard.writeText(generatedEnvText);
                        flashCopy('env');
                      }}
                      className="inline-flex items-center gap-1.5 px-3 py-2 text-xs font-medium rounded-md border border-slate-700 bg-slate-900 text-slate-200 hover:bg-slate-800 whitespace-nowrap shrink-0 cursor-pointer"
                    >
                      {copyFeedback === 'env' ? (
                        <Check className="w-3.5 h-3.5 text-emerald-400" />
                      ) : (
                        <Copy className="w-3.5 h-3.5" />
                      )}
                      <span>{copyFeedback === 'env' ? '.env copiado' : 'Copiar .env'}</span>
                    </button>
                  </div>
                </div>

                <div className="space-y-5">
                  <div className="border border-slate-800 rounded-lg bg-[#0d1424] p-5 space-y-3">
                    <h2 className="text-sm font-semibold text-white">
                      Cómo se evita el fallo de Playwright en /tmp
                    </h2>
                    <ul className="text-xs text-slate-300 space-y-2 list-disc pl-4 leading-relaxed">
                      <li>
                        <span className="font-mono text-slate-100">requirements.txt</span> mantiene solo paquetes ligeros (~10 MB) para que el{' '}
                        <span className="font-mono text-slate-100">pip install</span> previo de Pelican nunca sature{' '}
                        <span className="font-mono text-slate-100">/tmp</span>; <span className="font-mono text-slate-100">playwright</span>,{' '}
                        <span className="font-mono text-slate-100">curl-cffi</span> y <span className="font-mono text-slate-100">libtorrent</span> se instalan tras arrancar.
                      </li>
                      <li>
                        <span className="font-mono text-slate-100">bot.py</span>,{' '}
                        <span className="font-mono text-slate-100">install_deps.sh</span> y{' '}
                        <span className="font-mono text-slate-100">start.sh</span> fuerzan{' '}
                        <span className="font-mono text-slate-100">TMPDIR</span>,{' '}
                        <span className="font-mono text-slate-100">XDG_CACHE_HOME</span>,{' '}
                        <span className="font-mono text-slate-100">XDG_CONFIG_HOME</span>,{' '}
                        <span className="font-mono text-slate-100">XDG_DATA_HOME</span> y{' '}
                        <span className="font-mono text-slate-100">PLAYWRIGHT_BROWSERS_PATH</span> al disco persistente (<span className="font-mono text-slate-100">/home/container/</span>).
                      </li>
                      <li>
                        <span className="font-mono text-slate-100">ensure_playwright_chromium()</span>{' '}
                        emite progreso en vivo en consola (<span className="font-mono text-slate-100">line_buffering</span>), instala{' '}
                        <span className="font-mono text-slate-100">playwright + chromium --only-shell</span> en{' '}
                        <span className="font-mono text-slate-100">.playwright/</span> con <span className="font-mono text-slate-100">verify_playwright_readiness()</span> y borra ZIPs temporales.
                      </li>
                      <li>
                        <span className="font-mono text-slate-100">uploader.py</span> +{' '}
                        <span className="font-mono text-slate-100">web_sniffer.py</span> rescatan enlaces HTTP 403 en cascada:{' '}
                        <span className="font-mono text-slate-100">yt-dlp</span> →{' '}
                        <span className="font-mono text-slate-100">curl-cffi --impersonate chrome</span> →{' '}
                        Chromium headless multi-iframe + cookies Netscape → <span className="font-mono text-slate-100">ffmpeg</span>, con{' '}
                        <span className="font-mono text-slate-100">safe_code()</span> anti-<span className="font-mono text-slate-100">ENTITY_BOUNDS_INVALID</span>.
                      </li>
                    </ul>
                  </div>

                  <div className="border border-slate-800 rounded-lg bg-[#0d1322] p-4">
                    <div className="text-xs font-medium text-slate-400 mb-2">Vista previa .env</div>
                    <pre className="text-xs font-mono text-slate-200 overflow-x-auto whitespace-pre">
                      {generatedEnvText}
                    </pre>
                  </div>
                </div>
              </div>
            </div>
          )}

          {activeTab === 'simulator' && (
            <div className="p-6 max-w-6xl space-y-6">
              <div className="pb-4 border-b border-slate-800/80">
                <h1 className="text-xl font-semibold text-white">
                  Simulador de Pipeline FFmpeg
                </h1>
                <p className="text-xs text-slate-400 mt-1">
                  Calcula la línea de comandos exacta generada por core/ffmpeg_engine.py según códec, CRF o 2-Pass y filtros activos.
                </p>
              </div>

              <div className="grid grid-cols-1 md:grid-cols-3 gap-4 border border-slate-800 rounded-lg bg-[#0d1424] p-5 text-xs">
                <label className="space-y-1">
                  <span className="text-slate-400 block">Códec de video</span>
                  <select
                    value={sim.codec}
                    onChange={(e) =>
                      setSim({ ...sim, codec: e.target.value as SimulatorState['codec'] })
                    }
                    className="w-full bg-slate-950 border border-slate-800 rounded px-2.5 py-2 text-slate-100"
                  >
                    <option value="x265">H.265 (libx265)</option>
                    <option value="x264">H.264 (libx264)</option>
                    <option value="av1">AV1 10-bit (libsvtav1)</option>
                  </select>
                </label>

                <label className="space-y-1">
                  <span className="text-slate-400 block">Resolución</span>
                  <select
                    value={sim.resolution}
                    onChange={(e) =>
                      setSim({
                        ...sim,
                        resolution: e.target.value as SimulatorState['resolution'],
                      })
                    }
                    className="w-full bg-slate-950 border border-slate-800 rounded px-2.5 py-2 text-slate-100"
                  >
                    <option value="original">Original</option>
                    <option value="1080">1080p</option>
                    <option value="720">720p</option>
                    <option value="480">480p</option>
                    <option value="360">360p</option>
                  </select>
                </label>

                <label className="space-y-1">
                  <span className="text-slate-400 block">Preset</span>
                  <select
                    value={sim.preset}
                    onChange={(e) =>
                      setSim({ ...sim, preset: e.target.value as SimulatorState['preset'] })
                    }
                    className="w-full bg-slate-950 border border-slate-800 rounded px-2.5 py-2 text-slate-100"
                  >
                    <option value="ultrafast">ultrafast</option>
                    <option value="veryfast">veryfast</option>
                    <option value="fast">fast</option>
                    <option value="medium">medium</option>
                    <option value="slow">slow</option>
                  </select>
                </label>

                <label className="space-y-1">
                  <span className="text-slate-400 block">
                    CRF (<span className="font-mono tabular-nums">{sim.crf}</span>)
                  </span>
                  <input
                    type="range"
                    min={18}
                    max={36}
                    value={sim.crf}
                    onChange={(e) => setSim({ ...sim, crf: Number(e.target.value) })}
                    className="w-full accent-sky-400"
                  />
                </label>

                <label className="space-y-1">
                  <span className="text-slate-400 block">
                    2-Pass Tamaño Exacto MB (0 = CRF)
                  </span>
                  <input
                    type="number"
                    min={0}
                    max={3900}
                    value={sim.targetMb}
                    onChange={(e) => setSim({ ...sim, targetMb: Number(e.target.value) })}
                    className="w-full bg-slate-950 border border-slate-800 rounded px-2.5 py-1.5 font-mono tabular-nums text-slate-100"
                  />
                </label>

                <label className="space-y-1">
                  <span className="text-slate-400 block">Audio y Contenedor</span>
                  <div className="grid grid-cols-2 gap-2">
                    <select
                      value={sim.audioMode}
                      onChange={(e) =>
                        setSim({
                          ...sim,
                          audioMode: e.target.value as SimulatorState['audioMode'],
                        })
                      }
                      className="bg-slate-950 border border-slate-800 rounded px-2 py-1.5 text-slate-100"
                    >
                      <option value="aac_128">AAC 128k</option>
                      <option value="aac_96">AAC 96k</option>
                      <option value="opus_96">Opus 96k</option>
                      <option value="copy">Copiar</option>
                      <option value="mute">Sin audio</option>
                    </select>
                    <select
                      value={sim.container}
                      onChange={(e) =>
                        setSim({
                          ...sim,
                          container: e.target.value as SimulatorState['container'],
                        })
                      }
                      className="bg-slate-950 border border-slate-800 rounded px-2 py-1.5 text-slate-100"
                    >
                      <option value="mp4">MP4</option>
                      <option value="mkv">MKV</option>
                    </select>
                  </div>
                </label>

                <label className="space-y-1">
                  <span className="text-slate-400 block">
                    Hilos CPU (<span className="font-mono tabular-nums">{sim.threads}</span>)
                  </span>
                  <input
                    type="range"
                    min={1}
                    max={8}
                    value={sim.threads}
                    onChange={(e) => setSim({ ...sim, threads: Number(e.target.value) })}
                    className="w-full accent-sky-400"
                  />
                </label>

                <label className="space-y-1">
                  <span className="text-slate-400 block">Marca de agua opcional</span>
                  <input
                    type="text"
                    value={sim.watermark}
                    onChange={(e) => setSim({ ...sim, watermark: e.target.value })}
                    placeholder="@TuCanal"
                    className="w-full bg-slate-950 border border-slate-800 rounded px-2.5 py-1.5 text-slate-100"
                  />
                </label>

                <div className="flex items-end gap-4 pb-1">
                  <label className="inline-flex items-center gap-2 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={sim.hdrToSdr}
                      onChange={(e) => setSim({ ...sim, hdrToSdr: e.target.checked })}
                      className="accent-sky-400"
                    />
                    <span className="text-slate-200">HDR a SDR</span>
                  </label>
                  <label className="inline-flex items-center gap-2 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={sim.loudnorm}
                      onChange={(e) => setSim({ ...sim, loudnorm: e.target.checked })}
                      className="accent-sky-400"
                    />
                    <span className="text-slate-200">Loudnorm</span>
                  </label>
                </div>
              </div>

              <div className="border border-slate-800 rounded-lg bg-[#0d1322] p-5 space-y-3">
                <div className="flex items-center justify-between">
                  <div className="inline-flex items-center gap-2 text-xs font-medium text-slate-300">
                    <Terminal className="w-4 h-4 text-sky-400" />
                    <span>Comando FFmpeg generado</span>
                  </div>
                  <button
                    type="button"
                    onClick={async () => {
                      await navigator.clipboard.writeText(ffmpegPreviewCommand);
                      flashCopy('ffmpeg');
                    }}
                    className="inline-flex items-center gap-1.5 px-3 py-1 text-xs rounded border border-slate-700 bg-slate-900 text-slate-200 hover:bg-slate-800 whitespace-nowrap shrink-0 cursor-pointer"
                  >
                    {copyFeedback === 'ffmpeg' ? (
                      <Check className="w-3.5 h-3.5 text-emerald-400" />
                    ) : (
                      <Copy className="w-3.5 h-3.5" />
                    )}
                    <span>{copyFeedback === 'ffmpeg' ? 'Copiado' : 'Copiar comando'}</span>
                  </button>
                </div>
                <pre className="text-xs font-mono text-sky-300 whitespace-pre-wrap break-all leading-relaxed">
                  {ffmpegPreviewCommand}
                </pre>
              </div>
            </div>
          )}

          {activeTab === 'assistant' && (
            <div className="p-6 max-w-4xl flex flex-col h-[calc(100vh-4.5rem)]">
              <div className="pb-4 border-b border-slate-800/80 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                <div>
                  <h1 className="text-lg font-semibold text-white">Asistente Técnico Argon</h1>
                  <p className="text-xs text-slate-400 mt-0.5">
                    Consultas sobre los {audit?.totalFiles ?? 40} módulos, extractor de series/donghuas, Playwright fuera de /tmp y despliegue en Pelican.
                  </p>
                </div>
                {selectedFile && (
                  <span className="text-xs font-mono text-slate-400">
                    Contexto activo: {selectedFile.path}
                  </span>
                )}
              </div>

              <div className="flex flex-wrap gap-2 py-3 border-b border-slate-800/60">
                {[
                  '¿Cómo evito que Playwright Chromium llene /tmp?',
                  `¿Cómo despliego los ${audit?.totalFiles ?? 40} archivos en Pelican/Pterodactyl?`,
                  'Explica el archivo seleccionado actualmente',
                ].map((q) => (
                  <button
                    key={q}
                    type="button"
                    onClick={() => handleSendChat(q)}
                    className="px-3 py-1.5 text-xs rounded-md border border-slate-800 bg-slate-900/70 text-slate-300 hover:text-white hover:border-slate-700 transition-colors cursor-pointer"
                  >
                    {q}
                  </button>
                ))}
              </div>

              <div className="flex-1 overflow-y-auto py-4 space-y-4">
                {chatMessages.map((msg, idx) => (
                  <div
                    key={idx}
                    className={`rounded-lg px-4 py-3 text-sm leading-relaxed whitespace-pre-wrap ${
                      msg.role === 'user'
                        ? 'bg-slate-800 text-white ml-12'
                        : msg.role === 'error'
                        ? 'bg-rose-950/60 border border-rose-800/70 text-rose-200 mr-12'
                        : 'bg-[#0d1424] border border-slate-800 text-slate-200 mr-12'
                    }`}
                  >
                    {msg.text}
                  </div>
                ))}
                {chatLoading && (
                  <div className="text-xs text-slate-400 px-2">Analizando respuesta...</div>
                )}
              </div>

              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  handleSendChat();
                }}
                className="pt-3 border-t border-slate-800/80 flex items-center gap-2"
              >
                <input
                  type="text"
                  value={chatInput}
                  onChange={(e) => setChatInput(e.target.value)}
                  placeholder="Pregunta sobre arquitectura, FFmpeg, Playwright o despliegue..."
                  className="flex-1 bg-slate-900 border border-slate-800 rounded-md px-3.5 py-2.5 text-sm text-white placeholder:text-slate-500 focus:outline-none focus:border-sky-500"
                />
                <button
                  type="submit"
                  disabled={chatLoading || !chatInput.trim()}
                  className="inline-flex items-center gap-2 px-4 py-2.5 text-xs font-semibold rounded-md bg-sky-500 text-slate-950 hover:bg-sky-400 disabled:opacity-50 transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                >
                  <Send className="w-3.5 h-3.5" />
                  <span>Enviar</span>
                </button>
              </form>
            </div>
          )}
        </main>
      </div>
    </div>
  );
}
