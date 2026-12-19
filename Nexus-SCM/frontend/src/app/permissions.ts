/** 前端授权判断，仅用于菜单与按钮显隐；服务端始终重新校验。 */

export function hasPermission(permissions: readonly string[], action: string): boolean {
  const denied = new Set<string>();
  const allowed = new Set<string>();
  for (const item of permissions) {
    if (item.startsWith("!")) {
      denied.add(item.slice(1));
    } else {
      allowed.add(item);
    }
  }
  if (denied.has("*.*") || denied.has(action)) {
    return false;
  }
  const [resource, verb] = action.split(".");
  for (const item of denied) {
    const [dResource, dVerb] = item.split(".");
    if (dResource === "*" && dVerb === verb) return false;
    if (dVerb === "*" && dResource === resource) return false;
  }
  if (allowed.has("*.*") || allowed.has(action)) return true;
  if (resource && verb) {
    if (allowed.has(`${resource}.*`)) return true;
    if (allowed.has(`*.${verb}`)) return true;
  }
  return false;
}

export function hasAnyPermission(
  permissions: readonly string[],
  actions: readonly string[],
): boolean {
  if (actions.length === 0) return true;
  return actions.some((action) => hasPermission(permissions, action));
}

export function visiblePageIds(
  permissions: readonly string[],
  pages: readonly { id: string; permissions: string[] }[],
): Set<string> {
  return new Set(
    pages
      .filter((page) => hasAnyPermission(permissions, page.permissions))
      .map((page) => page.id),
  );
}
