// dashboard/src/UsagePanel.tsx — 模型用量与断供提示（COST-1）
//
// 两样东西：
//
//   * `UsageAlert`：一条横幅。模型调用连续失败到阈值时标红（世界此刻是哑的），
//     本地估算余额低于阈值时标黄，账本写不进去时也说一声。放在「世界」页
//     最上面，打开后台第一眼就能看到——10-08 那次欠费哑了 14 小时才被发现。
//   * `UsagePanel`：完整的用量面板，放在持久世界页：今天花了多少、各类 token、
//     缓存命中率、按住民拆开、余额估算和锚点输入。
//
// CFG-1 起余额按计费账户：每个账户一块，只扣归属它的账；锚点也按账户填，数额
// 是账户原币种。非人民币账户只给锚点和"之后花了 ¥x"，不相减。
//
// 这里的每个钱数都是**服务器按本地价目表的估算**：MiMo 没有余额接口，计费
// 有延迟，超时的请求可能扣了钱却没有用量。所以界面上永远写"估算"，并把
// 没算进去的次数一起列出来，而不是给一个看起来很确定的数。
import { useState } from 'react';
import {
  SCOPE_OPERATE,
  acknowledgeFailureStreak,
  setBalanceAnchor,
  type AccountBalance,
  type AnchorProblem,
  type UsageBucket,
  type UsageSummary,
} from './api';
import { useCan } from './principal';
import {
  alertLines,
  beijingMinute,
  notifyUsageSummaryChanged,
  percent,
  tokens,
  useUsageSummary,
  yuan,
  type UsageAlertStreakTarget,
} from './usageAlerts';
import './usage.css';

function UsageAlertLines({ summary }: { summary: UsageSummary }) {
  const canOperate = useCan(SCOPE_OPERATE);
  const [ackingKey, setAckingKey] = useState<string | null>(null);
  const [ackError, setAckError] = useState<string | null>(null);
  const lines = alertLines(summary);

  const ackStreak = (target: UsageAlertStreakTarget) => {
    const key = target.path ?? 'legacy';
    if (ackingKey !== null) return;
    setAckingKey(key);
    setAckError(null);
    const request = target.path
      ? acknowledgeFailureStreak(target.since, target.consecutive, target.path, target.card)
      : acknowledgeFailureStreak(target.since, target.consecutive);
    request
      .then(() => {
        notifyUsageSummaryChanged();
      })
      .catch((e: unknown) => {
        setAckError(e instanceof Error ? e.message : String(e));
      })
      .finally(() => setAckingKey(null));
  };

  return (
    <>
      {lines.map((line) => {
        const target = line.streak;
        const targetKey = target ? (target.path ?? 'legacy') : null;
        return (
          <p
            key={targetKey ? `${line.kind}:${targetKey}` : line.text}
            className={`usage-alert-line ${line.tone}`}
          >
            <span>{line.text}</span>
            {line.kind === 'failure_streak' && canOperate && target ? (
              <button
                type="button"
                className="btn usage-alert-ack"
                disabled={ackingKey !== null}
                onClick={() => ackStreak(target)}
              >
                {ackingKey === targetKey ? '确认中…' : '知道了'}
              </button>
            ) : null}
          </p>
        );
      })}
      {ackError && lines.some((line) => line.kind === 'failure_streak') ? (
        <p className="usage-feedback error">{ackError}</p>
      ) : null}
    </>
  );
}

export function UsageAlert() {
  const { summary } = useUsageSummary(1);
  if (!summary) return null;
  const lines = alertLines(summary);
  if (lines.length === 0) return null;
  return (
    <div className="usage-alert" role="alert">
      <UsageAlertLines summary={summary} />
    </div>
  );
}

function Tile({ label, value, note }: { label: string; value: string; note?: string }) {
  return (
    <div className="usage-tile">
      <span className="usage-tile-label">{label}</span>
      <span className="usage-tile-value">{value}</span>
      {note ? <span className="usage-tile-note">{note}</span> : null}
    </div>
  );
}

const unknownNote = (bucket: UsageBucket): string | undefined => {
  const parts: string[] = [];
  if (bucket.billing_uncertain) parts.push(`${bucket.billing_uncertain} 次可能已扣费但没有用量`);
  if (bucket.no_usage) parts.push(`${bucket.no_usage} 次读不出用量`);
  if (bucket.unpriced) parts.push(`${bucket.unpriced} 次模型未定价`);
  return parts.length ? `另有${parts.join('、')}，没算进去` : undefined;
};

const PROBLEM_TEXT: Record<AnchorProblem, string> = {
  retired: '账户已退役，锚点不再算数',
  account_recreated: '账户被重建过，旧锚点作废，请重新填',
  currency_mismatch: '锚点币种和账户对不上，请重新填',
  malformed: '锚点记录读不出来，请重新填',
};

const money = (value: number, currency: string) =>
  currency === 'CNY' ? yuan(value) : `${value.toFixed(2)} ${currency}`;

function AccountBalanceBlock({ id, account }: { id: string; account: AccountBalance }) {
  const anchor = account.anchor;
  return (
    <div className="usage-account">
      <h5>
        {id}
        <span className="usage-dim">
          {' '}
          {account.currency}
          {account.retired ? '，已退役' : ''}
        </span>
      </h5>
      {anchor === null ? (
        <p className="usage-note">
          {account.anchor_problem ? PROBLEM_TEXT[account.anchor_problem] ?? '锚点不算数' : '还没记过余额'}。
        </p>
      ) : (
        <>
          {account.estimated !== null ? (
            <p className="usage-balance-value">{yuan(account.estimated)}</p>
          ) : null}
          <p className="usage-note">
            从 {beijingMinute(anchor.at)} 记下的 {money(anchor.balance, anchor.currency)}
            {account.estimated !== null ? ' 往下扣了 ' : ' 之后本账户花了 '}
            {yuan(account.spent_since_anchor_yuan ?? 0)}
            {account.estimated === null ? '（币种不同，不相减）' : ''}
            {account.uncounted_calls ? `；${account.uncounted_calls} 次调用没有花费数据，没算进去` : ''}
            {account.billing_uncertain_calls
              ? `（其中 ${account.billing_uncertain_calls} 次可能已经扣了钱）`
              : ''}
            {account.anchor_before_ledger ? '；这个时间早于账本起点，之前的花费没记下来' : ''}
            。计费有延迟，以控制台为准。
          </p>
          {account.anchor_before_switch ? (
            <p className="usage-note caution">
              这个锚点早于最近一次版本切换（回滚过或刚升级），旧版本那段时间按另一套口径估余额，建议对照控制台重新填一次。
            </p>
          ) : null}
        </>
      )}
    </div>
  );
}

export function UsagePanel() {
  const { summary, error, reload } = useUsageSummary(7);
  const canOperate = useCan(SCOPE_OPERATE);
  const [draft, setDraft] = useState('');
  const [anchorAccount, setAnchorAccount] = useState('env');
  const [saving, setSaving] = useState(false);
  const [feedback, setFeedback] = useState<{ kind: 'ok' | 'error'; message: string } | null>(null);

  const draftValue = draft.trim() === '' ? null : Number(draft);
  const draftValid = draftValue !== null && Number.isFinite(draftValue);

  const saveAnchor = () => {
    if (!draftValid || draftValue === null) return;
    setSaving(true);
    setBalanceAnchor(draftValue, anchorAccount)
      .then((saved) => {
        setFeedback({
          kind: 'ok',
          message: `记下了：${saved.account} 此刻余额 ${money(saved.balance, saved.currency)}`,
        });
        setDraft('');
        reload();
      })
      .catch((e: unknown) =>
        setFeedback({ kind: 'error', message: e instanceof Error ? e.message : String(e) }),
      )
      .finally(() => setSaving(false));
  };

  if (error && !summary) return <section className="usage"><p className="usage-error">{error}</p></section>;
  if (!summary) return null;

  const today = summary.by_day[summary.days[1]];
  const week = summary.total;
  const characters = Object.entries(summary.by_character).sort(
    ([, a], [, b]) => b.cost_yuan - a.cost_yuan,
  );
  const balance = summary.balance;
  // 退役了、没锚点、这几天也没花钱的账户不占地方。
  const accounts = Object.entries(summary.balances ?? {}).filter(
    ([id, account]) => !account.retired || account.anchor !== null || summary.by_account?.[id],
  );
  const anchorable = Object.entries(summary.balances ?? {}).filter(([, account]) => !account.retired);
  const anchorCurrency = summary.balances?.[anchorAccount]?.currency ?? 'CNY';

  return (
    <section className="usage">
      <h3>模型用量</h3>
      <UsageAlertLines summary={summary} />

      <div className="usage-tiles">
        <Tile
          label="今天（北京时间）"
          value={today ? yuan(today.cost_yuan) : '¥0'}
          note={today ? `${today.calls} 次调用` : '还没有调用'}
        />
        <Tile label="近 7 天" value={yuan(week.cost_yuan)} note={`${week.calls} 次调用`} />
        <Tile label="新鲜输入" value={tokens(today?.fresh_input ?? 0)} />
        <Tile label="缓存命中" value={tokens(today?.cache_read ?? 0)} />
        <Tile label="输出" value={tokens(today?.output ?? 0)} />
        <Tile label="缓存命中率" value={percent(today?.cache_hit_rate ?? null)} />
      </div>
      {today && unknownNote(today) ? <p className="usage-note">{unknownNote(today)}</p> : null}

      <div className="usage-balance">
        <h4>余额（本地估算）</h4>
        {summary.balances_unavailable ? (
          <p className="usage-note">计费账户目录或余额锚点读不出来，这次一个余额都没估。</p>
        ) : summary.balances ? (
          accounts.map(([id, account]) => <AccountBalanceBlock key={id} id={id} account={account} />)
        ) : balance ? (
          <>
            <p className="usage-balance-value">{yuan(balance.estimated_yuan)}</p>
            <p className="usage-note">
              从 {beijingMinute(balance.anchor.at)} 记下的 {yuan(balance.anchor.balance_yuan)} 往下扣了{' '}
              {yuan(balance.spent_since_anchor_yuan)}
              {balance.uncounted_calls ? `；${balance.uncounted_calls} 次调用没有花费数据，没算进去` : ''}
              {balance.billing_uncertain_calls
                ? `（其中 ${balance.billing_uncertain_calls} 次可能已经扣了钱）`
                : ''}
              {balance.anchor_before_ledger ? '；这个时间早于账本起点，之前的花费没记下来' : ''}
              。MiMo 计费有延迟，以控制台为准。
            </p>
          </>
        ) : (
          <p className="usage-note">还没记过余额。去 MiMo 控制台看一眼，把余额填在下面。</p>
        )}
        {canOperate ? (
          <div className="usage-anchor">
            {anchorable.length > 1 ? (
              <label>
                账户
                <select value={anchorAccount} onChange={(e) => setAnchorAccount(e.target.value)}>
                  {anchorable.map(([id, account]) => (
                    <option key={id} value={id}>
                      {id}（{account.currency}）
                    </option>
                  ))}
                </select>
              </label>
            ) : null}
            <label>
              控制台上此刻的余额（{anchorCurrency === 'CNY' ? '元' : anchorCurrency}）
              <input
                type="number"
                step="0.01"
                inputMode="decimal"
                value={draft}
                placeholder="比如 99.42"
                onChange={(e) => setDraft(e.target.value)}
              />
            </label>
            <button className="btn" disabled={!draftValid || saving} onClick={saveAnchor}>
              {saving ? '记下中…' : '记下余额'}
            </button>
            <span className="usage-hint">填余额本身，不是充了多少。</span>
          </div>
        ) : null}
        {feedback ? <p className={`usage-feedback ${feedback.kind}`}>{feedback.message}</p> : null}
      </div>

      {characters.length ? (
        <div className="usage-people">
          <h4>近 7 天按住民</h4>
          <ul>
            {characters.map(([id, bucket]) => (
              <li key={id}>
                <span className="usage-person">{id}</span>
                <span>{yuan(bucket.cost_yuan)}</span>
                <span className="usage-dim">{bucket.calls} 次</span>
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      {summary.corrupt_lines ? (
        <p className="usage-note">账本里有 {summary.corrupt_lines} 行读不出来，已跳过。</p>
      ) : null}
    </section>
  );
}
