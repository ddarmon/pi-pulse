/** Keep this narrow allowlist in sync with github_api_url in audit_egress.py.
 * No query strings, escapes or path traversal. Ambiguous pages use ordinary
 * guarded HTML retrieval. For blob links the first component is the ref.
 */
export function githubSource(url) {
  if (typeof url !== "string" || !url.startsWith("https://github.com/")) return null;
  const path = url.slice("https://github.com/".length).replace(/\/$/, "");
  const parts = path.split("/");
  if (parts.some(p => !/^[A-Za-z0-9_.-]+$/.test(p) || p === "." || p === "..")) return null;
  const [owner, repo, type, id, ...rest] = parts;
  if (!repo || !/^[a-zA-Z0-9-]+$/.test(owner)) return null;
  // Some two-component paths are GitHub navigation, not repositories.
  if (["topics", "orgs", "users", "sponsors", "features", "collections", "marketplace",
    "explore", "settings", "search", "advisories"].includes(owner.toLowerCase())) return null;
  const base = `https://api.github.com/repos/${owner}/${repo}`;
  if (!type) return { api: base + "/readme", file: true };
  if (["issues", "pull"].includes(type) && !rest.length && /^[1-9][0-9]*$/.test(id)) {
    return { api: `${base}/${type === "pull" ? "pulls" : "issues"}/${id}` };
  }
  if (type === "releases" && id === "tag" && rest.length === 1) {
    return { api: `${base}/releases/tags/${rest[0]}` };
  }
  if (type === "blob" && rest.length && id.length <= 508) {
    return { api: `${base}/contents/${rest.join("/")}?ref=${id}`, file: true };
  }
  return null;
}

export function githubText(body, source) {
  const data = JSON.parse(body.toString("utf8"));
  if (source.file) {
    if (data?.type !== "file" || data.encoding !== "base64" || typeof data.content !== "string") {
      throw new Error("missing file");
    }
    const bytes = Buffer.from(data.content, "base64");
    if (bytes.includes(0)) throw new Error("binary file");
    return new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  }
  if (typeof data?.body !== "string" || !data.body.trim()) throw new Error("missing body");
  return [data.title, data.name, data.tag_name, data.state, data.created_at,
    data.published_at, data.updated_at, data.merged_at, data.body]
    .filter(value => typeof value === "string" && value).join("\n");
}
