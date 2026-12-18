(() => {
  const loginButton = document.getElementById('login-passkey');
  const addButton = document.getElementById('add-passkey');
  const unavailable = document.getElementById('passkey-browser-unavailable');
  const webAuthn = window.isSecureContext && window.PublicKeyCredential && navigator.credentials;
  const canCreatePasskey = webAuthn && typeof navigator.credentials.create === 'function';
  const canUsePasskey = webAuthn && typeof navigator.credentials.get === 'function';
  let nativeApi = null;
  let nativeApiChecked = false;

  function desktopApi(method) {
    const api = window.__OPS_DESKTOP_CLIENT__ && window.pywebview?.api;
    return api && typeof api[method] === 'function' ? api : null;
  }

  function updatePasskeyButtons() {
    if (loginButton) {
      const status = document.getElementById('login-error');
      const desktopOnly = status?.hasAttribute('data-desktop-passkey');
      const available = canUsePasskey || (!desktopOnly && nativeApi);
      loginButton.hidden = !available;
      if (!available && desktopOnly) {
        status.textContent = 'Passkeys are not supported on this client';
      }
    }
    if (addButton) {
      const available = canCreatePasskey || nativeApi;
      addButton.hidden = !available;
      if (unavailable) unavailable.hidden = Boolean(available);
    }
  }

  async function detectNativePasskeys() {
    const api = desktopApi('native_passkey');
    if (api && typeof api.native_passkeys_available === 'function' && !nativeApiChecked) {
      nativeApiChecked = true;
      try {
        if (await api.native_passkeys_available()) nativeApi = api;
      } catch (_error) {
      }
      updatePasskeyButtons();
    }
  }

  updatePasskeyButtons();
  detectNativePasskeys();
  window.addEventListener('pywebviewready', detectNativePasskeys);
  window.addEventListener('ops-desktop-ready', detectNativePasskeys);

  async function nativeCredential(operation, options) {
    const result = await nativeApi.native_passkey(operation, options);
    if (!result?.credential) throw new Error(result?.error || 'The authenticator did not return a passkey.');
    return JSON.stringify(result.credential);
  }

  function decode(value) {
    const base64 = value.replace(/-/g, '+').replace(/_/g, '/');
    return Uint8Array.from(atob(base64), character => character.charCodeAt(0));
  }

  function encode(buffer) {
    const binary = Array.from(new Uint8Array(buffer), byte => String.fromCharCode(byte)).join('');
    return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  }

  function browserOptions(options, registration) {
    const parse = registration
      ? PublicKeyCredential.parseCreationOptionsFromJSON
      : PublicKeyCredential.parseRequestOptionsFromJSON;
    if (typeof parse === 'function') return parse.call(PublicKeyCredential, options);

    const decoded = { ...options, challenge: decode(options.challenge) };
    const descriptors = registration ? 'excludeCredentials' : 'allowCredentials';
    if (options[descriptors]) {
      decoded[descriptors] = options[descriptors].map(entry => ({ ...entry, id: decode(entry.id) }));
    }
    if (registration) decoded.user = { ...options.user, id: decode(options.user.id) };
    return decoded;
  }

  function credentialJSON(credential, registration) {
    if (!credential) throw new Error('The browser did not return a passkey.');
    if (typeof credential.toJSON === 'function') return JSON.stringify(credential.toJSON());

    const response = credential.response;
    const fields = { clientDataJSON: encode(response.clientDataJSON) };
    if (registration) {
      fields.attestationObject = encode(response.attestationObject);
    } else {
      fields.authenticatorData = encode(response.authenticatorData);
      fields.signature = encode(response.signature);
      fields.userHandle = response.userHandle ? encode(response.userHandle) : null;
    }
    return JSON.stringify({
      id: credential.id,
      rawId: encode(credential.rawId),
      type: credential.type,
      response: fields,
    });
  }

  async function post(url, fields, headers) {
    const response = await fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers,
      body: new URLSearchParams(fields),
    });
    if (response.status === 429) throw new Error('Too many attempts. Please wait and try again.');
    const result = await response.json().catch(() => null);
    if (!response.ok || !result?.success) {
      throw new Error(result?.message || 'The passkey request failed. Try again.');
    }
    return result;
  }

  function errorMessage(error) {
    if (error.name === 'NotAllowedError' || error.name === 'AbortError') {
      return 'The passkey request was canceled or timed out. Try again.';
    }
    if (error.name === 'InvalidStateError') return 'This passkey is already registered.';
    return error.message || 'The passkey request failed. Try again.';
  }

  function refreshPage(url) {
    const target = new URL(url, location.href);
    if (target.pathname === location.pathname && target.search === location.search) {
      history.replaceState(history.state, '', target);
      location.reload();
    } else {
      location.assign(target);
    }
  }

  if (loginButton) {
    const passwordButton = document.getElementById('login-button');
    loginButton.addEventListener('click', async () => {
      if (passwordButton?.classList.contains('loading')) return;
      const status = document.getElementById('login-error');
      const useNative = nativeApi && !status.hasAttribute('data-desktop-passkey');
      if (!useNative && !canUsePasskey) return;
      const url = new URL(location.href);
      const headers = {};
      if (window.__OPS_DESKTOP_CLIENT__) headers['X-OPS-Desktop-Client'] = '1';
      status.textContent = '';
      loginButton.disabled = true;
      if (passwordButton) passwordButton.disabled = true;
      let sentCaptcha = false;
      try {
        const captcha = captchaPayload();
        sentCaptcha = true;
        const { options } = await post(url, { ...captcha, passkey_action: 'start' }, headers);
        const credential = useNative
          ? await nativeCredential('get', options)
          : credentialJSON(await navigator.credentials.get({ publicKey: browserOptions(options, false) }), false);
        const result = await post(url, { passkey_action: 'finish', credential }, headers);
        if (result.maintenance_popup) {
          openMaintenancePopup(result.maintenance || {});
        } else {
          location.assign(result.redirect || '/dashboard');
        }
      } catch (error) {
        status.textContent = errorMessage(error);
        if (sentCaptcha) resetCaptcha();
      } finally {
        loginButton.disabled = false;
        if (passwordButton) passwordButton.disabled = false;
      }
    });
  }

  const backdrop = document.createElement('div');
  backdrop.className = 'passkey-dialog-backdrop';
  const returnFocus = new WeakMap();

  function openDialog(dialog) {
    if (typeof dialog.showModal === 'function' && typeof dialog.close === 'function') {
      dialog.showModal();
      return;
    }
    returnFocus.set(dialog, document.activeElement);
    dialog.classList.add('passkey-dialog-fallback');
    dialog.setAttribute('open', '');
    document.body.append(backdrop);
    dialog.querySelector('[autofocus]').focus();
  }

  function closeDialog(dialog) {
    if (!dialog.classList.contains('passkey-dialog-fallback')) {
      dialog.close();
      return;
    }
    dialog.removeAttribute('open');
    backdrop.remove();
    returnFocus.get(dialog)?.focus();
    dialog.dispatchEvent(new Event('close'));
  }

  function setBusy(form, pending) {
    form.querySelectorAll('button').forEach(button => { button.disabled = pending; });
  }

  function bindDialog(dialog) {
    const submit = dialog.querySelector('[type="submit"]');
    dialog.querySelector('[type="button"]').addEventListener('click', () => closeDialog(dialog));
    dialog.addEventListener('cancel', event => {
      if (submit.disabled) event.preventDefault();
    });
    dialog.addEventListener('keydown', event => {
      if (!dialog.classList.contains('passkey-dialog-fallback')) return;
      if (event.key === 'Escape' && !submit.disabled) {
        event.preventDefault();
        closeDialog(dialog);
      }
      if (event.key === 'Tab') {
        const stops = dialog.querySelectorAll('input:not([type="hidden"]):not(:disabled), button:not(:disabled)');
        const first = stops[0];
        const last = stops[stops.length - 1];
        if (document.activeElement === (event.shiftKey ? first : last)) {
          event.preventDefault();
          (event.shiftKey ? last : first).focus();
        }
      }
    });
  }

  const deleteDialog = document.getElementById('delete-passkey-dialog');
  if (deleteDialog && window.isSecureContext) {
    const form = deleteDialog.querySelector('form');
    const status = form.querySelector('[role="status"]');
    const submit = form.querySelector('[type="submit"]');
    const password = form.elements.password;
    bindDialog(deleteDialog);
    deleteDialog.addEventListener('close', () => { password.value = ''; });
    for (const button of document.querySelectorAll('[data-passkey-delete]')) {
      button.hidden = false;
      button.addEventListener('click', () => {
        form.elements.credential_id.value = button.dataset.passkeyDelete;
        form.elements.rp_id.value = button.dataset.rpId;
        deleteDialog.querySelector('.passkey-delete-label').textContent = button.dataset.label;
        status.textContent = '';
        openDialog(deleteDialog);
      });
    }
    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (submit.disabled) return;
      setBusy(form, true);
      status.textContent = '';
      const fields = new FormData(form);
      fields.set('action', form.dataset.action);
      password.value = '';
      try {
        await post(form.action, fields);
        refreshPage(form.dataset.returnUrl);
      } catch (error) {
        status.textContent = errorMessage(error);
        password.focus();
      } finally {
        setBusy(form, false);
      }
    });
  }

  if (addButton) {
    const passwordDialog = document.getElementById('passkey-password-dialog');
    const setupDialog = document.getElementById('add-passkey-dialog');
    if (!passwordDialog || !setupDialog) return;
    const passwordForm = passwordDialog.querySelector('form');
    const setupForm = setupDialog.querySelector('form');
    const password = passwordForm.elements.password;
    const passwordStatus = passwordForm.querySelector('[role="status"]');
    const setupStatus = setupForm.querySelector('[role="status"]');
    const passwordSubmit = passwordForm.querySelector('[type="submit"]');
    const setupSubmit = setupForm.querySelector('[type="submit"]');
    let options;

    bindDialog(passwordDialog);
    bindDialog(setupDialog);
    passwordDialog.addEventListener('close', () => { password.value = ''; });
    setupDialog.addEventListener('close', () => { options = null; });

    function confirmPassword() {
      passwordStatus.textContent = '';
      openDialog(passwordDialog);
    }

    addButton.addEventListener('click', () => {
      if (!nativeApi && !canCreatePasskey) return;
      setupForm.reset();
      confirmPassword();
    });

    passwordForm.addEventListener('submit', async event => {
      event.preventDefault();
      if (passwordSubmit.disabled) return;
      setBusy(passwordForm, true);
      passwordStatus.textContent = '';
      const value = password.value;
      password.value = '';
      try {
        const result = await post(passwordForm.action, { action: 'start', password: value });
        options = result.options;
        closeDialog(passwordDialog);
        setupStatus.textContent = '';
        setupSubmit.textContent = 'Create Passkey';
        openDialog(setupDialog);
      } catch (error) {
        passwordStatus.textContent = errorMessage(error);
        password.focus();
      } finally {
        setBusy(passwordForm, false);
      }
    });

    setupForm.addEventListener('submit', async event => {
      event.preventDefault();
      if (setupSubmit.disabled) return;
      if (!options) {
        closeDialog(setupDialog);
        confirmPassword();
        return;
      }
      setBusy(setupForm, true);
      setupStatus.textContent = '';
      try {
        const label = setupForm.elements.label.value;
        const credential = nativeApi
          ? await nativeCredential('create', options)
          : credentialJSON(await navigator.credentials.create({ publicKey: browserOptions(options, true) }), true);
        options = null;
        await post(setupForm.action, { action: 'finish', label, credential });
        refreshPage('/user/settings?tab=general#passkeys');
      } catch (error) {
        setupStatus.textContent = errorMessage(error);
        if (!options) setupSubmit.textContent = 'Confirm Password Again';
      } finally {
        setBusy(setupForm, false);
      }
    });
  }
})();
