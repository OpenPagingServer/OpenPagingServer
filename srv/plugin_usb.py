"""USB transfers constrained to the plugin's consented device IDs."""
import base64
import struct


TRANSFER_LIMIT = 8192
TIMEOUT_MS = 1000


def usb_id(device):
    return f"{device.bus}:{device.address}:{device.idVendor:04x}:{device.idProduct:04x}"


def integer(command, key, minimum, maximum, default=None):
    value = command.get(key, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{key} must be an integer between {minimum} and {maximum}.")
    return value


def transfer_data(command, reading):
    if reading:
        return integer(command, "length", 1, TRANSFER_LIMIT)
    encoded = command.get("base64", "")
    if not isinstance(encoded, str):
        raise ValueError("USB write data must be base64 text.")
    data = base64.b64decode(encoded, validate=True)
    if len(data) > TRANSFER_LIMIT:
        raise ValueError("USB writes are limited to 8192 bytes.")
    return data


def usb_call(package, command):
    from usb import core, util
    from usb.backend import libusb1

    driver = libusb1.get_backend()
    if driver is None:
        raise ValueError("USB access requires libusb 1.0 on the server.")
    devices = (device for device in core.find(find_all=True, backend=driver)
               if device.bus is not None and device.address is not None
               and (package.usb_all or (device.idVendor, device.idProduct) in package.usb_devices))
    operation = command["op"]
    if operation == "usb.list":
        return [{"id": usb_id(device), "vendor": f"{device.idVendor:04x}", "product": f"{device.idProduct:04x}"}
                for device in devices]
    device = next((device for device in devices if usb_id(device) == command.get("id")), None)
    if device is None:
        raise ValueError("The selected USB device is unavailable or outside the plugin's allowlist.")
    try:
        # Verify identity on the opened handle before issuing a plugin-selected transfer.
        descriptor = device.ctrl_transfer(0x80, 6, 0x0100, 0, 18, timeout=TIMEOUT_MS)
        if (len(descriptor) != 18 or descriptor[1] != 1
                or struct.unpack_from("<HH", descriptor, 8) != (device.idVendor, device.idProduct)):
            raise ValueError("The selected USB device changed. List the devices again.")
        if operation == "usb.control":
            request_type = integer(command, "request_type", 0, 255)
            request = integer(command, "request", 0, 255)
            value = integer(command, "value", 0, 65535, 0)
            index = integer(command, "index", 0, 65535, 0)
            reading = bool(request_type & 0x80)
            result = device.ctrl_transfer(request_type, request, value, index, transfer_data(command, reading),
                                          timeout=TIMEOUT_MS)
            return bytes(result) if reading else result
        endpoint = integer(command, "endpoint", 1, 143)
        reading = operation == "usb.read"
        if not endpoint & 0x0f or endpoint & 0x70 or bool(endpoint & 0x80) != reading:
            raise ValueError("Select a USB endpoint with the requested transfer direction.")
        if reading:
            return bytes(device.read(endpoint, transfer_data(command, True), timeout=TIMEOUT_MS))
        return device.write(endpoint, transfer_data(command, False), timeout=TIMEOUT_MS)
    finally:
        util.dispose_resources(device)
