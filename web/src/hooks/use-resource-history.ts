import { useEffect, useState } from "react"

import type { ResourceHistory, ResourceRange } from "@/lib/resources"

/** Keystone saves one point per minute. */
const REFRESH_MS = 60_000

export function useResourceHistory(range: ResourceRange, live: boolean) {
  const [history, setHistory] = useState<ResourceHistory | null>(null)
  const [failed, setFailed] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    const load = async () => {
      if (document.visibilityState !== "visible") return
      try {
        const response = await fetch(`api/resources?range=${range}`, { signal: controller.signal, cache: "no-store" })
        if (!response.ok) throw new Error(String(response.status))
        setHistory((await response.json()) as ResourceHistory)
        setFailed(false)
      } catch {
        if (!controller.signal.aborted) setFailed(true)
      }
    }
    void load()
    const timer = live ? window.setInterval(load, REFRESH_MS) : undefined
    document.addEventListener("visibilitychange", load)
    return () => {
      controller.abort()
      window.clearInterval(timer)
      document.removeEventListener("visibilitychange", load)
    }
  }, [range, live])

  // Never draw one range's points under another range's label while the new one loads.
  return { history: history?.range === range ? history : null, failed }
}
