/** Calls to the dashboard's password-protected change endpoints (relative, for HA Ingress). */

export interface AdminState {
  configured: boolean
  authenticated: boolean
}

export interface AiPortSuggestion {
  advertiseIp: string | null
}

async function call<T>(path: string, method = "GET", body?: unknown): Promise<T> {
  const res = await fetch(path, {
    method,
    cache: "no-store",
    credentials: "same-origin",
    // The server rejects changes without this header, which a cross-site page can't send.
    headers: { "X-Keystone-Request": "1", ...(body === undefined ? {} : { "Content-Type": "application/json" }) },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  const text = await res.text()
  let data: unknown = null
  try {
    data = text ? JSON.parse(text) : null
  } catch {
    // Plain-text error bodies (aiohttp's HTTP exceptions) fall through to `text`.
  }
  if (!res.ok) {
    const message = data && typeof data === "object" && "error" in data ? String(data.error) : text
    throw new Error(message || `HTTP ${res.status}`)
  }
  return data as T
}

export const adminApi = {
  state: () => call<AdminState>("api/admin"),
  setPassword: (password: string) => call<AdminState>("api/admin/setup", "POST", { password }),
  login: (password: string) => call<AdminState>("api/admin/login", "POST", { password }),
  logout: () => call<AdminState>("api/admin/logout", "POST"),
  suggestAiPort: () => call<AiPortSuggestion>("api/aiports/suggest"),
  addAiPort: (hostname: string, advertiseIp: string) =>
    call<{ hostname: string; advertiseIp: string; mac: string }>("api/aiports", "POST", { hostname, advertiseIp }),
  removeAiPort: (hostname: string) => call<{ removed: string }>(`api/aiports/${encodeURIComponent(hostname)}`, "DELETE"),
}
