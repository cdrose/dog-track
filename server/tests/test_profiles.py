from dogtrack.ble import adparse
from dogtrack.ble.profiles import TRACTIVE_UUID, decode_mibeacon, identify
from dogtrack.nodeconfig import desired_config

# An advert in the Tractive DOG 6 collar's format (flags, service UUID, tracker id as the name; id made up)
COLLAR = "0201061106A4A52FB98A155DBE6E4B19070100132009095445535454524B31"
# A MiBeacon (FE95) temperature + humidity frame, wrapped in an AD structure (len, 0x16, data)
MIBEACON_SVC = bytes.fromhex("95FE5020AA01F9010000342D580D1004B2000B02")
MIBEACON_AD = (bytes([len(MIBEACON_SVC) + 1, 0x16]) + MIBEACON_SVC).hex()


def test_collar_advert_parses_and_identifies():
    ad = adparse.parse(COLLAR)
    assert ad.flags == 0x06
    assert ad.uuids128 == [TRACTIVE_UUID]
    assert ad.name == "TESTTRK1"
    prof = identify(ad)
    assert prof and prof.name == "tractive_dog6" and prof.positioning
    assert prof.decode(ad) == {"tracker_id": "TESTTRK1"}


def test_mibeacon_example_decodes():
    ad = adparse.parse(MIBEACON_AD)
    prof = identify(ad)
    assert prof and prof.name == "xiaomi_mibeacon"
    d = prof.decode(ad)
    assert d["model"] == "LYWSDCGQ" and d["counter"] == 0xF9 and d["object"] == 0x100D
    assert d["mac"] == "58:2D:34:00:00:01"
    assert d["temp_c"] == 17.8 and d["humidity_pct"] == 52.3


def test_mibeacon_battery_and_encrypted():
    # frame control 0x2050, product 0x01AA, counter 1, MAC, object 0x100A len 1 = 100 %
    svc = bytes.fromhex("5020AA0101010000342D580A100164")
    assert decode_mibeacon(svc)["battery_pct"] == 100
    enc = bytes.fromhex("5820AA0101") + bytes(10)
    assert decode_mibeacon(enc)["encrypted"] is True


def test_malformed_advert_is_flagged_not_raised():
    ad = adparse.parse("0201061106A4A5")          # length byte promises more than is there
    assert ad.malformed and ad.flags == 0x06


def test_desired_config_is_stable_and_versioned():
    a, b = desired_config(), desired_config()
    assert a == b and 0 < a["version"] < 2 ** 31
    assert {"uuid": TRACTIVE_UUID, "report": "all"} in a["track"]
