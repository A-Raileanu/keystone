import { type FormEvent, useEffect, useId, useState } from "react"
import { ChevronRight, Loader2, Plus } from "lucide-react"
import { cn } from "cn"

import { Button } from "@/components/ui/button"
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible"
import { Input } from "@/components/ui/input"
import { adminApi, type AdminState } from "@/lib/admin-api"
import { AI_PORT_CAMERA_LIMIT, checkAiPort, suggestAiPortHostname } from "@/lib/aiport-draft"
import type { AiPortSummary } from "@/lib/types"

/** Runs one server change at a time and keeps its busy flag and error message. */
function useAction() {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  async function run(action: () => Promise<void>) {
    setBusy(true)
    setError(null)
    try {
      await action()
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setBusy(false)
    }
  }
  return { busy, error, run }
}

function Field({
  label,
  value,
  onChange,
  error,
  type = "text",
  placeholder,
  inputMode,
}: {
  label: string
  value: string
  onChange: (value: string) => void
  error?: string
  type?: "text" | "password"
  placeholder?: string
  inputMode?: "decimal"
}) {
  const id = useId()
  return (
    <div className="space-y-1">
      <label htmlFor={id} className="text-xs text-muted-foreground">
        {label}
      </label>
      <Input
        id={id}
        type={type}
        value={value}
        placeholder={placeholder}
        inputMode={inputMode}
        spellCheck={false}
        autoComplete={type === "password" ? "current-password" : "off"}
        aria-invalid={Boolean(value && error)}
        className={type === "text" ? "font-mono" : undefined}
        onChange={(e) => onChange(e.target.value)}
      />
      {value && error && <p className="text-[11px] text-danger">{error}</p>}
    </div>
  )
}

/** Sets or asks for the dashboard's change password. */
function Unlock({ admin, onUnlocked }: { admin: AdminState; onUnlocked: (state: AdminState) => void }) {
  const [password, setPassword] = useState("")
  const [confirm, setConfirm] = useState("")
  const { busy, error, run } = useAction()
  const setup = !admin.configured
  const ready = setup ? password.length >= 8 && confirm === password : password.length > 0

  function submit(e: FormEvent) {
    e.preventDefault()
    run(async () => onUnlocked(await (setup ? adminApi.setPassword(password) : adminApi.login(password))))
  }

  return (
    <form className="space-y-3" onSubmit={submit}>
      <p className="text-xs text-muted-foreground">
        {setup
          ? "Changes need a password. Set one now; viewing the dashboard stays open as before."
          : "Enter the dashboard password to make changes."}
      </p>
      <Field label={setup ? "New password (8+ characters)" : "Password"} type="password" value={password} onChange={setPassword} />
      {setup && (
        <Field
          label="Repeat password"
          type="password"
          value={confirm}
          onChange={setConfirm}
          error={confirm !== password ? "The passwords don't match." : undefined}
        />
      )}
      {error && <p className="text-xs text-danger">{error}</p>}
      <Button type="submit" size="sm" disabled={busy || !ready}>
        {busy && <Loader2 className="animate-spin" />}
        {setup ? "Set password" : "Unlock"}
      </Button>
    </form>
  )
}

function AddForm({ ports, suggestedIp }: { ports: AiPortSummary[]; suggestedIp: string | null | undefined }) {
  const [hostname, setHostname] = useState(() => suggestAiPortHostname(ports))
  // null until the operator types, so the suggested address shows until then.
  const [ip, setIp] = useState<string | null>(null)
  const [added, setAdded] = useState<{ hostname: string; advertiseIp: string } | null>(null)
  const { busy, error, run } = useAction()
  const shownIp = ip ?? suggestedIp ?? ""
  const check = checkAiPort({ hostname, ip: shownIp }, ports)
  const valid = Object.keys(check.errors).length === 0

  function submit(e: FormEvent) {
    e.preventDefault()
    run(async () => setAdded(await adminApi.addAiPort(check.hostname, check.ip)))
  }

  // Only while the port exists: removing it right after brings the form back.
  if (added && ports.some((p) => p.hostname === added.hostname)) {
    return (
      <div className="space-y-1 rounded-md border border-success/30 bg-success-soft px-3 py-2.5">
        <p className="text-[13px] font-medium">
          {added.hostname} is running at {added.advertiseIp}.
        </p>
        <p className="text-xs text-muted-foreground">
          Adopt it in UniFi Protect → UniFi Devices, then pair up to {AI_PORT_CAMERA_LIMIT} cameras to it.
        </p>
        <Button
          size="xs"
          variant="outline"
          className="mt-1"
          onClick={() => {
            setAdded(null)
            setHostname(suggestAiPortHostname(ports))
            setIp(null)
          }}
        >
          Add another
        </Button>
      </div>
    )
  }

  return (
    <form className="space-y-3" onSubmit={submit}>
      <Field label="Name in Protect" value={hostname} onChange={setHostname} error={check.errors.hostname} />
      <Field
        label={suggestedIp === undefined ? "IP address (finding a free one…)" : "IP address"}
        value={shownIp}
        onChange={setIp}
        error={check.errors.ip}
        placeholder="192.0.2.61"
        inputMode="decimal"
      />
      <p className="text-xs text-muted-foreground">
        Keystone checks that nothing on your network uses the address, adds it to this host and starts the port. If your
        router hands out addresses by DHCP, pick one outside its range.
      </p>
      {error && <p className="text-xs text-danger">{error}</p>}
      <Button type="submit" size="sm" disabled={busy || !valid}>
        {busy && <Loader2 className="animate-spin" />}
        Add AI Port
      </Button>
    </form>
  )
}

function ManagedPorts({ ports }: { ports: AiPortSummary[] }) {
  const [confirming, setConfirming] = useState<string | null>(null)
  const { busy, error, run } = useAction()
  const managed = ports.filter((p) => p.managed && p.hostname)
  if (!managed.length) return null

  return (
    <div className="space-y-2 border-t pt-3">
      <p className="text-xs text-muted-foreground">Added from the dashboard</p>
      {managed.map(({ hostname = "", advertiseIp, pairedCameras, lastError }) => (
        <div key={hostname} className="flex items-center justify-between gap-2 text-[13px]">
          <div className="min-w-0">
            <p className="truncate font-mono">{hostname}</p>
            <p className={cn("truncate text-[11px]", lastError ? "text-danger" : "text-muted-foreground")}>
              {lastError || `${advertiseIp} · ${pairedCameras ?? 0}/${AI_PORT_CAMERA_LIMIT} cameras`}
            </p>
          </div>
          {confirming === hostname ? (
            <div className="flex shrink-0 gap-1.5">
              <Button size="xs" variant="outline" onClick={() => setConfirming(null)}>
                Cancel
              </Button>
              <Button
                size="xs"
                variant="destructive"
                disabled={busy}
                onClick={() =>
                  run(async () => {
                    await adminApi.removeAiPort(hostname)
                    setConfirming(null)
                  })
                }
              >
                {busy && <Loader2 className="animate-spin" />}
                Remove
              </Button>
            </div>
          ) : (
            <Button size="xs" variant="outline" className="shrink-0" onClick={() => setConfirming(hostname)}>
              Remove…
            </Button>
          )}
        </div>
      ))}
      {confirming && (
        <p className="text-[11px] text-muted-foreground">
          Unpair its cameras in Protect first. Removing stops the port and frees its address.
        </p>
      )}
      {error && <p className="text-xs text-danger">{error}</p>}
    </div>
  )
}

/**
 * Adds and removes AI Ports from the dashboard. Viewing stays open; changes need the
 * dashboard password, which the operator sets on first use.
 */
export function AddAiPort({ ports }: { ports: AiPortSummary[] }) {
  const [open, setOpen] = useState(false)
  const [admin, setAdmin] = useState<AdminState | null>(null)
  const [error, setError] = useState<string | null>(null)
  // Fetched on unlock and after each change, and kept while the panel collapses.
  const [suggestedIp, setSuggestedIp] = useState<string | null | undefined>(undefined)
  const authenticated = Boolean(admin?.authenticated)
  const fail = (err: unknown) => setError(err instanceof Error ? err.message : String(err))

  useEffect(() => {
    if (open && !admin) adminApi.state().then(setAdmin, fail)
  }, [open, admin])
  const portCount = ports.length
  useEffect(() => {
    if (!authenticated) return
    adminApi.suggestAiPort().then(
      (s) => setSuggestedIp(s.advertiseIp),
      () => setSuggestedIp(null),
    )
  }, [authenticated, portCount])

  return (
    <Collapsible open={open} onOpenChange={setOpen} className="rounded-lg border bg-card">
      <CollapsibleTrigger className="group flex w-full items-center gap-2 px-3 py-2.5 text-left text-[13px] font-medium">
        <Plus className="size-3.5 text-muted-foreground" />
        Add an AI Port
        <span className="ml-auto text-xs font-normal text-muted-foreground">{AI_PORT_CAMERA_LIMIT} cameras each</span>
        <ChevronRight className="size-3.5 text-muted-foreground transition-transform group-data-[state=open]:rotate-90" />
      </CollapsibleTrigger>
      <CollapsibleContent className="space-y-4 border-t px-3 py-3">
        {error ? (
          <p className="text-xs text-danger">{error}</p>
        ) : !admin ? (
          <Loader2 className="size-4 animate-spin text-muted-foreground" />
        ) : !authenticated ? (
          <Unlock admin={admin} onUnlocked={setAdmin} />
        ) : (
          <>
            <AddForm ports={ports} suggestedIp={suggestedIp} />
            <ManagedPorts ports={ports} />
            <button
              type="button"
              className="text-[11px] text-muted-foreground underline-offset-2 hover:underline"
              onClick={() => adminApi.logout().then(setAdmin, fail)}
            >
              Lock changes
            </button>
          </>
        )}
      </CollapsibleContent>
    </Collapsible>
  )
}
