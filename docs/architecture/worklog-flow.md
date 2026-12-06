# 업무일지 등록, 수정, 삭제, 조회 흐름

> **기준:** 2026-11-16 `dev` 코드 (11-12 단순화, V25 이후). 코드가 바뀌면 이 문서도 함께 고친다.
> **읽는 순서:** 1절에서 전체 구조를 보고, 2~4절(등록, 수정, 삭제)을 본 뒤, 공통으로 쓰이는 5절(비동기 AI 작업)과 6절(색인 작업)을 본다. 조회는 7절이다.

## 1. 한눈에 보기

```mermaid
flowchart LR
    U["사용자 (Web)"]
    subgraph API["API 서버 (Spring Boot)"]
        C["WorklogController"]
        W1["AI 작업 Outbox Worker<br/>(기본 5초 간격)"]
        W2["Light Outbox Worker<br/>(기본 5초 간격)"]
        CB["내부 콜백 API<br/>/internal/..."]
        N["알림 SSE"]
    end
    subgraph DB["업무 DB (PostgreSQL)"]
        T1[("tb_worklog, 파일, 태그, 선행 관계")]
        T2[("tb_worklog_ai_post_process_outbox<br/>SUMMARY / TAG / FILE_SUMMARY")]
        T3[("tb_worklog_light_outbox<br/>INDEX / REINDEX / DELETE")]
    end
    S3[("S3 첨부파일")]
    R[("Redis<br/>Celery 큐, 알림 Stream")]
    subgraph AI["AI 서버 (FastAPI)"]
        AR["접수 라우터 (202)"]
        CG["Celery 일반 Worker<br/>ai_general"]
        CI["Celery 색인 Worker<br/>worklog_index"]
        Q["질의 라우터"]
    end
    subgraph LRS["LightRAG 저장소"]
        L1[("axwms_lightrag DB<br/>KV, 문서 상태")]
        L2[("Qdrant 벡터")]
        L3[("Neo4j 그래프")]
    end
    G["Gemini"]

    U -->|등록/수정/삭제/조회| C
    C -->|원본 + 작업 의도<br/>같은 트랜잭션| DB
    C -->|파일 업로드| S3
    W1 -->|선점| T2
    W2 -->|선점| T3
    W1 -->|HTTP 접수| AR
    W2 -->|HTTP 접수| AR
    AR -->|발행| R
    R --> CG
    R --> CI
    CG -->|start / result 콜백| CB
    CI -->|start / result 콜백| CB
    CG --> G
    CG -->|파일 읽기| S3
    CI -->|원본 읽기 전용 조회| T1
    CI --> LRS
    CI --> G
    CB -->|결과 + 알림 저장| DB
    CB -.->|커밋 후| R
    R -.-> N
    N -.->|SSE| U
    C -->|시맨틱 검색| Q
    Q --> LRS
    Q -->|원본 재검증| T1
    Q --> G
```

**핵심 원칙**
- 사용자 요청(등록, 수정, 삭제)은 **업무 DB에 원본과 작업 의도(Outbox)를 같은 트랜잭션으로 저장하고 바로 응답**한다. AI 호출은 기다리지 않는다.
- AI 작업은 API의 Outbox Worker가 나중에 AI 서버로 보낸다. AI 서버는 접수만 하고 202를 돌려준 뒤, Celery Worker가 실행한다.
- Worker는 실행 직전에 API에 "이 요청이 아직 최신인가"를 묻고(`start`), 끝나면 결과를 콜백(`result`)으로 알린다. API는 최신 요청의 결과만 반영하고 작업별 알림을 만든다.
- AI 서버는 업무 DB에 **쓰지 않는다.** 색인과 검색 때 원본을 **읽기만** 한다.

## 2. 등록

```mermaid
sequenceDiagram
    autonumber
    actor U as 사용자
    participant API as API 서버
    participant S3 as S3
    participant DB as 업무 DB

    U->>API: POST /api/worklogs (본문, 첨부파일, 선행 업무, 태그)
    activate API
    Note over API,DB: 하나의 DB 트랜잭션
    API->>DB: 팀 소속 확인, 기간 검증
    API->>DB: INSERT tb_worklog
    API->>DB: 선행 업무 등록 (버전 조건부 UPDATE로 완료된 선행 업무 차단)
    API->>S3: 첨부파일 업로드
    API->>DB: INSERT tb_file, 상태 이력, 수동 태그
    API->>DB: ai_processing_status = PENDING
    Note over API,DB: BEFORE_COMMIT (WorklogAiPostProcessTrigger)
    API->>DB: INSERT AI 작업 Outbox: SUMMARY, TAG, 파일마다 FILE_SUMMARY
    API->>DB: INSERT Light Outbox: INDEX
    API->>DB: COMMIT
    alt 트랜잭션 롤백
        API->>S3: 올린 파일 삭제 (WorklogFileUploadCompensator)
    end
    API-->>U: 201 Created (worklogId)
    deactivate API
    Note over API,DB: 이후 처리는 5절(일반 AI 작업)과 6절(색인 작업)이 각각 독립적으로 진행
```

- 응답까지 AI 서버를 호출하지 않는다. 원본 저장이 실패하면 작업 의도도 함께 롤백된다.
- 요약, 태그, 파일 요약, 색인은 **서로 독립된 작업**이다. 각각 따로 성공, 실패, 재시도, 알림이 된다.

## 3. 수정

```mermaid
sequenceDiagram
    autonumber
    actor U as 사용자
    participant API as API 서버
    participant S3 as S3
    participant DB as 업무 DB

    U->>API: PATCH /api/worklogs/:id
    activate API
    Note over API,DB: 하나의 DB 트랜잭션
    API->>DB: SELECT tb_worklog FOR UPDATE (업무 잠금 먼저)
    API->>DB: 작성자 확인, 기간과 상태 전이 검증
    API->>DB: UPDATE tb_worklog (변경된 필드만), 상태 이력
    API->>DB: 선행 업무 교체, 태그 추가/삭제
    opt 파일 제거
        API->>DB: tb_file 소프트 삭제, 그 파일의 FILE_SUMMARY 작업 종결 (SUPERSEDED)
    end
    opt 요청 내용 또는 업무 내용이 바뀜
        API->>DB: 진행 중 또는 실패한 SUMMARY / TAG를 새 requestId로 교체 (입력 해시가 바뀐 작업만)
    end
    opt 새 파일 추가
        API->>S3: 업로드
        API->>DB: INSERT tb_file + FILE_SUMMARY 작업 (BEFORE_COMMIT)
    end
    opt 제목, 내용, 태그, 선행 관계 중 하나라도 바뀜
        API->>DB: Light Outbox: REINDEX (BEFORE_COMMIT, WorklogLightIndexTrigger)
    end
    API->>DB: COMMIT
    opt 상태가 완료로 바뀜 (AFTER_COMMIT)
        API->>DB: 이 업무를 선행으로 둔 후행 업무 작성자에게 "선행 완료" 알림
    end
    API-->>U: 200 OK
    deactivate API
    Note over API,DB: 이후 처리는 5절과 6절
```

- 요약/태그 교체 기준: 요청 내용만 바뀌면 진행 중 또는 실패한 SUMMARY를, 업무 내용이 바뀌면 진행 중 또는 실패한 SUMMARY와 TAG를 교체한다. 이미 성공한 작업과 제목, 상태, 태그, 파일만 바꾼 수정은 교체하지 않는다.
- 교체된 옛 요청의 결과가 나중에 와도 `requestId`와 입력 해시가 맞지 않아 무시된다.

## 4. 삭제

```mermaid
sequenceDiagram
    autonumber
    actor U as 사용자
    participant API as API 서버
    participant DB as 업무 DB

    U->>API: DELETE /api/worklogs/:id
    activate API
    API->>API: 내부 토큰 설정 확인 (없으면 AI 문서를 지울 수 없으므로 거절)
    Note over API,DB: 하나의 DB 트랜잭션
    API->>DB: SELECT tb_worklog FOR UPDATE
    API->>DB: 작성자 확인
    API->>DB: UPDATE is_deleted = true (소프트 삭제)
    API->>DB: 진행 중 SUMMARY / TAG / FILE_SUMMARY 전부 종결 (SUPERSEDED)
    API->>DB: Light Outbox: DELETE (BEFORE_COMMIT, DELETE가 다른 의도보다 우선)
    API->>DB: COMMIT
    API-->>U: 200 OK
    deactivate API
    Note over API,DB: 이후 6절 색인 작업이 LightRAG 저장소에서 문서를 지운다
```

- 색인 삭제가 끝나기 전이라도 검색 시 업무 DB의 `is_deleted`를 다시 확인한다. 다만 검증 이후에 삭제되는 동시성 상황까지 차단하지는 않는다(7절).

## 5. 공통: 일반 AI 작업 (요약, 태그, 파일 요약)

```mermaid
sequenceDiagram
    autonumber
    participant W as API: AI 작업 Outbox Worker
    participant DB as 업무 DB
    participant AI as AI 서버 (FastAPI)
    participant Q as Redis (ai_general 큐)
    participant CW as Celery 일반 Worker
    participant EXT as Gemini / S3
    participant CB as API: 내부 콜백
    actor U as 사용자

    loop 기본 5초 간격으로 (설정 가능)
        W->>DB: lease 만료 작업 → FAILED + 실패 알림
        W->>DB: 대기 작업 선점 (FOR UPDATE SKIP LOCKED, attempts+1, lease 설정)
    end
    W->>AI: POST /pipeline/worklog (taskKind=SUMMARY 또는 TAG) 또는 /summarize/files<br/>requestId, inputHash 포함 (DB 트랜잭션 밖)
    AI->>Q: Celery 작업 발행
    AI-->>W: 202 Accepted
    W->>DB: 접수 기록

    Q->>CW: 작업 전달
    CW->>CW: 이미 보관된 결과가 있으면 재전송만 하고 종료
    CW->>CB: POST /internal/worklogs/:id/ai-tasks/start (새 executionId)
    CB->>DB: 업무 잠금, 최신 요청과 유효한 선점인지 확인
    CB-->>CW: execute: true / false
    alt execute = false (교체됐거나 삭제됨)
        CW->>CW: SKIPPED로 종료
    else execute = true
        alt SUMMARY
            CW->>EXT: Gemini로 요약 생성
        else TAG
            CW->>CB: GET /internal/tags (기존 태그 목록)
            CW->>EXT: Gemini로 태그 선택, 생성
        else FILE_SUMMARY
            CW->>EXT: S3에서 파일 내려받기, 텍스트 추출, Gemini 요약
        end
        opt 재시도 가능한 오류 (통신 오류, 429 등)
            CW->>CB: POST .../ai-tasks/attempt-result (retryable)
            CB-->>CW: retryScheduled = true면 backoff 후 다시 발행되고 현재 실행 종료
        end
        Note over CW,CB: 재시도가 예약되지 않은 최종 결과만 아래 절차 수행
        CW->>CW: 결과를 파일로 보관
        CW->>CB: POST .../ai-tasks/result
        Note over CB,DB: 하나의 DB 트랜잭션
        CB->>DB: 업무 잠금 → 결과 권한 확인 (최신 요청, 같은 실행, 첫 결과)
        CB->>DB: 입력 해시가 지금 원본과 같은지 확인
        alt SUMMARY 성공
            CB->>DB: tb_worklog.ai_summary 저장, 처리 완료
        else TAG 성공
            CB->>DB: 태그 연결, 사용 횟수 증가
            CB->>DB: 새로 연결된 태그가 있으면 Light Outbox: REINDEX
        else FILE_SUMMARY 성공
            CB->>DB: tb_file.ai_summary 저장
        else 실패
            CB->>DB: 처리 실패 표시
        end
        CB->>DB: 작업 종결 + 작업별 결과 알림 저장
        CB-->>CW: 200 (ACK)
        CW->>CW: 보관 파일 삭제
        CB-->>U: 커밋 후 Redis Stream → SSE 알림
    end
```

- **시도 한도:** 기본값은 최초 포함 총 4회(`AI_TASK_MAX_ATTEMPTS`로 설정). 전달 실패와 실행 실패가 같은 `attempts`를 쓴다. backoff는 1, 2, 4...초.
- **lease:** `CELERY_TASK_TIME_LIMIT_SECONDS + 60초` 하나. 큐 대기, 실행, 결과 대기 모두 이 안에 끝나야 한다. 넘으면 FAILED와 실패 알림.
- **콜백 전송 실패:** 보관해 둔 결과만 다시 보낸다. AI 작업을 다시 실행하지 않는다. API가 408/429가 아닌 4xx로 거절하면 재전송을 멈추고 lease 만료로 FAILED 처리된다.
- **수동 재시도:** 작성자가 실패 알림에서 `POST /api/worklogs/:id/ai-tasks/:requestId/retry` → 새 `requestId`, attempts 0으로 같은 작업 행을 교체한다. 중복 클릭은 같은 새 요청을 돌려준다.

## 6. 공통: 색인 작업 (INDEX, REINDEX, DELETE)

```mermaid
sequenceDiagram
    autonumber
    participant W as API: Light Outbox Worker
    participant DB as 업무 DB
    participant AI as AI 서버 (FastAPI)
    participant Q as Redis (worklog_index 큐)
    participant CI as Celery 색인 Worker (1개, concurrency=1)
    participant LS as LightRAG 저장소 (lightrag DB, Qdrant, Neo4j)
    participant G as Gemini
    participant CB as API: 내부 콜백
    actor U as 사용자

    loop 기본 5초 간격으로 (설정 가능)
        W->>DB: lease 만료 요청 → FAILED + 실패 알림
        W->>DB: 업무당 한 행인 Light Outbox 선점 (DELETE 우선, 최신 revision)
    end
    W->>AI: POST /light/worklogs-v4/index | reindex | delete (requestId, 내부 토큰)
    AI->>Q: Celery 작업 발행 (업무 ID, requestId, operation만 전달)
    AI-->>W: 202 Accepted (taskId)

    Q->>CI: 작업 전달
    CI->>CB: POST /internal/worklogs/:id/light-index/start (새 executionId)
    CB->>DB: 업무 잠금, 최신 requestId인지 확인 → RUNNING
    CB-->>CI: execute: true / false
    alt execute = false
        CI->>CI: SKIPPED로 종료 (그 사이 더 새로운 수정이나 삭제가 들어옴)
    else INDEX / REINDEX
        CI->>CI: 업무 잠금 (프로세스 내부)
        CI->>DB: 최신 원본 읽기 (제목, 내용, 작성자, 팀, 태그, 선행 관계)
        CI->>LS: 상태 STAGING으로 검색 게이트 닫기
        CI->>LS: 이전 팀과 현재 팀 사본, 전역 문서 정리 (INDEX 재시도 포함)
        CI->>G: 엔티티/관계 추출, 임베딩
        CI->>LS: 전역 workspace 본문, KG 저장 → 팀 소유권 기록 → 팀 workspace 본문, KG 저장
        CI->>LS: 전역 상태 COMPLETED 게시
        opt 중간에 실패
            CI->>LS: 이번에 쓴 부분만 보상 삭제 (팀 → 전역)
        end
        opt 원본이 이미 삭제됨
            CI->>LS: 문서 삭제로 정리
        end
    else DELETE
        CI->>LS: 팀 workspace → 전역 workspace 문서 삭제 (공유 노드는 보존)
    end
    opt 실패했고 설정 오류가 아님
        CI->>CB: POST .../light-index/attempt-failed
        CB-->>CI: 시도 여유가 있으면 true → backoff 후 Outbox가 다시 발행
    end
    Note over CI,CB: 재시도가 예약되면 현재 실행 종료; 최종 결과만 아래 절차 수행
    CI->>CI: 결과를 파일로 보관
    CI->>CB: POST .../light-index/result (COMPLETED / FAILED)
    Note over CB,DB: 하나의 DB 트랜잭션
    CB->>DB: 업무 잠금, 최신 요청과 같은 실행인지 확인
    CB->>DB: light_index_status 갱신 + 작업별 결과 알림
    CB->>DB: 성공이면 Outbox 행 삭제, 최종 실패면 수동 재시도를 위해 행 보존
    CB-->>CI: 200 (ACK) → 보관 파일 삭제
    CB-->>U: 커밋 후 Redis Stream → SSE 알림
```

- **최신 요청만 반영:** A 실행 중 B 수정이 들어오면 A의 결과는 B의 상태, Outbox, 알림을 바꾸지 않는다.
- 색인 Worker는 1개, concurrency=1이다. 업무 잠금이 프로세스 안에서만 유효하기 때문이다.
- 시도 한도와 lease, 수동 재시도 규칙은 5절과 같다.

## 7. 조회

### 7-1. 목록, 상세, 키워드 검색 (AI 서버를 거치지 않음)

```mermaid
sequenceDiagram
    autonumber
    actor U as 사용자
    participant API as API 서버
    participant DB as 업무 DB

    U->>API: GET /api/worklogs (목록, 필터, 페이지)
    API->>DB: 볼 수 있는 범위(전사 / 부서 / 내 팀)로 조회 (jOOQ)
    API-->>U: 목록
    U->>API: GET /api/worklogs/:id
    API->>DB: 권한 확인, 상세, 첨부파일, 선행 관계, 태그 조회
    API-->>U: 상세 (첨부파일은 저장 key를 접근 URL로 변환)
    U->>API: GET /api/worklogs/search/keyword
    API->>DB: 볼 수 있는 범위 안에서 키워드 조회
    API-->>U: 결과
```

### 7-2. 시맨틱 검색 (AI 질의응답)

```mermaid
sequenceDiagram
    autonumber
    actor U as 사용자
    participant API as API 서버
    participant DB as 업무 DB
    participant AI as AI 서버 (질의)
    participant LS as LightRAG 저장소
    participant G as Gemini

    U->>API: GET /api/worklogs/search/semantic?query=...
    API->>DB: 볼 수 있는 범위 계산 → allowedTeamIds<br/>(전사 권한이면 null, 업무가 없는 팀은 제외)
    alt allowedTeamIds = 빈 목록
        API-->>U: 빈 답변
    else
        API->>AI: POST /light/worklogs-v4/query (query, allowedTeamIds, 내부 토큰)
        alt allowedTeamIds = null (전사)
            AI->>LS: 전역 workspace에서 후보 검색
        else 팀 제한
            AI->>LS: 허용 팀 workspace별로 병렬 후보 검색
        end
        LS-->>AI: 후보 업무 ID (벡터 + 그래프)
        AI->>DB: 후보 원본 재조회 (삭제 안 됨, 팀 삭제 안 됨, 허용 팀)
        AI->>LS: 색인 완료(COMPLETED), 색인 팀 = 현재 팀인지 확인
        AI->>DB: 접근 가능한 직접 선행 업무 조회
        AI->>G: 검증된 원본만 문맥으로 답변 생성
        AI-->>API: answer + references
        API-->>U: 답변 + 참조 업무일지
    end
```

- **답변 캐시는 꺼져 있다.** 매 질문마다 검색, 검증, 생성을 한다.
- 답변 생성 문맥은 업무 DB에서 다시 읽은 원본을 기준으로 만든다. 생성 전에 삭제 여부, 허용 팀, 완료 상태와 소유권을 확인하지만, 여러 저장소의 동일 시점 snapshot이나 스트리밍 중 재검증은 보장하지 않는다.
- AI 서버에는 SSE 스트리밍 경로(`/light/worklogs-v4/query/stream`)도 있다. 하지만 현재 API의 시맨틱 검색은 일반 응답 경로만 호출한다.

## 8. 코드 위치

| 흐름 | API (`api/src/main/java/com/ibank/axwms/domain/`) | AI (`ai/app/`) |
|---|---|---|
| 등록, 수정, 삭제 | `worklog/service/WorklogService.java` | |
| 작업 의도 저장 | `worklog/event/WorklogAiPostProcessTrigger.java`, `WorklogLightIndexTrigger.java`, `WorklogLightDeleteTrigger.java`, `file/event/WorklogFileAiSummaryTrigger.java` | |
| 일반 작업 전달 | `worklog/service/WorklogAiTaskOutboxWorker.java` | `router/pipeline.py`, `router/file.py`, `service/pipeline_service.py` |
| 일반 작업 실행 | | `service/ai_task_executor.py`, `task/file_tasks.py`, `service/ai_task_result_delivery.py` |
| 일반 작업 콜백 | `worklog/service/InternalWorklogAiTaskStartService.java`, `InternalWorklogAiTaskResultService.java`, `tag/service/InternalTagAiCallbackService.java` | |
| 색인 전달 | `worklog/service/WorklogLightOutboxWorker.java` | `light/v4/router/worklog_index.py`, `light/v4/service/worklog_index_dispatch_service.py` |
| 색인 실행 | | `task/light_worklog_tasks.py`, `light/v4/service/worklog_index_service.py`, `light/v4/service/lightrag_adapter.py` |
| 색인 콜백 | `worklog/service/InternalWorklogLightIndexService.java` | `service/worklog_index_result_delivery.py` |
| 시간 초과 회수, 수동 재시도 | `worklog/service/WorklogAiTaskRecoveryService.java`, `WorklogAiTaskRetryService.java` | |
| 조회 | `worklog/service/WorklogService.java`, `worklog/service/search/KeywordWorklogSearchService.java`, `LightRagWorklogSearchService.java` | `light/v4/router/worklog_query.py`, `light/v4/service/worklog_query_service.py`, `light/v4/service/worklog_team_scope.py` |
| 알림 전달 | `notification/event/NotificationRedisStreamEventHandler.java`, `notification/redis/NotificationRedisStreamSseSubscriber.java` | |

## 9. 관련 문서

- 왜 이런 구조가 됐는지: [AI 작업 신뢰성](../api/report/ai-task-reliability/README.md), [업무일지 Outbox](../api/report/worklog-outbox/README.md), [색인 비동기화](../api/report/worklog-index-celery/README.md)
- 검색과 권한: [LightRAG v4 전환](../ai/report/lightrag-v4/README.md), [팀별 검색 가이드](../ai/guide/lightrag-team-search.md)
- 선행 업무 동시성: [선행 업무 등록 동시성 제어](../api/report/worklog-dependency-lock/README.md)
