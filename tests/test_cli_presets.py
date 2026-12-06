"""The scaffold presets have a single source for commands and parser choices."""

import pytest

from mozaiks_cli.commands import add, info, init
from mozaiks_cli.main import create_parser
from mozaiks_cli.presets import PRESET_NAMES, TIER_PRESETS


@pytest.mark.parametrize("command", [add, info, init])
def test_commands_share_the_same_preset_table(command):
    assert command.TIER_PRESETS is TIER_PRESETS


@pytest.mark.parametrize("command", ["init", "quickstart", "onboard", "add"])
def test_parser_preset_choices_match_shared_table(command):
    subparsers = next(action for action in create_parser()._actions if action.dest == "command")
    preset_action = next(action for action in subparsers.choices[command]._actions if action.dest == "preset")
    assert preset_action.choices == PRESET_NAMES == tuple(TIER_PRESETS)
