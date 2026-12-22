/** Creates a key that lets the server recognize a retry of the same request. */
export function createIdempotencyKey(): string {
  // randomUUID only exists in secure contexts (HTTPS or localhost).
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `key-${Date.now()}-${Math.random().toString(36).substring(2, 12)}`;
}
