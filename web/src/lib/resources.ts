/** Ranges offered by `/api/resources`. */
export const RESOURCE_RANGES = { "1h": "1 hour", "24h": "24 hours", "7d": "7 days" } as const
export type ResourceRange = keyof typeof RESOURCE_RANGES

/** CPU and GPU are percentages of capacity; memory is in bytes. Null means not reported. */
export interface ResourceUse {
  cpu: number | null
  keystoneCpu: number | null
  memory: number | null
  memoryTotal: number | null
  keystoneMemory: number | null
  gpu: number | null
}

export interface ResourceStatus extends Partial<ResourceUse> {
  supported?: boolean
  gpuEngines?: Record<string, number>
}

export interface ResourcePoint extends ResourceUse {
  time: number
}

export interface ResourceHistory {
  range: ResourceRange
  startMs: number
  endMs: number
  bucketMs: number
  points: ResourcePoint[]
  average: ResourceUse
  peak: ResourceUse
}

/** Horizontal position of a point (the middle of its bucket) as a fraction of the chart. */
export function pointX(history: ResourceHistory, point: ResourcePoint): number {
  const middle = point.time + history.bucketMs / 2
  return Math.min(1, Math.max(0, (middle - history.startMs) / (history.endMs - history.startMs)))
}

/** SVG path in a 100 × 100 box. The line breaks where Keystone has no data, such as while it was stopped. */
export function linePath(history: ResourceHistory, field: keyof ResourceUse, max: number): string {
  let path = ""
  let previous: number | null = null
  for (const point of history.points) {
    const value = point[field]
    if (value == null) continue
    const x = (pointX(history, point) * 100).toFixed(2)
    const y = (100 - (Math.min(value, max) / max) * 100).toFixed(2)
    const connected = previous != null && point.time - previous <= history.bucketMs
    // The tiny stroke makes a point without neighbors visible.
    path += connected ? `L${x},${y}` : `M${x},${y}h0.01`
    previous = point.time
  }
  return path
}

/** Smallest scale that fits the values, so light use stays readable. */
export function percentScale(history: ResourceHistory, fields: (keyof ResourceUse)[]): number {
  const highest = Math.max(0, ...history.points.flatMap((point) => fields.map((field) => point[field] ?? 0)))
  return [10, 25, 50].find((max) => highest <= max) ?? 100
}

/** Index of the point closest to a horizontal position, or null where there is no data nearby. */
export function nearestPoint(history: ResourceHistory, x: number): number | null {
  let best: number | null = null
  let distance = Math.max(0.02, (2 * history.bucketMs) / (history.endMs - history.startMs))
  history.points.forEach((point, index) => {
    const d = Math.abs(pointX(history, point) - x)
    if (d <= distance) {
      best = index
      distance = d
    }
  })
  return best
}

/** Local-time axis labels: days for a week, otherwise round clock times. */
export function timeTicks({ range, startMs, endMs }: Pick<ResourceHistory, "range" | "startMs" | "endMs">) {
  const at = new Date(startMs)
  if (range === "7d") at.setHours(24, 0, 0, 0)
  else if (range === "24h") at.setHours((Math.floor(at.getHours() / 6) + 1) * 6, 0, 0, 0)
  else at.setMinutes((Math.floor(at.getMinutes() / 15) + 1) * 15, 0, 0)
  const ticks: { x: number; label: string }[] = []
  while (at.getTime() < endMs) {
    ticks.push({
      x: (at.getTime() - startMs) / (endMs - startMs),
      label:
        range === "7d"
          ? at.toLocaleDateString(undefined, { weekday: "short" })
          : at.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" }),
    })
    if (range === "7d") at.setDate(at.getDate() + 1)
    else if (range === "24h") at.setHours(at.getHours() + 6)
    else at.setMinutes(at.getMinutes() + 15)
  }
  return ticks
}

export function fmtUse(value: number | null | undefined): string {
  return value == null ? "—" : `${value.toFixed(value < 10 ? 1 : 0)}%`
}
