from srv.web.app import *
from srv.web.endpoint_frames import endpoint_frame_response


def handle_request():
    user = require_admin()
    if not isinstance(user, dict):
        return user
    module = request.args.get("module", "")
    mod = load_endpoint_web(module)
    renderer = getattr(mod, "render_settings", None)
    if renderer is None:
        return endpoint_frame_response("Module Settings", "<p>No module settings.</p>", user=user)
    return renderer(request, db, endpoint_frame_response, user)
