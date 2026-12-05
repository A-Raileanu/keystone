import type { AiPortSummary } from "@/lib/types"

/** What the operator types into the Add AI Port panel. */
export interface AiPortDraft {
  hostname: string
  ip: string
  prefix: string
  /** Proxmox container ID; blank leaves a <ctid> placeholder in the command. */
  ctid: string
}

/** Cameras one emulated UP AI PORT X accepts in Protect. */
export const AI_PORT_CAMERA_LIMIT = 10

export interface AiPortPlan {
  errors: Partial<Record<keyof AiPortDraft, string>>
  /** Normalized the way config.py stores it. */
  hostname: string
  /** Steps are only meaningful once `errors` is empty. */
  config: { text: string; hint: string }
  proxmox: string
  linux: string
}

/** Mirrors config.py: the hostname also names <state_dir>/aiports/<hostname>. */
const HOSTNAME_RE = /^[a-z0-9][a-z0-9-]{0,62}$/
const IPV4_RE = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/

function isIpv4(value: string): boolean {
  const m = IPV4_RE.exec(value)
  return m !== null && m.slice(1).every((octet) => Number(octet) <= 255 && String(Number(octet)) === octet)
}

/** First free keystone-aiport-N name, counting the primary as port 1. */
export function suggestAiPortHostname(ports: AiPortSummary[]): string {
  const taken = new Set(ports.map((p) => p.hostname))
  let n = Math.max(2, ports.length + 1)
  while (taken.has(`keystone-aiport-${n}`)) n++
  return `keystone-aiport-${n}`
}

export function planAiPort(draft: AiPortDraft, ports: AiPortSummary[]): AiPortPlan {
  const hostname = draft.hostname.trim().toLowerCase()
  const ip = draft.ip.trim()
  const prefix = draft.prefix.trim()
  const ctid = draft.ctid.trim()

  const errors: AiPortPlan["errors"] = {}
  if (!HOSTNAME_RE.test(hostname)) errors.hostname = "Use 1–63 lowercase letters, digits or hyphens."
  else if (ports.some((p) => p.hostname === hostname)) errors.hostname = "Another AI Port already uses this name."
  if (!isIpv4(ip)) errors.ip = "Enter an IPv4 address, such as 192.0.2.61."
  else if (ports.some((p) => p.advertiseIp === ip)) errors.ip = "Another AI Port already uses this address."
  if (!/^([1-9]|[12]\d|3[0-2])$/.test(prefix)) errors.prefix = "Use a prefix length from 1 to 32."
  if (ctid && !/^\d+$/.test(ctid)) errors.ctid = "Container IDs are numbers, such as 102."

  // ports[0] is the primary; anything after it already lives under aiport.extra_ports.
  const hasExtras = ports.length > 1
  const text = [...(hasExtras ? [] : ["aiport:", "  extra_ports:"]), `    - hostname: ${hostname}`, `      advertise_ip: ${ip}`]
  const hint = hasExtras
    ? "Add this entry at the end of the existing aiport.extra_ports list in config.yaml."
    : "Add extra_ports under the existing aiport: section of config.yaml."
  // net0 is the container's main interface; each extra port so far took one more.
  const nic = Math.max(1, ports.length)
  return {
    errors,
    hostname,
    config: { text: text.join("\n"), hint },
    proxmox: `pct set ${ctid || "<ctid>"} -net${nic} name=eth${nic},bridge=vmbr0,ip=${ip}/${prefix}`,
    linux: `ip addr add ${ip}/${prefix} dev eth0`,
  }
}
