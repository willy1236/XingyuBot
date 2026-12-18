"""A-07：版控中的 VPN 說明只保留公開的兩行。"""

import pytest

from starDiscord.cmds.help import info_data


def test_static_vpn_description_contains_only_public_lines():
    if info_data.get("vpn", "").splitlines() != ["vpn | vpn列表", "Radmin VPN"]:
        pytest.fail("靜態 VPN 說明應只有標題與固定的 Radmin VPN 說明行", pytrace=False)
