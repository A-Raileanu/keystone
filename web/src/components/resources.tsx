import { useState } from "react"
import type { KeyboardEvent, PointerEvent } from "react"
import { cn } from "cn"

import { SectionHead } from "@/components/services"
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group"
import { useResourceHistory } from "@/hooks/use-resource-history"
import { fmtBytes, fmtShortDateTime } from "@/lib/format"
import { fmtUse, linePath, nearestPoint, percentScale, pointX, RESOURCE_RANGES, timeTicks } from "@/lib/resources"
import type { ResourceHistory, ResourceRange, ResourceStatus, ResourceUse } from "@/lib/resources"

interface Series {
  field: keyof ResourceUse
  label: string
  color: string
}

const SYSTEM = { label: "System", color: "text-muted-foreground/75" }
const KEYSTONE = { label: "Keystone", color: "text-info" }

const fmtMemory = (value: number | null | undefined) => (value == null ? "—" : fmtBytes(value))

function Swatch({ color }: { color: string }) {
  return <span className={cn("inline-block h-0.5 w-3 shrink-0 rounded-full bg-current", color)} aria-hidden="true" />
}

function Chart({ title, history, series, max, format, hover, setHover }: {
  title: string
  history: ResourceHistory
  series: Series[]
  max: number
  format: (value: number | null | undefined) => string
  hover: number | null
  setHover: (index: number | null) => void
}) {
  // The crosshair is shared by all charts; the tooltip belongs to the one in use.
  const [active, setActive] = useState(false)
  const point = hover == null ? undefined : history.points[hover]
  const x = point ? pointX(history, point) : 0
  const leave = () => {
    setActive(false)
    setHover(null)
  }
  const onPointerMove = (e: PointerEvent<HTMLDivElement>) => {
    const box = e.currentTarget.getBoundingClientRect()
    setActive(true)
    setHover(nearestPoint(history, (e.clientX - box.left) / box.width))
  }
  const onKeyDown = (e: KeyboardEvent) => {
    const step = { ArrowLeft: -1, ArrowRight: 1 }[e.key]
    const last = history.points.length - 1
    if (!step || last < 0) return
    e.preventDefault()
    setActive(true)
    setHover(Math.min(last, Math.max(0, (hover ?? last + 1) + step)))
  }
  return (
    <div>
      <div
        role="img"
        aria-label={`${title} over the last ${RESOURCE_RANGES[history.range]}`}
        tabIndex={0}
        className="relative h-32 touch-pan-y rounded-sm"
        onPointerMove={onPointerMove}
        onPointerLeave={leave}
        onKeyDown={onKeyDown}
        onBlur={leave}
      >
        <svg viewBox="0 0 100 100" preserveAspectRatio="none" className="absolute inset-0 size-full overflow-visible">
          {[0, 50, 100].map((y) => (
            <line key={y} x1="0" x2="100" y1={y} y2={y} className="stroke-border" vectorEffect="non-scaling-stroke" />
          ))}
          {series.map(({ field, color }) => (
            <path
              key={field}
              d={linePath(history, field, max)}
              className={color}
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
              vectorEffect="non-scaling-stroke"
            />
          ))}
        </svg>
        <span className="absolute top-1 left-0 bg-card/80 pr-1 text-[11px] leading-none text-muted-foreground tabular">{format(max)}</span>
        {point && (
          <div className="pointer-events-none absolute inset-y-0 w-px bg-foreground/40" style={{ left: `${x * 100}%` }}>
            {series.map(({ field, color }) => {
              const value = point[field]
              return value == null ? null : (
                <span
                  key={field}
                  className={cn("absolute left-1/2 size-2 -translate-1/2 rounded-full bg-current ring-2 ring-card", color)}
                  style={{ top: `${100 - (Math.min(value, max) / max) * 100}%` }}
                />
              )
            })}
            {active && (
              <div
                className={cn(
                  "absolute top-2 z-10 w-max rounded-md border bg-popover px-2.5 py-2 text-xs shadow-md",
                  x > 0.5 ? "right-3" : "left-3",
                )}
              >
                <p className="mb-1 text-muted-foreground tabular">{fmtShortDateTime(point.time)}</p>
                {series.map(({ field, label, color }) => (
                  <p key={field} className="flex items-center gap-2">
                    <Swatch color={color} />
                    <span className="font-medium tabular">{format(point[field])}</span>
                    <span className="text-muted-foreground">{label}</span>
                  </p>
                ))}
              </div>
            )}
          </div>
        )}
      </div>
      <div className="relative mt-1.5 h-4 text-[11px] text-muted-foreground tabular" aria-hidden="true">
        {timeTicks(history).map(({ x: left, label }) => (
          // A label close to an edge would spill out of the card.
          left > 0.04 && left < 0.96 && (
            <span key={left} className="absolute -translate-x-1/2" style={{ left: `${left * 100}%` }}>{label}</span>
          )
        ))}
      </div>
    </div>
  )
}

function ResourceCard({ title, detail, current, history, series, max, format, hover, setHover }: {
  title: string
  detail?: string
  current: ResourceStatus
  history: ResourceHistory | null
  series: Series[]
  max: (history: ResourceHistory) => number
  format: (value: number | null | undefined) => string
  hover: number | null
  setHover: (index: number | null) => void
}) {
  return (
    <div className="flex min-w-0 flex-col rounded-lg border bg-card px-5 py-4">
      <div className="mb-4 flex items-baseline justify-between gap-3">
        <h3 className="text-[15px] font-semibold tracking-[-0.02em]">{title}</h3>
        {detail && <p className="truncate text-[13px] text-muted-foreground tabular first-letter:uppercase">{detail}</p>}
      </div>
      {history ? (
        <Chart title={title} history={history} series={series} max={max(history)} format={format} hover={hover} setHover={setHover} />
      ) : (
        <div className="h-[9.375rem]" />
      )}
      <table className="mt-3 w-full text-[13px] tabular">
        <thead>
          <tr className="text-right text-xs text-muted-foreground [&>th]:pb-1 [&>th]:font-medium">
            <th><span className="sr-only">Source</span></th>
            <th>Now</th>
            <th>Average</th>
            <th title="Busiest minute">Peak</th>
          </tr>
        </thead>
        <tbody>
          {series.map(({ field, label, color }) => (
            <tr key={field} className="border-t text-right [&>*]:py-1.5">
              <th className="text-left font-normal">
                <span className="flex items-center gap-2"><Swatch color={color} />{label}</span>
              </th>
              <td className="font-medium">{format(current[field])}</td>
              <td>{format(history?.average[field])}</td>
              <td>{format(history?.peak[field])}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

const CPU: Series[] = [{ field: "cpu", ...SYSTEM }, { field: "keystoneCpu", ...KEYSTONE }]
const MEMORY: Series[] = [{ field: "memory", ...SYSTEM }, { field: "keystoneMemory", ...KEYSTONE }]
const GPU: Series[] = [{ field: "gpu", ...KEYSTONE }]

export function Resources({ current, live }: { current: ResourceStatus; live: boolean }) {
  const [range, setRange] = useState<ResourceRange>("7d")
  const [hover, setHover] = useState<number | null>(null)
  const { history, failed } = useResourceHistory(range, live)
  const shared = { current, history, hover, setHover }
  const first = history?.points[0]
  // Say so when the chart is empty on the left because recording started recently.
  const recordingSince = history && first && first.time - history.startMs > 2 * history.bucketMs ? first.time : null
  const engines = Object.entries(current.gpuEngines ?? {})
    .filter(([, use]) => use > 0)
    .sort(([, a], [, b]) => b - a)
    .slice(0, 2)
    .map(([engine, use]) => `${engine} ${fmtUse(use)}`)
  const hasGpu = current.gpu != null || history?.peak.gpu != null

  return (
    <section id="resources" className="scroll-mt-28">
      <SectionHead title="Resources">
        <div className="flex flex-wrap items-center gap-3">
          {failed ? (
            <span role="status" className="text-sm text-warning">Could not load resource history.</span>
          ) : recordingSince ? (
            <span className="text-sm text-muted-foreground tabular">Recorded since {fmtShortDateTime(recordingSince)}</span>
          ) : history && !first ? (
            <span className="text-sm text-muted-foreground">The first point appears after a minute</span>
          ) : null}
          <ToggleGroup
            type="single"
            variant="outline"
            size="sm"
            value={range}
            onValueChange={(value) => {
              if (!value) return
              setHover(null)
              setRange(value as ResourceRange)
            }}
            aria-label="Resource time range"
          >
            {Object.entries(RESOURCE_RANGES).map(([key, label]) => (
              <ToggleGroupItem key={key} value={key} className="px-2.5 text-[13px]">{label}</ToggleGroupItem>
            ))}
          </ToggleGroup>
        </div>
      </SectionHead>
      <div className="grid gap-3 sm:gap-4 lg:grid-cols-3">
        <ResourceCard title="CPU" series={CPU} max={(h) => percentScale(h, ["cpu", "keystoneCpu"])} format={fmtUse} {...shared} />
        <ResourceCard
          title="Memory"
          detail={current.memoryTotal ? `${fmtBytes(current.memoryTotal)} total` : undefined}
          series={MEMORY}
          max={(h) => h.peak.memoryTotal || current.memoryTotal || 1}
          format={fmtMemory}
          {...shared}
        />
        {hasGpu ? (
          <ResourceCard title="GPU" detail={engines.join(" · ")} series={GPU} max={(h) => percentScale(h, ["gpu"])} format={fmtUse} {...shared} />
        ) : (
          <div className="rounded-lg border bg-card px-5 py-4">
            <h3 className="text-[15px] font-semibold tracking-[-0.02em]">GPU</h3>
            <p className="mt-2 text-sm text-muted-foreground">
              No GPU use reported. Keystone reads it from the Intel and AMD graphics drivers while it is using the GPU.
            </p>
          </div>
        )}
      </div>
    </section>
  )
}
