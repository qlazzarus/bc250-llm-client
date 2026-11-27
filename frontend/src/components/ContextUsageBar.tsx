import type { ContextSnapshot } from '../api';
import './context-usage-bar.css';

/**
 * C = context limit, I = final input, O = reserved output, S = safety margin.
 * `remaining = max(0, C-I-O-S)`, `overflow = max(0, I+O+S-C)`.
 *
 * Nothing here guesses. A null or `unknown` value keeps its segment empty and
 * says why, and a ratio is only computed when C is a positive number.
 */
export type UsageBasis = 'latest' | 'last_sent';

type Props = {
  snapshot: ContextSnapshot | null | undefined;
  /** `last_sent` shows the last budget that actually reached the model. */
  usage?: UsageBasis;
  lastSent?: ContextSnapshot | null;
  /** The snapshot predates the current model/epoch/revision/output setting. */
  stale?: boolean;
  staleReasons?: readonly string[];
};

const STALE_LABEL: Record<string, string> = {
  conversation: '대화', model: '모델', epoch: '모델 epoch',
  summary_revision: '요약 revision', output_reservation: '출력 예약',
};

type SegmentKey = 'input' | 'reserved' | 'safety' | 'remaining';
const SEGMENTS: readonly { key: SegmentKey; label: string; pattern: string }[] = [
  { key: 'input', label: '입력', pattern: 'solid' },
  { key: 'reserved', label: '답변 예약', pattern: 'diagonal' },
  { key: 'safety', label: '안전 여유', pattern: 'dots' },
  { key: 'remaining', label: '남은량', pattern: 'outline' },
];

const UNKNOWN = '확인 불가';

const isCount = (value: number | null | undefined): value is number =>
  typeof value === 'number' && Number.isFinite(value) && value >= 0;
const formatNumber = (value: number) => Math.round(value).toLocaleString('en-US');
const formatTokens = (value: number) => `${formatNumber(value)} 토큰`;
const formatPercent = (value: number) => {
  const rounded = Math.round(value * 10) / 10;
  return `${Number.isInteger(rounded) ? rounded.toFixed(0) : rounded.toFixed(1)}%`;
};

export function ContextUsageBar({ snapshot, usage = 'latest', lastSent, stale = false, staleReasons = [] }: Props) {
  const active = usage === 'last_sent' ? lastSent : snapshot;
  const approximate = active?.token_count_source === 'estimated';
  const prefix = approximate ? '약 ' : '';
  // A reported limit of 0 is still a real limit for the overflow sum, but it
  // cannot be a ratio denominator, so the two uses are kept apart.
  const limitValue = active && isCount(active.context_limit) ? active.context_limit : null;
  const limit = limitValue !== null && limitValue > 0 ? limitValue : null;
  const input = active && isCount(active.input_tokens) ? active.input_tokens : null;
  const reserved = active && isCount(active.reserved_output_tokens) ? active.reserved_output_tokens : null;
  const safety = active && isCount(active.safety_tokens) ? active.safety_tokens : null;

  // Recompute from the contract instead of trusting a possibly stale derived field.
  const used = input !== null && reserved !== null && safety !== null ? input + reserved + safety : null;
  const remaining = limitValue !== null && used !== null ? Math.max(0, limitValue - used) : null;
  const overflow = limitValue !== null && used !== null ? Math.max(0, used - limitValue) : null;
  // The filled track is scaled by C when the budget fits. On overflow it is scaled
  // by the real total so the bar never exceeds its own width, and the excess is
  // reported as its own number instead of distorting the segments.
  const filledTotal = used === null ? null : overflow && overflow > 0 ? used : (limitValue ?? null);

  const values: Record<SegmentKey, number | null> = { input, reserved, safety, remaining };
  const share = (key: SegmentKey): { width: string; percent: number | null } => {
    const value = values[key];
    if (value === null || filledTotal === null || filledTotal <= 0) return { width: '', percent: null };
    if (key === 'remaining' && overflow && overflow > 0) return { width: '0%', percent: 0 };
    const percent = (value / filledTotal) * 100;
    // The width still fills the track, but a share of C is only reported when C
    // is a usable denominator. Otherwise "100% of an unknown limit" would mislead.
    return { width: `${percent}%`, percent: limit === null ? null : percent };
  };

  const basisLabel = usage === 'last_sent'
    ? '마지막 전송 기준'
    : stale ? '이전 request 기준' : '이번 request';
  const sourceLabel = active?.token_count_source === 'measured' ? '실측'
    : active?.token_count_source === 'estimated' ? '추정' : UNKNOWN;

  const describe = (key: SegmentKey, label: string) => {
    const value = values[key];
    if (value === null) return `${label} ${UNKNOWN}`;
    const { percent } = share(key);
    const size = `${prefix}${formatTokens(value)}`;
    return percent === null
      ? `${label} ${size}`
      : `${label} ${size}, 전체 ${formatTokens(limit as number)}의 ${formatPercent(percent)}`;
  };

  const summary = (() => {
    if (usage === 'last_sent' && !lastSent) {
      return '전송된 예산 없음. 이 request는 아직 모델로 전송되지 않았으므로 전송된 예산이 없습니다.';
    }
    if (!active) return '아직 계산하지 않음. 이번 request의 컨텍스트 예산을 아직 관측하지 않았습니다.';
    const parts = [`${basisLabel}.`];
    parts.push(limit === null ? `전체 한도 ${UNKNOWN}.` : `전체 ${formatTokens(limit)} 중.`);
    for (const item of SEGMENTS) parts.push(`${describe(item.key, item.label)}.`);
    if (overflow && overflow > 0) parts.push(`한도 초과 ${formatTokens(overflow)}.`);
    if (stale) parts.push('이전 모델 또는 요약 기준으로 계산된 값입니다.');
    return parts.join(' ');
  })();

  if (!active) {
    return <section className="cub" aria-label="컨텍스트 사용량" role="group">
      <p className="cub-state" role="status">{summary}</p>
    </section>;
  }

  return <section
    className={`cub${stale ? ' cub-stale' : ''}`}
    role="group"
    aria-label="컨텍스트 사용량"
    aria-describedby="cub-summary"
  >
    <div className="cub-head">
      <span className="cub-title">컨텍스트 {limit === null ? UNKNOWN : formatNumber(limit)}</span>
      <span className="cub-source" data-source={active.token_count_source}>{sourceLabel}</span>
      <span className="cub-basis">{basisLabel}</span>
      {usage === 'last_sent' && !lastSent && <span className="cub-stale-badge">전송된 예산 없음</span>}
      {stale && <span className="cub-stale-badge">갱신 필요</span>}
    </div>

    <div className="cub-track">
      {SEGMENTS.map(item => {
        const { width } = share(item.key);
        return <span
          key={item.key}
          className={`cub-seg cub-${item.key}`}
          role="img"
          data-pattern={item.pattern}
          data-empty={width ? 'false' : 'true'}
          aria-label={describe(item.key, item.label)}
          style={width ? { width } : undefined}
        />;
      })}
    </div>

    {overflow !== null && overflow > 0 && <p className="cub-overflow" role="alert">한도 초과 {formatTokens(overflow)}</p>}

    <ul className="cub-legend" aria-label="범례">
      {SEGMENTS.map(item => {
        const { percent } = share(item.key);
        const value = values[item.key];
        return <li key={item.key} className={`cub-${item.key}`} data-pattern={item.pattern}>
          <span className="cub-swatch" aria-hidden="true" />
          <span className="cub-legend-label">{item.label}</span>
          <span className="cub-legend-value">
            {value === null ? UNKNOWN : `${prefix}${formatNumber(value)}`}
            {percent === null ? '' : ` · ${formatPercent(percent)}`}
          </span>
        </li>;
      })}
    </ul>

    {/* One sentence for assistive tech; the visual bar stays decorative. */}
    <p id="cub-summary" className="cub-summary">{summary}</p>

    {stale && staleReasons.length > 0 && <p className="cub-stale-reasons">
      이전 기준: {staleReasons.map(reason => STALE_LABEL[reason] ?? reason).join(', ')}
    </p>}
  </section>;
}