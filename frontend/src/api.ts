const API = '/llm/api/v1';

export type Mode = 'quick' | 'roleplay' | 'image_prompt';
export type PromptMode = 'ai_optimized' | 'direct_translation' | 'original';
export type ImagePresetName = 'fast' | 'balanced' | 'quality' | 'custom';
export const promptModeLabel = (mode: PromptMode) => ({ ai_optimized: 'AI 최적화', direct_translation: '직접 번역', original: '원본 그대로' })[mode];
export type ResponseLength = 'short' | 'medium' | 'long';
export type ModeSettings = Record<string, string>;
export type WikiEvidence = { version: number; retrieved: { id: number; title: string; revision: number | null; store_id: string }[];
  provided: { id: number; title: string; excerpt: string }[]; memory_provided: { document_id: number; revision: string }[];
  cited: number[]; memory_cited?: number[]; invalid_citations: number[]; unrecognized_citations?: string[]; evidence_status: 'citation_only' };
export type Message = { id: string; role: 'user' | 'assistant'; content: string; created_at: string; wiki_evidence?: WikiEvidence; generation_completed?: boolean };
export type MessagePage = { data: Message[]; next_before: string | null; has_more: boolean };
export type Conversation = {
  id: string; title: string; title_pending: boolean; mode: Mode; context_policy: 'none' | 'recent'; mode_settings: ModeSettings;
  response_length: ResponseLength; summary: string; summary_up_to_message_id: string | null;
  summary_revision: number;
  summary_status: 'idle' | 'pending' | 'running' | 'failed'; summary_error: string | null;
  created_at: string; updated_at: string;
};
export type Generation = {
  id: string; user_message_id?: string; status: 'pending' | 'completed' | 'failed' | 'cancelled'; finish_reason: string | null;
  error: { code: string; message: string } | null; model_id: string | null; requested_max_tokens: number | null;
  estimated_input_tokens: number | null; usage: Record<string, number> | null; queue_duration_ms: number | null; generation_duration_ms: number | null;
};
export type TokenCountSource = 'measured' | 'estimated' | 'unknown';
// Mirrors the backend context observation contract; unknown values are null, never 0.
export type ContextSnapshot = {
  sequence: number | null; outcome: string; model_id: string | null; model_epoch: string | null;
  summary_revision: number | null; context_limit: number | null; input_tokens: number | null;
  reserved_output_tokens: number | null; safety_tokens: number | null; remaining_tokens: number | null;
  overflow_tokens: number | null; token_count_source: TokenCountSource;
  included_message_count: number | null; omitted_uncompressed_count: number | null; created_at: string | null;
};
export type ContextObservation = {
  count: number; latest: ContextSnapshot | null; latest_sequence: number | null;
  last_sent: ContextSnapshot | null; last_sent_sequence: number | null;
  has_sent: boolean; latest_is_not_last_sent: boolean; history?: ContextSnapshot[];
};
export type ContextCompaction = {
  job_id: string | null; phase: string | null; sequence: number | null; reason: string | null;
  previous_summary_retained: boolean | null; has_previous_summary: boolean | null;
  summary_revision: number | null; committed_revision: number | null; job_status: string | null;
  is_committed: boolean; commit_recovered: boolean;
};
export type ContextStatus = {
  conversation_id: string; request_id: string; state: string; preparing: boolean;
  observation: ContextObservation; compaction: ContextCompaction;
};
export type WikiMemoryJob = {
  generation_id: string; status: string; action: string | null; document_id: number | null; title: string | null;
  store_id?: 'legacy_external' | 'integrated';
  confirmation_token?: string | null;
  source_text?: string | null; source_message_id?: string | null; previous_content?: string | null; proposed_content?: string | null;
  error_message: string | null; explicit: number; memory_kind: 'fact' | 'preference' | 'plan' | 'question' | 'uncertain' | null;
  reason_code: string | null; needs_attention: number | null; policy_version: number | null; created_at: string; updated_at: string;
};
export type GenerationOption = { mode: string; default?: number | string | null; allowed_values?: (number | string)[]; minimum?: number; maximum?: number; note?: string; requires?: Record<string, (number | string)[]> };
export type ImageModel = {
  model_id: string; display_name: string; supported_resolutions: number[][]; execution_enabled: boolean;
  simulated?: boolean;
  presets: Record<string, { width: number; height: number; steps: number; cfg_scale: number; validation_status?: string }>;
  generation_options: Record<string, GenerationOption>; server_settings?: { lora?: { enabled: boolean; strength?: number; trigger?: string }; flow_shift?: number }; lora_toggle_supported?: boolean;
};
export type ImageConfig = { model_id: string; prompt: string; width: number; height: number; steps: number; cfg_scale: number; seed?: number; negative_prompt?: string; sampling_method?: string; scheduler?: string; lora_enabled?: boolean };
export type ImageCapabilities = {
  enabled: boolean; available: boolean; simulated?: boolean; reason: string | null; models: ImageModel[]; model: ImageModel;
};
export type ImageDraft = {
  source_message_id: string; conversation_id: string; prompt: string; width: number; height: number; generation_config?: ImageConfig;
  preset_name?: ImagePresetName | null;
  revision: number; created_at: string; updated_at: string;
};
export type ImageJob = {
  id: string; request_id: string; conversation_id: string; source_message_id: string; draft_revision: number;
  prompt: string; width: number; height: number; steps: number; cfg_scale: number; upstream_job_id: string | null;
  prompt_mode: PromptMode | null;
  preset_name: ImagePresetName | null;
  generation_config?: ImageConfig;
  studio_metadata: { seed?: number; started_at?: string; completed_at?: string; duration_ms?: number; quantization?: string; lora?: { enabled: boolean; strength?: number } };
  evaluation: { score: number | null; note: string; updated_at: string | null };
  status: 'submission_pending' | 'submission_unknown' | 'queued' | 'waiting_for_gpu' | 'running' | 'completed' | 'failed' | 'cancelled' | 'interrupted';
  error: { code: string; message: string } | null; asset_ids: string[]; cancel_requested: boolean;
  created_at: string; updated_at: string;
};


export function newRequestId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') return crypto.randomUUID();
  const bytes = new Uint8Array(16);
  if (typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function') crypto.getRandomValues(bytes);
  else for (let index = 0; index < bytes.length; index += 1) bytes[index] = Math.floor(Math.random() * 256);
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = [...bytes].map(value => value.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

export class ApiError extends Error {
  constructor(public status: number, message: string, public code?: string) { super(message); }
}

export const request = async <T>(path: string, init: RequestInit = {}): Promise<T> => {
  const response = await fetch(`${API}${path}`, { ...init, headers: { 'Content-Type': 'application/json', 'X-BC250-Client': '1', ...init.headers } });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(response.status, body?.error?.message || '요청에 실패했습니다.', body?.error?.code);
  }
  return response.status === 204 ? undefined as T : response.json();
};

export const requestBlob = async (path: string, init: RequestInit = {}): Promise<Blob> => {
  const response = await fetch(`${API}${path}`, { ...init, headers: { 'X-BC250-Client': '1', ...init.headers } });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(body?.error?.message || '요청에 실패했습니다.');
  }
  return response.blob();
};

export const getContextStatus = (conversationId: string, requestId: string): Promise<ContextStatus> =>
  request(`/conversations/${encodeURIComponent(conversationId)}/context?request_id=${encodeURIComponent(requestId)}`);

export const streamRequest = async (
  path: string,
  body: unknown,
  onEvent: (name: string, data: Record<string, unknown>) => void,
  signal?: AbortSignal,
): Promise<void> => {
  const response = await fetch(`${API}${path}`, {
    method: 'POST', signal, headers: { 'Content-Type': 'application/json', 'X-BC250-Client': '1' }, body: JSON.stringify(body),
  });
  if (!response.ok || !response.body) {
    const error = await response.json().catch(() => null);
    throw new ApiError(response.status, error?.error?.message || '요청에 실패했습니다.', error?.error?.code);
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = ''; let name = 'message'; let data = '';
  const dispatch = () => {
    if (data) onEvent(name, JSON.parse(data) as Record<string, unknown>);
    name = 'message'; data = '';
  };
  while (true) {
    const part = await reader.read();
    if (part.done) break;
    buffer += decoder.decode(part.value, { stream: true });
    let lineEnd: number;
    while ((lineEnd = buffer.indexOf('\n')) >= 0) {
      const line = buffer.slice(0, lineEnd).replace(/\r$/, '');
      buffer = buffer.slice(lineEnd + 1);
      if (!line) dispatch();
      else if (line.startsWith('event:')) name = line.slice(6).trim();
      else if (line.startsWith('data:')) data += line.slice(5).trim();
    }
  }
  dispatch();
};
