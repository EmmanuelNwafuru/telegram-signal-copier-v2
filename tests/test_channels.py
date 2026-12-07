"""Channel registry: fixed prefixes/magics and N-channel parsing."""
import config
import executor


def test_historical_prefixes_and_magics_are_stable():
    assert config.comment_prefix_for("canal1") == "c1"
    assert config.comment_prefix_for("canal2") == "c2"
    assert config.magic_for("canal1") == config.MT5_MAGIC_CANAL1
    assert config.magic_for("canal2") == config.MT5_MAGIC_CANAL2


def test_unknown_channel_falls_back_safely():
    assert config.magic_for("does-not-exist") == config.MT5_MAGIC_CANAL2
    assert config.comment_prefix_for("does-not-exist") == "c2"


def test_parse_extra_channels():
    parsed = config._parse_extra_channels(
        "test:-1001234567890:ai, backup:-1009876543210:shadow,bad,:x"
    )
    assert parsed == [
        ("test", -1001234567890, "ai"),
        ("backup", -1009876543210, "shadow"),
    ]


def test_parse_extra_channels_default_mode_is_ai():
    assert config._parse_extra_channels("test:-1001234567890") == [
        ("test", -1001234567890, "ai")
    ]


def test_parse_extra_channels_ignores_unknown_mode():
    assert config._parse_extra_channels("test:-100123:weird") == [
        ("test", -100123, "ai")
    ]


def test_comment_parsing_maps_prefix_to_channel():
    assert executor._parse_signal_id_from_comment("c1_12345") == ("canal1", 12345)
    assert executor._parse_signal_id_from_comment("c2_99_rescue") == ("canal2", 99)
    assert executor._parse_signal_id_from_comment("DCA_c1_42_3492.5") == ("canal1", 42)
    assert executor._parse_signal_id_from_comment("DCA_3492.5") is None
    assert executor._parse_signal_id_from_comment("manual") is None


def test_channel_magics_include_historical():
    assert config.MT5_MAGIC_CANAL1 in config.CHANNEL_MAGICS
    assert config.MT5_MAGIC_CANAL2 in config.CHANNEL_MAGICS
