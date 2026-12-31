import type { Decision, DecisionMap, DecisionValue, Turn } from './types';
import type { FactsResponse, ScenesMap } from './world/types';

/** 一次失败的请求。`category` 是后端给的稳定类别，UI 可以据此决定说什么。 */
export class ApiError extends Error {
  readonly status: number;
  readonly category: string | null;
  /** `{category, message, ...}` 形状的 detail 原样留着，调用点要取其它字段（比如账户 id）。 */
  readonly detail: Record<string, unknown> | null;

  constructor(
    message: string,
    status: number,
    category: string | null,
    detail: Record<string, unknown> | null = null,
  ) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.category = category;
    this.detail = detail;
  }
}

/** 从 FastAPI 的 `detail` 里取一句能给人看的话。
 *
 * detail 有三种形状，三种都要认：旧路由给字符串；持久世界路由给
 * `{category, message}`；请求体校验失败给一个数组。认不出来就退回状态行，
 * 绝不把 `[object Object]` 摆到后台上。
 */
function describe(detail: unknown): { message: string | null; category: string | null } {
  if (typeof detail === 'string' && detail) return { message: detail, category: null };
  if (Array.isArray(detail)) {
    const parts = detail
      .map((item) =>
        item && typeof item === 'object' && typeof (item as { msg?: unknown }).msg === 'string'
          ? (item as { msg: string }).msg
          : null,
      )
      .filter((part): part is string => part !== null);
    return { message: parts.length ? parts.join('；') : null, category: 'invalid_request' };
  }
  if (detail && typeof detail === 'object') {
    const record = detail as { message?: unknown; category?: unknown };
    return {
      message: typeof record.message === 'string' ? record.message : null,
      category: typeof record.category === 'string' ? record.category : null,
    };
  }
  return { message: null, category: null };
}

/** 会话失效时全局广播一次。
 *
 * 每个调用点各自处理 401 的话，总会漏掉一两个，于是后台会停在一个"什么都
 * 加载不出来"的页面上，而真正的原因（会话过期了）没人说出来。广播让这件事
 * 只有一处判断、一处反应。
 */
export const UNAUTHENTICATED_EVENT = 'pns:unauthenticated';

async function json<T>(res: Response, options: { authRoute?: boolean } = {}): Promise<T> {
  if (!res.ok) {
    // 服务器出错时正文不一定是 JSON（代理的 502、断掉的连接、静态兜底页）。
    // 解析失败就用状态行，别让一次 SyntaxError 盖住真正的错误。
    const body = await res.json().catch(() => null);
    const detail = body && (body as { detail?: unknown }).detail;
    const { message, category } = describe(detail);
    // 登录接口自己的 401 是"这次密码不对"，不是"会话没了"——广播它会把用户
    // 从登录框上弹走，然后什么也没发生。
    //
    // 判据是调用点显式传进来的，不是从 res.url 反推的：`Response.url` 在
    // 某些环境下是空串，而一个"多数时候对"的判据会在最难复现的那一次出错。
    if (res.status === 401 && !options.authRoute) {
      window.dispatchEvent(new CustomEvent(UNAUTHENTICATED_EVENT));
    }
    const record =
      detail && typeof detail === 'object' && !Array.isArray(detail)
        ? (detail as Record<string, unknown>)
        : null;
    throw new ApiError(message || `${res.status} ${res.statusText}`, res.status, category, record);
  }
  return res.json() as Promise<T>;
}

// ─── 账户与会话（DEPLOY-1 / AUTH-1）────────────────────────────────────
//
// 凭据**只**在提交那一刻经过浏览器，换成一张 HttpOnly Cookie 之后就不再出现
// 在前端任何地方：不写 localStorage、不进 URL、不进构建产物。所以这里没有、
// 也不该有任何"记住密码"的东西。
//
// `PNS_ADMIN_TOKEN` 不在这条路上：那是 break-glass / 自动化用的 bearer，
// 浏览器登录只认用户名 + 密码。

/** 权限名。服务端的 scope 词汇，前端只用来决定显示什么。 */
export const SCOPE_READ = 'read';
export const SCOPE_OPERATE = 'operate';
export const SCOPE_ACCOUNTS = 'accounts:manage';

/** 当前请求认下来的主体。`kind: 'service'` 是 break-glass 或开放的开发服务器。 */
export interface AuthPrincipal {
  principal_id: string;
  username: string;
  kind: string;
  role: string;
  scopes: string[];
  /** 'session' | 'bearer' | 'open-development' */
  via: string;
  login?: 'password' | 'sso' | null;
}

export interface AuthSession {
  /** 'production' | 'development' */
  mode: string;
  /** 这台服务器要不要凭据。false 表示它是一台没配账户也没配 token 的开发服务器。 */
  auth_required: boolean;
  authenticated: boolean;
  principal: AuthPrincipal | null;
  sso_enabled?: boolean;
  linked_sso_username?: string | null;
  sso_logout_url?: string | null;
  sso_signed_out?: boolean;
}

export const fetchAuthSession = (): Promise<AuthSession> =>
  fetch('/api/auth/session').then((res) => json(res, { authRoute: true }));

export const login = (username: string, password: string): Promise<AuthSession> =>
  fetch('/api/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, password }),
  }).then((res) => json(res, { authRoute: true }));

export function updateSsoLink(password: string, action: 'link' | 'unlink'): Promise<{ url?: string }> {
  return fetch(`/api/auth/sso/${action}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ password }),
  }).then(res => json(res, { authRoute: true }));
}

export function followSsoLogout(
  session: AuthSession,
  navigate: (url: string) => void = (url) => window.location.assign(url),
): AuthSession {
  if (session.sso_logout_url) {
    try { navigate(session.sso_logout_url); }
    catch { return { ...session, sso_signed_out: false }; }
  }
  return session;
}

export const logout = (): Promise<AuthSession> =>
  fetch('/api/auth/logout', { method: 'POST' })
    .then((res) => json<AuthSession>(res, { authRoute: true }))
    .then((session) => followSsoLogout(session));

/** 改自己的密码。**成功之后当前会话也没了**，服务端不会补发新的。 */
export const changePassword = (
  currentPassword: string,
  newPassword: string,
): Promise<AuthSession> =>
  fetch('/api/auth/password', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ current_password: currentPassword, new_password: newPassword }),
  }).then((res) => json(res, { authRoute: true }));

// ─── 账户管理（AUTH-1，需要 accounts:manage）──────────────────────────

export interface Account {
  principal_id: string;
  username: string;
  kind: string;
  role: string;
  scopes: string[];
  enabled: boolean;
  created_at: string;
  updated_at: string;
  /** 这次操作踢掉了几张会话。只在改权威/重置密码的响应里出现。 */
  revoked_sessions?: number;
  sso?: { linked_to?: string | null; email: string | null; display_name: string | null; last_login_at: string } | null;
}

export interface AuditRecord {
  sequence: number;
  occurred_at: string;
  actor_principal_id: string | null;
  target_principal_id: string | null;
  actor_username: string | null;
  target_username: string | null;
  action: string;
  result: string;
  detail: Record<string, unknown>;
}

/** 建服务账户 / 换 token 的响应。`token` 只在这一次响应里出现，之后谁也取不回。 */
export interface IssuedServiceToken extends Account {
  token: string;
}

const accountPath = (principalId: string) =>
  `/api/accounts/${encodeURIComponent(principalId)}`;

export const fetchAccounts = (): Promise<{ users: Account[]; services?: Account[] }> =>
  fetch('/api/accounts').then((res) => json(res));

export const createServiceAccount = (username: string): Promise<IssuedServiceToken> =>
  fetch('/api/accounts/services', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username }),
  }).then((res) => json(res));

export const rotateServiceToken = (principalId: string): Promise<IssuedServiceToken> =>
  fetch(`${accountPath(principalId)}/token`, { method: 'POST' }).then((res) => json(res));

export const deleteServiceAccount = (principalId: string): Promise<Account> =>
  fetch(accountPath(principalId), { method: 'DELETE' }).then((res) => json(res));

export const fetchAuditRecords = (limit = 200): Promise<{ records: AuditRecord[] }> =>
  fetch(`/api/accounts/audit?limit=${limit}`).then((res) => json(res));

export const createAccount = (
  username: string,
  password: string,
  role: string,
): Promise<Account> =>
  fetch('/api/accounts', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, password, role }),
  }).then((res) => json(res));

export const setAccountRole = (principalId: string, role: string): Promise<Account> =>
  fetch(`${accountPath(principalId)}/role`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ role }),
  }).then((res) => json(res));

export const setAccountEnabled = (
  principalId: string,
  enabled: boolean,
): Promise<Account> =>
  fetch(`${accountPath(principalId)}/enabled`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ enabled }),
  }).then((res) => json(res));

export const resetAccountPassword = (
  principalId: string,
  password: string,
): Promise<Account> =>
  fetch(`${accountPath(principalId)}/password`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ password }),
  }).then((res) => json(res));

export const fetchTurns = (): Promise<Turn[]> =>
  fetch('/api/review/turns').then((res) => json(res));

export const fetchDecisions = (): Promise<DecisionMap> =>
  fetch('/api/review/decisions').then((res) => json(res));

export const submitDecision = (
  turn: Turn,
  decision: DecisionValue,
  note?: string,
): Promise<Decision> =>
  fetch('/api/review/decision', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      session_id: turn.session_id,
      turn: turn.turn,
      character: turn.character,
      decision,
      note: note ?? null,
    }),
  }).then((res) => json(res));

// ─── World Editor ─────────────────────────────────────────────────────

export const fetchWorldScenes = (): Promise<ScenesMap> =>
  fetch('/api/world/scenes').then((res) => json(res));

export const saveWorldScenes = (scenes: ScenesMap): Promise<ScenesMap> =>
  fetch('/api/world/scenes', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(scenes),
  }).then((res) => json(res));

export const fetchWorldScenesSource = (): Promise<{ source: string }> =>
  fetch('/api/world/scenes/source').then((res) => json(res));

export const saveWorldScenesSource = (source: string): Promise<{ source: string }> =>
  fetch('/api/world/scenes/source', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ source }),
  }).then((res) => json(res));

export const fetchWorldFacts = (): Promise<FactsResponse> =>
  fetch('/api/world/facts').then((res) => json(res));

export const saveWorldFacts = (facts: Record<string, string>): Promise<FactsResponse> =>
  fetch('/api/world/facts', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ facts }),
  }).then((res) => json(res));

export const fetchWorldFactsSource = (): Promise<{ source: string }> =>
  fetch('/api/world/facts/source').then((res) => json(res));

export const saveWorldFactsSource = (source: string): Promise<{ source: string }> =>
  fetch('/api/world/facts/source', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ source }),
  }).then((res) => json(res));

// ─── Setup / Config ────────────────────────────────────────────────────

export interface ConfigStatus {
  has_key: boolean;
  lines_usable?: boolean;
  source?: string;
  siwc_problem?: string | null;
  model: string;
  generator_model: string;
  evaluator_model: string;
  api_format: string;
  default_scene: string;
}

export interface ProviderOption {
  name: string;
  models: string[];
}

export const fetchConfig = (): Promise<ConfigStatus> =>
  fetch('/api/config').then((res) => json(res));

export const fetchConfigProviders = (): Promise<Record<string, ProviderOption>> =>
  fetch('/api/config/providers').then((res) => json(res));

export const submitConfig = (
  providerKey: string,
  generatorModel: string,
  evaluatorModel: string,
  apiKey: string,
): Promise<{ configured: boolean }> =>
  fetch('/api/config', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      provider_key: providerKey,
      model: generatorModel,
      generator_model: generatorModel,
      evaluator_model: evaluatorModel,
      api_key: apiKey,
    }),
  }).then((res) => json(res));

// ─── 配置重载边界 ──────────────────────────────────────────────────────

export interface RegistrySummary {
  revision: number;
  built_at: string;
  pack: string;
  scene_count: number;
  default_scene: string;
  fact_count: number;
  character_count: number;
  ready_characters: string[];
}

export interface ReloadResult {
  status: 'ok' | 'failed' | 'busy';
  revision: number;
  finished_at: string;
  stopped_sessions: string[];
  pending_sessions: string[];
  error: string | null;
  registry: RegistrySummary | null;
}

export interface ReloadStatus {
  reloading: boolean;
  stop_timeout: number;
  accepting_sessions: boolean;
  live_sessions: string[];
  registry: RegistrySummary | null;
  last_reload: ReloadResult | null;
}

export const fetchReloadStatus = (): Promise<ReloadStatus> =>
  fetch('/api/config/reload').then((res) => json(res));

export const reloadConfig = (): Promise<ReloadResult> =>
  fetch('/api/config/reload', { method: 'POST' }).then((res) => json(res));

// ─── 持久世界（WEB-1）──────────────────────────────────────────────────
//
// 字段名与后端 P12 的状态词汇一一对应，一个都不为了 UI 好看而改名。
// `null` 与 `false` 不是一回事：本进程没开着的世界，它的 running / dirty /
// clean 是**不知道**（null），不是"否"。

export interface WorldOwner {
  world_id: string;
  pid: number;
  host: string;
  acquired_at: string;
  renewed_at: string;
  state: string;
}

export interface WorldCheckpointPolicy {
  every_boundaries: number | null;
  min_interval_seconds: number;
  on_close: boolean;
}

/** 时钟 worker 的节拍与单次 Start 的额度。服务器侧配置，浏览器只能读。 */
export interface WorldDriverCadence {
  interval_seconds: number;
  /** 模拟时间相对现实时间的倍率。生产恒为 1。 */
  rate: number;
  max_steps_per_iteration: number;
  fault_threshold: number;
  stop_timeout_seconds: number;
  max_activations_per_run: number;
}

/** **这一份**授权的额度。
 *
 * 不续额（`renewal` 为 null）时一次 Start 一份，用完了认知以 run_budget_exhausted
 * 关闭，再按一次 Start 就重置。带续额策略时是"每个世界日最多 limit 次"：
 * used / remaining 是这一天的，`renews_at` 到了续满，直到 Stop 或重启（COG-1）。
 */
export interface WorldRunBudget {
  /** 三个都为 null = 不限额（Start 没给上限）。还没 Start 时是 Start 会给的配置值。 */
  limit: number | null;
  used: number | null;
  remaining: number | null;
  /** 续额策略 id；null = 这份额度不续。 */
  renewal?: string | null;
  /** 下一次续满的模拟时刻。Stop / 还没 Start / 不续额时为 null。有值不承诺到时能调用模型。 */
  renews_at?: string | null;
  /** 这一天额度的起点（Start 或上一次续额）。 */
  day_start?: string | null;
}

/** 这个世界**一生**的动作用量与上限。
 *
 * 用量从耐久的 Agency 日志推导，所以重启和恢复都换不来新的额度。`cap` 为
 * null 表示读不出上限（不知道），不表示没有上限。
 */
export interface WorldActionUsage {
  committed: number | null;
  cap: number | null;
  remaining: number | null;
}

/** 上一次 tick 的样子。失败的那次只有 `failed`。 */
export interface WorldDriverTick {
  failed: boolean;
  from_clock: string | null;
  to_clock: string | null;
  minutes: number | null;
  due: number | null;
  processed: number | null;
  outcomes: Record<string, number>;
  checkpoint_revision: number | null;
}

/** 时钟 worker 与认知此刻的样子（WORLD-1）。
 *
 * 它跟 P12 的 `running` 是两件事：`running` 说的是"这个世界的运行时还接不接受
 * 写入"，`state` 说的是"服务器会不会替角色花模型调用"。running=true 而
 * state='stopped' 就是"时间在走、没人做决定"——新建和恢复之后的默认状态，因为
 * 自动模型调用是 opt-in。时间本身走没走看 `clock_state`。
 *
 * Stop 是一次认知时间线转换，不等任何线程，所以 `stopping` 恒为 false。
 */
export interface WorldDriverStatus {
  world_id: string;
  state: string;
  running: boolean;
  stopping: boolean;
  stopped: boolean;
  stop_reason: string | null;
  exit_reason: string | null;
  ticks: number;
  failures: number;
  consecutive_failures: number;
  last_error: string | null;
  last_tick_at: string | null;
  last_tick: WorldDriverTick | null;
  next_due_at: string | null;
  cadence: WorldDriverCadence;
  /** 按 Start 重置的那道边界。 */
  run_budget: WorldRunBudget;
  /** 跟着世界一辈子的那道边界。 */
  world_actions: WorldActionUsage;
  worker_alive: boolean;
  worker_exit_reason: string | null;
  /** catching_up / healthy / faulted */
  clock_state: string | null;
  /** 现实时间换算出的此刻比世界时钟超前多少模拟分钟（负数：现实时钟落后）。 */
  clock_lag_minutes: number | null;
  last_clock_progress: string | null;
  fault_since: string | null;
  last_clock_error: string | null;
  cognition_available: boolean;
  /** 认知不可用的全部原因（not_started / operator_paused / fault …）。 */
  cognition_causes: string[];
  /** ChatGPT 套餐线路的闸门；不走套餐线路的世界是 null，旧服务器没有。 */
  usage_pause?: UsagePause | null;
}

/** ChatGPT 套餐线路的闸门（COG-2）。 */
export interface UsagePause {
  /** open / paused / probing */
  state: string;
  /** usage_limited / not_eligible / failures / quota_blocked / quota_high */
  reason: string | null;
  since: string | null;
  next_probe_at: string | null;
  state_error: boolean;
  quota: {
    /** allowed / blocked / unknown */
    state: string;
    /** observe = 只展示；enforce = 会据此暂停 */
    control: string;
    read_at: string | null;
    five_hour_percent: number | null;
    weekly_percent: number | null;
  } | null;
  /** 今天安排说几次；只展示额度、没 Start 时是 null，旧服务器没有。 */
  pace?: {
    target: number;
    /** 世界时间 23:00 之前最多几次。 */
    daytime: number;
    /** 到此刻一共放出几次。旧服务器没有这项和 resumes_at。 */
    released?: number;
    used: number;
    night: boolean;
    /** 放出的用完了，在等下一段、深夜或明天。 */
    holding: boolean;
    /** 等到什么时候（世界时间）；没在等是 null。 */
    resumes_at?: string | null;
    /** quota = 按周额度算；fallback = 没有可信读数，用固定次数。 */
    source: string;
  } | null;
}

/** 「记录安静的分钟」开关（WORLD-1 存档增长设计 §3）。 */
export interface QuietTimeEvents {
  /** true = 每个时钟步都记一条时间事件（默认）；false = 安静的步不记。 */
  record: boolean;
  /** 当前值从哪一刻起生效；从没拨过是 null。 */
  since_sim: string | null;
  since_wall: string | null;
  flips: number;
}

/** 存档在磁盘上占了多少、分成了几卷。 */
export interface ArchiveFootprint {
  total_bytes: number;
  world_bytes: number | null;
  segments: number;
  sealed_events: number;
  sealed_bytes: number;
  active_events: number;
}

/** 一个登记过作息、此刻不能被作息驱动的居民（CONTENT-4）。 */
export interface HeldSubject {
  subject: string;
  character_id: string;
  /** pending / declined / deferred / missing_definition / adopted_absent */
  reason: string;
  conflict_id: string | null;
  conflict_status: string | null;
}

/** 世界打开着、却因为作息内容待决而不运行。 */
export interface WorldHeld {
  reason: string;
  subjects: HeldSubject[];
}

export interface PersistentWorldStatus {
  world_id: string;
  session_id: string | null;
  revision: number | null;
  durable_revision: number | null;
  dirty: boolean | null;
  closed: boolean | null;
  clean: boolean | null;
  /** 本进程此刻持有这个世界。它不回答"别的进程是不是拥有它"。 */
  owned: boolean;
  owner: WorldOwner | null;
  /** 上一个拥有者**崩掉**时留下的记录；干净释放过的世界这里是 null。 */
  recovered_from: WorldOwner | null;
  last_saved_at: string | null;
  last_checkpoint_reason: string | null;
  durable: boolean | null;
  directory_synced: boolean | null;
  last_error: string | null;
  error: string | null;
  residue: string[];
  running: boolean | null;
  stop_reason: string | null;
  /** 作息内容待决、运行时已终局停止。正常世界和没开着的世界都是 null。 */
  held: WorldHeld | null;
  clock: string | null;
  archive_path: string | null;
  boundaries_since_checkpoint: number | null;
  policy: WorldCheckpointPolicy | null;
  /** 没有存档、或存档读不出来时是 null。 */
  quiet_time_events: QuietTimeEvents | null;
  archive: ArchiveFootprint | null;
  /** `null` = 这个世界没有在本进程里开着。开着的世界一定有时钟 worker。 */
  autonomy: WorldDriverStatus | null;
}

const worldPath = (worldId: string) =>
  `/api/persistent-worlds/${encodeURIComponent(worldId)}`;

export const fetchPersistentWorlds = (): Promise<{ worlds: PersistentWorldStatus[] }> =>
  fetch('/api/persistent-worlds').then((res) => json(res));

export const fetchPersistentWorld = (worldId: string): Promise<PersistentWorldStatus> =>
  fetch(worldPath(worldId)).then((res) => json(res));

export const createPersistentWorld = (
  worldId: string,
  scene: string,
  characters: string[],
): Promise<PersistentWorldStatus> =>
  fetch('/api/persistent-worlds', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ world_id: worldId, scene, characters }),
  }).then((res) => json(res));

/** 按正式世界的规则开局（WORLD-1「夜明け前」）。请求体为空：身份、时区、开局时刻都在服务器侧。 */
export const bootstrapFormalWorld = (worldId: string): Promise<PersistentWorldStatus> =>
  fetch(`${worldPath(worldId)}/bootstrap`, { method: 'POST' }).then((res) => json(res));

export const restorePersistentWorld = (worldId: string): Promise<PersistentWorldStatus> =>
  fetch(`${worldPath(worldId)}/restore`, { method: 'POST' }).then((res) => json(res));

export const checkpointPersistentWorld = (worldId: string): Promise<PersistentWorldStatus> =>
  fetch(`${worldPath(worldId)}/checkpoint`, { method: 'POST' }).then((res) => json(res));

export const closePersistentWorld = (worldId: string): Promise<PersistentWorldStatus> =>
  fetch(`${worldPath(worldId)}/close`, { method: 'POST' }).then((res) => json(res));

/**
 * 开始自动推这个世界。**唯一**会让服务器自己花 API 额度的入口。
 * `allowance` 是这次 Start 的额度 N；不给就用服务器配置的默认值。
 */
export const startWorldAutonomy = (
  worldId: string,
  allowance?: number,
): Promise<PersistentWorldStatus> =>
  fetch(`${worldPath(worldId)}/autonomy/start`, {
    method: 'POST',
    ...(allowance === undefined
      ? {}
      : {
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ allowance }),
        }),
  }).then((res) => json(res));

/** 请驱动暂停。可重启，不关闭世界。 */
export const stopWorldAutonomy = (worldId: string): Promise<PersistentWorldStatus> =>
  fetch(`${worldPath(worldId)}/autonomy/stop`, { method: 'POST' }).then((res) => json(res));

/** 拨「记录安静的分钟」。只影响之后；拨动本身记进运维账本并立即存盘。 */
export const setQuietTimeEvents = (
  worldId: string,
  record: boolean,
): Promise<PersistentWorldStatus> =>
  fetch(`${worldPath(worldId)}/quiet-time-events`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ record }),
  }).then((res) => json(res));

// ── 世界概览（只读）─────────────────────────────────────────────────────
//
// World History 这一层：客观记录，不是任何居民的经历或记忆。只有开着的世界才有。

export type ResidentAvailability = 'available' | 'busy' | 'asleep';

export interface OverviewResident {
  id: string;
  name: string;
  /** 所属团的 unit id；内容包里已经没有这个角色时是 null。 */
  unit: string | null;
  /** 没有物理位置（只挂在频道上）时是 null。 */
  location_id: string | null;
  /** 模拟时钟，本地世界时间，无时区。 */
  activity: { kind: string; since: string };
  availability: ResidentAvailability;
  /** 远程在场的频道。不是第二个物理位置。 */
  channels: string[];
}

export interface OverviewLocation {
  id: string;
  name: string;
  parent_id: string | null;
}

export interface OverviewChannel {
  id: string;
  name: string;
}

export interface OverviewEvent {
  /** 在整份世界历史里的序号（含被略去的时间推进事件）。 */
  seq: number;
  event_id: string;
  type: string;
  at: string;
  scope: string;
  actor: string | null;
  participants: string[];
  location_id: string | null;
  channel_id: string | null;
  payload: Record<string, unknown>;
}

export interface WorldOverview {
  world_id: string;
  clock: string;
  revision: number;
  autonomy: WorldDriverStatus | null;
  residents: OverviewResident[];
  locations: OverviewLocation[];
  channels: OverviewChannel[];
  /** 最近的非时间推进事件，旧的在前。 */
  events: OverviewEvent[];
  total_events: number;
  first_event_at: string | null;
  /** 从这个序号（含）起的台词，在场名单在提交时核对过；之前的没有。null = 从未核对。 */
  speech_occupancy_checked_from: number | null;
}

const isStringOrNull = (value: unknown): value is string | null =>
  value === null || typeof value === 'string';

const isPlainObject = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

/**
 * 只留形状符合 `OverviewEvent` 的事件，其余丢掉。
 *
 * 服务器的 response_model 现在保证这些字段都在；这里是在取回的那一处统一
 * 设防，而不是让每个用到 `at` / `participants` / `payload` 的组件各自判断。
 * 一条畸形事件只会让它自己消失，不会让整张时间线崩掉。
 */
export function keepWellFormedEvents(events: unknown): OverviewEvent[] {
  if (!Array.isArray(events)) return [];
  return events.filter(
    (e): e is OverviewEvent =>
      isPlainObject(e) &&
      typeof e.seq === 'number' &&
      Number.isFinite(e.seq) &&
      typeof e.event_id === 'string' &&
      typeof e.type === 'string' &&
      typeof e.at === 'string' &&
      typeof e.scope === 'string' &&
      isStringOrNull(e.actor) &&
      Array.isArray(e.participants) &&
      e.participants.every((p) => typeof p === 'string') &&
      isStringOrNull(e.location_id) &&
      isStringOrNull(e.channel_id) &&
      isPlainObject(e.payload),
  );
}

export const fetchWorldOverview = (worldId: string, limit = 200): Promise<WorldOverview> =>
  fetch(`${worldPath(worldId)}/overview?limit=${limit}`)
    .then((res) => json<WorldOverview>(res))
    .then((data) => ({ ...data, events: keepWellFormedEvents(data.events) }));

// ── 用量账本（COST-1）────────────────────────────────────────────────────
//
// 全是服务器自己记的账：MiMo 没有余额接口。花费是按本地价目表的估算，
// 拿不到的（没 usage、没定价、失败了不知道扣没扣）单独计数，不算成 0。

export interface UsageBucket {
  calls: number;
  fresh_input: number;
  cache_write: number;
  cache_read: number;
  output: number;
  cost_yuan: number;
  /** 有用量但模型不在价目表里。 */
  unpriced: number;
  /** 拿到了响应但读不出用量。 */
  no_usage: number;
  /** 超时 / 服务器错误：可能已经扣了钱，但没有用量。 */
  billing_uncertain: number;
  failed: number;
  cache_hit_rate: number | null;
}

export type UsageFailure =
  | 'auth'
  | 'payment'
  | 'rate_limited'
  | 'usage_limited'
  | 'bad_request'
  | 'server'
  | 'network'
  | 'unknown'
  | 'unusable'
  | 'truncated';

export interface UsageFailureStreak {
  consecutive: number;
  /** 这一段第一次失败的时刻（UTC ISO）。 */
  since: string | null;
  last_failure: UsageFailure | null;
  alert: boolean;
  alert_threshold: number;
  /** 当前这段连续失败是否已被操作者确认看过；旧服务端没有这个字段。 */
  acknowledged?: boolean;
}

export type UsageServingPath = 'generation' | 'judge';

export interface UsageLineFailureStreak extends UsageFailureStreak {
  card: string | null;
}

export interface FailureStreakAck {
  path?: UsageServingPath;
  card?: string;
  since: string;
  consecutive: number;
  acknowledged_at?: string;
}

export interface UsageBalance {
  anchor: { balance_yuan: number; at: string };
  spent_since_anchor_yuan: number;
  estimated_yuan: number;
  uncounted_calls: number;
  billing_uncertain_calls: number;
  anchor_before_ledger: boolean;
  low: boolean;
  warn_yuan: number;
}

/** 一个计费账户的余额（CFG-1）：只扣归属它的账；非人民币账户不相减。 */
export type AnchorProblem = 'retired' | 'account_recreated' | 'currency_mismatch' | 'malformed';

export interface AccountBalance {
  currency: 'CNY' | 'USD';
  retired: boolean;
  /** 数额是账户原币种。 */
  anchor: { balance: number; currency: string; at: string } | null;
  anchor_problem: AnchorProblem | null;
  spent_since_anchor_yuan: number | null;
  /** 只有人民币账户、锚点有效时才有。 */
  estimated: number | null;
  uncounted_calls: number;
  billing_uncertain_calls: number;
  anchor_before_ledger: boolean | null;
  /** 锚点早于最近一次旧版本 → 新版本的切换（回滚过或刚升级），该对照控制台重填。 */
  anchor_before_switch?: boolean | null;
  low: boolean;
  warn_yuan: number | null;
}

export interface UsageSummary {
  now: string;
  timezone: string;
  /** [第一天, 今天]，北京日期。 */
  days: [string, string];
  total: UsageBucket;
  by_day: Record<string, UsageBucket>;
  by_world: Record<string, UsageBucket>;
  by_path: Record<string, UsageBucket>;
  by_character: Record<string, UsageBucket>;
  by_account?: Record<string, UsageBucket>;
  failure_streak: UsageFailureStreak;
  /** 生成与判分两条生效线各自的连续失败段；旧服务端没有这个字段。 */
  failure_streaks?: Record<'generation' | 'judge', UsageLineFailureStreak>;
  /** The ack endpoint accepts `path` and `card`. Servers that return `failure_streaks`
   *  without this flag only acknowledge the top-level streak. */
  failure_streak_ack_by_line?: boolean;
  /** `env` 账户那一份（旧形状）。 */
  balance: UsageBalance | null;
  /** 每个计费账户一份；旧服务端没有这个字段。 */
  balances?: Record<string, AccountBalance> | null;
  /** 账户目录或锚点文件读不出来：一个余额都没估。 */
  balances_unavailable?: boolean;
  ledger_write_failures: number;
  corrupt_lines: number;
}

export const fetchUsageSummary = (days = 7): Promise<UsageSummary> =>
  fetch(`/api/usage/summary?days=${days}`).then((res) => json(res));

/** 记下某个计费账户"控制台上看到的此刻余额"（余额本身，不是充值额；账户原币种）。 */
export const setBalanceAnchor = (
  balance: number,
  account = 'env',
): Promise<{ account: string; balance: number; currency: string; at: string }> =>
  fetch('/api/usage/balance-anchor', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ account, balance }),
  }).then((res) => json(res));

/** 确认已经看过某条线路当前这段连续失败：记下线路、起点和当时的次数，出现新失败前不再标红。 */
export const acknowledgeFailureStreak = (
  since: string,
  consecutive: number,
  path?: UsageServingPath,
  card?: string | null,
): Promise<FailureStreakAck> =>
  fetch('/api/usage/failure-streak/ack', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(
      path
        ? { path, ...(card ? { card } : {}), since, consecutive }
        : { since, consecutive },
    ),
  }).then((res) => json(res));

// ── 模型卡片与计费账户（CFG-1） ─────────────────────────────────────────

export type ApiFormat = 'anthropic' | 'openai';
export type JudgeThinking = 'auto' | 'off' | 'provider';

/** 展开后的一条生效线路：没有 token，只有"有没有"和够长时的末 4 位。 */
/** 生效线路的协议：面板卡片只能是 ApiFormat，`openai_siwc` 只由内建 siwc 卡片展开出来。 */
export type LineApiFormat = ApiFormat | 'openai_siwc';

export interface ProviderLine {
  /** 出自哪张卡片；`env` = .env 派生，`siwc` = 内建 ChatGPT 套餐。 */
  card: string;
  account: string;
  api_format: LineApiFormat;
  base_url: string;
  model: string;
  has_token: boolean;
  token_hint: string | null;
  judge_thinking: JudgeThinking;
}

/** 一张卡片的公开投影（服务端逐个字段给出，没有 token）。 */
export interface ModelCard {
  id: string;
  name: string;
  account: string;
  api_format: ApiFormat;
  base_url: string;
  model: string;
  has_token: boolean;
  token_hint: string | null;
  judge_thinking: JudgeThinking;
  created_at: string;
  builtin: false;
}

/** 内建的 .env 卡片：只读。.env 本身坏了时 available 为 false，只带 problem。 */
export interface EnvCard {
  id: 'env';
  name: string;
  account: 'env';
  builtin: true;
  available: boolean;
  problem?: string;
  api_format?: ApiFormat;
  base_url?: string;
  model?: string;
  judge_model?: string;
  has_token?: boolean;
  token_hint?: string | null;
}

/**
 * 内建的 ChatGPT 套餐（Sign in with ChatGPT）卡片：只读，连接在服务器上用
 * scripts/siwc_connect.py 完成。服务端从不下发 OAuth token，也不给末四位。
 */
export interface SiwcCard {
  id: 'siwc';
  name: string;
  account: 'siwc';
  builtin: true;
  api_format: 'openai_siwc';
  base_url: string;
  connected: boolean;
  available: boolean;
  has_token: boolean;
  token_hint: null;
  email_hint: string | null;
  expires_at: string | null;
  scopes_ok: boolean;
  model: string;
  problem: string | null;
}

export type JudgeChoice = { follow: 'generation' } | { card: string; model?: string };

export interface ActiveCards {
  /** 卡片 id、`env` 或 `siwc`。 */
  generation: string;
  judge: JudgeChoice;
}

export interface ProviderSettingsView {
  settings: {
    source: 'env' | 'panel';
    cards: ModelCard[];
    env_card: EnvCard;
    /** 旧后端没有这个字段。 */
    siwc_card?: SiwcCard;
    active: ActiveCards;
    generation: ProviderLine;
    judge: ProviderLine;
    generator_model: string;
    evaluator_model: string;
    ooc_threshold: number;
    /** .env 那一套凭据是否完整：不完整时不能直接回滚到旧镜像。 */
    env_complete: boolean;
  };
  config_revision: number;
  quarantined: boolean;
  transaction_pending: boolean;
}

/** 提交的一张卡片。编辑时 token 留空 = 沿用这张卡片已存的。 */
export interface CardInput {
  name: string;
  account: string;
  api_format: ApiFormat;
  base_url: string;
  model: string;
  token: string;
  judge_thinking: JudgeThinking;
}

/** 新建卡片时顺手建一个同 id 的账户（服务端一次编排）。 */
export interface NewAccountInput {
  kind: string;
  currency: 'CNY' | 'USD';
  multiplier: string;
}

export const fetchProviderSettings = (): Promise<ProviderSettingsView> =>
  fetch('/api/settings/provider').then((res) => json(res));

const sendJson = (url: string, method: string, body?: unknown) =>
  fetch(url, {
    method,
    headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });

/** 切换：生成用哪张、判分跟随还是用哪张。卡片原样。 */
export const switchActiveCards = (active: ActiveCards): Promise<ProviderSettingsView> =>
  sendJson('/api/settings/provider/active', 'PUT', active).then((res) => json(res));

/** 新建卡片：只保存、不启用。`account` 省略、带 createAccount 时服务端建同 id 的账户。 */
export const createModelCard = (
  input: Omit<CardInput, 'account'> & { account?: string },
  createAccount?: NewAccountInput,
): Promise<ProviderSettingsView & { card: string; account: string | null }> =>
  sendJson('/api/settings/provider/cards', 'POST', {
    ...input,
    ...(createAccount ? { create_account: createAccount } : {}),
  }).then((res) => json(res));

export const updateModelCard = (id: string, input: CardInput): Promise<ProviderSettingsView> =>
  sendJson(`/api/settings/provider/cards/${encodeURIComponent(id)}`, 'PUT', input).then((res) => json(res));

export const deleteModelCard = (id: string): Promise<ProviderSettingsView> =>
  sendJson(`/api/settings/provider/cards/${encodeURIComponent(id)}`, 'DELETE').then((res) => json(res));

/** 删掉全部卡片，回到 .env。只想换回 .env、留着卡片，点 .env 卡片就行。 */
export const clearModelCards = (): Promise<ProviderSettingsView> =>
  sendJson('/api/settings/provider', 'DELETE').then((res) => json(res));

export interface BillingAccount {
  id: string;
  name: string;
  kind: string;
  balance: 'manual';
  currency: 'CNY' | 'USD';
  multiplier: string;
  created_at: string;
  retired_at?: string;
}

export const fetchBillingAccounts = (): Promise<{ accounts: Record<string, BillingAccount> }> =>
  fetch('/api/settings/accounts').then((res) => json(res));

export interface BillingAccountInput {
  id: string;
  name: string;
  kind: string;
  currency: 'CNY' | 'USD';
  multiplier: string;
}

type BillingAccountWrite = { account: BillingAccount; accounts: Record<string, BillingAccount> };

export const createBillingAccount = (input: BillingAccountInput): Promise<BillingAccountWrite> =>
  fetch('/api/settings/accounts', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(input),
  }).then((res) => json(res));

/** 只能改显示名和倍率；币种、kind 要换就新建账户。 */
export const updateBillingAccount = (
  id: string,
  fields: { name?: string; multiplier?: string },
): Promise<BillingAccountWrite> =>
  fetch(`/api/settings/accounts/${encodeURIComponent(id)}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(fields),
  }).then((res) => json(res));

export const retireBillingAccount = (id: string): Promise<BillingAccountWrite> =>
  fetch(`/api/settings/accounts/${encodeURIComponent(id)}/retire`, { method: 'POST' }).then((res) =>
    json(res),
  );
