import { describe, expect, it } from "vitest"

import { checkAiPort, suggestAiPortHostname } from "@/lib/aiport-draft"
import type { AiPortSummary } from "@/lib/types"

const primary: AiPortSummary = { hostname: "keystone-aiport", advertiseIp: "192.0.2.60" }
const second: AiPortSummary = { hostname: "keystone-aiport-2", advertiseIp: "192.0.2.61" }

describe("suggestAiPortHostname", () => {
  it("numbers ports after the primary and skips taken names", () => {
    expect(suggestAiPortHostname([])).toBe("keystone-aiport-2")
    expect(suggestAiPortHostname([primary])).toBe("keystone-aiport-2")
    expect(suggestAiPortHostname([primary, second])).toBe("keystone-aiport-3")
    expect(suggestAiPortHostname([primary, { hostname: "keystone-aiport-3" }])).toBe("keystone-aiport-4")
  })
})

describe("checkAiPort", () => {
  it("normalizes a valid name and address the way the backend stores them", () => {
    expect(checkAiPort({ hostname: " Keystone-AIPort-3 ", ip: " 192.0.2.62 " }, [primary, second])).toEqual({
      hostname: "keystone-aiport-3",
      ip: "192.0.2.62",
      errors: {},
    })
  })

  it("rejects names and addresses the backend would refuse", () => {
    const errors = (hostname: string, ip: string) => checkAiPort({ hostname, ip }, [primary]).errors
    expect(errors("port 2", "192.0.2.61").hostname).toMatch(/lowercase/)
    expect(errors("keystone-aiport", "192.0.2.61").hostname).toMatch(/already/)
    expect(errors("p2", "192.0.2.256").ip).toMatch(/IPv4/)
    expect(errors("p2", "192.0.2.061").ip).toMatch(/IPv4/)
    expect(errors("p2", "192.0.2.60").ip).toMatch(/already/)
  })
})
