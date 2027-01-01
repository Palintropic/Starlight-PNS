import { lazy, useCallback, useEffect, useState, type KeyboardEvent } from 'react';
import ReviewDashboard from './ReviewDashboard';
import LazyPage from './LazyPage';
import SetupWizard from './SetupWizard';
import Login from './Login';
import AccountLink from './AccountLink';
import ChangePassword from './ChangePassword';
import Accounts from './Accounts';
import ModelSettings from './ModelSettings';
import ConfigReload from './ConfigReload';
import PersistentWorlds from './PersistentWorlds';
import Simulate from './Simulate';
import {
  SCOPE_ACCOUNTS,
  SCOPE_OPERATE,
  UNAUTHENTICATED_EVENT,
  fetchAuthSession,
  fetchConfig,
  logout,
  type AuthSession,
  type ConfigStatus,
} from './api';
import { PrincipalProvider } from './PrincipalProvider';
import WorldOverview from './WorldOverview';
import './App.css';

// Carries a code editor bigger than everything else here together, and few visits open it.
const WorldEditor = lazy(() => import('./world/WorldEditor'));

type Tab = 'overview' | 'simulate' | 'review' | 'world' | 'worlds' | 'models' | 'accounts';

// Pivot 表头的文字就是页面标题：W10 的 Pivot 不在内容区再重复一遍。
const TAB_LABEL: Record<Tab, string> = {
  overview: '世界',
  simulate: '模拟',
  review: '审核',
  world: '世界编辑',
  worlds: '持久世界',
  models: '模型',
  accounts: '用户管理',
};

const SSO_ERROR_MESSAGES: Record<string, string> = {
  idp_unavailable: '账户服务暂时连不上，可以先用本地账户登录',
  sso_busy: '现在发起不了 Palintropic 登录，稍后再试，或者先用本地账户登录',
  sso_storage_unavailable: 'PNS 暂时无法完成 Palintropic 登录，请稍后重试',
  no_role: '这个 Palintropic 账户没有 PNS 的权限',
  account_disabled: '这个账户已被 PNS 停用，请联系管理员',
  unknown_role: '这个账户的登录配置需要管理员处理',
  ambiguous_role: '这个账户的登录配置需要管理员处理',
  account_conflict: '这个账户的登录配置需要管理员处理',
};

function App() {
  const [tab, setTab] = useState<Tab>('overview');
  const [session, setSession] = useState<AuthSession | null>(null);
  const [sessionError, setSessionError] = useState<string | null>(null);
  const [config, setConfig] = useState<ConfigStatus | null>(null);
  const [configError, setConfigError] = useState<string | null>(null);
  const [managingLink, setManagingLink] = useState(false);
  const [linkComplete, setLinkComplete] = useState(() => new URLSearchParams(window.location.search).get('account_linked') === '1');
  const [changingPassword, setChangingPassword] = useState(false);
  const [ssoError, setSsoError] = useState(() => {
    const category = new URLSearchParams(window.location.search).get('sso_error');
    if (!category) return null;
    return Object.hasOwn(SSO_ERROR_MESSAGES, category)
      ? SSO_ERROR_MESSAGES[category]
      : '登录没有完成，请重试';
  });

  useEffect(() => {
    const url = new URL(window.location.href);
    if (url.searchParams.has('sso_error') || url.searchParams.has('account_linked')) {
      url.searchParams.delete('account_linked');
      url.searchParams.delete('sso_error');
      window.history.replaceState(window.history.state, '', url.pathname + url.search + url.hash);
    }
  }, []);

  const loadSession = useCallback(() => {
    setSessionError(null);
    fetchAuthSession()
      .then(setSession)
      .catch((e) => setSessionError(e instanceof Error ? e.message : '读取会话状态失败'));
  }, []);

  useEffect(() => {
    loadSession();
  }, [loadSession]);

  // 任何一条请求撞上 401 都把界面退回登录：会话过期是随时可能发生的事
  // （服务器重启过、TTL 到了、别处登出了、账户被停用或改了权限），而
  // "什么都加载不出来但不说为什么"是最难查的那种坏法。
  useEffect(() => {
    const handler = () => {
      setSession((current) =>
        current ? { ...current, authenticated: false, principal: null } : current,
      );
      setConfig(null);
      setSsoError(null);
    };
    window.addEventListener(UNAUTHENTICATED_EVENT, handler);
    return () => window.removeEventListener(UNAUTHENTICATED_EVENT, handler);
  }, []);

  const authenticated = session !== null && (!session.auth_required || session.authenticated);
  const principal = authenticated ? session?.principal ?? null : null;
  const scopes = principal?.scopes ?? [];
  const canOperate = scopes.includes(SCOPE_OPERATE);
  const canManageAccounts = scopes.includes(SCOPE_ACCOUNTS);

  // 只读账户没有"模拟"、"模型"和"用户管理"这几个页签。当前停在一个自己已经没权限的
  // 页签上时把它拨回来——否则换账户之后会停在一个空白页上。
  useEffect(() => {
    if (!authenticated) return;
    if (tab === 'simulate' && !canOperate) setTab('worlds');
    if ((tab === 'accounts' || tab === 'models') && !canManageAccounts) setTab('worlds');
  }, [authenticated, tab, canOperate, canManageAccounts]);

  const loadConfig = useCallback(() => {
    setConfigError(null);
    fetchConfig()
      .then(setConfig)
      .catch((e) => setConfigError(e instanceof Error ? e.message : '加载配置失败'));
  }, []);

  // 配置要等到确认能进来之后再取：没登录时取它只会拿到一条 401，然后把一个
  // 本该显示登录框的界面变成一条错误信息。
  useEffect(() => {
    if (authenticated) loadConfig();
  }, [authenticated, loadConfig]);

  const handleLogout = () => {
    setSsoError(null);
    logout()
      .then(setSession)
      .catch(() => loadSession());
  };

  const ssoNotice = ssoError && <p className="auth-error" role="alert">{ssoError}</p>;

  if (sessionError) {
    return (
      <div className="state-msg error">
        {ssoNotice}
        {sessionError}
        <button className="btn btn-accent" onClick={loadSession}>重试</button>
      </div>
    );
  }

  if (session === null) {
    return <div className="state-msg">加载中…</div>;
  }

  if (!authenticated) {
    return (
      <Login
        onDone={() => {
          setManagingLink(false);
          setLinkComplete(false);
          setSsoError(null);
          loadSession();
        }}
        ssoNotice={ssoNotice || (linkComplete && <p role="status">账户已绑定。现在可以用任一方式登录同一个账户。</p>)}
        ssoEnabled={session.sso_enabled}
        ssoLogoutIncomplete={session.sso_signed_out === false}
      />
    );
  }

  if (managingLink && principal?.login === 'password' && session.sso_enabled) {
    return <AccountLink username={principal.username} linked={session.linked_sso_username}
      onCancel={() => setManagingLink(false)} onUnlinked={() => { setManagingLink(false); loadSession(); }} />;
  }

  if (changingPassword) {
    return (
      <ChangePassword
        username={principal?.username ?? ''}
        onDone={() => {
          setChangingPassword(false);
          setSsoError(null);
          loadSession();
        }}
        onCancel={() => setChangingPassword(false)}
      />
    );
  }

  if (configError) {
    return (
      <div className="state-msg error">
        {ssoNotice}
        {configError}
        <button className="btn btn-accent" onClick={loadConfig}>重试</button>
      </div>
    );
  }

  if (config === null) {
    return <div className="state-msg">加载中…</div>;
  }

  if (!config.has_key && config.source !== 'panel' && session.mode !== 'production') {
    return <SetupWizard onDone={loadConfig} ssoNotice={ssoNotice} />;
  }

  const tabs: Tab[] = [
    'overview',
    ...(canOperate ? (['simulate'] as const) : []),
    'review',
    'world',
    'worlds',
    ...(canManageAccounts ? (['models', 'accounts'] as const) : []),
  ];

  // Pivot 表头支持左右方向键切换，和 UWP 的 Pivot 一致。
  const onPivotKey = (event: KeyboardEvent) => {
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
    const step = event.key === 'ArrowRight' ? 1 : -1;
    const next = tabs[(tabs.indexOf(tab) + step + tabs.length) % tabs.length];
    setTab(next);
    document.getElementById(`pivot-${next}`)?.focus();
  };

  return (
    <PrincipalProvider principal={principal}>
      <div className="shell">
        <header className="pivot">
          <div className="pivot-title">Nightcord Sanctuary</div>
          <nav className="pivot-headers" role="tablist" aria-label="后台功能" onKeyDown={onPivotKey}>
            {tabs.map((t) => (
              <button
                key={t}
                id={`pivot-${t}`}
                role="tab"
                aria-selected={tab === t}
                tabIndex={tab === t ? 0 : -1}
                className={`pivot-header-item${tab === t ? ' selected' : ''}`}
                onClick={() => setTab(t)}
              >
                {TAB_LABEL[t]}
              </button>
            ))}
          </nav>
        </header>
        {ssoNotice}
        {config.lines_usable === false && (
          <div className="auth-error" role="alert">
            <span>
              {config.siwc_problem || '当前生效的模型凭据不可用，请重新登录或切换回 API Key 线路。'}
            </span>
            {canManageAccounts && tab !== 'models' && (
              <>
                {' '}
                <button className="btn" onClick={() => setTab('models')}>前往模型设置</button>
              </>
            )}
          </div>
        )}
        <main className="pivot-item" role="tabpanel" aria-labelledby={`pivot-${tab}`} key={tab}>
          {tab === 'overview' ? <WorldOverview /> : tab === 'simulate' && canOperate ? <Simulate /> : tab === 'review' ? <ReviewDashboard /> : tab === 'world' ? <LazyPage><WorldEditor /></LazyPage> : tab === 'accounts' && canManageAccounts ? <Accounts /> : tab === 'models' && canManageAccounts ? <ModelSettings /> : <PersistentWorlds />}
        </main>
        <footer className="command-bar">
          <span className="command-bar-account" title={principal ? `principal ${principal.principal_id}` : undefined}>{principal ? `${principal.username} · ${principal.role}` : null}</span>
          <div className="command-bar-commands">
            {canOperate ? <ConfigReload /> : null}
            {session.sso_enabled && principal?.login === 'password' &&
              <button className="command" onClick={() => setManagingLink(true)}>
                {session.linked_sso_username ? '管理 Palintropic 绑定' : '绑定 Palintropic 账户'}
              </button>}
            {principal?.via === 'session' && principal.login !== 'sso' ? <button className="command" onClick={() => setChangingPassword(true)}>修改密码</button> : null}
            {session.auth_required ? <button className="command" onClick={handleLogout} title="作废当前会话">登出</button> : null}
          </div>
        </footer>
      </div>
    </PrincipalProvider>
  );
}

export default App;
