SPINNER_STYLE = """
.md-spinner{animation:md-rotate 1.4s linear infinite;}
.md-spinner circle{stroke:var(--ops-accent);stroke-dasharray:187;stroke-dashoffset:46.75;stroke-linecap:round;transform-origin:center;animation:md-dash 1.4s ease-in-out infinite;}
@keyframes md-rotate{100%{transform:rotate(360deg);}}
@keyframes md-dash{0%{stroke-dashoffset:187;}50%{stroke-dashoffset:46.75;transform:rotate(135deg);}100%{stroke-dashoffset:187;transform:rotate(450deg);}}
"""

ICON_SPINNER = '<svg class="status-icon md-spinner" viewBox="0 0 66 66"><circle fill="none" stroke-width="6" cx="33" cy="33" r="30"></circle></svg>'
