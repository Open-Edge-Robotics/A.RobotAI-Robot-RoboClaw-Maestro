# Mission deadline과 결정 시각 (변경 노트)

미션에 마감 시각(mission deadline)을 둘 수 있게 했습니다. 마감이 있는 미션은 BT runner가 tick마다 **확인(check)과 backup 투입 결정을 언제까지 해야 하는지** 계산하고 이벤트로 알립니다.

**이 변경은 실행 흐름을 바꾸지 않습니다.** 명령 전송, 취소, task 상태 변경, backup 자동 투입은 하지 않습니다. deadline이 없는 미션은 이전과 완전히 같게 동작합니다. 실제 결정(wait / check / backup / escalate)은 운영자나 recovery policy([PHASE_C.md](PHASE_C.md), `MAESTRO_RECOVERY_POLICY`)가 맡습니다.

## 용어 규칙

| 말 | 뜻 | 예 |
|---|---|---|
| deadline | 시각 | mission deadline `t_D` |
| timeout | 어떤 사건부터 잰 시간 길이 | response timeout, check timeout |
| threshold | 확률의 경계 | duration quantile `q`, confirmation `δ` |

"mission_deadline_timeout"처럼 둘을 섞은 이름은 쓰지 않습니다.

## 계산

어떤 task의 결과가 아직 확정되지 않았을 때(ASSIGNED, ACCEPTED, QUEUED, RUNNING, UNKNOWN, TIMED_OUT), backup 로봇 r'가 대신 수행하는 계획(recovery plan)을 만듭니다.

- **계획에 들어가는 단계**
  - 원래 로봇이 그 task까지 연달아 수행한 task들. 예: `navigate_to` → `clear_table`. 이 효과는 원래 로봇에만 해당하므로 r'가 다시 해야 합니다.
  - 그 task에 의존하는, 아직 끝나지 않은 task들. 원래 로봇에 배정된 것은 r'로 옮깁니다.
- `L = ℓ + Σ 단계별 소요 시간(q 분위수) + 관측 시간`
  - 단계별 분위수의 합은 합의 분위수보다 크거나 같으므로, L은 보수적인 값입니다.
- `t_commit = t_D − L − m`: r'를 투입해도 마감을 지킬 수 있는 마지막 시각
- `t_check = t_commit − τ_chk`: check 결과가 t_commit 결정에 쓰일 수 있는 마지막 시작 시각
- 후보 r'가 여럿이면 t_commit이 가장 늦은 계획을 기준으로 삼습니다. 후보 조건은 원래 로봇이 아니고, `is_eligible`(온라인이고 필요한 capability가 있음)을 만족하며, 소요 시간을 알 수 있는 로봇입니다.

**예** (논문 3.5절): t_D = 120 s이고 r2의 소요 시간이 이동 35 s, 치우기 15 s일 때
- L = 1 + 35 + 2 + 15 = 53 s
- t_commit = 62 s
- t_check = 58 s

## 이벤트 (`orchestrator.events`, 각각 task 시도마다 또는 미션마다 한 번)

| event_type | 시점 | aggregate |
|---|---|---|
| `task.deadline_check_due` | 다음 review(poll 주기 뒤)가 t_check를 넘길 때 | task |
| `task.deadline_commit_due` | 다음 review가 t_commit을 넘길 때 | task |
| `mission.deadline_at_risk` | t_commit이 지났는데 task가 아직 끝나지 않았을 때, 또는 backup 계획이 없을 때(후보 로봇 없음, 소요 시간 모름) | task |
| `mission.deadline_missed` | t_D가 지났는데 미션이 끝나지 않았을 때, 또는 미션이 t_D 이후에 끝나거나 성공하지 못했을 때 | mission |
| `mission.deadline_met` | 미션이 t_D 전에 SUCCEEDED로 끝났을 때 | mission |

- payload에는 `deadline_at`, `task_status`, `robot_id`, `recovery`(backup_robot_id, lead_time_sec, commit_at, check_at, steps)가 들어갑니다.
- 재시도로 `attempt_count`가 바뀌면 그 task는 다시 검토하고 이벤트도 다시 냅니다.
- BT run snapshot(`GET /api/v1/missions/{id}/behavior-tree`의 `run.deadline`)에는 남은 시간, timing 설정, task별 backup 후보 목록이 들어갑니다.

## API

- `POST /api/v1/missions`에 선택 필드 `deadline_sec`(수락 시점부터 N초 안에)와 `deadline_at`(ISO 8601 절대 시각)을 추가했습니다. 둘 중 하나만 줄 수 있습니다.
- `POST /api/v1/missions/{mission_id}/deadline`
  - `{"deadline_sec": 120}` 또는 `{"deadline_at": "..."}`로 설정합니다.
  - `{}`를 보내면 deadline을 지웁니다.
  - 실행 중인 미션에도 적용됩니다.
- 저장 위치는 `mission.constraints["deadline_at"]`(ISO 문자열)입니다. 미션은 JSON으로 저장되므로 **DB 스키마 변경이나 마이그레이션은 없습니다.**

## 설정 (환경 변수)

| 변수 | 기호 | 기본값 | 뜻 |
|---|---|---|---|
| `MAESTRO_DEADLINE_DISPATCH_LATENCY_SEC` | ℓ | 1 | 명령을 보낸 뒤 수락하기까지의 상한 |
| `MAESTRO_DEADLINE_OBSERVE_SEC` | | 2 | 계획 끝에서 목표를 확인하는 관측 시간 |
| `MAESTRO_DEADLINE_MARGIN_SEC` | m | 5 | 여유. BT poll 주기 이상으로 둠 |
| `MAESTRO_DEADLINE_CHECK_TIMEOUT_SEC` | τ_chk | 4 | check 하나에 허용하는 최대 시간 |
| `MAESTRO_DEADLINE_DURATION_QUANTILE` | q | 0.95 | 소요 시간 분위수 (0~1) |
| `MAESTRO_DEADLINE_CONFIRM_DELTA` | δ | 0.05 | 반복하면 안 되는 skill의 재시도 조건 `b(failed)+b(stopped) ≥ 1−δ` (`retry_confirmed`) |
| `MAESTRO_SKILL_DURATIONS_JSON` | | 비어 있음 | `{"r2\|navigate_to": 35, "*\|clear_table": 15}` 형식(초). 정한 값 그대로 쓰며 q는 적용하지 않음 |
| `MAESTRO_OUTCOME_MODEL_PATH` | | 비어 있음 | `scripts/experiment.py fit-model` 결과 JSON. 성공 소요 시간 LogNormal의 q 분위수를 쓰며, 위 JSON보다 먼저 적용 |

소요 시간이 하나도 설정되지 않았다면, 마감이 있는 미션의 진행 중 task마다 `mission.deadline_at_risk`(reason: no backup plan with known durations)가 한 번 나옵니다.

## 파일

- 새 파일
  - `src/robo_claw_maestro/application/deadline.py`: TimingSettings, FixedDurations/ModelDurations/ChainedDurations, recovery_steps, lead_time, decision_times, DeadlineMonitor, retry_confirmed
  - `tests/unit/test_deadline.py`
- 수정한 파일
  - `application/bt_runner.py`: `deadline_monitor` 인자(선택), tick 뒤 `_review_deadline`, 종료 시 met/missed, snapshot의 `deadline`
  - `api/app.py`: MissionInput의 deadline 필드, deadline 엔드포인트, `create_app(deadline_monitor=...)`
  - `main.py`: `build_deadline_monitor(settings)`
  - `config.py`: 위 환경 변수
  - `tests/component/test_bt_runner.py`, `tests/unit/test_config.py`, `tests/integration/test_api.py`: 테스트 추가
- 테스트: 225 passed. ruff check와 format 통과.

## 기존 설정과의 관계 (바꾸지 않음)

| 기존 설정 | 기본값 | 관계 |
|---|---|---|
| `Task.deadline` | | 아직 RUNNING 전인 task만 TIMED_OUT으로 만듭니다. mission deadline과는 별개입니다 |
| `Task.timeout_sec` / FleetControl command timeout (τ_resp) | 300 s | 만료되면 UNKNOWN이 될 뿐 결정은 하지 않습니다. 결정 시각은 이 값과 상관없이 t_commit 기준으로 계산합니다. snapshot에 `response_timeout_sec`로 함께 보여 줍니다 |
| `MAESTRO_HEARTBEAT_TIMEOUT_SEC` (τ_hb) | 15 s | 이 값으로 offline이 된 로봇은 backup 후보에서 빠집니다 |
| `pose_max_age_sec` (τ_fresh) | 5 s | 바꾸지 않았습니다 |

## 아직 하지 않은 것

- **자동 결정**: 정해진 시각에 실제로 check를 실행하거나 backup을 투입하는 것. 이 recovery policy(논문 Phase C)는 아직 없습니다.
- **check 실행기**: τ_chk는 결정 시각 계산에만 쓰입니다. 실행 기록 조회 RPC는 RoboClaw에 아직 없습니다(아래 참고).
- **여러 task의 backup 로봇 경쟁**: 각 task를 독립적으로 계산하므로, 같은 backup 로봇을 두 task가 동시에 쓰려는 경우는 고려하지 않습니다.

## RoboClaw 연동 (protocol 확장)

RoboClaw 검토에서 "필요"로 분류한 7개 항목을 두 저장소에 반영했습니다. protocol은 필드 추가만 했으므로 구버전 robot이나 Maestro와도 동작합니다. 자세한 내용은 `docs/PROTOCOL.md`의 "진행 보고, 실행 기록 조회, 시계" 절에 있습니다.

| # | 필요 항목 | RoboClaw | Maestro |
|---|---|---|---|
| 1 | 진행 보고와 시각 | `ACCEPTED`·`QUEUED`·`RUNNING` TaskUpdate, accepted/started/finished_at_ms (journal 컬럼 추가). `started_at_ms`는 agent 큐에서 실제로 시작한 시각(AgentStatus.request_id). `ExecuteTask`는 feedback progress(0–100)를 `RUNNING`으로 전달 | `command_progress()`에 기록 |
| 2 | 실행 기록 조회 | `QueryCommand` 응답, 실행 중인 명령을 다시 보내면 `RUNNING`으로 답함 | `query_command()` (τ_chk timeout) |
| 3 | 식별자 | TaskUpdate에 idempotency_key, attempt_id, mission_id | 늦게 온 결과를 `late_results()`에 보관 |
| 4 | timeout 구분 | `SKILL_TIMEOUT`, `DEADLINE_EXPIRED`, `DEADLINE_EXCEEDED` | 기존 경로로 `result["error_code"]`에 전달 |
| 5 | 큐 대기 시간 | agent 큐 대기 시간을 skill과 자연어 task timeout에서 뺌. 1초 미만은 `DEADLINE_TOO_SHORT`로 거부 | — |
| 6 | 텔레메트리 | current_task_id, current_skill, queue_depth, operational_state, pose 측정 시각 | 기존 필드 그대로 사용 |
| 7 | 시계 동기화 | server_time_ms로 offset을 보정하고, 2초를 넘으면 경고 | `server_time_ms`, `timeout_ms` 전송 |

RoboClaw의 ROS msg(`ExecuteSkill.srv`, `ExecuteTask.action`, `AgentStatus.msg`)에 필드를 추가했으므로 로봇 workspace를 다시 빌드해야 합니다. 다시 빌드하지 않은 로봇은 `QUEUED` 없이 넘긴 시점에 `RUNNING`을 보냅니다.

**아직 연결하지 않은 것:** `query_command()`와 `late_results()`는 API만 있습니다. BT runner와 reconciliation이 이를 써서 UNKNOWN을 해소하는 것은 Phase C에서 합니다.

## RoboClaw 검토 결과 (원문, 위 표로 반영됨)

RoboClaw를 수정하지 않아도 이 변경은 그대로 동작합니다. 다만 결정 시각과 check의 정확도는 다음 항목에 달려 있습니다.

**필요한 변경** (없으면 latency, 경과 시간, check를 믿을 수 없음)
1. **진행 상황 보고**: 수락, 시작, 진행 상태를 보내는 non-terminal TaskUpdate와 `accepted_at_ms`, `started_at_ms`, `finished_at_ms`가 필요합니다. 지금은 terminal TaskUpdate만 보내고, progress는 0 아니면 100입니다.
2. **실행 기록 조회**: `QueryCommand{idempotency_key|command_id}` 같은 조회 수단이 필요합니다. 지금은 RUNNING 상태의 명령을 다시 보내면 ack만 오고 아무 응답이 없습니다.
3. **식별자**: TaskUpdate에 `idempotency_key`, `attempt_id`(가능하면 `mission_id`도)를 넣어야 합니다. 그래야 재전송·replay된 결과를 task에 정확히 연결할 수 있습니다.
4. **timeout 구분**: skill timeout이나 deadline 초과를 구분할 수 있는 `error_code`가 필요합니다. 지금은 빈 문자열입니다.
5. **큐 대기 시간**: 큐에서 기다린 시간도 deadline에 포함하고, 시작 직전에 deadline을 다시 확인해야 합니다. 남은 시간이 1초 미만이면 1초로 올려서 실행하는데, 이것도 고쳐야 합니다.
6. **텔레메트리**: `current_task_id`, `current_skill`, `queue_depth`, `operational_state`를 채워야 합니다. `observed_at_ms`는 보내는 시각이 아니라 pose를 측정한 시각이어야 합니다.
7. **시계 동기화**: `deadline_ms`는 Maestro 시계 기준 절대 시각인데, 로봇은 자기 시계와 비교합니다. NTP나 chrony를 필수로 하거나, 상대 timeout을 함께 보내야 합니다.

**권장**
- `mark_delivered`를 호출해 재연결할 때마다 같은 결과 최대 500건을 다시 보내지 않도록 합니다.
- journal을 `/tmp`가 아닌 영속 볼륨으로 옮깁니다.
- 재시작할 때 남아 있는 RUNNING 행을 `ROBOT_RESTARTED`로 정리하고 보고합니다.
- disconnect 대기(30 s)와 재연결을 병렬로 실행합니다.
- 정지 확인(stop acknowledgement)을 timestamp와 함께 보냅니다.
- 큐에 있는 명령도 취소할 수 있게 합니다.
- 큐를 우회하는 "영역 정리 확인" check skill을 만들고, skill 예상 소요 시간을 capability manifest에 넣습니다. 그 값은 `MAESTRO_SKILL_DURATIONS_JSON`의 입력이 됩니다.

**필요 없음**: 완료된 명령의 idempotent 재전송 처리, 도착 시 이미 지난 deadline의 거부, deadline을 skill timeout으로 넘기는 것, disconnect 정책 모드, stop skill을 통한 취소 경로.
