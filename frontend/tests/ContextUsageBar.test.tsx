// @vitest-environment jsdom
import { cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { ContextUsageBar } from '../src/components/ContextUsageBar';
import type { ContextSnapshot } from '../src/api';

afterEach(cleanup);

const snapshot = (overrides: Partial<ContextSnapshot> = {}): ContextSnapshot => ({
  sequence: 2, outcome: 'sent', model_id: 'gate-model', model_epoch: 'a'.repeat(32),
  summary_revision: 0, context_limit: 16384, input_tokens: 8192,
  reserved_output_tokens: 2048, safety_tokens: 512, remaining_tokens: 5632,
  overflow_tokens: 0, token_count_source: 'measured', included_message_count: 4,
  omitted_uncompressed_count: 0, created_at: '2026-01-01T00:00:02+00:00',
  ...overrides,
});

const bar = () => screen.getByRole('group', { name: /컨텍스트 사용량/ });
const segment = (name: RegExp) => within(bar()).getByRole('img', { name });
const width = (element: HTMLElement) => element.style.getPropertyValue('width');
// The visual segment is a bar, so numbers are asserted through the legend.
const legendValue = (label: string) => {
  const list = within(bar()).getByRole('list', { name: /범례/ });
  const item = within(list).getByText(label).closest('li') as HTMLElement;
  return item.textContent ?? '';
};

describe('measured budget', () => {
  it('renders input, reserved output, safety and remaining as one C-based bar', () => {
    render(<ContextUsageBar snapshot={snapshot()} />);

    expect(legendValue('입력')).toContain('8,192');
    expect(legendValue('답변 예약')).toContain('2,048');
    expect(legendValue('안전 여유')).toContain('512');
    expect(legendValue('남은량')).toContain('5,632');
    // C = I + O + S + R, so each share is exact and sums to 100%.
    expect(width(segment(/^입력 /))).toBe('50%');
    expect(width(segment(/^답변 예약 /))).toBe('12.5%');
    expect(width(segment(/^안전 여유 /))).toBe('3.125%');
    expect(width(segment(/^남은량 /))).toBe('34.375%');
  });

  it('states the measured source and the full breakdown in numbers', () => {
    render(<ContextUsageBar snapshot={snapshot()} />);

    expect(screen.getByText(/실측/)).toBeTruthy();
    expect(screen.queryByText(/추정/)).toBeNull();
    expect(screen.getByText(/컨텍스트 16,384/)).toBeTruthy();
    // Each segment also carries its number in the legend, not only a colour.
    const legend = within(bar()).getByRole('list', { name: /범례/ });
    for (const label of ['입력', '답변 예약', '안전 여유', '남은량']) {
      expect(within(legend).getByText(label)).toBeTruthy();
    }
    expect(legendValue('입력')).toContain('50%');
    expect(legendValue('답변 예약')).toContain('12.5%');
    expect(legendValue('안전 여유')).toContain('3.1%');
    expect(legendValue('남은량')).toContain('34.4%');
  });

  it('explains every segment to screen readers', () => {
    render(<ContextUsageBar snapshot={snapshot()} />);

    expect(segment(/^입력 /).getAttribute('aria-label')).toBe(
      '입력 8,192 토큰, 전체 16,384 토큰의 50%');
    expect(segment(/^남은량 /).getAttribute('aria-label')).toBe(
      '남은량 5,632 토큰, 전체 16,384 토큰의 34.4%');
    expect(bar().getAttribute('role')).toBe('group');
  });

  it('keeps a non-colour cue in each segment', () => {
    render(<ContextUsageBar snapshot={snapshot()} />);

    // Patterned fills + a text label per segment, so colour is never the only signal.
    for (const name of [/^입력 /, /^답변 예약 /, /^안전 여유 /, /^남은량 /]) {
      expect(segment(name).getAttribute('data-pattern')).toBeTruthy();
    }
  });
});

describe('estimated and unknown values', () => {
  it('marks estimated numbers as approximate', () => {
    render(<ContextUsageBar snapshot={snapshot({ token_count_source: 'estimated' })} />);

    expect(screen.getByText(/추정/)).toBeTruthy();
    expect(segment(/^입력 /).getAttribute('aria-label')).toContain('약 8,192 토큰');
    expect(legendValue('입력')).toContain('약 8,192');
  });

  it('never turns unknown or null into 0% or 100%', () => {
    render(<ContextUsageBar snapshot={snapshot({
      token_count_source: 'unknown', input_tokens: null, remaining_tokens: null,
      overflow_tokens: null, reserved_output_tokens: null, safety_tokens: null,
    })} />);

    // No fabricated geometry: nothing is filled and no ratio is claimed.
    expect(segment(/^입력 /).style.getPropertyValue('width')).toBe('');
    expect(segment(/^남은량 /).style.getPropertyValue('width')).toBe('');
    expect(segment(/^입력 /).getAttribute('data-empty')).toBe('true');
    expect(legendValue('입력')).toBe('입력확인 불가');
    expect(screen.queryByText('0%')).toBeNull();
    expect(screen.queryByText('100%')).toBeNull();
    // The reason is stated instead of a number.
    expect(segment(/^입력 /).getAttribute('aria-label')).toBe('입력 확인 불가');
    expect(screen.getAllByText(/확인 불가/).length).toBeGreaterThan(0);
  });

  it('does not compute a ratio when the limit is unknown', () => {
    render(<ContextUsageBar snapshot={snapshot({ context_limit: null })} />);

    expect(screen.getByText(/전체 한도 확인 불가/)).toBeTruthy();
    expect(segment(/^입력 /).style.getPropertyValue('width')).toBe('');
    expect(legendValue('입력')).toBe('입력8,192');
  });

  it('renders a neutral empty state with no snapshot at all', () => {
    render(<ContextUsageBar snapshot={null} />);

    expect(screen.getByText(/아직 계산하지 않음/)).toBeTruthy();
    expect(screen.queryByText(/실측|추정/)).toBeNull();
    expect(screen.queryByRole('list')).toBeNull();
  });
});

describe('overflow', () => {
  it('caps the bar inside C and reports the overflow separately', () => {
    render(<ContextUsageBar snapshot={snapshot({
      context_limit: 1000, input_tokens: 900, reserved_output_tokens: 300,
      safety_tokens: 100, remaining_tokens: 0, overflow_tokens: 300,
    })} />);

    // I+O+S = 1300 > C, so the filled width is clamped to 100% of C.
    const inputShare = (900 / 1300) * 100;
    expect(Number.parseFloat(width(segment(/^입력 /)))).toBeCloseTo(inputShare, 5);
    expect(Number.parseFloat(width(segment(/^답변 예약 /)))).toBeCloseTo((300 / 1300) * 100, 5);
    expect(width(segment(/^남은량 /))).toBe('0%');
    // The bar itself never exceeds its container.
    const total = ['입력', '답변 예약', '안전 여유', '남은량']
      .map(label => Number.parseFloat(width(within(bar()).getByRole('img', { name: new RegExp(`^${label} `) }))))
      .reduce((sum, value) => sum + value, 0);
    expect(total).toBeCloseTo(100, 5);
    // The overflow is announced as its own number, not hidden in the bar width.
    expect(screen.getByRole('alert').textContent).toBe('한도 초과 300 토큰');
    expect(screen.getByRole('alert').textContent).toContain('초과 300 토큰');
  });

  it('never shows negative remaining as a filled segment', () => {
    render(<ContextUsageBar snapshot={snapshot({
      context_limit: 100, input_tokens: 150, reserved_output_tokens: 0,
      safety_tokens: 0, remaining_tokens: 0, overflow_tokens: 50,
    })} />);

    expect(width(segment(/^남은량 /))).toBe('0%');
    expect(legendValue('입력')).toContain('150');
    expect(screen.getByRole('alert').textContent).toBe('한도 초과 50 토큰');
  });
});

describe('stale and last_sent separation', () => {
  it('shows stale as its own state instead of live numbers', () => {
    render(<ContextUsageBar snapshot={snapshot()} stale staleReasons={['model', 'epoch']} />);

    expect(screen.getAllByText(/이전 request 기준/).length).toBeGreaterThan(0);
    // Not presented as the live count for the current input.
    expect(screen.queryByText(/이번 request/)).toBeNull();
    expect(screen.getByText(/이전 기준:/).textContent).toContain('모델 epoch');
    expect(legendValue('입력')).toContain('8,192');
  });

  it('labels a live snapshot as this request', () => {
    render(<ContextUsageBar snapshot={snapshot()} />);

    expect(screen.getAllByText(/이번 request/).length).toBeGreaterThan(0);
    expect(screen.queryByText(/이전 request 기준/)).toBeNull();
  });

  it('uses last_sent for the delivered budget, not the latest event', () => {
    render(<ContextUsageBar
      snapshot={snapshot({
        sequence: 3, outcome: 'request_failed', input_tokens: null,
        remaining_tokens: null, overflow_tokens: null, token_count_source: 'unknown',
      })}
      usage="last_sent"
      lastSent={snapshot({ sequence: 2, input_tokens: 4096, remaining_tokens: 9728 })}
    />);

    expect(legendValue('입력')).toContain('4,096');
    expect(screen.getAllByText(/마지막 전송 기준/).length).toBeGreaterThan(0);
    expect(screen.queryByText(/이번 request/)).toBeNull();
  });

  it('does not fall back to the latest event when last_sent is missing', () => {
    render(<ContextUsageBar
      snapshot={snapshot({ outcome: 'request_failed', input_tokens: null,
        token_count_source: 'unknown' })}
      usage="last_sent"
      lastSent={null}
    />);

    expect(screen.getByRole('status').textContent).toContain('전송된 예산 없음');
    expect(screen.queryByText(/8,192/)).toBeNull();
  });
});

describe('rounding and boundaries', () => {
  it('rounds tokens for display but keeps percentages to one decimal', () => {
    render(<ContextUsageBar snapshot={snapshot({
      context_limit: 1000, input_tokens: 333, reserved_output_tokens: 333,
      safety_tokens: 0, remaining_tokens: 334, overflow_tokens: 0,
    })} />);

    expect(segment(/^입력 /).getAttribute('aria-label')).toContain('33.3%');
    expect(segment(/^남은량 /).getAttribute('aria-label')).toContain('33.4%');
  });

  it('handles a fully used budget at exactly 100%', () => {
    render(<ContextUsageBar snapshot={snapshot({
      context_limit: 1000, input_tokens: 600, reserved_output_tokens: 300,
      safety_tokens: 100, remaining_tokens: 0, overflow_tokens: 0,
    })} />);

    expect(width(segment(/^입력 /))).toBe('60%');
    expect(width(segment(/^남은량 /))).toBe('0%');
    // Filled occupancy is 100% while nothing is over the limit.
    expect(legendValue('입력')).toContain('60%');
    expect(legendValue('답변 예약')).toContain('30%');
    expect(legendValue('안전 여유')).toContain('10%');
    expect(screen.queryByText(/초과/)).toBeNull();
  });

  it('keeps a zero-limit guard instead of dividing by zero', () => {
    render(<ContextUsageBar snapshot={snapshot({
      context_limit: 0, input_tokens: 10, reserved_output_tokens: 0,
      safety_tokens: 0, remaining_tokens: 0, overflow_tokens: 10,
    })} />);

    // A zero limit still yields a real overflow, and no ratio is invented.
    expect(screen.getByRole('alert').textContent).toBe('한도 초과 10 토큰');
    expect(legendValue('입력')).toBe('입력10');
  });
});

describe('narrow viewport safety', () => {
  it('never emits a fixed pixel width that could push the composer away', () => {
    render(<ContextUsageBar snapshot={snapshot()} />);

    // Every width is a percentage of the shared track, so the bar shrinks with
    // the container instead of forcing a horizontal scroll at 320px.
    for (const element of Array.from(bar().querySelectorAll<HTMLElement>('[style]'))) {
      expect(element.style.width.endsWith('%')).toBe(true);
    }
    expect(bar().style.width).toBe('');
    expect(bar().style.minWidth).toBe('');
  });

  it('keeps the legend and summary wrapping in small containers', () => {
    render(<ContextUsageBar snapshot={snapshot()} stale staleReasons={['model']} />);

    // Semantic lists and paragraphs wrap; nothing relies on a fixed line.
    expect(bar().tagName).toBe('SECTION');
    expect(within(bar()).getByRole('list', { name: /범례/ }).tagName).toBe('UL');
    expect(bar().querySelector('.cub-summary')?.tagName).toBe('P');
    expect(bar().querySelectorAll('.cub-track').length).toBe(1);
  });
});