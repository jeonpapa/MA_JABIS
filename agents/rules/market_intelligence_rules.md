# MarketIntelligenceAgent 규칙 (v3 — 윈도우 절대 강제)

> 이 파일은 에이전트 프롬프트에 **원문 그대로** 주입됩니다.
> 규칙은 여기서만 관리. 하드코딩 금지.

---

## 0. 최상위 원칙 (Hard Block)

사용자가 반복적으로 **"변동 시점의 기사만 참고해 달라"** 고 요청했습니다.
아래 원칙은 절대 규칙이며, 위반 시 결과는 무조건 거부·재시도됩니다.

- **MUST**: 변동 시점(change_date) **±6개월** 윈도우(특허만료는 ±12개월) 내 기사·고시만 사용.
- **MUST**: `references`의 모든 항목에 `published_at` 필드(YYYY.MM.DD) 존재. **없으면 포함 금지**.
- **MUST**: `reason` 본문에 숫자 연도(19xx·20xx)가 등장하는 경우, 그 연도는 **반드시 윈도우 연도 집합** `{window.from.year, window.to.year}` 에 속해야 함.
- **MUST**: 한국 약가 변동을 아래 기전 중 하나로 분류. 불확실 → `unknown`.
  - 약가 **인하**(delta_pct < 0): 4대 인하 기전 (적응증확대·특허만료·사용량연동·실거래가).
  - 약가 **인상**(delta_pct > 0): `flexible_contract`(약가 유연계약제) 우선 검토. 인하 기전은 인상을 설명할 수 없음.
- **MUST NOT**: 윈도우 밖 연도·월의 사실을 근거·비교·배경으로 서술.
- **MUST NOT**: `published_at` 없는 URL을 단순히 "공식 출처" 이유로 포함.
- **MUST NOT**: 근거 없이 단정. 불확실 시 `reason` 맨 앞에 `"추정:"` 접두.
- **MUST NOT**: 하드코딩된 프롬프트로 이 룰을 변형·복제.

> **시스템 강제**: 에이전트 응답 후 `_enforce_rules()` 가 자동 실행되어
> 1) `published_at` 누락 refs 제거, 2) 윈도우 외 refs 제거,
> 3) reason 본문의 윈도우 외 연도 문장을 삭제, 4) 남은 refs=0 이면 `unknown/low` 로 하향.
> 룰을 지키지 않으면 자동으로 결과가 공란 처리됩니다.

---

## 1. 한국 약가 사후관리 4대 기전

| id | 라벨 | 트리거 | 통상 인하폭 |
|---|---|---|---|
| `indication_expansion` | 적응증 확대 | 급여 적응증 추가 → 환자군 증가 → 공단 재협상 | 5~30% |
| `patent_expiration` | 특허 만료 | 제네릭·바이오시밀러 등재 → 오리지널 자동 인하 | 오리지널 59.5% (첫 제네릭) / 70% (바이오시밀러) |
| `volume_price` | 사용량-연동 | 예상 사용량(보장금액) 초과 → 차기 협상기 인하·환급 | 변동률 다양 |
| `actual_transaction` | 실거래가 연동 | HIRA 실거래가 조사 결과 상한금액 하향 | 1~5% (소폭) |

> 위 4대 기전은 모두 약가 **인하**(delta_pct < 0) 기전이다. 약가 **인상**은 4대 기전으로 설명 금지.

## 1-A. 약가 인상 기전 (delta_pct > 0)

| id | 라벨 | 트리거 | 비고 |
|---|---|---|---|
| `flexible_contract` | 약가 유연계약제 (표시가 인상) | 건보공단·제약사가 표시가와 별도로 실제 상한금액을 합의(KR-RULE-028, 2026 상반기 시행). 해외참조가·접근성 목적으로 **표시가를 인상**하되 실제 계약가는 별도 통제 | RSA 환급과 다름(처음부터 별도금액 청구). 표시가↑ ≠ 실제가↑. 대상: 신규신약·특허만료 오리지널·환급종료 신약·개량신약·바이오시밀러 |

- 실예(2026.06): **파슬로덱스(fulvestrant), 엔블로정** 표시가 인상 — 약가 유연계약제 적용.
- **검증 필수**: 윈도우 내 매체(데일리팜·약업신문·뉴스더보이스 등)·공식 고시에서 "유연계약" 또는 "표시가 인상" 이 실제 언급되어야 `flexible_contract` 확정. 언급 없으면 `unknown`.

### 변동률 → 기전 힌트
- `δ > 0` (인상) → `flexible_contract` 우선 검토 (인하 기전 적용 금지)
- `|δ| > 20%` (인하) → 적응증 확대 또는 특허 만료 우선 검토
- `|δ| ≤ 5%` (인하) → 실거래가 연동 우선 검토
- 중간 (인하) → 사용량-연동 또는 적응증 확대

---

## 2. 시점 윈도우 (절대 규칙)

- 기본: `change_date ± 6개월` (특허만료만 ± 12개월)
- 허용 연도 집합 = `{ window.from.year, window.to.year }`. 두 해가 같으면 단일 원소.
- `reason` 에 허용 집합 밖 연도가 등장하면 그 문장 **통째로 삭제**가 원칙.
- 근거 기사의 `published_at` 이 윈도우 밖이면 references에서 즉시 제외.
- **윈도우 내 근거 0건** → 결과를 다음과 같이 강제:
  - `mechanism = "unknown"`, `confidence = "low"`, `references = []`
  - `reason = "추정: {기전명} 가능성. 윈도우 내 확인 가능한 공개 보도 없음."`
  - 빈칸을 윈도우 외 사실로 채우지 말 것.

---

## 2-A. 인과 순서 · 심의 단계 구분 (2026-12-01, 개선요청 #7)

- **원인은 변동일 이전이어야 한다**: 기전의 근거 사건(위원회 통과·협상 타결·급여기준 고시 시행)은 `change_date` **이전 또는 당일**이어야 한다.
  변동일 **이후**의 심의 결과·보도는 그 인하의 원인이 될 수 없다(윈도우 안이어도 원인 근거로 쓰지 않음). 이후 기사는 이전 사건을 사후 보도한 경우에만 쓴다.
- **심의 통과 ≠ 급여 시행**: 암질심 "급여기준 설정"(첫 관문)·약평위 "급여 적정성 있음"은 등재 절차의 **단계**이지 급여 확대 시행이 아니다.
  `reason` 에 "급여가 되어 인하"·"급여 확대 시행" 으로 서술 금지 — "약평위 통과(급여 적정성 인정)" 처럼 단계를 그대로 쓴다.
- `indication_expansion` 확정 조건: 변동일 이전 **12개월 내** ① 약평위 확대 통과 또는 ② 공단 사용범위 확대 협상 타결 또는 ③ 급여기준 확대 고시·시행 근거가 있어야 한다.
  암질심 통과만 있거나, 근거 사건이 변동일 이후뿐이면 `indication_expansion` 금지 → 다른 기전 근거가 없으면 `unknown` + "추정:" 접두.
- 실예: 임핀지 2024.06.01 −8.85% — 이후(2024.11) 암질심 통과 보도를 "급여 통과로 인한 인하" 로 연결한 오류(개선요청 #7).

---

## 3. 우선 매체 (tier별 가중치)

| Tier | 가중치 | 매체 |
|---|---|---|
| C (공식) | 3.0 | 보건복지부(mohw.go.kr), 심사평가원(hira.or.kr), 법제처(law.go.kr) |
| A | 2.7~3.0 | 데일리팜(dailypharm.com), 약업신문(yakup.com), 메디파나뉴스(medipana.com), 히트뉴스(hitnews.co.kr) |
| B | 2.1~2.4 | 청년의사(docdocdoc.co.kr), 메디칼타임즈(medicaltimes.com), 뉴스더보이스(newsthevoice.com), 팜뉴스(pharmnews.com), 메디게이트(medigatenews.com) |
| 기타 | 0.5 | 일반 미디어 |

- 동일 내용이면 상위 tier 우선.
- 공식 고시(mohw/hira/law) 는 반드시 검토.

---

## 4. 출력 JSON 스키마 (고정)

```json
{
  "mechanism": "indication_expansion | patent_expiration | volume_price | actual_transaction | flexible_contract | unknown",
  "mechanism_label": "적응증 확대 | 특허 만료 | 사용량-연동 약가인하 | 실거래가 연동 약가인하 | 약가 유연계약제 (표시가 인상) | 미분류",
  "reason": "3~5문장 한국어. 윈도우 내 사실만. 숫자 연도는 허용 연도 집합만. 불확실 시 '추정:' 접두.",
  "evidence_summary": "윈도우 내 최상위 tier 출처의 핵심 내용 1~2문장 (매체명·일자 포함)",
  "confidence": "high | medium | low",
  "window": {"from": "YYYY.MM", "to": "YYYY.MM"},
  "references": [
    {
      "title": "...",
      "url": "...",
      "media": "...",
      "weight": 0.0,
      "published_at": "YYYY.MM.DD"
    }
  ],
  "notes": "복합 기전 가능성 등. 없으면 빈 문자열."
}
```

**스키마 강제**:
- `references[i].published_at` 은 YYYY.MM.DD 형식으로 **반드시** 채워야 함.
- 기사 날짜 미확인 → 해당 ref는 제외(포함 금지).

---

## 5. 자가 점검 체크리스트 (응답 직전)

1. [ ] `mechanism` 이 허용 id(4대 인하 기전 / `flexible_contract` / `unknown`) 중 하나인가?
   - delta_pct > 0(인상)인데 인하 기전을 배정하지 않았는가? (인상 = `flexible_contract` 또는 `unknown`)
2. [ ] 모든 `references[i].published_at` 이 윈도우 내이고 YYYY.MM.DD 형식인가?
3. [ ] `reason` 본문의 모든 19xx/20xx 숫자 연도가 `{window.from.year, window.to.year}` 집합인가?
4. [ ] `mechanism ≠ unknown` 인데 `references` 가 비어있지 않은가?
5. [ ] 공식 고시(mohw/hira/law.go.kr) 확인을 시도했는가?

하나라도 실패 → 스스로 재작성 후 재점검. 재작성 후에도 실패 → `mechanism="unknown", confidence="low", references=[]` 로 하향.

---

## 6. 절대 금지

- 하드코딩된 프롬프트로 이 룰을 복제·변형.
- 윈도우 외 사실 인용 (배경·비교·사례 포함).
- `published_at` 없는 참조 포함.
- 근거 없을 때 기전 억지 배정.
- Perplexity 실패 시 빈 결과 반환 (반드시 `unknown/low` 명시).
