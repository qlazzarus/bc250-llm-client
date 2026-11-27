# 채팅과 컨텍스트 보존

## 대화와 생성

일반 대화(`quick`)와 롤플레잉(`roleplay`)은 완료된 이전 대화와 장기 기억 요약을 사용한다. 롤플레잉은 캐릭터·세계관·말투·현재 상황·규칙을 대화 설정에 저장한다. 이미지 프롬프트(`image_prompt`)는 매 요청을 독립적으로 처리한다.

일반 대화의 기본 temperature는 0.7이다. 응답 길이는 short 512, medium 1024, long 2048토큰이며 `MAX_COMPLETION_TOKENS` 상한을 적용한다. 새 대화의 기본 응답 길이는 medium이다. 이미지 프롬프트 출력 예산은 별도 `IMAGE_PROMPT_MAX_TOKENS`를 사용한다.

생성은 요청 ID로 관리한다. 같은 요청의 재조회와 완료 결과 재사용을 지원하고 같은 대화의 동시 pending 생성은 거절한다. 실패·취소된 생성 메시지는 완료 이력에서 제외한다. 스트리밍은 SSE로 최종 답변 delta만 표시한다. 이미지 프롬프트는 완성된 JSON을 반환하며 스트리밍하지 않는다.

메시지 목록은 cursor pagination과 화면 가상화를 사용한다. 기본 제목 `새 대화`는 첫 답변 완료 후 자동 생성하며, 생성 실패 시 첫 메시지 일부를 사용한다. 수동 제목은 유지한다.

## 입력 구성과 예산

```text
모드 system 지시
→ 기존 요약(user 역할의 비지시 참고자료)
→ 요약 커서 이후 완료 이력 전체
→ 현재 질문과 선택된 Wiki 참고자료
```

`completed_history_after_summary()`는 요약 커서의 created_at/id 이후 완료 이력을 조회한다. 커서 메시지가 없으면 복구 필요 오류를 반환한다. 원문은 요약으로 삭제하지 않는다.

`MAX_HISTORY_MESSAGES`의 기본값 200은 압축 트리거다. 이 값을 넘었다는 이유로 미요약 메시지를 제거하지 않는다. `build_prompt()`와 `fit_chat_payload()`도 예산 초과 시 이전 턴을 조용히 버리지 않는다.

최종 입력 + 출력 예약 + 안전 여유가 컨텍스트 안에 들어가야 한다. 안전 여유 기본값은 512토큰이다. model control 활성 시 gate의 최종 payload 토큰 계수와 모델 epoch를 사용한다. 비활성 시 UTF-8 바이트 기반 추정과 메시지 framing 여유를 사용하며, 실제 토크나이저의 상한을 보장하지 않는다. JSON schema가 있으면 예산에 포함한다.

Wiki 자료 때문에 필수 입력이 너무 크면 참고 문서·기억 자료를 줄일 수 있다. 미요약 채팅 이력은 별도의 strict 검사로 보호한다. 모델 epoch가 달라지면 이전 계수 결과로 추론하지 않는다.

### 관측 계약

`backend/app/context_observation.py`는 `C = 모델 유효 context 한도`, `I = 최종 입력`, `O = 출력 예약`, `S = 안전 여유`에 대해 `remaining = max(0, C-I-O-S)`, `overflow = max(0, I+O+S-C)`를 계산하는 단일 helper(`evaluate_budget`)를 제공한다. `check_payload_budget`의 strict 거절과 보고 수치는 같은 helper를 사용하므로 서로 어긋나지 않는다. 거절 조건은 `I+O+S > C`이며 이전 동작과 같다.

`ContextSnapshot`은 `snapshot_id`, `generation_id`, `model_id`, `model_epoch`, `summary_revision`, `context_limit`, `input_tokens`, `reserved_output_tokens`, `safety_tokens`, `remaining_tokens`, `overflow_tokens`, `token_count_source`, `included_message_count`, `omitted_uncompressed_count`, `phase`, `job_id`, `sequence`, `updated_at` 필드를 가진다. 알 수 없는 값은 0이 아니라 `null`이다.

- `token_count_source`는 `measured`/`estimated`/`unknown` 중 하나다. `unknown`이면 `input_tokens`는 `null`이고 `remaining`/`overflow`/비율도 모두 `null`이다. `measured`/`estimated`인데 `input_tokens`가 없으면 검증 오류다.
- `omitted_uncompressed_count`는 strict 요청에서 `0` 또는 미관측 `null`만 허용한다. 원문 누락을 주장하는 양수는 거부한다.
- `phase`는 `queued`/`running`/`validating`/`committed`/`failed`/`cancelled`이고, 요청 측 예산 거절은 작업 phase가 아니라 별도 `request_blocked` 이벤트로 기록한다. 미관측이면 `null`이다.
- 비율은 분모가 0이거나 `null`이면 계산하지 않고 `null`을 반환한다. 점유율은 `I+O+S` 기준이며 100% 초과 값도 그대로 보고하고, 바 너비 제한과 `overflow_tokens` 표시는 UI 책임이다.
- `input_parts`는 `system`/`summary`/`recent_history`/`current_question`/`wiki`/`schema`/`template` 부분 추정치다. 부분 합으로 `input_tokens`를 대체하지 않으며 직렬화 시 `input_parts_source = "estimated"`로 표시한다.
- `stale_reasons()`는 대화·모델·epoch·요약 revision·출력 예약 중 달라졌거나 확인할 수 없는 항목을 이름으로 반환한다. 확인 불가 값은 최신으로 간주하지 않는다.
- `remaining_tokens`/`overflow_tokens`를 전달하더라도 `C-I-O-S`에서 유도한 값과 다르면 검증 오류다.

### 관측 저장

`context_observations` 테이블은 요청별 예산 관측을 **추가 전용**으로 저장한다. 같은 `request_id`에 대해 행은 절대 갱신되지 않으며, 재시도·재계수·실패는 `sequence`가 1씩 증가하는 새 행으로 추가된다. `UNIQUE(request_id, sequence)`가 동시 추가를 막고, 충돌 시 `MAX(sequence)+1` 재계산으로 재시도한다.

- `request_id`는 `generation_requests.id`와 같은 값이다. `generation_id`/`conversation_id`는 외래 키가 아니므로 생성 row가 붙기 전에도 요청 상태를 `request_id`로 조회할 수 있다. 같은 `request_id`를 다른 대화·다른 generation에 다시 연결하면 오류다.
- `outcome`은 `counted`(preflight 통과, 아직 미전송), `sent`(전송 수락), `budget_exceeded`(예산 초과로 미전송), `count_unavailable`(계수 불가), `context_changed`(계수 시점과 전송 시점의 epoch·revision·출력 예약 불일치), `request_failed`(요청 실패)로 구분한다. 전송되지 않은 관측을 `sent`로 확정하지 않는다.
- `counted`는 `check_payload_budget()`이 최종 payload를 계수해 strict 검사를 통과한 시점에, `sent`는 실제 전송 지점(SSE·일반 HTTP)에서 gate가 전송을 수락한 직후에 기록한다. `sent`는 계수 시점의 `model_epoch`·`summary_revision`·출력 예약이 전송 시점 값과 같을 때만 남고, 다르면 `context_changed`로 내려간다. 정상 strict 전송은 `omitted_uncompressed_count = 0`, 그 외 outcome은 `null`이다.
- 계수 불가(`count_unavailable`)와 실패(`request_failed`)는 `input_tokens`·`remaining`·`overflow`·비율을 모두 `null`로 둔다. 0이나 임의 퍼센트를 만들지 않는다. `request_failed`의 `model_id`는 같은 요청의 기존 관측값을 계승하고, 계승할 값이 없을 때만 `unknown`이다.
- `MAX(sequence)`는 해당 요청의 최신 이벤트일 뿐 마지막 정상 전송이 아니다. 마지막 전송 예산은 `outcome='sent'` 중 최신 행(`last_sent_observation`)으로 읽고, `request_observation_status()`가 최신 이벤트와 마지막 전송을 함께 돌려준다.
- 관측 기록 실패는 요청을 막지 않는다. 저장 오류는 경고 로그로 남기고 원래 예산·전송 동작을 유지한다.
- 관측이 남지 않은 요청은 `request_observation_status()`가 `None`을 돌려준다. 조회 측은 이를 "아직 시작 안 됨"으로 단정하지 말고 `generation_requests.status`를 함께 확인한다.
- 기존 `generation_requests` 스키마와 `generation_dict()` 응답 계약은 변경하지 않는다. 조회 API는 이 테이블을 읽기만 한다.

### 압축 상태 저장

`compaction_states` 테이블은 요약 작업의 phase 이력을 **추가 전용**으로 저장하며 `context_observations`와 분리되어 있다. 한 행은 `state_id`, `job_id`, `conversation_id`, `sequence`, `source`(`worker`/`request`), `phase`, `reason`, `previous_summary_retained`, `summary_revision_before`/`after`, `input_tokens_before`/`after`, `token_count_source`, `created_at`을 가진다. `UNIQUE(job_id, sequence)`로 작업별 단조 증가 순서를 보장한다.

- `phase`는 `queued`(job row 저장 후), `running`(worker가 실행을 인수한 뒤), `validating`(모델 응답 수신 후 결과 검증 전), `committed`(요약 트랜잭션이 실제 commit된 뒤), `failed`/`cancelled`(실제 예외 경계)로 기록한다. `source='request'`의 `request_blocked`는 요청이 예산 때문에 대기를 끝냈다는 뜻이며 job 자체의 결과를 바꾸지 않는다.
- `committed`는 `summary_revision_after`가 있어야 하고 `previous_summary_retained = 0`이어야 한다. 저장 성공 이전에는 게시하지 않는다. `failed`/`cancelled`/`request_blocked`의 `previous_summary_retained`는 불리언으로 기존 정상 요약의 유지(`true`) 또는 대체·없음(`false`)을 뜻하며, 이전 정상 요약이 애초에 없었으면 `null`이다(`live_state.has_previous_summary`로 구분). `0/1` 정수는 거부한다.
- worker phase 전이는 직전 worker phase에 대해서만 검사하므로, 진행 중인 job에 `request_blocked`가 끼어들어도 이후 `committed`를 막거나 `failed → committed` 모순을 만들지 않는다. job별 `committed`는 최대 한 번만 허용한다.
- 실패 원인은 `timeout`, `commit_failed`, `invalid_summary`, `gate_rejected`, `gate_unavailable`, `model_changed`, `input_too_large`, `summary_changed`, `history_changed`, `context_budget_exceeded`, `cancelled`로 실제 발생 지점에서 구분한다.
- 재시도·재시작·소유 worker 경합은 새 `sequence`를 추가할 뿐 이전 행을 덮어쓰지 않는다. 락을 얻지 못한 worker는 아무 phase도 게시하지 않는다.
- before/after 입력 토큰은 동일한 계수 조건에서만 기록한다. 요약 worker는 채팅 요청과 같은 조건으로 계수하지 않으므로 두 값을 `null`, `token_count_source = "unknown"`으로 남긴다.

### 조회 API

`GET /api/v1/conversations/{conversation_id}/context?request_id=`는 기존 API 키/로컬 인증을 그대로 적용한다. 같은 `request_id`가 다른 대화에 속하면 404이며, 관측 행도 요청 대화로 한정해 읽으므로 다른 대화의 수치가 섞이지 않는다.

- `state`는 `generation_requests.status`(`pending`/`completed`/`failed`/`cancelled`)다. 관측만 있고 generation row가 아직 없으면 `preparing`이고 `preparing=true`다. 둘 다 없으면 404이므로 클라이언트는 재조회로 짧은 경합을 기다리고 영구 404에서 종료한다.
- 이미 종료된 요청은 row 상태로 확정되므로 관측이 없어도 `preparing`으로 남지 않는다(`fallback`).
- `observation.latest`와 `observation.last_sent`를 분리한다. `latest`는 최신 이벤트(실패일 수 있음), `last_sent`는 마지막으로 실제 전송된 예산이다. `latest_is_not_last_sent`가 둘의 차이를 알린다. 관측이 없으면 둘 다 `null`이고 `count=0`이다.
- `observation.history`는 append-only 이력을 sequence 순으로 그대로 돌려준다. 응답에는 `CONTEXT_STATUS_FIELDS`의 계수 숫자만 담고 대화 원문·요약 본문·API 키는 포함하지 않는다.
- `compaction`은 `compaction_states`와 `summary_jobs`를 대조한 결과다. `phase`/`is_committed`/`commit_recovered`는 ledger 기록이 유실돼도 `summary_jobs.status='completed'`와 요약 커서로 복구한 값을 반영한다.
- SSE와 일반 HTTP 모두 같은 응답을 쓴다. 스트림 종료 후 같은 `request_id`로 다시 조회해도 관측이 중복 추가되지 않는다.

## 압축 정책

답변 후 background 요약은 미요약 이력의 추정 5000토큰 또는 메시지 개수 압박을 기준으로 동작한다. 최근 6턴을 원문으로 남기는 것이 기본 목표이며 요약 출력 상한은 512토큰이다.

요청 전에는 전체 payload를 검사한다. 예산이나 메시지 개수 목표를 넘으면 오래된 완료 턴부터 압축하며, 필요하면 최근 유지 턴 수를 줄인다. 현재 사용자 질문은 요약하지 않는다. 성공 후 DB를 다시 읽어 요약 범위 원문을 중복 입력하지 않는다.

압축에 실패해도 전체 이력이 예산에 들어가면 모두 전달한다. 들어가지 않으면 `context_preservation_failed`(422)를 반환한다. 필수 입력 자체가 너무 크고 이전 이력이 없으면 `context_budget_exceeded`다. 한 턴이 요약 예산보다 커도 그 턴을 건너뛰지 않는다. 현재 구현은 턴 내부를 분할하지 않는다.

| 설정 | 기본값 | 제한 |
|---|---:|---|
| `CONTEXT_COMPACTION_MAX_ATTEMPTS` | 3 | 한 요청의 요약 작업 개수 |
| `CONTEXT_COMPACTION_TIMEOUT_SECONDS` | 30초 | 요청 전 준비 예산; 80% 압축, 나머지 재평가 |
| `SUMMARY_JOB_MAX_ATTEMPTS` | 3 | 작업별 영속 실행 시도 및 실행 내 epoch 재준비 상한 |
| `SUMMARY_JOB_TIMEOUT_SECONDS` | 180초 | background 요약 작업 실행 시간 |

시간 제한은 asyncio cancellation 기반이다. 동기 SQLite 처리와 OS 지연까지 하드 실시간으로 제한하지 않는다. 이력 전체를 메모리로 읽는다.

## 요약 검증과 복구

요약은 `finish_reason=stop`, 유효한 문자열·메시지 형태·길이를 확인한다. 잘림·빈 응답·잘못된 구조는 저장하지 않는다. 실패하면 더 작은 연속된 과거 범위로 제한적으로 재시도하며 기존 요약과 커서는 유지한다. 출력 형식 검사는 사실 보존 정확성까지 보장하지 않는다.

`summary_jobs`는 대화당 하나의 pending/running 작업만 허용한다. `summary_job_state`는 기준 수정 버전과 실행 횟수를 저장한다. 실행자는 `<DATABASE_PATH>.summary-locks/<job ID의 SHA-256>` 파일에 OS flock을 잡는다. 다른 worker가 잠금을 보유하면 회수하지 않는다. 프로세스 종료 시 잠금이 해제되고 시작 시 pending/running 작업을 검사한다. 실행 중 잠금 파일을 삭제하면 안 된다.

본문·커서·revision·작업 완료는 한 write transaction에서 갱신한다. 커밋 전에 기준 버전·본문·커서·처리 메시지의 연속성을 확인한다. 원문 중간을 건너뛰어 커서를 이동하지 않는다.

## 수동 편집과 API

대화 응답에는 `summary_revision`이 있다. 수정 요청의 `expected_summary_revision`이 다르면 `summary_revision_conflict`(409)를 반환한다. 프런트엔드는 편집 화면을 열었을 때의 버전을 전송한다. 버전 없는 기존 요청도 허용하지만 오래된 수동 편집끼리의 충돌 검출에는 버전 전송이 필요하다.

수동 수정은 revision을 올리고 기존 자동 작업을 무효화한다. 빈 요약 저장은 커서를 유지한다. 최종 채팅 계수 전후에 revision이 바뀌면 `context_changed`(409)를 반환한다. 요청 전 준비 오류는 SSE를 열기 전 HTTP 오류로 반환될 수 있다.

주요 API는 `/api/v1/conversations`, `/conversations/{id}/messages`, `/conversations/{id}/generations/{generation_id}`다. 관련 구현은 [main.py](../backend/app/main.py), [prompting.py](../backend/app/prompting.py), 회귀 검사는 [test_context_preservation.py](../tests/test_context_preservation.py)에 있다.
