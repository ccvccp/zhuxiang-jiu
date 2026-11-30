import importlib.util
from pathlib import Path

from .rbac import AuthorizationDenied, Principal


# Load the existing admin route itself without executing routes/__init__.py,
# which eagerly imports unrelated payment and optional integrations.
_route_path = Path(__file__).resolve().parents[1] / "routes" / "admin_routes.py"
_spec = importlib.util.spec_from_file_location("_agent_control_admin_routes", _route_path)
_admin_routes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_admin_routes)
_require_admin = _admin_routes._require_admin


async def require_principal(x_admin_token: str | None) -> Principal:
    """Build a control-plane principal only from a fully verified admin session."""
    session = await _require_admin(None, x_admin_token)
    if not x_admin_token or session is None:
        raise AuthorizationDenied("a verified administrator session is required")
    if session.get("pendingTwoFactor") or session.get("mustChangePassword"):
        raise AuthorizationDenied("the administrator session is not fully verified")
    if session.get("serviceAccount") or session.get("service_account"):
        raise AuthorizationDenied("service accounts cannot interactively log in")
    try:
        user_id = session["userId"]
        username = session["username"]
    except (KeyError, TypeError) as exc:
        raise AuthorizationDenied("administrator identity is missing") from exc
    if type(user_id) is not int or user_id <= 0 or not isinstance(username, str) \
            or not username:
        raise AuthorizationDenied("administrator identity is invalid")
    return Principal(user_id, username, x_admin_token)
