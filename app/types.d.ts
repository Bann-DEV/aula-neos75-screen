// Shared IPC and domain type contracts for Neos75 Screen (zero-build JS + tsc --noEmit checkJs).

type ThemeId = "hades" | "selene" | "venus" | "athena";
type ThemePref = ThemeId | "auto";
type UpdateChannel = "stable" | "beta";
type UpdateSource = "auto" | "mirror" | "github";
type EffectiveUpdateSource = "github" | "mirror";

interface AppSettings {
  closeToTray: boolean;
  hideDockWhenClosed?: boolean;
  theme: ThemePref;
  autoCheckUpdates: boolean;
  updateChannel: UpdateChannel;
  updateChannelAuto?: boolean;
  updateSource: UpdateSource;
  macOnboardingDone?: boolean;
  autostart?: boolean;
}

interface ServiceInfo {
  port: number;
  token: string;
  pid: number;
  fake?: boolean;
  spawned?: boolean;
}

interface ActionResult {
  ok: boolean;
  error?: string;
}

interface PermissionRequestResult extends ActionResult {
  granted?: boolean;
  openedSettings?: boolean;
  guideOpened?: boolean;
}

interface SystemMediaStatus {
  supported: boolean;
  available: boolean;
  installed: boolean;
  healthy: boolean | null;
  version: string | null;
  installed_at: string | null;
  checked_at: string | null;
  path: string;
}

interface MacGuideState {
  pane: PrivacyPane;
  theme: ThemeId;
  appName: string;
  bundlePath: string | null;
  canDrag: boolean;
  granted: boolean;
  mismatch: boolean;
  staleAfterDrag: boolean;
  probe: PlatformCapabilities | null;
  systemMedia: SystemMediaStatus | null;
}

interface NeosGuideBridge {
  getState(): Promise<MacGuideState | null>;
  startAppDrag(): void;
  openSettings(pane: PrivacyPane): Promise<ActionResult>;
  revealApp(): Promise<ActionResult>;
  relaunch(): Promise<ActionResult>;
  close(): Promise<ActionResult>;
  enableSystemMedia(): Promise<{ ok: boolean; error?: string; status?: SystemMediaStatus }>;
  onState(cb: (state: MacGuideState) => void): void;
}

type PrivacyPane = "accessibility" | "input_monitoring" | "audio_capture" | "automation";
interface PlatformCapabilities {
  platform: string;
  helperReady: boolean;
  error?: string;
  macosVersion?: string;
  arch?: string;
  coreAudioTapSupported?: boolean;
  knobHelper?: boolean;
  mainAccessibility?: boolean;
  permissions?: Partial<Record<PrivacyPane | "post_events", boolean | "prompt_on_use">>;
  sensors?: Record<string, number | string | null>;
}

interface UpdateInfo {
  current: string;
  currentIsPrerelease?: boolean;
  arch?: string;
  latest: string | null;
  channel?: UpdateChannel;
  source?: UpdateSource;
  resolvedSource?: EffectiveUpdateSource | null;
  isPrerelease?: boolean;
  aheadOfStable?: boolean;
  assetMissingForArch?: boolean;
  hasUpdate: boolean;
  canAutoUpdate: boolean;
  autoUpdateKind?: "electron-updater" | "modules" | null;
  engine?: "electron-updater" | "github-api";
  releaseUrl: string;
  downloadUrl?: string | null;
  assetName?: string | null;
  assetSize?: number | null;
  publishedAt?: string | null;
  notes?: string;
  checkedAt?: number;
  skipped?: boolean;
  error?: string | null;
}

interface UpdateProgress {
  active: boolean;
  state: "idle" | "downloading" | "verifying" | "installing" | "error" | "cancelled";
  version: string | null;
  assetName: string | null;
  percent: number;
  transferred: number;
  total: number;
  bytesPerSecond?: number;
  message: string;
}

interface InstallUpdateResult extends ActionResult {
  installing?: boolean;
  cancelled?: boolean;
  version?: string;
}

interface FlasherProgress {
  phase: string;
  percent: number;
  detail: string;
}

type FirmwareRestoreSource = "auto" | "backup" | "unpatch" | "baseline";

interface FlasherPromptDetails {
  flags?: number;
  flags2?: number;
  error?: string;
  usb_id?: string;
  device_name?: string;
  bundled?: boolean;
  steps?: string[];
  mode?: "patch" | "restore";
  target?: string;
  build_string?: string;
  source_kind?: string;
  device_build_string?: string;
  patch_version?: number;
  restore_source?: string;
  restore_source_label?: string;
  device_state?: string;
  backup_dir?: string | null;
  snapshot_dir?: string;
  range?: string | null;
  sectors?: number;
  stock_sha256?: string;
  sha256?: string;
  write_sha256?: string;
}

interface FlasherPrompt {
  type?: "prompt";
  id: string;
  kind: "zadig" | "aula_hub" | "confirm_write" | string;
  title: string;
  message: string;
  details?: FlasherPromptDetails;
}

interface FlasherEvent {
  historyId?: number;
  type: "started" | "step" | "progress" | "prompt" | "log" | "done" | "error" | string;
  code?: string | null;
  mode?: "patch" | "restore" | "verify" | "already_latest" | "already_stock" | "cancelled" | string;
  targetVersion?: number;
  restoreSource?: FirmwareRestoreSource;
  restore_source?: string;
  baseline_verified?: boolean;
  target?: string;
  build_string?: string;
  force?: boolean;
  display_verified?: boolean;
  display?: { session_id?: string | null; confirmed?: number; dual_confirmed?: number; first_ms?: number | null; dual_active?: boolean; observed_s?: number };
  step?: number;
  total?: number;
  title?: string;
  phase?: string;
  percent?: number;
  detail?: string;
  id?: string;
  kind?: string;
  message?: string;
  details?: FlasherPromptDetails;
  level?: string;
  text?: string;
  summary?: string;
  backup_dir?: string | null;
  snapshot_dir?: string;
  restore_source_label?: string;
  sectors?: number;
  range?: string | null;
  stock_sha256?: string;
  info?: Record<string, any>;
}

interface FlasherState {
  active: boolean;
  writing: boolean;
  mode: "patch" | "restore" | "verify" | null;
  targetVersion?: number;
  restoreSource?: FirmwareRestoreSource;
  force?: boolean;
  step: number;
  total: number;
  title: string;
  prompt: FlasherPrompt | null;
  progress: FlasherProgress | null;
  logs: string[];
  lastResult: FlasherEvent | null;
}

interface FirmwareBackupInfo {
  path: string;
  name: string;
  target: string | null;
  build_string: string | null;
  app_sha256: string | null;
  saved_at: string | null;
  valid: boolean;
  error: string | null;
}

interface FirmwareTargetInfo {
  name: string;
  label?: string;
  build_string: string;
  sha256?: string;
  approved_release_sha256?: string;
  cdn_ready?: boolean;
  ui_pack?: string | null;
  ui_cdn_ready?: boolean;
  hw_verified: boolean;
}

interface FirmwareUpgradeTargetInfo {
  name: string;
  label?: string;
  build_string: string;
}

interface FirmwareProbe {
  activity?: Array<{
    id?: number; at_ms: number; mode?: string; outcome: string; version?: number; build?: string;
    baseline?: boolean; force?: boolean; step?: number; phase?: string; checkpoint?: string;
    dual?: boolean; serialized?: boolean; lost?: boolean; disconnectError?: number;
    stage?: string; code?: string; winerror?: number; confirmed?: number; dual_confirmed?: number;
  }>;
  supported: boolean;
  supports_backup_free_restore?: boolean;
  supports_baseline_restore?: boolean;
  baseline_targets?: Array<{ name: string; build_string: string; stock_shas: string[] }>;
  supports_cloud_fallback?: boolean;
  latest_patch_version?: number;
  latest_flags?: number;
  latest_flags2?: number;
  release_catalog?: Array<{ version: number; flags: number; flags2: number; builds: string[] }>;
  upgrade_target?: FirmwareUpgradeTargetInfo | null;
  fake?: boolean;
  platform?: string;
  scriptFound?: boolean;
  prebuilt_ready?: boolean;
  patch_engine?: "prebuilt" | "toolchain" | string;
  driver_mode?: "winusb" | "native";
  zadig_needed?: boolean;
  zadig_bundled?: boolean;
  toolchain_dir?: string;
  toolchain_ready?: boolean;
  default_backup_dir?: string;
  backups?: FirmwareBackupInfo[];
  dfu_present?: boolean;
  /** Windows PnP problem code when the DFU device is visible only to Windows. */
  dfu_problem?: number | null;
  dfu_error?: string | null;
  aula_hub_running?: boolean;
  supported_targets?: FirmwareTargetInfo[];
  state?: FlasherState;
  error?: string | null;
}

interface FirmwareStartOptions {
  mode: "patch" | "restore" | "verify";
  targetVersion?: 3 | 4 | 5 | 6;
  force?: boolean;
  expectDfu?: boolean;
  restoreSource?: FirmwareRestoreSource;
  backupDir?: string;
}

interface OpenZadigResult extends ActionResult {
  bundled?: boolean;
  exited?: boolean;
  canceled?: boolean;
  busy?: boolean;
}

interface ImportHtmlResult extends ActionResult {
  name?: string;
  path?: string;
  alreadyPresent?: boolean;
  canceled?: boolean;
}

interface AppInfo {
  service: ServiceInfo | null;
  fakeRequested: boolean;
  root: string;
  art: string | null;
  version: string;
  isPrerelease?: boolean;
  updateChannel?: UpdateChannel;
  updateSource?: UpdateSource;
  mirrorHost?: string;
  dataDir: string;
  skillFile: string;
  apiDoc: string;
  customDir: string;
  examplePlugins?: {id: string; name: string; folder: string}[];
  autostartSupported: boolean;
  shots: boolean;
  justUpdated?: boolean;
  updateInfo: UpdateInfo | null;
  updateProgress: UpdateProgress;
  latestFirmwarePatchVersion?: number;
  latestFirmwareFlags?: number;
  latestFirmwareFlags2?: number;
}

interface NeosRuntime {
  version: string;
  root: string;
  helperRoot: string;
  trial: boolean;
  store: ReturnType<typeof import("./shell/store").createStore>;
  rollback: (error: unknown) => void;
  healthy: () => void;
}
interface NeosBridge {
  desktopReady: () => Promise<void>;
  platform: string;
  platformCapabilities(): Promise<PlatformCapabilities>;
  openSystemSettings(pane: PrivacyPane): Promise<ActionResult>;
  requestSystemPermission(pane: PrivacyPane): Promise<PermissionRequestResult>;
  openPermissionGuide(pane: PrivacyPane): Promise<PermissionRequestResult>;
  onMacPermissionsUpdated(cb: (probe: PlatformCapabilities) => void): void;
  info: () => Promise<AppInfo>;
  pickImage: () => Promise<string | null>;
  pickMedia: () => Promise<string | null>;
  pipRefreshSources(): Promise<Array<{id:string, name:string, kind:string, is_pip:boolean}>>;
  importHtml: (filePath?: string) => Promise<ImportHtmlResult>;
  getPathForFile: (file: File) => string;
  pickFile: (extensions?: string[]) => Promise<string | null>;
  pluginConsent: (selection: {folder?: string, id?: string}) => Promise<{
    error?: string, canceled?: boolean, installed?: boolean, id?: string, page?: string, name?: string, started?: boolean
  }>;
  pickFolder: () => Promise<string | null>;
  appSettings: () => Promise<AppSettings>;
  setAppSettings: (changes: Partial<AppSettings>) => Promise<AppSettings>;
  applyThemeChrome: (theme: string) => Promise<void>;
  showItem: (p: string) => Promise<void>;
  openPath: (p: string) => Promise<string>;
  copyAgentPrompt: () => Promise<string>;
  copyText: (text: string) => Promise<ActionResult>;
  checkUpdates: (opts?: { force?: boolean; channel?: UpdateChannel; source?: UpdateSource }) => Promise<UpdateInfo>;
  openUpdateLink: (kind: "download" | "release") => Promise<boolean>;
  openManual: () => Promise<boolean>;
  openExternalUrl: (url: string) => Promise<boolean>;
  installUpdate: () => Promise<InstallUpdateResult>;
  cancelUpdate: () => Promise<ActionResult>;
  onUpdateStatus: (cb: (info: UpdateInfo) => void) => void;
  onUpdateProgress: (cb: (prog: UpdateProgress) => void) => void;
  onOpenUpdateView: (cb: () => void) => void;
  firmwareStatus: () => Promise<FirmwareProbe>;
  firmwareActivity: () => Promise<NonNullable<FirmwareProbe["activity"]>>;
  exportFirmwareTrace: () => Promise<ActionResult & { canceled?: boolean }>;
  firmwareStart: (opts: FirmwareStartOptions) => Promise<ActionResult>;
  firmwareReply: (id: string, action: string) => Promise<ActionResult>;
  firmwareCancel: () => Promise<ActionResult>;
  onFirmwareEvent: (cb: (evt: FlasherEvent) => void) => void;
  openZadig: () => Promise<OpenZadigResult>;
  restartService: () => Promise<ServiceInfo>;
  onServiceExit: (cb: (code: number | null) => void) => void;
  onServiceRestarted: (cb: (info: { service: ServiceInfo; code: number | null }) => void) => void;
}

interface Window {
  neos?: NeosBridge;
  neosGuide?: NeosGuideBridge;
  __shots?: Record<string, any>;
}

/** Main-process connection to the private widget renderer. */
interface RenderBridge {
  url: string;
  token: string;
  capabilities: Record<string, boolean>;
  clearPages(): void;
  close(): void;
}

interface PlatformDeps {
  app: Electron.App;
  Menu: typeof Electron.Menu;
  nativeImage: typeof Electron.nativeImage;
  iconImage(size: number): Electron.NativeImage;
  execPath: string;
  appDir: string;
  execFileSync: typeof import("child_process").execFileSync;
  execFile: typeof import("child_process").execFile;
  shell: Pick<Electron.Shell, "openExternal">;
  systemPreferences?: Pick<Electron.SystemPreferences, "isTrustedAccessibilityClient">;
}

interface PlatformAdapter {
  platformCapabilities(paths: { repo: string, resourcesPath: string, packaged: boolean }): Promise<PlatformCapabilities>;
  openSystemSettings(pane: unknown): Promise<ActionResult>;
  requestSystemPermission(pane: unknown, paths?: { repo: string, resourcesPath: string, packaged: boolean }): Promise<PermissionRequestResult>;
  windowChromeOptions(colors: { overlay: string, symbol: string }): Electron.BrowserWindowConstructorOptions;
  applyTitleBarTheme(win: Electron.BrowserWindow, colors: { overlay: string, symbol: string }): void;
  bringWindowToFront(win: Electron.BrowserWindow): void;
  configurePaths(dataDir: string, homeOverride?: string): void;
  onActivate(showWindow: () => void): void;
  installApplicationMenu(): void;
  trayIcon(): Electron.NativeImage;
  bindTray(tray: Electron.Tray, showWindow: () => void): void;
  adoptDevAutostart(repo?: string): void;
  setDockVisible(visible: boolean): Promise<void> | null;
  isDockHidden(): boolean;
  loginItemSettings(): Electron.LoginItemSettings;
  setAutostart(enabled: boolean): void;
  autostartSupported: boolean;
}
declare function createScreenScene(canvas: HTMLCanvasElement, scene: string, palette: string, clock: boolean): {advance(dt: number): void; feed(): void};

declare const Sortable: {
  create(element: HTMLElement, options: {
    handle: string;
    animation: number;
    onEnd(event: {oldIndex: number; newIndex: number}): void;
  }): {destroy(): void};
};
