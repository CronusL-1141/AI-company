/** A tool as a person reads it: an MCP tool by its own name, its server beside it. */
export function toolName(name: string): { name: string; server: string | null } {
  const mcp = /^mcp__(.+?)__(.+)$/.exec(name);
  return mcp ? { name: mcp[2], server: mcp[1] } : { name, server: null };
}
