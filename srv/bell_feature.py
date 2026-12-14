from srv.optional_features import feature_enabled, feature_override, read_feature_enabled


SETTING = "bells_enabled"


def bells_override():
    return feature_override("FEATURE_BELLS")


def bells_enabled(settings):
    return feature_enabled(settings, SETTING, "FEATURE_BELLS", "1")


def read_bells_enabled(connect):
    return read_feature_enabled(connect, SETTING, "FEATURE_BELLS", "1")
