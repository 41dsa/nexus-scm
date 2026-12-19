/** 本地演示组织名称映射；未知组织回退为短编号，不虚构名称。 */
const DEMO_ORG_LABELS: Record<string, string> = {
  "00000000-0000-0000-0000-000000000010": "集团总部",
  "00000000-0000-0000-0000-000000000011": "华东工厂",
  "00000000-0000-0000-0000-000000000012": "华北工厂",
  "00000000-0000-0000-0000-000000000013": "上海仓",
};

export function orgLabel(orgId: string): string {
  return DEMO_ORG_LABELS[orgId] ?? `组织 ${orgId.slice(0, 8)}`;
}
