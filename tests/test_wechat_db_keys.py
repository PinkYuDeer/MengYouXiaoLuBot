"""Regression tests for the project's existing WeChat key-scan path.

``src/wechat_group_stats/linux_bot.py`` owns the only SQLCipher key scanner in
the project:

* ``decode_config_cipher_keys`` -- decodes the XOR-obfuscated
  ``com.Tencent.WCDB.Config.Cipher`` payload and extracts raw key candidates;
* ``native_scanner_class`` -- finds the class name in readable memory, follows
  its registration record to the config payload, and accepts a candidate only
  when the SQLCipher v4 page-1 HMAC verifies.

That path is proven against the live WeChat 4.1.13.9 database, so these tests
pin it instead of introducing a second scanner.  The file keeps the task's
agreed name even though no ``wechat_db_keys`` module exists.

Everything runs on Windows with no root, no WeChat process and no sqlcipher3:

* the page-1 HMAC oracle is exercised through the exact production module
  (``lib/wechat-ai/src/wechat_ai_bot/services/core/linux_sqlcipher.py``)
  against a known-answer fixture generated once from a throwaway SQLCipher
  database with a random synthetic key -- no real WeChat key material appears
  anywhere in this file;
* the decoder is checked against an independent reference implementation of
  the documented extraction rules, plus a bounded seeded fuzz;
* the complete scan pipeline is driven by an injected synthetic
  ``/proc/<pid>/mem`` image with no WeChat process present.
"""

from __future__ import annotations

import builtins
import contextlib
import errno
import importlib.util
import random
import re
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from wechat_group_stats import linux_bot
from wechat_group_stats.linux_bot import decode_config_cipher_keys, native_scanner_class

ROOT = Path(__file__).resolve().parents[1]
UPSTREAM_MODULE_NAME = "wechat_ai_bot.services.core.linux_sqlcipher"
UPSTREAM_MODULE_PATH = (
    ROOT
    / "lib"
    / "wechat-ai"
    / "src"
    / "wechat_ai_bot"
    / "services"
    / "core"
    / "linux_sqlcipher.py"
)

PAGE_SIZE = 4096
REAL_OPEN = builtins.open
REAL_READ_TEXT = Path.read_text

#: The 32-byte repeating XOR mask documented by the user-supplied toolkit
#: (.runtime/wechat-db-toolkit/wechat-db-toolkit/keyscan/config_cipher_keyscan.py).
TOOLKIT_MASK = bytes.fromhex(
    "d2c7442458020000004889442450488b"
    "450048844c2448488944254048584c24"
)

#: Known-answer fixture: page 1 of a throwaway SQLCipher 4 database created
#: once in WSL with /tmp/dbprobe/venv/bin/python (sqlcipher3) under a random
#: 32-byte raw key.  Both values are synthetic and contain no real key
#: material.  The generator self-checked oracle(key)=True, oracle(wrong)=False
#: and oracle(zero)=False before the constants were copied here.
FIXTURE_KEY_HEX = "c81c77d6171eeae51620ce11b2833092c2f899aa42b87a03f52fc556c9582c32"
FIXTURE_SALT_HEX = "434806d2d086615d2121d714f9d7bf35"
FIXTURE_PAGE_HEX = (
    "434806d2d086615d2121d714f9d7bf355f01a3138930fbbbfda733a06f18bc95"
    "09464e5f217ce8126e7b03cf3609aa9ca6e0b110a9d3cd79d81f24e916cf2ed2"
    "ddd42571d1925058ecb475cc596018958027a4ac1a79df9255f4843c11ba994d"
    "b78730fa17bbf8ffd3f79102246361b31cc5f2b3d22f5c22bd8e2fcda93aafde"
    "3d5ea14d9ce4df1e712862e2dfbc65d4076004458dc0ebb5823b45472f7bea63"
    "f1f5fa7d4dec152e9d405380b1b18130ade72917f884272140f8c5ca005584c7"
    "dfd67969102c5a8843d7b93cf8181cbdfbc0b17343ee27f4266d4c13ccbdeb80"
    "33dbe573f4be417a05dc4c58d71d12e1ac25e8ba8d5ac06efbd6e62ec097fcaa"
    "f1ad80e5ed08e933b94237ff2f047a6230f3900e054b6dc1ddfb3561873b2029"
    "d4c62f99eb9708b24acedfce390dedc12ecb1cbff5b1945628bbe29877f7cf93"
    "9e55d6fd6c4b451a51f00ca8327d79e92bbd4f3cf51b981e99198a2721584cbe"
    "75522b37de9a99cde2222023479d1cf9941bd9c3ef944eca86373b46097d774c"
    "a53a8226d017aee08f2d76ab4ccf5eca57ccd9883f416a144ebca1a055ae3972"
    "40d37bad0b9c9d7515204d9ae5e272ea8c899e987a79e6e24ab8d9d70a084bf8"
    "e9f48c77b8241372535753d1b119cf9ab82a0a41d2772b37042065023e476d27"
    "26187f606fb304eb000bda5aff7fa105df4ac626662dc1fd6f7060545de55273"
    "68d7a5990a0dcd287035a7a816710e2d2cf086cfb7da73d0c2b6f6cf1d7fa20"
    "0f2972831bba696417c6ad484877bedb7e28aa8609f4e5ca9d8fc4a0cd35fee78"
    "86953ce5eb8572a190e8cd7e927ebee7131550a94302b01f71a5b4965de5fc33"
    "14cc8809e7a8d34a33098793d6e10756c1d127d7a55af33ec82e9855be68b463"
    "de12b03454b09bf0de9922bc98e45f8635c5b6410bfad23a368f8546b0d052b7"
    "2e0a78a9e307c32b118b1915ac71bc5d1c495e720a711494b9d27098ec9866e2"
    "fa5d25023c22e2a4d0f34e81b792b0633e0600c4fa1b237b0761c30ffe94112c"
    "6bc6c31ac43aebfe8238228f6fb9c9e75f4a6d5f1be9039ec9399e3e8732d085"
    "2cf671be75868bebd7947f3145c2c9b1abc26a687de61290a5e91b826857d3ca"
    "5213908ce9d1f22c02dae655b4d1c71347fbcda3a19bb9bebe40ec7490db68c4"
    "6e0f3840e43b380750463c95ad9c0f848871d75e2c0fabd993383a591c1dcc8a"
    "7e62accadb9c3ca6a875438b4f57274addf73a2520072e4a1f944bb5fb616b37"
    "e185836cdfd82797efce1486be67ffb1ebaafc4d8ccb431d2d419c7d8e7fbd37"
    "818bc92dca0f01e58ddd185a81c82dc03be534b03800adc5bf2b8a1e68f02a7f"
    "b05ae3dec4a894f23d38682126e8b0107f5c737f738d0e9609baaf003d1d245f"
    "dae6f6d4af24e6dd3408ef73de4c0e4e572e0d46b02d72d86dff1c9634ed5152"
    "dd04eee500968fc316c61f6e4f73811526e732a8c074ea0215e92289d077fa92"
    "e0b469fc82459c072b6580a8457bea503e540b8d1eb2715828adc2856bc10e72"
    "471c4457035d522e7fb5ba90ba5dfa963ecf57f99c2584d96f9a84fca720e533"
    "8714a2c80ee802e8f335e3b07e9e271c05a1ec339f44a43176e6907da3b9cb78"
    "2bd785383063f451f448ed8f725e4019a4b2505bb2732b6d78f50b4d76ad947d"
    "66e33a1ea3356acad751195d13e3faa8335bbfdfbf893289dd9e4f6fc4639363"
    "e92ccd3500bd73a20e690754437924c440bf82d7a93c685188f18cc9887c1226"
    "c5fe6af7c3bec3d268962c257d3b0cc3695fde92a2cb1e9bf74d0ac5202ca06f"
    "b774f161ec8e8dcc34b313a2ec81bc2ccd0bdf24ab08029e46a02b0c66f1c7e3"
    "4767bddc5d5615e9d165eb50408ef18bfde0651e85df92287cfcde1d6cd34ffc"
    "667963b1944577747baffd53e91e341cb123cf2aff83087607db42385955b6e4"
    "ce19cd67f0953736ed5afe059a72d11ee6c6115ad7dfe2da68f05709101eabc1"
    "9db59d41e6bbdfda4aa352c86f088f675865c4a43fc2ac3ba986eb6163ee1533"
    "717d1a89babfeef002405ce9c950381c7667cd0e93a609d890cf5e21c6e7f384"
    "e7b70400a7d50037bcfe89047926614470bc5427c8ab2122053c3eb7096857f1"
    "0e79cc561d913dd43357c0793d60e355dc7912cbcf4da14119cc216a99e02dce"
    "046e7f5d4f45d96c4c9e90ef9432c9c2c32bcc2cc9f6bd3f57569ac489de5998"
    "f12d4fffc7b6ab2cda36889c95fc912864af46e622d81b6b89bb62bffc531f88"
    "93998feafb635d9515f487027842baccd2348cc1c509dd504717c30bb585bb5a"
    "11bf11de97a2bc2a54f145e2738eda7c7b0fece30af8d583822968691fb3aaf2"
    "bd1f98adbbc22682c92f00da1a2a396c66e44b497eff92fcf347bf1fb7874cf2"
    "9be9377f4def36744213f82c9efa8522692a2081f24e22daf7c17930165c69ae"
    "b0934a5dfe91b4a5b67ef7d79011b7d27332a45661b62ae6be5cdc685df2f87e"
    "b170cb141b134ed2d3353d99843a8b58e16b97f293fbecf0a6c64b018b9b3d7e"
    "00b550a9fe68c88b8342cb21a1bfdc1262e9c8bb66d98ae54f061ae7b9d8c061"
    "2ef01c11c0d3356632070fc6e5d7b34e5ab7ff47c55646fbf80f56f664cc827f"
    "0620e0c8f26402eb2a51096731b8bf20db55d13a4af26ba66ed6500b8559f67b"
    "64f98930b9e495c26cb35da6b1c5d76ded55c0a17154adae14ecfc52719414c3"
    "db1bd69bd0b23b6da8b4851d9b4094143f5e9fe8fabea15134966c6952b6c2de"
    "d907280c834e703276922e08c8b816ca6e8103f12af5ce311cd653843cb3f3de"
    "cb21c8abedc20f2a2e685ba1c5b2b21ab3947daf4212320127642957cc4b411c"
    "555cc1756333e4e4167c0592354fb0a6ff27bd35dc478cb75a2a3026daa7eda4"
    "5ed268982e7f99956126f089105db0e15fdbd8574e61a76a3fd3bbdecb7df36d"
    "4196a081f0b23c87d494d436d388982bd34ce8a4913099e440ffe4287c59de8f"
    "414faf89a36a2b52645396e406f8800b9f1e2c2164cb28c307de5dc3de944535"
    "f9682fcd89b75eac7a377480b2a8ae6228d79cc31977db7886b2a9f6c8c0e820"
    "583ec6e1d574c4e0a88b83265ca99752c56354572a8e5a8b48af10f430a5d2d9"
    "bd909b207acc5f56f8e58e368a8bffb2437062e8d93a97ba15101c5addbbd20d"
    "2bf59227e3a6ae027cccd3c886e83c6a69909ad8982b251bf72a8c13f4facc08"
    "173cd3e266002425135aca7d2141be49ca88f916f32441efb7e9967d7efcae2d"
    "8db06c6b7916041f0d6a88ad62fe2ec3fbcccec9bf1c1ea14b109bf6df83002d"
    "4c95ca3f28a354c943b7baf0e5281685d4d47e1ef60bdc75431c1c6c1e2cc878"
    "41dbc3aa015b2ab62cda1810fdee3b145d7d32fe87dabf30f088ffd3be1d4127"
    "278004a600f812f863ec7e1ad51248f92a66b18fdfcf0d43228867ecf4154f10"
    "e778b59eeb95553fd24205aa65397c8e3c8469d56de9fe383a64ed7e0280b692"
    "99abe96d20cea797c59666f5e1b82180610745231bf035f35b1b61aa70e4c6ca"
    "e71f13d32e177cb039dac07cabe15aa3b1625b54cd58e586940ad1c2e0954ae6"
    "bab78d1243ea7635913cdb39c1a40b9e505a6c70a3d19d93d7c55b7d4757181d"
    "5edb6064e6f3ec631ffe16dd1770c8d21cc46aa836775eae7717b1723a6d29e0"
    "aa00bb83da7c45b2327ac6ed4c03e630d5f9a7a13288b6c1d56f3929d64f7b0e"
    "f598844dbdae1379b59b906b94415e0dd60d9311be5a2f4e15f420dcdc0025c4"
    "dcf654ad3185c2456b905670761dd0ab18e48f93a77ee83803b2a75044d5f1a9"
    "177354eacb1baf5a5b3eb1ad8fbc708c8e58d30c1b3b845b3c1c4cbdaffa1235"
    "0126e27328c89d60e8109f24a51e5d7b3cbfe4d410d5b52dcb6a2f9e0850670f"
    "e4508396a956c0d1e13b3084cc96a4e5ec08f2a74ed64ea2890bca1c39830f3b"
    "7db2a3e4b4a7f0e723b52045389323ae7ace01d3e6a91975d7a62aa7b5550669"
    "b621c2a6be03deb9281a56434594cac0bd8e3dba77a3a50d9bcdadaffd9bc7eb"
    "375386e0f9a0ac093ed22e881198081172cc7dc6b0eb703953b89503c489499a"
    "04c9c04c817238b5b87ca5cda69f5bd512cd11e950a3a6bf5478d25c87bc91a9"
    "bb602c443d0e24bee2399c3ef8c951d2e2b218441ba639278ec7c9efaa69043f"
    "0ca96510a102cfda097a2ea136ebd1bd7ea090acbd3f93952e315285f0cd796c"
    "a1ca3fb44bdf2facef13bf3f07a7f2731796adb21035a4a3f089d552e7ef0c21"
    "1dbbadf30d5ed5d747ad5ca5a004fd269ade4336ef0dc4e749c2a85c1582808b"
    "345c8eacacd529a6df17eb7667a284ba71c64dac34d8a6b2f2dc051a6ff4af3a"
    "07553620b3ddfdbc6940e932e368d036899032700f2c1c67598a3d5d074643e0"
    "7fd28c58553969b50c72ce7f767f9b52ad9abd3bf3d22c5685cf85b0269864b0"
    "f2dd9e338d1794b25d8cf9946370c9c509e5956c4e28be2c2e124452741ae4c7"
    "45270bca3cd1f33b3a78a2f34a599f2d73ab2c69ca04e42b63221d336e6779c8"
    "140aa38f7653e43daf226fd3c13a40f09bf1438d7ad4e43a2ea62024b7b7c1eb"
    "4a7788f2027dd3aa9d637364d9a02f6b596f40447b8f9622f8b7e03392f97207"
    "c39a36e028763f48b2b1079b23013273d658d7fc52c8f943539d6786d56b3d9b"
    "f063110fdcae4f7371e4e2fbedbba3dd3f3446cdce3c12eea69562a28f6108bc"
    "8020970dcff00ba8345e95f0a7802676a3dd9c10d3d75454e04166977ab8e638"
    "fcc9dad97254b5a07bec0047e6243d40e4b8f50f272d88071260f804236de7b6"
    "12c196b338ea4f1bb3051c8528ad2dedd60ad9957ececc8471baae686d40fdee"
    "6440906e6c27cf09ae61b4b8b06274ce1c0dd7ea9d6ea387958ffe5ac5957e31"
    "25ce237533bf6e8a1874e82492c0b3c52fd288c22a0f75712603be3202f01ad0"
    "91bf6d8380e619d1e2190efbb6ea756462cd09790dfc3ba64cd9ed99c9f32d2b"
    "83e8eab8abd5609d310a518991a830aee14f7c9c0b510a1834d167d934e021ac"
    "b9c5ae06ca80058b091f13d1bce0e457540740ed2e71d4958cd38b93d5b007b6"
    "932cee078286e2e3f2ed9dc8878e6b12584f6fde5d428d3c9f36e240866cc007"
    "c1fa12da754e9f61319357c6975d031119a8401cf45460309ce30e43c2f6234b"
    "3183a0b5aceb99d46f6d6a8ca5855afac1e2258dbd098c5b6028a2f5dc03b24e"
    "687b752c289b627f552e023bb63039a3d6dec6bda17293d0e62ec67e4965a6f8"
    "73eaa6a4b0cc7752fd79f75ab46d0b8f0edefc5f5d740913c8487fb8d14f8242"
    "163fc065fb69cff282fa189b0edac0a2b5b74bf35a14ef1dbc8d49c60c7301be"
    "14ab639ed23ff970477d069213272c86cf4a4dce9ae5fce7e9de1a19766cf8b7"
    "606c6cf3d57938d8b61ce0628343ff4489c14ad8ae9aca0390969ae8ed4f31fd"
    "003f90de3d444bf00ca05b391148a3bb1bbbe1a695a6f30010a17ecb00e53cbe"
    "d477a64340cbdcff81ea2eeda6ef32ae586a04d827373ebb0c6b3b63eeebe42d"
    "9955ca5371368e20c5b64c3e2660c4a6aed6a5eb78df279d9cbf7c028efb94c3"
    "399d2e471663c556f57106bfef905bd89dc91898727f04b72c24f28283dce40f"
    "63984328fa55f24d339414c787238b3538e485f329ce44fa3b7de89a00bfee71"
    "3cbd9deb1e1e3484abb4ee1a1bb5858c2940f44dd8bc3e827dfdbf531344de57"
    "4c5f81e6075fcd4baf93e343004b59758a47299020bc1980b8b73e270047c6c3"
    "b2282399ca51ebf4f7c804e4af3e35b1a2a4320b7a9d3e9e0d166b13633f1b3e"
)

FIXTURE_KEY = bytes.fromhex(FIXTURE_KEY_HEX)
FIXTURE_SALT = bytes.fromhex(FIXTURE_SALT_HEX)
FIXTURE_PAGE = bytes.fromhex(FIXTURE_PAGE_HEX)

FUZZ_CASES = 400
FUZZ_SEED = 20260920


def _load_upstream_sqlcipher():
    """Load the production upstream oracle module without importing the package.

    The rest of the suite stubs parts of ``wechat_ai_bot`` in ``sys.modules``,
    so a normal package import here would be order-dependent.  Loading the
    exact file the production scanner imports gives the same oracle while
    leaving the package import state untouched.  ``sys.modules`` must hold the
    module during ``exec_module`` because ``@dataclass`` resolves
    ``cls.__module__`` there.
    """
    if not UPSTREAM_MODULE_PATH.is_file():
        return None
    spec = importlib.util.spec_from_file_location(UPSTREAM_MODULE_NAME, UPSTREAM_MODULE_PATH)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    existing = sys.modules.get(UPSTREAM_MODULE_NAME)
    sys.modules[UPSTREAM_MODULE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except Exception:  # optional dependency: a broken checkout must not fail collection
        if existing is None:
            sys.modules.pop(UPSTREAM_MODULE_NAME, None)
        else:
            sys.modules[UPSTREAM_MODULE_NAME] = existing
        return None
    if not hasattr(module, "verify_sqlcipher_page_hmac"):
        return None
    # Keep the module registered: the scanner imports it lazily by this name,
    # and nothing else in the suite imports this submodule.
    return module


UPSTREAM = _load_upstream_sqlcipher()


def _xor_mask(plaintext: bytes) -> bytes:
    """Apply the production XOR mask the way WeChat 4.1.13 stores payloads."""
    mask = TOOLKIT_MASK
    return bytes(value ^ mask[index % len(mask)] for index, value in enumerate(plaintext))


def _reference_candidates(decoded: bytes) -> list[bytes]:
    """Independent implementation of the documented candidate extraction.

    Rules: match ``x'<64..192 hex>'``; for runs longer than 96 hex, also try
    every 32-hex-aligned window and the final 64 hex; reject all-zero,
    all-0xff and low-diversity candidates; keep first-seen order.
    """
    pattern = re.compile(rb"[xX]'([0-9a-fA-F]{64,192})'")
    candidates: list[bytes] = []
    seen: set[bytes] = set()
    for match in pattern.finditer(decoded):
        run = match.group(1)
        starts = [0]
        if len(run) > 96:
            starts.extend(range(0, len(run) - 63, 32))
            starts.append(len(run) - 64)
        for start in starts:
            if start + 64 > len(run):
                continue
            try:
                value = int(run[start : start + 64], 16)
            except ValueError:
                continue
            candidate = value.to_bytes(32, "big")
            if len(set(candidate)) < 15 or candidate in (bytes(32), b"\xff" * 32):
                continue
            if candidate not in seen:
                seen.add(candidate)
                candidates.append(candidate)
    return candidates


def _random_plaintext(rng: random.Random) -> bytes:
    kind = rng.randrange(5)
    if kind == 0:
        length = rng.choice((64, 96, 128, 160, 192))
        run = "".join(rng.choice("0123456789abcdef") for _ in range(length))
        return b"x'" + run.encode("ascii") + b"'"
    if kind == 1:
        run = "".join(rng.choice("0123456789ABCDEF") for _ in range(96))
        return b"X'" + run.encode("ascii") + b"'"
    if kind == 2:
        key = bytes(rng.randrange(256) for _ in range(32))
        return b"prefix:x'" + key.hex().encode("ascii") + b"':suffix"
    if kind == 3:
        return bytes(rng.randrange(256) for _ in range(rng.randrange(0, 256)))
    # Valid hex run with a degenerate byte pattern: filters must reject it.
    key = bytes(rng.randrange(4) for _ in range(32))
    return b"x'" + key.hex().encode("ascii") + b"'"


class PageHmacOracleTests(unittest.TestCase):
    """Known-answer tests for the SQLCipher v4 page-1 HMAC oracle.

    These call ``verify_sqlcipher_page_hmac`` from the exact module the
    scanner uses; they are skipped only when the lib/wechat-ai checkout is
    missing.
    """

    def setUp(self):
        if UPSTREAM is None:  # pragma: no cover - environment dependent
            self.skipTest("lib/wechat-ai checkout is unavailable")

    def test_fixture_is_a_synthetic_encrypted_page(self):
        self.assertEqual(len(FIXTURE_PAGE), PAGE_SIZE)
        self.assertFalse(FIXTURE_PAGE.startswith(b"SQLite format 3\x00"))
        self.assertEqual(FIXTURE_PAGE[:16], FIXTURE_SALT)
        self.assertEqual(FIXTURE_PAGE[:16].hex(), FIXTURE_SALT_HEX)

    def test_accepts_the_fixture_key(self):
        self.assertTrue(
            UPSTREAM.verify_sqlcipher_page_hmac(FIXTURE_PAGE, FIXTURE_KEY)
        )

    def test_rejects_wrong_zero_and_malformed_keys(self):
        verify = UPSTREAM.verify_sqlcipher_page_hmac
        self.assertFalse(verify(FIXTURE_PAGE, bytes(32)))
        self.assertFalse(verify(FIXTURE_PAGE, b"\xff" * 32))
        self.assertFalse(verify(FIXTURE_PAGE, bytes(range(32))))
        self.assertFalse(verify(FIXTURE_PAGE, FIXTURE_KEY[:31]))
        self.assertFalse(verify(FIXTURE_PAGE, FIXTURE_KEY + b"\x00"))
        self.assertFalse(verify(FIXTURE_PAGE[: PAGE_SIZE - 1], FIXTURE_KEY))
        self.assertFalse(verify(b"", FIXTURE_KEY))

    def test_page_number_is_bound_into_the_hmac(self):
        verify = UPSTREAM.verify_sqlcipher_page_hmac
        self.assertTrue(verify(FIXTURE_PAGE, FIXTURE_KEY, page_no=1))
        self.assertFalse(verify(FIXTURE_PAGE, FIXTURE_KEY, page_no=2))


class ConfigCipherDecoderTests(unittest.TestCase):
    """Tests for ``decode_config_cipher_keys`` (mask + candidate extraction)."""

    def test_mask_matches_the_documented_toolkit_mask(self):
        self.assertEqual(linux_bot._CONFIG_CIPHER_XOR_MASK, TOOLKIT_MASK)

    def test_recovers_a_key_from_a_masked_payload(self):
        key = bytes(range(32))
        payload = _xor_mask(b"junk:x'" + key.hex().encode("ascii") + b"':tail")
        self.assertEqual(decode_config_cipher_keys(payload), [key])

    def test_accepts_key_and_salt_variants(self):
        key = FIXTURE_KEY
        salt = FIXTURE_SALT
        extra = bytes(range(32, 48))
        other = bytes(range(48, 80))
        # 96 hex chars = key + salt.
        self.assertEqual(
            decode_config_cipher_keys(_xor_mask(b"x'" + (key + salt).hex().encode("ascii") + b"'")),
            [key],
        )
        # 128 hex chars = key + salt + 16 bytes: the 32-hex-aligned windows are
        # also candidates, in scan order.
        self.assertEqual(
            decode_config_cipher_keys(
                _xor_mask(b"x'" + (key + salt + extra).hex().encode("ascii") + b"'")
            ),
            [key, key[16:] + salt, salt + extra],
        )
        # 160 hex chars = key + salt + 32 bytes: three windows plus the tail.
        self.assertEqual(
            decode_config_cipher_keys(
                _xor_mask(b"x'" + (key + salt + other).hex().encode("ascii") + b"'")
            ),
            [key, key[16:] + salt, salt + other[:16], other],
        )

    def test_accepts_uppercase_x_wrapper(self):
        key = bytes(range(1, 33))
        self.assertEqual(
            decode_config_cipher_keys(_xor_mask(b"X'" + key.hex().upper().encode("ascii") + b"'")),
            [key],
        )

    def test_deduplicates_repeated_runs(self):
        key = FIXTURE_KEY
        literal = b"x'" + key.hex().encode("ascii") + b"'"
        self.assertEqual(decode_config_cipher_keys(_xor_mask(literal + literal)), [key])

    def test_rejects_noise_and_undersized_candidates(self):
        self.assertEqual(decode_config_cipher_keys(b""), [])
        self.assertEqual(decode_config_cipher_keys(b"not a cipher payload"), [])
        # 32 hex chars is below the 64-char minimum.
        self.assertEqual(
            decode_config_cipher_keys(_xor_mask(b"x'" + b"ab" * 16 + b"'")), []
        )
        # All-zero and all-0xff keys are not real candidates.
        self.assertEqual(
            decode_config_cipher_keys(_xor_mask(b"x'" + bytes(32).hex().encode("ascii") + b"'")),
            [],
        )
        self.assertEqual(
            decode_config_cipher_keys(_xor_mask(b"x'" + (b"\xff" * 32).hex().encode("ascii") + b"'")),
            [],
        )
        # Too few distinct bytes.
        low_diversity = bytes(31) + b"\x01"
        self.assertEqual(
            decode_config_cipher_keys(
                _xor_mask(b"x'" + low_diversity.hex().encode("ascii") + b"'")
            ),
            [],
        )

    def test_seeded_fuzz_matches_the_reference_extraction(self):
        rng = random.Random(FUZZ_SEED)
        for case in range(FUZZ_CASES):
            plaintext = _random_plaintext(rng)
            payload = _xor_mask(plaintext)
            with self.subTest(case=case):
                self.assertEqual(
                    decode_config_cipher_keys(payload),
                    _reference_candidates(plaintext),
                )


class LegacyPlaintextMemoryTests(unittest.TestCase):
    """The pre-4.1.13 plaintext ``x'<hex>'`` fallback still exists."""

    def test_plaintext_hex_literals_are_returned(self):
        scanner_class = native_scanner_class(object)
        self.assertEqual(
            list(scanner_class._hex_key_matches(b"x'" + FIXTURE_KEY_HEX.encode("ascii") + b"'")),
            [FIXTURE_KEY],
        )

    def test_short_or_malformed_runs_are_ignored(self):
        scanner_class = native_scanner_class(object)
        self.assertEqual(list(scanner_class._hex_key_matches(b"x'0011'")), [])
        self.assertEqual(list(scanner_class._hex_key_matches(b"no hex here")), [])


FAKE_PID = 4242
REGION_START = 0x10000000
REGION_SIZE = 0x4000
NAME_OFFSET = 0x0000
RECORD_OFFSET = 0x0100
CONFIG_OFFSET = 0x2000
PAYLOAD_OFFSET = 0x3000
CIPHER_NAME = b"com.Tencent.WCDB.Config.Cipher"


class _FakeProcessMemory:
    """Minimal stand-in for ``/proc/<pid>/mem``.

    Speaks the exact protocol the scanner uses: ``seek`` to an absolute
    address, ``read`` returning what is mapped there (a short read at the end
    of a mapping), ``OSError`` for an unmapped address, and the context
    manager form.
    """

    def __init__(self, regions):
        self._regions = list(regions)
        self._position = 0
        self.closed = False

    def _locate(self, address):
        for start, data in self._regions:
            if start <= address < start + len(data):
                return start, data
        return None

    def seek(self, offset, whence=0):
        if whence != 0:
            raise OSError(errno.EINVAL, "invalid whence")
        self._position = int(offset)
        return self._position

    def read(self, size=-1):
        located = self._locate(self._position)
        if located is None:
            raise OSError(errno.EIO, "Input/output error")
        start, data = located
        available = start + len(data) - self._position
        if size is None or size < 0:
            size = available
        size = min(size, available)
        chunk = data[self._position - start : self._position - start + size]
        self._position += len(chunk)
        return chunk

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False


def _synthetic_process_image(encoded_payload: bytes) -> _FakeProcessMemory:
    """Build the memory image a 4.1.13.9 WeChat process would expose.

    Layout: the class name at +0x0; a registration record at +0x100 holding
    (name pointer, name length) with the config pointer at +0x18; a config
    object at +0x2000 whose payload pointer/length sit at +0x90+8 and
    +0x90+16; the XOR-obfuscated payload at +0x3000.
    """
    image = bytearray(REGION_SIZE)
    name_address = REGION_START + NAME_OFFSET
    config_address = REGION_START + CONFIG_OFFSET
    payload_address = REGION_START + PAYLOAD_OFFSET
    image[NAME_OFFSET : NAME_OFFSET + len(CIPHER_NAME)] = CIPHER_NAME
    struct.pack_into("<QQ", image, RECORD_OFFSET, name_address, len(CIPHER_NAME))
    struct.pack_into("<Q", image, RECORD_OFFSET + 0x18, config_address)
    struct.pack_into(
        "<QQ",
        image,
        CONFIG_OFFSET + 0x90 + 8,
        payload_address,
        len(encoded_payload),
    )
    image[PAYLOAD_OFFSET : PAYLOAD_OFFSET + len(encoded_payload)] = encoded_payload
    return _FakeProcessMemory([(REGION_START, bytes(image))])


class ConfigCipherScanPipelineTests(unittest.TestCase):
    """End-to-end tests of ``NativeSqlCipherKeyScanner.scan``.

    Patched seams (nothing in the module under test is changed):

    * ``NativeSqlCipherKeyScanner._wechat_pids`` -- no WeChat process exists on
      the test host, and upstream discovery reads the real ``/proc``;
    * ``builtins.open`` -- only the ``/proc/<pid>/mem`` path is redirected to
      :class:`_FakeProcessMemory`; every other open falls through to the real
      implementation;
    * ``Path.read_text`` -- only ``/proc/<pid>/maps`` is served from a
      synthetic mapping; every other path falls through;
    * ``sys.modules`` -- the upstream module loaded from the repo checkout is
      registered under its canonical name so the scanner's lazy import
      resolves without importing the rest of the package.
    """

    def setUp(self):
        if UPSTREAM is None:  # pragma: no cover - environment dependent
            self.skipTest("lib/wechat-ai checkout is unavailable")

    def _scanner(self):
        return native_scanner_class(UPSTREAM.SqlCipherKeyScanner)()

    @contextlib.contextmanager
    def _scan_environment(self, scanner, pids, memory):
        maps_line = (
            f"{REGION_START:x}-{REGION_START + REGION_SIZE:x} rw-p 00000000 00:00 0 \n"
        )

        def read_text(path, *args, **kwargs):
            # Path normalises "/" to "\" on Windows, so compare as a POSIX path.
            if Path(path).as_posix() == f"/proc/{FAKE_PID}/maps":
                return maps_line
            return REAL_READ_TEXT(path, *args, **kwargs)

        def open_file(file, *args, **kwargs):
            if str(file) == f"/proc/{FAKE_PID}/mem":
                return memory
            return REAL_OPEN(file, *args, **kwargs)

        with mock.patch.dict(sys.modules, {UPSTREAM_MODULE_NAME: UPSTREAM}), \
                mock.patch.object(type(scanner), "_wechat_pids", return_value=list(pids)), \
                mock.patch.object(Path, "read_text", autospec=True, side_effect=read_text), \
                mock.patch.object(builtins, "open", side_effect=open_file):
            yield

    def _scan(self, scanner, pids, key_hex):
        image = _synthetic_process_image(_xor_mask(b"x'" + key_hex.encode("ascii") + b"'"))
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "message_0.db"
            database.write_bytes(FIXTURE_PAGE)
            with self._scan_environment(scanner, pids, image):
                result = scanner.scan([database])
        return database, result

    def test_recovers_a_key_validated_by_the_page_hmac(self):
        database, result = self._scan(self._scanner(), [FAKE_PID], FIXTURE_KEY_HEX)

        self.assertEqual(result.scanned_pids, [FAKE_PID])
        self.assertEqual(result.errors, [])
        # Exactly one candidate: the image holds only the XOR-masked literal, so
        # the plaintext fallback cannot contribute a second one.
        self.assertEqual(result.candidate_count, 1)
        self.assertEqual(result.found_keys, {database: FIXTURE_KEY_HEX + FIXTURE_SALT_HEX})
        self.assertGreater(result.duration_seconds, 0)

    def test_rejects_a_candidate_that_fails_the_page_hmac(self):
        wrong_key_hex = bytes(range(32)).hex()
        _, result = self._scan(self._scanner(), [FAKE_PID], wrong_key_hex)

        self.assertEqual(result.errors, [])
        self.assertEqual(result.candidate_count, 1)
        self.assertEqual(result.found_keys, {})

    def test_no_wechat_process_returns_an_empty_result(self):
        scanner = self._scanner()
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "message_0.db"
            database.write_bytes(FIXTURE_PAGE)
            with self._scan_environment(scanner, [], None):
                result = scanner.scan([database])

        self.assertEqual(result.scanned_pids, [])
        self.assertEqual(result.candidate_count, 0)
        self.assertEqual(result.found_keys, {})
        self.assertEqual(result.errors, [])


if __name__ == "__main__":
    unittest.main()
