
from srv.web.app import *
from srv.web.endpoint_frames import endpoint_frame_response

def handle_request():
    user = require_admin()
    if not isinstance(user, dict):
        return user
    module = request.args.get("module", "")
    action = request.args.get("action", "")
    endpoint_id = request.args.get("id", "")
    mod = load_endpoint_web(module)
    return mod.render_action(action, endpoint_id, request, db, endpoint_frame_response, user)
