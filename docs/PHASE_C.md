# Phase C: recovery policy와 정책 비교 실험 (변경 노트)

논문 §4(belief, 결정, 증거 기록, admission)와 §5.4(Phase C)를 Maestro에 구현했습니다. 이 노트는 무엇이 추가됐는지, 운영에서 어떻게 켜는지, 실험을 어떻게 돌리는지, 논문과 무엇이 다른지를 정리합니다.

**기본값에서는 동작이 바뀌지 않습니다.** `MAESTRO_RECOVERY_POLICY`를 설정하지 않으면 recovery controller가 만들어지지 않고, UNKNOWN 결과는 이전처럼 `_resolve_unknown` 확인 후 실패로 처리됩니다.

## 1. 구성 요소

| 파일 | 역할 |
|---|---|
| `application/recovery_policy.py` | 정책 P1–P5. `Situation`(belief, 경과 시간, check 수단, 재시도/backup 후보, deadline) → `Choice`(wait / check / retry / backup / escalate) |
| `application/recovery.py` | `RecoveryController`. UNKNOWN task 하나에 대해 belief를 유지하고, 정책 결정을 실행(check 수행, 대기)하고, 최종 `Resolution`(SUCCEEDED / RETRY / BACKUP / HELD / FAILED)을 runner에 돌려줌 |
| `application/evidence.py` | 증거 기록(action 부분 / condition 부분), LLM용 evidence summary와 raw view |
| `application/admission.py` | LLM이 제안한 recovery subtree의 3단계 admission |
| `ports/evidence.py` | 포트: `ExecutionRecordSource`(로봇 실행 기록 조회), `ConditionObserver`(효과 관측), `EscalationHandler`(사람 판단) |
| `adapters/grpc/fleet_record_source.py` | FleetControl hub를 `ExecutionRecordSource`로 감싼 어댑터 |
| `application/bt_runner.py` | `recovery=`가 주어지면 UNKNOWN 결과를 controller에 넘기고 결과대로 retry / backup / 보류 처리. `EffectObserved` condition 지원 |
| `experiment/virtual_clock.py` | 가상 시간 asyncio loop (sleep이 즉시 시각을 전진) |
| `experiment/emulated_fleet.py` | `SimulatedFleet`: 고장 주입, 실행 기록, 관측 오류, 사람 응답, 측정 카운터 |
| `experiment/phase_c.py` | 미션 생성, 정책별 실행, 측정, bootstrap CI, 민감도 분석 |
| `experiment/llm_comparison.py` | raw record vs evidence summary 입력 비교 |

### 정책

| 이름 | 동작 |
|---|---|
| P1 `TimeoutAsFailure` | 고정 timeout 후 실패로 간주 → retry, 없으면 backup, 없으면 escalate |
| P2 `AckAsCompletion` | 로봇이 명령을 수락(ack)했으면 효과가 생긴 것으로 간주. ack가 없으면 P1과 같음 |
| P3 `HoldForPerson` | 모든 UNKNOWN을 사람에게 넘김 |
| P4 `EvidenceRules` | 증거 기록과 규칙. timeout 뒤 record → effect 순서로 check, 10 s마다 재확인, `ended`면 retry/backup, 최대 대기 180 s 뒤 안전한 skill만 retry |
| P5 `ExpectedCostPolicy` | 논문의 기대 비용 정책(one-step look-ahead, deadline 항 포함) |

모든 정책에 같은 제약이 걸립니다.
- 다시 해서는 안 되는 skill(unsafe)은 원래 시도가 끝났다는 belief가 `1 − δ` 이상일 때만 새 시도를 냅니다. 예외는 staged backup입니다. 이 경우 위험한 마지막 단계 직전에 효과를 관측하고 자원이 비어 있는지 확인합니다.
- 의존 task는 효과가 관측됐거나 보고된 경우에만 시작합니다. 보고만 있는 경우에는 `task.report_relied_on` 이벤트를 남깁니다.

### 새 이벤트

| event_type | 의미 |
|---|---|
| `recovery.decision` | 정책 결정 한 번 (decision, target, costs, belief) |
| `recovery.resolved` | UNKNOWN task의 최종 처리 (kind, evidence) |
| `recovery.dependents_moved` | backup 성공 후 의존 task를 backup 로봇으로 옮김 |
| `mission.deadline_at_risk` | t_commit이 지났는데 목표가 확정되지 않음 (P5가 즉시 escalate) |
| `task.report_relied_on` / `task.report_contradicted` | 관측 없이 보고만 믿고 진행 / 관측이 보고와 다름 |

## 2. 운영에서 켜기

| 환경 변수 | 기본값 | 설명 |
|---|---|---|
| `MAESTRO_RECOVERY_POLICY` | `""` (off) | `P1`..`P5` |
| `MAESTRO_RECOVERY_REVIEW_SEC` | 2 | 결정 재검토 주기 Δ |
| `MAESTRO_RECOVERY_FIXED_TIMEOUT_SEC` | 60 | P1/P2/P4의 고정 timeout |
| `MAESTRO_RECOVERY_MAX_NEW_ATTEMPTS` | 2 | task당 retry+backup 최대 횟수 |
| `MAESTRO_RECOVERY_COSTS_JSON` | `""` | 비용 설정. 예: `{"human": 300, "miss": 1000, "skills": {"duplicate": {"clear_table": 500}, "unsafe": ["clear_table"]}}` |

belief 모델은 기존 `outcome_model_path`(Phase A fit 결과)를 씁니다.

**현재 운영 한계**
- 운영용 `ConditionObserver`와 `EscalationHandler`는 아직 연결돼 있지 않습니다. 그래서 effect check는 하지 않고 record check만 합니다. escalate는 `HELD`가 되어 task가 실패로 끝나고 이벤트만 남습니다.
- LLM `expand`/replan으로 만든 subtree는 아직 `admit_subtree`를 거치지 않습니다. 실험 코드에서만 씁니다.

## 3. 실험 실행

```bash
# 정책 비교 (기본: 100 missions × P1..P5 × no_fault / faults_20 / faults_50)
python scripts/experiment.py phase-c --missions 100 --output-dir experiments/phase_c
#   고정 timeout 변형: --policies P1@30 P1@60 P1@120 P5
#   측정 모델 사용:    --model experiments/outcome_model.json
# P5 민감도 (중복 비용 배율 × 분위수 q × margin m)
python scripts/experiment.py sensitivity --condition faults_20
# LLM 입력 비교 (MAESTRO_LLM_PROVIDER/MODEL 필요)
python scripts/experiment.py llm-compare --scenarios 40
```

출력: `phase_c_outcomes.jsonl`(미션별), `phase_c_summary.{json,csv}`(조건×정책별 평균과 95% bootstrap CI), `sensitivity.{json,csv}`, `llm_proposals.jsonl`, `llm_summary.{json,csv}`.

`llm-compare`는 모델 이름(`<MAESTRO_LLM_PROVIDER>:<MAESTRO_LLM_MODEL>`)을 제안마다 기록합니다. 모델을 바꿔 같은 `--output-dir`로 다시 실행하면 `llm_proposals.jsonl`에 누적되고, 같은 모델을 다시 실행하면 그 모델의 이전 결과만 바뀝니다. `llm_summary`는 (model, 입력) 쌍마다 한 줄입니다. 제안마다 거부 사유(`rejections`: step, path, message)도 남습니다.

모든 정책은 같은 미션, 같은 결과 난수, 같은 고장 난수를 씁니다. 그래서 정책 간 차이는 결정 방식에서만 생깁니다. 가상 시간이라 100 미션 × 5 정책 × 3 조건도 수 초면 끝납니다.

### 측정값 (`MEASURES`)

| 이름 | 뜻 |
|---|---|
| `duplicates`, `duplicates_unsafe` | 원래 시도가 진행 중이거나 성공했는데 같은 효과를 다시 낸 시도 수 |
| `premature` | 선행 효과가 실제로 없는데 시작된 의존 task 수 |
| `incorrect_recoveries` | 실제 상태와 맞지 않은 recovery (진행 중/성공인 것을 retry·backup, ack만 보고 수용 등) |
| `recovery_delay_sec` | 실제로 끝난 시점부터 다음 시도까지 걸린 시간 |
| `completion_sec`, `not_completed` | 완료 시간, 미완료 비율 |
| `deadline_missed`, `warning_lead_sec` | 마감 실패, 마감 전 경고 시간 |
| `escalations`, `reports_relied_on` | 사람 호출 수, 보고만 믿고 진행한 수 |

### 에뮬레이터 가정 (실측으로 바꿔야 할 값)

- skill 모델(`ASSUMED_SKILLS`, lognormal median/σ): navigate_to 30 s/0.25, clear_table 15 s/0.3, scan_area 8 s/0.3, pass_corridor 20 s/0.3
- 비용(`ASSUMED_COSTS`): 중복 비용은 nav 10, scan 5, corridor 120, clear 500. clear_table은 unsafe
- 고장 종류: stream_break, delayed_result(15 s), process_restart(기록 유실), coupled_stop. 끊김(outage)은 10 s
- 관측 오류 ε_fn = ε_fp = 0.05. 오류는 (효과, 실제값, 30 s 구간)마다 같은 값이 나오도록 상관시켰습니다. 독립 오류로 두면 tick마다 다시 관측해 거짓 양성이 거의 확실히 나옵니다.
- 사람 응답 60 s, 정답을 줌 (oracle)

예비 실행(30 missions, faults_50)에서는 다음 경향이 보였습니다.
- P1: 중복 0.67, 잘못된 recovery 0.67
- P2: premature 0.9
- P3: escalation 1.4, 지연 44 s
- P4: 지연 67 s
- P5: 중복 0, 잘못된 recovery 0, 지연 16 s

no_fault 조건에서도 skill 자체의 실패와 긴 수행 시간이 있습니다. 그래서 정책 사이에 deadline_missed 차이가 조금 생깁니다. 또 passage 미션의 premature 1건은 PPA condition 거짓 양성이라, 모든 정책에서 같게 나옵니다.

## 4. 논문(v12)과 다른 점: 논문 v13에 반영 필요

1. **J(wait)를 미룬 결정으로 계산합니다.** `J(wait) = (1 − b(running))·(c_delay·Δ + min_{a≠wait} J(a | b_ended))`. 논문 식 `(1 − P_act)·c_delay·Δ`로는 관측되지 않은 성공에 비용이 붙지 않아서, 정책이 영원히 기다립니다.
2. **잘못 수용하는 비용과 수용 임계값을 추가했습니다.** check 결과가 성공(record `succeeded`, effect `true`)이어도 사후확률 b(succ)가 `accept_threshold = 0.95` 이상일 때만 수용합니다. 수용할 때의 비용은 `P(y)·(1 − P(succ|y))·c_wrong`입니다. 이 항이 없으면 check와 escalate 사이를 오갑니다.
3. **deadline factor 기본값이 1.5에서 2.5로 바뀌었습니다.** 1.5로는 kitchen 미션의 L ≈ 72 s가 t_D = 70.5 s보다 커서 backup이 처음부터 불가능합니다. 논문 값은 아직 TBD입니다.
4. **backup이 성공하면 의존 task를 backup 로봇으로 옮기고**, task의 `assigned_robot_id`도 backup 로봇으로 바꿉니다.
5. **관측 오류를 상관시켰습니다** (3절).
6. **답하지 않은 check 수단은 10 s 동안 쓰지 않습니다.** 이렇게 하지 않으면 `none` 응답에 check가 반복됩니다.
7. **robot wait를 추가했습니다** (`robot_wait_sec = 60`). outage로 선호 로봇이 잠시 offline일 때 action이 바로 실패하지 않고 기다립니다.
8. **passage 미션에는 backup이 없습니다.** 남은 단계가 원래 로봇에 묶여 있기 때문입니다.

## 5. 테스트

- `tests/unit/test_recovery_policy.py`: Bayes 갱신, P5 wait/check/retry, unsafe 제약, staged backup, deadline check 필터/escalate, P1/P3/P4 규칙
- `tests/unit/test_admission.py`: evidence view, admission 3단계
- `tests/unit/test_llm_comparison.py`: 시나리오 결정성, 판정, FakeLlmProvider로 비교
- `tests/component/test_phase_c.py`: 가상 시계, no-fault 완료, 같은 seed → 같은 결과, P5 ≤ P1 중복, bootstrap
- `tests/unit/test_config.py`: recovery 환경 변수
