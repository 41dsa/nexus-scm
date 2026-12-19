/**
 * 列表查询键。
 * 必须包含组织、权限修订、筛选、排序、快照与游标，避免撤权或切换组织后命中旧缓存。
 */
export interface ListQueryKeyParams {
  resource: string;
  orgId: string | null;
  permissionRevision: number;
  filters?: unknown;
  sort?: unknown;
  cursor?: string | null;
  snapshot?: string | null;
}

export type ListQueryKey = readonly [
  "list",
  string,
  string | null,
  number,
  unknown,
  unknown,
  string | null,
  string | null,
];

export function listQueryKey(params: ListQueryKeyParams): ListQueryKey {
  return [
    "list",
    params.resource,
    params.orgId,
    params.permissionRevision,
    params.filters ?? null,
    params.sort ?? null,
    params.cursor ?? null,
    params.snapshot ?? null,
  ];
}

export interface DetailQueryKeyParams {
  resource: string;
  id: string;
  orgId: string | null;
  permissionRevision: number;
  snapshot?: string | null;
}

export type DetailQueryKey = readonly [
  "detail",
  string,
  string,
  string | null,
  number,
  string | null,
];

export function detailQueryKey(params: DetailQueryKeyParams): DetailQueryKey {
  return [
    "detail",
    params.resource,
    params.id,
    params.orgId,
    params.permissionRevision,
    params.snapshot ?? null,
  ];
}

export function sessionQueryKey(orgId: string | null) {
  return ["session", orgId] as const;
}
