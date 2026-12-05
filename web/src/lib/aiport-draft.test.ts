import { describe, expect, it } from "vitest"

import { planAiPort, suggestAiPortHostname, type AiPortDraft } from "@/lib/aiport-draft"
import type { AiPortSummary } from "@/lib/types"

const primary: AiPortSummary = { hostname: "keystone-aiport", advertiseIp: "192.0.2.60" }
const second: AiPortSummary = { hostname: "keystone-aiport-2", advertiseIp: "192.0.2.61" }
const draft = (over: Partial<AiPortDraft> = {}): AiPortDraft => ({
  hostname: "keystone-aiport-2",
  ip: "192.0.2.61",
  prefix: "24",
  ctid: "102",
  ...over,
})

describe("suggestAiPortHostname", () => {
  it("numbers ports after the primary and skips taken names", () => {
    expect(suggestAiPortHostname([])).toBe("keystone-aiport-2")
    expect(suggestAiPortHostname([primary])).toBe("keystone-aiport-2")
    expect(suggestAiPortHostname([primary, second])).toBe("keystone-aiport-3")
    expect(suggestAiPortHostname([primary, { hostname: "keystone-aiport-3" }])).toBe("keystone-aiport-4")
  })
})

describe("planAiPort", () => {
  it("writes the whole extra_ports block and net1 for the first extra port", () => {
    const plan = planAiPort(draft({ hostname: " Keystone-AIPort-2 " }), [primary])
    expect(plan.errors).toEqual({})
    expect(plan.hostname).toBe("keystone-aiport-2")
    expect(plan.config.text).toBe(
      ["aiport:", "  extra_ports:", "    - hostname: keystone-aiport-2", "      advertise_ip: 192.0.2.61"].join("\n"),
    )
    expect(plan.proxmox).toBe("pct set 102 -net1 name=eth1,bridge=vmbr0,ip=192.0.2.61/24")
    expect(plan.linux).toBe("ip addr add 192.0.2.61/24 dev eth0")
  })

  it("writes only the list entry once extra ports exist, on the next interface", () => {
    const plan = planAiPort(draft({ hostname: "keystone-aiport-3", ip: "192.0.2.62", ctid: "" }), [primary, second])
    expect(plan.errors).toEqual({})
    expect(plan.config.text).toBe("    - hostname: keystone-aiport-3\n      advertise_ip: 192.0.2.62")
    expect(plan.config.hint).toMatch(/end of the existing aiport.extra_ports/)
    expect(plan.proxmox).toBe("pct set <ctid> -net2 name=eth2,bridge=vmbr0,ip=192.0.2.62/24")
  })

  it("rejects names, addresses and IDs the backend would refuse", () => {
    expect(planAiPort(draft({ hostname: "port 2" }), [primary]).errors.hostname).toMatch(/lowercase/)
    expect(planAiPort(draft({ hostname: "keystone-aiport" }), [primary]).errors.hostname).toMatch(/already/)
    expect(planAiPort(draft({ ip: "192.0.2.256" }), [primary]).errors.ip).toMatch(/IPv4/)
    expect(planAiPort(draft({ ip: "192.0.2.061" }), [primary]).errors.ip).toMatch(/IPv4/)
    expect(planAiPort(draft({ ip: "192.0.2.60" }), [primary]).errors.ip).toMatch(/already/)
    expect(planAiPort(draft({ prefix: "33" }), [primary]).errors.prefix).toBeDefined()
    expect(planAiPort(draft({ ctid: "abc" }), [primary]).errors.ctid).toBeDefined()
  })
})
