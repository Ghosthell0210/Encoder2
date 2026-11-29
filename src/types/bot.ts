export type BotFileCategory = 'Raíz' | 'Despliegue' | 'Core' | 'Handlers';

export interface BotFileEntry {
  id: string;
  path: string;
  name: string;
  category: BotFileCategory;
  description: string;
  fixesApplied: string[];
  code: string;
}

export interface BotFileSummary {
  id: string;
  path: string;
  name: string;
  category: BotFileCategory;
  description: string;
  fixesApplied: string[];
  lineCount: number;
  byteSize: number;
  verified: boolean;
}

export interface AuditOverview {
  totalFiles: number;
  botPackageFiles: number;
  rootLaunchers: number;
  totalLines: number;
  totalBytes: number;
  patchedFiles: number;
  categories: Record<BotFileCategory, number>;
}
