#!/bin/sh
# Revoke reviewer access after a directory review is approved/rejected.
#
#   sh scripts/revoke_review_access.sh          # dry-run (shows what would happen)
#   sh scripts/revoke_review_access.sh --yes    # execute on production
#
# Removes: reviewer API key (id 19, uid directory-reviewer), the Firebase demo
# account used by reviewers, and the tier rows that were created for them.
# Run only after OpenAI/Anthropic confirm the listing; reviewers lose access
# immediately, so do not run while a review is still open.
set -eu

HOST="${HOST:?Set HOST=deploy@your-server before running this script}"
KEY="${SSH_KEY:-$HOME/.ssh/sightline_prod}"
CONFIRM=0
[ "${1:-}" = "--yes" ] && CONFIRM=1

echo "=== reviewer access cleanup ==="
echo "target: $HOST"

if [ "$CONFIRM" -eq 0 ]; then
  echo "dry-run: would revoke API key id 19 (directory-reviewer), delete the"
  echo "Firebase user reviewer@sightlinehumanitarian.com and its tier rows."
  echo "re-run with --yes to execute."
  exit 0
fi

ssh -i "$KEY" -o BatchMode=yes "$HOST" '
set -eu
echo "-- revoking reviewer API key"
docker exec sightline python -c "
from mcp_server import api_keys, quota
api_keys.configure(\"/app/mcpdata/mcp_oauth.db\")
print(\"revoked:\", api_keys.revoke_key(\"directory-reviewer\", 19))
quota.configure(\"/app/mcpdata/mcp_events.db\")
print(\"tier cleared:\", quota.clear_user_tier(\"directory-reviewer\"))
"
echo "-- deleting Firebase demo account"
docker exec sightline python -c "
import firebase_admin
from firebase_admin import credentials, auth
cred = credentials.Certificate(\"/app/data/firebase-service-account.json\")
if not firebase_admin._apps:
    firebase_admin.initialize_app(cred)
user = auth.get_user_by_email(\"reviewer@sightlinehumanitarian.com\")
auth.delete_user(user.uid)
print(\"deleted uid:\", user.uid)
from mcp_server import quota as q
q.configure(\"/app/mcpdata/mcp_events.db\")
print(\"reviewer tier cleared:\", q.clear_user_tier(user.uid))
"
echo "-- done. Verify: no active tokens for directory-reviewer / reviewer uid."
'
