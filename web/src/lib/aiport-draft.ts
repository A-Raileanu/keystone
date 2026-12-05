import type { AiPortSummary } from "@/lib/types"

/** Cameras one emulated UP AI PORT X accepts in Protect. */
export const AI_PORT_CAMERA_LIMIT = 10

/** What the operator types into the Add AI Port panel. */
export interface AiPortDraft {
  hostname: string
  ip: string
}

export interface AiPortCheck {
  /** Normalized the way config.py stores it. */
  hostname: string
  ip: string
  errors: Partial<Record<keyof AiPortDraft, string>>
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

/** Checks the backend would also make, so mistakes show before anything is sent. */
export function checkAiPort(draft: AiPortDraft, ports: AiPortSummary[]): AiPortCheck {
  const hostname = draft.hostname.trim().toLowerCase()
  const ip = draft.ip.trim()
  const errors: AiPortCheck["errors"] = {}
  if (!HOSTNAME_RE.test(hostname)) errors.hostname = "Use 1–63 lowercase letters, digits or hyphens."
  else if (ports.some((p) => p.hostname === hostname)) errors.hostname = "Another AI Port already uses this name."
  if (!isIpv4(ip)) errors.ip = "Enter an IPv4 address, such as 192.0.2.61."
  else if (ports.some((p) => p.advertiseIp === ip)) errors.ip = "Another AI Port already uses this address."
  return { hostname, ip, errors }
}
