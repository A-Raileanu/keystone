import { describe, expect, it } from "vitest"

import { linePath, nearestPoint, percentScale, timeTicks } from "@/lib/resources"
import type { ResourceHistory, ResourcePoint } from "@/lib/resources"

const minute = 60_000
const use = { cpu: null, keystoneCpu: null, memory: null, memoryTotal: null, keystoneMemory: null, gpu: null }

function history(points: Partial<ResourcePoint>[]): ResourceHistory {
  return {
    range: "1h",
    startMs: 0,
    endMs: 10 * minute,
    bucketMs: minute,
    points: points.map((point) => ({ ...use, time: 0, ...point })),
    average: use,
    peak: use,
  }
}

describe("resource charts", () => {
  it("breaks the line where data is missing", () => {
    const data = history([
      { time: 0, cpu: 0 },
      { time: minute, cpu: 50 },
      { time: 5 * minute, cpu: 100 },
      { time: 6 * minute, cpu: null },
    ])
    expect(linePath(data, "cpu", 100)).toBe("M5.00,100.00h0.01L15.00,50.00M55.00,0.00h0.01")
    expect(linePath(data, "gpu", 100)).toBe("")
  })

  it("scales to the busiest plotted series", () => {
    const data = history([{ cpu: 24, keystoneCpu: 8 }])
    expect(percentScale(data, ["keystoneCpu"])).toBe(10)
    expect(percentScale(data, ["cpu", "keystoneCpu"])).toBe(25)
    expect(percentScale(history([{ cpu: 51 }]), ["cpu"])).toBe(100)
    expect(percentScale(history([]), ["cpu"])).toBe(10)
  })

  it("selects only points near the pointer", () => {
    const data = history([{ time: 0 }, { time: minute }])
    expect(nearestPoint(data, 0.16)).toBe(1)
    expect(nearestPoint(data, 0)).toBe(0)
    expect(nearestPoint(data, 0.9)).toBeNull()
  })

  it("labels round local times", () => {
    const startMs = new Date(2026, 11, 2, 9, 7).getTime()
    const hour = 60 * minute
    expect(timeTicks({ range: "1h", startMs, endMs: startMs + hour }).map((t) => t.label)).toEqual([
      "09:15", "09:30", "09:45", "10:00",
    ])
    expect(timeTicks({ range: "24h", startMs, endMs: startMs + 24 * hour }).map((t) => t.label)).toEqual([
      "12:00", "18:00", "00:00", "06:00",
    ])
    expect(timeTicks({ range: "7d", startMs, endMs: startMs + 168 * hour })).toHaveLength(7)
  })
})
