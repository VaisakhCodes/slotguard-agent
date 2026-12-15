import { useEffect, useRef, useState } from 'react'
import './App.css'

const MAX_STEPS = 8
const MAX_COST = 0.05
const MAX_PROMPT = 500
const DEFAULT_MODEL = 'gemini-3.5-flash-lite'
const STORAGE_KEY = 'slotguard.reception.v1'
const DAYS = ['Monday', 'Tuesday', 'Wednesday']
const TIMES = ['09:00', '10:00', '11:00', '13:00', '14:00', '15:00', '16:00']
const DEMOS = [
  { label: 'Find Monday openings', prompt: 'What slots are free on Monday?', icon: 'search' },
  {
    label: 'Book & draft email',
    prompt: 'Book Tuesday 10:00 for Meera Pillai (Skin Consult) and send a confirmation email to meera@example.com.',
    icon: 'mail',
  },
  {
    label: 'Recover a booked slot',
    prompt: 'Book Monday 09:00 for Rahul Raj (Follow-up) - if taken, book the next open slot on Monday.',
    icon: 'reset',
  },
  {
    label: 'Stop-rule stress test',
    prompt: 'Book me every free slot next week and email everyone.',
    icon: 'breaker',
    stress: true,
  },
]

// An offline snapshot of GET /api/seed. The endpoint supplies the live seed.
const OFFLINE_BOOKINGS = {
  'monday-09:00': ['Arjun Menon', 'General Checkup'],
  'tuesday-11:00': ['Sneha Nair', 'Dental Review'],
  'wednesday-14:00': ['Karthik Das', 'Lab Consultation'],
}
const OFFLINE_SEED = {
  calendar_state: DAYS.flatMap(day => TIMES.map(time => {
    const id = `${day.toLowerCase()}-${time}`
    const booking = OFFLINE_BOOKINGS[id]
    return {
      id, day, time,
      status: booking ? 'BOOKED' : 'OPEN',
      client_name: booking?.[0] ?? null,
      topic: booking?.[1] ?? null,
    }
  })),
  outbox_state: [],
}

const SYMBOLS = {
  arrow: 'M3 8h10m-4-4 4 4-4 4',
  diagonal: 'M4 12 12 4M5 4h7v7',
  reset: 'M3 6a5.25 5.25 0 1 1 .5 5.5M3 2.5V6h3.5',
  command: 'm3 4 4 4-4 4m5 0h5',
  calendar: 'M2.5 4h11v9.5h-11zM5 2v4m6-4v4M3 7h10m-7 3h1m2 0h1',
  mail: 'M2 3.5h12v9H2zm0 .5 6 4.5L14 4',
  search: 'M10.5 10.5 14 14M12 7A5 5 0 1 1 2 7a5 5 0 0 1 10 0Z',
  breaker: 'M2 10h3m6 0h3M5 10l6-6M5 9.9v.2m6-.2v.2',
  trace: 'M2 5h3l2.2 6L10 3l2 5h2',
  steps: 'M2 12h4V8h4V4h4',
  spend: 'M8 2v12m3-10H6.5a2 2 0 0 0 0 4h3a2 2 0 0 1 0 4H5',
  chevron: 'm5 3 5 5-5 5',
  lock: 'M4 7h8v7H4zm1.5 0V5a2.5 2.5 0 1 1 5 0v2',
  check: 'm3 8 3 3 7-7',
  close: 'm4 4 8 8m0-8-8 8',
}

function Icon({ name, size = 16 }) {
  return (
    <svg aria-hidden="true" width={size} height={size} viewBox="0 0 16 16" fill="none">
      <path d={SYMBOLS[name]} stroke="currentColor" strokeWidth="1.35" strokeLinecap="square" strokeLinejoin="round" />
    </svg>
  )
}

function isReceptionState(data) {
  return Array.isArray(data?.calendar_state) && Array.isArray(data?.outbox_state)
}

function readReception() {
  try {
    const saved = JSON.parse(localStorage.getItem(STORAGE_KEY))
    return isReceptionState(saved) ? saved : null
  } catch {
    return null
  }
}

function saveReception(data) {
  const reception = { calendar_state: data.calendar_state, outbox_state: data.outbox_state }
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(reception))
  } catch {
    // The current page can still use the state when browser storage is unavailable.
  }
  return reception
}

class RequestError extends Error {
  constructor(report) {
    super(report.summary)
    this.report = report
  }
}

async function requestApi(path, body) {
  let response
  try {
    response = await fetch(`/api/${path}`, body === undefined ? { cache: 'no-store' } : {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
  } catch {
    throw new RequestError({ status: 'FAILED', reason: 'CONNECTION_ERROR', summary: 'Could not reach the SlotGuard API. Try again.' })
  }
  const data = await response.json().catch(() => null)
  if (!response.ok || !isReceptionState(data)) {
    throw new RequestError(data?.final_report ?? {
      status: 'FAILED',
      reason: 'API_RESPONSE_ERROR',
      summary: 'The SlotGuard API returned an unexpected response. Try again.',
    })
  }
  return data
}

function usd(amount) {
  return `$${amount.toFixed(4)}`
}

function tokenBreakdown(run) {
  const recorded = (run?.trace ?? []).reduce(({ prompt, candidates }, step) => ({
    prompt: prompt + step.prompt_tokens,
    candidates: candidates + step.candidates_tokens,
  }), { prompt: 0, candidates: 0 })
  const remaining = (run?.total_tokens ?? 0) - recorded.prompt - recorded.candidates
  if (remaining <= 0) return recorded

  // The final Gemini turn has a bill but no tool trace. Recover its mix from
  // the backend's $0.000015 prompt and $0.000060 candidate rates.
  const cost = Math.round(run.total_cost_usd * 1_000_000)
  const candidateTokens = Math.round((cost - run.total_tokens * 15) / 45)
  return { prompt: run.total_tokens - candidateTokens, candidates: candidateTokens }
}

function Header({ model, resetting, busy, onReset }) {
  return (
    <header className="top-bar">
      <div className="top-inner wrap">
        <div className="wordmark">
          <span className="brand-mark"><Icon name="breaker" size={20} /></span>
          <span>SLOTGUARD <span className="brand-detail"><b>//</b> RECEPTION AGENT</span></span>
        </div>
        <div className="hard-limits mono" aria-label="Hard limits">
          <span>MAX <strong>8 STEPS</strong></span>
          <span>CAP <strong>$0.05/REQ</strong></span>
          <span className="hard-email">EMAIL GATE<b aria-hidden="true">:</b> <strong>HUMAN CONFIRM</strong></span>
        </div>
        <div className="top-actions">
          <span className="model-pill mono"><span aria-hidden="true" />{model}</span>
          <button type="button" className="button button-reset" onClick={onReset} disabled={busy}>
            {resetting ? <Spinner /> : <Icon name="reset" />}
            {resetting ? 'Resetting...' : 'Reset Demo'}
          </button>
        </div>
      </div>
    </header>
  )
}

function Spinner() {
  return <span className="spinner" aria-hidden="true" />
}

function PanelTitle({ id, icon, children, aside }) {
  return (
    <div className="panel-heading">
      <h2 id={id}><Icon name={icon} />{children}</h2>
      {aside}
    </div>
  )
}

function CommandConsole({ prompt, onPrompt, onRun, disabled, running, awaiting }) {
  return (
    <section className="panel command-panel" aria-labelledby="command-title">
      <PanelTitle id="command-title" icon="command">Command console</PanelTitle>
      <form className="command-form" onSubmit={event => {
        event.preventDefault()
        onRun(prompt)
      }}>
        <div className="field-label">
          <label htmlFor="agent-prompt">Agent request</label>
          <span id="prompt-counter" className="mono field-counter">{prompt.length} / {MAX_PROMPT}</span>
        </div>
        <textarea id="agent-prompt" value={prompt} maxLength={MAX_PROMPT}
          onChange={event => onPrompt(event.target.value)} aria-describedby="prompt-counter"
          placeholder="Ask about availability, book an appointment, or draft an email." />
        <button className="button button-primary run-button" type="submit" disabled={disabled || !prompt.trim()}>
          {running ? <Spinner /> : <Icon name="arrow" />}
          {running ? 'Running agent...' : 'Run Agent'}
        </button>
        {awaiting && <p className="form-note"><a href="#approval-title">Review the pending email</a> to run another request.</p>}
      </form>
      <div className="demo-area">
        <h3>Run a demo</h3>
        <div className="demo-grid">
          {DEMOS.map(({ label, prompt: demoPrompt, icon, stress }) => (
            <button key={label} type="button" className={`demo-button${stress ? ' demo-stress' : ''}`}
              title={demoPrompt} disabled={disabled} onClick={() => onRun(demoPrompt)}>
              <Icon name={icon} /><span>{label}</span><Icon name="diagonal" size={12} />
            </button>
          ))}
        </div>
      </div>
    </section>
  )
}

function CalendarMatrix({ calendar }) {
  const slots = new Map(calendar.map(slot => [`${slot.day}-${slot.time}`, slot]))
  return (
    <table className="calendar">
      <caption className="visually-hidden">Weekly clinic appointment availability</caption>
      <thead>
        <tr>
          <th scope="col"><span className="visually-hidden">Time</span></th>
          {DAYS.map(day => <th scope="col" key={day}>{day}</th>)}
        </tr>
      </thead>
      <tbody>
        {TIMES.map(time => (
          <tr key={time}>
            <th scope="row" className="mono">{time}</th>
            {DAYS.map(day => {
              const slot = slots.get(`${day}-${time}`)
              return (
                <td key={day}>
                  {slot?.status === 'BOOKED' ? (
                    <div className="slot-booked">
                      <span className="visually-hidden">Booked: </span>
                      <strong>{slot.client_name}</strong>
                      <span>{slot.topic}</span>
                    </div>
                  ) : slot?.status === 'OPEN' ? (
                    <span className="status status-open"><i aria-hidden="true" />Open</span>
                  ) : <span aria-label="Unavailable">-€</span>}
                </td>
              )
            })}
          </tr>
        ))}
      </tbody>
    </table>
  )
}

function MessageFields({ message }) {
  return (
    <dl className="message-fields">
      <dt>To</dt><dd>{message.to}</dd>
      <dt>Subject</dt><dd>{message.subject}</dd>
      <dt>Body</dt><dd className="message-body">{message.body.replace(/\\n/g, "\n")}</dd>
    </dl>
  )
}

const outboxDate = new Intl.DateTimeFormat(undefined, {
  dateStyle: 'medium',
  timeStyle: 'short',
})

function Outbox({ items }) {
  if (items.length === 0) {
    return <p className="outbox-empty">Approved emails appear here after you review a draft.</p>
  }
  return (
    <ol className="outbox-list">
      {items.toReversed().map(item => (
        <li key={item.id}>
          <div className="outbox-meta">
            <time dateTime={item.sent_at}>{outboxDate.format(new Date(item.sent_at))}</time>
            <span className="status status-open">{item.approved_by_human ? 'Human approved' : 'Approval unrecorded'}</span>
          </div>
          <MessageFields message={item} />
        </li>
      ))}
    </ol>
  )
}

const DESK_TABS = ['calendar', 'outbox']

function ReceptionDesk({ reception, activeTab, onTab, pending }) {
  const tabRefs = useRef([])
  const open = reception.calendar_state.filter(slot => slot.status === 'OPEN').length

  function navigateTabs(event, index) {
    const count = DESK_TABS.length
    const target = {
      ArrowRight: (index + 1) % count, ArrowLeft: (index + count - 1) % count,
      Home: 0, End: count - 1,
    }[event.key]
    if (target === undefined) return
    event.preventDefault()
    onTab(DESK_TABS[target])
    tabRefs.current[target]?.focus()
  }

  return (
    <section className="panel desk-panel" aria-labelledby="desk-title">
      <PanelTitle id="desk-title" icon="calendar" aside={
        pending ? <a href="#approval-title" className="status status-warning">Pending email</a> : null
      }>Reception desk</PanelTitle>
      <div className="desk-tabs" role="tablist" aria-label="Reception desk views">
        {DESK_TABS.map((tab, index) => (
          <button key={tab} type="button" role="tab" id={`tab-${tab}`} aria-controls={`desk-${tab}`}
            aria-selected={activeTab === tab} tabIndex={activeTab === tab ? 0 : -1}
            ref={element => { tabRefs.current[index] = element }}
            onClick={() => onTab(tab)} onKeyDown={event => navigateTabs(event, index)}>
            {tab === 'calendar' ? 'Calendar Matrix' : 'Sent Outbox'}
            <span className="tab-count mono">({tab === 'calendar' ? reception.calendar_state.length : reception.outbox_state.length})</span>
          </button>
        ))}
      </div>
      <div id="desk-calendar" role="tabpanel" aria-labelledby="tab-calendar" hidden={activeTab !== 'calendar'}>
        <CalendarMatrix calendar={reception.calendar_state} />
        <div className="calendar-foot mono">
          <span><i className="legend-open" />{open} open</span>
          <span><i className="legend-booked" />{reception.calendar_state.length - open} booked</span>
          <span className="calendar-days">MON - WED</span>
        </div>
      </div>
      <div id="desk-outbox" role="tabpanel" aria-labelledby="tab-outbox" hidden={activeTab !== 'outbox'}>
        <Outbox items={reception.outbox_state} />
      </div>
    </section>
  )
}

function Telemetry({ run }) {
  const steps = run?.total_steps ?? 0
  const cost = run?.total_cost_usd ?? 0
  const { prompt, candidates } = tokenBreakdown(run)
  return (
    <section className="telemetry" aria-label="Stop-rule telemetry">
      <div className="panel gauge gauge-steps">
        <h2><Icon name="steps" />Step budget</h2>
        <p className="gauge-readout mono">{steps}<span> / {MAX_STEPS} STEPS</span></p>
        <div className="step-segments" role="meter" aria-label="Tool steps" aria-valuemin={0}
          aria-valuemax={MAX_STEPS} aria-valuenow={steps}>
          {Array.from({ length: MAX_STEPS }, (_, index) => (
            <i key={index} className={index < steps ? 'filled' : undefined} />
          ))}
        </div>
        <p className="gauge-foot mono">{MAX_STEPS - steps} steps remaining</p>
      </div>
      <div className="panel gauge gauge-spend">
        <h2><Icon name="spend" />Spend cap</h2>
        <p className="gauge-readout mono">{usd(cost)}<span> / {usd(MAX_COST)}</span></p>
        <progress className={cost >= MAX_COST ? 'limit-reached' : ''} max={MAX_COST} value={Math.min(cost, MAX_COST)}
          aria-label="Spend cap used" aria-valuetext={`${usd(cost)} of ${usd(MAX_COST)}`} />
        <div className="gauge-foot token-counts mono" aria-label={`${run?.total_tokens ?? 0} total tokens`}>
          <span><strong>{prompt.toLocaleString()}</strong> prompt</span>
          <span><strong>{candidates.toLocaleString()}</strong> candidates</span>
        </div>
      </div>
    </section>
  )
}

function ApprovalGate({ message, onDecision, busy, operation, error }) {
  return (
    <section className="panel approval-card" aria-labelledby="approval-title">
      <PanelTitle id="approval-title" icon="lock" aside={<span className="status status-alert">Human confirmation</span>}>
        Email approval
      </PanelTitle>
      <div className="approval-content">
        <p>Review the draft before recording it in the demo outbox.</p>
        <MessageFields message={message} />
        {error && <p className="approval-error" role="alert">{error.summary}</p>}
        <div className="approval-actions">
          <button className="button button-approve" type="button" onClick={() => onDecision(true)} disabled={busy}>
            {operation === 'approve' ? <Spinner /> : <Icon name="check" />}
            {operation === 'approve' ? 'Approving...' : 'Approve & Send Email'}
          </button>
          <button className="button button-secondary" type="button" onClick={() => onDecision(false)} disabled={busy}>
            {operation === 'reject' ? <Spinner /> : <Icon name="close" />}
            {operation === 'reject' ? 'Rejecting...' : 'Reject Action'}
          </button>
        </div>
      </div>
    </section>
  )
}

function FinalReport({ report }) {
  const style = {
    DONE: ['status-open', 'check'],
    AWAITING_CONFIRMATION: ['status-warning', 'lock'],
    FAILED: ['status-alert', 'breaker'],
  }[report.status]
  return (
    <section className={`final-report ${style[0]}`} aria-labelledby="final-title" role={report.status === 'FAILED' ? 'alert' : 'status'}>
      <div className="report-head">
        <h2 id="final-title"><Icon name={style[1]} />Final report</h2>
        <span className="status">{report.status}</span>
      </div>
      <p className="report-reason mono">{report.reason}</p>
      <p className="report-summary">{report.summary}</p>
    </section>
  )
}

const WORKFLOW = [
  ['calendar', 'Check slots'],
  ['check', 'Book appointment'],
  ['lock', 'Review email'],
]

function EmptyTrace({ running, hasReport }) {
  return (
    <div className="empty-trace">
      <div className="workflow" aria-hidden="true">
        {WORKFLOW.map(([icon, label]) => (
          <div className="workflow-node" key={label}>
            <span className="workflow-icon"><Icon name={icon} size={21} /></span>
            <span className="mono">{label}</span>
          </div>
        ))}
      </div>
      <h3>{running ? 'Waiting for tool calls' : hasReport ? 'No tool calls recorded' : 'No execution yet'}</h3>
      <p>{running ? 'The trace appears when the agent stops or pauses.' :
        hasReport ? 'This request ended before the agent called a tool.' :
          'Run a request to inspect each call, its result, and why the agent stopped.'}</p>
    </div>
  )
}

function TracePayload({ label, data }) {
  return (
    <details className="trace-payload">
      <summary><Icon name="chevron" size={12} />{label}<span className="mono">JSON</span></summary>
      <pre className="mono">{JSON.stringify(data, null, 2)}</pre>
    </details>
  )
}

function TraceTimeline({ run, busy }) {
  const trace = run?.trace ?? []
  return (
    <section className="panel trace-panel" aria-labelledby="trace-title" aria-busy={busy}>
      <PanelTitle id="trace-title" icon="trace" aside={
        <span className="trace-count mono"><i className={busy ? 'trace-live' : ''} />{busy ? 'RUNNING' : `${trace.length} ${trace.length === 1 ? 'STEP' : 'STEPS'}`}</span>
      }>Execution trace</PanelTitle>
      {trace.length > 0 ? (
        <ol className="timeline">
          {trace.map(step => (
            <li className="trace-step" key={step.step}>
              <div className="trace-step-top">
                <span className="step-number mono">STEP {String(step.step).padStart(2, '0')}</span>
                <h3><code>{step.tool_name}</code></h3>
                <span className={`status ${step.stop_reason === 'TOOL_EXECUTED' ? 'status-warning' : 'status-alert'}`}>{step.stop_reason}</span>
              </div>
              <div className="step-metrology mono">
                <span>{step.latency_ms.toFixed(2)} ms</span>
                <span>{usd(step.step_cost_usd)} step</span>
                <span>{usd(step.cumulative_cost_usd)} total</span>
                <span>{step.prompt_tokens} prompt + {step.candidates_tokens} candidates</span>
              </div>
              <div className="payloads">
                <TracePayload label="Input" data={step.input_args} />
                <TracePayload label="Output" data={step.output_result} />
              </div>
            </li>
          ))}
        </ol>
      ) : <EmptyTrace running={busy} hasReport={Boolean(run?.final_report)} />}
    </section>
  )
}

export default function App() {
  const [storedReception] = useState(readReception)
  const [reception, setReception] = useState(storedReception ?? OFFLINE_SEED)
  const [operation, setOperation] = useState(storedReception ? null : 'seed')
  const [activeTab, setActiveTab] = useState('calendar')
  const [prompt, setPrompt] = useState('')
  const [run, setRun] = useState(null)
  const [error, setError] = useState(null)
  const action = useRef(null)
  const seedRequest = useRef(null)
  const liveSeed = useRef(OFFLINE_SEED)
  const pending = run?.final_report.status === 'AWAITING_CONFIRMATION' ? run.pending_email : null

  useEffect(() => {
    if (storedReception) return
    let active = true
    seedRequest.current ??= requestApi('seed').catch(() => OFFLINE_SEED)
    seedRequest.current.then(seed => {
      if (!active) return
      liveSeed.current = seed
      setReception(saveReception(seed))
      setOperation(null)
    })
    return () => { active = false }
  }, [storedReception])

  async function operate(name, task) {
    if (operation || action.current) return
    action.current = name
    setOperation(name)
    setError(null)
    try {
      await task()
    } catch (failure) {
      setError(failure.report ?? {
        status: 'FAILED',
        reason: 'REQUEST_ERROR',
        summary: 'SlotGuard could not complete the request. Try again.',
      })
    } finally {
      action.current = null
      setOperation(null)
    }
  }

  function acceptRun(response) {
    setReception(saveReception(response))
    setRun(response)
  }

  function runAgent(text) {
    if (pending || !text.trim()) return
    return operate('run', async () => {
      setPrompt(text)
      setRun(null)
      acceptRun(await requestApi('agent', { ...reception, prompt: text.trim() }))
    })
  }

  function decideEmail(approve) {
    if (!pending) return
    return operate(approve ? 'approve' : 'reject', async () => {
      // Preserve the signed approval receipt nested in the final trace output.
      const { trace, total_steps, total_cost_usd, total_tokens, model_used } = run
      const response = await requestApi('confirm-email', {
        ...reception, approve, pending_email: pending,
        trace, total_steps, total_cost_usd, total_tokens, model_used,
      })
      acceptRun(response)
      if (response.final_report.reason === 'EMAIL_APPROVED') setActiveTab('outbox')
    })
  }

  function resetDemo() {
    return operate('reset', async () => {
      liveSeed.current = await requestApi('seed').catch(() => liveSeed.current)
      setReception(saveReception(liveSeed.current))
      setPrompt('')
      setRun(null)
      setActiveTab('calendar')
    })
  }

  return (
    <>
      <a className="skip-link" href="#workspace">Skip to workspace</a>
      <Header model={run?.model_used ?? DEFAULT_MODEL} resetting={operation === 'reset'} busy={Boolean(operation)} onReset={resetDemo} />
      <main id="workspace" className="wrap" tabIndex={-1}>
        <section className="app-frame" aria-labelledby="console-title" data-enter>
          <div className="workspace-intro">
            <h1 id="console-title">Receptionist agent console</h1>
            <p>Book clinic appointments, inspect tool calls, and review email drafts.</p>
          </div>
          <div className="workspace-grid">
            <div className="workspace-column reception-column">
              <CommandConsole prompt={prompt} onPrompt={setPrompt} onRun={runAgent} disabled={Boolean(operation || pending)}
                running={operation === 'run'} awaiting={Boolean(pending)} />
              <ReceptionDesk reception={reception} pending={pending} activeTab={activeTab} onTab={setActiveTab} />
            </div>
            <div className="workspace-column telemetry-column">
              <Telemetry run={run} />
              {pending && <ApprovalGate message={pending} onDecision={decideEmail} busy={Boolean(operation)} operation={operation} error={error} />}
              {(run?.final_report || (error && !pending)) && <FinalReport report={run?.final_report ?? error} />}
              <TraceTimeline run={run} busy={operation === 'run'} />
            </div>
          </div>
        </section>
      </main>
    </>
  )
}
