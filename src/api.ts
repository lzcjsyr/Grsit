import { invoke, isTauri } from "@tauri-apps/api/core";
let origin = "",
  token = "",
  hostPid = 0,
  connecting: Promise<void> | null = null;
export function connect(): Promise<void> {
  if (!isTauri() || origin) return Promise.resolve();
  if (!connecting) {
    connecting = invoke<{ port: number; token: string; host_pid: number }>("bootstrap")
      .then((data) => {
        origin = `http://127.0.0.1:${data.port}`;
        token = data.token;
        hostPid = data.host_pid;
      })
      .finally(() => {
        connecting = null;
      });
  }
  return connecting;
}
export class ProjectConflict extends Error {}

export async function api<T>(path: string, body?: unknown): Promise<T> {
  await connect();
  if (path.endsWith("/agent") && hostPid && body && typeof body === "object" && !(body instanceof Blob))
    body = { ...body, host_pid: hostPid };
  const file = body instanceof Blob ? body : undefined;
  const response = await fetch(`${origin}/api${path}`, {
    method: body === undefined ? "GET" : "POST",
    headers: {
      "Content-Type": file ? "application/octet-stream" : "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: file ?? (body === undefined ? undefined : JSON.stringify(body)),
  });
  const text = await response.text();
  let result: unknown;
  try {
    result = JSON.parse(text);
  } catch {
    if (response.status === 404 && path.startsWith("/discovery/"))
      throw new Error("Finish running jobs, then restart the Grist service to use the new features.");
    throw new Error("The project service could not be reached.");
  }
  if (response.status === 404 && path.startsWith("/discovery/"))
    throw new Error("Finish running jobs, then restart the Grist service to use the new features.");
  if (!response.ok) {
    const error = result && typeof result === "object" && "error" in result && typeof result.error === "string" ? result.error : "";
    const message = error || "The project service could not complete this action.";
    throw response.status === 409 ? new ProjectConflict(message) : new Error(message);
  }
  return result as T;
}
export function projectRoute(id: string) {
  return `/projects/${encodeURIComponent(id)}`;
}
export function catalogMedia(id: string) {
  const key = token ? `?token=${encodeURIComponent(token)}` : "";
  return `${origin}/api/media/catalog/${encodeURIComponent(id)}${key}`;
}
export function catalogPoster(id: string, online = false) {
  const params = new URLSearchParams({online: online ? "1" : "0"});
  if (token) params.set("token",token);
  return `${origin}/api/media/poster/${encodeURIComponent(id)}?${params}`;
}
export function media(id: string, path: string, version = 0) {
  return `${origin}/api/media?project=${encodeURIComponent(id)}&path=${encodeURIComponent(path)}&token=${encodeURIComponent(token)}&v=${version}`;
}
/** A background music track, bundled or added by the user, for the in-app preview. */
export function musicUrl(name: string) {
  return `${origin}/api/music?name=${encodeURIComponent(name)}&token=${encodeURIComponent(token)}`;
}
