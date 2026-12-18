"""Identity settings for self-registration and group assignment."""

import hmac
import json
import secrets

from srv.web import app as web
from srv import plugins
from srv.web import registration, user_permission_controls as permission_controls


def csrf_valid(form):
    expected = web.session.get("registration_settings_csrf", "")
    provided = form.get("registration_settings_csrf", "")
    return bool(expected and hmac.compare_digest(expected.encode(), provided.encode()))


def normalize(form, config, valid_ids):
    enabled = form.get("registration_enabled") == "1"
    previous = registration.policy(config)
    if not enabled:
        return registration.encode_policy({**previous, "enabled": False})
    if not previous["enabled"] and (error := registration.availability_error(config)):
        raise ValueError(error)
    try:
        access = json.loads(form["registration_access"])
        questions = json.loads(form["registration_questions"])
    except (KeyError, ValueError):
        raise ValueError("Reload Identity Settings and try again.") from None
    if not isinstance(access, dict):
        raise ValueError("Enter valid default registration permissions.")
    role = _role(access.get("role", form.get("registration_role", registration.account_role(previous))))
    access_entries = [access]
    if isinstance(questions, list):
        for question in questions:
            if isinstance(question, dict) and isinstance(question.get("answers"), list):
                access_entries.extend(answer for answer in question["answers"] if isinstance(answer, dict))
    active_plugin_keys = set()
    if any(entry.get("plugin_permissions") for entry in access_entries):
        active_plugin_keys = {
            key for package in plugins.user_permission_packages()
            for key, _label in permission_controls.plugin_choices(package)
        }
    default = _access(access, valid_ids, active_plugin_keys, role=role)
    normalized_questions = _questions(questions, valid_ids, active_plugin_keys)
    restricted_emails = registration.normalize_rules(
        form.get("registration_restricted_emails", "\n".join(previous.get("restricted_emails", [])))
    )
    domain_input = form.get("registration_default_domain", previous.get("default_domain", "")).strip()
    default_domain = registration.domain_name(domain_input.removeprefix("@"))
    if domain_input and not default_domain:
        raise ValueError("Enter a valid default email domain.")
    if default_domain and not registration.default_domain_allowed(restricted_emails, default_domain):
        raise ValueError("The default domain must be allowed by the restricted email addresses.")
    encoded = registration.encode_policy({
        "enabled": enabled,
        "role": role,
        **default,
        "questions": normalized_questions,
        **({"restricted_emails": restricted_emails} if restricted_emails else {}),
        **({"default_domain": default_domain} if default_domain else {}),
    })
    if len(encoded.encode()) > 48000:
        raise ValueError("Shorten the registration questions or group lists.")
    return encoded


def _role(value):
    if not isinstance(value, str) or value not in dict(permission_controls.REGISTRATION_ROLES):
        raise ValueError("Select Receiver or User for registration roles.")
    return value


def _access(value, valid_ids, plugin_keys, *, role):
    permissions = web.serialize_permission_tokens(value.get("permissions")) if role == "user" else ""
    scopes = value.get("scopes", {}) if role == "user" else {}
    if not isinstance(scopes, dict):
        raise ValueError("Enter valid registration restrictions.")
    return {
        "permissions": permissions.split(",") if permissions else [],
        "plugin_permissions": sorted(plugin_keys.intersection(plugins.normalize_ldap_permission_keys(value.get("plugin_permissions")))),
        "groups": web.normalize_role_mapping_ids(value.get("groups"), valid_ids["groups"]),
        "scopes": {
            key: web.normalize_role_mapping_ids(scopes[key], valid_ids[key])
            for key in registration.SCOPE_LABELS if key in scopes
        },
    }


def _questions(questions, valid_ids, plugin_keys):
    if not isinstance(questions, list) or len(questions) > registration.MAX_QUESTIONS:
        raise ValueError(f"Add up to {registration.MAX_QUESTIONS} registration questions.")
    cleaned = []
    for question in questions:
        if not isinstance(question, dict):
            raise ValueError("Enter valid registration questions.")
        label = _label(question.get("label"))
        kind = question.get("type", "choice")
        if kind not in ("text", "choice", "checkboxes"):
            raise ValueError("Select a valid registration question type.")
        answers = question.get("answers")
        minimum = 0 if kind == "text" else 1
        if not isinstance(answers, list) or not minimum <= len(answers) <= registration.MAX_ANSWERS:
            raise ValueError(f"Add between {minimum} and {registration.MAX_ANSWERS} answers to the question.")
        options = []
        seen = set()
        for answer in answers:
            if not isinstance(answer, dict):
                raise ValueError("Enter valid registration answers.")
            name = _label(answer.get("label"))
            if name.casefold() in seen:
                raise ValueError("Use distinct answer labels for each question.")
            seen.add(name.casefold())
            role = _role(answer.get("role", registration.account_role(answer)))
            access = _access(answer, valid_ids, plugin_keys, role=role)
            options.append({"label": name, "role": role, **access})
        entry = {"label": label, "answers": options}
        if kind != "choice":
            entry["type"] = kind
        if question.get("required") is True:
            entry["required"] = True
        restricted_domains = registration.normalize_rules(question.get("restricted_domains", ""), domain_only=True)
        if restricted_domains:
            entry["restricted_domains"] = restricted_domains
        cleaned.append(entry)
    return cleaned


def _label(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 160 or not value.strip().isprintable():
        raise ValueError("Enter a label of up to 160 characters for each question and answer.")
    return value.strip()


def panel(config, unavailable_permissions, plugin_packages):
    value = registration.policy(config)
    csrf = web.session.setdefault("registration_settings_csrf", secrets.token_urlsafe(32))
    role = registration.account_role(value)
    roles = [(key, label, False) for key, label in permission_controls.REGISTRATION_ROLES]
    role_options = permission_controls.role_options(roles, "receiver")
    builtin = permission_controls.builtin_blocks(data_attribute="data-registration-permission", hidden=unavailable_permissions)
    plugin_blocks = "".join(
        permission_controls.permission_block(package.name, permission_controls.plugin_choices(package),
                                             data_attribute="data-registration-plugin-permission")
        for package in plugin_packages
    )
    scopes = "".join(
        f'<div class="ldap-role-scope-box" data-registration-scope="{key}">'
        f'<div class="ldap-role-scope-toggle"><span>{web.h(label)}</span>'
        f'<label class="switch"><input type="checkbox" role="switch" aria-label="{web.h(label)}">'
        '<span class="slider"></span></label></div>'
        '<div class="ldap-role-scope-list" data-registration-allowlist hidden></div></div>'
        for key, label in registration.SCOPE_LABELS.items()
    )
    saved = registration.encode_policy({
        "questions": value["questions"],
        "role": role,
        "groups": value["groups"],
        "permissions": value["permissions"] if role == "user" else sorted(web.role_default_user_permissions("user")),
        "plugin_permissions": value.get("plugin_permissions", []),
        "scopes": value.get("scopes", {}),
    }).replace("<", "\\u003c")
    warning = registration.availability_error(config)
    notice = f'<p>{web.h(warning)}</p>' if warning else ""
    return f"""
    <style>
        #registrationSettings .ldap-role-user-permissions {{ overflow:visible; }}
        #registrationSettings .info-row {{ gap:16px; }}
        #registrationSettings .switch {{ flex:none; margin:0; }}
        #registrationSettings .identity-switch-label {{ min-width:0; margin:0; }}
        #registrationSettings .registration-options {{ display:grid; gap:16px; padding:12px 0 0; }}
        #registrationSettings .registration-options > p {{ margin:0; }}
        #registrationSettings #registrationPermissions {{ margin:0; }}
        #registrationSettings .registration-rules {{ display:grid; gap:14px; }}
        #registrationSettings .registration-field {{ display:grid; gap:6px; min-width:0; margin:0; }}
        #registrationSettings .registration-field .info-label {{ margin:0; }}
        #registrationSettings .registration-field textarea {{ min-height:56px; }}
        #registrationSettings .registration-field .info-description {{ margin:0; }}
        #registrationSettings .registration-question-fields {{
            display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:12px;
        }}
        #registrationSettings .registration-question-domains {{ grid-column:1/-1; }}
        #registrationSettings .registration-question-actions {{ display:flex; flex-wrap:wrap; gap:8px; justify-content:flex-end; margin:12px 0 0; }}
        #registrationSettings .registration-answers {{ margin:12px 0 0; }}
        #registrationSettings .registration-answers:empty {{ margin:0; }}
        #registrationSettings .registration-answers .ldap-role-scope-box {{ min-width:0; }}
        #registrationSettings .registration-question-required-row {{ margin:12px 0 0; }}
        #registrationSettings #registrationQuestions {{ margin:12px 0; }}
        #registrationSettings .registration-questions-section h4 {{ margin:0 0 6px; }}
        #registrationSettings .registration-questions-section p {{ margin:0 0 8px; }}
        #registrationSettings :is(input,select,textarea,summary,button):focus-visible {{ outline:2px solid var(--ops-accent); outline-offset:2px; }}
        @media (max-width:767px) {{
            #registrationSettings .registration-question-fields {{ grid-template-columns:minmax(0,1fr); }}
        }}
    </style>
    <section id="registrationSettings" style="margin-top:24px;" aria-labelledby="registrationSettingsTitle">
        <h4 id="registrationSettingsTitle">Self-registration</h4>
            <input type="hidden" name="registration_settings_csrf" value="{web.h(csrf)}">
            <div class="info-row">
                <label class="info-label identity-switch-label" id="registrationEnableLabel" for="registrationEnabled">Allow users to self-register</label>
                <label class="switch"><input type="checkbox" role="switch" id="registrationEnabled"
                    name="registration_enabled" value="1" aria-labelledby="registrationEnableLabel"
                    aria-controls="registrationOptions"{" checked" if value["enabled"] else ""}><span class="slider"></span></label>
            </div>
            {notice}
            <div id="registrationOptions" class="ldap-settings-panel registration-options"{"" if value["enabled"] else " hidden"}>
                <p>Accounts are created immediately. Users must verify their email before signing in.</p>
                <details class="ldap-role-user-permissions" id="registrationPermissions">
                    <summary><span>Default permissions and recipient groups</span><i class="fa-solid fa-chevron-down" aria-hidden="true"></i></summary>
                    <div class="ldap-role-user-permissions-body" data-registration-default-access></div>
                </details>
                <div class="registration-rules">
                    <div class="registration-field">
                        <label class="info-label" for="registrationRestrictedEmails">Restricted email addresses</label>
                        <textarea id="registrationRestrictedEmails" name="registration_restricted_emails"
                            rows="2" maxlength="{registration.MAX_EMAIL_RULES * (registration.MAX_EMAIL_RULE_LENGTH + 1)}"
                            placeholder=".*@example.net" spellcheck="false" aria-describedby="registrationRestrictedEmailsHelp">{web.h(chr(10).join(value.get("restricted_emails", [])))}</textarea>
                        <p id="registrationRestrictedEmailsHelp" class="info-description">Regex is supported. For example, use <code>.*@example.com</code> to restrict sign-ups to email addresses on the example.com domain. Enter one pattern per line or leave blank to allow all addresses.</p>
                    </div>
                    <div class="registration-field">
                        <label class="info-label" for="registrationDefaultDomain">Default domain</label>
                        <input type="text" id="registrationDefaultDomain" name="registration_default_domain"
                            value="{web.h(value.get("default_domain", ""))}" placeholder="example.net" maxlength="253"
                            autocomplete="off" spellcheck="false" aria-describedby="registrationDefaultDomainHelp">
                        <p id="registrationDefaultDomainHelp" class="info-description">Pre-fill the email domain on the registration page. Users can type @ to enter another domain. Leave blank to require the full email address.</p>
                    </div>
                </div>
                <div class="settings-section-divider registration-questions-section">
                    <h4>Registration questions</h4>
                    <p>Matching answers add permissions and recipient groups to the defaults. Restricted access lists are combined. New answers start with the Receiver role; a matching User role takes precedence.</p>
                    <p>Text answers ignore capitalization and surrounding spaces.</p>
                    <div id="registrationQuestions" class="ldap-role-mapping-list"></div>
                    <button type="button" id="addRegistrationQuestion" aria-controls="registrationQuestions"><i class="fa-solid fa-plus" aria-hidden="true"></i> Add question</button>
                </div>
            </div>
        <template id="registrationQuestionTemplate">
            <div class="ldap-role-mapping-card">
                <div class="registration-question-fields">
                    <label class="info-label registration-field">Question text<input type="text" class="registration-question-label" maxlength="160"></label>
                    <label class="info-label registration-field">Answer type
                        <select class="registration-question-type">
                            <option value="choice">Multiple choice (one answer)</option>
                            <option value="checkboxes">Checkboxes (multiple answers)</option>
                            <option value="text">Short text</option>
                        </select>
                    </label>
                    <label class="info-label registration-field registration-question-domains">Restricted domains
                        <textarea class="registration-question-restricted-domains" rows="2" placeholder="example.net"
                            maxlength="{registration.MAX_EMAIL_RULES * (registration.MAX_EMAIL_RULE_LENGTH + 1)}" spellcheck="false"></textarea>
                        <span class="info-description">Only show this question for matching email domains. Enter one domain, wildcard, or regex pattern per line. Leave blank for all domains.</span>
                    </label>
                </div>
                <label class="md-checkbox-container registration-question-required-row">
                    <input type="checkbox" class="registration-question-required">
                    <span class="md-checkmark" aria-hidden="true"></span><span class="md-checkbox-text">Required question</span>
                </label>
                <div class="registration-answers ldap-role-mapping-list"></div>
                <div class="registration-question-actions">
                    <button type="button" class="remove-registration-question identity-delete-button">Remove question</button>
                    <button type="button" class="add-registration-answer"><i class="fa-solid fa-plus" aria-hidden="true"></i> Add answer</button>
                </div>
            </div>
        </template>
        <template id="registrationAnswerTemplate">
            <div class="ldap-role-scope-box ldap-role-mapping-field">
                <label class="info-label ldap-role-mapping-field">Answer text<input type="text" class="registration-answer-label" maxlength="160"></label>
                <details class="ldap-role-user-permissions">
                    <summary><span>Role, permissions and recipient groups</span><i class="fa-solid fa-chevron-down" aria-hidden="true"></i></summary>
                    <div class="ldap-role-user-permissions-body" data-registration-answer-access></div>
                </details>
                <div><button type="button" class="remove-registration-answer identity-delete-button">Remove answer</button></div>
            </div>
        </template>
        <template id="registrationAccessTemplate">
            <div class="permission-stack">
                <label class="info-label ldap-role-mapping-field">Role
                    <select data-registration-role>{role_options}</select>
                </label>
                <div class="ldap-role-mapping-field">
                    <span class="info-label">Recipient groups</span>
                    <div data-registration-recipient-groups></div>
                </div>
                <div data-registration-builtin class="permission-stack">{builtin}</div>
                {permission_controls.plugin_permission_section(plugin_blocks)}
                <div data-registration-scopes class="ldap-role-scope-panel">{scopes}</div>
            </div>
        </template>
        <script id="registrationSavedSettings" type="application/json">{saved}</script>
    </section>"""


SCRIPT = r"""
function initRegistrationSettings(catalog, groupDropdown, bindGroupDropdown, scopeChoices) {
    const enabled = document.getElementById('registrationEnabled');
    if (!enabled) return;
    const form = enabled.form;
    const options = document.getElementById('registrationOptions');
    const questions = document.getElementById('registrationQuestions');
    const questionTemplate = document.getElementById('registrationQuestionTemplate');
    const answerTemplate = document.getElementById('registrationAnswerTemplate');
    const accessTemplate = document.getElementById('registrationAccessTemplate');
    const addQuestionButton = document.getElementById('addRegistrationQuestion');
    const permissions = document.getElementById('registrationPermissions');
    const saved = JSON.parse(document.getElementById('registrationSavedSettings').textContent);

    function mountAccess(container, entry) {
        const fields = accessTemplate.content.cloneNode(true);
        const role = fields.querySelector('[data-registration-role]');
        const builtin = fields.querySelector('[data-registration-builtin]');
        const scopes = fields.querySelector('[data-registration-scopes]');
        role.value = entry.role === 'user' || (!entry.role && entry.permissions?.length) ? 'user' : 'receiver';
        function syncRole() {
            const receiver = role.value !== 'user';
            builtin.hidden = receiver;
            scopes.hidden = receiver;
        }
        syncRole();
        role.addEventListener('change', syncRole);
        const recipients = fields.querySelector('[data-registration-recipient-groups]');
        recipients.innerHTML = groupDropdown(catalog.groups, entry.groups || []);
        bindGroupDropdown(recipients.firstElementChild, catalog.groups);
        for (const [attribute, selected] of [
            ['data-registration-permission', entry.permissions || []],
            ['data-registration-plugin-permission', entry.plugin_permissions || []],
        ]) {
            for (const input of fields.querySelectorAll('[' + attribute + ']')) {
                input.checked = selected.includes(input.value);
            }
        }
        for (const restriction of fields.querySelectorAll('[data-registration-scope]')) {
            const key = restriction.dataset.registrationScope;
            const list = restriction.querySelector('[data-registration-allowlist]');
            const toggle = restriction.querySelector('input[type="checkbox"]');
            const selected = (entry.scopes || {})[key];
            toggle.checked = Array.isArray(selected);
            function syncScope() {
                if (toggle.checked && !list.hasChildNodes()) {
                    list.innerHTML = scopeChoices(catalog[key], selected || [], 'data-registration-allowed');
                }
                list.hidden = !toggle.checked;
            }
            syncScope();
            toggle.addEventListener('change', syncScope);
        }
        container.append(fields);
    }

    function readAccess(container) {
        const checked = selector => Array.from(container.querySelectorAll(selector + ':checked'), input => input.value);
        const scopes = {};
        for (const restriction of container.querySelectorAll('[data-registration-scope]')) {
            if (restriction.querySelector('input[type="checkbox"]').checked) {
                scopes[restriction.dataset.registrationScope] = Array.from(
                    restriction.querySelectorAll('[data-registration-allowed]:checked'), input => input.value
                );
            }
        }
        return {
            role: container.querySelector('[data-registration-role]').value,
            groups: checked('[data-registration-recipient-groups] input'),
            permissions: checked('[data-registration-permission]'),
            plugin_permissions: checked('[data-registration-plugin-permission]'),
            scopes,
        };
    }

    const defaultAccess = permissions.querySelector('[data-registration-default-access]');
    mountAccess(defaultAccess, saved);

    function addQuestion(record = {label: '', answers: [{label: '', groups: []}]}) {
        const question = questionTemplate.content.firstElementChild.cloneNode(true);
        question.querySelector('.registration-question-label').value = record.label;
        question.querySelector('.registration-question-type').value = record.type || 'choice';
        question.querySelector('.registration-question-required').checked = record.required === true;
        question.querySelector('.registration-question-restricted-domains').value = (record.restricted_domains || []).join('\n');
        const answers = question.querySelector('.registration-answers');
        const addAnswerButton = question.querySelector('.add-registration-answer');

        function addAnswer(record = {label: '', groups: []}) {
            const answer = answerTemplate.content.firstElementChild.cloneNode(true);
            const label = answer.querySelector('.registration-answer-label');
            label.value = record.label;
            mountAccess(answer.querySelector('[data-registration-answer-access]'), record);
            answer.querySelector('.remove-registration-answer').addEventListener('click', () => {
                const nextAnswer = answer.nextElementSibling || answer.previousElementSibling;
                answer.remove();
                addAnswerButton.disabled = false;
                (nextAnswer?.querySelector('.registration-answer-label') || addAnswerButton).focus();
            });
            answers.append(answer);
            addAnswerButton.disabled = answers.children.length >= MAX_ANSWERS;
            return label;
        }

        for (const answer of record.answers) addAnswer(answer);
        addAnswerButton.addEventListener('click', () => addAnswer().focus());
        question.querySelector('.remove-registration-question').addEventListener('click', () => {
            const nextQuestion = question.nextElementSibling || question.previousElementSibling;
            question.remove();
            addQuestionButton.disabled = false;
            (nextQuestion?.querySelector('.registration-question-label') || addQuestionButton).focus();
        });
        questions.append(question);
        addQuestionButton.disabled = questions.children.length >= MAX_QUESTIONS;
        return question.querySelector('.registration-question-label');
    }

    for (const question of saved.questions) addQuestion(question);
    addQuestionButton.addEventListener('click', () => addQuestion().focus());
    enabled.addEventListener('change', () => { options.hidden = !enabled.checked; });
    form.addEventListener('formdata', event => {
        const value = Array.from(questions.children, question => ({
            label: question.querySelector('.registration-question-label').value,
            type: question.querySelector('.registration-question-type').value,
            required: question.querySelector('.registration-question-required').checked,
            restricted_domains: question.querySelector('.registration-question-restricted-domains').value,
            answers: Array.from(question.querySelector('.registration-answers').children, answer => ({
                ...readAccess(answer.querySelector('[data-registration-answer-access]')),
                label: answer.querySelector('.registration-answer-label').value,
            })),
        }));
        event.formData.set('registration_questions', JSON.stringify(value));
        event.formData.set('registration_access', JSON.stringify(readAccess(defaultAccess)));
    });
}
""".replace("MAX_ANSWERS", str(registration.MAX_ANSWERS)).replace("MAX_QUESTIONS", str(registration.MAX_QUESTIONS))
