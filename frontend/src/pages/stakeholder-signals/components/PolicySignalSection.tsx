import { useEffect, useId, useRef, useState } from 'react';
import { ApiError } from '@/api/client';
import { fetchSignals, safeHttpUrl, type SVPolicySignal, type SVSignalEvidence, type SVSignalList } from '@/api/stakeholder';
import { IntegrityBadge, LocatorMatchBadge } from './GradeBadge';
import { ExcerptToggle } from './statementDetail';
import { josaIGa, ORG_SHORT } from '../sketch/helpers';

// 스케치 001 section.card.policy-signal (#policySignal) — loadPolicySignal() 이 그리는 마크업 그대로.
//   eyebrow · policy-head(h2 제목 / p thesis / .signal-state "분석 가설 · 공식선언 아님")
//   .confidence(방향성 x/10 · 시행모형 x/10) · .policy-grid(확인된 근거 | 잠재 이점) · .contract · .policy-limit · .policy-links
// 확인된 근거(confirmed_evidence)와 분석 추론(analyst_inference)·미확인 범위(not_confirmed)는 스케치처럼 서로 다른 상자에 둔다
// (소스 README 규칙 6). 신뢰도는 분석가 판단임을 라벨로 밝힌다(보정된 확률 아님).
// 로딩·빈·오류 상태 문구도 스케치 그대로.

const TARGET_SIGNAL = 'SIG-NHIS-FLEX-RSA-COMPOSITE-20261015';
const ROLE_MAP: Record<string, string> = { direct_support: '직접 지지', planned_policy: '추진 정책', adjacent_context: '인접 맥락' };
const STATUS_MAP: Record<string, string> = { analyst_hypothesis: '분석 가설 · 공식선언 아님' };

type State =
  | { kind: 'loading' }
  | { kind: 'ready'; signal: SVPolicySignal; signals: SVPolicySignal[]; importStatus: SVSignalList['import_status'] }
  | { kind: 'missing' }
  | { kind: 'http'; status: number }
  | { kind: 'shape' };

function score(v?: number | null): string {
  return typeof v === 'number' ? `${(v * 10).toFixed(1)}/10` : '—/10';
}

function shortOrg(s?: string | null): string {
  return (s && ORG_SHORT[s]) || s || '';
}

/** 근거 출처 링크 — 스케치의 3개 링크(인물별 1개, 정책자료)를 confirmed_evidence.source 로 만든다. */
function evidenceLinks(ev: SVSignalEvidence[]): { href: string; label: string }[] {
  const seen = new Set<string>();
  const out: { href: string; label: string }[] = [];
  ev.forEach(e => {
    const href = safeHttpUrl(e.source?.url);
    const who = e.person || '';
    if (!href || seen.has(who) || seen.has(href)) return;
    seen.add(who);
    seen.add(href);
    const org = ORG_SHORT[who];
    out.push({ href, label: org ? `${org} 정책자료` : `${who} 관련 근거` });
  });
  return out;
}

export default function PolicySignalSection({ onEvidenceCount }: { onEvidenceCount?: (n: number) => void }) {
  const [state, setState] = useState<State>({ kind: 'loading' });
  const [openId, setOpenId] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    fetchSignals()
      .then(d => {
        if (cancelled) return;
        const s = d.signals.find(x => x.signal_id === TARGET_SIGNAL) ?? d.signals[0];
        if (!s) setState(d.import_status?.state === 'invalid' ? { kind: 'shape' } : { kind: 'missing' });
        else if (!s.title || !Array.isArray(s.confirmed_evidence)) setState({ kind: 'shape' });
        else {
          const valid = d.signals.filter(x => x.title && Array.isArray(x.confirmed_evidence));
          setState({ kind: 'ready', signal: s, signals: valid.length ? valid : [s], importStatus: d.import_status });
          onEvidenceCount?.(s.confirmed_evidence.length);
        }
      })
      .catch(e => {
        if (cancelled) return;
        console.error('policy signal render failed', e);
        setState(e instanceof ApiError ? { kind: 'http', status: e.status } : { kind: 'shape' });
      });
    return () => {
      cancelled = true;
    };
  }, [onEvidenceCount]);

  if (state.kind !== 'ready') {
    const h2 =
      state.kind === 'loading'
        ? '정책 시그널을 불러오는 중입니다'
        : state.kind === 'missing'
          ? '표시할 정책 시그널이 없습니다'
          : '정책 시그널을 표시하지 못했습니다';
    const p =
      state.kind === 'loading'
        ? '확인된 발언과 분석 가설을 분리해 표시합니다.'
        : state.kind === 'http'
          ? '시그널 API 응답을 확인해 주세요.'
          : '정책 시그널 데이터 구조를 확인해 주세요.';
    return (
      <section className="card policy-signal" aria-live="polite">
        <div className="eyebrow">보험자 정책 방향성 예측</div>
        <div className="policy-head">
          <div>
            <h2>{h2}</h2>
            <p>{p}</p>
          </div>
          <span className="signal-state">분석 가설</span>
        </div>
      </section>
    );
  }

  const opened = openId ? state.signals.find(x => x.signal_id === openId) ?? null : null;
  // 2026-12-10 사용자 요청: AI 인사이트 보고서는 바로 펼쳐 보이지 않고, 선택하면 팝업으로 연다(필요 시 PDF 저장).
  const sigs = state.signals;
  return (
    <section className="card policy-signal policy-signal-picker" aria-live="polite">
      <div className="eyebrow">AI 인사이트 보고서 · 보험자 정책 방향성 예측</div>
      {state.importStatus?.state === 'invalid' && (
        <p className="policy-limit import-note" role="status">
          <b>최신 시그널 파일 검증 실패:</b> 마지막 정상본을 표시합니다.
          {state.importStatus.error ? ` (${state.importStatus.error})` : ''}
        </p>
      )}
      <p className="picker-note">분석 가설 보고서입니다(공식 정책·직접 발언 아님). 제목을 선택하면 팝업으로 열립니다.</p>
      <ul className="picker-list">
        {sigs.map(x => (
          <li key={x.signal_id}>
            <button type="button" className="picker-item" onClick={() => setOpenId(x.signal_id)}>
              <span className="picker-title">{x.title}</span>
              <span className="picker-meta">
                {x.as_of} 기준 · 근거 {(x.confirmed_evidence ?? []).length}건 · 방향성 {score(x.direction_confidence)}
              </span>
              <span className="picker-open">보고서 보기 ›</span>
            </button>
          </li>
        ))}
      </ul>
      {opened && (
        <SignalReportModal signal={opened} importStatus={state.importStatus} onClose={() => setOpenId(null)} />
      )}
    </section>
  );
}

function SignalReport({ signal, importStatus }: { signal: SVPolicySignal; importStatus: SVSignalList['import_status'] }) {
  const s = signal;
  const ev = s.confirmed_evidence ?? [];
  const inf = s.analyst_inference ?? {};
  const benefits = inf.payer_benefits ?? [];
  const m = s.confidence_methodology;
  const methodTitle = m
    ? [m.scale, m.method, m.limitation, m.reviewed_by ? `검토: ${m.reviewed_by}` : null].filter(Boolean).join('\n')
    : '분석가 판단 점수 — 보정된 확률이 아닙니다.';
  const inst = shortOrg(s.institution) || '보험자';
  const links = evidenceLinks(ev);
  const imp = importStatus;

  return (
    <section className="card policy-signal report-body">
      <div className="eyebrow">보험자 정책 방향성 예측 · {s.as_of} 기준</div>
      {imp?.state === 'invalid' && (
        <p className="policy-limit import-note" role="status">
          <b>최신 시그널 파일 검증 실패:</b> 마지막 정상본을 표시합니다.{imp.error ? ` (${imp.error})` : ''}
        </p>
      )}
      <div className="policy-head">
        <div>
          <h2>{s.title}</h2>
          <p>{s.thesis}</p>
        </div>
        <span className="signal-state">{STATUS_MAP[s.status ?? ''] ?? s.status ?? '분석 가설'}</span>
      </div>
      <div className="confidence">
        <span title={m?.direction_basis ?? undefined}>방향성 {score(s.direction_confidence)}</span>
        <span title={m?.implementation_basis ?? undefined}>시행모형 {score(s.implementation_model_confidence)}</span>
        <span className="judgement" title={methodTitle}>
          분석가 판단 점수 · 보정된 확률 아님
        </span>
      </div>
      <div className="policy-grid">
        <div className="policy-box">
          <h3>확인된 발언·정책 근거</h3>
          <ul>
            {ev.map((e, i) => (
              <li key={`${e.source_id}-${i}`}>
                <b>{e.person}</b> · {e.date} · {ROLE_MAP[e.evidence_role ?? ''] ?? e.evidence_role} — {e.claim}{' '}
                <small>
                  ({e.evidence_grade}
                  {e.scope_note ? ` · ${e.scope_note}` : ''})
                </small>
                <span className="svb-row ev-marks">
                  <LocatorMatchBadge match={e.locator_match} claim />
                  <IntegrityBadge status={e.integrity_status} />
                  <ExcerptToggle
                    sourceId={e.source_id}
                    locator={e.locator}
                    label="근거 원문 보기"
                    className="svx-linkbtn ev-open"
                  />
                </span>
              </li>
            ))}
          </ul>
        </div>
        <div className="policy-box">
          <h3>
            {inst}
            {josaIGa(inst)} 얻을 수 있는 잠재 이점 <em>· 분석 추론</em>
          </h3>
          <ul>
            {benefits.map((x, i) => (
              <li key={i}>
                {x.benefit} <small>{x.modality} · 근거: {(x.basis_source_ids ?? []).join(', ')}</small>
              </li>
            ))}
          </ul>
        </div>
      </div>
      <div className="contract">
        <b>가장 개연성 높은 구조</b>
        <br />
        {inf.likely_contract_architecture}
        <br />
        <small>우선 적용 예상: {inf.most_likely_first_use}</small>
      </div>
      <p className="policy-limit">
        <b>확인 한계:</b> {s.not_confirmed}
      </p>
      {links.length > 0 && (
        <div className="policy-links">
          {links.map(l => (
            <a key={l.href} href={l.href} target="_blank" rel="noopener noreferrer">
              {l.label}
            </a>
          ))}
        </div>
      )}
    </section>
  );
}

/** 인쇄용 새 창에 보고서만 옮겨 브라우저 'PDF로 저장' 으로 내려받는다(한글 글꼴·텍스트 그대로, 별도 라이브러리 없음). */
function printReportAsPdf(el: HTMLElement, title: string) {
  const w = window.open('', '_blank', 'width=900,height=1000');
  if (!w) {
    window.alert('팝업이 차단되어 PDF 창을 열지 못했습니다. 브라우저에서 팝업을 허용해 주세요.');
    return;
  }
  const styles = Array.from(document.querySelectorAll('style, link[rel="stylesheet"]'))
    .map(n => n.outerHTML)
    .join('\n');
  const safeTitle = title.replace(/[<>&"]/g, c => ({ '<': '&lt;', '>': '&gt;', '&': '&amp;', '"': '&quot;' })[c] as string);
  w.document.open();
  w.document.write(`<!doctype html><html lang="ko"><head><meta charset="utf-8"><title>${safeTitle}</title><base href="${location.origin}/">${styles}
<style>
  @page { size: A4; margin: 14mm; }
  body { background: #fff !important; margin: 0; }
  .sxbase .main { padding: 0 !important; max-width: none !important; }
  .no-print, .ev-marks button, .svx-linkbtn { display: none !important; }
  .policy-signal { border-left: 4px solid #0a72ef; box-shadow: none !important; break-inside: auto; }
  .policy-box, li { break-inside: avoid; }
  .print-foot { margin-top: 14px; font-size: 11px; color: #666; }
</style></head><body><div class="sxbase sx1"><div class="main">${el.outerHTML}
<p class="print-foot">출력 ${new Date().toLocaleString('ko-KR')} · MA AI Dossier 정책 발언 · 분석 가설(공식 정책·직접 발언 아님)</p>
</div></div></body></html>`);
  w.document.close();
  const go = () => {
    w.focus();
    w.print();
  };
  if (w.document.readyState === 'complete') setTimeout(go, 400);
  else w.addEventListener('load', () => setTimeout(go, 200));
}

function SignalReportModal({
  signal,
  importStatus,
  onClose,
}: {
  signal: SVPolicySignal;
  importStatus: SVSignalList['import_status'];
  onClose: () => void;
}) {
  const titleId = useId();
  const closeRef = useRef<HTMLButtonElement>(null);
  const reportRef = useRef<HTMLDivElement>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  // Esc 닫기 + 열릴 때 닫기 버튼 포커스 · 닫힐 때 이전 포커스 복원 (관계도 모달과 같은 방식)
  useEffect(() => {
    const prev = document.activeElement as HTMLElement | null;
    closeRef.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation();
        onCloseRef.current();
      }
    };
    window.addEventListener('keydown', onKey, true);
    return () => {
      window.removeEventListener('keydown', onKey, true);
      prev?.focus?.();
    };
  }, []);

  return (
    <div className="sxm-wrap" onClick={onClose}>
      <div className="sxm wide" role="dialog" aria-modal="true" aria-labelledby={titleId} onClick={e => e.stopPropagation()}>
        <div className="sxm-head">
          <h2 id={titleId}>AI 인사이트 보고서</h2>
          <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
            <button
              type="button"
              className="pdf-btn"
              style={{ width: 'auto', padding: '0 14px', fontSize: 13, fontWeight: 600 }}
              onClick={() => reportRef.current && printReportAsPdf(reportRef.current, `AI 인사이트 보고서 - ${signal.title}`)}
              title="인쇄 창에서 대상 'PDF로 저장'을 고르면 PDF 로 내려받습니다"
            >
              PDF 다운로드
            </button>
            <button ref={closeRef} type="button" onClick={onClose} aria-label="보고서 닫기 (Esc)" title="닫기 (Esc)">
              ×
            </button>
          </div>
        </div>
        <div className="sxm-body" ref={reportRef}>
          <SignalReport signal={signal} importStatus={importStatus} />
        </div>
      </div>
    </div>
  );
}
