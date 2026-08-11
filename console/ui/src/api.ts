// API 客户端：读端点零副作用；写端点带 X-EMH-Write-Token + Origin 自动携带。

const TOKEN_KEY = "emh_write_token";

export function getToken(): string {
  return localStorage.getItem(TOKEN_KEY) || "";
}

export function setToken(token: string): void {
  localStorage.setItem(TOKEN_KEY, token.trim());
}

export function clearToken(): void {
  localStorage.removeItem(TOKEN_KEY);
}

export class ApiError extends Error {
  status: number;
  detail: unknown;
  stale?: boolean;

  constructor(status: number, detail: unknown, stale?: boolean) {
    super(typeof detail === "string" ? detail : JSON.stringify(detail));
    this.status = status;
    this.detail = detail;
    this.stale = stale;
  }
}

async function handle<T>(res: Response): Promise<T> {
  if (!res.ok) {
    let detail: unknown = res.statusText;
    try {
      const body = await res.json();
      detail = body?.detail ?? body;
    } catch {
      /* 非 JSON 错误体 */
    }
    const stale = res.headers.get("X-EMH-Stale") === "1";
    throw new ApiError(res.status, detail, stale);
  }
  return (await res.json()) as T;
}

export function get<T>(path: string): Promise<T> {
  return fetch(path, { headers: { Accept: "application/json" } }).then(handle<T>);
}

export function post<T>(path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    "Content-Type": "application/json",
    "X-EMH-Write-Token": getToken(),
  };
  return fetch(path, {
    method: "POST",
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  }).then(handle<T>);
}
