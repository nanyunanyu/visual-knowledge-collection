export type PastedLine = { line: number; raw: string; url: string };

const TRACKING = new Set(["gclid", "fbclid"]);

function canonicalKey(url: string) {
  const parsed = new URL(url);
  const host = parsed.hostname.replace(/\.$/, "").toLowerCase();
  const params = [...parsed.searchParams.entries()].filter(([key]) => {
    const name = key.toLowerCase();
    return !name.startsWith("utm_") && !TRACKING.has(name);
  });
  const query = new URLSearchParams(params).toString();
  return `${parsed.protocol}//${host}${parsed.pathname || "/"}${query ? `?${query}` : ""}`;
}

function isPublicHost(host: string) {
  const name = host.replace(/\.$/, "").toLowerCase();
  if (!name || name === "localhost" || name.endsWith(".localhost") || name.endsWith(".local")) return false;
  if (name.includes(":")) {
    return name !== "::1" && !name.startsWith("fe80:") && !name.startsWith("fc") && !name.startsWith("fd");
  }
  const parts = name.split(".").map(Number);
  if (parts.length === 4 && parts.every(part => Number.isInteger(part) && part >= 0 && part <= 255)) {
    const [a, b] = parts;
    return !(a === 0 || a === 10 || a === 127 || a >= 224 || (a === 169 && b === 254) ||
      (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168));
  }
  return name.includes(".");
}

function oneAddress(raw: string) {
  if (/\s/.test(raw) || raw.length > 4000 || (raw.match(/https?:\/\//gi) || []).length > 1) return "";
  const withScheme = /^https?:\/\//i.test(raw) ? raw : /^(?:[a-z0-9-]+\.)+[a-z]{2,}(?:[/?#][^\s]*)?$/i.test(raw) ? `https://${raw}` : "";
  if (!withScheme) return "";
  let parsed: URL;
  try { parsed = new URL(withScheme); } catch { return ""; }
  if (parsed.username || parsed.password || (parsed.protocol !== "http:" && parsed.protocol !== "https:")) return "";
  const standard = parsed.protocol === "https:" ? "443" : "80";
  if (parsed.port && parsed.port !== standard) return "";
  if (!isPublicHost(parsed.hostname)) return "";
  return canonicalKey(parsed.toString());
}

export function parsePastedUrls(text: string): PastedLine[] {
  const seen = new Set<string>();
  const parsed: PastedLine[] = [];
  text.split(/\r?\n/).forEach((original, index) => {
    const raw = original.trim();
    if (!raw) return;
    const url = oneAddress(raw);
    if (!url) {
      parsed.push({ line: index + 1, raw, url: "" });
      return;
    }
    const key = canonicalKey(url);
    if (seen.has(key)) return;
    seen.add(key);
    parsed.push({ line: index + 1, raw, url });
  });
  return parsed;
}
