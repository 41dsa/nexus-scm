"""生成本地模拟访问令牌。

只用于本地开发与演示（NEXUS_OIDC_DEV_MODE=true）。
真实环境由企业身份提供方签发令牌，不使用本脚本。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from app.core.identity import MockIdentityProvider  # noqa: E402
from app.modules.gov import seed as demo  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("account", choices=sorted(demo.ACCOUNTS_BY_KEY), help="演示账号")
    parser.add_argument("--expires-in", type=int, default=3600, help="有效期秒数")
    args = parser.parse_args()

    account = demo.ACCOUNTS_BY_KEY[args.account]
    token = MockIdentityProvider().issue(
        tenant_id=demo.TENANT_ID,
        person_id=account.person_id,
        identity_key=account.identity_key,
        org_ids=[account.org_id],
        expires_in=args.expires_in,
    )
    print(f"# 账号={account.display_name} org_id={account.org_id}")
    print(token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
