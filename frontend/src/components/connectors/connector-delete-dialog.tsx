import { useState } from 'react'
import { connectorStreamsFilterPath } from '../../lib/connector-operational-health'
import { streamRuntimePath } from '../../config/nav-paths'
import { DangerousActionDialog } from '../ui/dangerous-action-dialog'

type Props = {
  connector: { id: number; name: string; stream_count: number }
  streams?: { stream_id: number; stream_name: string }[]
  busy: boolean
  error: string | null
  onClose: () => void
  onConfirm: () => void
  dataTestId: string
}

/** Both Connector delete entry points use the same persisted identity and dependency guard. */
export function ConnectorDeleteDialog({ connector, streams = [], busy, error, onClose, onConfirm, dataTestId }: Props) {
  const [typed, setTyped] = useState('')
  const count = connector.stream_count
  const blocked = !Number.isInteger(count) || count < 0
    ? 'Connected Stream count is unavailable. Close this dialog and refresh the connector before deleting.'
    : count > 0
      ? 'Delete the dependent streams before deleting this connector. Stopping a stream alone does not remove its dependency.'
      : null

  const recoveryLinks = count > 0 || error
    ? [
        { label: 'View connected streams', to: connectorStreamsFilterPath(connector.id) },
        ...streams.slice(0, 10).map((stream) => ({
          label: `${stream.stream_name} (Stream #${stream.stream_id})`,
          to: streamRuntimePath(String(stream.stream_id)),
        })),
      ]
    : []

  return (
    <DangerousActionDialog
      open
      onOpenChange={(open) => { if (!open && !busy) onClose() }}
      title="Delete connector permanently?"
      targetName={`${connector.name} (Connector #${connector.id})`}
      impactBullets={[
        'Removes this connector and its source configuration.',
        'Delete fails while streams still reference this connector.',
      ]}
      dependencies={Number.isInteger(count) && count >= 0 ? [{ label: 'Connected streams', count }] : []}
      recoveryLinks={recoveryLinks}
      blockReason={blocked}
      reversibility="Active connector deletion is permanent. Audit records and any saved configuration revisions are retained under their retention rules. Stop streams instead if you only need to stop processing."
      confirmMode="type-name"
      expectedTypeName={connector.name}
      typeNameValue={typed}
      onTypeNameChange={setTyped}
      primaryLabel="Delete connector"
      busy={busy}
      error={error}
      onConfirm={() => {
        if (!busy && !blocked && connector.name.trim() && typed.trim() === connector.name.trim()) onConfirm()
      }}
      dataTestId={dataTestId}
    />
  )
}
