import { useId, useState } from "react"
import { ChevronRight, Plus } from "lucide-react"
import { cn } from "cn"

import { CopyButton } from "@/components/kv-tree"
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible"
import { Input } from "@/components/ui/input"
import { AI_PORT_CAMERA_LIMIT, planAiPort, suggestAiPortHostname, type AiPortDraft } from "@/lib/aiport-draft"
import type { AiPortSummary } from "@/lib/types"

function Field({
  label,
  value,
  onChange,
  error,
  placeholder,
  inputMode,
  className,
}: {
  label: string
  value: string
  onChange: (value: string) => void
  error?: string
  placeholder?: string
  inputMode?: "numeric" | "decimal"
  className?: string
}) {
  const id = useId()
  return (
    <div className={cn("space-y-1", className)}>
      <label htmlFor={id} className="text-xs text-muted-foreground">
        {label}
      </label>
      <Input
        id={id}
        value={value}
        placeholder={placeholder}
        inputMode={inputMode}
        spellCheck={false}
        autoComplete="off"
        aria-invalid={Boolean(value && error)}
        className="font-mono"
        onChange={(e) => onChange(e.target.value)}
      />
      {value && error && <p className="text-[11px] text-danger">{error}</p>}
    </div>
  )
}

function Step({ n, title, hint, code }: { n: number; title: string; hint?: string; code?: string }) {
  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between gap-2">
        <p className="text-[13px] font-medium">
          <span className="mr-1.5 text-muted-foreground tabular">{n}.</span>
          {title}
        </p>
        {code && <CopyButton text={code} size="xs" />}
      </div>
      {hint && <p className="text-xs text-muted-foreground">{hint}</p>}
      {code && (
        <pre className="overflow-x-auto rounded-md border bg-muted/40 px-2.5 py-2 font-mono text-[11.5px] leading-relaxed">{code}</pre>
      )}
    </div>
  )
}

/**
 * Prepares the commands and config.yaml entry for another virtual AI Port. The dashboard has no
 * login, so it only shows what to run and never changes the host or Keystone itself.
 */
export function AddAiPort({ ports }: { ports: AiPortSummary[] }) {
  const [draft, setDraft] = useState<AiPortDraft>(() => ({
    hostname: suggestAiPortHostname(ports),
    ip: "",
    prefix: "24",
    ctid: "",
  }))
  const set = (key: keyof AiPortDraft) => (value: string) => setDraft((d) => ({ ...d, [key]: value }))
  const plan = planAiPort(draft, ports)
  const ready = Object.keys(plan.errors).length === 0

  return (
    <Collapsible className="rounded-lg border bg-card">
      <CollapsibleTrigger className="group flex w-full items-center gap-2 px-3 py-2.5 text-left text-[13px] font-medium">
        <Plus className="size-3.5 text-muted-foreground" />
        Add an AI Port
        <span className="ml-auto text-xs font-normal text-muted-foreground">{AI_PORT_CAMERA_LIMIT} cameras each</span>
        <ChevronRight className="size-3.5 text-muted-foreground transition-transform group-data-[state=open]:rotate-90" />
      </CollapsibleTrigger>
      <CollapsibleContent className="space-y-4 border-t px-3 py-3">
        <p className="text-xs text-muted-foreground">
          Each AI Port needs its own IPv4 address on the Keystone host, because Protect adopts AI Ports on TCP 443. Nothing
          here changes your setup: copy each step and run it yourself.
        </p>
        <div className="grid grid-cols-2 gap-3">
          <Field className="col-span-2" label="Name in Protect" value={draft.hostname} onChange={set("hostname")} error={plan.errors.hostname} />
          <Field label="IP address" value={draft.ip} onChange={set("ip")} error={plan.errors.ip} placeholder="192.0.2.61" inputMode="decimal" />
          <Field label="Prefix length" value={draft.prefix} onChange={set("prefix")} error={plan.errors.prefix} inputMode="numeric" />
          <Field
            className="col-span-2"
            label="Proxmox container ID (optional)"
            value={draft.ctid}
            onChange={set("ctid")}
            error={plan.errors.ctid}
            placeholder="102"
            inputMode="numeric"
          />
        </div>
        {ready ? (
          <div className="space-y-4">
            <Step
              n={1}
              title="Give the host the new address"
              hint={`On the Proxmox host, for a Keystone LXC. On another Linux host use: ${plan.linux} (not persistent across reboots).`}
              code={plan.proxmox}
            />
            <Step n={2} title="Add the port to config.yaml" hint={plan.config.hint} code={plan.config.text} />
            <Step
              n={3}
              title="Restart Keystone and adopt the port"
              hint={`Adopt ${plan.hostname} in UniFi Protect → UniFi Devices, then pair up to ${AI_PORT_CAMERA_LIMIT} cameras to it.`}
            />
          </div>
        ) : (
          <p className="text-xs text-muted-foreground">Enter a name and a free IPv4 address to see the steps.</p>
        )}
      </CollapsibleContent>
    </Collapsible>
  )
}
