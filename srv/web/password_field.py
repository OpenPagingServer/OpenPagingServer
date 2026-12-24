import secrets
import string
from html import escape


GENERATED_PASSWORD_LENGTH = 32
GENERATED_PASSWORD_SYMBOLS = "!@#$%^&*()-_=+[]{}:,.?/|"

STYLE = """
.password-inline-wrap{position:relative;display:flex;align-items:center;width:100%;overflow:hidden;border:1px solid #CCC;border-radius:4px;background:#FFF;box-sizing:border-box;}
.password-inline-wrap:focus-within{border-color:var(--ops-accent);}
.password-inline-wrap input{width:100%;padding-right:52px;flex:1 1 auto;border:none !important;border-radius:0;background:transparent !important;box-shadow:none;}
.password-blurred{color:transparent !important;text-shadow:0 0 24px rgba(60,64,67,1),0 0 18px rgba(60,64,67,1),0 0 12px rgba(60,64,67,0.98),0 0 8px rgba(60,64,67,0.98);caret-color:#202124;filter:blur(10px);-webkit-filter:blur(10px);letter-spacing:0.18em;font-weight:600;}
.password-peek-button{position:absolute;right:8px;top:50%;transform:translateY(-50%);width:32px;height:32px;border:none;background:transparent;color:#5F6368;border-radius:50%;display:inline-flex;align-items:center;justify-content:center;cursor:pointer;padding:0;}
.password-peek-button:hover{background:#F1F3F4;color:#3C4043;}
.password-peek-button:focus-visible{outline:2px solid #C7C9CC;outline-offset:2px;}
.password-peek-button .icon-hide{display:none;}
.password-peek-button.revealed .icon-show{display:none;}
.password-peek-button.revealed .icon-hide{display:inline-block;}
@media(prefers-color-scheme:dark){
.password-blurred{color:transparent !important;text-shadow:0 0 24px rgba(232,234,237,1),0 0 18px rgba(232,234,237,1),0 0 12px rgba(232,234,237,0.98),0 0 8px rgba(232,234,237,0.98);caret-color:#E0E0E0;filter:blur(10px);-webkit-filter:blur(10px);}
.password-inline-wrap{border-color:#444;background:#121212;}
.password-inline-wrap:focus-within{border-color:var(--ops-accent);}
.password-inline-wrap input{color:#E0E0E0;}
.password-peek-button{color:#E0E0E0;}
.password-peek-button:hover{background:#303030;color:#FFF;}
}
"""

SCRIPT = """
function setPasswordPeekState(button, input, revealed) {
  if (!button || !input) return;
  const mode = button.getAttribute('data-peek-mode') || 'mask';
  if (mode === 'blur') {
    input.type = 'text';
    input.classList.toggle('password-blurred', !revealed);
  } else {
    input.type = revealed ? 'text' : 'password';
  }
  button.classList.toggle('revealed', revealed);
  button.setAttribute('aria-pressed', revealed ? 'true' : 'false');
}
function bindPasswordPeek(buttonId, inputId) {
  const button = document.getElementById(buttonId);
  const input = document.getElementById(inputId);
  if (!button || !input) return;
  const reveal = function(event) {
    if (event) event.preventDefault();
    setPasswordPeekState(button, input, true);
  };
  const hide = function() {
    setPasswordPeekState(button, input, false);
  };
  button.addEventListener('pointerdown', reveal);
  button.addEventListener('pointerup', hide);
  button.addEventListener('pointerleave', hide);
  button.addEventListener('pointercancel', hide);
  button.addEventListener('blur', hide);
  button.addEventListener('keydown', function(event) {
    if (event.key === ' ' || event.key === 'Enter') {
      reveal(event);
    }
  });
  button.addEventListener('keyup', hide);
  button.addEventListener('contextmenu', function(event) {
    event.preventDefault();
  });
  if (input.form) {
    input.form.addEventListener('submit', hide);
  }
  setPasswordPeekState(button, input, false);
}
"""


def create_generated_password(length=GENERATED_PASSWORD_LENGTH):
    length = max(4, int(length or GENERATED_PASSWORD_LENGTH))
    alphabet = string.ascii_lowercase + string.ascii_uppercase + string.digits + GENERATED_PASSWORD_SYMBOLS
    required_sets = [
        string.ascii_lowercase,
        string.ascii_uppercase,
        string.digits,
        GENERATED_PASSWORD_SYMBOLS,
    ]
    characters = [secrets.choice(pool) for pool in required_sets]
    while len(characters) < length:
        characters.append(secrets.choice(alphabet))
    shuffled = []
    while characters:
        shuffled.append(characters.pop(secrets.randbelow(len(characters))))
    return "".join(shuffled)


def control(value, *, readonly=False):
    attributes = " readonly" if readonly else " required"
    return f"""<div class="password-inline-wrap">
    <input id="password" name="password" type="text" class="password-blurred" value="{escape(value)}" autocomplete="new-password"{attributes}>
    <button class="password-peek-button" type="button" id="toggleCreatePasswordButton" data-peek-mode="blur" aria-label="Press and hold to reveal password" title="Press and hold to reveal password">
        <i class="fa-solid fa-eye icon-show" aria-hidden="true"></i>
        <i class="fa-solid fa-eye-slash icon-hide" aria-hidden="true"></i>
    </button>
</div>"""


def standalone(value, *, readonly=False):
    return f"""<style>{STYLE}</style>
{control(value, readonly=readonly)}
<script>{SCRIPT}
bindPasswordPeek('toggleCreatePasswordButton', 'password');
</script>"""
