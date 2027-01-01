"""Compatibility imports for installed endpoint modules."""

from sip.provisioning import (
    PHONE_KEY_ACTIONS as ACTIONS,
    PHONE_KEY_ADDRESS as ADDRESS,
    EXTRA_PHONE_KEY_DIAL_ADDRESS as EXTRA_DIAL_ADDRESS,
    PHONE_KEY_MODES as MODES,
    phone_key_address as address,
    default_phone_key_label as default_label,
    extra_phone_key_dial_address as extra_dial_address,
    phone_key_fields as fields,
    phone_key_codes as key_codes,
    phone_key_options as options,
    parse_phone_keys as parse,
    provision_phone_keys as provision_keys,
    resolve_phone_key as resolve,
    phone_sip_target as sip_target,
    MESSAGE_LINE_LABEL,
)
