# 실험 도구 1단계: 실행 기록 추출·고장 주입·hidden-outcome 모형

이 문서는 논문 「Evidence-Grounded Execution and Recovery of LLM-Assisted Behavior Trees for Heterogeneous Multi-Robot Service Systems」의 Phase A(실행 데이터 수집)와 Phase B(고장 주입과 예측 정확도) 실험을 Maestro에서 수행하기 위해 추가한 코드를 정리합니다.

- 작업일: 2026-12-28
- 범위: Maestro 저장소(`A.RobotAI-Robot-RoboClaw-Maestro`)만 수정합니다. Robo-Claw 저장소는 수정하지 않습니다.
- 검증: `pytest` 209건 통과(기존 187건 + 신규 22건), `ruff check`·`ruff format --check` 통과
- **기본 동작은 바뀌지 않습니다.** 고장 주입은 `MAESTRO_FAULT_PLAN_PATH`를 설정할 때만 켜집니다. 나머지는 오프라인 스크립트입니다.

## 1. 요약

| 항목 | 내용 | 파일 |
| --- | --- | --- |
| Task 이벤트 필드 추가 | `task.status_changed` payload에 `robot_id`, `skill_name`, `attempt`, `error_code` 추가 (기존 키 유지) | `domain/task.py` |
| 실행 시도 추출 | 이벤트에서 시도별 시작·종료·결과·지속시간을 뽑음. UNKNOWN·TIMED_OUT은 censored로 표시 | `experiment/attempts.py` |
| hidden-outcome 모형 | belief 계산(논문 Eq. 1–2), 재시작 전이, Bayes 갱신(Eq. 3), Dirichlet·log-normal 추정, Kaplan–Meier, Brier·log score | `experiment/outcome_model.py` |
| 고장 주입 | `RobotGateway` 래퍼. 고장 4종: stream_break, delayed_result, process_restart, coupled_stop. JSONL 로그 기록 | `experiment/fault_injection.py` |
| 예측 평가 | 고장 로그, 정답 라벨, 모형으로 belief를 계산하고 점수를 냄. 기준 예측기 2종과 비교 | `experiment/belief_evaluation.py` |
| CLI | `export-attempts`, `fit-model`, `label-template`, `evaluate` | `scripts/experiment.py` |
| 설정 | `MAESTRO_FAULT_PLAN_PATH` (비어 있으면 꺼짐) | `config.py`, `main.py` |
| 예시 | 고장 계획 JSON 예시 | `docs/examples/fault_plan.example.json` |
| 데이터 제외 | 실험 출력 폴더 `experiments/`를 `.gitignore`에 추가 | `.gitignore` |

## 2. 변경 상세

### 2.1 Task 이벤트 (`domain/task.py`) — 기존 코드에 영향 있음

- `task.status_changed` 이벤트 payload에 키 4개를 추가했습니다.
  - `robot_id`
  - `skill_name`
  - `attempt`
  - `error_code`
- 기존 키(`mission_id`, `from`, `to`)와 이벤트 종류는 그대로입니다. 웹 UI나 이벤트 스트림처럼 payload를 dict로 읽는 곳은 영향이 없습니다.
- payload 전체를 `==`로 비교하는 테스트가 있으면 수정해야 합니다. 저장소 안에서는 `tests/unit/test_task.py` 1건이 해당되어 함께 수정했습니다.
- 이유: 재시도나 backup으로 같은 Task가 다른 로봇에서 다시 실행될 수 있습니다. 시도별 로봇과 스킬을 이벤트만으로 알 수 있어야 지속시간 분포를 로봇·스킬별로 추정할 수 있습니다.
- 이전에 기록된 이벤트에는 이 키가 없습니다. 이때 `export-attempts`는 미션 저장소의 Task 정보(마지막으로 배정된 로봇)로 보충합니다.

### 2.2 실행 시도 추출 (`experiment/attempts.py`)

- 시도는 Task가 `RUNNING`이 될 때 시작합니다. 다음 종료 전이에서 끝나며, 결과는 아래와 같이 정합니다.

  | 다음 전이 | 결과 | censored |
  | --- | --- | --- |
  | `SUCCEEDED` | succeeded | 아니오 |
  | `FAILED` | failed | 아니오 |
  | `CANCELLED` | stopped | 아니오 |
  | `UNKNOWN`, `TIMED_OUT` | 없음 (결과 미상) | 예 |

- `CANCEL_REQUESTED`는 중간 상태이므로 시도를 끝내지 않습니다.
- `SKILL_NOT_DISPATCHABLE`(로봇에 보내기 전 거부)은 실행이 아니므로 제외합니다.
- 주의: 현재 Maestro는 `ACCEPTED`와 `RUNNING`을 dispatch 시점에 연달아 기록합니다. 따라서 시작 시각은 "로봇이 수락한 시각"이 아니라 "Maestro가 명령을 보낸 시각"입니다.

### 2.3 hidden-outcome 모형 (`experiment/outcome_model.py`)

- 표준 라이브러리만 씁니다. SciPy 의존성은 추가하지 않았습니다.
- `belief(params, e, e_last)`: 수락 후 경과시간 `e`, 마지막 연락 시점의 경과시간 `e_last`로 {running, succeeded, failed, stopped} 확률을 계산합니다.
- `apply_restart` / `belief_with_restart`: 로봇 재시작(새 세션)은 증거가 아니라 상태 전이로 다룹니다. running 확률을 stopped로 옮기고, 그 뒤로는 값이 고정됩니다.
  - ⚠ 재시작하면 실행 중이던 스킬이 실제로 멈추는지 로봇 플랫폼별로 먼저 확인해야 합니다.
- `observe_effect`: 효과를 관측했을 때 Bayes 갱신을 합니다. 관측 오류율 `eps_false_negative`와 `eps_false_positive`를 씁니다.
- 추정
  - `dirichlet_posterior_mean`: 결과 확률 π_o를 추정합니다.
  - `fit_lognormal(durations, censored)`: censoring을 반영한 log-normal 최대우도 추정입니다(2차원 Nelder–Mead).
  - `kaplan_meier`: 생존곡선을 계산합니다.
- 평가: `brier_score`(다중 클래스), `log_score`.
- `OutcomeModel.lookup(robot, skill)`는 아래 순서로 찾습니다. 데이터가 적은 로봇은 다른 로봇과 합친 값(fleet pooling)을 씁니다.
  1. `robot|skill`
  2. `*|skill`
  3. `*|*`

### 2.4 고장 주입 (`experiment/fault_injection.py`)

- `FaultInjectingRobotGateway`는 기존 gateway(FleetControl/RosGrpc)를 감쌉니다. 규칙에 맞는 명령이 들어오면 아래 순서로 처리합니다.
  1. 고장 종류를 무작위로 고릅니다.
  2. 고장 시각을 `uniform(0, window_factor × median_duration_sec)`에서 뽑습니다.
  3. 그 시각까지 명령이 끝나지 않았으면, Maestro에는 전송 오류를 돌려줍니다. 기존 dispatcher는 이를 `UNKNOWN`으로 처리합니다.
  4. 실제 명령은 백그라운드에서 계속 진행되고, 나중에 도착한 실제 결과도 로그에 남깁니다.

  | 종류 | Maestro가 보는 것 | 로봇 |
  | --- | --- | --- |
  | `stream_break` | 연결 끊김. `outage_sec` 동안 ping·status·cancel 실패 | 계속 실행 |
  | `delayed_result` | 결과 미수신. 연결은 정상 | 계속 실행 |
  | `process_restart` | 연결 끊김, `commands.process_restart` 실행 | 명령 처리 프로세스 재시작 |
  | `coupled_stop` | 연결 끊김, `commands.coupled_stop` 실행 | 로봇 SW 정지 (통신과 동작이 함께 끝남) |

- **안전**: `emergency_stop`은 고장 주입·지연·차단 대상이 아닙니다. 항상 바로 전달됩니다.
- 명령(`commands`)은 shell 없이 `argv` 배열로 실행합니다. `{robot_id}`는 실제 로봇 ID로 바뀝니다. 고장 계획 파일은 실험 담당자만 작성하세요. 이 파일에 적힌 명령이 Maestro 호스트에서 실행됩니다.
- 로그(`log_path`, JSONL)에 기록되는 이벤트는 다음과 같습니다.
  - `fault_applied`, `fault_not_applied`, `fault_skipped`
  - `remote_outcome_after_fault`: 고장 이후 실제로 도착한 결과
  - `fault_command_finished`
  - `outage_ended`
- 각 이벤트에는 `task_id`, `idempotency_key`, `attempt_id`, epoch 시각, ISO 시각이 함께 남습니다.
- 한계
  - stream_break와 delayed_result는 Maestro 쪽에서 흉내 낸 것입니다. 로봇 쪽 네트워크를 실제로 끊지는 않으므로, 로봇이 연결 끊김에 어떻게 반응하는지는 이 실험에 포함되지 않습니다. 실제 네트워크 단절은 `tc`나 `iptables`로 별도 수행해야 합니다.
  - 고장 뒤에도 robot registry는 로봇을 다시 사용 가능하다고 볼 수 있습니다. Phase B에서는 미션을 한 번에 하나씩 실행하세요.

### 2.5 예측 평가 (`experiment/belief_evaluation.py`)

- Phase B에서는 코디네이터가 belief에 따라 행동하지 않습니다. 따라서 belief는 기록된 시각과 모형만으로 계산되는 값이므로, 실행 중에 기록하지 않고 나중에 오프라인으로 계산합니다. 이렇게 하면 운영 실행 경로를 바꾸지 않아도 됩니다.
- 재시작 시각은 `process_restart` 명령이 끝난 시각(`exit_code` 0)으로 근사합니다.
- 기준 예측기는 2종입니다.
  - `majority`: 라벨에서 가장 많은 상태를 항상 예측합니다.
  - `prior_only`: 경과시간을 무시하고 π_o만 씁니다.
- 결과는 고장 종류별·시간 구간별로 나옵니다. 구간 기본값은 0–10, 10–30, 30–60, 60–120, 120초 이상입니다. reliability diagram용 데이터도 함께 만듭니다.

## 3. 실험 절차

### Phase A: 정상 실행 데이터

```bash
# 1. 평소처럼 미션을 반복 실행한다 (고장 주입 끔).
# 2. 이벤트를 시도 CSV로 추출한다. 이벤트 보존 기간(MAESTRO_EVENT_RETENTION_DAYS, 기본 30일)
#    이 지나면 삭제되므로 실험 직후 추출한다.
python scripts/experiment.py export-attempts --database-url sqlite:///maestro.db \
    --output experiments/attempts.csv
# 3. 모형을 추정한다. 관측 오류율은 장면 분석 결과와 정답을 비교해 별도로 구한 값을 넣는다.
python scripts/experiment.py fit-model --attempts experiments/attempts.csv \
    --output experiments/outcome_model.json --km-output experiments/kaplan_meier.csv \
    --eps-fn 0.05 --eps-fp 0.05
```

- 추정용과 평가용(held-out) 데이터는 세션(날짜) 단위로 나눕니다. 예를 들어 `--since`로 기간을 나누거나 CSV를 분리합니다.

### Phase B: 고장 주입과 예측 정확도

```bash
# 1. 고장 계획을 만든다 (docs/examples/fault_plan.example.json 참고).
#    median_duration_sec는 Phase A에서 구한 스킬별 중앙값을 넣는다.
export MAESTRO_FAULT_PLAN_PATH=experiments/fault_plan.json
# 2. Maestro를 재시작하면 로그에 "FAULT INJECTION ENABLED" 경고가 나온다. 미션을 하나씩 실행한다.
# 3. 라벨링 양식을 만든다 (고장 후 5초 간격, 120초까지).
python scripts/experiment.py label-template --fault-log experiments/fault_log.jsonl \
    --output experiments/labels.csv --step 5 --horizon 120
# 4. 로봇 로그·위치·외부 카메라로 true_state(running/succeeded/failed/stopped)를 채운다.
# 5. 평가한다.
python scripts/experiment.py evaluate --model experiments/outcome_model.json \
    --fault-log experiments/fault_log.jsonl --labels experiments/labels.csv \
    --output-dir experiments/results
```

- 결과 파일
  - `belief_rows.csv`: 라벨별 예측값
  - `scores_summary.csv`: 예측기, 고장 종류, 시간 구간별 Brier와 log score
  - `reliability_model.csv`: reliability diagram용 데이터
- **실험이 끝나면 `MAESTRO_FAULT_PLAN_PATH`를 반드시 지우세요.** 운영 환경에서 설정하면 안 됩니다.

## 4. 다음 단계 (이번 커밋에 포함하지 않음)

| 항목 | 필요한 실험 |
| --- | --- |
| evidence 저장소 (관측의 출처·시각·유효기간) | Phase C P4·P5 |
| condition 노드가 intended/unknown이면 Running 반환 | Phase C P4·P5 |
| recovery policy (wait/check/retry/backup/escalate), UNKNOWN 수동 처리 대체 | Phase C P5 |
| 정책 전환 설정 (P1 timeout=실패, P2 ACK=완료) | Phase C 비교 |
| fake fleet가 측정 분포로 결과·지속시간을 생성 | Phase C 에뮬레이션 |
| 실행 ID로 결과를 조회하는 기능 (Robo-Claw 프로토콜 확장) | check 동작 |
| LLM 입력을 원시 기록과 evidence 요약 중에서 선택 | LLM 복구 비교 |

이 항목들은 BT 실행 의미를 바꾸므로 별도 커밋과 리뷰로 진행합니다.

## Phase C

정책 비교(P1–P5), 민감도 분석, LLM 입력 비교는 [PHASE_C.md](PHASE_C.md)를 보세요 (`scripts/experiment.py phase-c | sensitivity | llm-compare`).
