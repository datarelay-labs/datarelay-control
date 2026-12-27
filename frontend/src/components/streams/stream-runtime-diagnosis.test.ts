import { describe, expect, it } from 'vitest'
import type { OperationalIssue, StreamGovernanceSnapshot } from '../../lib/stream-governance-snapshot'
import {
  buildStreamDiagnosis,
  deriveAutoDisabledRoutes,
  deriveFailingRoutes,
  deriveRecoveredRoutes,
  derivePausedByFailurePolicy,
  deriveSourceObserved,
  isCheckpointBehindDelivery,
  type BuildStreamDiagnosisInput,
} from './stream-runtime-diagnosis'

function input(overrides: Partial<BuildStreamDiagnosisInput> = {}): BuildStreamDiagnosisInput {
  return {
    streamId: '42',
    displayStatus: 'RUNNING',
    hasRuntimeEvidence: true,
    governance: {
      schemaDrift: { open_count: 0 },
      sensitive: { open_count: 0 },
      protection: { protection_enabled: true },
      policy: null,
      dynamicRouting: null,
      failover: null,
      replay: null,
      quarantine: { quarantined_count: 0 },
    } as StreamGovernanceSnapshot,
    issues: [],
    showCheckpointObservability: true,
    checkpointLabel: '2026-01-01T00:00:00Z',
    deliveryPctKnown: true,
    deliveryPct: 99.2,
    // Source and checkpoint are Clear only with evidence; the calm baseline supplies it explicitly.
    sourceObserved: true,
    checkpointBehindDelivery: false,
    recentErrorMessage: null,
    canMutateWorkspace: true,
    canRuntimeControl: true,
    canBackfill: true,
    logsHref: '/logs?stream_id=42',
    ...overrides,
  }
}

describe('buildStreamDiagnosis', () => {
  it('names a Transform failure of the latest run instead of a clear mapping (BFS F-2727)', () => {
    const diagnosis = buildStreamDiagnosis(input({ transformFailureMessage: 'JSONata evaluation failed: x' }))
    expect(diagnosis.causes.find((item) => item.key === 'mapping')).toMatchObject({ tone: 'critical' })
    expect(diagnosis.whatHappened).toContain('JSONata evaluation failed: x')
  })

  it('keeps a calm summary when evidence shows no failure', () => {
    const diagnosis = buildStreamDiagnosis(input())
    expect(diagnosis.whatHappened).toMatch(/No source, mapping, schema drift/i)
    expect(diagnosis.causes.map((cause) => cause.label)).toEqual([
      'Source',
      'Mapping',
      'Schema Drift',
      'Protection',
      'Destination',
      'Checkpoint',
    ])
    expect(diagnosis.causes.find((cause) => cause.key === 'destination')?.tone).toBe('clear')
    expect(diagnosis.nextSteps).toEqual([])
  })

  it('surfaces destination and schema drift causes without calling the source healthy by default when evidence is missing', () => {
    const issues: OperationalIssue[] = [
      { key: 'destination', label: 'Destination failure', tone: 'critical', detail: 'HTTP 429 from destination' },
      { key: 'schema-drift', label: 'Schema drift detected', tone: 'warning', detail: '2 open drift findings' },
    ]
    const diagnosis = buildStreamDiagnosis(
      input({
        displayStatus: 'ERROR',
        hasRuntimeEvidence: false,
        governance: null,
        issues,
        checkpointLabel: null,
        deliveryPctKnown: false,
      }),
    )
    expect(diagnosis.causes.find((cause) => cause.key === 'source')?.tone).toBe('unknown')
    expect(diagnosis.causes.find((cause) => cause.key === 'schema-drift')?.tone).toBe('unknown')
    expect(diagnosis.causes.find((cause) => cause.key === 'destination')?.tone).toBe('unknown')
  })

  it('renders warning and critical causes from current issues and governance', () => {
    const issues: OperationalIssue[] = [
      { key: 'destination', label: 'Destination failure', tone: 'critical', detail: 'HTTP 429 from destination' },
      { key: 'schema-drift', label: 'Schema drift detected', tone: 'warning', detail: '1 field added' },
      { key: 'quarantine', label: 'Events quarantined', tone: 'critical', detail: '3 events in quarantine' },
    ]
    const diagnosis = buildStreamDiagnosis(
      input({
        displayStatus: 'ERROR',
        issues,
        governance: {
          schemaDrift: { open_count: 1, by_category: { field_added: 1, field_removed: 0, field_type_changed: 0 } },
          sensitive: { open_count: 0 },
          protection: { protection_enabled: true },
          policy: null,
          dynamicRouting: null,
          failover: null,
          replay: null,
          quarantine: { quarantined_count: 3 },
        } as StreamGovernanceSnapshot,
      }),
    )
    expect(diagnosis.whatHappened).toMatch(/HTTP 429/)
    expect(diagnosis.whatHappened).toMatch(/quarantine/)
    expect(diagnosis.causes.find((cause) => cause.key === 'destination')).toMatchObject({ tone: 'critical' })
    expect(diagnosis.causes.find((cause) => cause.key === 'schema-drift')).toMatchObject({ tone: 'attention' })
    expect(diagnosis.causes.find((cause) => cause.key === 'protection')).toMatchObject({ tone: 'critical' })
    expect(diagnosis.causes.find((cause) => cause.key === 'source')?.tone).toBe('clear')
    expect(diagnosis.nextSteps.map((step) => step.label)).toEqual(
      expect.arrayContaining(['Review recent events', 'Open delivery logs', 'Run Backfill', 'Review schema drift', 'Review protection findings']),
    )
  })

  it('lets an exact current Run Now source failure override a healthy window without discarding checkpoint history', () => {
    const diagnosis = buildStreamDiagnosis(
      input({
        displayStatus: 'ERROR',
        currentRunFailureMessage: '502: [SOURCE_HTTP_ERROR] HTTP 404 from /known-missing-path',
        checkpointLabel: 'cursor-42',
        deliveryPctKnown: true,
        deliveryPct: 100,
      }),
    )

    expect(diagnosis.causes.find((cause) => cause.key === 'source')).toMatchObject({
      tone: 'critical',
      detail: expect.stringContaining('[SOURCE_HTTP_ERROR] HTTP 404'),
    })
    expect(diagnosis.causes.find((cause) => cause.key === 'checkpoint')).toMatchObject({
      tone: 'clear',
      detail: 'Latest checkpoint is cursor-42.',
    })
    expect(diagnosis.whatHappened).toContain('The latest run failed at the source')
    expect(diagnosis.nextSteps.map((step) => step.label)).toEqual(
      expect.arrayContaining(['Edit stream', 'Run Now']),
    )
    expect(diagnosis.causes.find((cause) => cause.key === 'source')?.detail).not.toContain(
      'No source failure is indicated',
    )
  })

  it('collapses a multi-line checkpoint summary into one sentence', () => {
    const diagnosis = buildStreamDiagnosis(
      input({ checkpointLabel: 'last event: evt-00140 @ 2026-10-29T12:02:20Z\ncursor: 2026-10-29T12:02:20Z' }),
    )
    expect(diagnosis.causes.find((cause) => cause.key === 'checkpoint')?.detail).toBe(
      'Latest checkpoint is last event: evt-00140 @ 2026-10-29T12:02:20Z · cursor: 2026-10-29T12:02:20Z.',
    )
  })

  it('marks checkpoint not applicable for push ingest', () => {
    const diagnosis = buildStreamDiagnosis(
      input({ showCheckpointObservability: false, checkpointLabel: null }),
    )
    expect(diagnosis.causes.find((cause) => cause.key === 'checkpoint')).toMatchObject({
      tone: 'not_applicable',
      detail: 'Push ingest does not use a checkpoint.',
    })
  })

  it('offers start when the stream is stopped and runtime control is allowed (STOPPED is neutral, not attention)', () => {
    const diagnosis = buildStreamDiagnosis(input({ displayStatus: 'STOPPED', checkpointLabel: 'cursor-1' }))
    expect(diagnosis.causes.find((cause) => cause.key === 'source')?.tone).toBe('inactive')
    expect(diagnosis.causes.some((cause) => cause.tone === 'attention')).toBe(false)
    expect(diagnosis.whatHappened).toMatch(/stopped or paused/i)
    expect(diagnosis.nextSteps[0]).toMatchObject({ kind: 'start', label: 'Start stream' })
  })

  it('keys the Start-stream step on displayStatus STOPPED, not on the source tone', () => {
    const running = buildStreamDiagnosis(input({ displayStatus: 'RUNNING' }))
    expect(running.nextSteps.some((step) => step.kind === 'start')).toBe(false)
    const stopped = buildStreamDiagnosis(input({ displayStatus: 'STOPPED', canRuntimeControl: true }))
    expect(stopped.nextSteps.filter((step) => step.kind === 'start')).toHaveLength(1)
  })

  it('does not call an IDLE source Clear without an observed run, fetch or events (Not observed yet)', () => {
    const diagnosis = buildStreamDiagnosis(input({ displayStatus: 'IDLE', sourceObserved: false }))
    expect(diagnosis.causes.find((cause) => cause.key === 'source')).toMatchObject({
      tone: 'unknown',
      statusLabel: 'Not observed yet',
    })
    expect(diagnosis.whatHappened).not.toMatch(/No source, mapping/i)
  })

  it('treats a RUNNING source without observation as unknown and with observation as clear', () => {
    expect(
      buildStreamDiagnosis(input({ displayStatus: 'RUNNING', sourceObserved: undefined })).causes.find(
        (cause) => cause.key === 'source',
      )?.tone,
    ).toBe('unknown')
    expect(
      buildStreamDiagnosis(input({ displayStatus: 'IDLE', sourceObserved: true })).causes.find(
        (cause) => cause.key === 'source',
      )?.tone,
    ).toBe('clear')
  })

  it('keeps a confirmed source ERROR critical even when nothing was observed (Unknown never masks Critical)', () => {
    const diagnosis = buildStreamDiagnosis(input({ displayStatus: 'ERROR', sourceObserved: false }))
    expect(diagnosis.causes.find((cause) => cause.key === 'source')?.tone).toBe('critical')
  })

  it('reports Mapping as Not evaluated yet without delivery attempts or processed events', () => {
    const diagnosis = buildStreamDiagnosis(input({ deliveryPctKnown: false, events1h: 0 }))
    expect(diagnosis.causes.find((cause) => cause.key === 'mapping')).toMatchObject({
      tone: 'unknown',
      statusLabel: 'Not evaluated yet',
    })
  })

  it('reports Mapping as Clear once events were processed or delivery was attempted', () => {
    expect(
      buildStreamDiagnosis(input({ deliveryPctKnown: false, events1h: 12 })).causes.find((c) => c.key === 'mapping')?.tone,
    ).toBe('clear')
    expect(
      buildStreamDiagnosis(input({ deliveryPctKnown: true, events1h: 0 })).causes.find((c) => c.key === 'mapping')?.tone,
    ).toBe('clear')
  })

  it('words an unmeasured destination as No deliveries observed', () => {
    const cause = buildStreamDiagnosis(input({ deliveryPctKnown: false })).causes.find((c) => c.key === 'destination')
    expect(cause).toMatchObject({ tone: 'unknown', statusLabel: 'No deliveries observed' })
    expect(cause?.detail).toMatch(/No deliveries observed/)
  })

  it('reports a missing checkpoint as Not observed yet and a lagging one as attention', () => {
    const none = buildStreamDiagnosis(input({ checkpointLabel: null })).causes.find((c) => c.key === 'checkpoint')
    expect(none).toMatchObject({ tone: 'unknown', statusLabel: 'Not observed yet' })
    const behind = buildStreamDiagnosis(input({ checkpointLabel: 'cursor-1', checkpointBehindDelivery: true }))
    expect(behind.causes.find((c) => c.key === 'checkpoint')?.tone).toBe('attention')
    expect(behind.whatHappened).toMatch(/behind successful delivery/)
    const ok = buildStreamDiagnosis(input({ checkpointLabel: 'cursor-1', checkpointBehindDelivery: false }))
    expect(ok.causes.find((c) => c.key === 'checkpoint')?.tone).toBe('clear')
  })

  it('derives sourceObserved only from events, processed events, a completed run or a non-failed recent run', () => {
    expect(deriveSourceObserved({})).toBe(false)
    expect(deriveSourceObserved({ eventsLastHour: 0, recentRunStatuses: ['FAILED'] })).toBe(false)
    expect(deriveSourceObserved({ eventsLastHour: 3 })).toBe(true)
    expect(deriveSourceObserved({ recentRunStatuses: ['FAILED', 'NO_EVENTS'] })).toBe(true)
    expect(deriveSourceObserved({ runCompleteCount: 1 })).toBe(true)
    expect(deriveSourceObserved({ processedEvents: 5 })).toBe(true)
  })

  it('mirrors should_flag_checkpoint_stale: delivering, lag >= 1h, checkpoint older than the last success', () => {
    const now = Date.parse('2026-10-31T12:00:00Z')
    const base = {
      delivering: true,
      lastSuccessAt: '2026-10-31T11:59:00Z',
      checkpointUpdatedAts: ['2026-10-31T09:00:00Z'],
      nowMs: now,
    }
    expect(isCheckpointBehindDelivery(base)).toBe(true)
    expect(isCheckpointBehindDelivery({ ...base, delivering: false })).toBe(false)
    expect(isCheckpointBehindDelivery({ ...base, checkpointUpdatedAts: ['2026-10-31T11:30:00Z'] })).toBe(false)
    expect(isCheckpointBehindDelivery({ ...base, checkpointUpdatedAts: [] })).toBe(false)
    expect(isCheckpointBehindDelivery({ ...base, lastSuccessAt: null })).toBe(false)
    expect(isCheckpointBehindDelivery({ ...base, checkpointUpdatedAts: ['2026-10-31T11:59:30Z'] })).toBe(false)
  })

  it('hides mutation steps when the session cannot change the workspace', () => {
    const diagnosis = buildStreamDiagnosis(
      input({
        displayStatus: 'STOPPED',
        canMutateWorkspace: false,
        canRuntimeControl: false,
        canBackfill: false,
      }),
    )
    expect(diagnosis.nextSteps).toEqual([])
  })
})

describe('failing route identification (F-146)', () => {
  const rows = [
    { route_id: 11, destination_name: 'webhook-ok', enabled: true, failed_last_hour: 0, last_success_at: '2026-10-31T17:20:00Z', last_failure_at: null, last_error_message: null },
    { route_id: 12, destination_name: 'webhook-a', enabled: true, failed_last_hour: 4, last_success_at: '2026-10-31T17:00:00Z', last_failure_at: '2026-10-31T17:20:00Z', last_error_message: 'Cannot send a request, as the client has been closed.' },
    { route_id: 13, destination_name: 'webhook-recovered', enabled: true, failed_last_hour: 2, last_success_at: '2026-10-31T17:25:00Z', last_failure_at: '2026-10-31T17:10:00Z', last_error_message: 'HTTP 500' },
    { route_id: 14, destination_name: 'webhook-off', enabled: false, failed_last_hour: 9, last_success_at: null, last_failure_at: '2026-10-31T17:10:00Z', last_error_message: 'HTTP 500' },
  ]

  it('derives only the routes whose newest evidence is a failure and never leaks raw library text', () => {
    const failing = deriveFailingRoutes(rows)
    expect(failing).toHaveLength(1)
    expect(failing[0]).toMatchObject({ routeId: 12, destinationName: 'webhook-a', allFailing: false })
    expect(failing[0].message).toBe('the destination connection was closed before the request could be sent')
  })

  it('names the failing Route and Destination instead of reporting Destination Clear', () => {
    const diagnosis = buildStreamDiagnosis(input({ deliveryPct: 95.9, failingRoutes: deriveFailingRoutes(rows) }))
    const destination = diagnosis.causes.find((cause) => cause.key === 'destination')
    expect(destination?.tone).toBe('attention')
    expect(destination?.detail).toContain('Route #12')
    expect(destination?.detail).toContain('webhook-a')
    expect(destination?.detail).not.toMatch(/no destination failure/i)
    expect(diagnosis.whatHappened).toContain('Route #12')
  })

  it('counts a retry that succeeded in the same millisecond as recovery (F-2718)', () => {
    const row = { ...rows.find((r) => r.route_id === 12)!, last_failure_at: '2026-12-27T02:45:37.120100Z' }
    expect(deriveFailingRoutes([{ ...row, last_success_at: '2026-12-27T02:45:37.120900Z' }])).toEqual([])
    expect(deriveFailingRoutes([{ ...row, last_success_at: '2026-12-27T02:45:37.120050Z' }])).toHaveLength(1)
  })

  it('says that the failures ended when the success rate is still low (F-2748)', () => {
    const issue = { key: 'low-success', label: 'Low delivery success', tone: 'warning' as const, detail: 'Success rate 34.8% is below 90%.' }
    const detail = (overrides: Partial<BuildStreamDiagnosisInput>) =>
      buildStreamDiagnosis(input({ issues: [issue], deliveryPctKnown: true, deliveryPct: 34.8, failingRoutes: [], ...overrides }))
        .causes.find((cause) => cause.key === 'destination')?.detail
    expect(detail({ failedDeliveriesLastHour: 61 })).toContain('The failures have ended')
    expect(detail({ failedDeliveriesLastHour: 0 })).not.toContain('The failures have ended')
  })

  it('is critical when the failing Route never succeeded', () => {
    const diagnosis = buildStreamDiagnosis(
      input({ failingRoutes: [{ routeId: 7, destinationName: 'syslog-x', message: 'HTTP 500', allFailing: true }] }),
    )
    expect(diagnosis.causes.find((cause) => cause.key === 'destination')?.tone).toBe('critical')
  })

  it('stays Clear when no Route fails', () => {
    const diagnosis = buildStreamDiagnosis(input({ failingRoutes: [] }))
    expect(diagnosis.causes.find((cause) => cause.key === 'destination')?.tone).toBe('clear')
  })
})

describe('failure policy and blocked evidence (BFS F-1801, F-1804, F-1806, F-1807)', () => {
  const row = {
    route_id: 15,
    destination_name: 'siem',
    enabled: true,
    failure_policy: 'PAUSE_STREAM_ON_FAILURE',
    disable_reason: null,
    last_failure_at: '2026-12-26T10:32:00Z',
    last_error_message: 'Connection refused',
  }
  const base: BuildStreamDiagnosisInput = {
    streamId: '2',
    displayStatus: 'RUNNING',
    hasRuntimeEvidence: true,
    governance: {
      schemaDrift: null,
      sensitive: { open_count: 0 },
      protection: null,
      policy: null,
      dynamicRouting: null,
      failover: null,
      replay: { pending_count: 1 },
      quarantine: { quarantined_count: 0 },
    } as unknown as StreamGovernanceSnapshot,
    issues: [],
    showCheckpointObservability: false,
    checkpointLabel: null,
    deliveryPctKnown: true,
    deliveryPct: 98.5,
    events1h: 10,
    sourceObserved: true,
    recentErrorMessage: null,
    canMutateWorkspace: true,
    canRuntimeControl: true,
    canBackfill: false,
  }
  const causeOf = (input: BuildStreamDiagnosisInput, key: string) =>
    buildStreamDiagnosis(input).causes.find((item) => item.key === key)

  it('names the Route whose failure policy paused the Stream and offers Start', () => {
    const paused = derivePausedByFailurePolicy('PAUSED', [
      { ...row, route_id: 3, failure_policy: 'LOG_AND_CONTINUE', last_failure_at: '2026-12-26T11:00:00Z' },
      row,
    ])
    const diagnosis = buildStreamDiagnosis({ ...base, displayStatus: 'STOPPED', pausedByFailurePolicy: paused })
    expect(diagnosis.whatHappened).toContain('A failure policy paused this Stream (Route #15 \u2192 siem: Connection refused)')
    expect(diagnosis.causes[0]).toMatchObject({ tone: 'critical', statusLabel: 'Paused' })
    expect(diagnosis.nextSteps[0]).toMatchObject({ kind: 'start' })
    expect(derivePausedByFailurePolicy('STOPPED', [row])).toBeNull()
    expect(derivePausedByFailurePolicy('PAUSED', [])).toEqual({ route: null })
  })

  it('reports a Route that its failure policy turned off, but not one an operator turned off', () => {
    const auto = deriveAutoDisabledRoutes([
      { ...row, enabled: false, disable_reason: 'Turned off by its failure policy after a failed delivery: x' },
      { ...row, route_id: 16, enabled: false, disable_reason: 'Maintenance' },
    ])
    expect(auto.map((item) => item.routeId)).toEqual([15])
    expect(causeOf({ ...base, autoDisabledRoutes: auto }, 'destination')).toMatchObject({
      tone: 'critical',
      detail: expect.stringContaining('A failure policy turned off 1 route (Route #15'),
    })
  })

  it('names a source file that could not be read completely (F-2820)', () => {
    const source = causeOf(
      { ...base, skippedSourceFiles: { count: 1, latest: '12:00:00', message: 'p/bad.json: not valid JSON objects in line 1; nothing was read from it' } },
      'source',
    )
    expect(source?.tone).toBe('attention')
    expect(source?.detail).toContain('p/bad.json')
  })

  it('does not claim that no destination failed when a delivery failed in the last hour', () => {
    const destination = causeOf({ ...base, failedDeliveriesLastHour: 1 }, 'destination')
    expect(destination?.tone).toBe('attention')
    expect(destination?.detail).toBe(
      '1 delivery failed in the last hour (success 98.5%). 1 event waits in Replay.',
    )
    // F-2819: a success on another Route is no recovery, so the recovered Route is named.
    const recoveredRoutes = deriveRecoveredRoutes([
      { ...row, route_id: 9, destination_name: 'tcp', enabled: true, failed_last_hour: 1, last_failure_at: '2026-12-27T02:00:00Z', last_success_at: '2026-12-27T02:01:00Z' },
      { ...row, route_id: 8, destination_name: 'udp', enabled: true, failed_last_hour: 1, last_failure_at: '2026-12-27T02:02:00Z', last_success_at: '2026-12-27T02:01:00Z' },
    ])
    expect(causeOf({ ...base, failedDeliveriesLastHour: 1, recoveredRoutes }, 'destination')?.detail).toBe(
      '1 delivery failed in the last hour (success 98.5%). Later deliveries succeeded on Route #9 \u2192 tcp. 1 event waits in Replay.',
    )
    expect(causeOf({ ...base, failedDeliveriesLastHour: 0 }, 'destination')?.tone).toBe('clear')
  })

  it('tells that Block delivery dropped events', () => {
    expect(causeOf({ ...base, blockedLastHour: 2 }, 'protection')).toMatchObject({
      tone: 'attention',
      detail: expect.stringContaining('dropped events 2 times in the last hour'),
    })
    // Also while something waits in quarantine (BFS F-1902).
    const governance = { ...base.governance!, quarantine: { ...base.governance!.quarantine!, quarantined_count: 3 } }
    const both = causeOf({ ...base, governance, blockedLastHour: 2 }, 'protection')
    expect(both?.tone).toBe('critical')
    expect(both?.detail).toContain('3 events in quarantine. Block delivery')
    expect(both?.detail).toContain('dropped events 2 times')
  })
})

describe('next steps lead to the place of the fix (F-2746, F-2749)', () => {
  it('starts with the Connector when the source sign-in fails', () => {
    const diagnosis = buildStreamDiagnosis(
      input({
        displayStatus: 'ERROR',
        currentRunFailureMessage: 'Source fetch failed: HTTP 401',
        connector: { id: 7, name: 'orders-api' },
      }),
    )
    expect(diagnosis.nextSteps[0]).toMatchObject({ label: 'Check Connector orders-api', href: '/connectors/7' })
  })

  it('starts with the Destination of a failing Route', () => {
    const diagnosis = buildStreamDiagnosis(
      input({
        failingRoutes: [{ routeId: 5, destinationId: 9, destinationName: 'webhook2', message: 'refused', allFailing: true }],
        connector: { id: 7, name: 'orders-api' },
      }),
    )
    expect(diagnosis.nextSteps[0]).toMatchObject({ label: 'Check Destination webhook2', href: '/destinations/9' })
    expect(diagnosis.nextSteps.some((step) => step.id === 'connector')).toBe(false)
  })

  it('starts with the Route that its failure policy turned off', () => {
    const diagnosis = buildStreamDiagnosis(
      input({
        autoDisabledRoutes: [{ routeId: 5, destinationId: 9, destinationName: 'webhook2', message: null, allFailing: true }],
      }),
    )
    expect(diagnosis.nextSteps.slice(0, 2).map((step) => step.href)).toEqual(['/routes/5/edit', '/destinations/9'])
  })

  it('names rejected posts as a source problem', () => {
    const diagnosis = buildStreamDiagnosis(
      input({ rejectedPosts: { count: 5, since: '04:13:43', latest: '04:14:12' }, connector: { id: 3, name: null } }),
    )
    expect(diagnosis.whatHappened).toContain(
      '5 posts from the sender were rejected in the last hour because of a wrong or missing secret (HTTP 401), first at 04:13:43, latest at 04:14:12',
    )
    expect(diagnosis.nextSteps[0]).toMatchObject({ label: 'Check the Connector', href: '/connectors/3' })
  })
})
