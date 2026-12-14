OFFLINE_PRODUCT_COOKIE = "ops_offline_product"
OFFLINE_ACCENT_COOKIE = "ops_offline_accent"
ACCENT_COLOR_COOKIE = "ops_last_accent"
ACCENT_COLORS = {
    "orange": ("#C8654C", "#B0553E", "#FFFFFF"),
    "generated-purple": ("#BB86FC", "#9965F4", "#121212"),
    "blue": ("#1976D2", "#1565C0", "#FFFFFF"),
    "blue-green": ("#00897B", "#00796B", "#FFFFFF"),
    "green": ("#388E3C", "#2E7D32", "#FFFFFF"),
    "yellow": ("#F9A825", "#F57F17", "#202124"),
    "red": ("#D32F2F", "#C62828", "#FFFFFF"),
    "red-violet": ("#C2185B", "#AD1457", "#FFFFFF"),
    "violet": ("#7B1FA2", "#6A1B9A", "#FFFFFF"),
    "blue-violet": ("#5E35B1", "#512DA8", "#FFFFFF"),
}


def accent_color_key(value):
    key = str(value or "orange").strip().lower()
    return key if key in ACCENT_COLORS else "orange"
