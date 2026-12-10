"""HTTP adapter separating optional read clients from dashboard owner actions."""

import json
import secrets
from urllib.parse import urlparse

OWNER_READS = {
    '/settings/api-budgets': '/api/v1/budgets',
    '/settings/api-cost-discounts': '/api/v1/cost-discounts',
    '/settings/api-cost-discounts/resolve': '/api/v1/cost-discounts/resolve',
}
OWNER_WRITES = {
    '/settings/api-cost-discounts': '/api/v1/cost-discounts',
    '/settings/api-budgets': '/api/v1/budgets',
    '/settings/api-token/rotate': '/api/v1/api-token/rotate',
}


class ApiHttpMixin:
    def _local_api_allowed(self, *, bearer_only=False):
        """Protect owner management independently of optional read-client credentials.

        Exact Host/Origin plus owner bearer, or owner session/action token, are
        required. The dedicated API read token is never accepted here.
        """
        if not self._host_allowed():
            return False
        origin = self.headers.get("Origin") or ""
        if origin and (urlparse(origin).hostname or "") not in ("localhost", "127.0.0.1", "::1"):
            self._json({"ok": False, "error": "Forbidden."}, 403)
            return False
        authorization = self.headers.get("Authorization") or ""
        scheme, _, credential = authorization.partition(" ")
        action_token = self.headers.get("X-Token-Meter-Action") or ""
        if scheme.lower() == "bearer" and self._api_app.api_token_matches(credential.strip()):
            return True
        if (not bearer_only and action_token and secrets.compare_digest(
                action_token.encode("utf-8", "replace"), self._api_app._ACTION_TOKEN.encode("ascii"))
                and self._authenticated()):
            return True
        self._json({"ok": False, "error": "Unauthorized."}, 401)
        return False


    def _api_post(self, req_path, *, owner=False):
        if not owner:
            self._api_app._local_read_service.refresh()
            if not self._api_app._local_read_service.config['enabled']:
                self._json(self._api_app._read_api.error_body('resource_not_found'), 404)
                return
        if not self._local_api_allowed():
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length > 8192:
            self._json({"ok": False, "error": "Request too large."}, 413)
            return
        if req_path == "/api/v1/api-token/rotate":
            if length > 0:
                self.rfile.read(length)
            # A dashboard tab that rotates the token stays signed in; every other browser is signed out.
            renew_session = self._api_app._local_auth.session_cookie_matches(
                self.headers.get("Cookie") or "", self._server_port(), self._api_app._read_api_token())
            try:
                self._api_app.rotate_api_token()
            except OSError:
                self._json({"ok": False, "error": "Token Meter could not rotate the API token."}, 500)
                return
            token = self._api_app._read_api_token() if renew_session else None
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store, max-age=0")
            if token:
                self.send_header("Set-Cookie", self._api_app._local_auth.set_cookie_header(self._server_port(), token))
            self.end_headers()
            self.wfile.write(body)
            return
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            self._json({"ok": False, "error": "JSON request required."}, 415)
            return
        if length <= 0:
            self._json({"ok": False, "error": "Invalid request size."}, 400)
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            self._json({"ok": False, "error": "Invalid JSON."}, 400)
            return
        if req_path == "/api/v1/budgets":
            body, status = self._api_app.budget_api_write(payload)
            self._json(body, status)
            return
        body, status = self._api_app.cost_discount_write(
            payload, "api",
            self._api_app._discounts.normalize_client_name(self.headers.get("X-Token-Meter-Client"), "api"),
        )
        self._json(body, status)


    def _api_get(self, parsed, *, owner=False):
        if owner:
            if self._local_api_allowed():
                self._send_api_result(self._api_get_response(parsed))
            return
        if not self._api_origin_allowed():
            return
        authorization = self.headers.get('Authorization') or ''
        scheme, _, token = authorization.partition(' ')
        try:
            with self._api_app._local_read_service.access(token.strip() if scheme.lower() == 'bearer' else ''):
                name = self._api_app._read_api.resource(parsed.path)
                query = self._api_app._read_api._query(name, parsed.query) if name else {}
                if query.get('profile') == 'local_labels' and not self._api_app._local_read_service.config['labels']['allow_local_labels']:
                    raise self._api_app._read_api.ApiError(403, 'profile_not_allowed')
                response = self._api_get_response(parsed)
            self._send_api_result(response)
        except self._api_app._read_api.ApiError as error:
            self._json(self._api_app._read_api.error_body(error.code), error.status)

    def _api_origin_allowed(self):
        origin = self.headers.get('Origin') or ''
        if origin and (urlparse(origin).hostname or '') not in ('localhost', '127.0.0.1', '::1'):
            self._json({'ok': False, 'error': 'Forbidden.'}, 403)
            return False
        return True

    def _api_get_response(self, parsed):
        read_resource = self._api_app._read_api.resource(parsed.path)
        legacy_query = {}
        if not read_resource:
            try:
                legacy_query = self._api_app._read_api.validate_operation_query("GET", parsed.path, parsed.query)
            except self._api_app._read_api.ApiError as error:
                return _json_result(self._api_app._read_api.error_body(error.code), error.status)
        if read_resource:
            status, body, headers = self._api_app._local_read_api.response(
                parsed.path, parsed.query, self.headers.get("If-None-Match", ""),
            )
            return status, body, headers
        if parsed.path == "/api/v1/budgets":
            body, status = self._api_app.budget_api_state()
            return _json_result(body, status)
        if parsed.path == "/api/v1/cost-discounts":
            payload = self._api_app.cost_discount_settings()
            payload.update(ok=True, pricing_revision=self._api_app.served_pricing_revision(),
                           recalculating=self._api_app.pricing_recalculation_running())
            return _json_result(payload)
        result = self._api_app.resolve_cost_discount(
            legacy_query.get("price_list", "")[:20],
            legacy_query.get("channel", "")[:20],
            legacy_query.get("at"),
        )
        if not result.get("ok"):
            return _json_result(result, 400)
        rule = result.get("rule")
        return _json_result({
            "ok": True, "price_list": result["price_list"], "channel": result["channel"],
            "at": result["at"], "at_iso": result["at_iso"], "percent": result["percent"],
            "rule_id": rule["id"] if rule else None, "revision": result["revision"],
        })


    def _send_api_result(self, response):
        status, body, headers = response
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        if status != 304:
            self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', headers.get('Cache-Control', 'private, no-cache'))
        for key, value in headers.items():
            if key != 'Cache-Control':
                self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)


def _json_result(payload, status=200):
    return status, json.dumps(payload).encode(), {'Cache-Control': 'no-store, max-age=0'}
